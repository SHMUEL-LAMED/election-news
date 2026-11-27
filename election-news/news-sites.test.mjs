import test from 'node:test';
import assert from 'node:assert/strict';
import handler,{sourceFor,spokenIntro,run} from './worker.mjs';

const relay=url=>new Request('https://ivr.example/collector/source?url='+encodeURIComponent(url),{headers:{Authorization:'Bearer test-admin'}});

test('news websites are accepted only in their news sections',()=>{
 for(const [url,id] of [['https://www.kikar.co.il/israel-news/draft-law','kikar'],['https://www.kikar.co.il/videos/ayom-bakikar/today','kikar'],['https://www.jdn.co.il/news/2772560/','jdn'],['https://www.ynet.co.il/news/article/b1thfyukxe','ynet'],['https://www.walla.co.il/news/politics/383963262','walla'],['https://www.maariv.co.il/news/politics/article-1392527','maariv'],['https://www.ynet.co.il/news/article/b1thfyukxe#media=1','ynet'],['https://www.emess.co.il/radio/1970216','emess']])
  assert.equal(sourceFor(url)?.id,id,url);
 for(const url of ['https://www.ynet.co.il/entertainment/article/abc','https://www.kikar.co.il/music/song','https://www.walla.co.il/celebs/1','https://www.maariv.co.il/culture/article-1','https://www.jdn.co.il/womens-area/1/','https://www.emess.co.il/audio/podcast'])
  assert.equal(sourceFor(url),undefined,url);
});

test('spoken intro names the news website',()=>{
 assert.match(spokenIntro({source:'kikar',title:'חוק הגיוס',published_at:'2026-11-26T10:00:00Z'}),/האזינו לכתבה של כיכר השבת/);
 assert.match(spokenIntro({source:'ynet',title:'כתבה',published_at:'2026-11-26T10:00:00Z'}),/וויינט/);
 assert.match(spokenIntro({source:'emess',title:'כתבה',published_at:'2026-11-26T10:00:00Z'}),/אמס, קול חי/);
});

test('relay allows news-site section pages and the Maariv media API, nothing else',async()=>{
 const original=globalThis.fetch;const seen=[];
 globalThis.fetch=async url=>{seen.push(url);return new Response('{}',{headers:{'Content-Type':'application/json'}});};
 try{
  for(const url of ['https://www.walla.co.il/news/politics','https://dal.walla.co.il/media/4122044?origin=player.maariv.co.il','https://www.kikar.co.il/political-news','https://www.emess.co.il/api/audio/LastAryo?post_type=post&per_page=60&page=1'])
   assert.equal((await handler.fetch(relay(url),{ADMIN_TOKEN:'test-admin'},{})).status,200,url);
  for(const url of ['https://dal.walla.co.il/media/abc','https://www.walla.co.il/celebs','https://www.ynet.co.il/entertainment'])
   assert.equal((await handler.fetch(relay(url),{ADMIN_TOKEN:'test-admin'},{})).status,400,url);
 }finally{globalThis.fetch=original;}
 assert.equal(seen.length,4);
});

test('the Worker scan never rotates into the news websites',async()=>{
 const scanned=[];let queueArgs;
 const original=globalThis.fetch;globalThis.fetch=async url=>{scanned.push(String(url));throw Error('offline');};
 const env={DB:{prepare(sql){return{bind(...args){if(/ROW_NUMBER/.test(sql))queueArgs=args;return{run:async()=>({meta:{changes:1}}),all:async()=>({results:[]}),first:async()=>null};},all:async()=>({results:[]})};}}};
 const realNow=Date.now;
 try{for(let slot=0;slot<12;slot++){Date.now=()=>slot*600000+1;await run(env);}}finally{Date.now=realNow;globalThis.fetch=original;}
 assert.ok(scanned.length>0);
 assert.ok(scanned.every(u=>!/kikar|jdn|ynet|walla|maariv|emess/.test(u)),scanned.join(' '));
 assert.deepEqual(queueArgs,['kan','n12','reshet','c14','i24']);
});
