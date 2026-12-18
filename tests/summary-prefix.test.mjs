import test from 'node:test';
import assert from 'node:assert/strict';
import {summaryPrefix} from '../src/afu_host_integrations/shared/runtime-client/dist/index.js';
import {piHostBinding,piSummaryUsage} from '../src/afu_host_integrations/pi/dist/index.js';
import {dshHostBinding} from '../src/afu_host_integrations/dsh/dist/index.js';

test('incremental coverage retains earlier prefix and excludes uncovered suffix',()=>{
 const rows=['a','b','c','d'].map(id=>({id,messages:[{role:'user',content:id}]}));
 const result=summaryPrefix(rows,['b','c'],'compress');
 assert.deepEqual(result.messages,rows.slice(0,3).flatMap(x=>x.messages));
 assert.match(result.prompt,/only messages 2 through 3/);
 assert.throws(()=>summaryPrefix(rows,['a','c'],'compress'));
 assert.throws(()=>summaryPrefix(rows,['missing'],'compress'));
 assert.deepEqual(summaryPrefix(rows,[],'artifact consolidation'),{messages:[],prompt:'artifact consolidation'});
});

test('Pi keeps system, ordered tool schemas and structured tool history',async()=>{
 const messages=[{role:'user',content:'task',timestamp:1},{role:'assistant',content:[{type:'toolCall',id:'t',name:'read',arguments:{path:'a'}}],timestamp:2},{role:'toolResult',toolCallId:'t',toolName:'read',content:[{type:'text',text:'result'}],isError:false,timestamp:3}];
 const tools=[{name:'read',description:'read a file',parameters:{type:'object',properties:{path:{type:'string'}}}}];let seen, seenOptions;
 const ctx={model:{id:'fixture',contextWindow:200000},getSystemPrompt:()=> 'stable system',sessionManager:{getSessionId:()=> 'prefix',buildContextEntries:()=>messages.map((message,i)=>({id:String(i),type:'message',message}))},modelRegistry:{getApiKeyAndHeaders:async()=>({ok:true,apiKey:'fixture'}),complete:async(_m,c,o)=>{seen=c;seenOptions=o;return {stopReason:'stop',content:[{type:'text',text:'summary'}]}}}};
 const binding=await piHostBinding(ctx,{getAllTools:()=>tools,getActiveTools:()=>['read']});
 await binding.complete('compress',new AbortController().signal,['0','1','2']);
 assert.equal(seenOptions.sessionId,'prefix');assert.equal(seen.systemPrompt,'stable system');assert.deepEqual(seen.tools,tools);
 assert.deepEqual(seen.messages.slice(0,-1),messages);
});

test('DSH preserves request header and native messages; rejects stale coverage',async()=>{
 const messages=[{id:'a',role:'user',content:[{type:'text',text:'task'}]}];
 const header={config:{provider:'fixture',model:'test'},system:'system',tools:[{name:'read',description:'read',parameters:{type:'object'}}]};let seen;
 const agent={options:{},session:{id:'dsh-prefix',requestHeader:()=>header,deriveMessages:()=>messages}};
 const ctx={llm:{resolveModelInfo:async()=>({context:{contextWindow:200000}}),async *stream(o){seen=o;yield {type:'text-delta',index:0,text:'summary'};yield {type:'finish',reason:{kind:'stop'}}}}};
 const binding=await dshHostBinding(ctx,agent,()=>0);
 await binding.complete('compress',new AbortController().signal,['a']);
 assert.equal(seen.system,header.system);assert.deepEqual(seen.tools,header.tools);assert.deepEqual(seen.messages.slice(0,-1),messages);
 await assert.rejects(binding.complete('compress',new AbortController().signal,['missing']));
});

test('Pi SDK normalized zero cache counters remain unknown; positive hits retain usage',()=>{
 assert.deepEqual(piSummaryUsage({input:100,output:5,cacheRead:0,cacheWrite:0}),{input_tokens:100,output_tokens:5,cache_usage_known:false});
 assert.deepEqual(piSummaryUsage({input:20,output:5,cacheRead:80,cacheWrite:10}),{input_tokens:110,output_tokens:5,cache_usage_known:true,cache_read_input_tokens:80,cache_creation_input_tokens:10});
 assert.deepEqual(piSummaryUsage(undefined),{cache_usage_known:false});
});
