"""Read-only Israeli news-13 catalog. No credentials or arbitrary URLs."""
import concurrent.futures
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urljoin, urlsplit
import collector

LISTINGS = ('/news/politics/politics/', '/tags/survey/')
LOCK = threading.Lock()
CACHE = None
CACHE_TIME = 0

def scan(path):
    items = {}
    for x in collector.walk(collector.reshet_data('https://13tv.co.il'+path).get('Content', {})):
        title = x.get('title')
        date = x.get('publishDate')
        video = x.get('video') or {}
        entry = video.get('kalturaId') if isinstance(video, dict) else None
        if not isinstance(title, str) or not collector.collectible(title) or not collector.appropriate(title) or not collector.recent(date):
            continue
        if not isinstance(entry, str) or not re.fullmatch(r'[A-Za-z0-9_]+', entry) or not isinstance(x.get('link'), str):
            continue
        url = urljoin('https://13tv.co.il', x['link'])
        u = urlsplit(url)
        if u.hostname not in ('13tv.co.il', 'www.13tv.co.il') or not re.search(r'/news/.+\d{5,}', u.path):
            continue
        items[collector.canonical(url)] = {'title': collector.clean(title), 'publishDate': date, 'video': {'kalturaId': entry}}
    return items

def catalog():
    global CACHE, CACHE_TIME
    with LOCK:
        if CACHE is not None and time.monotonic()-CACHE_TIME < 120:
            return CACHE
        items, errors = {}, []
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            jobs = {pool.submit(scan,p): p for p in LISTINGS}
            for job in concurrent.futures.as_completed(jobs):
                try: items.update(job.result())
                except Exception as error: errors.append({'source': jobs[job], 'error': collector.error_code(error)})
        result = {'source':'reshet','items':items,'errors':errors}
        if len(errors) < len(LISTINGS):
            CACHE, CACHE_TIME = result, time.monotonic()
        return result

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path in ('/','/health'):
            status, payload = 200, {'ok':True,'source':'reshet'}
        elif self.path == '/catalog':
            payload = catalog()
            status = 502 if len(payload['errors']) == len(LISTINGS) else 200
        else:
            status, payload = 404, {'error':'not_found'}
        raw = json.dumps(payload,ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header('Content-Type','application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)
if __name__ == '__main__':
    ThreadingHTTPServer(('0.0.0.0', 3000), Handler).serve_forever()
