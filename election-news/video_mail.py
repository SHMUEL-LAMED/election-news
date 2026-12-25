#!/usr/bin/env python3
"""Hourly MP4 digest. Runs on GitHub's server; Google credentials stay in Cloudflare."""
import argparse
import contextlib
import concurrent.futures
import threading
from collections import deque
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
from zoneinfo import ZoneInfo
import collector as c

LIMIT = 16 * 1024 * 1024
LEGACY_LIMIT = 8 * 1024 * 1024
BLUR_ENDPOINT = None


def analyze_frames(endpoint, frames):
    try:
        return c.worker(endpoint, '/news-video/blur-frames', json.dumps({'frames':frames}).encode(), {'Content-Type':'application/json'})
    except urllib.error.HTTPError as error:
        # c.worker already consumed the response body and kept the server's reason on the error.
        reason = getattr(error, 'detail', '')
        if not reason:
            try:
                reason = json.loads(error.read(1024)).get('error', 'analysis_service_error')
            except (ValueError, TypeError, AttributeError):
                reason = 'analysis_service_error'
        raise ValueError('blur_analysis_failed: ' + str(reason)[:180]) from None


def cached_analyzer(endpoint):
    # One clip's validated observations survive full processing retries.
    cache = {}
    def analyze(frames):
        key = hashlib.sha256(json.dumps(frames).encode()).hexdigest()
        if key not in cache:
            result = analyze_frames(endpoint, frames)
            from women_blur import POLICY, padded_boxes
            observations = result.get('frames')
            if result.get('policy') != POLICY or not isinstance(observations, list) or len(observations) != len(frames):
                raise ValueError('incomplete_blur_analysis')
            if {x.get('index') for x in observations} != set(range(len(frames))):
                raise ValueError('incomplete_blur_analysis')
            for observation in observations:
                boxes = observation.get('boxes')
                if not isinstance(boxes, list) or len(boxes) > 50:
                    raise ValueError('invalid_blur_analysis')
                padded_boxes(boxes, 1000, 1000)
            cache[key] = result
        return cache[key]
    return analyze


LOCAL_ANALYZER = None


class ShortestFirst:
    """One clip is blurred at a time; of those waiting, the shortest goes next, so an hour-long
    programme does not hold back news clips that are ready to start."""
    def __init__(self):
        self.condition, self.waiting, self.busy = threading.Condition(), [], False

    @contextlib.contextmanager
    def take(self, duration):
        ticket = (duration, object())
        with self.condition:
            self.waiting.append(ticket)
            self.condition.wait_for(lambda: not self.busy and min(self.waiting, key=lambda t: t[0]) is ticket)
            self.waiting.remove(ticket)
            self.busy = True
        try:
            yield
        finally:
            with self.condition:
                self.busy = False
                self.condition.notify_all()


ANALYSIS_TURN = ShortestFirst()


def local_engine():
    # The free on-runner analyzer is the default; BLUR_ENGINE=remote restores the paid frame service.
    return os.environ.get('BLUR_ENGINE', 'local') != 'remote'


def frame_analyzer(endpoint):
    """The free on-runner analyzer when BLUR_ENGINE=local, otherwise the remote service."""
    global LOCAL_ANALYZER
    if not local_engine():
        return cached_analyzer(endpoint)
    if LOCAL_ANALYZER is None:
        from local_blur import LocalAnalyzer
        started = time.monotonic()
        LOCAL_ANALYZER = LocalAnalyzer()
        print('local_blur_ready', round(time.monotonic() - started), flush=True)
    return LOCAL_ANALYZER


# An hour covers the full programmes the publishers post; it must fit in BLUR_BUDGET.
MAX_BLUR_SECONDS = 3600
BLUR_BUDGET = 5400
# Seconds of blur work per second of video that a clip is certain to need. A clip is skipped only when
# even this rate cannot finish it in the time left, so long clips still get their turn while one that
# starts near the end of the run is skipped at once and retried next run.
BLUR_SECONDS_PER_VIDEO_SECOND = 0.5
def blur_fits(duration, available):
    return duration * BLUR_SECONDS_PER_VIDEO_SECOND <= available


def retryable_processing_error(error):
    text = str(error)
    return not ('budget_exceeded' in text or 'too_long' in text or 'blur_duration_mismatch' in text)


def retry_processing(operation, attempts=3, total_seconds=1500):
    deadline = time.monotonic() + total_seconds
    for attempt in range(1, attempts + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('blur_processing_budget_exceeded')
        try:
            return operation(remaining)
        except Exception as error:
            # Running out of time or a clip that is too long cannot succeed on a second try;
            # retrying only burns the time left for the other clips of this run.
            if not retryable_processing_error(error):
                raise
            delay = (30, 60)[min(attempt - 1, 1)] if "blur_provider_429" in str(error) else (2, 5)[min(attempt - 1, 1)]
            if attempt == attempts or deadline - time.monotonic() <= delay:
                raise
            print('blur_processing_retry', attempt + 1, 'of', attempts, flush=True)
            time.sleep(delay)


def video_inputs(url, depth=0):
    c.public_url(url)
    if depth > 4:
        raise ValueError('nested_playlist')
    if re.search(r'\.mpd(?:\?|$)', url, re.I):
        return c.dash_input(url), None
    if not re.search(r'\.m3u8(?:\?|$)', url, re.I):
        return url, None
    text = c.fetch(url).decode()
    if re.search(r'#EXT-X-KEY:(?![^\r\n]*METHOD=NONE)', text):
        raise ValueError('encrypted_media')
    lines = [x.strip() for x in text.splitlines() if x.strip()]
    variants = []
    audio = {}
    for index, line in enumerate(lines):
        if line.startswith('#EXT-X-MEDIA:') and 'TYPE=AUDIO' in line:
            group = re.search(r'GROUP-ID="([^"]+)"', line)
            uri = re.search(r'URI="([^"]+)"', line)
            if group and uri:
                audio[group[1]] = urllib.parse.urljoin(url, uri[1])
        if line.startswith('#EXT-X-STREAM-INF:') and index + 1 < len(lines):
            # Audio-only variants must never masquerade as video.
            if 'RESOLUTION=' not in line and not re.search(r'avc|hev|hvc|vp0?9|av01', line, re.I):
                continue
            bandwidth = re.search(r'BANDWIDTH=(\d+)', line)
            group = re.search(r'AUDIO="([^"]+)"', line)
            if bandwidth:
                resolution = re.search(r"RESOLUTION=\d+x(\d+)", line)
                variants.append((int(bandwidth[1]), urllib.parse.urljoin(url, lines[index + 1]), group[1] if group else None, int(resolution[1]) if resolution else 0))
    if variants:
        _, variant, group, _ = max(variants, key=lambda x: (x[3] <= 720, min(x[3], 720), x[0]))
        video, nested_audio = video_inputs(variant, depth + 1)
        return video, c.hls_input(audio[group]) if group in audio else nested_audio
    if '#EXT-X-STREAM-INF:' in text:
        raise ValueError('media_no_video')
    if '#EXT-X-ENDLIST' not in text:
        raise ValueError('live_media')
    for line in lines:
        if not line.startswith('#'):
            c.public_url(urllib.parse.urljoin(url, line))
        for uri in re.findall(r'URI="([^"]+)"', line):
            c.public_url(urllib.parse.urljoin(url, uri))
    return url, None


def probe(path):
    data = json.loads(subprocess.check_output(['ffprobe', '-v', 'error', '-show_streams', '-show_format', '-of', 'json', str(path)], timeout=30))
    if not any(x.get('codec_type') == 'video' for x in data.get('streams', [])):
        raise ValueError('media_no_video')
    if not any(x.get('codec_type') == 'audio' for x in data.get('streams', [])):
        raise ValueError('media_no_audio')
    duration = float(data.get('format', {}).get('duration', 0))
    if duration <= 0:
        raise ValueError('empty_video')
    return duration


def check_input(inputs, timeout):
    """Refuse a clip that can never be archived before spending minutes converting it."""
    try:
        result = subprocess.run(['ffprobe', '-v', 'error', *inputs, '-show_entries', 'format=duration:stream=codec_type', '-of', 'json'],
                                check=True, capture_output=True, timeout=timeout)
        info = json.loads(result.stdout)
        duration = float(info.get('format', {}).get('duration') or 0)
    except (subprocess.SubprocessError, ValueError, TypeError):
        return []  # Unknown is not a refusal: the conversion itself decides.
    if os.environ.get('BLUR_WOMEN') == '1' and duration > MAX_BLUR_SECONDS:
        raise ValueError('clip_too_long_for_blur')
    return [x.get('codec_type') for x in info.get('streams', [])]


def make_video(url, destination, deadline=None):
    downloaded = None
    # Never let one clip run past the job's overall budget.
    def budget(seconds):
        return seconds if deadline is None else max(1, min(seconds, deadline - time.monotonic()))
    if urllib.parse.urlsplit(url).hostname == 'www.youtube.com':
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        channel = query.get('channel_id', [''])[0]
        if channel and channel not in c.YOUTUBE_CHANNELS:
            raise ValueError('untrusted_publisher')
        downloaded = destination.with_suffix('.input.mp4')
        filters = '!is_live & !is_upcoming' + (' & channel_id = ' + channel if channel else '')
        subprocess.run([os.sys.executable, '-m', 'yt_dlp', '--no-playlist', '--no-warnings', '--socket-timeout', '20', '--js-runtimes', 'node', '--match-filter', filters, '-f', 'bestvideo[ext=mp4][height<=720]+bestaudio[ext=m4a]/best[ext=mp4][height<=720]/best', '--merge-output-format', 'mp4', '-o', str(downloaded), url], check=True, capture_output=True, timeout=budget(900))
        if not downloaded.exists():
            # yt-dlp exits successfully when its filter (live, upcoming, other channel) skips the video.
            raise ValueError('media_not_eligible')
        inputs, maps = ['-i', str(downloaded)], ['-map', '0:v:0', '-map', '0:a:0']
    else:
        video, audio = video_inputs(url)
        inputs = ['-user_agent', c.UA, '-rw_timeout', '30000000', '-protocol_whitelist', 'http,https,tcp,tls', '-i', video]
        streams = check_input(inputs, budget(60))
        if streams and not audio and 'audio' not in streams:
            raise ValueError('media_no_audio')
        if audio:
            inputs += ['-user_agent', c.UA, '-rw_timeout', '30000000', '-protocol_whitelist', 'http,https,tcp,tls', '-i', audio]
        maps = ['-map', '0:v:0', '-map', '1:a:0' if audio else '0:a:0']
    blur = os.environ.get('BLUR_WOMEN') == '1'
    try:
        subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', *inputs, *maps,
                        '-vf', 'scale=w=min(1280\\,iw):h=min(720\\,ih):force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1',
                        # OpenCV reads a frame sequence at one rate; preserve the full timeline
                        # by normalizing variable frame rate inputs before any blur analysis.
                        '-fps_mode', 'cfr', '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '22', '-pix_fmt', 'yuv420p',
                        '-c:a', 'aac', '-b:a', '128k', '-ac', '2', '-ar', '44100', '-movflags', '+faststart', '-y', str(destination)],
                       check=True, capture_output=True, timeout=budget(2400))
        duration = probe(destination)
        if blur:
            if duration > MAX_BLUR_SECONDS:
                raise ValueError('clip_too_long_for_blur')
            if not BLUR_ENDPOINT and not local_engine():
                raise ValueError('blur_service_missing')
            from women_blur import sanitize_video
            filtered = destination.with_suffix('.filtered.mp4')
            def process(remaining):
                analyze = frame_analyzer(BLUR_ENDPOINT)
                sanitize_video(destination, filtered, analyze, deadline_seconds=remaining)
                if hasattr(analyze, 'stats'):
                    print('local_blur_totals', json.dumps(analyze.stats), flush=True)
                filtered_duration = probe(filtered)
                if abs(filtered_duration-duration) > .3:
                    print('blur_duration_mismatch', round(duration,3), round(filtered_duration,3), flush=True)
                    raise ValueError('blur_duration_mismatch')
                filtered.replace(destination)
            with ANALYSIS_TURN.take(duration):
                available = budget(BLUR_BUDGET)
                if not blur_fits(duration, available):
                    print('blur_deferred_no_time', round(duration), round(available), flush=True)
                    raise ValueError('blur_time_budget_exceeded')
                print('filter_start', destination.name, round(duration), flush=True)
                retry_processing(process, total_seconds=available)
        return duration
    finally:
        if downloaded:
            downloaded.unlink(missing_ok=True)



def recover_video(key, media, destination, deadline):
    # Refresh expiring publisher media URLs, retaining the exact article/media index.
    article_url, separator, index_text = key.partition('#media=')
    media_index = int(index_text) if separator else 0
    for attempt in range(3):
        if time.monotonic() >= deadline:
            raise TimeoutError('video_download_budget_exceeded')
        try:
            return make_video(media, destination, deadline=deadline)
        except Exception as error:
            expired = c.error_code(error) in ('http_403', 'http_404', 'media_http_403', 'media_http_404')
            if attempt == 2 or not (expired or c.transient_download_error(error)):
                raise
            delay = (2, 5)[attempt]
            if deadline - time.monotonic() <= delay:
                raise
            print('video_download_retry', c.source(article_url), attempt + 2, flush=True)
            time.sleep(delay)
            try:
                # A cached Israeli catalog can contain the very URL that just expired.
                # Refresh its own article rather than downloading that cached URL again.
                if c.source(article_url) == 'kan':
                    c.KAN_PAGES.pop(c.canonical(article_url), None)
                _, refreshed = c.article(article_url)
                if media_index < len(refreshed) and refreshed[media_index]:
                    media = refreshed[media_index]
            except Exception as refresh_error:
                # A failed refresh must not discard the still usable original URL.
                print('video_refresh_failed', c.source(article_url), c.error_code(refresh_error), flush=True)

def fit_archive_video(source, destination):
    duration = probe(source)
    subprocess.run(['ffmpeg','-nostdin','-v','error','-i',str(source),'-map','0:v:0','-map','0:a:0','-c','copy','-movflags','+faststart','-y',str(destination)],check=True,capture_output=True,timeout=180)
    if not 0 < destination.stat().st_size or abs(probe(destination)-duration)>.3:
        raise ValueError('whole_archive_video_invalid')


def split_digest(clips, folder, legacy=False):
    # New batches: one complete MP4 per clip. Old pending manifests retain their
    # original segment layout so retries cannot overwrite a different file.
    for index, clip in enumerate(clips):
        if not legacy:
            fit_archive_video(clip, folder / ('part-%03d-000.mp4' % index))
        else:
            subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-i', str(clip), '-map', '0:v:0', '-map', '0:a:0', '-c', 'copy',
                            '-f', 'segment', '-segment_time', '300', '-reset_timestamps', '1', '-segment_format_options', 'movflags=+faststart', '-y', str(folder / ('part-%03d-%%03d.mp4' % index))], check=True, capture_output=True, timeout=180)
    parts = sorted(folder.glob('part-*.mp4'))
    if not parts:
        raise ValueError('no_video_parts')
    for part in parts:
        if not 0 < part.stat().st_size or (legacy and part.stat().st_size > LEGACY_LIMIT):
            raise ValueError('video_part_too_large')
        probe(part)
    return parts


def part_item_index(part, number, items):
    match = re.fullmatch(r'part-(\d+)-(\d+)\.mp4', part.name)
    index = int(match[1]) if match else number
    if index >= len(items):
        raise ValueError('part_article_mapping_missing')
    return index


CHANNEL_FOLDERS = {'kan': 'כאן 11', 'n12': 'חדשות 12', 'reshet': 'חדשות 13', 'c14': 'ערוץ 14', 'i24': 'i24NEWS', 'ynet': 'ynet', 'kikar': 'כיכר השבת', 'inn': 'ערוץ 7'}


def part_channels(parts, items):
    # The Drive archive files each part under its day and then its channel.
    channels = []
    for number, part in enumerate(parts):
        index = part_item_index(part, number, items)
        channels.append(CHANNEL_FOLDERS.get(c.source(items[index]['id']), 'אחר'))
    return channels


def part_titles(parts, items):
    titles = []
    for number, part in enumerate(parts):
        match = re.fullmatch(r'part-(\d+)-(\d+)\.mp4', part.name)
        index = part_item_index(part, number, items)
        title = items[index]['title']
        siblings = [x for x in parts if x.name.startswith('part-%03d-' % index)]
        if len(siblings) > 1:
            title += ' — חלק %d מתוך %d' % (int(match[2])+1, len(siblings))
        titles.append(title)
    return titles


def eligible(date, state, now=None):
    now = now or dt.datetime.now(dt.timezone.utc)
    value = c.publication_time(date)
    if not value or value > now + dt.timedelta(minutes=10):
        return False
    if state.get('lastSentAt'):
        cutoff = now - dt.timedelta(days=1)
    else:
        cutoff = now.astimezone(ZoneInfo('Asia/Jerusalem')).replace(hour=0, minute=0, second=0, microsecond=0)
    return value >= cutoff


def postprocess_archive(mail, budget=900):
    """Originals are already durable; failures leave the queue for a later run."""
    from women_blur import sanitize_video
    started = time.monotonic()
    try:
        queue = c.worker(mail, '/news-video/post-blur').get('items', [])
    except Exception as error:
        print('post_blur_queue_failed', c.error_code(error), flush=True)
        return
    for item in queue[:3]:
        remaining = budget - (time.monotonic() - started)
        if remaining < 45:
            break
        try:
            with tempfile.TemporaryDirectory() as tmp:
                source, output = Path(tmp)/'source.mp4', Path(tmp)/'blurred.mp4'
                route = '/news-video/post-blur/%s/%d' % (item['batch'], item['part'])
                source.write_bytes(c.fetch(mail + route, {'Authorization': 'Bearer ' + c.authorization(mail)}))
                if hashlib.sha256(source.read_bytes()).hexdigest() != item['rawHash']:
                    raise ValueError('archive_source_changed')
                duration = probe(source)
                analyze = frame_analyzer(mail)
                retry_processing(lambda seconds: sanitize_video(source, output, analyze, deadline_seconds=seconds), total_seconds=min(remaining, 900))
                if output.stat().st_size > LIMIT:
                    compressed = output.with_suffix('.compressed.mp4')
                    fit_archive_video(output, compressed)
                    compressed.replace(output)
                if abs(probe(output) - duration) > .3 or not 0 < output.stat().st_size <= LIMIT:
                    raise ValueError('post_blur_output_invalid')
                result = c.worker(mail, route, output.read_bytes(), {'Content-Type': 'video/mp4', 'X-News-Filter': 'women-body-v1', 'X-Original-SHA256': item['rawHash']})
                if not result.get('ok'):
                    raise ValueError('replacement_not_confirmed')
                print('post_blur_replaced', result.get('id'), flush=True)
        except Exception as error:
            print('post_blur_deferred', c.error_code(error), flush=True)
            try:
                c.worker(mail, '/news-video/post-blur/defer', json.dumps({'key': item['key']}).encode(), {'Content-Type': 'application/json'})
            except Exception:
                pass


def upload_archive(endpoint, batch, number, path):
    headers={'Content-Type':'video/mp4', **({'X-News-Filter':'women-body-v1'} if os.environ.get('BLUR_WOMEN') == '1' else {})}
    route='/news-video/part/%s/%d' % (batch['id'], number)
    size=path.stat().st_size
    if size <= LIMIT:
        return c.worker(endpoint, route, path.read_bytes(), headers)
    digest=hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(4*1024*1024), b''):digest.update(block)
    route='/news-video/resumable/%s/%d' % (batch['id'], number)
    meta=json.dumps({'size':size,'sha256':digest.hexdigest()}).encode()
    state=c.worker(endpoint, route+'/start', meta, {**headers,'Content-Type':'application/json'})
    if state.get('ok') and 'offset' not in state:return state
    offset=state['offset']
    retries=0
    with path.open('rb') as stream:
        while offset < size:
            stream.seek(offset)
            chunk=stream.read(4*1024*1024)
            try:
                result=c.worker(endpoint, route, chunk, {**headers,'X-Upload-Offset':str(offset)})
            except urllib.error.HTTPError as error:
                retries+=1
                if error.code!=409 or retries>3:raise
                time.sleep(65)
                result=c.worker(endpoint, route+'/start', meta, {**headers,'Content-Type':'application/json'})
                if result.get('offset')==offset:continue
            if 'offset' not in result:return result
            next_offset=result['offset']
            if not offset < next_offset <= size:raise ValueError('upload_offset_invalid')
            offset=next_offset
    raise ValueError('upload_completion_missing')


def archive_ready(mail, clip, item):
    # The bridge permits only one pending manifest. Retry the same ID, not a new batch.
    with tempfile.TemporaryDirectory(dir=clip.parent) as temp:
        parts = split_digest([clip], Path(temp))
        if len(parts) != 1:
            raise ValueError('expected_whole_video')
        body = json.dumps({'items':[item], 'parts':1, 'partTitles':part_titles(parts,[item]),
                           'partChannels':part_channels(parts,[item]), 'partItemIndices':[0]},
                          ensure_ascii=False).encode()
        batch = None
        for attempt in range(3):
            try:
                if batch is None:
                    batch = c.worker(mail, '/news-video/start', body, {'Content-Type':'application/json'})
                if batch.get('delivery', 'drive-only') != 'drive-only':
                    raise ValueError('drive_only_required')
                result = upload_archive(mail, batch, 1, parts[0])
                if result.get('ok') and not result.get('staged') and (result.get('archived') or result.get('existing') or result.get('complete') or str(result.get('gmailId','')).startswith('drive:')):
                    print('video_archived', c.source(item['id']), flush=True)
                    return
                raise ValueError('archive_not_confirmed')
            except Exception:
                if attempt == 2:
                    raise
                time.sleep(5 if attempt == 0 else 65)
                state = c.worker(mail, '/news-video/state')
                if any(entry['id'] == item['id'] for entry in state.get('sent', [])):
                    return


class FairDownloads:
    """Dispatch available items from the least-served publisher first."""
    def __init__(self):
        self.condition=threading.Condition()
        self.queues={}
        self.served={}
        self.total=0
        self.closed=False

    def add(self, entry):
        kind=c.source(entry[1])
        with self.condition:
            self.queues.setdefault(kind,deque()).append((self.total,entry))
            self.total+=1
            self.condition.notify()

    def take(self):
        with self.condition:
            while not any(self.queues.values()) and not self.closed:
                self.condition.wait()
            available=[kind for kind,queue in self.queues.items() if queue]
            if not available:return None
            kind=min(available,key=lambda k:self.served.get(k,0))
            self.served[kind]=self.served.get(kind,0)+1
            return self.queues[kind].popleft()

    def close(self):
        with self.condition:
            self.closed=True
            self.condition.notify_all()

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--endpoint', required=True)
    parser.add_argument('--mail-endpoint', required=True)
    parser.add_argument('--check-only', action='store_true')
    parser.add_argument('--check-blur', action='store_true')
    args = parser.parse_args()
    endpoint, mail = args.endpoint.rstrip('/'), args.mail_endpoint.rstrip('/')
    global BLUR_ENDPOINT
    BLUR_ENDPOINT = mail
    c.ENDPOINT = endpoint
    state = c.worker(mail, '/news-video/state')
    if state.get('requireWomenBlur'):
        # The server accepts filtered files only, so every clip is blurred before it is uploaded.
        os.environ['BLUR_WOMEN'] = '1'
    print('mail_server_ready', flush=True)
    if args.check_blur:
        from women_blur import sanitize_video
        with tempfile.TemporaryDirectory() as tmp:
            source, output = Path(tmp)/'test.mp4', Path(tmp)/'test-filtered.mp4'
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','color=c=blue:s=160x96:r=20:d=1','-f','lavfi','-i','sine=frequency=440:duration=1','-c:v','libx264','-c:a','aac','-shortest',str(source)],check=True)
            analyze = frame_analyzer(mail) if local_engine() else (lambda frames: analyze_frames(mail, frames))
            result=retry_processing(lambda remaining: sanitize_video(source, output, analyze, deadline_seconds=remaining))
            if abs(probe(output)-probe(source))>.3:
                raise ValueError('blur_duration_mismatch')
            print('blur_provider_verified', result['frames'], 'frames; no upload or email', flush=True)
        return
    if args.check_only:
        return
    # Recover earlier mailed videos before contacting publishers again.
    cursor = ''
    for _ in range(4):
        try:
            archived = c.worker(mail, '/news-video/backfill', json.dumps({'pageToken': cursor}).encode(), {'Content-Type': 'application/json'})
            if not archived.get('ok'):raise ValueError('drive_backfill_not_confirmed')
        except Exception as error:
            print('::warning::archive_backfill_deferred',c.error_code(error),flush=True)
            break
        print('drive_backfill', archived.get('archived', 0), 'files', flush=True)
        if not archived.get('more'):
            break
        cursor = archived.get('pageToken', '')
    if state.get('requireWomenBlur') or os.environ.get('POST_BLUR') == '1':
        os.environ['BLUR_WOMEN'] = '1'
    pending = state.get('pending')
    if pending:
        candidates = {x['id'].split('#')[0]: x['title'] for x in pending['items']}
        pinned = {x['id']: (i, x) for i, x in enumerate(pending['items'])}
        required = set(pinned)
        resume_whole = pending.get('parts') == len(pending['items']) and pending.get('partItemIndices',list(range(len(pending['items'])))) == list(range(len(pending['items'])))
        if resume_whole:
            staged=set(pending.get('stagedParts',[]))|set(pending.get('sent',[]))
            required={key for key,(index,_) in pinned.items() if index+1 not in staged}
        if any(c.source(url)=='kan' for url in candidates):
            c.kan_index()
        # discover() is skipped here, so restore the pinned YouTube feed entries from the batch itself.
        for x in pending['items']:
            if urllib.parse.urlsplit(x['id']).hostname == 'www.youtube.com' and c.source(x['id']):
                c.YOUTUBE_ITEMS[c.canonical(x['id'])] = x['title']
                c.PUBLICATION_DATES[c.canonical(x['id'])] = x['publishedAt']
    else:
        news = c.worker(endpoint, '/collector/state')
        c.RESHET_ITEMS.update(news.get('reshet_items', {}))
        candidates = c.discover(video_only=True)
        required = None
        resume_whole = False
    sent = {x['id'] for x in state.get('sent', [])}
    items, clips, failures = [], [], 0
    source_failures = {}
    start = time.monotonic()
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        # Resolve metadata first. Downloads run in original chronological order.
        # Independent publishers cannot block each other. One queue per source
        # preserves the failure limit and keeps shared publisher metadata ordered.
        groups={}
        for url in c.fair_candidates(candidates):groups.setdefault(c.source(url),[]).append(url)
        def resolve_source(entry):
            kind,urls=entry;found=[];failed=0; consecutive=0; rejected=0; unexpected=0
            for url in urls:
                if time.monotonic()-start>1800 or consecutive>=4:break
                try:
                    title,media=c.article(url)
                    consecutive=0
                    if not c.appropriate(title):continue
                    date=c.PUBLICATION_DATES[c.canonical(url)]
                    if not pending and not eligible(date,state):continue
                    for index,video in enumerate(media):
                        if video is None:
                            # Missing player metadata is a real unresolved item, not
                            # a text-only article. Keep scanning other videos and report it.
                            failed+=1;unexpected+=1
                            print('video_metadata_unresolved',kind,index,flush=True)
                        key=url+('#media='+str(index) if index else '')
                        if video and key not in sent and (required is None or key in required):
                            entry = (date,key,title,video)
                            if pending:
                                found.append(entry)
                            else:
                                with guard:
                                    if key not in queued:
                                        queued.add(key)
                                        tasks.add(entry)
                except Exception as error:
                    reason=c.error_code(error)
                    if not pending and reason in ('stale_or_missing_publication_date','not_public_or_old','not_election_article','content_not_allowed','http_404','http_410'):
                        rejected+=1
                        continue
                    failed+=1
                    consecutive+=1
                    if c.publisher_blocked(reason):record(kind,'blocked')
                    else:unexpected+=1
                    print('video_source_failed',kind,reason,flush=True)
            print('scan_summary',kind,'rejected',rejected,'errors',failed,flush=True)
            return kind,found,failed,unexpected
        outcomes = {'rejected': 0, 'blocked': 0, 'postponed': 0, 'failed': 0}
        blocked_sources = set()
        outcome_lock = threading.Lock()
        def record(kind, outcome):
            with outcome_lock:
                outcomes[outcome] += 1
                if outcome == 'blocked':
                    blocked_sources.add(kind)
        def download(entry):
            index,(date,key,title,video)=entry
            if time.monotonic()-start>5400:
                record(c.source(key),'postponed')
                return None
            path=folder/('clip-%03d.mp4'%index)
            try:
                print('video_started',c.source(key),index,flush=True)
                duration=recover_video(key,video,path,deadline=start+6000)
                print('video_ready',c.source(key),round(duration),flush=True)
                return path,pinned[key][1] if pending else {'id':key,'title':title[:600],'publishedAt':date}
            except Exception as error:
                code=c.error_code(error)
                record(c.source(key),'rejected' if code in c.UNSUPPORTED_MEDIA else 'blocked' if c.publisher_blocked(code)
                       else 'postponed' if code=='blur_time_budget_exceeded' else 'failed')
                print('video_download_failed',c.source(key),code,flush=True)
                return None
        if not pending:
            guard, bridge = threading.Lock(), threading.Lock()
            queued, tasks = set(), FairDownloads()
            def deliver(entry):
                ready = download(entry)
                if not ready:
                    return False
                path, item = ready
                try:
                    with bridge:
                        archive_ready(mail, path, item)
                    return True
                except Exception as error:
                    print('::warning::archive_upload_deferred', c.error_code(error), flush=True)
                    record(c.source(item['id']), 'failed')
                    return False
                finally:
                    path.unlink(missing_ok=True)
            def consume():
                confirmed=0
                while True:
                    entry=tasks.take()
                    if entry is None:return confirmed
                    confirmed+=bool(deliver(entry))
            # Keep workers busy immediately, but do not queue every video from
            # a fast publisher ahead of all the others.
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as downloads:
                workers=[downloads.submit(consume) for _ in range(2)]
                try:
                    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                        stats = list(pool.map(resolve_source,groups.items()))
                finally:
                    tasks.close()
                count=sum(worker.result() for worker in workers)
            errors = sum(x[2] for x in stats)
            print('drive_complete',count,'confirmed',tasks.total-count,'deferred',errors,'source_errors',flush=True)
            if os.environ.get('POST_BLUR') == '1':
                postprocess_archive(mail)
            if not candidates:raise SystemExit('drive_discovery_failed: no candidates from any source')
            print('drive_outcomes',json.dumps(outcomes),flush=True)
            unexpected = sum(x[3] for x in stats)
            if outcomes['failed'] or (unexpected and not count):
                raise SystemExit('drive_incomplete: retry unconfirmed items')
            if blocked_sources:
                # A publisher refusing GitHub's servers is reported, not failed: the next run
                # retries. When no publisher at all could be read, the run does fail.
                print('::warning::publishers_blocked: %s; will retry next run' % ', '.join(sorted(blocked_sources)), flush=True)
                if not count and blocked_sources >= set(groups):
                    raise SystemExit('drive_incomplete: every publisher refused this server')
            return
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            results=list(pool.map(resolve_source,groups.items()))
        resolved=[]
        for kind,found,failed,_ in results:
            resolved.extend(found);source_failures[kind]=failed;failures+=failed
        order = (lambda x: pinned[x[1]][0]) if pending else (lambda x: (c.publication_time(x[0]), x[1]))
        # Two downloads can overlap; the shared local analysis engine remains serialized.
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            for result in pool.map(download,enumerate(sorted(resolved,key=order))):
                if result is None:failures+=1
                else:
                    path,item=result;clips.append(path);items.append(item)
        if pending and not resume_whole and {x['id'] for x in items} != required:
            raise SystemExit('pending_digest_incomplete: retry retained batch on next run')
        if not clips:
            if os.environ.get('POST_BLUR') == '1':
                postprocess_archive(mail)
            if failures:
                # News sites often refuse GitHub's servers for a while (login or
                # region checks). Nothing was marked sent, so the next scheduled
                # run retries the same clips; report it without failing the run.
                blocked = ', '.join(['total=%d' % failures] + ['%s=%d' % x for x in sorted(source_failures.items())])
                print('::warning::no_video_collected: source failures (%s); no email sent, will retry next run' % blocked, flush=True)
                return
            print('no_new_videos', flush=True)
            return
        if resume_whole:
            batch=pending
            numbered=[]
            for clip,item in zip(clips,items):
                index=pinned[item['id']][0]
                path=folder/('part-%03d-000.mp4'%index)
                fit_archive_video(clip,path)
                numbered.append((index+1,path))
            parts=[p for _,p in numbered]
        else:
            parts = split_digest(clips, folder, legacy=True) if pending and pending.get("parts", 0)>len(items) else split_digest(clips, folder)
            batch = c.worker(mail, '/news-video/start', json.dumps({'items': items, 'parts': len(parts), 'partTitles': part_titles(parts, items), 'partChannels': part_channels(parts, items), 'partItemIndices': [part_item_index(part, i, items) for i, part in enumerate(parts)]}, ensure_ascii=False).encode(), {'Content-Type': 'application/json'})
            numbered=list(enumerate(parts,1))
        result = {}
        for number, part in numbered:
            if number in batch.get('sent', []):
                continue
            # Transport retries use a stable MIME Message-ID and server receipts.
            for attempt in range(3):
                try:
                    result = upload_archive(mail, batch, number, part)
                    if not result.get('ok'):
                        raise ValueError('email_not_confirmed')
                    print('video_archived' if result.get('archived') else ('video_emailed' if result.get('gmailId') else 'video_staged'), number, len(parts), result.get('gmailId', ''), flush=True)
                    break
                except Exception as error:
                    if attempt == 2:
                        failures+=1
                        print('::warning::archive_upload_deferred',number,c.error_code(error),flush=True)
                        break
                    time.sleep(5 if attempt==0 else 15)
        # The server reads its own records back with up to a minute's delay, so the last part can
        # be answered "staged" although every file is stored. Asking again settles the batch now
        # instead of leaving it for a later run, which would need every source to be reachable again.
        for _ in range(2):
            if not parts or not result.get('staged'):
                break
            time.sleep(65)
            result = upload_archive(mail, batch, numbered[-1][0], parts[-1])
            print('video_archived' if result.get('archived') else 'video_staged', len(parts), len(parts), flush=True)
        if os.environ.get('POST_BLUR') == '1':
            postprocess_archive(mail)
        print('video_digest_complete', len(items), 'clips', 0 if batch.get('delivery') == 'drive-only' else (1 if batch.get('delivery') == 'single-email' else len(parts)), 'emails', len(parts), 'attachments', failures, 'source_failures', flush=True)


if __name__ == '__main__':
    main()
