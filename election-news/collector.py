#!/usr/bin/env python3
"""Collect public original election broadcasts; secrets stay in the IVR Worker."""
import argparse, base64, concurrent.futures, datetime as dt, html, ipaddress, json
import os, re, socket, subprocess, tempfile, threading, time, urllib.error, urllib.parse, urllib.request
from html.parser import HTMLParser
from email.utils import parsedate_to_datetime
import kan_public,sys
from http.cookiejar import CookieJar
from pathlib import Path
from xml.etree import ElementTree as ET

UA='Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
HOSTS={'mako.co.il':'n12','n12.co.il':'n12','13tv.co.il':'reshet','kan.org.il':'kan','c14.co.il':'c14','i24news.tv':'i24','ynet.co.il':'ynet','kikar.co.il':'kikar','inn.co.il':'inn'}
PUBLIC_CACHE={}
ENDPOINT=None
RESHET_ITEMS={}
YOUTUBE_CHANNELS={"UCvQmPpU20hw1Trss_CVwaew":"reshet"}
YOUTUBE_ITEMS={}
PUBLICATION_DATES={}
MAX_AGE_DAYS=7

def public_url(url):
    u=urllib.parse.urlsplit(url)
    if u.scheme!='https' or not u.hostname or u.username or u.password: raise ValueError('invalid_url')
    host=u.hostname
    if host not in PUBLIC_CACHE:
        addresses=socket.getaddrinfo(host,443,type=socket.SOCK_STREAM)
        if not addresses or any(not ipaddress.ip_address(x[4][0]).is_global for x in addresses): raise ValueError('private_address')
        PUBLIC_CACHE[host]=True
    return url

class Redirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,req,fp,code,msg,headers,newurl):
        public_url(newurl)
        redirected=super().redirect_request(req,fp,code,msg,headers,newurl)
        if redirected and urllib.parse.urlsplit(req.full_url).netloc!=urllib.parse.urlsplit(newurl).netloc:
            redirected.remove_header('Authorization')
        return redirected
OPENER=urllib.request.build_opener(Redirect,urllib.request.HTTPCookieProcessor(CookieJar()))

def _direct_fetch_once(url,headers=None,data=None,timeout=30):
    deadline = time.monotonic() + timeout
    public_url(url)
    req=urllib.request.Request(url,data=data,headers={'User-Agent':UA,**(headers or {})})
    try:response=OPENER.open(req,timeout=timeout)
    except urllib.error.HTTPError as error:
        if error.code!=403 or data is not None or not source(url) or source(url)=='reshet':raise
        error.close()
        response=OPENER.open(urllib.request.Request(url,headers={'User-Agent':'Mozilla/5.0',**(headers or {})}),timeout=timeout)
    with response as r:
        limit = 16*1024*1024 if re.fullmatch(r"/news-video/post-blur/[a-f0-9]{64}/\d+", urllib.parse.urlsplit(url).path) and headers and headers.get("Authorization") else 8*1024*1024
        chunks = []
        size = 0
        while True:
            if time.monotonic() >= deadline: raise TimeoutError('source_read_budget_exceeded')
            chunk = r.read1(min(65536, limit + 1 - size))
            if time.monotonic() >= deadline: raise TimeoutError('source_read_budget_exceeded')
            if not chunk: return b''.join(chunks)
            size += len(chunk)
            if size > limit: raise ValueError('response_too_large')
            chunks.append(chunk)

def transient_download_error(error):
    if isinstance(error, urllib.error.HTTPError):
        return error.code in (408, 429, 500, 502, 503, 504)
    if isinstance(error, (urllib.error.URLError, TimeoutError, ConnectionError, subprocess.TimeoutExpired)):
        return True
    if isinstance(error, subprocess.CalledProcessError):
        detail = error.stderr or b''
        if isinstance(detail, bytes): detail = detail.decode('utf-8', 'replace')
        return bool(re.search(r'timed? out|connection (?:reset|refused|closed)|temporary failure|network is unreachable|http (?:error |error: )?5\d\d|server returned 5\d\d|tls.*(?:failed|error)', detail, re.I))
    return False

def direct_fetch(url,headers=None,data=None,timeout=30):
    # Retry reads only: POST uploads and session creation must never be duplicated.
    deadline = time.monotonic() + timeout
    for attempt in range(3):
        remaining = deadline - time.monotonic()
        if remaining <= 0: raise TimeoutError('source_read_budget_exceeded')
        try:
            return _direct_fetch_once(url,headers,data,remaining)
        except Exception as error:
            if data is not None or attempt == 2 or not transient_download_error(error): raise
            delay = (2, 5)[attempt]
            if isinstance(error, urllib.error.HTTPError):
                retry_after = error.headers.get('Retry-After', '') if error.headers else ''
                if retry_after.isdigit(): delay = max(delay, int(retry_after))
                error.close()
            if deadline - time.monotonic() <= delay: raise
            time.sleep(delay)

def source_failure(body):
    text=body.decode('utf-8',errors='ignore')
    # Blocking pages can place their visible title after a large inline script.
    headings=re.findall(r'<(?:title|h1)\b[^>]*>([\s\S]*?)</(?:title|h1)>',text,re.I)
    sample=(text[:10000]+' '+' '.join(clean(x) for x in headings)).lower()
    return any(x in sample for x in ['access denied','we are sorry','request rejected','verify you are human','incapsula incident'])

def fetch(url,headers=None,data=None,timeout=30):
    try:
        body=direct_fetch(url,headers,data,timeout)
        if data is None and source(url) and source_failure(body):raise ValueError('source_access_error')
        return body
    except (urllib.error.URLError,TimeoutError,ValueError) as error:
        if source(url)=='reshet' and error_code(error) in ('http_401','http_403','source_access_error'):raise
        if not ENDPOINT or data is not None or not source(url) or source(url) in ('ynet','kikar','inn'):raise
        # A second network location reads only the allowlisted official source.
        try:
            body=direct_fetch(ENDPOINT+'/collector/source?'+urllib.parse.urlencode({'url':url}),
                              {'Authorization':'Bearer '+authorization(ENDPOINT)},timeout=timeout)
        except urllib.error.HTTPError as relay_error:
            # The relay's own status says nothing about the publisher: log its reason
            # and report the publisher's real answer to the caller.
            print('relay_failed',source(url),relay_error.code,worker_error_detail(relay_error),flush=True)
            # The relay reached the publisher and the page is gone: that is the real answer.
            if relay_error.code in (404,410):raise
            raise error from None
        if source_failure(body):raise ValueError('source_access_error')
        return body

def error_code(error):
    if isinstance(error,urllib.error.HTTPError):return 'http_'+str(error.code)
    if isinstance(error,subprocess.CalledProcessError):
        # Classify known failures without exposing signed media URLs or raw stderr.
        detail=error.stderr or b''
        if isinstance(detail,bytes):detail=detail.decode('utf-8','replace')
        detail=detail.lower()
        # ffmpeg ends with a generic "invalid argument" line; the missing track is named earlier.
        missing=re.search(r"stream map '\d+:([av]):\d+' matches no streams",detail)
        if missing:return 'media_no_audio' if missing[1]=='a' else 'media_no_video'
        for marker,code in [
            ('failed to extract any player response','publisher_player_unavailable'),
            ('sign in to confirm','publisher_login_required'),
            ('not available in your country','publisher_region_restricted'),
            ('not available in your region','publisher_region_restricted'),
            ('not made this video available','publisher_region_restricted'),
            ('not available in your geographic','publisher_region_restricted'),
            ('not available from your location','publisher_region_restricted'),
            # A scheduled broadcast that has not started, and YouTube's refusal to show an existing video.
            ('live event will begin','live_media'),
            ('premieres in','live_media'),
            ('video unavailable','publisher_player_unavailable'),
            ("content isn't available",'publisher_player_unavailable'),
            ('content isn\u2019t available','publisher_player_unavailable'),
            ('requested format is not available','media_format_unavailable'),
            ('http error 403','media_http_403'),
            ('403 forbidden','media_http_403'),
            ('http error 404','media_http_404'),
            ('server returned 404','media_http_404'),
            ('protocol not on whitelist','media_protocol_rejected'),
            ('invalid data found','media_invalid_data'),
            ('does not contain any stream','media_no_audio'),
        ]:
            if marker in detail:return code
        # Unknown failure: log the last stderr line with URLs and query strings removed, for diagnosis.
        last=[x for x in detail.splitlines() if x.strip()][-1:] or ['']
        print('media_process_detail',re.sub(r'https?://\S+|\?\S*','<url>',last[0])[:200],flush=True)
        return 'media_process_failed'
    if isinstance(error,ValueError):return str(error)[:100]
    return type(error).__name__

# The clip itself can never be archived; trying it again cannot help.
UNSUPPORTED_MEDIA={'clip_too_long_for_blur','media_no_audio','media_no_video','media_not_eligible','live_media','encrypted_media','playback_restricted'}
def publisher_blocked(code):
    """The publisher refused or did not answer this server; nothing in this project failed."""
    return bool(re.fullmatch(r'(?:media_)?http_(?:401|403|429|451|5\d\d)',code)) or code in {
        'source_access_error','publisher_login_required','publisher_region_restricted','publisher_player_unavailable',
        'TimeoutError','URLError','source_read_budget_exceeded','player_metadata_html_response'}

def get_json(url,headers=None): return json.loads(fetch(url,headers))
def clean(s): return re.sub(r'\s+',' ',html.unescape(re.sub('<[^>]+>',' ',s or ''))).strip()
def source(url):
    u=urllib.parse.urlsplit(url);host=u.hostname or ''
    if host=='www.youtube.com' and u.path=='/watch' and re.fullmatch(r'[A-Za-z0-9_-]{11}',urllib.parse.parse_qs(u.query).get('v',[''])[0]):
        return YOUTUBE_CHANNELS.get(urllib.parse.parse_qs(u.query).get('channel_id',[''])[0])
    return next((v for k,v in HOSTS.items() if host==k or host.endswith('.'+k)),None)
def canonical(url):
    u=urllib.parse.urlsplit(url)
    if not source(url): raise ValueError('unknown_source')
    host=u.hostname
    if host=='www.youtube.com':
        q=urllib.parse.parse_qs(u.query)
        return 'https://www.youtube.com/watch?'+urllib.parse.urlencode({'v':q['v'][0],'channel_id':q['channel_id'][0]})
    if source(url)=='n12': host='www.mako.co.il'
    if source(url)=='c14': host='www.c14.co.il'
    return urllib.parse.urlunsplit(('https',host,u.path,'',''))
def relevant(title):
    return bool(re.search('סקר|מנדטים|בחירות|אחוז החסימה|קמפיין|פריימריז',title)) and not re.search(r'בחירות (בארה[״"]ב|בארצות הברית|בצרפת|בבריטניה|לרשות הפלסטינית)',title)
def collectible(title):
    return isinstance(title,str) and len(clean(title))>=4

INAPPROPRIATE=re.compile(r'(?<![\u05D0-\u05EA])[\u05d5\u05d1\u05d4\u05dc\u05de\u05e9\u05db]{0,2}(?:(?:\u05de\u05d9\u05df|\u05de\u05d9\u05e0\u05d9|\u05de\u05d9\u05e0\u05d9\u05ea|\u05de\u05d9\u05e0\u05d9\u05d9\u05dd|\u05de\u05d9\u05e0\u05d9\u05d5\u05ea|\u05e2\u05d9\u05e8\u05d5\u05dd|\u05d0\u05d5\u05e0\u05e1|\u05d1\u05d2\u05d9\u05d3\u05d4|\u05e8\u05d5\u05de\u05df)(?![\u05D0-\u05EA])|\u05d0\u05d9\u05e0\u05d8\u05d9\u05de|\u05d4\u05d8\u05e8\u05d3[\u05d4\u05d5\u05ea]|\u05ea\u05e7\u05d9\u05e4[\u05d4\u05ea]\s*\u05de\u05d9\u05e0\u05d9\u05ea?(?![\u05D0-\u05EA])|\u05de\u05e2\u05e9\u05d4\s*\u05de\u05d2\u05d5\u05e0\u05d4|\u05e4\u05d3\u05d5\u05e4\u05d9\u05dc|\u05e4\u05d5\u05e8\u05e0\u05d5)')
def appropriate(title):
    return not INAPPROPRIATE.search(str(title or ''))

def collection_failed(count,reports):
    ignored={'stale_or_missing_publication_date','not_election_article','not_public_or_old','content_not_allowed'}
    return count==0 and any(x.get('status')=='blocked' and x.get('error') not in ignored for x in reports)

def fair_candidates(candidates):
    groups={}
    for url in candidates:groups.setdefault(source(url),[]).append(url)
    groups=dict(sorted(groups.items(),key=lambda pair: (pair[0]!='i24',)))
    for index in range(max((len(g) for g in groups.values()),default=0)):
        for group in groups.values():
            if index<len(group):yield group[index]

def publication_time(date):
    if not date:return None
    try:
        from zoneinfo import ZoneInfo
        date=re.sub(r'([+-]\d\d)(\d\d)$',r'\1:\2',date)
        value=dt.datetime.fromisoformat(date.replace('Z','+00:00'))
        if value.tzinfo is None:value=value.replace(tzinfo=ZoneInfo('Asia/Jerusalem'))
        return value
    except (ValueError,TypeError):return None

def recent(date):
    value=publication_time(date)
    if value is None:return False
    age=(dt.datetime.now(dt.timezone.utc)-value).total_seconds()
    return -600<=age<=MAX_AGE_DAYS*86400

def remember_date(url,date):
    value=publication_time(date)
    if not recent(date):
        reason='missing_or_invalid' if value is None else 'future' if value>dt.datetime.now(dt.timezone.utc) else 'older_than_window'
        print('publication_rejected',source(url),reason,str(date)[:40],flush=True)
        raise ValueError('stale_or_missing_publication_date')
    PUBLICATION_DATES[canonical(url)]=value.isoformat()


def walk(value):
    if isinstance(value,dict):
        yield value
        for x in value.values():yield from walk(x)
    elif isinstance(value,list):
        for x in value:yield from walk(x)
def ld(page):
    for raw in re.findall(r'<script\b[^>]*type=["\']application/ld\+json["\'][^>]*>([\s\S]*?)</script>',page,re.I):
        try:yield from walk(json.loads(raw))
        except (ValueError,TypeError):pass

def next_data(page):
    match=re.search(r'<script\b[^>]*id=["\']__NEXT_DATA__["\'][^>]*>([\s\S]*?)</script>',page,re.I)
    return json.loads(match[1]) if match else {}

def meta_publication(page):
    # The article's own publication tag only; never dateModified, navigation or today's date.
    for pattern in (r'<meta\b[^>]*(?:property|name)=["\'](?:article:published_time|og:article:published_time|pubdate|publishdate)["\'][^>]*>',
                    r'<(?:meta|time)\b[^>]*itemprop=["\']datePublished["\'][^>]*>'):
        for tag in re.findall(pattern,page,re.I):
            value=re.search(r'\b(?:content|datetime)=["\']([^"\']+)["\']',tag,re.I)
            if value and publication_time(value[1].strip()) is not None:return value[1].strip()
    return None

def schema_types(obj):
    types=obj.get('@type')
    return [types] if isinstance(types,str) else types if isinstance(types,list) else []

def same_article(value,url):
    if isinstance(value,dict):value=value.get('@id') or value.get('url')
    if not isinstance(value,str) or not url or not value.strip() or value.strip().startswith(('#','?')):return False
    try:
        target=urllib.parse.urljoin(url,value)
        return canonical(target).rstrip('/')==canonical(url).rstrip('/')
    except ValueError:return False

def page_video(page,url):
    # Only page-level Open Graph tags on a matching canonical article, never
    # an iframe, an arbitrary player in the body or a related-story card.
    head=re.search(r'<head\b[^>]*>(.*?)</head>',page,re.I|re.S)
    if not head:return []
    class Meta(HTMLParser):
        def handle_starttag(self,tag,attrs):
            if tag!='meta':return
            a=dict(attrs)
            fields.setdefault((a.get('property') or '').lower(),[]).append(a.get('content') or '')
    fields={}
    Meta().feed(head[1])
    if not all(same_article(x,url) for x in fields.get('og:url',[''])):return []
    for prop in ('og:video:secure_url','og:video:url','og:video'):
        for link in fields.get(prop,[]):
            u=urllib.parse.urlsplit(link)
            if u.scheme=='https' and u.hostname and not u.username and not u.password and u.path.lower().endswith('.mp4'):
                return [{'@type':'VideoObject','contentUrl':link}]
    return []

def article_metadata(page,kind,url=None):
    objects=list(ld(page))
    page_data=next_data(page).get('props',{}).get('pageProps',{}).get('pageData',{}) if kind=='n12' else {}
    # Some N12 responses publish the article schema only in Next's page data.
    # Never use navigation dates, dateModified, or today's date as publication.
    schema=page_data.get('seo',{}).get('schema',{})
    if isinstance(schema,dict):objects.extend(walk(schema))
    articles=[x for x in objects if any(t in ('NewsArticle','OpinionNewsArticle','Article','ReportageNewsArticle') for t in schema_types(x))]
    if url and kind in ('n12','kan','kikar','inn','ynet','c14'):
        matches=[x for x in articles if any(same_article(x.get(k),url) for k in ('url','mainEntityOfPage','@id'))]
        if matches:articles=matches
        elif len(articles)>1:raise ValueError('ambiguous_article_metadata')
        elif articles and isinstance(articles[0].get('url'),str) and articles[0]['url'] and not same_article(articles[0]['url'],url):
            raise ValueError('article_url_mismatch')
    news=next((x for x in articles if x.get('datePublished')),next(iter(articles),{}))
    title=clean(news.get('headline') or page_data.get('header',{}).get('title',{}).get('text') or next(iter(re.findall(r'<h1\b[^>]*>([\s\S]*?)</h1>',page,re.I)),''))
    date=news.get('datePublished')
    if not date and kind in ('kan','kikar','inn','ynet','c14'):
        head=re.search(r'<head\b[^>]*>(.*?)</head>',page,re.I|re.S)
        if head:date=meta_publication(head[1])
        elif kind=='c14':date=meta_publication(page)
    if not date and kind=='n12':
        date=page_data.get('header',{}).get('publishDate',{}).get('datetime') or page_data.get('seo',{}).get('publishedTime')
    # Media must belong to the selected article, not another JSON-LD item
    # (recommendations, live players or embedded unrelated stories).
    owned=[]
    for field in ('video','audio','associatedMedia','encoding','subjectOf'):
        value=news.get(field)
        for obj in value if isinstance(value,list) else [value]:
            if isinstance(obj,dict):
                owned.append(obj)
                for attr in ('encoding','associatedMedia'):
                    children=obj.get(attr)
                    owned.extend(y for y in (children if isinstance(children,list) else [children]) if isinstance(y,dict))
            elif isinstance(obj,str):owned.append({'@id':obj})
    ids={x.get('@id') for x in owned if isinstance(x.get('@id'),str) and x.get('@id')}
    for obj in objects:
        if obj in owned or not any(t in ('VideoObject','AudioObject') for t in schema_types(obj)):continue
        if (isinstance(obj.get('@id'),str) and obj['@id'] in ids) or same_article(obj.get('mainEntityOfPage'),url):
            owned.append(obj)
    if url and kind in ('kan','kikar','inn','ynet') and not any('VideoObject' in schema_types(o) for o in owned):
        owned.extend(page_video(page,url))
    if kind=='kan' and url and not date:
        # Kan puts the date in <meta property="datePublished"> on episodes and news articles alike.
        tag=re.search(r'<meta\b[^>]*property=["\x27]datePublished["\x27][^>]*>',page,re.I)
        value=re.search(r'content=["\x27]([^"\x27]+)',tag[0],re.I) if tag else None
        if value:date=html.unescape(value[1])
    return title,date,owned,page_data

def article_page(url,kind):
    variants=[url]
    if kind=='n12':
        path=urllib.parse.urlsplit(url).path
        variants=['https://'+host+path for host in ['mobile.mako.co.il','www.mako.co.il','www.n12.co.il']]
    error=None
    for variant in variants:
        try:
            page=fetch(variant).decode()
            title,date,objects,data=article_metadata(page,kind,url)
            if not title or source_failure(page.encode()):raise ValueError('invalid_source_page')
            if kind=='n12' and publication_time(date) is None:
                # An HTTP 200 homepage/redirect is not a successfully fetched article.
                types=sorted({str(x.get('@type')) for x in objects if x.get('@type')})
                print('n12_page_shape',urllib.parse.urlsplit(variant).hostname,'bytes',len(page),'page_type',data.get('pageType'),'schemas',','.join(types),'title',title[:100],flush=True)
                raise ValueError('stale_or_missing_publication_date')
            return page,title,date,objects,data
        except (urllib.error.URLError,ValueError,TimeoutError) as caught:
            error=caught
            if kind=='n12':print('article_variant_failed','n12',urllib.parse.urlsplit(variant).hostname,error_code(caught),flush=True)
    raise error

def mako_videos(page_data,objects):
    videos=[];seen=set()
    # Only this article's main video and body, never recommendations or navigation.
    header=page_data.get('header',{})
    content=page_data.get('content', [])
    body_videos=[block.get('video') for block in content if isinstance(block,dict)] if isinstance(content,list) else []
    for x in [header.get('mainVideo')]+body_videos:
        if not isinstance(x,dict) or not all(x.get(k) for k in ['videoVcmId','videoChannelId','videoGalleryChannelId']):continue
        if x.get('isLive'):continue
        if x['videoVcmId'] not in seen:videos.append(x);seen.add(x['videoVcmId'])
    if videos:return videos
    for x in objects:
        embed=x.get('embedUrl','')
        if x.get('@type')!='VideoObject' or not isinstance(embed,str):continue
        u=urllib.parse.urlsplit(embed)
        if u.hostname not in ['www.mako.co.il','mobile.mako.co.il'] or u.path!='/player-embed/':continue
        q=urllib.parse.parse_qs(u.query)
        if all(q.get(k) for k in ['vid','cid','galleryCid']) and q['vid'][0] not in seen:
            videos.append({'videoVcmId':q['vid'][0],'videoChannelId':q['cid'][0],'videoGalleryChannelId':q['galleryCid'][0]});seen.add(q['vid'][0])
    return videos

def decode_mako_playlist(raw):
    if raw.lstrip().startswith(b'<'):raise ValueError('player_metadata_html_response')
    try:j=json.loads(raw)
    except (ValueError,UnicodeDecodeError):
        j=None
    if isinstance(j,str):raw=j.encode();j=None
    if j is None:
        # Public player metadata packaging; encrypted/protected media is rejected below.
        key='LTf7r/zM2VndHwP+4So6bw==';iv='theExact16Chars='
        try:decoded=subprocess.run(['openssl','enc','-d','-aes-192-cbc','-a','-A','-K',key.encode().hex(),'-iv',iv.encode().hex()],input=raw.strip(),capture_output=True,check=True).stdout
        except subprocess.CalledProcessError:raise ValueError('invalid_player_metadata') from None
        j=json.loads(decoded)
    if not isinstance(j,dict):raise ValueError('invalid_player_metadata')
    return j

def mako_media(video):
    params={'jspName':'playlist12.jsp','vcmid':video['videoVcmId'],'videoChannelId':video['videoChannelId'],'galleryChannelId':video['videoGalleryChannelId'],'consumer':'responsive'}
    embed='https://www.mako.co.il/player-embed/?'+urllib.parse.urlencode({'vid':video['videoVcmId'],'cid':video['videoChannelId'],'galleryCid':video['videoGalleryChannelId']})
    last=None
    for host in ['www.mako.co.il','mobile.mako.co.il','www.n12.co.il']:
        try:
            raw=fetch('https://'+host+'/AjaxPage?'+urllib.parse.urlencode(params),{'Referer':embed,'Origin':'https://www.mako.co.il'})
            j=decode_mako_playlist(raw)
            break
        except (urllib.error.URLError,ValueError,TimeoutError) as error:
            last=error;print('player_metadata_failed','n12',host,error_code(error),'bytes',len(raw) if 'raw' in locals() else 0,flush=True)
    else:raise last
    if j.get('videoDetails',{}).get('extraParams',{}).get('protectedContent') or j.get('videoDetails',{}).get('isLive'):raise ValueError('playback_restricted')
    return [m['url'] for m in j.get('media',[]) if m.get('url') and not m.get('ssai')][:1]

class Links(HTMLParser):
    def __init__(self,base):super().__init__();self.base=base;self.current=None;self.links=[]
    def handle_starttag(self,tag,attrs):
        if tag!='a':return
        # One malformed link or an attribute without a value must not discard the whole listing.
        a=dict(attrs)
        try:
            link=urllib.parse.urljoin(self.base,a.get('href') or '');source(link)
            self.current=[link,a.get('title') or '']
        except ValueError:self.current=None
    def handle_data(self,data):
        if self.current:self.current[1]+=data
    def handle_endtag(self,tag):
        if tag=='a' and self.current:self.links.append(self.current);self.current=None

def reshet_data(url):
    path=urllib.parse.urlsplit(url).path
    last=None
    # The public HTML still carries __NEXT_DATA__; qdata often returns 502.
    for candidate in ['https://13tv.co.il'+path,'https://www.13tv.co.il'+path,'https://13tv.co.il/qdata'+path+'?qdata=json','https://www.13tv.co.il/qdata'+path+'?qdata=json']:
        try:
            body=fetch(candidate).decode()
            try:value=json.loads(body)
            except ValueError:value=next_data(body).get('props',{}).get('pageProps',{}).get('page',{})
            if not value.get('PageMeta') or not value.get('Content'):raise ValueError('invalid_reshet_data')
            return value
        except (urllib.error.URLError,ValueError,TimeoutError) as error:
            if error_code(error) in ('http_401','http_403','source_access_error'):raise
            last=error
    raise last
def official_youtube(channel):
    ns={'atom':'http://www.w3.org/2005/Atom','yt':'http://www.youtube.com/xml/schemas/2015'}
    root=ET.fromstring(fetch('https://www.youtube.com/feeds/videos.xml?channel_id='+channel))
    if root.findtext('yt:channelId',namespaces=ns) not in [channel,channel.removeprefix('UC')]:raise ValueError('publisher_mismatch')
    results={}
    for entry in root.findall('atom:entry',ns):
        if entry.findtext('yt:channelId',namespaces=ns)!=channel:continue
        title=clean(entry.findtext('atom:title',default='',namespaces=ns));vid=entry.findtext('yt:videoId',default='',namespaces=ns)
        if not collectible(title) or not recent(entry.findtext('atom:published',namespaces=ns)) or not re.fullmatch(r'[A-Za-z0-9_-]{11}',vid):continue
        url='https://www.youtube.com/watch?'+urllib.parse.urlencode({'v':vid,'channel_id':channel})
        YOUTUBE_ITEMS[url]=title;PUBLICATION_DATES[url]=entry.findtext('atom:published',namespaces=ns);results[url]=title
    return results

EXTRA_VIDEO_LISTINGS = {
    'ynet': ('https://www.ynet.co.il/news/category/317', r'/news/article/[A-Za-z0-9_-]+/?$'),
    'kikar': ('https://www.kikar.co.il/political-news', r'/(?:political-news|haredim-news|israel-news)/[A-Za-z0-9_-]+/?$'),
    'inn': ('https://www.inn.co.il/section/08', r'/news/\d+/?$'),
}

NEWS_FEEDS={
    'n12': ('https://rcs.mako.co.il/rss/news-military.xml', r'Article-[a-f0-9]+'),
    'inn': ('https://www.inn.co.il/Rss.aspx', r'/news/\d+/?$'),
}
def rss_news(kind):
    feed, pattern=NEWS_FEEDS[kind]
    root=ET.fromstring(direct_fetch(feed,timeout=15))
    items=[]
    for item in root.findall('./channel/item'):
        url=(item.findtext('link') or '').strip()
        title=clean(item.findtext('title'))
        if urllib.parse.urlsplit(url).scheme!='https' or source(url)!=kind or not re.search(pattern,urllib.parse.urlsplit(url).path,re.I) or not collectible(title) or not appropriate(title):continue
        try:
            stamp=parsedate_to_datetime(item.findtext('pubDate')).isoformat()
        except (ValueError,TypeError,AttributeError):continue
        if recent(stamp):items.append((stamp,canonical(url),title))
    items.sort(key=lambda item:publication_time(item[0]),reverse=True)
    return {u:t for _,u,t in items[:32]}
def news_feed_candidates():
    def read(kind):
        try:
            items=rss_news(kind)
            print('rss_discovered',kind,len(items),flush=True)
            return items
        except Exception as error:
            print('rss_failed',kind,error_code(error),flush=True)
            return {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        return {u:t for group in pool.map(read,NEWS_FEEDS) for u,t in group.items()}

def discover_extra_video_sources():
    def scan(entry):
        kind,(listing,pattern)=entry
        found={}
        try:
            parser=Links(listing);parser.feed(fetch(listing).decode())
            for url,title in parser.links:
                if source(url)==kind and re.search(pattern,urllib.parse.urlsplit(url).path,re.I) and collectible(clean(title)) and appropriate(clean(title)):
                    found[canonical(url)]=clean(title)
            print('extra_source_discovered',kind,len(found),flush=True)
        except Exception as error:print('source_failed',kind,error_code(error),flush=True)
        return found
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        results=list(pool.map(scan, EXTRA_VIDEO_LISTINGS.items()))
    return {k:v for group in results for k,v in group.items()}

RESHET_ISRAEL_CATALOG = 'https://e138720-cmxktlz4.preview.clientscenter.co.il/catalog'

ISRAEL_WAKE_SECONDS=180
ISRAEL_LOCK=threading.Lock()
ISRAEL_STATE={'down':False}

def israel_fetch(route,timeout=35):
    """Request-driven wakeup for the free Israeli service, shared by both publishers.

    Requests go one at a time, so Kan and Reshet do not load the small server
    together. A cold start can take minutes, so wait up to
    ISRAEL_WAKE_SECONDS; once a wakeup fails in this run, later routes fail
    fast instead of waiting again."""
    base=RESHET_ISRAEL_CATALOG.rsplit('/',1)[0]
    with ISRAEL_LOCK:
        if ISRAEL_STATE['down']:
            raise TimeoutError('israel_wakeup_timeout')
        try:
            return direct_fetch(base+route,timeout=timeout)
        except urllib.error.HTTPError as error:
            if error.code not in (502,503,504):raise
            error.close()
        # Do not keep a free service artificially awake. This retry occurs only
        # in response to an actual catalog request, including a timed cold start.
        print('israel_service_wakeup',route,flush=True)
        started=time.monotonic()
        deadline=started+ISRAEL_WAKE_SECONDS
        last=None
        delay=0
        while True:
            if delay:time.sleep(min(delay,max(0,deadline-time.monotonic())))
            remaining=deadline-time.monotonic()
            if remaining<=0:break
            try:
                health=json.loads(direct_fetch(base+'/health',timeout=min(15,remaining)))
                if not isinstance(health,dict) or health.get('ok') is not True:
                    raise ValueError('israel_unhealthy')
                result=direct_fetch(base+route,timeout=timeout)
                print('israel_service_awake',route,round(time.monotonic()-started),flush=True)
                return result
            except (urllib.error.URLError,TimeoutError,ValueError) as error:
                if isinstance(error,urllib.error.HTTPError) and error.code not in (502,503,504):raise
                last=error
            delay=min(20,delay+5)
        ISRAEL_STATE['down']=True
        print('israel_service_still_down',route,ISRAEL_WAKE_SECONDS,flush=True)
        if last:raise last
        raise TimeoutError('israel_wakeup_timeout')

def israel_reshet_catalog():
    """Supplement official news-13 discovery."""
    raw=israel_fetch('/catalog',timeout=45)
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get('source') != 'reshet' or not isinstance(data.get('items'), dict):
        raise ValueError('invalid_israel_catalog')
    reports=data.get('errors',[])
    for report in reports[:12] if isinstance(reports,list) else []:
        if isinstance(report,dict):
            code=report.get('error','')
            if isinstance(code,str) and re.fullmatch(r'[A-Za-z0-9_:,.-]{1,160}',code):
                print('reshet_israel_source_error',code,flush=True)
    feed=data.get('feed',{})
    if isinstance(feed,dict):
        for link,record in list(feed.items())[:30]:
            if not isinstance(record,dict) or not isinstance(link,str) or source(link)!='reshet' or urllib.parse.urlsplit(link).netloc!='www.youtube.com':continue
            title,date=record.get('title'),record.get('publishDate')
            if collectible(title) and appropriate(title) and recent(date):
                YOUTUBE_ITEMS[canonical(link)]=clean(title)
                PUBLICATION_DATES[canonical(link)]=date
    accepted = {}
    for url, item in list(data['items'].items())[:300]:
        if not isinstance(url, str) or not isinstance(item, dict):
            continue
        u = urllib.parse.urlsplit(url)
        if u.scheme != 'https' or u.hostname not in ('13tv.co.il','www.13tv.co.il') or u.username or u.password or u.port not in (None,443) or not re.search(r'/news/.+\d{5,}', u.path):
            continue
        title, date = item.get('title'), item.get('publishDate')
        video = item.get('video')
        entry = video.get('kalturaId') if isinstance(video, dict) else None
        if not isinstance(title, str) or not collectible(title) or not appropriate(title) or not recent(date) or not isinstance(entry, str) or not re.fullmatch(r'[A-Za-z0-9_]+',entry):
            continue
        accepted[canonical(url)] = {'title':clean(title),'publishDate':date,'video':{'kalturaId':entry}}
    if not accepted:
        print('reshet_israel_no_verified_articles','feed_metadata_only',len(YOUTUBE_ITEMS),flush=True)
    return accepted

def merge_israel_reshet_items(items):
    # The server validates the exact dated article and player. In discovery,
    # use this verified record instead of a stale or incomplete listing teaser.
    for url,item in items.items():
        RESHET_ITEMS[url]=item

KAN_PAGES={}
KAN_SHAPE_LOGS=[0]
def kan_index():
    KAN_PAGES.clear()
    try:
        raw=israel_fetch('/kan',timeout=45)
        data=json.loads(raw)
        if data.get('source')!='kan' or not isinstance(data.get('links'),dict):raise ValueError('invalid_kan_index')
        links={canonical(u):clean(t) for u,t in list(data['links'].items())[:32] if kan_public.episode(u) and collectible(t)}
        pages=data.get('pages',{})
        if isinstance(pages,dict):
            for key in links:
                frag=pages.get(key)
                if isinstance(frag,str) and len(frag)<80000 and kan_public.videos(frag,key):
                    KAN_PAGES[key]=frag
        print('kan_israel',len(links),'metadata',len(KAN_PAGES),flush=True)
        if links:return dict(sorted(links.items(),key=lambda pair:int(kan_public.episode(pair[0])[1]),reverse=True))
    except Exception as exc:print('kan_israel_failed',error_code(exc),flush=True)
    return kan_public.listings(sys.modules[__name__])

def discover(video_only=False):
    candidates={}
    def add(url,title):
        if source(url) and collectible(clean(title)):
            try:candidates[canonical(url)]=clean(title)
            except ValueError:pass
    for url, item in RESHET_ITEMS.items():
        if source(url) == 'reshet' and recent(item.get('publishDate')) and (item.get('video') or {}).get('kalturaId'):
            add(url, item.get('title'))
    def scan_listing(url):
        found=[]
        try:
            page=fetch(url).decode()
            if source(url)=='n12':
                # Read dated editorial teasers instead of footer/legal/archive links.
                data=next_data(page).get('props',{}).get('pageProps',{}).get('pageData',{})
                teasers=[x for x in walk(data) if isinstance(x.get('itemUrl'),dict) and isinstance(x.get('title'),dict)]
                for x in teasers:
                    link=x['itemUrl'].get('url','');date=(x.get('date') or {}).get('datetime')
                    if 'Article-' in link and (not date or recent(date)):found.append((link,x['title'].get('text','')))
                if teasers:return found
            parser=Links(url);parser.feed(page)
            for link,title in parser.links:
                if re.search(r'Article-[a-f0-9]+|/article/\d+|/content/kan-news/[^/]+/\d+',link):found.append((link,title))
        except Exception as e:print('source_failed',source(url),error_code(e),flush=True)
        return found
    listing_urls=['https://mobile.mako.co.il/news','https://mobile.mako.co.il/news-israel-elections','https://www.kan.org.il/content/kan-news/','https://www.kan.org.il/content/kan-news/politic/','https://www.c14.co.il/archive/65839','https://www.c14.co.il/']
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        for found in pool.map(scan_listing,listing_urls):
            for link,title in found:add(link,title)
    # Start the independent publisher requests together. Slow or failing news-13
    # requests must not consume the entire discovery budget before other sources.
    def reshet_listing(path):
        try:
            return reshet_data('https://13tv.co.il'+path)
        except Exception as error:
            print('source_failed','reshet',error_code(error),flush=True)
            return None
    def i24_listing(cat):
        try:
            return get_json('https://api.i24news.tv/v2/he/contents?'+urllib.parse.urlencode({**({'category':cat} if cat is not None else {}),'page':1,'limit':12,'countable':1,'inSlider':0,'sort':'-sortDate'}))
        except Exception as error:
            print('source_failed','i24',error_code(error),flush=True)
            return []
    reshet_ok=False
    with concurrent.futures.ThreadPoolExecutor(max_workers=7) as pool:
        israel_future=pool.submit(israel_reshet_catalog)
        if video_only:kan_future=pool.submit(kan_index)
        reshet_jobs=[pool.submit(reshet_listing,path) for path in ['/news/','/news/politics/politics/','/tags/survey/']]
        i24_jobs=[pool.submit(i24_listing,cat) for cat in [None,483,487]]
        for job in i24_jobs:
            items=job.result()
            if not isinstance(items,list):
                print('source_failed','i24','invalid_listing_shape',flush=True);continue
            for item in items:
                if isinstance(item,dict) and recent(item.get('publishedAt')) and not item.get('premium') and item.get('frontendUrl'):
                    add(item['frontendUrl'],item.get('title',''))
        for job in reshet_jobs:
            data=job.result()
            if not data:continue
            reshet_ok=True
            for item in walk(data.get('Content',{})):
                if item.get('link') and item.get('title') and recent(item.get('publishDate')):
                    link=urllib.parse.urljoin('https://13tv.co.il',item['link'])
                    if source(link)!='reshet':continue
                    add(link,str(item['title'])+' '+str(item.get('secondaryTitle') or ''))
                    if canonical(link) in candidates:RESHET_ITEMS[canonical(link)]=item
        try:
            israeli_items=israel_future.result()
            for url,item in israeli_items.items():
                add(url,item['title'])
            merge_israel_reshet_items(israeli_items)
            reshet_ok=reshet_ok or bool(israeli_items)
            print('israel_reshet_catalog',len(israeli_items),flush=True)
        except Exception as error:
            print('source_failed','reshet_israel',error_code(error),flush=True)
        if video_only:
            candidates={**kan_future.result(),**candidates}
        for link,title in YOUTUBE_ITEMS.items():add(link,title)
        print('israel_feed_count',len(YOUTUBE_ITEMS),flush=True)
    if not reshet_ok and not YOUTUBE_ITEMS:
        catalog=Path(__file__).with_name('reshet-seed.json')
        if catalog.exists():
            for item in json.loads(catalog.read_text())['items']:
                if source(item['url'])!='reshet' or not re.fullmatch(r'[A-Za-z0-9_]+',item['kalturaId']) or not recent(item['publishDate']):continue
                url=canonical(item['url']);add(url,item['title']+' בחירות')
                RESHET_ITEMS.setdefault(url,{'title':item['title'],'secondaryTitle':'בחירות','publishDate':item['publishDate'],'video':{'kalturaId':item['kalturaId']}})
        for channel in YOUTUBE_CHANNELS:
            try:candidates.update(official_youtube(channel))
            except Exception as error:print('source_failed','reshet_youtube',error_code(error),flush=True)
    if video_only:
        candidates.update(discover_extra_video_sources())
        candidates={**news_feed_candidates(),**candidates}
        c14=sorted(((u,t) for u,t in candidates.items() if source(u)=='c14' and re.fullmatch(r'/article/\d+/?',urllib.parse.urlsplit(u).path)),key=lambda pair:int(urllib.parse.urlsplit(pair[0]).path.rstrip('/').split('/')[-1]),reverse=True)
        candidates={**dict(c14),**candidates}
    return candidates

def select_playback(context):
    actions=context.get('actions',[])
    if context.get('objectType')=='KalturaAPIException' or context.get('messages') or any(a.get('objectType')!='KalturaAccessControlLimitDeliveryProfilesAction' for a in actions):raise ValueError('playback_restricted')
    sources=[s for s in context.get('sources',[]) if s.get('format') in ['url','mpegdash','applehttp'] and not s.get('drm')]
    for action in actions:
        ids=set(str(action.get('deliveryProfileIds','')).split(','));blocked=action.get('isBlockedList') in [True,1,'1']
        sources=[s for s in sources if (str(s.get('deliveryProfileId')) in ids)!=blocked]
    sources.sort(key=lambda s:{'url':0,'mpegdash':1,'applehttp':2}[s['format']])
    if not sources:return []
    source=sources[0]
    if source['format'] in ['applehttp','mpegdash']:return [source['url']]
    allowed=set(source.get('flavorIds','').split(','))
    flavors=sorted([f for f in context.get('flavorAssets',[]) if f.get('id') in allowed and f.get('status')==2 and f.get('fileExt')=='mp4'],key=lambda f:int(f.get('sizeInBytes') or f.get('size',0)*1024))
    return [re.sub(r'/flavorIds/[^/]+','/flavorIds/'+flavors[-1]['id'],source['url'])] if flavors else []

def kaltura(entry):
    data={'apiVersion':'3.3.0','clientTag':'html5:v3.1.0','format':1,'partnerId':2748741,
      '1':{'service':'session','action':'startWidgetSession','widgetId':'_2748741','expiry':3600},
      '2':{'service':'baseentry','action':'getPlaybackContext','entryId':entry,'ks':'{1:result:ks}','contextDataParams':{'objectType':'KalturaPlaybackContextOptions','referrer':'https://13tv.co.il/'}}}
    j=json.loads(fetch('https://cdnapisec.kaltura.com/api_v3/service/multirequest',{'Content-Type':'application/json'},json.dumps(data).encode()))[1]
    return select_playback(j)

def immergo(embed):
    u=urllib.parse.urlsplit(embed);query=urllib.parse.parse_qs(u.query)
    settings=json.loads(base64.b64decode(query['data-insight'][0]));guid=query.get('data-guid',[settings['guid']])[0]
    if settings['api'] not in ['https://insight-api-channel14.univtec.com/','https://insight-api-shared.univtec.com/']:raise ValueError('unknown_player')
    if settings['client'] not in ['channel14','i24israel']:raise ValueError('unknown_tenant')
    j=get_json(settings['api']+'cms/interface/vods/play?'+urllib.parse.urlencode({'relations':'true','filter':'guid||$eq||'+guid}),{'x-tenant-id':settings['client']})
    v=j.get('vod',{})
    if v.get('paidType') or v.get('approved') is not True:raise ValueError('playback_restricted')
    files=sorted([f for f in v.get('content',[]) if f.get('type')=='video' and f.get('format')=='mp4'],key=lambda f:int(f.get('resolution','99999x0').split('x')[0]))
    return [files[-1]['downloadUrl']] if files else []

def article(url):
    kind=source(url)
    if urllib.parse.urlsplit(url).hostname=='www.youtube.com':
        if not kind:raise ValueError('untrusted_publisher')
        title=YOUTUBE_ITEMS.get(canonical(url))
        if not title:raise ValueError('publisher_item_not_in_feed')
        remember_date(url,PUBLICATION_DATES.get(canonical(url)))
        return title,[url]
    if kind=='i24':
        slug=urllib.parse.urlsplit(url).path.rstrip('/').split('/')[-1];j=get_json('https://api.i24news.tv/v2/he/contents/'+slug)
        if j.get('premium') or not recent(j.get('publishedAt')):raise ValueError('not_public_or_old')
        remember_date(url,j.get('publishedAt'))
        media=[x['sourceUrl'] for x in walk(j.get('parsedBody',[])) if x.get('type')=='immergoVideo' and not x.get('isLive') and x.get('sourceUrl')]
        return j['title'],list(dict.fromkeys(media))
    if kind=='reshet':
        item=RESHET_ITEMS.get(canonical(url))
        if item and (item.get('video') or {}).get('kalturaId'):j={'Content':{'Item':item},'PageMeta':{'title':item['title']}}
        else:j=reshet_data(url)
        x=j.get('Content',{}).get('Item',{});info=j.get('SEO',{}).get('schema',{}).get('newsArticle',{})
        remember_date(url,info.get('datePublished') or x.get('publishDate'))
        title=x.get('title') or j['PageMeta']['title']
        if not collectible(title):return title,[]
        entry=(x.get('video') or {}).get('kalturaId');return clean(title),kaltura(entry) if entry else []
    if kind=='kan' and url in KAN_PAGES:
        frag=KAN_PAGES[url]
        title,date,_,_=article_metadata(frag,kind,url)
        if title and publication_time(date):
            remember_date(url,date)
            if not collectible(title):raise ValueError('missing_article_title')
            return title,kan_public.videos(frag,url)
    page,title,date,objects,page_data=article_page(url,kind)
    if kind=='c14' and publication_time(date) is None:
        # Shows which page shape lacks a date, so the next change can be made from evidence.
        types=sorted({str(x.get('@type')) for x in objects if x.get('@type')})
        print('c14_page_shape','bytes',len(page),'ld_json',len(re.findall(r'application/ld\+json',page,re.I)),'next_data',int('__NEXT_DATA__' in page),'schemas',','.join(types),'title',title[:80],flush=True)
    if kind=='kan' and publication_time(date) is None and KAN_SHAPE_LOGS[0]<3:
        # Direct Kan pages (used when the Israeli service is down) lack a date; show their shape.
        KAN_SHAPE_LOGS[0]+=1
        types=sorted({str(x.get('@type')) for x in objects if x.get('@type')})
        metas=sorted(set(re.findall(r'<meta\b[^>]*(?:property|name|itemprop)=["\']([^"\']*(?:date|time|publish)[^"\']*)["\']',page,re.I)))[:8]
        print('kan_page_shape','bytes',len(page),'ld_json',len(re.findall(r'application/ld\+json',page,re.I)),'next_data',int('__NEXT_DATA__' in page),'redge',int('data-redge-config' in page),'schemas',','.join(types),'date_meta',','.join(metas),'title',title[:80],flush=True)
    remember_date(url,date)
    # The official election section is an editorial relevance signal too.
    if not collectible(title):raise ValueError('missing_article_title')
    if kind in EXTRA_VIDEO_LISTINGS and not appropriate(title):return title,[]
    if kind=='kan' and (kan_public.episode(url) or 'data-redge-config' in page):
        return title,kan_public.videos(page,url)
    if kind=='n12':
        media=[]
        for video in mako_videos(page_data,objects):
            try:media.append(next(iter(mako_media(video)),None))
            except Exception as error:
                media.append(None)
                print('clip_failed','n12',error_code(error),flush=True)
        return title,media
    media=[]
    for obj in objects:
        if any(t in ['VideoObject','AudioObject'] for t in schema_types(obj)):
            if isinstance(obj.get('contentUrl'),str) and urllib.parse.urlsplit(obj['contentUrl']).scheme=='https':media.append(obj['contentUrl'])
            elif kind=='c14' and str(obj.get('embedUrl','')).startswith('https://snippet.univtec.com/'):media.extend(immergo(obj['embedUrl']))
    return title,list(dict.fromkeys(media))

def hls_input(url,depth=0):
    public_url(url)
    if depth>4:raise ValueError('nested_playlist')
    if not re.search(r'\.m3u8(?:\?|$)',url,re.I):return url
    text=fetch(url).decode()
    if re.search(r'#EXT-X-KEY:(?![^\r\n]*METHOD=NONE)',text):raise ValueError('encrypted_media')
    lines=[s.strip() for s in text.splitlines() if s.strip()]
    audio=[];variants=[]
    for i,line in enumerate(lines):
        for uri in re.findall(r'URI="([^"]+)"',line):public_url(urllib.parse.urljoin(url,uri))
        if line.startswith('#EXT-X-MEDIA:') and 'TYPE=AUDIO' in line:
            match=re.search(r'URI="([^"]+)"',line)
            if match:audio.append(urllib.parse.urljoin(url,match[1]))
        if line.startswith('#EXT-X-STREAM-INF:') and i+1<len(lines):variants.append((int(re.search(r'BANDWIDTH=(\d+)',line)[1]),urllib.parse.urljoin(url,lines[i+1])))
    if audio:return hls_input(audio[0],depth+1)
    if variants:return hls_input(min(variants)[1],depth+1)
    if '#EXT-X-ENDLIST' not in text:raise ValueError('live_media')
    for line in lines:
        if not line.startswith('#'):public_url(urllib.parse.urljoin(url,line))
    return url

def dash_input(url):
    public_url(url)
    root=ET.fromstring(fetch(url))
    if root.attrib.get('type','static')!='static':raise ValueError('live_media')
    for element in root.iter():
        name=element.tag.rsplit('}',1)[-1]
        if name=='ContentProtection':raise ValueError('encrypted_media')
        if name in ['BaseURL','Location'] and element.text:public_url(urllib.parse.urljoin(url,element.text.strip()))
        for key,value in element.attrib.items():
            if key.rsplit('}',1)[-1] in ['href','media','initialization','sourceURL']:
                public_url(urllib.parse.urljoin(url,value))
    return url

def make_audio(url,destination):
    if urllib.parse.urlsplit(url).hostname=='www.youtube.com':
        original=destination.with_suffix('.input.m4a')
        params=urllib.parse.parse_qs(urllib.parse.urlsplit(url).query);channel=params.get('channel_id',[''])[0]
        if channel and channel not in YOUTUBE_CHANNELS:raise ValueError('untrusted_publisher')
        video_url='https://www.youtube.com/watch?'+urllib.parse.urlencode({'v':params['v'][0]})
        filters='!is_live & !is_upcoming'+(' & channel_id = '+channel if channel else '')
        subprocess.run([os.sys.executable,'-m','yt_dlp','--no-playlist','--no-warnings','--socket-timeout','20','--js-runtimes','node','--match-filter',filters,'-f','bestaudio/best','-o',str(original),video_url],check=True,capture_output=True,timeout=180)
        subprocess.run(['ffmpeg','-nostdin','-v','error','-i',str(original),'-vn','-ac','1','-ar','8000','-codec:a','libmp3lame','-b:a','32k','-y',str(destination)],check=True,capture_output=True,timeout=180)
        original.unlink(missing_ok=True)
    else:
        url=dash_input(url) if re.search(r"\.mpd(?:\?|$)",url,re.I) else hls_input(url)
        subprocess.run(['ffmpeg','-nostdin','-v','error','-user_agent',UA,'-protocol_whitelist','http,https,tcp,tls','-i',url,'-map','0:a:0','-vn','-ac','1','-ar','8000','-codec:a','libmp3lame','-b:a','32k','-y',str(destination)],check=True,capture_output=True,timeout=180)
    if not 0<destination.stat().st_size<=24*1024*1024:raise ValueError('audio_size')
    info=json.loads(subprocess.check_output(['ffprobe','-v','error','-show_entries','format=duration','-of','json',str(destination)]));duration=float(info['format']['duration'])
    if not duration>0:raise ValueError('empty_audio')
    return duration

def authorization(endpoint):
    if os.environ.get('COLLECTOR_ADMIN_TOKEN'):return os.environ['COLLECTOR_ADMIN_TOKEN']
    request_url=os.environ['ACTIONS_ID_TOKEN_REQUEST_URL']+'&audience='+urllib.parse.quote(endpoint,safe='')
    return get_json(request_url,{'Authorization':'Bearer '+os.environ['ACTIONS_ID_TOKEN_REQUEST_TOKEN']})['value']
def worker_error_detail(error):
    """The server's own short error code, reduced to safe characters for the log."""
    try:detail=json.loads(error.read(4096)).get('error','')
    except Exception:return ''
    return re.sub(r'[^A-Za-z0-9_:. -]','',str(detail))[:160]
def worker(endpoint,path,body=None,headers=None):
    auth=authorization(endpoint)
    try:return json.loads(fetch(endpoint+path,{'Authorization':'Bearer '+auth,**(headers or {})},body,timeout=100))
    except urllib.error.HTTPError as error:
        # Name the route and the server's reason; without them a failed run cannot be diagnosed.
        # The body can be read only once: keep the reason on the error for callers that branch on it.
        detail=worker_error_detail(error);error.detail=detail
        print('worker_request_failed','/'.join(path.split('/')[:3]),error.code,detail,flush=True)
        raise

def failure_bucket(url):
    return 'reshet_youtube' if urllib.parse.urlsplit(url).hostname=='www.youtube.com' else source(url)

def main():
    parser=argparse.ArgumentParser();parser.add_argument('--endpoint',required=True);parser.add_argument('--max-files',type=int,default=16);parser.add_argument('--deadline-seconds',type=int,default=540);parser.add_argument('--dry-run',action='store_true');args=parser.parse_args()
    global ENDPOINT
    endpoint=args.endpoint.rstrip('/');ENDPOINT=endpoint;start=time.monotonic();state=worker(endpoint,'/collector/state');uploaded=set(state['uploaded']);seen=set(state['seen']);RESHET_ITEMS.update(state.get('reshet_items',{}));candidates=discover()
    for url in state['todo']:
        try:
            key=canonical(url)
            cached=RESHET_ITEMS.get(key)
            if cached and cached.get('publishDate') and not recent(cached['publishDate']):continue
            candidates.setdefault(key,'')
        except ValueError:pass
    count=0;reports=[];failures={}
    with tempfile.TemporaryDirectory() as folder:
        for url in fair_candidates(candidates):
            if failures.get(failure_bucket(url),0)>=4:continue
            if time.monotonic()-start>args.deadline_seconds or count>=args.max_files:break
            if url in seen or (source(url)=='reshet' and url in uploaded):continue
            try:
                title,media=article(url)
                if not appropriate(title):reports.append({'url':url,'status':'blocked','error':'content_not_allowed'});print('skipped',source(url),'content_not_allowed',canonical(url),flush=True);continue
                if not media:reports.append({'url':url,'status':'no_media'});continue
                for index,clip in enumerate(media):
                    key=url+('#media='+str(index) if index else '')
                    if key in uploaded:continue
                    if failures.get(failure_bucket(url),0)>=4:break
                    if count>=args.max_files or time.monotonic()-start>args.deadline_seconds:break
                    if not clip:
                        reports.append({'url':key,'status':'blocked','error':'source_clip_unavailable'})
                        continue
                    if args.dry_run:print('discovered',source(url),title,index,flush=True);continue
                    try:
                        dest=Path(folder)/'audio.mp3';duration=make_audio(clip,dest)
                        meta=base64.b64encode(json.dumps({'url':key,'title':title+(' — קטע '+str(index+1) if index else ''),'duration':duration,'publishedAt':PUBLICATION_DATES[canonical(url)]},ensure_ascii=False).encode()).decode()
                        for attempt in range(4):
                            try:result=worker(endpoint,'/collector/ingest',dest.read_bytes(),{'X-Article-Meta':meta,'Content-Type':'audio/mpeg'});break
                            except urllib.error.HTTPError as e:
                                if e.code!=409 or attempt==3:raise
                                time.sleep(5)
                        uploaded.add(key)
                        if result.get('existing'):print('existing',source(url),result.get('file'),round(duration),flush=True)
                        else:count+=1;print('uploaded',source(url),result.get('file'),round(duration),flush=True)
                    except Exception as error:
                        code='content_not_allowed' if isinstance(error,urllib.error.HTTPError) and error.code==422 else error_code(error)
                        reports.append({'url':key,'status':'blocked','error':code})
                        if code != 'content_not_allowed':
                            bucket=failure_bucket(url);failures[bucket]=failures.get(bucket,0)+1
                        print('clip_failed',source(url),code,canonical(url),index,flush=True)
            except Exception as e:
                code=error_code(e)
                if code not in ('stale_or_missing_publication_date','not_election_article','not_public_or_old','content_not_allowed'):
                    bucket=failure_bucket(url);failures[bucket]=failures.get(bucket,0)+1
                reports.append({'url':url,'status':'blocked','error':code});print('article_failed',source(url),error_code(e),canonical(url),flush=True)
    if reports and not args.dry_run:
        for offset in range(0,len(reports),100):
            worker(endpoint,'/collector/report',json.dumps({'items':reports[offset:offset+100]}).encode(),{'Content-Type':'application/json'})
    print('complete',count,'uploads',len(reports),'reports',flush=True)
    if collection_failed(count,reports):raise SystemExit('collection_failed: no uploads and unresolved media/source errors; see article_failed records')
if __name__=='__main__':main()

