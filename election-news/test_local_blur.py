import unittest
import local_blur as b


def person(box, score, **extra):
    return {'box': box, 'score': score, **extra}


def track(frames, shifts=None):
    tracker = b.Tracker()
    for i, frame in enumerate(frames):
        tracker.add(frame['scene'], frame['people'], shifts[i] if shifts else (0, 0))
    return tracker.tracks


def decide(frames, shifts=None):
    return [list(boxes.values()) for boxes in b.decide(track(frames, shifts), len(frames))]


class LocalBlurDecisionTests(unittest.TestCase):
    def test_only_a_consistently_male_track_stays_visible(self):
        man, woman = (10, 10, 60, 160), (200, 10, 250, 160)
        frames = [{'scene': 0, 'people': [person(man, 4.0), person(woman, -3.0)]} for _ in range(5)]
        self.assertEqual(decide(frames), [[woman]] * 5)

    def test_doubt_blurs(self):
        box = (10, 10, 60, 160)
        # Weak evidence, unjudged looks, and a single look are all treated as doubt.
        self.assertEqual(decide([{'scene': 0, 'people': [person(box, 1.0)]} for _ in range(6)]), [[box]] * 6)
        self.assertEqual(decide([{'scene': 0, 'people': [person(box, None)]} for _ in range(6)]), [[box]] * 6)
        self.assertEqual(decide([{'scene': 0, 'people': [person(box, 2.6)]}]), [[box]])
        self.assertEqual(decide([{'scene': 0, 'people': [person(box, 5.0)]}]), [[]])

    def test_female_looks_inside_a_male_average_blur_the_whole_track(self):
        box = (10, 10, 60, 160)
        scores = [5, 5, 5, 5, -2, -2, 5, 5]
        frames = [{'scene': 0, 'people': [person(box, s)]} for s in scores]
        self.assertTrue(sum(scores) / len(scores) > b.CLEAR_SCORE)
        self.assertEqual(decide(frames), [[box]] * len(scores))

    def test_a_person_whose_face_was_never_read_needs_stronger_and_repeated_evidence(self):
        box = (10, 10, 60, 160)
        def judge(scores, faceless):
            return decide([{'scene': 0, 'people': [{'box': box, 'score': s, 'faceless': f}]} for s, f in zip(scores, faceless)])
        # The same body scores clear a person once a face was read, and blur one seen only from behind.
        self.assertEqual(judge([3.0] * 5, [False] * 5), [[]] * 5)
        self.assertEqual(judge([3.0] * 5, [True] * 5), [[box]] * 5)
        self.assertEqual(judge([3.0] * 5, [True, True, False, True, True]), [[]] * 5)
        # Body alone: only a strong average over more than one look.
        self.assertEqual(judge([4.5] * 3, [True] * 3), [[]] * 3)
        self.assertEqual(judge([5.5], [True]), [[box]])
        # An unjudged look carries no face information either way.
        self.assertEqual(judge([3.0, None, 3.0], [True, False, True]), [[box]] * 3)

    def test_one_extreme_look_cannot_clear_a_track(self):
        box = (10, 10, 60, 160)
        frames = [{'scene': 0, 'people': [person(box, s)]} for s in (40, 0.5, 0.5, 0.5)]
        self.assertEqual(decide(frames), [[box]] * 4)

    def test_tracks_follow_movement_and_stop_at_scene_cuts(self):
        frames = [{'scene': 0, 'people': [person((10 + 8 * i, 10, 60 + 8 * i, 160), 4.0)]} for i in range(4)]
        self.assertEqual(len(track(frames)), 1)
        # Same place after a cut is a different person until proven otherwise.
        frames.append({'scene': 1, 'people': [person((34, 10, 84, 160), -4.0)]})
        self.assertEqual(len(track(frames)), 2)
        self.assertEqual(decide(frames), [[], [], [], [], [(34, 10, 84, 160)]])

    def test_neighbours_who_look_different_are_never_joined(self):
        # The man leaves and the woman steps into his place: her looks must not hide in his track.
        box = (10, 10, 60, 160)
        frames = [{'scene': 0, 'people': [person(box, 5.0, vector=(1.0, 0.0))]} for _ in range(20)]
        frames += [{'scene': 0, 'people': [person(box, -4.0, vector=(0.0, 1.0))]} for _ in range(2)]
        self.assertEqual(len(track(frames)), 2)
        self.assertEqual(decide(frames), [[]] * 20 + [[box]] * 2)

    def test_tracks_follow_a_panning_camera(self):
        # Two people 60 pixels apart; the camera moves 55 pixels a sample.
        frames = [{'scene': 0, 'people': [person((300 - 55 * i, 10, 350 - 55 * i, 160), 5.0),
                                          person((360 - 55 * i, 10, 410 - 55 * i, 160), -4.0)]} for i in range(4)]
        found = track(frames, [(0, 0)] + [(-55, 0)] * 3)
        self.assertEqual(sorted(len(t['looks']) for t in found), [4, 4])
        self.assertEqual([len(x) for x in decide(frames, [(0, 0)] + [(-55, 0)] * 3)], [1] * 4)

    def test_a_blurred_person_stays_covered_while_the_detector_loses_them(self):
        frames = [{'scene': 0, 'people': [person((10, 10, 60, 160), -3.0)]}, {'scene': 0, 'people': []},
                  {'scene': 0, 'people': [person((30, 10, 80, 160), -3.0)]}]
        self.assertEqual(decide(frames)[1], [(20, 10, 70, 160)])

    def test_located_only_samples_are_not_counted_as_doubt(self):
        box = (10, 10, 60, 160)
        looks = [person(box, 4.0), person(box, None, skipped=True)] * 3
        self.assertEqual(decide([{'scene': 0, 'people': [x]} for x in looks]), [[]] * 6)
        self.assertEqual(decide([{'scene': 0, 'people': [looks[1]]}] * 4), [[box]] * 4)

    def test_one_mild_doubt_does_not_outweigh_a_clear_man(self):
        faces = [False] * 6
        self.assertTrue(b.track_is_clearly_male([4.0, 5.2, 2.2, 4.2, 3.8, -0.6], faces))
        # A strongly female look, a second doubt, or too few looks still blur.
        self.assertFalse(b.track_is_clearly_male([4.0, 5.2, 4.2, 4.2, 3.8, -2.4], faces))
        self.assertFalse(b.track_is_clearly_male([4.0, 5.2, 4.2, 4.2, -0.6, -0.6], faces))
        self.assertFalse(b.track_is_clearly_male([4.6, 4.4, -0.6], faces[:3]))

    def test_face_evidence_decides_how_much_is_enough(self):
        self.assertTrue(b.track_is_clearly_male([1.7] * 4, [False] * 4))
        self.assertFalse(b.track_is_clearly_male([1.7] * 4, [False, True, True, True]))
        self.assertFalse(b.track_is_clearly_male([3.3] * 4, [True] * 4))
        self.assertTrue(b.track_is_clearly_male([3.5] * 4, [True] * 4))

    def test_a_late_crowded_clip_is_classified_less_often(self):
        analyzer = type('A', (), {'workers': 1})()
        clip = b.ClipAnalysis(analyzer, b.time.monotonic() + 1000, expected=1000)
        clip.sizes = [(1, 1)] * 100
        clip._keep_pace()
        self.assertEqual(clip.thin, 1)
        clip.started -= 500
        clip.sizes *= 2
        clip._keep_pace()
        self.assertEqual(clip.thin, 4)
        clip.close()

    def test_policy_boxes_are_valid_and_cover_the_figure(self):
        self.assertEqual(b.to_policy_boxes({7: (64, 36, 320, 180)}, 640, 360), {7: [100, 100, 500, 500]})
        self.assertEqual(b.to_policy_boxes({0: (-5, -5, 700, 400)}, 640, 360), {0: [0, 0, 1000, 1000]})
        self.assertEqual(b.to_policy_boxes({0: (5, 5, 5.2, 9)}, 640, 360), {})
        crowd = {i: (i, 0, i + 5, 20) for i in range(0, 600, 10)}
        self.assertEqual(b.to_policy_boxes(crowd, 640, 360), {-1: [0, 0, 1000, 1000]})


if __name__ == '__main__':
    unittest.main()
