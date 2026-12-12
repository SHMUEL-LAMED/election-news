import {test} from 'node:test';
import assert from 'node:assert/strict';
import {createVideoMailBridge,validateVideoManifest,parseWomenFrameResult,archiveFilename} from './video-mail-bridge.mjs';

const owner='owner@example.test';
function setup(sendMail=true,extraGoogle=()=>null,options={}){
 const values=new Map(),calls=[],files=new Map(),days=[];
 const env={BUSINESS_EMAIL:owner,KV:{get:async k=>values.get(k)||null,put:async(k,v)=>values.set(k,v),delete:async k=>values.delete(k)}};
 let fail=false;
 const route=createVideoMailBridge({...options,sendMail,storeVideo:async(e,{name,bytes,day})=>{days.push(day);files.set(name,bytes);return {id:name,webViewLink:'https://drive.google.com/file/d/'+name+'/view'};},loadVideo:async(e,id)=>files.get(id),verify:async token=>{if(token!=='valid')throw Error('bad_signature');},google:async(e,url,options)=>{
  calls.push({url,options});const extra=await extraGoogle(e,url,options);if(extra!==null)return extra;if(url.endsWith('/profile'))return {emailAddress:owner};
  if(url.includes('messages?q='))return {messages:[]};
  if(url.endsWith('/send')){if(fail){const e=Error('rejected');e.status=403;throw e;}return {id:'gmail-confirmed'};}
  throw Error('unexpected_google_operation');
 }});
 const request=(path,body,headers={})=>new Request('https://mail.example'+path,{method:body===undefined?'GET':'POST',headers:{Authorization:'Bearer valid',...headers},body});
 const item={id:'https://www.mako.co.il/news/Article-123.htm',title:'כתבת בחירות',publishedAt:new Date().toISOString()};
 return {env,values,calls,days,route,request,item,setFail:x=>fail=x};
}
test('video manifest refuses private sources, credentials, duplicate IDs and old dates',()=>{
 const s=setup();for(const id of ['http://www.mako.co.il/x','https://mako.co.il.attacker.example/x','https://u:p@www.mako.co.il/x','https://127.0.0.1/x'])assert.throws(()=>validateVideoManifest({parts:1,items:[{...s.item,id}]}));
 assert.throws(()=>validateVideoManifest({parts:1,items:[s.item,s.item]}));
 assert.throws(()=>validateVideoManifest({parts:1,items:[{...s.item,publishedAt:'2020-01-01'}]}));
});
test('unauthenticated requests never touch the mailbox',async()=>{
 const s=setup();const r=await s.route(new Request('https://mail.example/news-video/state'),s.env);assert.equal(r.status,401);assert.equal(s.calls.length,0);
});
test('owner binding prevents forwarding through another account',async()=>{
 const s=setup();s.env.BUSINESS_EMAIL='other@example.com';const r=await s.route(s.request('/news-video/state'),s.env);assert.equal(r.status,502);assert.equal(s.calls.length,1);
});
test('confirmed MP4 parts go only to the owner and retries do not resend',async()=>{
 const s=setup();const b=await (await s.route(s.request('/news-video/start',JSON.stringify({items:[s.item],parts:1})),s.env)).json();
 const video=new Uint8Array([0,0,0,12,102,116,121,112,105,115,111,109]);const path=`/news-video/part/${b.id}/1`;
 const request=()=>s.request(path,video,{'Content-Type':'video/mp4','Content-Length':String(video.length)});
 const first=await (await s.route(request(),s.env)).json();assert.equal(first.complete,true);
 const again=await (await s.route(request(),s.env)).json();assert.equal(again.existing,true);
 const sends=s.calls.filter(x=>x.url.endsWith('/send'));assert.equal(sends.length,1);
 const raw=Buffer.from(sends[0].options.body.raw,'base64url').toString();assert.match(raw,new RegExp(`To: ${owner.replace(/[.*+?^${}()|[\]\\]/g,'\\$&')}`));assert.match(raw,/Content-Type: video\/mp4/);assert.match(raw,/Message-ID: <news-video-/);
 const state=JSON.parse(s.values.get('news-video:state'));assert.equal(state.sent[0].id,s.item.id);
});
test('failed Gmail delivery keeps the pending digest and does not mark it sent',async()=>{
 const s=setup();const b=await (await s.route(s.request('/news-video/start',JSON.stringify({items:[s.item],parts:1})),s.env)).json();s.setFail(true);
 const v=new Uint8Array([0,0,0,12,102,116,121,112,105,115,111,109]);const r=await s.route(s.request(`/news-video/part/${b.id}/1`,v,{'Content-Type':'video/mp4','Content-Length':'12'}),s.env);
 assert.equal(r.status,502);assert.ok(s.values.has('news-video:pending'));assert.ok(!s.values.has('news-video:state'));
});

const tinyVideo=new Uint8Array([0,0,0,12,102,116,121,112,105,115,111,109]);
test('Eretz exception archives original then separate blur, rejects unrelated raw video, and never sends mail',async()=>{
 const s=setup(false,()=>null,{requireWomenBlur:true});
 const headers={'Content-Type':'video/mp4','Content-Length':'12','X-Eretz-Source':'https://www.mako.co.il/mako-vod-keshet/eretz_nehederet-s24/VOD-abc123.htm','X-Eretz-Variant':'original','X-Eretz-Part':'1','X-Eretz-Parts':'1'};
 const send=h=>s.route(s.request('/news-video/eretz',tinyVideo,{...headers,...h}),s.env);
 assert.equal((await send({'X-Eretz-Source':s.item.id})).status,400);
 assert.equal((await send({'X-Eretz-Variant':'blurred'})).status,409);
 const first=await(await send({})).json();assert.equal(first.ok,true);
 const again=await(await send({})).json();assert.equal(again.existing,true);assert.equal(again.id,first.id);
 const blurred=await(await send({'X-Eretz-Variant':'blurred','X-News-Filter':'women-body-v1'})).json();assert.equal(blurred.ok,true);assert.notEqual(blurred.id,first.id);
 assert.equal(Object.keys((await(await s.route(s.request('/news-video/eretz'),s.env)).json()).files).length,2);
 assert.equal(s.calls.filter(x=>x.url.includes('messages')).length,0);
 assert.equal(s.values.has('news-video:pending'),false);
});
async function upload(s,b,part){return s.route(s.request(`/news-video/part/${b.id}/${part}`,tinyVideo,{'Content-Type':'video/mp4','Content-Length':'12'}),s.env);}
test('two MP4 files produce exactly one mail after both arrive, including after retry',async()=>{
 const s=setup();const b=await(await s.route(s.request('/news-video/start',JSON.stringify({items:[s.item],parts:2})),s.env)).json();
 assert.equal((await(await upload(s,b,1)).json()).staged,true);
 assert.equal(s.calls.filter(x=>x.url.endsWith('/send')).length,0);
 assert.equal((await(await upload(s,b,2)).json()).complete,true);
 await upload(s,b,2);
 const sends=s.calls.filter(x=>x.url.endsWith('/send'));assert.equal(sends.length,1);
 const raw=Buffer.from(sends[0].options.body.raw,'base64url').toString();
 assert.equal((raw.match(/Content-Disposition: attachment/g)||[]).length,2);
 assert.match(raw,/filename="כתבת בחירות — [a-f0-9]+-1.mp4"/);assert.match(raw,/filename="כתבת בחירות — [a-f0-9]+-2.mp4"/);
});
test('oversized batch sends one mail with all private Drive links and no attachments',async()=>{
 const s=setup();const b=await(await s.route(s.request('/news-video/start',JSON.stringify({items:[s.item],parts:3})),s.env)).json();
 for(let part=1;part<=2;part++)s.values.set(`news-video:file:${b.id}:${part}`,JSON.stringify({id:'saved'+part,name:'news-'+part+'.mp4',url:'https://drive.google.com/file/d/saved'+part+'/view',size:8*1024*1024}));
 const result=await(await upload(s,b,3)).json();assert.equal(result.complete,true);
 const sends=s.calls.filter(x=>x.url.endsWith('/send'));assert.equal(sends.length,1);
 const raw=Buffer.from(sends[0].options.body.raw,'base64url').toString();assert.doesNotMatch(raw,/Content-Disposition: attachment/);
 const body=Buffer.from(raw.split('Content-Transfer-Encoding: base64\r\n\r\n')[1].split('\r\n--')[0].replace(/\s/g,''),'base64').toString();
 assert.match(body,/saved1/);assert.match(body,/saved2/);assert.match(body,/-3.mp4/);
});

test('each video part goes to the original Israel publication day, not the batch day',async()=>{
 const s=setup(false);
 const item=(slug,publishedAt)=>({id:'https://www.mako.co.il/news/Article-'+slug+'.htm',title:'כתבת בחירות',publishedAt});
 const items=[item('A','2026-10-31T21:59:59Z'),item('B','2026-10-31T22:00:00Z')];
 const manifest=validateVideoManifest({items,parts:3,partItemIndices:[0,0,1]},Date.parse('2026-11-01T08:00:00Z'));
 const b={...manifest,id:'a'.repeat(64),delivery:'drive-only',createdAt:Date.parse('2026-11-02T08:00:00Z'),sent:[]};
 s.values.set('news-video:pending',JSON.stringify(b));
 await upload(s,b,1);await upload(s,b,1);await upload(s,b,2);await upload(s,b,3);
 assert.deepEqual(s.days,['2026-10-31','2026-10-31','2026-11-01']);
});

test('invalid part-to-source mapping is refused',()=>{
 const s=setup(),items=[s.item,{...s.item,id:s.item.id+'#media=1'}];
 for(const indices of [[0,0,0],[1,0,1],[0,0,2],[0,1],['0',0,1]]){
  assert.throws(()=>validateVideoManifest({items,parts:3,partItemIndices:indices}),/invalid_part_item_indices/);
 }
});

test('older pending batch gains a mapping on retry without replacing publication metadata',async()=>{
 const s=setup(false),items=[s.item,{...s.item,id:s.item.id+'#media=1',publishedAt:new Date(Date.now()-86400000).toISOString()}];
 const start=manifest=>s.route(s.request('/news-video/start',JSON.stringify(manifest)),s.env);
 const first=await (await start({items,parts:3})).json();
 assert.equal((await upload(s,first,1)).status,502);
 assert.equal(s.days.length,0);
 const retry=await(await start({items,parts:3,partItemIndices:[0,0,1]})).json();
 assert.equal(retry.id,first.id);
 assert.deepEqual(retry.partItemIndices,[0,0,1]);
 assert.equal((await start({items,parts:3,partItemIndices:[0,1,1]})).status,409);
 assert.equal((await start({items:[...items].reverse(),parts:3,partItemIndices:[0,0,1]})).status,409);
 await upload(s,retry,1);await upload(s,retry,2);await upload(s,retry,3);
 assert.notEqual(s.days[0],s.days[2]);
 assert.equal(s.days[0],s.days[1]);
});

test('Drive-only mode archives every file without sending any email',async()=>{
 const s=setup(false);const b=await(await s.route(s.request('/news-video/start',JSON.stringify({items:[s.item],parts:2})),s.env)).json();
 await upload(s,b,1);const result=await(await upload(s,b,2)).json();
 assert.equal(result.archived,true);assert.equal(result.emails,0);
 assert.equal(s.calls.filter(x=>x.url.includes('messages')).length,0);
 assert.equal(JSON.parse(s.values.get('news-video:state')).sent[0].id,s.item.id);
 assert.equal(s.values.has('news-video:pending'),false);
});

test('completing a batch writes each KV key once, also when a refused attempt is retried',async()=>{
 // Cloudflare KV refuses a second write to one key within a second (429).
 const s=setup(false);const b=await(await s.route(s.request('/news-video/start',JSON.stringify({items:[s.item],parts:3})),s.env)).json();
 await upload(s,b,1);await upload(s,b,2);
 const writes=new Map(),original=s.env.KV.put;let refuse=true;
 s.env.KV.put=async(k,v)=>{writes.set(k,(writes.get(k)||0)+1);if(refuse&&k==='news-video:state')throw Error('KV PUT failed: 429 Too Many Requests');return original(k,v);};
 assert.equal((await upload(s,b,3)).status,502);
 assert.equal(Math.max(...writes.values()),1);
 writes.clear();refuse=false;
 const result=await(await upload(s,b,3)).json();
 assert.equal(result.ok,true);assert.equal(result.complete,true);
 assert.equal(Math.max(...writes.values()),1);
 assert.equal(s.values.has('news-video:pending'),false);
});
test('backfill recovers only this service MP4 attachments into the correct day without mail or duplicates',async()=>{
 const encoded=Buffer.from(tinyVideo).toString('base64url');
 const s=setup(false,async(e,url)=>{
  if(url.includes('messages?q='))return {messages:[{id:'a1'}]};
  if(url.endsWith('messages/a1?format=full'))return {labelIds:['SENT'],internalDate:String(Date.parse('2026-10-30T22:30:00Z')),payload:{headers:[{name:'Subject',value:'כתבות הפוליטיקה — עדכון שעתי — בדיקה'}],parts:[{partId:'1',mimeType:'video/mp4',filename:'news-0123456789ab-1.mp4',body:{size:12,attachmentId:'video'}},{partId:'2',mimeType:'video/mp4',filename:'unrelated.mp4',body:{size:12,attachmentId:'unrelated'}}]}};
  if(url.endsWith('attachments/video'))return {data:encoded};
  return null;
 });
 const first=await(await s.route(s.request('/news-video/backfill','{}'),s.env)).json();
 assert.equal(first.archived,1);assert.deepEqual(s.days,['2026-10-31']);
 const again=await(await s.route(s.request('/news-video/backfill','{}'),s.env)).json();
 assert.equal(again.archived,0);assert.equal(s.days.length,1);
 assert.equal(s.calls.filter(x=>x.url.endsWith('/send')).length,0);
 assert.equal(s.calls.filter(x=>x.url.endsWith('attachments/unrelated')).length,0);
});

test('body blur analysis requires every frame and rejects invalid coordinates',()=>{
 assert.deepEqual(parseWomenFrameResult({frames:[{index:0,boxes:[[0,10,1000,400]]}]},1).policy,'women-body-v1');
 for(const frames of [[],[{index:1,boxes:[]}],[{index:0,boxes:[[0,0,1200,400]]}]])assert.throws(()=>parseWomenFrameResult({frames},1));
});
test('required filtering blocks raw uploads and historical unfiltered backfill',async()=>{
 const s=setup(false,()=>null,{requireWomenBlur:true});
 const b=await(await s.route(s.request('/news-video/start',JSON.stringify({items:[s.item],parts:1})),s.env)).json();
 assert.equal(b.policy,'women-body-v1');
 assert.equal((await upload(s,b,1)).status,409);assert.equal(s.days.length,0);
 const archived=await(await s.route(s.request('/news-video/backfill','{}'),s.env)).json();
 assert.equal(archived.archived,0);assert.equal(archived.disabled,'unfiltered_backfill_disabled');
});

test('raw file is archived first; only a validated processed replacement removes its queued task',async()=>{
 let fail=true,replacements=0;
 const s=setup(false,()=>null,{replaceVideo:async(env,id,bytes,hash)=>{replacements++;if(fail)throw Error('drive_replace_failed');return {id};}});
 const batch=await(await s.route(s.request('/news-video/start',JSON.stringify({items:[s.item],parts:1})),s.env)).json();
 const raw=await(await s.route(s.request(`/news-video/part/${batch.id}/1`,tinyVideo,{'Content-Type':'video/mp4','Content-Length':'12'}),s.env)).json();
 assert.equal(raw.archived,true);
 const queue=await(await s.route(s.request('/news-video/post-blur'),s.env)).json();
 assert.equal(queue.items.length,1);
 const task=queue.items[0],path=`/news-video/post-blur/${task.batch}/${task.part}`;
 assert.equal((await s.route(s.request(path),s.env)).status,200);
 const headers={'Content-Type':'video/mp4','Content-Length':'12','X-News-Filter':'women-body-v1','X-Original-SHA256':task.rawHash};
 assert.equal((await s.route(s.request(path,tinyVideo,{...headers,'X-Original-SHA256':'wrong'}),s.env)).status,409);
 assert.equal(replacements,0);
 assert.equal((await s.route(s.request(path,tinyVideo,headers),s.env)).status,502);
 assert.equal(JSON.parse(s.values.get('news-video:post-blur')).length,1);
 fail=false;
 const result=await(await s.route(s.request(path,tinyVideo,headers),s.env)).json();
 assert.equal(result.blurred,true);assert.equal(result.id,archiveFilename(s.item.title,batch.id,1));
 assert.deepEqual(JSON.parse(s.values.get('news-video:post-blur')),[]);
 assert.equal(s.calls.some(x=>x.url.endsWith('/send')),false);
});

test('blur tasks for files the owner deleted leave the queue; the rest stay',async()=>{
 const gone=new Set();
 const s=setup(false,()=>null,{fileGone:async(e,id)=>gone.has(id)});
 const b=await(await s.route(s.request('/news-video/start',JSON.stringify({items:[s.item],parts:2})),s.env)).json();
 await upload(s,b,1);await upload(s,b,2);
 const list=async()=>(await(await s.route(s.request('/news-video/post-blur'),s.env)).json()).items;
 assert.equal((await list()).length,2);
 gone.add(JSON.parse(s.values.get(`news-video:file:${b.id}:1`)).id);
 assert.deepEqual((await list()).map(x=>x.part),[2]);
 assert.deepEqual(JSON.parse(s.values.get('news-video:post-blur')).map(x=>x.part),[2]);
 // A stale writer puts the removed task back; it stays out without Drive being asked again.
 const first=JSON.parse(s.values.get('news-video:post-blur'))[0];
 s.values.set('news-video:post-blur',JSON.stringify([{...first,key:`${b.id}:1`,part:1},first]));
 gone.clear();
 assert.deepEqual((await list()).map(x=>x.part),[2]);
});
test('archive names preserve Hebrew article titles and remove unsafe filename characters',()=>{
 assert.equal(archiveFilename('כותרת מקורית: כתבה/חדשה', 'abcdef123456', 2),'כותרת מקורית כתבה חדשה — abcdef12-2.mp4');
 const s=setup();assert.throws(()=>validateVideoManifest({items:[s.item],parts:2,partTitles:['one']}));
});

test('manifest carries a channel folder per part and rejects unsafe names',async()=>{
 const {validateVideoManifest}=await import('./video-mail-bridge.mjs');
 const items=[{id:'https://www.kan.org.il/content/kan-news/politic/1/',title:'סקר',publishedAt:new Date().toISOString()}];
 assert.deepEqual(validateVideoManifest({items,parts:1,partChannels:['כאן 11']}).partChannels,['כאן 11']);
 assert.throws(()=>validateVideoManifest({items,parts:1,partChannels:["a'b"]}),/invalid_part_channels/);
});

test('resumable archive uploads a large filtered MP4 as one Drive file',async()=>{
 const total=20*1024*1024, offsets=[];
 const s=setup(false,()=>null,{
  beginVideo:async()=>({session:'session',offset:0}),
  writeVideo:async(e,{offset,bytes,size})=>{
   if(!bytes)return {offset:offsets.at(-1)||0};
   offsets.push(offset+bytes.length);
   return offset+bytes.length===size?{saved:{id:'one-file',webViewLink:'https://drive.google.com/file/d/one-file/view',size:String(size)}}:{offset:offset+bytes.length};
  }
 });
 const b=await (await s.route(s.request('/news-video/start',JSON.stringify({items:[s.item],parts:1}),{}),s.env)).json();
 const path='/news-video/resumable/'+b.id+'/1',headers={'X-News-Filter':'women-body-v1'};
 const start=await (await s.route(s.request(path+'/start',JSON.stringify({size:total,sha256:'a'.repeat(64)}),headers),s.env)).json();
 assert.equal(start.offset,0);
 for(let offset=0;offset<total;offset+=4*1024*1024){
  const bytes=new Uint8Array(4*1024*1024);if(!offset)bytes.set(tinyVideo);
  const result=await(await s.route(s.request(path,bytes,{...headers,'Content-Length':String(bytes.length),'X-Upload-Offset':String(offset)}),s.env)).json();
  if(offset+bytes.length===total)assert.equal(result.complete,true);else assert.equal(result.offset,offset+bytes.length);
 }
 assert.equal(JSON.parse(s.values.get('news-video:file:'+b.id+':1')).id,'one-file');
 assert.equal(JSON.parse(s.values.get('news-video:state')).sent.length,1);
});

test('state identifies archived parts so a restarted collector need not download them again',async()=>{
 const s=setup(false);
 const items=[s.item,{...s.item,id:s.item.id+'#media=1'}];
 const b=await(await s.route(s.request('/news-video/start',JSON.stringify({items,parts:2,partItemIndices:[0,1]})),s.env)).json();
 await upload(s,b,1);
 const state=await(await s.route(s.request('/news-video/state'),s.env)).json();
 assert.deepEqual(state.pending.stagedParts,[1]);
});
