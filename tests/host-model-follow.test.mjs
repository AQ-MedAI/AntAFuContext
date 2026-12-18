import test from 'node:test';
import assert from 'node:assert/strict';
import {resolve,join} from 'node:path';
import {mkdtempSync,rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {HostCompactPool, bindingKey, findAppliedArtifact} from '../src/afu_host_integrations/shared/runtime-client/dist/index.js';
import {piHostBinding} from '../src/afu_host_integrations/pi/dist/index.js';
import {dshHostBinding} from '../src/afu_host_integrations/dsh/dist/index.js';

const request = {schema_version:'1',session_id:'host-test',token_budget:200,mode:'sync',query:'',items:[
 {schema_version:'1',id:'a',kind:'user',content:'Keep BLUEBIRD42. '.repeat(100),source:{provider:'test',source_id:'a'}},
 {schema_version:'1',id:'b',kind:'assistant',content:'Acknowledged. '.repeat(80),source:{provider:'test',source_id:'b'}},
 {schema_version:'1',id:'c',kind:'user',content:'Continue',required:true,source:{provider:'test',source_id:'c'}}
]};
function pool(extra={}){const dir=mkdtempSync(join(tmpdir(),'afu-host-unit-')); const instance=new HostCompactPool({command:process.env.AFU_TEST_PYTHON ?? resolve('.venv',process.platform==='win32'?'Scripts/python.exe':'bin/python'),args:['-m','afu_context','compact','worker'],cwd:resolve('.'),timeoutMs:15000,env:{AFU_CONTEXT_WINDOW:'200',AFU_TRIGGER_RATIO:'0.1',AFU_STATE_DIR:dir,...extra}}); const close=instance.close.bind(instance);instance.close=async()=>{await close();rmSync(dir,{recursive:true,force:true})};return instance;}

test('Pi worker uses host model/auth; switching either invalidates old binding',async()=>{
 let selected={id:'model-a',provider:'provider-a',contextWindow:200,api:'openai-completions',baseUrl:'https://fixture.invalid'};
 let key='fake-key-a'; const seen=[];
 const ctx={get model(){return selected},getSystemPrompt:()=> 'fixture system',sessionManager:{getSessionId:()=> 'pi-test',buildContextEntries:()=>request.items.map(i=>({id:i.id,type:'message',message:{role:i.kind,content:i.content,timestamp:0}}))},modelRegistry:{
  getApiKeyAndHeaders:async()=>({ok:true,apiKey:key,headers:{'x-test':'fixture'}}),
  complete:async(model,context,options)=>{seen.push({model:model.id,key,hasSignal:!!options.signal});return {stopReason:'stop',content:[{type:'text',text:'Keep BLUEBIRD42.'}]};}
 }};
 const host=pool();
 try{
  const a=await piHostBinding(ctx);
  assert.ok(findAppliedArtifact(await host.compact(request,a)));
  selected={...selected,id:'model-b'};key='fake-key-b';
  assert.equal(await a.current(),false);
  await assert.rejects(host.compact(request,a));
  const b=await piHostBinding(ctx);
  assert.ok(findAppliedArtifact(await host.compact(request,b)));
  assert.ok(seen.some(x=>x.model==='model-a'&&x.key==='fake-key-a'));
  assert.ok(seen.some(x=>x.model==='model-b'&&x.key==='fake-key-b'));
  key='fake-key-c';assert.equal(await b.current(),false);
  assert.notEqual((await piHostBinding(ctx)).key,b.key);
 }finally{await host.close()}
});

test('model switched during summary cannot return an old artifact',async()=>{
 let current=true, start, release;
 const started=new Promise(r=>start=r), unblock=new Promise(r=>release=r);
 const host=pool();
 const binding={key:bindingKey('stale'),current:()=>current,complete:async()=>{start();await unblock;return 'Keep BLUEBIRD42.'}};
 try{
  const result=host.compact(request,binding);
  await started;current=false;release();
  await assert.rejects(result);
 }finally{release();await host.close()}
});

test('DSH binds actual routed model, follows option switches and adapter refresh',async()=>{
 let header={provider:'routed',model:'actual-a'},generation=0;
 const seen=[];
 const agent={options:{provider:'alias',model:'alias-a'},session:{id:'dsh-test',requestHeader:()=>({config:header})}};
 const ctx={llm:{resolveModelInfo:async()=>({context:{contextWindow:200000}}),async *stream(options){seen.push([options.provider,options.model,options.purpose]);yield {type:'text',text:'Keep BLUEBIRD42.'};yield {type:'finish',reason:{kind:'stop'}};}}};
 const a=await dshHostBinding(ctx,agent,()=>generation);
 agent.options.model='model-b';
 assert.equal(await a.current(),false);
 const b=await dshHostBinding(ctx,agent,()=>generation);
 assert.equal(await b.current(),true);
 header={provider:'actual-provider-b',model:'resolved-b'};
 assert.equal(await b.current(),false);
 const c=await dshHostBinding(ctx,agent,()=>generation);
 generation++;assert.equal(await c.current(),false);
 assert.notEqual((await dshHostBinding(ctx,agent,()=>generation)).key,c.key);
});

test('pool close aborts its own summary and leaves another pool usable',async()=>{
 const a=pool(),b=pool();let started;
 const ready=new Promise(r=>started=r);
 const binding={key:bindingKey('abort'),current:()=>true,complete:(_p,signal)=>new Promise((resolve,reject)=>{started();signal.addEventListener('abort',()=>reject(new Error('aborted')),{once:true})})};
 try{
  const work=a.compact(request,binding).catch(()=>undefined);await ready;await a.close();await work;
  assert.ok(findAppliedArtifact(await b.compact(request,{key:bindingKey('alive'),current:()=>true,complete:async()=> 'Keep BLUEBIRD42.'})));
 }finally{await a.close();await b.close()}
});


test('host windows follow changes and reject absent metadata',async()=>{
 const selected={id:'window',provider:'fixture',contextWindow:200000};
 const ctx={model:selected,sessionManager:{getSessionId:()=> 'windows'},modelRegistry:{getApiKeyAndHeaders:async()=>({ok:true,apiKey:'fake'})}};
 const a=await piHostBinding(ctx); assert.equal(a.contextWindow,200000);
 selected.contextWindow=1000000; assert.equal(await a.current(),false);
 const b=await piHostBinding(ctx); assert.equal(b.contextWindow,1000000);
 selected.contextWindow=0; await assert.rejects(piHostBinding(ctx));
 let capacity=200000;
 const dctx={llm:{resolveModelInfo:async()=>({context:{contextWindow:capacity}})}};
 const agent={options:{provider:'fixture',model:'a'},session:{id:'windows',requestHeader:()=>undefined}};
 const d=await dshHostBinding(dctx,agent,()=>0); assert.equal(d.contextWindow,200000);
 capacity=1000000; assert.equal(await d.current(),false);
 assert.equal((await dshHostBinding(dctx,agent,()=>0)).contextWindow,1000000);
 capacity=undefined; await assert.rejects(dshHostBinding(dctx,agent,()=>0));
});


test('real worker switches 200k/1M thresholds and ignores stale configured window',async()=>{
 const host=pool({AFU_TRIGGER_RATIO:undefined,AFU_CONTEXT_WINDOW:'200'});
 let active=0,calls=0;
 try {
  const smallThreshold = 120000, largeThreshold = 500000;
  for(const [window,threshold] of [[200000,smallThreshold],[1000000,largeThreshold],[200000,smallThreshold]]) {
   const epoch=++active;
   const binding={key:bindingKey(['threshold',epoch]),contextWindow:window,current:()=>active===epoch,complete:async()=>{calls++;return 'Preserved summary.'}};
   const make=(tokens)=>({...request,session_id:'threshold-'+epoch,token_budget:200,items:[{schema_version:'1',id:'history',kind:'assistant',content:'tok '.repeat(tokens),source:{provider:'test',source_id:'history'}},request.items[2]]});
   const before=calls;
   const low=await host.compact(make(threshold-1000),binding);
   assert.equal(calls,before); assert.equal(low.usage.token_budget,window);
   const high=await host.compact(make(threshold+1000),binding);
   assert.equal(calls,before+1); assert.ok(findAppliedArtifact(high));
  }
 }finally{await host.close()}
});

test('explicit launcher window overrides model while auto keeps model window',async()=>{
 for(const override of ['300','auto']){
  const host=pool({AFU_HOST_CONTEXT_WINDOW_OVERRIDE:override});
  try{
   const result=await host.compact(request,{key:bindingKey(['manual',override]),contextWindow:1000000,current:()=>true,complete:async()=> 'Preserved summary.'});
   assert.equal(result.usage.token_budget,override==='auto'?1000000:300);
   assert.equal(!!findAppliedArtifact(result),override!=='auto');
  }finally{await host.close()}
 }
});
