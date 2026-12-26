import unittest
import collector

class CollectionHealth(unittest.TestCase):
    def test_reports_and_interviews_are_candidates(self):
        self.assertTrue(collector.collectible('ראיון מיוחד עם ראש הממשלה'))
        self.assertTrue(collector.collectible('המהדורה המרכזית המלאה'))
        self.assertFalse(collector.collectible(''))
    def test_zero_uploads_with_media_failure_is_failure(self):
        self.assertTrue(collector.collection_failed(0,[{'status':'blocked','error':'http_502'}]))
        self.assertFalse(collector.collection_failed(1,[{'status':'blocked','error':'http_502'}]))
    def test_empty_or_old_news_is_not_a_broken_run(self):
        self.assertFalse(collector.collection_failed(0,[]))
        self.assertFalse(collector.collection_failed(0,[{'status':'blocked','error':'stale_or_missing_publication_date'}]))
        self.assertFalse(collector.collection_failed(0,[{'status':'no_media'}]))

    def test_media_failures_are_classified_without_private_urls(self):
        import subprocess
        failure=subprocess.CalledProcessError(1,['ffmpeg'],stderr=b'HTTP error 403: https://media.example/video?token=SECRET')
        self.assertEqual(collector.error_code(failure),'media_http_403')
        failure.stderr=b'Sign in to confirm you are not a bot'
        self.assertEqual(collector.error_code(failure),'publisher_login_required')
        # A broadcast that has not started and a video YouTube withholds are not failures of this project.
        failure.stderr=b'ERROR: [youtube] abc: This live event will begin in a few moments.'
        self.assertIn(collector.error_code(failure),collector.UNSUPPORTED_MEDIA)
        for text in ('ERROR: [youtube] abc: Video unavailable. This content isn\u2019t available.', "ERROR: [youtube] abc: This content isn't available, try again later."):
            failure.stderr=text.encode()
            self.assertTrue(collector.publisher_blocked(collector.error_code(failure)))
        failure.stderr=b'unknown failure https://media.example/?token=SECRET'
        self.assertEqual(collector.error_code(failure),'media_process_failed')

    def test_transient_read_is_retried_but_post_and_auth_failures_are_not(self):
        from unittest.mock import patch
        import urllib.error
        temporary=urllib.error.HTTPError('https://example.test',503,'temporary',{},None)
        with patch.object(collector,'_direct_fetch_once',side_effect=[temporary,b'ok']) as fetch, patch.object(collector.time,'sleep'):
            self.assertEqual(collector.direct_fetch('https://example.test'),b'ok')
            self.assertEqual(fetch.call_count,2)
        for data,code in [(b'upload',503),(None,401),(None,404)]:
            error=urllib.error.HTTPError('https://example.test',code,'failed',{},None)
            with patch.object(collector,'_direct_fetch_once',side_effect=error) as fetch, patch.object(collector.time,'sleep'):
                with self.assertRaises(urllib.error.HTTPError):collector.direct_fetch('https://example.test',data=data)
                self.assertEqual(fetch.call_count,1)

    def test_retry_refreshes_exact_video_without_replacing_other_media(self):
        from unittest.mock import patch
        from pathlib import Path
        import subprocess,time,video_mail as v
        error=subprocess.CalledProcessError(1,['ffmpeg'],stderr=b'Server returned 403 Forbidden')
        with patch.object(v,'make_video',side_effect=[error,12]) as download, patch.object(v.c,'article',return_value=('title',['first','fresh-second'])), patch.object(v.time,'sleep'):
            self.assertEqual(v.recover_video('https://13tv.co.il/item/news/example#media=1','expired',Path('test.mp4'),time.monotonic()+60),12)
            self.assertEqual(download.call_args.args[0],'fresh-second')

    def test_login_and_encrypted_media_never_trigger_recovery(self):
        from unittest.mock import patch
        from pathlib import Path
        import subprocess,time,video_mail as v
        errors=[subprocess.CalledProcessError(1,['downloader'],stderr=b'Sign in to confirm'),ValueError('encrypted_media')]
        for error in errors:
            with patch.object(v,'make_video',side_effect=error) as download, patch.object(v.c,'article') as refresh:
                with self.assertRaises(type(error)):v.recover_video('https://13tv.co.il/item/news/example','media',Path('test.mp4'),time.monotonic()+60)
                self.assertEqual(download.call_count,1)
                refresh.assert_not_called()

    def test_read_retry_has_a_fixed_total_deadline(self):
        from unittest.mock import patch
        with patch.object(collector.time,'monotonic',side_effect=[0,0,29]), patch.object(collector,'_direct_fetch_once',side_effect=TimeoutError('timeout')) as fetch, patch.object(collector.time,'sleep') as sleep:
            with self.assertRaises(TimeoutError):collector.direct_fetch('https://example.test',timeout=30)
            self.assertEqual(fetch.call_count,1)
            sleep.assert_not_called()

    def test_slow_streaming_body_cannot_succeed_after_deadline(self):
        from unittest.mock import patch, MagicMock
        response = MagicMock()
        response.__enter__.return_value = response
        response.read1.side_effect = [b'first', b'second', b'']
        with patch.object(collector,'public_url'), patch.object(collector.OPENER,'open',return_value=response), patch.object(collector.time,'monotonic',side_effect=[0,1,2,3,31]):
            with self.assertRaisesRegex(TimeoutError,'source_read_budget_exceeded'):
                collector._direct_fetch_once('https://example.test',timeout=30)
        self.assertEqual(response.read1.call_count,2)


class KanOwnPlayer(unittest.TestCase):
    def test_rejects_kan_unassociated_page_players(self):
        page = ('<iframe src="https://www.youtube.com/embed/abcdefghijk"></iframe>'
                '<script>{"a":"https:\\/\\/r.il.cdn-redge.media\\/kan\\/x\\/index.m3u8?t=1",'
                '"b":"https://evil.example/x.m3u8"}</script>')
        saved = collector.article_page, collector.remember_date, collector.collectible
        collector.article_page = lambda url, kind: (page, 'סקר', None, [], {})
        collector.remember_date = lambda *a: None
        collector.collectible = lambda t: True
        try:
            _, media = collector.article('https://www.kan.org.il/content/kan-news/politic/123456/')
        finally:
            collector.article_page, collector.remember_date, collector.collectible = saved
        self.assertEqual(media, [])
