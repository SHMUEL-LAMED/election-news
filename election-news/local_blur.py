"""Free, on-runner replacement for the paid frame analysis used by women_blur.

Nothing leaves the GitHub runner and no AI service is called. Three small open models run on the CPU:

1. YOLOX-s finds every person in a sampled frame (full body, partial body, back view).
2. YuNet finds faces, so close-ups and people the body detector missed are still covered.
3. CLIP ViT-B/32 embeds each person (whole figure, and the head when it is large enough). A linear
   read-out of that embedding, trained on labelled pedestrians and faces, gives one number per look:
   how strongly the figure reads as male. The embedding sees hair, face, beard, head covering,
   clothing and build together.

One look is never trusted on its own. Looks are linked into a track per person inside a scene, and the
person stays visible only when the whole track reads as a man with a wide margin. Everything else is
blurred: women, girls, figures too small or too unclear to judge, and anyone the models disagree on.
A doubt always ends in a blur, never in a raw figure.
"""
import base64
import concurrent.futures
import hashlib
import json
import math
import os
import subprocess
import sys
import threading
import time
import urllib.request
from collections import deque
from pathlib import Path

POLICY = 'women-body-v1'
HERE = Path(__file__).resolve().parent

# Pinned files: a changed or truncated download is refused, and then no video is produced at all.
MODELS = {
    'person': ('https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_s.onnx',
               'c5c2d13e59ae883e6af3b45daea64af4833a4951c92d116ec270d9ddbe998063'),
    'face': ('https://huggingface.co/opencv/face_detection_yunet/resolve/main/face_detection_yunet_2023mar.onnx',
             '8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4'),
    'clip': ('https://huggingface.co/Xenova/clip-vit-base-patch32/resolve/main/onnx/vision_model.onnx',
             'fd6e1402a588279d1723c7534d4bcba5bc0b14b47dfab0e46f8c47b8270d7d40'),
}

# ---- decision rule (pure Python, covered by unit tests without any model) -------------------------
# Scores are log-odds that a look shows a male: 0 is undecided, positive is male, negative is female.
# Shares below were measured per look on labelled faces and pedestrians, shrunk and cropped like broadcast.
CLEAR_SCORE = 2.2        # average a track needs before its person may stay visible
CLEAR_SINGLE = 3.2       # a person judged once only needs much stronger evidence
# With a face in most looks, face and body are two witnesses that must agree: 1.6 passes about 75 men and
# 0.4 women in 100, against 62 and 0.1 at 2.2.
CLEAR_WITH_FACE = 1.6
# A person whose face was never read (back turned, far away, covered) is judged by the body alone, the
# weaker witness: 2.7 women in 100 pass 2.2, 0.4 pass 3.4. Several looks are required as well.
CLEAR_FACELESS = 3.4
FACELESS_LOOKS = 3
FEMALE_LOOK = -0.5       # a look this low counts as evidence of a woman
STRONG_FEMALE_LOOK = -2.0
MAX_FEMALE_SHARE = 0.12  # more than this share of such looks blurs the whole track
SCORE_CAP = 6.0          # one extreme look cannot outvote several ordinary ones
MIN_SIDE = 26            # pixels, in the analysed frame; smaller figures cannot be judged
MATCH_IOU = 0.25
SAME_PERSON = 0.6        # two looks less alike than this (cosine) are not the same person
MAX_GAP = 3              # samples a track may miss (occlusion) before a new track starts
MAX_CLASSIFIED = 24      # largest figures judged per frame; the rest are blurred unjudged
ANALYSIS_SHARE = 0.6     # part of a clip's time that analysis may take, before rendering
CROWD = 8                # more people than this are classified half as often
MAX_BOXES = 50


def iou(a, b):
    x0, y0, x1, y1 = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    inter = max(0, x1 - x0) * max(0, y1 - y0)
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


class Tracker:
    """Follows each person through a scene, one analysed frame at a time.

    Neighbours in a crowd overlap, and a panning camera slides one person onto the place of the next,
    so overlap alone mixes people up: a man then inherits the looks of the woman beside him. Boxes are
    first moved with the camera, and two looks that do not resemble each other are never joined.
    """

    def __init__(self):
        self.tracks, self.open, self.scene, self.index = [], [], None, -1

    def add(self, scene, people, shift=(0.0, 0.0)):
        self.index += 1
        index = self.index
        if scene != self.scene:
            self.scene, self.open = scene, []
        self.open = [t for t in self.open if index - t['last'] <= MAX_GAP]
        for track in self.open:
            x0, y0, x1, y1 = track['box']
            track['box'] = (x0 + shift[0], y0 + shift[1], x1 + shift[0], y1 + shift[1])
        pairs = []
        for p, person in enumerate(people):
            for t, track in enumerate(self.open):
                overlap = iou(person['box'], track['box'])
                if overlap < MATCH_IOU:
                    continue
                likeness = resemblance(person.get('vector'), track['vector'])
                if likeness is None:
                    likeness = SAME_PERSON
                elif likeness < SAME_PERSON:
                    continue
                pairs.append((overlap + likeness, p, t))
        taken_people, taken_tracks = set(), set()
        for _, p, t in sorted(pairs, reverse=True):
            if p in taken_people or t in taken_tracks:
                continue
            taken_people.add(p)
            taken_tracks.add(t)
            self._extend(self.open[t], index, people[p])
        for p, person in enumerate(people):
            if p not in taken_people:
                track = {'looks': [], 'vector': None}
                self._extend(track, index, person)
                self.open.append(track)
                self.tracks.append(track)

    @staticmethod
    def _extend(track, index, person):
        track['looks'].append((index, person['box'], person['score'], person.get('faceless', False), person.get('skipped', False)))
        track.update(box=person['box'], last=index)
        if person.get('vector') is not None:
            track['vector'] = person['vector']


def resemblance(a, b):
    return None if a is None or b is None else float(sum(x * y for x, y in zip(a, b)) if isinstance(a, (list, tuple)) else a @ b)


def track_is_clearly_male(scores, faceless=None):
    """scores: one entry per look, None when the figure could not be judged.

    faceless: per look, True when only the body was read. How much evidence is enough depends on how
    often the face was read.
    """
    judged = [max(-SCORE_CAP, min(SCORE_CAP, s)) for s in scores if s is not None]
    if not judged or len(judged) * 2 < len(scores):
        return False
    average = sum(judged) / len(judged)
    doubts = [s for s in judged if s <= FEMALE_LOOK]
    if len(doubts) > MAX_FEMALE_SHARE * len(judged):
        # One mildly doubtful look (a turned head, a blurred frame) does not outweigh a person who is
        # otherwise clear. A strongly female look, or a second doubt, always does.
        if len(doubts) > 1 or doubts[0] <= STRONG_FEMALE_LOOK or len(judged) < 5 or average < CLEAR_SCORE:
            return False
    if len(judged) < 2:
        return average >= CLEAR_SINGLE and not (faceless is not None and all(faceless))
    if faceless is None:
        return average >= CLEAR_SCORE
    faces = sum(1 for flag, s in zip(faceless, scores) if s is not None and not flag)
    if not faces:
        return len(judged) >= FACELESS_LOOKS and average >= CLEAR_FACELESS
    # The lower bar needs most looks to reach it, so that one very high look cannot carry the rest.
    steady = sorted(judged)[(len(judged) - 1) // 2] >= CLEAR_WITH_FACE
    return average >= (CLEAR_WITH_FACE if steady and faces >= 2 and faces * 2 >= len(judged) else CLEAR_SCORE)


def decide(tracks, count):
    """Returns, per frame, {track number: pixel box} of the people that must be blurred."""
    result = [{} for _ in range(count)]
    for number, track in enumerate(tracks):
        # Frames whose figures were only located, not classified, say nothing for or against.
        looks = [look for look in track['looks'] if not look[4]]
        if track_is_clearly_male([look[2] for look in looks], [look[3] for look in looks]):
            continue
        before = None
        for index, box, *_ in track['looks']:
            result[index][number] = box
            if before is not None:
                # The detector lost the person for a moment: keep them covered in between.
                for missing in range(before[0] + 1, index):
                    part = (missing - before[0]) / (index - before[0])
                    result[missing][number] = tuple(a + (b - a) * part for a, b in zip(before[1], box))
            before = (index, box)
    return result


def to_policy_boxes(boxes, width, height):
    """{track: pixel (x0, y0, x1, y1)} -> {track: [y0, x0, y1, x1] in 0..1000}, as women_blur expects."""
    output = {}
    for number, (x0, y0, x1, y1) in boxes.items():
        x0, x1 = max(0.0, min(width, x0)), max(0.0, min(width, x1))
        y0, y1 = max(0.0, min(height, y0)), max(0.0, min(height, y1))
        if x1 - x0 < 1 or y1 - y0 < 1:
            continue
        output[number] = [math.floor(y0 * 1000 / height), math.floor(x0 * 1000 / width),
                          min(1000, math.ceil(y1 * 1000 / height)), min(1000, math.ceil(x1 * 1000 / width))]
    # With an absurd crowd the frame is covered whole rather than partly.
    return output if len(output) <= MAX_BOXES else {-1: [0, 0, 1000, 1000]}


# ---- models ---------------------------------------------------------------------------------------
def model_path(name):
    url, digest = MODELS[name]
    folder = Path(os.environ.get('BLUR_MODEL_DIR') or Path.home() / '.cache' / 'news-blur-models')
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (name + '-' + digest[:16] + '.onnx')

    def valid():
        if not path.exists():
            return False
        check = hashlib.sha256()
        with path.open('rb') as stream:
            while block := stream.read(1 << 20):
                check.update(block)
        return check.hexdigest() == digest
    for attempt in range(3):
        if valid():
            return str(path)
        try:
            request = urllib.request.Request(url, headers={'User-Agent': 'news-blur/1'})
            partial = path.with_suffix('.part')
            with urllib.request.urlopen(request, timeout=120) as response, partial.open('wb') as output:
                while block := response.read(1 << 20):
                    output.write(block)
            partial.replace(path)
        except OSError:
            time.sleep(3 + attempt * 5)
    if valid():
        return str(path)
    path.unlink(missing_ok=True)
    raise ValueError('blur_model_unavailable: ' + name)


def runtime():
    """onnxruntime is installed on first use, so the workflow file needs no change to switch engines."""
    try:
        import onnxruntime
    except ImportError:
        subprocess.run([sys.executable, '-m', 'pip', 'install', '--quiet', '--disable-pip-version-check', 'onnxruntime==1.20.1'],
                       check=True, timeout=300, stdout=subprocess.DEVNULL)
        import onnxruntime
    return onnxruntime


class LocalAnalyzer:
    """Callable like the remote analyzer, plus analyze_samples() for whole-clip tracking."""

    def __init__(self, threads=None):
        import numpy as np
        import cv2
        ort = runtime()
        self.np, self.cv2 = np, cv2
        options = ort.SessionOptions()
        # Several frames at once on one thread each finish sooner than one frame spread over all cores.
        options.intra_op_num_threads = 1
        self.workers = threads or max(1, os.cpu_count() or 1)
        providers = ['CPUExecutionProvider']
        self.person = ort.InferenceSession(model_path('person'), options, providers=providers)
        self.clip = ort.InferenceSession(model_path('clip'), options, providers=providers)
        self.face_model = model_path('face')
        self.local = threading.local()  # OpenCV's face detector cannot be shared between threads
        probe = json.loads((HERE / 'gender_probe.json').read_text())
        self.weights = np.array(probe['weights'], dtype=np.float32)
        self.bias = float(probe['bias'])
        if self.weights.shape != (512,):
            raise ValueError('blur_probe_invalid')
        self.stats = {'frames': 0, 'people': 0, 'blurred': 0, 'clear': 0}

    # -- detection --
    def detect_people(self, image, threshold=0.25):
        np, cv2 = self.np, self.cv2
        size = 640
        height, width = image.shape[:2]
        ratio = min(size / height, size / width)
        resized = cv2.resize(image, (max(1, round(width * ratio)), max(1, round(height * ratio))), interpolation=cv2.INTER_LINEAR)
        canvas = np.full((size, size, 3), 114, dtype=np.uint8)
        canvas[:resized.shape[0], :resized.shape[1]] = resized
        blob = canvas.transpose(2, 0, 1)[None].astype(np.float32)
        output = self.person.run(None, {self.person.get_inputs()[0].name: blob})[0][0]
        grids, strides = [], []
        for stride in (8, 16, 32):
            side = size // stride
            xs, ys = np.meshgrid(np.arange(side), np.arange(side))
            grids.append(np.stack((xs, ys), 2).reshape(-1, 2))
            strides.append(np.full((side * side, 1), stride))
        grid, stride = np.concatenate(grids), np.concatenate(strides)
        centre = (output[:, :2] + grid) * stride
        extent = np.exp(np.clip(output[:, 2:4], -10, 10)) * stride
        score = output[:, 4] * output[:, 5]  # objectness x "person"
        keep = score >= threshold
        if not keep.any():
            return []
        centre, extent, score = centre[keep] / ratio, extent[keep] / ratio, score[keep]
        boxes = np.concatenate((centre - extent / 2, centre + extent / 2), 1)
        picked = cv2.dnn.NMSBoxes([[float(b[0]), float(b[1]), float(b[2] - b[0]), float(b[3] - b[1])] for b in boxes],
                                  [float(s) for s in score], threshold, 0.5)
        result = []
        for i in np.array(picked).reshape(-1):
            x0, y0, x1, y1 = boxes[i]
            x0, y0, x1, y1 = max(0.0, float(x0)), max(0.0, float(y0)), min(float(width), float(x1)), min(float(height), float(y1))
            if x1 - x0 >= 4 and y1 - y0 >= 4:
                result.append((x0, y0, x1, y1))
        return result

    def detect_faces(self, image, threshold=0.6):
        cv2 = self.cv2
        height, width = image.shape[:2]
        # Small broadcast frames are enlarged so that distant faces reach the detector's working size.
        scale = 2.0 if max(height, width) <= 480 else 1.0
        if scale != 1.0:
            image = cv2.resize(image, (round(width * scale), round(height * scale)), interpolation=cv2.INTER_CUBIC)
        key = image.shape[:2]
        faces = self.local.__dict__.setdefault('faces', {})
        if key not in faces:
            faces[key] = cv2.FaceDetectorYN.create(self.face_model, '', (key[1], key[0]), threshold, 0.3, 200)
        _, found = faces[key].detect(image)
        result = []
        for row in (found if found is not None else []):
            x, y, w, h = (float(v) / scale for v in row[:4])
            if w >= 6 and h >= 6:
                result.append((max(0.0, x), max(0.0, y), min(float(width), x + w), min(float(height), y + h)))
        return result

    # -- classification --
    def embed(self, crops):
        np, cv2 = self.np, self.cv2
        mean = np.array([0.48145466, 0.4578275, 0.40821073], dtype=np.float32)
        deviation = np.array([0.26862954, 0.26130258, 0.27577711], dtype=np.float32)
        batch = []
        for crop in crops:
            height, width = crop.shape[:2]
            ratio = 224 / max(height, width)
            resized = cv2.resize(crop, (max(1, round(width * ratio)), max(1, round(height * ratio))), interpolation=cv2.INTER_CUBIC)
            canvas = np.full((224, 224, 3), 124, dtype=np.uint8)
            top, left = (224 - resized.shape[0]) // 2, (224 - resized.shape[1]) // 2
            canvas[top:top + resized.shape[0], left:left + resized.shape[1]] = resized
            batch.append(((canvas[:, :, ::-1].astype(np.float32) / 255 - mean) / deviation).transpose(2, 0, 1))
        vectors = self.clip.run(['image_embeds'], {'pixel_values': np.stack(batch)})[0]
        return vectors / np.linalg.norm(vectors, axis=1, keepdims=True)

    def look(self, image, turn=0, thin=1):
        """One frame -> people with a box and a male score (None when the figure cannot be judged)."""
        height, width = image.shape[:2]
        bodies, faces = self.detect_people(image), self.detect_faces(image)
        people = [{'box': box, 'face': None} for box in bodies]
        for face in faces:
            fx, fy = (face[0] + face[2]) / 2, (face[1] + face[3]) / 2
            owners = [p for p in people if p['box'][0] <= fx <= p['box'][2] and p['box'][1] <= fy <= p['box'][3]]
            if owners:
                # The tightest surrounding body owns the face.
                owner = min(owners, key=lambda p: (p['box'][2] - p['box'][0]) * (p['box'][3] - p['box'][1]))
                if owner['face'] is None:
                    owner['face'] = face
                continue
            # A face without a detected body: assume the body under it so the whole figure is covered.
            w, h = face[2] - face[0], face[3] - face[1]
            people.append({'box': (max(0.0, fx - 1.6 * w), max(0.0, face[1] - 0.7 * h), min(float(width), fx + 1.6 * w), min(float(height), face[3] + 6.5 * h)),
                           'face': face})
        # Everyone is located every time. Classifying costs far more, and two looks a second say enough
        # (one a second in a crowd). The first look after a scene cut is always classified.
        if turn % ((2 if len(people) <= CROWD else 4) * thin):
            return [{'box': p['box'], 'score': None, 'skipped': True} for p in people]
        order = sorted(range(len(people)), key=lambda i: -(people[i]['box'][2] - people[i]['box'][0]) * (people[i]['box'][3] - people[i]['box'][1]))
        crops, owners = [], []
        for rank, i in enumerate(order):
            person = people[i]
            person['score'] = None
            x0, y0, x1, y1 = person['box']
            if rank >= MAX_CLASSIFIED or max(x1 - x0, y1 - y0) < MIN_SIDE:
                continue
            crops.append(image[int(y0):math.ceil(y1), int(x0):math.ceil(x1)])
            owners.append((i, 'body'))
            face = person['face']
            if face and min(face[2] - face[0], face[3] - face[1]) >= 14:
                w, h = face[2] - face[0], face[3] - face[1]
                hx0, hy0 = max(0, int(face[0] - 0.45 * w)), max(0, int(face[1] - 0.55 * h))
                hx1, hy1 = min(width, math.ceil(face[2] + 0.45 * w)), min(height, math.ceil(face[3] + 0.45 * h))
                crops.append(image[hy0:hy1, hx0:hx1])
                owners.append((i, 'head'))
        scores = {}
        vectors = self.embed(crops) if crops else []
        for (i, kind), vector in zip(owners, vectors):
            scores.setdefault(i, {})[kind] = float(vector @ self.weights + self.bias)
            if kind == 'body':
                people[i]['vector'] = vector
        for i, found in scores.items():
            body, head = found.get('body'), found.get('head')
            people[i]['faceless'] = head is None
            if head is None:
                people[i]['score'] = body
            elif min(body, head) <= FEMALE_LOOK:
                # Either view reading as a woman is enough.
                people[i]['score'] = min(body, head)
            else:
                people[i]['score'] = (body + head) / 2
        return [{'box': p['box'], 'score': p['score'], 'faceless': p.get('faceless', True), 'vector': p.get('vector')} for p in people]

    # -- interface used by women_blur.sanitize_video --
    def start_clip(self, deadline=None, expected=0):
        return ClipAnalysis(self, deadline, expected)

    def __call__(self, images):
        # Batch form of the remote analyzer: without the clip around them, the frames form one scene.
        clip = self.start_clip()
        try:
            for image in images:
                frame = self.cv2.imdecode(self.np.frombuffer(base64.b64decode(image), self.np.uint8), self.cv2.IMREAD_COLOR)
                if frame is None:
                    raise ValueError('frame_decode_failed')
                clip.add(frame, 0)
            answers = clip.finish()
        finally:
            clip.close()
        return {'policy': POLICY, 'frames': [{'index': i, 'boxes': list(b.values())} for i, b in enumerate(answers)]}


class ClipAnalysis:
    """Analyses sampled frames while the clip is still being read, several at a time.

    Only a few frames are in memory at once, so the length of a clip is limited by time alone.
    """

    def __init__(self, analyzer, deadline, expected=0):
        self.analyzer, self.deadline, self.expected = analyzer, deadline, expected
        self.started, self.thin, self.checked = time.monotonic(), 1, 0
        self.pool = concurrent.futures.ThreadPoolExecutor(analyzer.workers)
        self.pending, self.tracker, self.sizes, self.people = deque(), Tracker(), [], 0
        self.scene, self.since_cut, self.previous = None, 0, None

    def add(self, image, scene):
        if scene != self.scene:
            self.scene, self.since_cut, self.previous = scene, 0, None
        future = self.pool.submit(self.analyzer.look, image, self.since_cut, self.thin)
        self.pending.append((future, scene, self._camera_shift(image)))
        self.sizes.append((image.shape[1], image.shape[0]))
        self.since_cut += 1
        self._keep_pace()
        while len(self.pending) > 2 * self.analyzer.workers:
            self._collect()

    def _keep_pace(self):
        """A long crowded clip that would miss its deadline is classified less often instead of being lost.
        Everyone is still located in every sample, and whoever is judged too rarely stays blurred."""
        done = len(self.sizes)
        if self.deadline is None or not self.expected or done - self.checked < 40:
            return
        self.checked = done
        # The rest of the time is needed to render the clip.
        allowed = (self.deadline - self.started) * ANALYSIS_SHARE
        self.thin = 4 if (time.monotonic() - self.started) / allowed > done / self.expected else 1

    def _camera_shift(self, image):
        np, cv2 = self.analyzer.np, self.analyzer.cv2
        height, width = image.shape[:2]
        scale = 160 / max(height, width)
        small = cv2.resize(cv2.cvtColor(image, cv2.COLOR_BGR2GRAY), (max(16, round(width * scale)), max(16, round(height * scale))),
                           interpolation=cv2.INTER_AREA).astype(np.float32)
        previous, self.previous = self.previous, small
        if previous is None or previous.shape != small.shape:
            return (0.0, 0.0)
        (dx, dy), certainty = cv2.phaseCorrelate(previous, small, cv2.createHanningWindow(small.shape[::-1], cv2.CV_32F))
        # An unclear or implausible estimate is worse than assuming a still camera.
        if certainty < 0.2 or max(abs(dx), abs(dy)) > 40:
            return (0.0, 0.0)
        return (dx * width / small.shape[1], dy * height / small.shape[0])

    def _collect(self):
        if self.deadline is not None and time.monotonic() > self.deadline:
            raise ValueError('blur_analysis_budget_exceeded')
        future, scene, shift = self.pending.popleft()
        people = future.result()
        self.people += len(people)
        self.tracker.add(scene, people, shift)

    def finish(self):
        """Per sample, {track: policy box} for everyone who must be blurred."""
        while self.pending:
            self._collect()
        decided = decide(self.tracker.tracks, len(self.sizes))
        stats, blurred = self.analyzer.stats, sum(len(boxes) for boxes in decided)
        stats['frames'] += len(decided)
        stats['people'] += self.people
        stats['blurred'] += blurred
        stats['clear'] += max(0, self.people - blurred)
        return [to_policy_boxes(boxes, width, height) for boxes, (width, height) in zip(decided, self.sizes)]

    def close(self):
        self.pool.shutdown(wait=True, cancel_futures=True)
