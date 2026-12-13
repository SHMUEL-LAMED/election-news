"""Read-only Israeli news-13 catalog. No credentials or arbitrary URLs."""
import concurrent.futures
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urljoin, urlsplit
import collector
import kan_public

LISTINGS = ('/news/politics/politics/page/1/', '/news/politics/politics/', '/news/politics/', '/news/')
# Bound simultaneous large HTML reads on the small shared server.
FETCH_SLOTS=threading.BoundedSemaphore(2)
def read_public(url,timeout=8):
    with FETCH_SLOTS:
        return collector.direct_fetch(url,timeout=timeout)
LOCK = threading.Lock()
CACHE = None
CACHE_TIME = 0
KAN_CHECK = None
KAN_PROBE_LOCK=threading.Lock()

def listing_objects(path):
    # Read the publisher's public pages first, including changed Next.js schemas.
    # Preserve diagnostics for each candidate, rather than returning an unexplained 502.
    failures = []
    for host in ('13tv.co.il','www.13tv.co.il'):
        for suffix in (path, '/qdata'+path+'?qdata=json'):
            try:
                body = read_public('https://'+host+suffix,timeout=8)
                if collector.source_failure(body):
                    raise ValueError('source_access_error')
                page = body.decode('utf-8')
                try: data = json.loads(page)
                except ValueError: data = collector.next_data(page)
                if not isinstance(data,dict) or not data:
                    raise ValueError('invalid_listing_schema')
                matches = [x for x in collector.walk(data) if x.get('link') and x.get('title') and x.get('publishDate')]
                if not matches:
                    raise ValueError('no_dated_listing_items')
                print('reshet_listing_ok',host,suffix,len(matches),flush=True)
                return matches
            except Exception as error:
                code = collector.error_code(error)
                failures.append(code)
                print('reshet_listing_error',host,suffix,code,flush=True)
    raise ValueError('listing_unavailable:'+','.join(failures))

def scan(path):
    items = {}
    for x in listing_objects(path):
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
                except Exception as error:
                    errors.append({'source': jobs[job], 'error': str(error)[:160] if str(error).startswith('listing_unavailable:') else collector.error_code(error)})
        feed={}
        if not items:
            for channel in collector.YOUTUBE_CHANNELS:
                try:
                    for url,title in collector.official_youtube(channel).items():
                        if collector.appropriate(title):
                            feed[url]={'title':title,'publishDate':collector.PUBLICATION_DATES[url]}
                except Exception as error:errors.append({'source':'official_feed','error':collector.error_code(error)})
        result = {'source':'reshet','items':items,'feed':feed,'errors':errors}
        if items or feed:
            CACHE, CACHE_TIME = result, time.monotonic()
        return result

KAN_CACHE=None
KAN_LOCK=threading.Lock()
def kan_catalog():
    global KAN_CACHE
    with KAN_LOCK:
        if KAN_CACHE and time.monotonic()-KAN_CACHE[0]<300:return KAN_CACHE[1]
        links=kan_public.listings(collector)
        def snippet(url):
            try:
                page=read_public(url,timeout=7).decode()
                if not kan_public.videos(page,url):return ''
                tags=re.findall(r'<meta\b[^>]*>|<h1\b[^>]*>.*?</h1>|<script\b[^>]*(?:data-redge-config|application/ld\+json)[^>]*>.*?</script>',page,re.S|re.I)
                fragment='\n'.join(tags)
                if len(fragment)<80000:return fragment
            except Exception as e:print('kan_metadata',collector.error_code(e))
            return ''
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            urls=list(links)[:12]
            pages={u:v for u,v in zip(urls,pool.map(snippet,urls)) if v}
        result={'source':'kan','links':links,'pages':pages}
        if pages:KAN_CACHE=(time.monotonic(),result)
        elif KAN_CACHE and time.monotonic()-KAN_CACHE[0]<900:return KAN_CACHE[1]
        return result

def kan_probe():
    # Reuse verified article metadata rather than downloading all index pages
    # a second time simultaneously with the production catalog.
    data=kan_catalog()
    def check(entry):
        url,page=entry
        urls=kan_public.videos(page,url)
        if not urls:return 'no_public_vod'
        try:
            raw=read_public(urls[0],timeout=10)
            return 'playlist' if raw.startswith(b'#EXTM3U') and b'#EXT-X-KEY:' not in raw else 'unsupported'
        except Exception as exc:return 'playlist_'+collector.error_code(exc)
    return [check(entry) for entry in list(data['pages'].items())[:3]]

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path in ('/','/health'):
            status, payload = 200, {'ok':True,'source':'reshet'}
        elif self.path == '/catalog':
            payload = catalog()
            status = 200 if payload['items'] or payload['feed'] else 502
        elif self.path == '/kan-health':
            with KAN_PROBE_LOCK:
                global KAN_CHECK
                if not KAN_CHECK or time.monotonic()-KAN_CHECK[0]>600:
                    KAN_CHECK=(time.monotonic(),kan_probe())
                status,payload=200,{'checks':KAN_CHECK[1]}
        elif self.path == '/kan':
            payload=kan_catalog()
            status=200 if payload['links'] else 502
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
