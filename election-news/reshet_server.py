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
    deadline=time.monotonic()+timeout
    if not FETCH_SLOTS.acquire(timeout=timeout):
        raise TimeoutError('fetch_slots_busy')
    try:
        remaining=deadline-time.monotonic()
        if remaining<=0:raise TimeoutError('fetch_slots_busy')
        return collector.direct_fetch(url,timeout=remaining)
    finally:
        FETCH_SLOTS.release()
LOCK = threading.Lock()
CACHE = None
CACHE_TIME = 0
KAN_CHECK = None
KAN_PROBE_LOCK=threading.Lock()

def listing_objects(path,deadline=None):
    deadline=deadline or time.monotonic()+16
    # Read the publisher's public pages first, including changed Next.js schemas.
    # Preserve diagnostics for each candidate, rather than returning an unexplained 502.
    failures = []
    for host in ('13tv.co.il','www.13tv.co.il'):
        for suffix in (path, '/qdata'+path+'?qdata=json'):
            try:
                remaining=deadline-time.monotonic()
                if remaining<=0:raise TimeoutError('catalog_read_budget_exceeded')
                body = read_public('https://'+host+suffix,timeout=min(8,remaining))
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
                if code in ('http_401','http_403','source_access_error'):
                    raise ValueError('publisher_access_denied') from error
                failures.append(code)
                print('reshet_listing_error',host,suffix,code,flush=True)
    raise ValueError('listing_unavailable:'+','.join(failures))

def scan(path,deadline=None):
    deadline=deadline or time.monotonic()+20
    items = {}
    probes=0
    for x in listing_objects(path,deadline):
        title = x.get('title')
        date = x.get('publishDate')
        video = x.get('video') or {}
        entry = video.get('kalturaId') if isinstance(video, dict) else None
        if not isinstance(title, str) or not collector.collectible(title) or not collector.appropriate(title) or not collector.recent(date):
            continue
        if not isinstance(x.get('link'), str):continue
        url = urljoin('https://13tv.co.il', x['link'])
        u = urlsplit(url)
        if u.scheme!='https' or u.username or u.password or u.port not in (None,443) or u.hostname not in ('13tv.co.il', 'www.13tv.co.il') or not re.search(r'/news/.+\d{5,}', u.path):
            continue
        url=collector.canonical(url)
        if not isinstance(entry,str) or not re.fullmatch(r'[A-Za-z0-9_]+',entry):
            # Some listings omit the player. Inspect only the linked article,
            # never recommendation or live-player metadata elsewhere on the page.
            if probes>=3 or deadline-time.monotonic()<1:continue
            probes+=1
            try:
                raw=read_public(url,timeout=min(8,deadline-time.monotonic()))
                if collector.source_failure(raw):raise ValueError('publisher_access_denied')
                try: page=json.loads(raw)
                except ValueError:page=collector.next_data(raw.decode()).get('props',{}).get('pageProps',{}).get('page',{})
                article=page.get('Content',{}).get('Item',{})
                if not isinstance(article,dict) or not isinstance(article.get('title'),str) or collector.clean(article['title'])!=collector.clean(title):continue
                if article.get('link') and collector.canonical(urljoin(url,article['link']))!=url:continue
                if not collector.recent(article.get('publishDate')):continue
                if collector.publication_time(article['publishDate'])!=collector.publication_time(date):continue
                video=article.get('video') or {}
                entry=video.get('kalturaId') if isinstance(video,dict) and not video.get('isLive') else None
            except Exception as error:
                if collector.error_code(error) in ('http_401','http_403','publisher_access_denied','source_access_error'):raise ValueError('publisher_access_denied') from error
                print('reshet_article_metadata_error',collector.error_code(error),flush=True)
                continue
        if not isinstance(entry,str) or not re.fullmatch(r'[A-Za-z0-9_]+',entry):continue
        items[url] = {'title': collector.clean(title), 'publishDate': date, 'video': {'kalturaId': entry}}
    return items

def catalog():
    global CACHE, CACHE_TIME
    with LOCK:
        if CACHE is not None and time.monotonic()-CACHE_TIME < 120:
            return CACHE
        items, errors = {}, []
        deadline=time.monotonic()+20
        for path in LISTINGS:
            if time.monotonic()>=deadline:break
            try:
                items.update(scan(path,deadline))
                if items:break
            except Exception as error:
                code=str(error)[:160] if str(error).startswith('listing_unavailable:') else collector.error_code(error)
                errors.append({'source':path,'error':code})
                if code=='publisher_access_denied':break
        feed={}
        if not items:
            for channel in collector.YOUTUBE_CHANNELS:
                try:
                    for url,title in collector.official_youtube(channel,timeout=12).items():
                        if collector.appropriate(title):
                            feed[url]={'title':title,'publishDate':collector.PUBLICATION_DATES[url]}
                except Exception as error:errors.append({'source':'official_feed','error':collector.error_code(error)})
        result = {'source':'reshet','items':items,'feed':feed,'errors':errors}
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

CATALOG_GATE=threading.Lock()
KAN_GATE=threading.Lock()
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        gate=CATALOG_GATE if self.path=='/catalog' else KAN_GATE if self.path in ('/kan','/kan-health') else None
        if gate is not None and not gate.acquire(blocking=False):
            self.respond(503,{'error':'catalog_busy'},retry_after=10)
            return
        try:
            self.handle_route()
        finally:
            if gate is not None:gate.release()

    def handle_route(self):
        if self.path in ('/','/health'):
            status, payload = 200, {'ok':True,'source':'reshet'}
        elif self.path == '/catalog':
            payload = catalog()
            status = 200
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
        self.respond(status,payload)

    def respond(self,status,payload,retry_after=None):
        raw = json.dumps(payload,ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header('Content-Type','application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(raw)))
        if retry_after:self.send_header('Retry-After',str(retry_after))
        self.end_headers()
        self.wfile.write(raw)
if __name__ == '__main__':
    ThreadingHTTPServer(('0.0.0.0', 3000), Handler).serve_forever()
