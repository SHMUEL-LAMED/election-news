"""Which problems fail a run, and which are only reported."""
import datetime as dt
import io
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
import urllib.error
from unittest.mock import patch
import video_mail as v

I24 = 'https://www.i24news.tv/he/news/politics/artc-1'
N12 = 'https://www.mako.co.il/news/Article-1.htm'


def http(code, body=b''):
    return urllib.error.HTTPError('https://example.test', code, 'x', {}, io.BytesIO(body))


class RunOutcomeTests(unittest.TestCase):
    def run_main(self, urls, article=None, recover=None):
        def default_article(url):
            v.c.PUBLICATION_DATES[v.c.canonical(url)] = dt.datetime.now(dt.timezone.utc).isoformat()
            return 'כתבה', ['https://cdn.example/v.mp4']
        with patch.object(v.os.sys, 'argv', ['video_mail.py', '--endpoint', 'https://news.example', '--mail-endpoint', 'https://mail.example']), \
                patch.object(v.c, 'worker', return_value={'ok': True}), patch.object(v.c, 'discover', return_value=dict.fromkeys(urls)), \
                patch.object(v.c, 'article', side_effect=article or default_article), \
                patch.object(v, 'recover_video', side_effect=recover), patch.object(v, 'archive_ready'), patch.object(v, 'postprocess_archive'):
            v.main()

    def test_unsupported_clip_does_not_fail_the_run(self):
        for reason in ('clip_too_long_for_blur', 'media_no_audio'):
            self.run_main([I24], recover=ValueError(reason))

    def test_one_blocked_publisher_is_a_warning(self):
        def recover(key, *_, **__):
            if 'mako' in key:
                raise http(403)
            return 5
        self.run_main([I24, N12], recover=recover)

    def test_every_publisher_blocked_fails(self):
        with self.assertRaisesRegex(SystemExit, 'every publisher'):
            self.run_main([I24, N12], recover=http(403))

    def test_own_processing_failure_still_fails(self):
        for reason in ('blur_render_failed', 'blur_render_budget_exceeded'):
            with self.assertRaisesRegex(SystemExit, 'drive_incomplete'):
                self.run_main([I24], recover=ValueError(reason))

    def test_unexpected_page_error_without_any_upload_still_fails(self):
        with self.assertRaisesRegex(SystemExit, 'drive_incomplete'):
            self.run_main([I24], article=ValueError('article_url_mismatch'))

    def test_relay_failure_reports_the_publishers_answer(self):
        blocked = http(403)
        for relay, expected in ((http(502, b'{"error":"http_403"}'), 403), (http(404, b'{"error":"http_404"}'), 404)):
            with patch.object(v.c, 'ENDPOINT', 'https://ivr.example'), patch.object(v.c, 'authorization', return_value='t'), \
                    patch.object(v.c, 'direct_fetch', side_effect=[blocked, relay]):
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    v.c.fetch(N12)
            self.assertEqual(caught.exception.code, expected)

    def test_malformed_links_do_not_discard_a_listing(self):
        links = v.c.Links('https://www.c14.co.il/')
        links.feed('<a href="https://[bad">x</a><a href title>y</a><a href="/article/1">good</a>')
        self.assertIn(['https://www.c14.co.il/article/1', 'good'], links.links)

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'ffmpeg missing')
    def test_silent_clip_is_named_by_the_check_and_by_ffmpeg(self):
        with tempfile.TemporaryDirectory() as tmp:
            silent, output = Path(tmp) / 's.mp4', Path(tmp) / 'o.mp4'
            subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=s=160x96:d=1', '-c:v', 'libx264', str(silent)], check=True)
            self.assertEqual(v.check_input(['-i', str(silent)], 30), ['video'])
            with patch.object(v, 'video_inputs', return_value=(str(silent), None)), patch.object(v, 'check_input', return_value=['video']):
                with self.assertRaisesRegex(ValueError, 'media_no_audio'):
                    v.make_video('https://cdn.example/v.mp4', output)
            with self.assertRaises(subprocess.CalledProcessError) as caught:
                subprocess.run(['ffmpeg', '-v', 'error', '-i', str(silent), '-map', '0:v:0', '-map', '0:a:0', str(output)], check=True, capture_output=True)
            self.assertEqual(v.c.error_code(caught.exception), 'media_no_audio')

    def test_long_clip_is_refused_before_conversion(self):
        probe = subprocess.CompletedProcess([], 0, b'{"streams":[{"codec_type":"audio"}],"format":{"duration":"3601"}}')
        with patch.dict(v.os.environ, {'BLUR_WOMEN': '1'}), patch.object(v.subprocess, 'run', return_value=probe):
            with self.assertRaisesRegex(ValueError, 'clip_too_long_for_blur'):
                v.check_input(['-i', 'x'], 30)


if __name__ == '__main__':
    unittest.main()
