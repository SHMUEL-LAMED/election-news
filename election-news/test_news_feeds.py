import datetime as dt
import unittest
from unittest.mock import patch
from email.utils import format_datetime
import collector as c
import video_mail as v

class NewsFeedsTests(unittest.TestCase):
    def test_feed_rejects_old_and_other_publishers(self):
        now=dt.datetime.now(dt.timezone.utc)
        stamp=format_datetime(now)
        old=format_datetime(now-dt.timedelta(days=30))
        xml='<rss><channel>'+''.join('<item><title>כתבה חדשה</title><link>'+u+'</link><pubDate>'+date+'</pubDate></item>' for u,date in [
            ('https://www.mako.co.il/news/Article-abcd.htm',stamp),
            ('https://www.mako.co.il/news/Article-bbbb.htm',old),
            ('https://www.example.com/news/Article-aaaa.htm',stamp),
            ('https://www.mako.co.il/about',stamp)])+'</channel></rss>'
        with patch.object(c,'direct_fetch',return_value=xml.encode()):
            self.assertEqual(list(c.rss_news('n12')),['https://www.mako.co.il/news/Article-abcd.htm'])

    def test_feed_failure_isolated(self):
        def read(kind):
            if kind=='inn':raise TimeoutError()
            return {'https://www.mako.co.il/news/Article-abcd.htm':'כתבה'}
        with patch.object(c,'rss_news',side_effect=read):
            self.assertEqual(len(c.news_feed_candidates()),1)

    def test_late_publisher_not_behind_entire_first_queue(self):
        queue=v.FairDownloads()
        for i in range(8):
            queue.add(('date',f'https://www.i24news.tv/he/news/{i}','title','media'))
        self.assertEqual(c.source(queue.take()[1][1]),'i24')
        queue.add(('date','https://www.kan.org.il/content/kan-news/123/','title','media'))
        self.assertEqual(c.source(queue.take()[1][1]),'kan')
        queue.close()
        for i in range(7):self.assertIsNotNone(queue.take())
        self.assertIsNone(queue.take())

if __name__=='__main__':unittest.main()
