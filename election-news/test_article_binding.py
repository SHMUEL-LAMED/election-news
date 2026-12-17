import unittest,json
import collector as c

class BindingTests(unittest.TestCase):
    url='https://www.kan.org.il/content/kan-news/politic/12345/'
    def parse(self,graph,head=''):
        page='<head>'+head+'<script type="application/ld+json">'+json.dumps(graph)+'</script></head><h1>כתבה ראשית</h1>'
        return c.article_metadata(page,'kan',self.url)
    def test_select_current_article_and_follow_only_its_reference(self):
        other={'@type':'Article','url':self.url+'other','headline':'Other','datePublished':'2020-01-01','video':{'@type':'VideoObject','contentUrl':'https://cdn.example/bad.mp4'}}
        main={'@type':'NewsArticle','headline':'Main','url':self.url,'associatedMedia':{'@id':'#main'}}
        media={'@type':['VideoObject'],'@id':'#main','contentUrl':'https://cdn.example/good.mp4'}
        title,date,objects,_=self.parse([other,main,media],'<meta property="article:published_time" content="2026-12-13T01:30:00Z">')
        self.assertEqual(title,'Main')
        self.assertEqual(date,'2026-12-13T01:30:00Z')
        self.assertEqual([x['contentUrl'] for x in objects if 'contentUrl' in x],[media['contentUrl']])
    def test_open_graph_requires_matching_page(self):
        for url,expected in [(self.url,1),(self.url+'other',0),('',0)]:
            head=f'<meta property="og:url" content="{url}"><meta property="og:video" content="https://cdn.example/a.mp4">'
            self.assertEqual(len(self.parse([],head)[2]),expected)
    def test_reject_ambiguous_and_foreign_articles(self):
        for graph in [[{'@type':'Article','url':self.url+'other'}],[{'@type':'Article'},{'@type':'NewsArticle'}]]:
            with self.assertRaises(ValueError):self.parse(graph)
    def test_no_unowned_media_and_no_modified_date(self):
        title,date,owned,_=self.parse([{'@type':'VideoObject','contentUrl':'https://cdn.example/bad.mp4'}],'<meta property="article:modified_time" content="2026-12-13">')
        self.assertIsNone(date)
        self.assertEqual(owned,[])

    def test_n12_rejects_other_article_even_when_schema_has_fresh_date(self):
        url='https://www.mako.co.il/news/Article-abcd.htm'
        page='<script type="application/ld+json">'+json.dumps({'@type':'NewsArticle','url':'https://www.mako.co.il/news/Article-aaaa.htm','headline':'Other','datePublished':'2026-12-17T12:00:00Z'})+'</script>'
        with self.assertRaisesRegex(ValueError,'article_url_mismatch'):
            c.article_metadata(page,'n12',url)
