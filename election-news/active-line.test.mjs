import test from 'node:test';
import assert from 'node:assert/strict';
import {spokenIntro,isPoliticalPoll,cleanSpokenTitle} from './worker.mjs';
test('Gregorian title dates are not spoken before the Hebrew-dated article',()=>{
 const s=spokenIntro({source:'n12',title:'פורסם ב־25.10.2026 — ראיון מיוחד 25/10/2026',published_at:Date.parse('2026-10-25T10:00:00Z')});
 assert.doesNotMatch(s,/2026|25\.10|25\/10|פורסם ב/);assert.match(s,/חשוון|חשון/);
});
test('exit polls are eligible only after the polling stations close',()=>{
 const real=Date.now;try{
 Date.now=()=>Date.parse('2026-10-27T21:59:59+02:00');assert.equal(isPoliticalPoll('מדגם הבחירות של חדשות 12'),false);
 Date.now=()=>Date.parse('2026-10-27T22:00:00+02:00');assert.equal(isPoliticalPoll('מדגם הבחירות של חדשות 12'),true);
 }finally{Date.now=real;}
});
import handler from './worker.mjs';
test('Drive discovery is independent of phone delivery and old phone jobs cannot restart it', async()=>{
 const headers={Authorization:'Bearer test-admin'};
 const env={ADMIN_TOKEN:'test-admin',DB:{prepare(){return {bind(){return this},all:async()=>({results:[]})}}}};
 assert.equal(handler.scheduled,undefined);
 const state=await handler.fetch(new Request('https://ivr.example/collector/state',{headers}),env,{});
 assert.equal(state.status,200);
 for(const path of ['/run','/sync-intros','/active/recover','/enqueue']){
  assert.equal((await handler.fetch(new Request('https://ivr.example'+path,{headers,method:'POST'}),env,{})).status,410);
 }
 const meta={url:'https://13tv.co.il/item/news/politics/poll-12345/',title:'סקר מנדטים',publishedAt:new Date().toISOString()};
 const req=new Request('https://ivr.example/collector/ingest',{method:'POST',headers:{...headers,'X-Article-Meta':Buffer.from(JSON.stringify(meta)).toString('base64')}});
 assert.equal((await handler.fetch(req,env,{})).status,410);
});
