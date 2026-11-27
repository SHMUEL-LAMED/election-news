#!/usr/bin/env python3
"""Collect public original election broadcasts; secrets stay in the IVR Worker."""
import argparse, base64, concurrent.futures, datetime as dt, html, ipaddress, json
import os, re, socket, subprocess, tempfile, time, urllib.error, urllib.parse, urllib.request
from html.parser import HTMLParser
from http.cookiejar import CookieJar
from pathlib import Path
from xml.etree import ElementTree as ET

UA='Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
HOSTS={'mako.co.il':'n12','n12.co.il':'n12','13tv.co.il':'reshet','kan.org.il':'kan','c14.co.il':'c14','i24news.tv':'i24',
       'kikar.co.il':'kikar','jdn.co.il':'jdn','ynet.co.il':'ynet','walla.co.il':'walla','maariv.co.il':'maariv','emess.co.il':'emess'}
# News websites: only their news sections are read (no culture, sport, music or lifestyle sections).
# The Worker's SOURCES list carries the same article patterns; keep both in step.
NEWS_SITES={
    'kikar':{'domain':'kikar.co.il','pages':['https://www.kikar.co.il/','https://www.kikar.co.il/political-news'],
             'article':r'/(?:(?:israel-news|world-news|haredim-news|political-news|friday-night-studio|law-and-order)/[a-z0-9-]+|videos/ayom-bakikar/[a-z0-9-]+)'},
    'jdn':{'domain':'jdn.co.il','pages':['https://www.jdn.co.il/','https://www.jdn.co.il/news/'],
           'article':r'/(?:news|flashes|municipal|economy|j_world)/\d+/?'},
    'ynet':{'domain':'ynet.co.il','pages':['https://www.ynet.co.il/news'],'article':r'/news/article/[a-z0-9]+'},
    'walla':{'domain':'walla.co.il','pages':['https://www.walla.co.il/news','https://www.walla.co.il/news/politics'],
             'article':r'/news/(?:politics|israel|military|world|opinions)/\d+'},
    'maariv':{'domain':'maariv.co.il','pages':['https://www.maariv.co.il/news','https://www.maariv.co.il/news/politics'],
              'article':r'/news/(?:politics|israel|military|law|world|opinions)/article-\d+'},
    # Emess (Kol Chai group radio): the site's own public list of recent news clips ("קצרים").
    'emess':{'domain':'emess.co.il','pages':['https://www.emess.co.il/api/audio/LastAryo?post_type=post&per_page=60&page=1'],
             'article':r'/radio/\d+'},
}
EMESS_ITEMS={}
MAX_SITE_CLIPS=3
SITE_LINK_LIMIT=25
SITE_TITLE_SUFFIX=re.compile(r'\s*[|\-–]\s*(?:חדשות מעריב|מעריב|ynet|וואלה|כיכר השבת|JDN|האזינו)\s*$',re.I)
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

def direct_fetch(url,headers=None,data=None,timeout=30):
    public_url(url)
    req=urllib.request.Request(url,data=data,headers={'User-Agent':UA,**(headers or {})})
    try:response=OPENER.open(req,timeout=timeout)
    except urllib.error.HTTPError as error:
        if error.code!=403 or data is not None or not source(url):raise
        error.close()
        response=OPENER.open(urllib.request.Request(url,headers={'User-Agent':'Mozilla/5.0',**(headers or {})}),timeout=timeout)
    with response as r:
        b=r.read(8*1024*1024+1)
        if len(b)>8*1024*1024: raise ValueError('response_too_large')
        return b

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
    except (urllib.error.URLError,TimeoutError,ValueError):
        if not ENDPOINT or data is not None or not source(url):raise
        # A second network location reads only the allowlisted official source.
        body=direct_fetch(ENDPOINT+'/collector/source?'+urllib.parse.urlencode({'url':url}),
                          {'Authorization':'Bearer '+authorization(ENDPOINT)},timeout=timeout)
        if source_failure(body):raise ValueError('source_access_error')
        return body

def error_code(error):
    if isinstance(error,urllib.error.HTTPError):return 'http_'+str(error.code)
    if isinstance(error,subprocess.CalledProcessError):
        # Classify known failures without exposing signed media URLs or raw stderr.
        detail=error.stderr or b''
        if isinstance(detail,bytes):detail=detail.decode('utf-8','replace')
        detail=detail.lower()
        for marker,code in [
            ('sign in to confirm','publisher_login_required'),
            ('requested format is not available','media_format_unavailable'),
            ('http error 403','media_http_403'),
            ('403 forbidden','media_http_403'),
            ('http error 404','media_http_404'),
            ('server returned 404','media_http_404'),
            ('protocol not on whitelist','media_protocol_rejected'),
            ('invalid data found','media_invalid_data'),
            ('does not contain any stream','media_no_audio'),
            ('matches no streams','media_no_audio'),
        ]:
            if marker in detail:return code
        return 'media_process_failed' 
    if isinstance(error,ValueError):return str(error)[:100]
    return type(error).__name__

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
    if source(url) in NEWS_SITES: host='www.'+NEWS_SITES[source(url)]['domain']
    return urllib.parse.urlunsplit(('https',host,u.path,'',''))
def site_article(url):
    """The news-site source of an article link in an allowed news section, else None."""
    kind=source(url)
    if kind not in NEWS_SITES:return None
    u=urllib.parse.urlsplit(url)
    return kind if u.scheme=='https' and re.fullmatch(NEWS_SITES[kind]['article'],u.path) else None
def relevant(title):
    return bool(re.search('סקר|מנדטים|בחירות|אחוז החסימה|קמפיין|פריימריז',title)) and not re.search(r'בחירות (בארה[״"]ב|בארצות הברית|בצרפת|בבריטניה|לרשות הפלסטינית)',title)
def collectible(title):
    return isinstance(title,str) and len(clean(title))>=4

# Same modesty filter as worker.mjs (isAppropriate); the worker refuses these titles with 422 content_not_allowed.
INAPPROPRIATE=re.compile(r'(?<![\u05D0-\u05EA])[ובהלמשכ]{0,2}(?:(?:מין|מיני|מינית|מיניים|מיניות|עירום|אונס|בגידה|רומן)(?![\u05D0-\u05EA])|אינטימ|הטרד[הות]|תקיפ[הת]\s*מינית?(?![\u05D0-\u05EA])|מעשה\s*מגונה|פדופיל|פורנו)')
def appropriate(title):
    return not INAPPROPRIATE.search(str(title or ''))

# Outcomes that say nothing about a source's health. A clip with no sound track (silent
# field footage on the news websites) is one of them.
IGNORED_OUTCOMES={'stale_or_missing_publication_date','not_election_article','not_public_or_old','content_not_allowed','media_no_audio','outside_news_section','publisher_item_not_in_feed'}
def collection_failed(count,reports):
    return count==0 and any(x.get('status')=='blocked' and x.get('error') not in IGNORED_OUTCOMES for x in reports)

def fair_candidates(candidates):
    groups={}
    for url in candidates:groups.setdefault(source(url),[]).append(url)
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

def ld_types(obj):
    value=obj.get('@type')
    return {x for x in ([value] if isinstance(value,str) else value if isinstance(value,list) else []) if isinstance(x,str)}

def next_data(page):
    match=re.search(r'<script\b[^>]*id=["\']__NEXT_DATA__["\'][^>]*>([\s\S]*?)</script>',page,re.I)
    return json.loads(match[1]) if match else {}

def article_metadata(page,kind):
    objects=list(ld(page))
    page_data=next_data(page).get('props',{}).get('pageProps',{}).get('pageData',{}) if kind=='n12' else {}
    # Some N12 responses publish the article schema only in Next's page data.
    # Never use navigation dates, dateModified, or today's date as publication.
    schema=page_data.get('seo',{}).get('schema',{})
    if isinstance(schema,dict):objects.extend(walk(schema))
    articles=[x for x in objects if any(t in ['NewsArticle','OpinionNewsArticle','Article'] for t in ([x.get('@type')] if isinstance(x.get('@type'),str) else x.get('@type',[])))]
    if not articles and kind in NEWS_SITES:
        # A news site's video page describes itself only as the clip it carries.
        articles=[{'headline':x.get('name'),'datePublished':x.get('uploadDate')} for x in objects if 'VideoObject' in ld_types(x)][:1]
    news=next((x for x in articles if x.get('datePublished')),next(iter(articles),{}))
    title=clean(news.get('headline') or page_data.get('header',{}).get('title',{}).get('text') or next(iter(re.findall(r'<h1\b[^>]*>([\s\S]*?)</h1>',page,re.I)),''))
    if kind in NEWS_SITES:title=SITE_TITLE_SUFFIX.sub('',title)
    date=news.get('datePublished')
    if not date and kind=='n12':
        date=page_data.get('header',{}).get('publishDate',{}).get('datetime') or page_data.get('seo',{}).get('publishedTime')
    return title,date,objects,page_data

def article_page(url,kind):
    variants=[url]
    if kind=='n12':
        path=urllib.parse.urlsplit(url).path
        variants=['https://'+host+path for host in ['mobile.mako.co.il','www.mako.co.il','www.n12.co.il']]
    error=None
    for variant in variants:
        try:
            page=fetch(variant).decode()
            title,date,objects,data=article_metadata(page,kind)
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
    for x in [header.get('mainVideo')]+list(walk(page_data.get('content',{}))):
        if not isinstance(x,dict) or not all(x.get(k) for k in ['videoVcmId','videoChannelId','videoGalleryChannelId']):continue
        if x.get('isLive'):continue
        if x['videoVcmId'] not in seen:videos.append(x);seen.add(x['videoVcmId'])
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
        if tag=='a':
            # One malformed href (e.g. "http://[placeholder]") must not discard the whole page.
            try:self.current=[urllib.parse.urljoin(self.base,dict(attrs).get('href') or ''),dict(attrs).get('title') or '']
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
        except (urllib.error.URLError,ValueError,TimeoutError) as error:last=error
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

def emess_clips(items,add):
    """Recent news clips from Emess's public list; each names its own recorded audio files."""
    found=0
    for item in items if isinstance(items,list) else []:
        if found>=SITE_LINK_LIMIT:break
        if not isinstance(item,dict) or item.get('post_type')!='post' or not re.fullmatch(r'\d{1,12}',str(item.get('id',''))):continue
        title=SITE_TITLE_SUFFIX.sub('',clean(str(item.get('title') or '')))
        if not collectible(title) or not appropriate(title) or not recent(item.get('date_iso')):continue
        audio=[x.get('audio_file') for x in item.get('audios_in_content') or [] if isinstance(x,dict)]
        audio=[x for x in audio if isinstance(x,str) and x.startswith('https://www.emess.co.il/wp-content/uploads/') and re.search(r'\.(?:mp3|m4a)$',x,re.I)]
        if not audio:continue
        url='https://www.emess.co.il/radio/'+str(item['id'])
        EMESS_ITEMS[url]={'title':title,'date':item['date_iso'],'audio':list(dict.fromkeys(audio))[:MAX_SITE_CLIPS]}
        if add(url,title):found+=1
    return found

def discover_sites(kinds,add):
    for kind in kinds:
        if kind not in NEWS_SITES:continue
        found=0
        for url in NEWS_SITES[kind]['pages']:
            try:
                if kind=='emess':found+=emess_clips(get_json(url),add);continue
                parser=Links(url);parser.feed(fetch(url).decode('utf-8','replace'))
                for link,title in parser.links:
                    if found>=SITE_LINK_LIMIT:break
                    if site_article(link)==kind and appropriate(title) and add(link,title):found+=1
            except Exception as e:print('source_failed',kind,error_code(e),flush=True)
        print('site_links',kind,found,flush=True)

def discover(news_sites=()):
    candidates={}
    def add(url,title):
        if source(url) and collectible(clean(title)):
            try:
                key=canonical(url);new=key not in candidates;candidates[key]=clean(title);return new
            except ValueError:pass
        return False
    discover_sites(news_sites,add)
    for url in ['https://mobile.mako.co.il/news','https://mobile.mako.co.il/news-israel-elections','https://www.kan.org.il/content/kan-news/','https://www.c14.co.il/']:
        try:
            page=fetch(url).decode()
            if source(url)=='n12':
                # Read dated editorial teasers instead of footer/legal/archive links.
                data=next_data(page).get('props',{}).get('pageProps',{}).get('pageData',{})
                teasers=[x for x in walk(data) if isinstance(x.get('itemUrl'),dict) and isinstance(x.get('title'),dict)]
                for x in teasers:
                    link=x['itemUrl'].get('url','');date=(x.get('date') or {}).get('datetime')
                    if 'Article-' in link and (not date or recent(date)):add(link,x['title'].get('text',''))
                if teasers:continue
            parser=Links(url);parser.feed(page)
            for link,title in parser.links:
                if re.search(r'Article-[a-f0-9]+|/article/\d+|/content/kan-news/[^/]+/\d+',link):add(link,title)
        except Exception as e:print('source_failed',source(url),error_code(e),flush=True)
    reshet_ok=False
    for path in ['/news/','/news/politics/politics/','/tags/survey/']:
        try:
            data=reshet_data('https://13tv.co.il'+path);reshet_ok=True
            for item in walk(data.get('Content',{})):
                if item.get('link') and item.get('title') and recent(item.get('publishDate')):
                    link=urllib.parse.urljoin('https://13tv.co.il',item['link']);add(link,str(item['title'])+' '+str(item.get('secondaryTitle') or ''))
                    if source(link)=='reshet' and canonical(link) in candidates:RESHET_ITEMS[canonical(link)]=item
        except Exception as e:print('source_failed','reshet',error_code(e),flush=True)
    if not reshet_ok:
        catalog=Path(__file__).with_name('reshet-seed.json')
        if catalog.exists():
            for item in json.loads(catalog.read_text())['items']:
                if source(item['url'])!='reshet' or not re.fullmatch(r'[A-Za-z0-9_]+',item['kalturaId']) or not recent(item['publishDate']):continue
                url=canonical(item['url']);add(url,item['title']+' בחירות')
                RESHET_ITEMS.setdefault(url,{'title':item['title'],'secondaryTitle':'בחירות','publishDate':item['publishDate'],'video':{'kalturaId':item['kalturaId']}})
        for channel in YOUTUBE_CHANNELS:
            try:candidates.update(official_youtube(channel))
            except Exception as error:print('source_failed','reshet_youtube',error_code(error),flush=True)
    try:
        for cat in [None,483,487]:
            for item in get_json('https://api.i24news.tv/v2/he/contents?'+urllib.parse.urlencode({**({'category':cat} if cat is not None else {}),'page':1,'limit':12,'countable':1,'inSlider':0,'sort':'-sortDate'})):
                if recent(item.get('publishedAt')):add(item['frontendUrl'],item.get('title','')+' בחירות')
    except Exception as e:print('source_failed','i24',error_code(e),flush=True)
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
    return [re.sub(r'/flavorIds/[^/]+','/flavorIds/'+flavors[0]['id'],source['url'])] if flavors else []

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
    return [files[0]['downloadUrl']] if files else []

def maariv_media(embed):
    """Maariv's own player: the article names a media id, the public media API names its stream."""
    u=urllib.parse.urlsplit(html.unescape(str(embed or '')))
    if u.scheme!='https' or u.hostname!='player.maariv.co.il':return []
    media_id=urllib.parse.parse_qs(u.query).get('media',[''])[0]
    if not re.fullmatch(r'\d{1,12}',media_id):return []
    data=get_json('https://dal.walla.co.il/media/'+media_id+'?origin=player.maariv.co.il').get('data') or {}
    if not appropriate(data.get('title')):return []
    video=data.get('video') or {}
    streams=[video.get('url')]+[x.get('stream_url') for x in video.get('stream_urls') or [] if isinstance(x,dict)]
    url=next((x for x in streams if isinstance(x,str) and x.startswith('https://')),None)
    return [url] if url else []

def archive_footage(url,now=None):
    """ynet files sit in a month folder (/MMYY/); its JSON-LD repeats the article date, so the folder tells old footage."""
    match=re.match(r'https://vod-[a-z]+\.ynethd\.com/(\d\d)(\d\d)/',url)
    if not match or not 1<=int(match[1])<=12:return False
    now=now or dt.datetime.now(dt.timezone.utc)
    return (now.year*12+now.month)-((2000+int(match[2]))*12+int(match[1]))>1

def site_media(kind,page,objects):
    """The article's own clips: editorial JSON-LD media, never page-wide players, podcasts or read-aloud audio."""
    media=[]
    for obj in objects:
        if not ld_types(obj)&{'VideoObject','AudioObject'}:continue
        if not appropriate(obj.get('name')) or not appropriate(obj.get('description')):continue
        uploaded=obj.get('uploadDate')
        # Old file footage (e.g. a clip from a previous year) is not the news being reported.
        if uploaded and not recent(uploaded):continue
        url=obj.get('contentUrl')
        if isinstance(url,str) and url.startswith('https://'):
            if not archive_footage(url):media.append(url)
        elif kind=='maariv':
            try:media.extend(maariv_media(obj.get('embedUrl')))
            except Exception as error:print('clip_failed','maariv',error_code(error),flush=True)
    if not media and kind=='jdn':
        # JDN publishes its uploads only as a plain video element; one file per element.
        for block in re.findall(r'<video\b[\s\S]*?</video>',page,re.I):
            sources=[html.unescape(x) for x in re.findall(r'\bsrc=["\']([^"\']+)',block)]
            files=[x for x in sources if x.startswith('https://') and re.search(r'\.(?:mp4|m3u8|mp3)(?:\?|$)',x,re.I)]
            if files:media.append(next((x for x in files if re.search(r'\.mp4(?:\?|$)',x,re.I)),files[0]))
    return list(dict.fromkeys(media))[:MAX_SITE_CLIPS]

def article(url):
    kind=source(url)
    if kind=='emess':
        item=EMESS_ITEMS.get(canonical(url))
        if not item:raise ValueError('publisher_item_not_in_feed')
        remember_date(url,item['date'])
        return item['title'],item['audio']
    if kind in NEWS_SITES:
        if not site_article(url):raise ValueError('outside_news_section')
        page,title,date,objects,_=article_page(url,kind)
        remember_date(url,date)
        if not collectible(title):raise ValueError('missing_article_title')
        return title,site_media(kind,page,objects)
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
    page,title,date,objects,page_data=article_page(url,kind)
    remember_date(url,date)
    # The official election section is an editorial relevance signal too.
    if not collectible(title):raise ValueError('missing_article_title')
    if kind=='n12':
        media=[]
        for video in mako_videos(page_data,objects):
            try:media.append(next(iter(mako_media(video)),None))
            except Exception as error:
                media.append(None)
                print('clip_failed','n12',error_code(error),flush=True)
        return title,media
    media=[]
    for embed in re.findall(r'<iframe\b[^>]*src=[\"\']([^\"\']+)[\"\']',page,re.I):
        u=urllib.parse.urlsplit(html.unescape(embed));match=re.match(r'/embed/([A-Za-z0-9_-]{11})$',u.path)
        if kind=='kan' and u.hostname in ['www.youtube.com','www.youtube-nocookie.com','youtube.com'] and match:media.append('https://www.youtube.com/watch?v='+match[1])
    for obj in objects:
        if any(t in ['VideoObject','AudioObject'] for t in ([obj.get('@type')] if isinstance(obj.get('@type'),str) else obj.get('@type',[]))):
            if obj.get('contentUrl'):media.append(obj['contentUrl'])
            elif kind=='c14' and str(obj.get('embedUrl','')).startswith('https://snippet.univtec.com/'):media.extend(immergo(obj['embedUrl']))
    for block in re.findall(r'<(?:audio|video)\b[^>]*>[\s\S]*?</(?:audio|video)>',page,re.I):media.extend(html.unescape(x) for x in re.findall(r'\bsrc=["\']([^"\']+)',block))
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

def main():
    parser=argparse.ArgumentParser();parser.add_argument('--endpoint',required=True);parser.add_argument('--max-files',type=int,default=16);parser.add_argument('--deadline-seconds',type=int,default=540);parser.add_argument('--dry-run',action='store_true');args=parser.parse_args()
    global ENDPOINT
    endpoint=args.endpoint.rstrip('/');ENDPOINT=endpoint;start=time.monotonic();state=worker(endpoint,'/collector/state');uploaded=set(state['uploaded']);seen=set(state['seen']);RESHET_ITEMS.update(state.get('reshet_items',{}))
    # Read a news site only once the Worker accepts its uploads (an older Worker does not list sources).
    accepted=set(state.get('sources') or [])
    candidates=discover(news_sites=[x for x in NEWS_SITES if x in accepted]);candidates={**{url:item['title'] for url,item in state.get('reshet_items',{}).items() if recent(item.get('publishDate'))},**candidates}
    for url in state['todo']:
        try:candidates.setdefault(canonical(url),'')
        except ValueError:pass
    count=0;reports=[];failures={}
    with tempfile.TemporaryDirectory() as folder:
        for url in fair_candidates(candidates):
            if failures.get(source(url),0)>=4:continue
            if time.monotonic()-start>args.deadline_seconds or count>=args.max_files:break
            if url in seen or (source(url)=='reshet' and url in uploaded):continue
            try:
                title,media=article(url)
                if not appropriate(title):reports.append({'url':url,'status':'blocked','error':'content_not_allowed'});print('skipped',source(url),'content_not_allowed',canonical(url),flush=True);continue
                if not media:reports.append({'url':url,'status':'no_media'});continue
                for index,clip in enumerate(media):
                    key=url+('#media='+str(index) if index else '')
                    if key in uploaded:continue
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
                        print('clip_failed',source(url),code,canonical(url),index,flush=True)
            except Exception as e:
                # Older items in a news-site listing are expected; they must not stop the site's fresh items.
                if error_code(e) not in IGNORED_OUTCOMES:failures[source(url)]=failures.get(source(url),0)+1
                reports.append({'url':url,'status':'blocked','error':error_code(e)});print('article_failed',source(url),error_code(e),canonical(url),flush=True)
    if reports and not args.dry_run:worker(endpoint,'/collector/report',json.dumps({'items':reports[:100]}).encode(),{'Content-Type':'application/json'})
    print('complete',count,'uploads',len(reports),'reports',flush=True)
    if collection_failed(count,reports):raise SystemExit('collection_failed: no uploads and unresolved media/source errors; see article_failed records')
if __name__=='__main__':main()

