import datetime as dt
import json
import unittest
from unittest import mock

import collector


def now_iso(days=0):
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).isoformat()


def ld(*objects):
    return ''.join('<script type="application/ld+json">' + json.dumps(o, ensure_ascii=False) + '</script>' for o in objects)


class NewsSiteSections(unittest.TestCase):
    def test_only_news_sections_are_articles(self):
        allowed = [
            'https://www.kikar.co.il/israel-news/draft-law-agreed',
            'https://www.kikar.co.il/videos/ayom-bakikar/utj-draft-law',
            'https://www.jdn.co.il/news/2772560/',
            'https://www.ynet.co.il/news/article/b1thfyukxe',
            'https://news.walla.co.il/news/politics/383963262',
            'https://www.maariv.co.il/news/politics/article-1392527',
        ]
        refused = [
            'https://www.kikar.co.il/music/some-song',
            'https://www.kikar.co.il/videos/chaim-beizy/episode',
            'https://www.jdn.co.il/music/2772000/',
            'https://www.jdn.co.il/womens-area/2772000/',
            'https://www.ynet.co.il/entertainment/article/abc123',
            'https://www.ynet.co.il/sport/article/abc123',
            'https://www.walla.co.il/celebs/383963262',
            'https://www.maariv.co.il/culture/article-1392527',
            'https://www.maariv.co.il/sport/article-1392527',
        ]
        for url in allowed:
            self.assertTrue(collector.site_article(url), url)
        for url in refused:
            self.assertIsNone(collector.site_article(url), url)

    def test_canonical_uses_main_host(self):
        self.assertEqual(collector.canonical('https://news.walla.co.il/news/israel/1?utm=x#autoplay'), 'https://www.walla.co.il/news/israel/1')
        self.assertEqual(collector.canonical('https://ynet.co.il/news/article/abc#autoplay'), 'https://www.ynet.co.il/news/article/abc')

    def test_discovery_reads_only_requested_sites(self):
        page = ('<a href="/news/article/abc123">כותרת חדשותית ארוכה</a>'
                '<a href="/entertainment/article/xyz">בידור</a>'
                '<a href="/news/article/def456">אונס בעיר</a>')
        fetched = []

        def fake_fetch(url, *a, **k):
            fetched.append(url)
            return page.encode()
        found = {}

        def add(url, title):
            found[collector.canonical(url)] = title
            return True
        with mock.patch.object(collector, 'fetch', fake_fetch):
            collector.discover_sites(['ynet'], add)
        self.assertEqual(list(found), ['https://www.ynet.co.il/news/article/abc123'])
        self.assertTrue(all('ynet' in x for x in fetched))


class NewsSiteMedia(unittest.TestCase):
    def test_article_clips_from_json_ld(self):
        page = ld({'@type': 'NewsArticle', 'headline': 'חוק הגיוס | חדשות מעריב', 'datePublished': now_iso()},
                  {'@type': 'VideoObject', 'name': 'תיעוד', 'uploadDate': now_iso(), 'contentUrl': 'https://stream.kikar.co.il/a/play_480p.mp4'},
                  {'@type': 'VideoObject', 'name': 'צילומי ארכיון', 'uploadDate': now_iso(400), 'contentUrl': 'https://stream.kikar.co.il/old/play.mp4'},
                  {'@type': 'VideoObject', 'name': 'הטרדה מינית', 'uploadDate': now_iso(), 'contentUrl': 'https://stream.kikar.co.il/b/play.mp4'})
        page += '<video><source src="https://stream.kikar.co.il/a/playlist.m3u8"></video>'
        with mock.patch.object(collector, 'fetch', lambda *a, **k: page.encode()):
            title, media = collector.article('https://www.kikar.co.il/israel-news/draft')
        self.assertEqual(title, 'חוק הגיוס')
        self.assertEqual(media, ['https://stream.kikar.co.il/a/play_480p.mp4'])

    def test_video_page_without_article_schema(self):
        page = ld({'@type': 'VideoObject', 'name': 'היום בכיכר', 'uploadDate': now_iso(), 'contentUrl': 'https://stream.kikar.co.il/c/play_480p.mp4'})
        with mock.patch.object(collector, 'fetch', lambda *a, **k: page.encode()):
            title, media = collector.article('https://www.kikar.co.il/videos/ayom-bakikar/today')
        self.assertEqual((title, media), ('היום בכיכר', ['https://stream.kikar.co.il/c/play_480p.mp4']))

    def test_ynet_old_month_folder_is_archive(self):
        page = ld({'@type': 'NewsArticle', 'headline': 'כתבה', 'datePublished': now_iso()},
                  {'@type': 'VideoObject', 'name': 'ישן', 'uploadDate': now_iso(), 'contentUrl': 'https://vod-progressive.ynethd.com/0324/old_720p.mp4'})
        with mock.patch.object(collector, 'fetch', lambda *a, **k: page.encode()):
            self.assertEqual(collector.article('https://www.ynet.co.il/news/article/abc')[1], [])

    def test_jdn_video_element_one_file_each(self):
        page = ld({'@type': 'Article', 'headline': 'מבזק', 'datePublished': now_iso()})
        page += ('<video><source src="https://www.jdn.co.il/wp-content/uploads/2026/11/a.m3u8">'
                 '<source src="https://www.jdn.co.il/wp-content/uploads/2026/11/a.mp4"></video>'
                 '<video><source src="https://www.jdn.co.il/wp-content/uploads/2026/11/b.mp4"></video>')
        with mock.patch.object(collector, 'fetch', lambda *a, **k: page.encode()):
            media = collector.article('https://www.jdn.co.il/flashes/123/')[1]
        self.assertEqual(media, ['https://www.jdn.co.il/wp-content/uploads/2026/11/a.mp4', 'https://www.jdn.co.il/wp-content/uploads/2026/11/b.mp4'])

    def test_maariv_player_resolved_through_media_api(self):
        page = ld({'@type': 'NewsArticle', 'headline': 'כתבה', 'datePublished': now_iso()},
                  {'@type': 'VideoObject', 'name': 'ראיון', 'uploadDate': now_iso(),
                   'embedUrl': 'https://player.maariv.co.il/public/player.html?player=maariv-desktop&media=4122044&url=www.maariv.co.il'})
        api = {'data': {'title': 'ראיון', 'video': {'url': 'https://armageddon-media-proxy-maariv.walla.cloud/maariv/destination/4122044/hls/1280x720/index.m3u8'}}}

        def fake_fetch(url, *a, **k):
            if url.startswith('https://dal.walla.co.il/media/4122044'):
                return json.dumps(api).encode()
            return page.encode()
        with mock.patch.object(collector, 'fetch', fake_fetch):
            media = collector.article('https://www.maariv.co.il/news/politics/article-1')[1]
        self.assertEqual(media, [api['data']['video']['url']])

    def test_maariv_rejects_foreign_player(self):
        self.assertEqual(collector.maariv_media('https://evil.example/player.html?media=1'), [])
        self.assertEqual(collector.maariv_media('https://player.maariv.co.il/public/player.html?media=abc'), [])

    def test_outside_news_section_refused(self):
        with self.assertRaises(ValueError):
            collector.article('https://www.ynet.co.il/entertainment/article/abc')


class EmessClips(unittest.TestCase):
    def setUp(self):
        collector.EMESS_ITEMS.clear()

    def test_recent_news_clips_only(self):
        audio = 'https://www.emess.co.il/wp-content/uploads/2026/11/clip.mp3'
        items = [
            {'id': 1, 'post_type': 'post', 'title': 'המו&quot;מ החרדי | האזינו', 'date_iso': now_iso(), 'audios_in_content': [{'audio_file': audio}]},
            {'id': 2, 'post_type': 'aryo_programs', 'title': 'הדף היומי', 'date_iso': now_iso(), 'audios_in_content': [{'audio_file': audio}]},
            {'id': 3, 'post_type': 'post', 'title': 'ישן מאוד', 'date_iso': now_iso(30), 'audios_in_content': [{'audio_file': audio}]},
            {'id': 4, 'post_type': 'post', 'title': 'קובץ זר', 'date_iso': now_iso(), 'audios_in_content': [{'audio_file': 'https://evil.example/a.mp3'}]},
            {'id': 5, 'post_type': 'post', 'title': 'הטרדה מינית בעיר', 'date_iso': now_iso(), 'audios_in_content': [{'audio_file': audio}]},
        ]
        found = {}
        with mock.patch.object(collector, 'fetch', lambda *a, **k: json.dumps(items).encode()):
            collector.discover_sites(['emess'], lambda url, title: found.setdefault(url, title) is not None)
        self.assertEqual(found, {'https://www.emess.co.il/radio/1': 'המו"מ החרדי'})
        self.assertEqual(collector.article('https://www.emess.co.il/radio/1'), ('המו"מ החרדי', [audio]))
        self.assertTrue(collector.site_article('https://www.emess.co.il/radio/1'))

    def test_item_outside_feed_is_not_guessed(self):
        with self.assertRaises(ValueError) as caught:
            collector.article('https://www.emess.co.il/radio/999')
        self.assertIn(str(caught.exception), collector.IGNORED_OUTCOMES)


if __name__ == '__main__':
    unittest.main()
