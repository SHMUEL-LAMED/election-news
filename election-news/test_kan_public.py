import unittest,json
from unittest.mock import patch
import kan_public as k,collector as c
class Kan(unittest.TestCase):
    url='https://www.kan.org.il/content/kan-news/newstv/p-11894/s1/12345/'
    def sample(self,**opts):
        obj=dict(id='12345',containerId='redge-player-12345',sourceType='hls',isLive=False,drm={'widevine':None,'fairplay':{'src':None}},file={'hls':'//r.il.cdn-redge.media/webcache/gorigin/hls/oil/kancdn/vod/123/Manifest.ism/playlist.m3u8?fmp4'})
        obj.update(opts)
        return '<script type="application/json" data-redge-config="redge-player-12345">'+json.dumps(obj)+'</script>'
    def test_owned(self):
        self.assertEqual(len(k.videos(self.sample(),self.url)),1)
        for opt in [dict(id='55'),dict(isLive=True),dict(drm={'widevine':'enabled'}),dict(file={'hls':'https://elsewhere.invalid/oil/kancdn/vod/123/playlist.m3u8'})]:
            self.assertEqual(k.videos(self.sample(**opt),self.url),[])
    def test_index(self):
        with patch.object(c,'direct_fetch',return_value=json.dumps({'source':'kan','links':{self.url:'title',self.url.replace('kan.org.il','example.org'):'other'}})):
            self.assertEqual(c.kan_index(),{self.url:'title'})
    def test_fallback(self):
        with patch.object(c,'direct_fetch',side_effect=TimeoutError()),patch.object(k,'listings',return_value={self.url:'title'}):
            self.assertEqual(c.kan_index(),{self.url:'title'})
    def test_html_timezone(self):
        page='<meta property="datePublished" content="2026-12-13T01:00:00&#x2B;02:00">'
        self.assertEqual(c.article_metadata(page,'kan',self.url)[1],'2026-12-13T01:00:00+02:00')
class KanArticleDate(unittest.TestCase):
    def test_news_article_date(self):
        url='https://www.kan.org.il/content/kan-news/politic/987654/'
        page='<h1>כותרת</h1><meta property="datePublished" content="2026-12-18T08:00:00&#x2B;02:00">'
        self.assertEqual(c.article_metadata(page,'kan',url)[1],'2026-12-18T08:00:00+02:00')
