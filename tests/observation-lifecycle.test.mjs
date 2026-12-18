import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtempSync,readdirSync,readFileSync,rmSync} from 'node:fs';
import {join,resolve} from 'node:path';
import {tmpdir} from 'node:os';
import {HostCompactPool,bindingKey,observationId,CompactWorkerClient} from '../src/afu_host_integrations/shared/runtime-client/dist/index.js';
import {createCompactPiExtension} from '../src/afu_host_integrations/pi/dist/index.js';
import {CompactDshEngine} from '../src/afu_host_integrations/dsh/dist/index.js';

const dir=mkdtempSync(join(tmpdir(),'afu-observation-lifecycle-'));
process.env.AFU_STATE_DIR=dir;
const events=()=>readdirSync(join(dir,'logs')).flatMap(f=>readFileSync(join(dir,'logs',f),'utf8').trim().split('\n').map(JSON.parse));
const request={schema_version:'1',session_id:'s',token_budget:200,mode:'sync',query:'',items:[
 {schema_version:'1',id:'a',kind:'user',content:'Preserve blue. '.repeat(100),source:{provider:'test',source_id:'a'}},
 {schema_version:'1',id:'b',kind:'assistant',content:'Verified. '.repeat(100),source:{provider:'test',source_id:'b'}},
 {schema_version:'1',id:'c',kind:'user',content:'Next',required:true,source:{provider:'test',source_id:'c'}}]};
const result={schema_version:'1',items:[{id:'replace',kind:'artifact',content:'Preserved.',source:{provider:'test',source_id:'artifact'},metadata:{artifact_id:'artifact',replaced_item_ids:['a','b']}},request.items[2]],logical_items:[],artifacts:[{id:'artifact',metadata:{observation_id:'a'.repeat(24)}}],mutations:[],executions:[],usage:{input_tokens:500,output_tokens:10,saved_tokens:490,token_budget:200,within_budget:true,overflow_tokens:0},async_job:{status:'completed'},diagnostics:{}};

test('real Python worker carries generation identity through exact artifact for both hosts',async()=>{
 for(const host of ['pi','dsh']){
  const pool=new HostCompactPool({command:process.env.AFU_TEST_PYTHON ?? resolve('.venv',process.platform==='win32'?'Scripts/python.exe':'bin/python'),args:['-m','afu_context','compact','worker'],cwd:resolve('.'),env:{AFU_STATE_DIR:join(dir,host),AFU_TRIGGER_RATIO:'0.1'}});
  try{
   const value=await pool.compact(request,{key:bindingKey(host),contextWindow:200,current:()=>true,diagnostics:{host,session:host+'-flow',usage:()=>({input_tokens:900,output_tokens:10,cache_read_input_tokens:800,cache_usage_known:true})},complete:async()=>'<summary>Preserved blue.</summary>'});
   const id=observationId(value);assert.match(id,/^[a-f0-9]{24}$/);
   const rows=events().filter(r=>r.artifact_id===id);
   assert.deepEqual(rows.map(r=>r.event),['summary_started','summary_ready']);
   assert.equal(rows[1].cache_read_input_tokens,800);assert.ok(rows[1].duration_ms>=0);
   assert.equal(rows[1].session,host+'-flow');
  }finally{await pool.close()}
 }
});

test('Pi emits correlated handoff, commit and measured hook receipt without claiming model usage',async()=>{
 const client=new CompactWorkerClient({command:'unused'});client.compact=async()=>result;client.close=async()=>{};
 const handlers=new Map();createCompactPiExtension({worker:client})({on:(name,handler)=>handlers.set(name,handler)});
 const ctx={sessionManager:{getSessionId:()=> 'pi-commit',buildContextEntries:()=>request.items.map(i=>({id:i.id,type:'message',message:{role:i.kind,content:i.content,timestamp:0}}))},getContextUsage:()=>({tokens:500,contextWindow:200}),ui:{notify(){}}};
 const value=await handlers.get('session_before_compact')({signal:new AbortController().signal,preparation:{tokensBefore:500}},ctx);
 assert.ok(value.compaction);
 await handlers.get('session_compact')({fromExtension:true,compactionEntry:value.compaction},ctx);
 const rows=events().filter(r=>r.artifact_id==='a'.repeat(24));
 assert.deepEqual(rows.map(r=>r.event),['summary_handoff','summary_applied']);
 assert.equal(rows[1].phase,'host_commit');assert.equal(rows[1].upstream_success,undefined);
 assert.ok(events().some(r=>r.event==='host_compaction_receipt'&&r.host_compaction_ms>=0));
 await handlers.get('session_before_compact')({signal:new AbortController().signal,preparation:{tokensBefore:500}},ctx);
 await handlers.get('session_compact_failed')({},ctx);
 assert.ok(events().some(r=>r.event==='summary_discarded'&&r.reason==='host_commit_failed'&&r.artifact_id==='a'.repeat(24)));
 await handlers.get('session_shutdown')();
});

test('DSH observes committed and aborted transactions without changing their result',async()=>{
 // Exercise the real wrapper and handoff methods around a controlled host transaction.
 const engine=Object.create(CompactDshEngine.prototype),rows=[];
 engine.handed=new WeakMap();engine.carried=new Map();engine.handoffCommitted=new WeakSet();engine.log=(event,fields)=>rows.push({event,...fields});
 const agent={session:{id:'dsh-commit'}};
 engine.compactObserved=async()=>{engine.handoff(agent,result);engine.finishHandoff(agent,true);return {ok:true}};
 assert.deepEqual(await engine.compactIfNeeded(agent,{},new AbortController().signal),{ok:true});
 assert.deepEqual(rows.map(r=>r.event),['summary_handoff','summary_applied','host_compaction_receipt']);
 assert.ok(rows.slice(0,2).every(r=>r.artifact_id==='a'.repeat(24)));
 rows.length=0;
 engine.compactObserved=async()=>{engine.handoff(agent,result);throw new Error('fixture cancellation')};
 await assert.rejects(engine.compactIfNeeded(agent,{},new AbortController().signal),/fixture cancellation/);
 assert.deepEqual(rows.map(r=>r.event),['summary_handoff','summary_discarded','host_compaction_receipt']);
 assert.ok(!rows.some(r=>r.upstream_success));
 // DSH compacted with its own summarizer (no AFU handoff): recorded once, so a
 // failed AFU attempt is not left as the session's latest state.
 rows.length=0;
 engine.compactObserved=async()=>({compactionId:'c',summary:[{type:'text',text:'short'}],shadowedTokenCount:4000});
 await engine.compactIfNeeded(agent,{},new AbortController().signal);
 assert.deepEqual(rows.map(r=>r.event),['host_native_compaction','host_compaction_receipt']);
 assert.ok(rows[0].removed_tokens_estimate>3000);
 rows.length=0;
 engine.compactObserved=async()=>null;   // nothing compacted: nothing recorded
 await engine.compactIfNeeded(agent,{},new AbortController().signal);
 assert.deepEqual(rows.map(r=>r.event),['host_compaction_receipt']);
});

test.after(()=>rmSync(dir,{recursive:true,force:true}));

test('unapplied or malformed artifact metadata cannot claim an observation link',()=>{
 assert.equal(observationId({...result,items:[]}),undefined);
 assert.equal(observationId({...result,artifacts:[{id:'artifact',metadata:{observation_id:'Bearer secret'}}]}),undefined);
 assert.equal(observationId({...result,artifacts:[{id:'other',metadata:{observation_id:'a'.repeat(24)}}]}),undefined);
});
