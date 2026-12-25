"""Best-effort full-body blur; an analysis/encoding failure never returns raw video."""
import base64
import math
import subprocess
import tempfile
import time
from pathlib import Path

POLICY = 'women-body-v1'
BLUR_WORK_SIDE = 24
ANALYSIS_SIDE = 960  # figures in a crowd need more pixels than a 640-wide frame gives them


def padded_boxes(boxes, width, height):
    result = []
    for box in boxes:
        if len(box) != 4 or any(not isinstance(x, (float, int)) or not math.isfinite(x) for x in box):
            raise ValueError('invalid_blur_box')
        y0, x0, y1, x1 = box
        if not (0 <= x0 < x1 <= 1000 and 0 <= y0 < y1 <= 1000):
            raise ValueError('invalid_blur_box')
        # Cover hair, limbs and motion beyond the model's body boundary.
        px, py = max(8, (x1-x0)*width/1000*.12), max(8, (y1-y0)*height/1000*.10)
        result.append((max(0, int(x0*width/1000-px)), max(0, int(y0*height/1000-py)),
                       min(width, math.ceil(x1*width/1000+px)), min(height, math.ceil(y1*height/1000+py))))
    return result


def feather(region, core):
    """Opacity of the blur over a padded region: full over the whole body box, fading out with
    rounded corners inside the padding, so no hard rectangle is visible around the person."""
    import cv2
    import numpy as np
    (x0, y0, x1, y1), (cx0, cy0, cx1, cy1) = region, core
    def outside(low, high, core_low, core_high):
        # 0 over the body, rising to 1 at the padded edge; an edge cut by the frame stays covered.
        at = np.linspace(low, high, min(64, high-low), dtype=np.float32)
        before = (core_low-at)/max(1, core_low-low)
        after = (at-core_high)/max(1, high-core_high)
        return np.maximum(0, np.maximum(before, after))
    distance = np.hypot(outside(x0, x1, cx0, cx1)[None, :], outside(y0, y1, cy0, cy1)[:, None])
    fade = np.clip((1-distance)/.7, 0, 1)
    return cv2.resize(fade*fade*(3-2*fade), (x1-x0, y1-y0), interpolation=cv2.INTER_LINEAR)


def blur_frame(frame, boxes):
    import cv2
    if not boxes:return frame
    output = frame.copy()
    height, width = frame.shape[:2]
    for box, region in zip(boxes, padded_boxes(boxes, width, height)):
        x0, y0, x1, y1 = region
        pixels = output[y0:y1, x0:x1]
        if pixels.size:
            # Bound Gaussian kernel cost, preserving the blur radius in original pixels.
            # 24 working pixels leave no more detail than 48 did (measured) at about half the cost.
            h, w = pixels.shape[:2]
            sw, sh = min(w, BLUR_WORK_SIDE), min(h, BLUR_WORK_SIDE)
            small = cv2.resize(pixels, (sw, sh), interpolation=cv2.INTER_AREA)
            blurred = cv2.GaussianBlur(small, (0, 0), sigmaX=max(7,w/5)*sw/w, sigmaY=max(7,h/7)*sh/h)
            blurred = cv2.resize(blurred, (w,h), interpolation=cv2.INTER_CUBIC)
            core = (math.floor(box[1]*width/1000), math.floor(box[0]*height/1000), math.ceil(box[3]*width/1000), math.ceil(box[2]*height/1000))
            mask = feather(region, core)
            output[y0:y1, x0:x1] = cv2.blendLinear(blurred, pixels, mask, 1-mask)
    return output


def moving_boxes(now, following, part):
    """Boxes between two observations, each a {track: box}. A person seen in both is followed along
    the way; one seen in only one of them stays covered for the whole interval."""
    boxes = []
    for number, box in now.items():
        target = following.get(number)
        if target is None:
            boxes.append(box)
            continue
        # People do not move in straight lines: widen by a share of the distance covered.
        slack = [.15*abs(b-a) for a, b in zip(box, target)]
        at = [a+(b-a)*part for a, b in zip(box, target)]
        boxes.append([max(0, at[0]-slack[0]), max(0, at[1]-slack[1]), min(1000, at[2]+slack[2]), min(1000, at[3]+slack[3])])
    return boxes + [box for number, box in following.items() if number not in now]


def sanitize_video(source, destination, analyze, deadline_seconds=1500, analysis_source=None):
    import cv2
    import numpy as np
    started = time.monotonic()
    cap = cv2.VideoCapture(str(source))
    fps = cap.get(cv2.CAP_PROP_FPS)
    if not cap.isOpened() or not math.isfinite(fps) or fps <= 0:
        raise ValueError('video_decode_failed')
    width, height = int(cap.get(3)), int(cap.get(4))
    stride = max(1, round(fps/4))
    samples, scene, previous, frame_count, last = [], 0, None, 0, None
    # Optional sharper copy of the same clip, frame for frame: the analysis sees more detail than the
    # small file that is delivered. Boxes are relative, so they fit both. Where it ends early or cannot
    # be read, the delivered frame itself is analysed.
    detail = cv2.VideoCapture(str(analysis_source)) if analysis_source else None
    # A local analyzer works while the clip is read and follows each person through all of it.
    expected = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) / stride)
    local = analyze.start_clip(started + deadline_seconds, expected) if hasattr(analyze, 'start_clip') else None
    try:
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            # Use the exact delivered frame and aspect ratio, not a separately timed 20fps proxy.
            view = frame
            if detail is not None:
                detail_ok, sharp = detail.read()
                if detail_ok:
                    view = sharp
                else:
                    detail.release()
                    detail = None
            gray = cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), (64, 36))
            cut = previous is not None and np.mean(cv2.absdiff(gray, previous)) > 35
            if cut:
                scene += 1
            previous = gray
            if local and max(view.shape[:2])>ANALYSIS_SIDE:
                scale = ANALYSIS_SIDE/max(view.shape[:2])
                view = cv2.resize(view, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
            sampled = cut or frame_count % stride == 0
            if sampled and local:
                local.add(view, scene)
                samples.append({'frame': frame_count, 'scene': scene})
            elif sampled:
                encoded_ok, jpg = cv2.imencode('.jpg', view, [cv2.IMWRITE_JPEG_QUALITY, 85])
                if not encoded_ok:
                    raise ValueError('frame_encode_failed')
                samples.append({'frame': frame_count, 'scene': scene, 'image': base64.b64encode(jpg).decode()})
            last = view
            frame_count += 1
            # The remote service receives every sample from memory, which bounds the clip's length.
            if (len(samples) > 7200 and not local) or time.monotonic()-started > deadline_seconds:
                raise ValueError('blur_analysis_budget_exceeded')
        if not frame_count:
            raise ValueError('empty_video')
        if local:
            if samples[-1]['frame'] != frame_count-1:
                local.add(last, scene)
                samples.append({'frame': frame_count-1, 'scene': scene})
            answers = local.finish()
            if not isinstance(answers, list) or len(answers) != len(samples):
                raise ValueError('incomplete_blur_analysis')
            for sample, boxes in zip(samples, answers):
                if not isinstance(boxes, dict) or len(boxes) > 50:
                    raise ValueError('invalid_blur_analysis')
                padded_boxes(boxes.values(), width, height)
                sample['boxes'] = boxes
        elif samples[-1]['frame'] != frame_count-1:
            ok, jpg = cv2.imencode('.jpg', last)
            if not ok:
                raise ValueError('frame_encode_failed')
            samples.append({'frame': frame_count-1, 'scene': scene, 'image': base64.b64encode(jpg).decode()})
    finally:
        cap.release()
        if detail is not None:
            detail.release()
        if local:
            local.close()
    for start in range(0, 0 if local else len(samples), 8):
        if time.monotonic()-started > deadline_seconds:
            raise ValueError('blur_analysis_budget_exceeded')
        batch = samples[start:start+8]
        response = analyze([x['image'] for x in batch])
        frames = response.get('frames')
        if response.get('policy') != POLICY or not isinstance(frames, list) or len(frames) != len(batch):
            raise ValueError('incomplete_blur_analysis')
        by_index = {x.get('index'): x.get('boxes') for x in frames}
        if set(by_index) != set(range(len(batch))):
            raise ValueError('incomplete_blur_analysis')
        for index, sample in enumerate(batch):
            boxes = by_index[index]
            if not isinstance(boxes, list) or len(boxes) > 50:
                raise ValueError('invalid_blur_analysis')
            padded_boxes(boxes, width, height)
            sample['boxes'] = boxes
            del sample['image']
    cap = cv2.VideoCapture(str(source))
    command = ['ffmpeg', '-nostdin', '-v', 'error', '-f', 'rawvideo', '-pixel_format', 'bgr24', '-video_size', f'{width}x{height}',
               '-framerate', str(fps), '-i', 'pipe:0', '-i', str(source), '-map', '0:v:0', '-map', '1:a:0',
               '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '22',
               # Do not truncate the longer stream when a publisher has unequal
               # audio/video track durations. Every decoded video frame is still filtered.
               '-pix_fmt', 'yuv420p', '-c:a', 'copy', '-movflags', '+faststart', '-y', str(destination)]
    process = None
    try:
        with tempfile.TemporaryFile() as errors:
            process = subprocess.Popen(command, stdin=subprocess.PIPE, stderr=errors, stdout=subprocess.DEVNULL)
            current, index = 0, 0
            while True:
                ok, frame = cap.read()
                if not ok:
                    break
                while index+1 < len(samples) and samples[index+1]['frame'] <= current:
                    index += 1
                boxes = samples[index]['boxes']
                # Cover the movement between observations, without carrying masks over scene cuts.
                following = samples[index+1] if index+1 < len(samples) and samples[index+1]['scene'] == samples[index]['scene'] else None
                if local:
                    part = (current-samples[index]['frame'])/(following['frame']-samples[index]['frame']) if following else 0
                    boxes = moving_boxes(boxes, following['boxes'] if following else {}, part)
                elif following:
                    boxes = boxes + following['boxes']
                process.stdin.write(blur_frame(frame, boxes).tobytes())
                current += 1
                if time.monotonic()-started > deadline_seconds:
                    raise ValueError('blur_render_budget_exceeded')
            process.stdin.close()
            if process.wait(timeout=120) or current != frame_count:
                raise ValueError('blur_render_failed')
        return {'policy': POLICY, 'frames': frame_count, 'observations': len(samples)}
    except BaseException:
        if process and process.poll() is None:
            process.kill()
            process.wait()
        Path(destination).unlink(missing_ok=True)
        raise
    finally:
        cap.release()
