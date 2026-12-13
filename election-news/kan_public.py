"""Public news videos only: bind the Redge VOD player to this article's numeric ID."""
import re,json,urllib.parse,html
from html.parser import HTMLParser

LISTINGS=('https://www.kan.org.il/lobby/newstv/','https://www.kan.org.il/content/kan-news/newstv/p-963853/','https://www.kan.org.il/lobby/news/','https://www.kan.org.il/content/kan-news/newstv/p-11894/')
PATH=re.compile(r'/content/kan-news/newstv/p-\d+/s\d+/(\d+)/?$')
def episode(url):
    u=urllib.parse.urlsplit(url)
    return u.scheme=='https' and u.netloc in ('kan.org.il','www.kan.org.il') and PATH.fullmatch(u.path)

def videos(page,url):
    m=re.fullmatch(r'/content/kan-news/(?:newstv/p-\d+/s\d+|[a-z-]+)/(\d+)/?',urllib.parse.urlsplit(url).path)
    if not m:return []
    key=m[1]
    for name,raw in re.findall(r'<script\b[^>]*\bdata-redge-config=["\']([^"\']+)["\'][^>]*>(.*?)</script>',page,re.I|re.S):
        if name!='redge-player-'+key:continue
        try:cfg=json.loads(raw)
        except ValueError:continue
        if not isinstance(cfg,dict) or str(cfg.get('id'))!=key or cfg.get('containerId')!=name:continue
        if cfg.get('isLive') is not False or cfg.get('sourceType')!='hls':return []
        def enabled(v):
            return any(enabled(x) for x in v.values()) if isinstance(v,dict) else bool(v)
        if enabled(cfg.get('drm')):return []
        files=cfg.get('file')
        link=files.get('hls') if isinstance(files,dict) else None
        if not isinstance(link,str):continue
        if link.startswith('//'):link='https:'+link
        u=urllib.parse.urlsplit(link)
        if u.scheme=='https' and u.netloc in ('r.il.cdn-redge.media','kancdn.cdns.avcom-bezeq.tv','kancdn.medonecdn.net') and '/oil/kancdn/vod/' in u.path and u.path.endswith('/playlist.m3u8'):
            return [link]
    return []

def listings(collector):
    found={}
    for root in LISTINGS:
        try:
            parser=collector.Links(root)
            parser.feed(collector.fetch(root,timeout=15).decode())
            for url,title in parser.links:
                if episode(url):
                    found[collector.canonical(url)]=collector.clean(title)[:250] or 'כאן חדשות'
                    if len(found)>=128:break
        except Exception as error:print('kan_listing_failed',collector.error_code(error),flush=True)
    return dict(sorted(found.items(),key=lambda pair:int(episode(pair[0])[1]),reverse=True)[:32])
