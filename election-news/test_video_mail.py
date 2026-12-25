import datetime as dt
import unittest
from unittest.mock import patch
from pathlib import Path
import video_mail as v


class VideoDigestTests(unittest.TestCase):
    def test_split_parts_keep_correct_original_article_title(self):
        parts = [Path('part-000-000.mp4'), Path('part-000-001.mp4'), Path('part-001-000.mp4')]
        self.assertEqual([v.part_item_index(p,i,[{},{}]) for i,p in enumerate(parts)], [0,0,1])
        self.assertEqual(v.part_titles(parts, [{'title':'כתבה א'}, {'title':'כתבה ב'}]), ['כתבה א — חלק 1 מתוך 2', 'כתבה א — חלק 2 מתוך 2', 'כתבה ב'])

    def test_processing_retries_transient_failure_then_returns_processed_result(self):
        calls = []
        def process(remaining):
            calls.append(remaining)
            if len(calls) < 3:
                raise ValueError('temporary_analysis_failure')
            return 'processed'
        with patch.object(v.time, 'sleep') as sleep:
            self.assertEqual(v.retry_processing(process), 'processed')
        self.assertEqual(len(calls), 3)
        self.assertEqual([x.args[0] for x in sleep.call_args_list], [2, 5])
        self.assertTrue(all(0 < x <= 1500 for x in calls))

    def test_budget_and_length_failures_are_not_retried(self):
        from unittest.mock import Mock
        for message in ('blur_analysis_budget_exceeded', 'blur_render_budget_exceeded', 'clip_too_long_for_blur'):
            process = Mock(side_effect=ValueError(message))
            with patch.object(v.time, 'sleep') as sleep:
                with self.assertRaisesRegex(ValueError, message):
                    v.retry_processing(process)
            self.assertEqual(process.call_count, 1)
            sleep.assert_not_called()

    def test_permanent_duration_mismatch_does_not_repeat_full_blur(self):
        from unittest.mock import Mock
        process = Mock(side_effect=ValueError('blur_duration_mismatch'))
        with self.assertRaisesRegex(ValueError, 'blur_duration_mismatch'):
            v.retry_processing(process)
        process.assert_called_once()

    def test_expired_kan_video_refreshes_article_not_cached_catalog(self):
        import tempfile
        import urllib.error
        url='https://www.kan.org.il/content/kan-news/newstv/p-123/s1/98765/'
        key=v.c.canonical(url)
        stale=urllib.error.HTTPError('https://media.example/stale', 404, 'expired', {}, None)
        def article(url):
            self.assertNotIn(key,v.c.KAN_PAGES)
            return 'title',['https://media.example/fresh']
        with tempfile.TemporaryDirectory() as tmp, patch.dict(v.c.KAN_PAGES,{key:'cached old player'}), patch.object(v,'make_video',side_effect=[stale,12]) as make, patch.object(v.c,'article',side_effect=article), patch.object(v.time,'sleep'):
            result=v.recover_video(url,'https://media.example/stale',Path(tmp)/'clip.mp4',v.time.monotonic()+60)
            self.assertEqual(result,12)
            self.assertEqual(make.call_args.args[0],'https://media.example/fresh')

    def test_cfr_normalization_is_used_before_blur(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp, patch.dict(v.os.environ,{'BLUR_WOMEN':'0'}), patch.object(v,'video_inputs',return_value=('https://media.example/v.mp4',None)), patch.object(v.subprocess,'run') as run, patch.object(v,'probe',return_value=12):
            self.assertEqual(v.make_video('https://media.example/v.mp4',Path(tmp)/'video.mp4'),12)
            cmd=run.call_args.args[0]
            self.assertEqual(cmd[cmd.index('-fps_mode')+1],'cfr')

    def test_clip_too_long_is_rejected_before_blurring(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict(v.os.environ, {'BLUR_WOMEN': '1'}), \
                patch.object(v, 'video_inputs', return_value=('https://cdn.example/v.mp4', None)), \
                patch.object(v.subprocess, 'run'), \
                patch.object(v, 'probe', return_value=v.MAX_BLUR_SECONDS + 1), \
                patch.object(v, 'frame_analyzer') as analyzer:
            with self.assertRaisesRegex(ValueError, 'clip_too_long_for_blur'):
                v.make_video('https://cdn.example/v.mp4', Path(tmp) / 'clip.mp4')
            analyzer.assert_not_called()

    def test_clip_that_cannot_finish_in_time_left_is_skipped_before_blurring(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict(v.os.environ, {'BLUR_WOMEN': '1'}), \
                patch.object(v, 'BLUR_ENDPOINT', 'https://mail.example'), \
                patch.object(v, 'video_inputs', return_value=('https://cdn.example/v.mp4', None)), \
                patch.object(v.subprocess, 'run'), \
                patch.object(v, 'probe', return_value=600), \
                patch.object(v, 'frame_analyzer') as analyzer:
            # 600 seconds of video need at least 300 seconds of work; only 200 are left.
            deadline = v.time.monotonic() + 200
            with self.assertRaisesRegex(ValueError, 'blur_time_budget_exceeded'):
                v.make_video('https://cdn.example/v.mp4', Path(tmp) / 'clip.mp4', deadline=deadline)
            analyzer.assert_not_called()

    def test_long_clip_still_gets_its_turn_when_time_allows(self):
        # A 53-minute programme is accepted and fits in the per-clip budget.
        self.assertLess(3205, v.MAX_BLUR_SECONDS)
        self.assertTrue(v.blur_fits(v.MAX_BLUR_SECONDS, v.BLUR_BUDGET))
        # A 14-minute clip that would start with 6 minutes left is skipped.
        self.assertFalse(v.blur_fits(849, 360))

    def test_waiting_clips_are_blurred_shortest_first(self):
        import threading
        turn, order, threads = v.ShortestFirst(), [], []
        def work(duration):
            with turn.take(duration):
                order.append(duration)
        with turn.take(1):
            for duration in (3205, 60, 600):
                threads.append(threading.Thread(target=work, args=(duration,)))
                threads[-1].start()
            while len(turn.waiting) < 3:
                v.time.sleep(.01)
        for thread in threads:
            thread.join(5)
        self.assertEqual(order, [60, 600, 3205])
        # A clip that fails gives up its turn.
        with self.assertRaises(ValueError):
            with turn.take(1):
                raise ValueError('failed')
        self.assertFalse(turn.busy)

    def test_rate_limit_uses_longer_bounded_backoff(self):
        with patch.object(v.time, 'sleep') as sleep:
            with self.assertRaisesRegex(ValueError, 'blur_provider_429'):
                v.retry_processing(lambda _: (_ for _ in ()).throw(ValueError('blur_provider_429')))
        self.assertEqual([x.args[0] for x in sleep.call_args_list], [30, 60])

    def test_successful_observations_reused_after_later_failure(self):
        from women_blur import POLICY
        valid = {'policy': POLICY, 'frames': [{'index': 0, 'boxes': []}]}
        with patch.object(v, 'analyze_frames', side_effect=[valid, ValueError('blur_provider_429'), valid]) as provider:
            analyze = v.cached_analyzer('https://mail.example')
            self.assertEqual(analyze(['first']), valid)
            with self.assertRaises(ValueError):
                analyze(['second'])
            self.assertEqual(analyze(['first']), valid)
            self.assertEqual(analyze(['second']), valid)
            self.assertEqual(provider.call_count, 3)

    def test_incomplete_analysis_is_not_cached(self):
        with patch.object(v, 'analyze_frames', return_value={'frames': []}) as provider:
            analyze = v.cached_analyzer('https://mail.example')
            for _ in range(2):
                with self.assertRaises(ValueError):
                    analyze(['first'])
            self.assertEqual(provider.call_count, 2)

    def test_processing_stops_after_three_failures_and_never_returns_raw_fallback(self):
        from unittest.mock import Mock
        process = Mock(side_effect=ValueError('processing_failed'))
        with patch.object(v.time, 'sleep'):
            with self.assertRaisesRegex(ValueError, 'processing_failed'):
                v.retry_processing(process)
        self.assertEqual(process.call_count, 3)

    def test_failed_source_does_not_starve_other_sources(self):
        candidates = {f'https://www.mako.co.il/news/Article-{i}.htm': 'כתבה' for i in range(12)}
        good = 'https://www.i24news.tv/he/news/politics/test'
        candidates[good] = 'כתבה נוספת'
        attempts, delivered = [], []
        def article(url):
            attempts.append(url)
            if 'mako.co.il' in url:
                raise ValueError('source_access_error')
            v.c.PUBLICATION_DATES[v.c.canonical(url)] = dt.datetime.now(dt.timezone.utc).isoformat()
            return 'כתבת בחירות', ['https://cdn.example/video.mp4']
        def worker(endpoint, path, body=None, headers=None):
            if path == '/news-video/state': return {'sent': [], 'recipient': 'owner@example.test'}
            if path == '/collector/state': return {}
            if path == '/news-video/backfill': return {'ok': True, 'more': False, 'archived': 0}
            if path == '/news-video/start': return {'id': 'batch', 'parts': 1, 'sent': []}
            delivered.append(path)
            return {'ok': True, 'archived': True, 'complete': True}
        def video(url, dest, deadline=None):
            dest.write_bytes(b'test')
            return 1
        with patch.object(v.os.sys, 'argv', ['video_mail.py', '--endpoint', 'https://news.example', '--mail-endpoint', 'https://mail.example']), patch.object(v.c, 'worker', side_effect=worker), patch.object(v.c, 'discover', return_value=candidates), patch.object(v.c, 'article', side_effect=article), patch.object(v, 'make_video', side_effect=video), patch.object(v, 'split_digest', side_effect=lambda clips, folder: clips):
            v.main()
        self.assertEqual(len([x for x in attempts if 'mako.co.il' in x]), 4)
        self.assertIn(good, attempts)
        self.assertEqual(delivered, ['/news-video/part/batch/1'])

    def test_ready_video_does_not_wait_for_slow_download(self):
        import threading
        fast_done = threading.Event()
        urls = ['https://www.mako.co.il/news/Article-'+x+'.htm' for x in ('slow','fast')]
        order = []
        def article(url):
            v.c.PUBLICATION_DATES[v.c.canonical(url)] = dt.datetime.now(dt.timezone.utc).isoformat()
            return 'כתבה', [url]
        def recover(key, video, path, deadline):
            if key == urls[0] and not fast_done.wait(3):
                raise RuntimeError('ready clip blocked')
            path.write_bytes(b'video')
            return 1
        def archive(mail, path, item):
            order.append(item['id'])
            if item['id']==urls[1]:fast_done.set()
        with patch.object(v.os.sys,'argv',['video_mail.py','--endpoint','https://news.example','--mail-endpoint','https://mail.example']), patch.object(v.c,'worker',return_value={'ok':True}), patch.object(v.c,'discover',return_value=dict.fromkeys(urls)), patch.object(v.c,'fair_candidates',return_value=urls+urls), patch.object(v.c,'article',side_effect=article), patch.object(v,'recover_video',side_effect=recover), patch.object(v,'archive_ready',side_effect=archive), patch.object(v,'postprocess_archive'):
            v.main()
        self.assertEqual(order,urls[::-1])

    def test_old_articles_do_not_hide_a_new_one(self):
        urls=['https://www.mako.co.il/news/Article-%s.htm'%i for i in range(6)]
        def article(url):
            if url!=urls[-1]:raise ValueError('stale_or_missing_publication_date')
            v.c.PUBLICATION_DATES[v.c.canonical(url)]=dt.datetime.now(dt.timezone.utc).isoformat()
            return 'כתבה',['media']
        with patch.object(v.os.sys,'argv',['video_mail.py','--endpoint','https://news.example','--mail-endpoint','https://mail.example']), patch.object(v.c,'worker',return_value={'ok':True}), patch.object(v.c,'discover',return_value=dict.fromkeys(urls)), patch.object(v.c,'article',side_effect=article), patch.object(v,'recover_video',return_value=5), patch.object(v,'archive_ready') as archive, patch.object(v,'postprocess_archive'):
            v.main()
        archive.assert_called_once()
        self.assertEqual(archive.call_args.args[2]['id'],urls[-1])

    def test_lost_confirmation_checks_receipt_before_retry(self):
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            clip=Path(folder)/'clip.mp4'
            item={'id':'https://www.mako.co.il/news/Article-a.htm','title':'כתבה'}
            with patch.object(v,'split_digest',return_value=[clip]), patch.object(v.c,'worker',side_effect=[{'id':'batch','delivery':'drive-only'},{'sent':[item]}]), patch.object(v,'upload_archive',side_effect=TimeoutError) as upload, patch.object(v.time,'sleep'):
                v.archive_ready('https://mail.example',clip,item)
                upload.assert_called_once()

    def test_articles_remain_separate_attachments(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            clips = [folder / 'clip-000.mp4', folder / 'clip-001.mp4']
            for clip in clips:clip.write_bytes(b'mp4')
            commands = []
            def segment(command, **kwargs):
                commands.append(command)
                Path(command[-1].replace('%03d', '000')).write_bytes(b'mp4')
            with patch.object(v.subprocess, 'run', side_effect=segment), patch.object(v, 'probe', return_value=10):
                parts = v.split_digest(clips, folder)
            self.assertEqual(len(parts), 2)
            self.assertEqual([c[c.index('-i') + 1] for c in commands], list(map(str, clips)))
            self.assertNotEqual(parts[0].name, parts[1].name)
            self.assertTrue(all('-segment_time' not in command for command in commands))

    def test_first_run_uses_israel_day_and_future_dates_are_rejected(self):
        now = dt.datetime(2026, 10, 30, 0, 0, tzinfo=dt.timezone.utc)
        self.assertTrue(v.eligible('2026-10-29T22:05:00Z', {}, now))
        self.assertFalse(v.eligible('2026-10-29T21:59:00Z', {}, now))
        self.assertFalse(v.eligible('2026-10-30T01:00:00Z', {}, now))

    def test_video_hls_keeps_video_and_separate_audio(self):
        master = '#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",URI="audio.m3u8"\n#EXT-X-STREAM-INF:BANDWIDTH=500000,RESOLUTION=640x360,AUDIO="a"\nvideo.m3u8\n'
        media = '#EXTM3U\n#EXTINF:3,\npart.ts\n#EXT-X-ENDLIST\n'
        with patch.object(v.c, 'public_url', side_effect=lambda x: x), patch.object(v.c, 'fetch', side_effect=lambda u: (master if u.endswith('/master.m3u8') else media).encode()), patch.object(v.c, 'hls_input', side_effect=lambda x: x):
            self.assertEqual(v.video_inputs('https://cdn.example/master.m3u8'), ('https://cdn.example/video.m3u8', 'https://cdn.example/audio.m3u8'))

    def test_live_encrypted_and_audio_only_masters_are_rejected(self):
        for playlist in ['#EXTM3U\n#EXTINF:3,\na.ts', '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="k"\n#EXT-X-ENDLIST', '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=30000,CODECS="mp4a.40.2"\naudio.m3u8']:
            with patch.object(v.c, 'public_url', side_effect=lambda x: x), patch.object(v.c, 'fetch', return_value=playlist.encode()):
                with self.assertRaises(ValueError):
                    v.video_inputs('https://cdn.example/master.m3u8')


if __name__ == '__main__':
    unittest.main()
