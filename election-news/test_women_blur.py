import json
import subprocess
import tempfile
import unittest
from pathlib import Path
import women_blur as w


class WomenBlurTests(unittest.TestCase):
    def test_invalid_or_incomplete_analysis_cannot_produce_a_video(self):
        self.assertRaises(ValueError, w.padded_boxes, [[0, 0, 1200, 100]], 320, 180)
        self.assertRaises(ValueError, w.padded_boxes, [[0, float('nan'), 500, 500]], 320, 180)

    def test_video_is_blurred_inside_body_region_and_audio_survives(self):
        try:
            import cv2
            import numpy as np
        except ImportError:
            self.skipTest('video integration dependencies are installed in the video job')
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            source, out = folder/'source.mp4', folder/'filtered.mp4'
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','testsrc2=size=160x96:rate=20:duration=1','-f','lavfi','-i','sine=frequency=440:duration=1','-c:v','libx264','-c:a','aac','-shortest',str(source)], check=True)
            def analyze(frames):
                return {'policy': w.POLICY, 'frames': [{'index': i, 'boxes': [[0, 0, 1000, 450]]} for i in range(len(frames))]}
            result = w.sanitize_video(source, out, analyze)
            self.assertEqual(result['frames'], 20)
            streams = json.loads(subprocess.check_output(['ffprobe','-v','error','-show_streams','-of','json',str(out)]))['streams']
            self.assertEqual({x['codec_type'] for x in streams}, {'audio','video'})
            a, b = cv2.VideoCapture(str(source)), cv2.VideoCapture(str(out))
            ok1, raw = a.read(); ok2, filtered = b.read(); a.release(); b.release()
            self.assertTrue(ok1 and ok2)
            # The high-frequency body texture is suppressed; an unrelated area survives.
            self.assertLess(cv2.Laplacian(filtered[:, :60], cv2.CV_64F).var(), cv2.Laplacian(raw[:, :60], cv2.CV_64F).var()*.1)
            self.assertLess(np.abs(raw[:, 110:].astype(float)-filtered[:, 110:].astype(float)).mean(), 15)
            bad = folder/'bad.mp4'
            with self.assertRaises(ValueError):
                w.sanitize_video(source, bad, lambda frames: {'policy':w.POLICY,'frames':[]})
            self.assertFalse(bad.exists())

    def test_blur_covers_the_whole_body_and_fades_out_around_it(self):
        try:
            import cv2
            import numpy as np
        except ImportError:
            self.skipTest('video integration dependencies are installed in the video job')
        frame = np.zeros((400, 400, 3), np.uint8)
        frame[::2] = 255
        output = w.blur_frame(frame, [[250, 250, 750, 750]])
        # No original stripe survives anywhere in the body box, corners included.
        body = output[100:300, 100:300].astype(int)
        self.assertLess(np.abs(np.diff(body, axis=0)).max(), 12)
        # The edge of the padding is rounded and gradual, and the rest is untouched.
        self.assertTrue((output[80, 80] == frame[80, 80]).all())
        self.assertTrue((output[:, :75] == frame[:, :75]).all())
        # A person cut off by the frame is covered up to its border.
        side = w.blur_frame(frame, [[0, 0, 1000, 300]])
        self.assertLess(np.abs(np.diff(side[:, :120].astype(int), axis=0)).max(), 12)

    def test_boxes_follow_a_person_between_observations(self):
        halfway = w.moving_boxes({1: [100, 100, 500, 200], 2: [0, 0, 50, 50]}, {1: [100, 200, 500, 300], 3: [600, 600, 700, 700]}, .5)
        self.assertEqual(halfway[0], [100, 135, 500, 265])
        # Seen on one side only: covered for the whole interval.
        self.assertEqual(halfway[1:], [[0, 0, 50, 50], [600, 600, 700, 700]])

    def test_local_analysis_blurs_the_tracked_person_only(self):
        try:
            import cv2
        except ImportError:
            self.skipTest('video integration dependencies are installed in the video job')
        class Clip:
            closed, count = False, 0
            def add(self, image, scene):self.count += 1
            def finish(self):return [{0: [0, 0, 1000, 450]}] * self.count
            def close(self):Clip.closed = True
        class Analyzer:
            def start_clip(self, deadline, expected):return Clip()
        with tempfile.TemporaryDirectory() as tmp:
            source, out = Path(tmp)/'source.mp4', Path(tmp)/'filtered.mp4'
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','testsrc2=size=160x96:rate=20:duration=1','-f','lavfi','-i','sine=frequency=440:duration=1','-c:v','libx264','-c:a','aac','-shortest',str(source)], check=True)
            self.assertEqual(w.sanitize_video(source, out, Analyzer())['frames'], 20)
            self.assertTrue(Clip.closed)
            a, b = cv2.VideoCapture(str(source)), cv2.VideoCapture(str(out))
            raw, filtered = a.read()[1], b.read()[1]; a.release(); b.release()
            self.assertLess(cv2.Laplacian(filtered[:, :60], cv2.CV_64F).var(), cv2.Laplacian(raw[:, :60], cv2.CV_64F).var()*.1)
            Clip.finish = lambda self: []
            with self.assertRaises(ValueError):
                w.sanitize_video(source, Path(tmp)/'bad.mp4', Analyzer())

    def test_longer_video_track_is_not_cut_at_audio_end(self):
        try:
            import cv2
        except ImportError:
            self.skipTest('video integration dependencies are installed in the video job')
        with tempfile.TemporaryDirectory() as tmp:
            source, out = Path(tmp)/'source.mp4', Path(tmp)/'filtered.mp4'
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','testsrc2=size=160x96:rate=20:duration=2','-f','lavfi','-i','sine=frequency=440:duration=1','-c:v','libx264','-c:a','aac',str(source)],check=True)
            def analyze(frames):
                return {'policy':w.POLICY,'frames':[{'index':i,'boxes':[[0,0,1000,450]]} for i in range(len(frames))]}
            result = w.sanitize_video(source,out,analyze)
            self.assertEqual(result['frames'],40)
            from video_mail import probe
            self.assertAlmostEqual(probe(out),probe(source),delta=.1)


if __name__ == '__main__':
    unittest.main()
