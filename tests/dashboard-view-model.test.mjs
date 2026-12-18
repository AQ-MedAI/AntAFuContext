import test from 'node:test';
import assert from 'node:assert/strict';
import {mainCacheTrend,cacheHitFraction,trend,diagnose} from '../src/afu_context/web/view-model.mjs';
test('unknown cache stays unknown; zero and confirmed applications remain distinct',()=>{
 const base={event:'request_receipt',input_tokens:100,cache_read_input_tokens:0,cache_usage_known:true};
 const points=trend([base,{...base,cache_usage_known:false},{...base,cache_read_input_tokens:101},{...base,input_tokens:0},{...base,applied:true,upstream_success:false},{...base,applied:true,upstream_success:true},{...base,event:'summary_ready'}],'request_receipt');
 assert.deepEqual(points.map(p=>p.ratio),[0,null,null,null,0,0]);
 assert.equal(points[4].applied,false);assert.equal(points[4].failed,true);assert.equal(points[5].applied,true);
});
test('diagnostics distinguish failures, missing evidence and normal skips',()=>{
 const data={truncated:true,sessions:[{host:'pi',id:'s',summaries:1,applications:0,requests:0,events:[{event:'summary_failed',reason:'timeout'},{event:'summary_skipped',reason:'below_threshold'},{event:'request_receipt',upstream_success:false}]}]};
 const issues=diagnose(data);
 assert.equal(issues.filter(i=>i.level==='error').length,2);
 assert.equal(issues.filter(i=>i.level==='info').length,1);
 assert.ok(issues.some(i=>i.title==='摘要还没用上'));
 // A failed request is a failure, not also a cache-usage gap.
 assert.ok(!issues.some(i=>i.title==='部分请求缺少缓存数据'));
 assert.ok(issues.filter(i=>i.key).every(i=>i.key==='pi:s'));
 const gap=diagnose({sessions:[{host:'pi',id:'g',requests:1,summaries:0,applications:0,events:[{event:'request_receipt',upstream_success:true,input_tokens:10}]}]});
 assert.ok(gap.some(i=>i.title==='部分请求缺少缓存数据'));
});
test('a run of failed requests is one entry, and says whether the session recovered',()=>{
 const fail=(t,extra={})=>({event:'request_receipt',upstream_success:false,time:t,...extra});
 const ok=t=>({event:'request_receipt',upstream_success:true,time:t,input_tokens:5,cache_usage_known:true,cache_read_input_tokens:0});
 const s={host:'claude',id:'c',requests:9,summaries:0,applications:0,events:[fail('t1',{reason:'upstream_disconnected'}),fail('t2',{reason:'client_disconnected'}),fail('t3',{http_status:503}),fail('t4',{http_status:503}),fail('t5',{http_status:503}),ok('t6')]};
 const issues=diagnose({sessions:[s]});
 const failures=issues.filter(i=>i.title==='连不上模型服务'||i.title==='对话请求失败');
 assert.equal(failures.length,1);
 assert.equal(failures[0].level,'info');
 assert.match(failures[0].detail,/连续 4 次请求失败/);
 assert.match(failures[0].detail,/已恢复/);
 assert.equal(failures[0].command,undefined);
 // Still failing at the end: an error with the repair command.
 const open=diagnose({sessions:[{...s,events:s.events.slice(0,5)}]}).find(i=>i.title==='连不上模型服务');
 assert.equal(open.level,'error');
 assert.ok(open.command);
});
test('an older runtime is not a version warning when the host also runs the installed build',()=>{
 const disk={build:'new'};
 const run=(host,build,last='request_receipt')=>({host,build,matches_disk:build==='new',last_event:last,time:'t'});
 const drift=d=>diagnose({disk,sessions:[],runtimes:d}).filter(i=>i.title==='运行版本与安装版本不同');
 assert.equal(drift([run('claude','old'),run('claude','new')]).length,0);
 assert.equal(drift([run('codex','old','runtime_stopped')]).length,0);
 assert.equal(drift([run('codex','old')]).length,1);
});
test('complete observed session has no fabricated issue',()=>{
 assert.deepEqual(diagnose({sessions:[{host:'claude',id:'s',requests:1,summaries:1,applications:1,events:[]}]}),[]);
});

test('cancellation and supersession are informational, not failures',()=>{
 const issues=diagnose({sessions:[{host:'pi',id:'s',requests:1,summaries:1,applications:0,observation:{cycles:[{status:'superseded'}]},events:[{event:'summary_failed',reason:'summary_cancelled'},{event:'summary_discarded',reason:'superseded'}]}]});
 assert.ok(issues.every(i=>i.level==='info'));
 assert.equal(issues.length,2);
});

test('capability is restricted to the current dashboard; attribution stays unknown without evidence',async()=>{
 const {accessToken,partitionSessions}=await import('../src/afu_context/web/view-model.mjs');
 const token='a'.repeat(43),origin='http://127.0.0.1:1234';
 assert.equal(accessToken(token,origin),token);
 assert.equal(accessToken(origin+'/?view=overview#'+token,origin),token);
 assert.throws(()=>accessToken('http://127.0.0.1:4321/#'+token,origin));
 assert.throws(()=>accessToken('https://example.test/#'+token,origin));
 assert.throws(()=>accessToken('<script>token</script>',origin));
 assert.deepEqual(partitionSessions([{id:'a',attribution:'host_session'},{id:'b'}]),{attributed:[{id:'a',attribution:'host_session'}],unattributed:[{id:'b'}]});
});

test('cache headline weights tokens, separates summary usage and preserves unknowns', () => {
 const a = {usage_samples:1, cache_known_samples:1, input_tokens:90, cache_read_input_tokens:80,
            summary_usage_samples:1, summary_cache_known_samples:1, summary_input_tokens:40, summary_cache_read_input_tokens:0};
 const b = {...a, input_tokens:10, cache_read_input_tokens:0};
 assert.equal(cacheHitFraction([a,b]), 0.8);
 assert.equal(cacheHitFraction([a], 'summary_'), 0);
 // A session whose provider never reported cache usage is left out, not counted as a miss.
 assert.equal(cacheHitFraction([a,{...b, cache_known_samples:0}]), 80/90);
 assert.equal(cacheHitFraction([{...b, cache_known_samples:0}]), null);
 // Pi/DSH learn the cache counters only from the first read: earlier requests stay unknown.
 assert.equal(cacheHitFraction([{usage_samples:3, cache_known_samples:2, input_tokens:300, cache_known_input_tokens:200, cache_read_input_tokens:150}]), 0.75);
 assert.equal(cacheHitFraction([]), null);
});

test('bounded cache history preserves request numbers and marks only the first successful use', () => {
 const receipts = ['old','old','new','new'].map((artifact_id,i)=>({event:'request_receipt', time:String(i),artifact_id,applied:true,upstream_success:i!==2}));
 const points = mainCacheTrend({events:receipts.slice(1), observation:{request_points:receipts}});
 assert.deepEqual(points.map(p=>[p.index,p.firstUse]), [[2,false],[3,false],[4,true]]);
});

test('dashboard copy has matching zh/en keys and placeholders', async () => {
 const {messages,translator,detectLang}=await import('../src/afu_context/web/i18n.mjs');
 assert.deepEqual(Object.keys(messages.en).sort(),Object.keys(messages.zh).sort());
 const slots=s=>(s.match(/\{\w+\}/g)||[]).sort();
 for(const key of Object.keys(messages.zh))assert.deepEqual(slots(messages.en[key]),slots(messages.zh[key]),key);
 assert.equal(translator('en')('notice.updated',{time:'10:00'}),'Updated 10:00 · refreshes every 5 s');
 assert.equal(detectLang(null,['zh-CN']),'zh');
 assert.equal(detectLang(null,['fr-FR']),'en');
 assert.equal(detectLang('en',['zh-CN']),'en');
});

test('diagnosis text follows the selected language without changing levels', () => {
 const data={sessions:[{host:'pi',id:'s',summaries:1,applications:0,requests:0,events:[{event:'summary_failed',reason:'timeout'}]}]};
 const zh=diagnose(data),en=diagnose(data,'en');
 assert.deepEqual(en.map(i=>[i.level,i.key]),zh.map(i=>[i.level,i.key]));
 assert.ok(en.some(i=>i.title==='Compaction failed'));
 assert.ok(en.every(i=>!/[\u4e00-\u9fff]/.test(i.title+i.detail)));
});

test('value summary reports savings and wait without inventing unknowns', async () => {
 const {valueSummary,sessionStatus,currentContext}=await import('../src/afu_context/web/view-model.mjs');
 const s={requests:3,usage_samples:3,input_tokens:300,summary_usage_samples:1,summary_input_tokens:50,summary_output_tokens:5,upstream_applications:1,
  observation:{removed_estimate:120,compression_wait_ms:0,cycles:[{ready:'t',duration_ms:4000,applied_at:'t'},{ready:'t',duration_ms:2000,status:'waiting'}],request_points:[{input_tokens:200},{input_tokens:90}]}};
 const v=valueSummary([s]);
 assert.equal(v.savedTokens,120);assert.equal(v.applied,1);assert.equal(v.generated,2);
 assert.equal(v.averageMs,3000);assert.equal(v.backgroundMs,6000);assert.equal(v.waitMs,0);
 assert.equal(v.compactionTokens,55);assert.equal(v.activeSessions,1);
 const unknownWait=valueSummary([s,{requests:1,observation:{compression_wait_ms:null}}]);
 assert.equal(unknownWait.waitMs,null);
 assert.equal(valueSummary([{requests:0}]).savedTokens,null);
 assert.equal(sessionStatus({requests:0}),'none');
 assert.equal(currentContext(s),90);assert.equal(currentContext({}),null);
});

test('session state follows the latest decisive compaction, not lifetime totals', async () => {
 const {sessionStatus,SESSION_STATES}=await import('../src/afu_context/web/view-model.mjs');
 const st=(statuses,extra={})=>sessionStatus({requests:5,...extra,observation:{cycles:statuses.map(status=>({status}))}});
 assert.equal(st(['applied']),'compacted');
 assert.equal(st(['committed']),'compacted');
 assert.equal(st(['applied','failed'],{upstream_applications:1}),'failed');
 assert.equal(st(['failed','applied']),'compacted');
 assert.equal(st(['waiting','unconfirmed']),'ready');
 assert.equal(st(['unconfirmed']),'compacting');
 // A summary begun after the one in use took effect: compacting (then ready) again.
 const timed=(...cycles)=>sessionStatus({requests:5,observation:{cycles}});
 const used={id:'a',status:'applied',started:'t1',applied_at:'t3'};
 assert.equal(timed(used,{id:'b',status:'unconfirmed',started:'t5'}),'compacting');
 assert.equal(timed(used,{id:'b',status:'waiting',started:'t5',ready:'t6'}),'ready');
 // One begun before that use was overtaken by it.
 assert.equal(timed(used,{id:'b',status:'unconfirmed',started:'t2'}),'compacted');
 assert.equal(timed(used,{id:'b',status:'waiting',started:'t2',ready:'t4'}),'compacted');
 assert.equal(st(['applied','cancelled']),'compacted');
 assert.equal(st(['applied','superseded','skipped','unknown']),'compacted');
 assert.equal(st(['cancelled']),'idle');
 assert.equal(st([]),'idle');
 assert.equal(st([],{upstream_applications:2}),'compacted');
 assert.equal(sessionStatus({requests:0}),'none');
 const {messages}=await import('../src/afu_context/web/i18n.mjs');
 for(const lang of ['zh','en'])for(const k of SESSION_STATES){assert.ok(messages[lang]['state.'+k],lang+k);assert.ok(messages[lang]['state.'+k+'.hint'],lang+k)}
});

test('skip diagnosis explains known gateway reasons and never guesses for unknown ones', () => {
 const data=r=>({sessions:[{host:'claude',id:'s',requests:1,events:[{event:'summary_skipped',reason:r}]}]});
 for(const lang of ['zh','en']){
  const known=diagnose(data('manual_window_required'),lang).find(i=>i.level==='info');
  assert.match(known.detail,/--context-window/);
  const unknown=diagnose(data('something_new'),lang).find(i=>i.level==='info');
  assert.match(unknown.detail,/something_new/);
  assert.doesNotMatch(unknown.detail,/阈值|threshold/);
 }
});

test('Pi/DSH host commits count as compactions that took effect', async () => {
 const {valueSummary,cycleTookEffect,sessionStatus}=await import('../src/afu_context/web/view-model.mjs');
 const pi={requests:1,host_commits:1,observation:{cycles:[{status:'committed',ready:'t',committed_at:'t',duration_ms:1000}]}};
 assert.equal(cycleTookEffect(pi.observation.cycles[0]),true);
 assert.equal(sessionStatus(pi),'compacted');
 const v=valueSummary([pi]);
 assert.equal(v.applied,1);assert.equal(v.generated,1);
 assert.equal(v.savedTokens,null);assert.equal(v.savedPartial,false);
 const cc={requests:2,observation:{removed_estimate:50,cycles:[{status:'applied',applied_at:'t'}]}};
 assert.equal(valueSummary([pi,cc]).savedPartial,true);
});

test('durations round once and never show 60 seconds', async () => {
 const {durationParts,firstTime}=await import('../src/afu_context/web/view-model.mjs');
 assert.deepEqual(durationParts(119600),{value:2,minutes:2,seconds:0});
 assert.deepEqual(durationParts(59960),{value:1,minutes:1,seconds:0});
 assert.deepEqual(durationParts(9950),{value:10,minutes:0,seconds:10});
 assert.deepEqual(durationParts(1234),{value:1.2,minutes:0,seconds:1.2});
 assert.deepEqual(durationParts(75000),{value:1,minutes:1,seconds:15});
 assert.equal(durationParts(null),null);
 assert.equal(firstTime(undefined,'not a date','2026-11-03T10:00:00Z'),'2026-11-03T10:00:00Z');
 assert.equal(firstTime(undefined,null),null);
});
test('segments of one host conversation group under the main line',async()=>{
 const {groupConversations,triggerProgress,segmentRole}=await import('../src/afu_context/web/view-model.mjs');
 const seg=(id,first,last,ctx,extra={})=>({host:'codex',id,host_session:'H',first_seen:first,last_seen:last,requests:20,latest_input_tokens:ctx,threshold:136000,observation:{cycles:[]},...extra});
 const old=seg('old','2026-11-06T03:00:00Z','2026-11-06T03:40:00Z',245000,{host_recorded:{checked:20,matched:20,superseded:true},observation:{removed_estimate:1000,cycles:[{status:'applied',applied_at:'x'}]}});
 const main=seg('main','2026-11-06T03:46:00Z','2026-11-06T04:10:00Z',118000,{host_recorded:{matched:20,checked:20,latest:true}});
 const title=seg('title','2026-11-06T04:11:00Z','2026-11-06T04:11:00Z',8000,{requests:1,derived_thread:true});
 const other={host:'claude',id:'c1',host_session:'X',last_seen:'2026-11-06T01:00:00Z',requests:1};
 const [c,d]=groupConversations([old,main,title,other]);
 assert.equal(c.main,main);assert.equal(c.segments[0],main);assert.equal(c.segments.length,3);
 assert.equal(c.requests,41);assert.equal(c.compactions,1);assert.equal(c.saved,1000);
 // The main line has not compacted: the conversation says so; earlier segments keep their own state.
 assert.equal(c.status,'idle');
 assert.deepEqual(c.progress,{context:118000,threshold:136000,fraction:118000/136000,remaining:18000});
 assert.equal(segmentRole(old,main),'earlier');assert.equal(segmentRole(title,main),'side');
 assert.equal(d.key,'c:claude:X');assert.equal(d.progress,null);
 const pi=groupConversations([{host:'pi',id:'p',last_seen:'2026-11-06T01:00:00Z',estimated_input_tokens:150000,threshold:100000}])[0];
 assert.equal(pi.progress.remaining,0);assert.ok(pi.progress.fraction>1);
 assert.equal(triggerProgress({latest_input_tokens:5}),null);
});

test('the overview ID follows the host conversation across main segments, with or without a title', async () => {
 const {groupConversations,resolveSession}=await import('../src/afu_context/web/view-model.mjs');
 for(const host of ['claude','codex'])for(const title of [null,'A title']){
  const old={host,id:'old',host_session:'stable',title,requests:1,events:[]};
  const fresh={...old,id:'new',host_recorded:{matched:1,checked:1,latest:true}};
  const before=groupConversations([old]),after=groupConversations([old,fresh]);
  assert.equal(before[0].id,'stable');assert.equal(after[0].id,'stable');assert.equal(after[0].title,title);
  assert.equal(resolveSession(before,before[0].key).s.id,'old');
  assert.equal(resolveSession(after,before[0].key).s.id,'new');
  assert.equal(resolveSession(after,before[0].key+'~'+host+':old').s.id,'old');
 }
 for(const host of ['pi','dsh','codex']){
  const seg={host,id:'only',host_session:host==='codex'?undefined:'ignored',requests:1};
  assert.equal(groupConversations([seg])[0].id,'only');
 }
});

test('memory tasks have independent detail links and do not replace chats or double-count requests', async () => {
 const {groupConversations,resolveSession,valueSummary}=await import('../src/afu_context/web/view-model.mjs');
 const main={host:'codex',host_session:'H',id:'main',requests:2,host_recorded:{matched:2,checked:2,latest:true},usage_samples:2,input_tokens:20,latest_input_tokens:10};
 const mixed={...main,id:'mixed',activity:'mixed',host_recorded:undefined,requests:3,input_tokens:30};
 const memory={...main,id:'background',activity:'memory_consolidation',requests:4,input_tokens:40,latest_input_tokens:1000,
   host_recorded:{latest:true,matched:1,checked:1}};
 const groups=groupConversations([main,mixed,memory]),chat=groups.find(c=>!c.background),bg=groups.find(c=>c.background);
 assert.equal(chat.id,bg.id);assert.equal(chat.mixed,true);assert.equal(chat.main,main);
 assert.equal(chat.requests,5);assert.equal(bg.requests,4);assert.equal(groups.length,2);
 const totals=valueSummary([main,mixed,memory]);assert.equal(totals.activeSessions,1);assert.equal(totals.inputTokens,90);
 for(const id of [bg.key, bg.key+'~codex:background','c:codex:H~codex:background','codex:background']){
  const resolved=resolveSession(groups,id);assert.equal(resolved.s,memory);assert.equal(resolved.c,bg);
 }
 assert.equal(resolveSession(groups,'c:codex:H').s,main);
 assert.equal(resolveSession([bg],'c:codex:H').s,memory);
 assert.deepEqual(resolveSession(groups,'c:codex:elsewhere~codex:background'),{});
 assert.equal(groupConversations([{...main,derived_thread:true,title:'memory_consolidation'}])[0].background,false);
});

test('a network failure offers the repair command instead of a raw reason', () => {
 const issues=diagnose({sessions:[{host:'codex',id:'s',events:[{event:'request_receipt',upstream_success:false,reason:'proxy_unreachable',time:'t'}],requests:1}]},'zh');
 const net=issues.find(i=>i.command);
 assert.equal(net.command,'afuctx repair codex --network');
 assert.match(net.detail,/代理连不上/);
 const http=diagnose({sessions:[{host:'codex',id:'s',events:[{event:'request_receipt',upstream_success:false,http_status:500,time:'t'}],requests:1}]},'en');
 assert.ok(http.every(i=>!i.command));
});

test('a summary left over from before the latest use does not make an applied session look pending', async () => {
 const {sessionStatus}=await import('../src/afu_context/web/view-model.mjs');
 const obs=cycles=>({requests:5,observation:{cycles}});
 const used={id:'a',status:'applied',started:'t1',ready:'t2',committed_at:'t3',applied_at:'t4'};
 const stale={id:'b',status:'waiting',started:'t3',ready:'t5'};
 // Ready at t5, but a later request (t6) still carried the applied summary: superseded.
 const later=cycles=>({requests:5,observation:{cycles,request_points:[{time:'t6',applied:true,upstream_success:true}]}});
 assert.equal(sessionStatus(later([used,stale])),'compacted');
 const fresh={id:'c',status:'waiting',started:'t6',ready:'t7'};
 assert.equal(sessionStatus(later([used,stale,fresh])),'ready');
 assert.equal(sessionStatus(obs([{id:'d',status:'waiting',started:'t1',ready:'t2'}])),'ready');
});

test('a host compaction after failed AFU attempts replaces the failed state', async () => {
 const {sessionStatus}=await import('../src/afu_context/web/view-model.mjs');
 const obs=cycles=>({requests:5,observation:{cycles}});
 const failed={id:'a',status:'failed',started:'t1'};
 const native={id:null,status:'host_native',started:'t2'};
 assert.equal(sessionStatus(obs([failed])),'failed');
 assert.equal(sessionStatus(obs([failed,native])),'host_compacted');
 assert.equal(sessionStatus(obs([native,{id:'b',status:'failed',started:'t3'}])),'failed');
 // First-seen order must not decide: a native compaction listed first but newer still wins.
 assert.equal(sessionStatus(obs([{id:'x',status:'failed',started:'t5'},{id:null,status:'host_native',started:'t6'}])),'host_compacted');
});

test('cache charts use the whole session, not only the bounded event suffix', async () => {
 const {mainCacheTrend,summaryCacheTrend}=await import('../src/afu_context/web/view-model.mjs');
 const receipts=Array.from({length:300},(_,i)=>({time:'t'+i,input_tokens:1000,cache_read_input_tokens:i%2?900:0,cache_usage_known:true,upstream_success:true,applied:i>=150,artifact_id:i>=150?'a':undefined}));
 const events=receipts.slice(-200).map(r=>({event:'request_receipt',...r}));
 const main=mainCacheTrend({events,observation:{request_points:receipts}});
 assert.equal(main.length,300); assert.equal(main[0].time,'t0'); assert.equal(main[0].index,1);
 assert.equal(main.filter(p=>p.firstUse).length,1); assert.ok(main[150].firstUse);
 const calls=Array.from({length:5},(_,i)=>({time:'s'+i,input_tokens:500,cache_read_input_tokens:400,cache_usage_known:true}));
 const sum=summaryCacheTrend({events:[],observation:{summary_points:calls}});
 assert.equal(sum.length,5); assert.equal(sum[0].ratio,0.8);
 // Older snapshots without the full lists still chart from events.
 assert.equal(mainCacheTrend({events,observation:{request_points:receipts.map(({cache_read_input_tokens,cache_usage_known,...r})=>r)}}).length,200);
});

test('a ready summary that keeps missing requests is reported with the reason', () => {
 const session=missed=>({host:'pi',id:'s',requests:5,summaries:1,applications:0,last_seen:'t',
  observation:{cycles:[{status:'waiting',missed_requests:missed,miss_reason:'anchor_not_found'}]},events:[]});
 for(const lang of ['zh','en']){
  const alert=diagnose({sessions:[session(3)]},lang).find(i=>i.title===(lang==='zh'?'摘要连续没对上':'Summary keeps missing'));
  assert.ok(alert);
  assert.match(alert.detail,/3/);
  assert.match(alert.detail,lang==='zh'?/找不到它覆盖的最后一条消息/:/last message it covers/);
  assert.ok(!diagnose({sessions:[session(1)]},lang).some(i=>i.title===alert.title));
  const dropped=diagnose({sessions:[{host:'pi',id:'s',requests:1,events:[{event:'summary_discarded',reason:'unmatched'}]}]},lang).find(i=>i.level==='info');
  assert.match(dropped.detail,lang==='zh'?/重新生成/:/prepares one/);
 }
});

test('a Codex derived thread is a side segment, never the main line', async () => {
 const {groupConversations,segmentRole}=await import('../src/afu_context/web/view-model.mjs');
 const main={host:'codex',id:'m',host_session:'c',requests:40,host_recorded:{matched:40,checked:40},latest_input_tokens:100000,threshold:163200,last_seen:'2026-11-09T12:08:20Z',first_seen:'2026-11-09T11:59:00Z',events:[]};
 const side={host:'codex',id:'s',host_session:'c',requests:1,latest_input_tokens:186744,threshold:163200,derived_thread:true,last_seen:'2026-11-09T12:08:32Z',events:[]};
 const [c]=groupConversations([main,side]);
 assert.equal(c.main,main);
 assert.equal(c.progress.context,100000);
 assert.equal(segmentRole(side,main),'side');
});

test('a Codex child matching the latest usage cannot stand in for an unobserved parent', async () => {
 const {groupConversations}=await import('../src/afu_context/web/view-model.mjs');
 // Identical input, cached and output counts mark both segments as latest.
 const parent={host:'codex',id:'parent',host_session:'c',requests:1,events:[],
   last_seen:'2026-11-11T10:05:00Z',host_recorded:{matched:1,checked:1,latest:true}};
 const child={...parent,id:'child',derived_thread:true,last_seen:'2026-11-11T10:08:00Z'};
 assert.equal(groupConversations([parent,child])[0].main,parent);
 const [onlyChild]=groupConversations([child]);
 assert.equal(onlyChild.main,null);assert.equal(onlyChild.status,'none');assert.equal(onlyChild.progress,null);
});

test('a session that compacted before but now sends full history over the trigger shows as stalled', async () => {
 const {sessionStatus}=await import('../src/afu_context/web/view-model.mjs');
 const point=(applied,input_tokens)=>({applied,input_tokens,upstream_success:true,time:'t'});
 const base={host:'codex',id:'s',requests:9,threshold:163200,upstream_applications:5,
   observation:{cycles:[{id:'a',status:'applied',started:'1',applied_at:'2'}]}};
 assert.equal(sessionStatus({...base,observation:{...base.observation,request_points:[point(true,195000),point(true,199000),point(true,195000)]}}),'compacted');
 assert.equal(sessionStatus({...base,observation:{...base.observation,request_points:[point(true,195000),point(false,282000),point(false,286000),point(false,303000)]}}),'stalled');
 // Below the trigger without a summary is normal, not stalled.
 assert.equal(sessionStatus({...base,observation:{...base.observation,request_points:[point(false,90000),point(false,95000),point(false,99000)]}}),'compacted');
});

test('a stalled session explains why in a few words', async () => {
 const {stallReason}=await import('../src/afu_context/web/view-model.mjs');
 assert.equal(stallReason({stall_reason:'no_safe_history_prefix'},'zh'),'历史里有暂时不能安全压缩的内容');
 assert.match(stallReason({stall_reason:'gateway_restarted'},'en'),/gateway restarted/);
 assert.match(stallReason({stall_reason:'proxy_unreachable'},'en'),/Proxy not reachable/);
 assert.equal(stallReason({stall_reason:'something_new'},'en'),'something_new');
 assert.equal(stallReason({},'zh'),null);
});

test('a segment without a matching host call cannot displace the last confirmed parent', async () => {
 const {groupConversations,segmentRole}=await import('../src/afu_context/web/view-model.mjs');
 // Codex Desktop background requests share the session id and carry a longer history.
 const main={host:'codex',id:'m',host_session:'c',requests:15,latest_input_tokens:48724,threshold:163200,
   host_recorded:{matched:15,checked:15},last_seen:'2026-11-10T06:02:19Z',first_seen:'2026-11-10T03:39:57Z',events:[]};
 const side={host:'codex',id:'s',host_session:'c',requests:6,latest_input_tokens:252482,threshold:163200,
   host_recorded:{matched:0,checked:6},last_seen:'2026-11-10T06:03:46Z',first_seen:'2026-11-10T03:39:54Z',events:[]};
 const [c]=groupConversations([main,side]);
 assert.equal(c.main,main);
 assert.equal(c.progress.context,48724);
 assert.equal(segmentRole(side,main),'side');
 // Without any transcript the largest recent context is the best guess, marked as inferred.
 const [plain]=groupConversations([{...main,host_recorded:undefined},{...side,host_recorded:undefined}]);
 assert.equal(plain.main.id,'s');assert.equal(plain.inferred,true);
});

test('a Claude continuation retires only the predecessor identified by the host', async () => {
 const {groupConversations,segmentRole,sessionStatus}=await import('../src/afu_context/web/view-model.mjs');
 // Measured: the gateway was replaced, its summary was gone, the full history
 // (984K) went out and Claude Code compacted. The old segment kept a ready
 // summary and the largest context, so it used to stay the main line at 197%.
 const old={host:'claude',id:'old',host_session:'c',requests:827,host_recorded:{matched:827,checked:827,superseded:true},latest_input_tokens:984909,threshold:500000,
   first_seen:'2026-11-09T07:13:17Z',last_request_at:'2026-11-11T11:33:33Z',last_seen:'2026-11-11T11:36:15Z',
   observation:{cycles:[{id:'a',status:'waiting',started:'2026-11-11T11:35:20Z',ready:'2026-11-11T11:36:15Z'}]},events:[]};
 const cont={host:'claude',id:'new',host_session:'c',requests:17,host_recorded:{matched:17,checked:17,latest:true},latest_input_tokens:106910,threshold:500000,
   first_seen:'2026-11-11T11:35:23Z',last_request_at:'2026-11-11T11:39:10Z',last_seen:'2026-11-11T11:39:27Z',
   host_continuation:{mark:'m1',time:'2026-11-11T11:35:23Z'},events:[]};
 // A sub-agent of the same session that ended before the compaction stays as it was.
 const sub={host:'claude',id:'sub',host_session:'c',requests:3,latest_input_tokens:60000,threshold:500000,
   first_seen:'2026-11-11T10:00:00Z',last_request_at:'2026-11-11T10:05:00Z',last_seen:'2026-11-11T10:05:00Z',events:[]};
 const [c]=groupConversations([old,cont,sub]);
 assert.equal(c.main,cont);
 assert.equal(c.progress.context,106910);
 assert.equal(c.status,'idle');  // the continued line itself has not compacted yet
 const ended=c.segments.find(s=>s.id==='old');
 assert.equal(segmentRole(ended,c.main),'earlier');
 assert.equal(sessionStatus(ended),'host_compacted');
 assert.equal(segmentRole(sub,c.main),'earlier');
 // After a gateway restart the continued segment reports the same mark again: nothing changes.
 const again={...cont,host_continuation:{mark:'m1',time:'2026-11-11T11:35:23Z'}};
 assert.equal(groupConversations([old,again])[0].main,again);
 // A late timestamp on the old segment never supersedes the transcript.
 const busy={...old,last_seen:'2026-11-11T11:40:00Z'};
 assert.equal(groupConversations([busy,cont])[0].main,cont);
 // Without the transcript (older logs) the continuation still ends the segment
 // whose requests stopped before it; the choice is marked as inferred.
 const plain={...cont,host_recorded:undefined};
 const [legacy]=groupConversations([{...old,host_recorded:undefined},plain]);
 assert.equal(legacy.main,plain);assert.equal(legacy.inferred,true);assert.equal(legacy.status,'idle');
});

test('the segment that produced the host\'s latest recorded reply is the main line, even when compaction made it smaller', async () => {
 const {groupConversations,sessionStatus}=await import('../src/afu_context/web/view-model.mjs');
 // Measured: a --resume probe (398K, summary never used) and the live line AFU compacted to 153K.
 const probe={host:'claude',id:'eca4181c',host_session:'c',requests:8,latest_input_tokens:398000,threshold:500000,
   first_seen:'2026-11-11T12:05:00Z',last_seen:'2026-11-11T13:16:09Z',host_recorded:{matched:3,checked:3},
   observation:{cycles:[{id:'p',status:'waiting',started:'2026-11-11T12:07:34Z',ready:'2026-11-11T12:07:52Z'}]},events:[]};
 const live={host:'claude',id:'48425858',host_session:'c',requests:16,latest_input_tokens:153300,threshold:500000,
   first_seen:'2026-11-11T12:30:00Z',last_seen:'2026-11-11T13:23:00Z',upstream_applications:16,host_recorded:{matched:16,checked:16,latest:true},
   observation:{cycles:[{id:'a',status:'applied',applications:16,started:'2026-11-11T13:19:50Z',ready:'2026-11-11T13:20:17Z'}]},events:[]};
 const [c]=groupConversations([probe,live]);
 assert.equal(c.main.id,'48425858');
 assert.equal(c.status,'compacted');
 assert.equal(c.progress.context,153300);
 // Without transcript evidence: the old rule, marked as inferred.
 const plain=groupConversations([{...probe,host_recorded:undefined},{...live,host_recorded:undefined}])[0];
 assert.equal(plain.main.id,'eca4181c');assert.equal(plain.inferred,true);
});

test('a Codex segment that made the host\'s latest call is the main line after a model switch', async () => {
 const {groupConversations}=await import('../src/afu_context/web/view-model.mjs');
 const old={host:'codex',id:'old',host_session:'c',requests:40,latest_input_tokens:398000,threshold:163200,
   first_seen:'2026-11-11T10:00:00Z',last_seen:'2026-11-11T10:58:00Z',host_recorded:{matched:40,checked:40},events:[]};
 const fresh={host:'codex',id:'new',host_session:'c',requests:12,latest_input_tokens:153000,threshold:163200,
   first_seen:'2026-11-11T10:59:00Z',last_seen:'2026-11-11T11:00:10Z',host_recorded:{matched:12,checked:12,latest:true},events:[]};
 assert.equal(groupConversations([old,fresh])[0].main.id,'new');
 // Both recorded, neither marked latest (older records): inferred from context, and said so.
 const [legacy]=groupConversations([old,{...fresh,host_recorded:{matched:12,checked:12}}]);
 assert.equal(legacy.main.id,'old');assert.equal(legacy.inferred,true);
});

test('host-only parent calls update the conversation without assigning a physical segment', async () => {
 const {groupConversations,resolveSession,valueSummary}=await import('../src/afu_context/web/view-model.mjs');
 const parent={host:'codex',host_session:'H',id:'P',requests:1,latest_input_tokens:70,threshold:100,
   host_recorded:{checked:1,matched:1}};
 const child={...parent,id:'C',derived_thread:true,upstream_applications:1,latest_input_tokens:950};
 const root={host:'codex',host_session:'H',unsegmented_requests:2,unsegmented_usage:{usage_samples:1,input_tokens:130},
   main:{time:'2026-11-11T10:10:10Z',last_segment:'P',input_tokens:130,threshold:100,applied:false,upstream_success:true,
         request_points:[{input_tokens:70,segment:'P'},{input_tokens:130}]}};
 const [c]=groupConversations([parent,child],[root]);
 // The latest parent call has no segment: the last confirmed parent segment
 // stays the main line, and the conversation shows that call's context.
 assert.equal(c.requests,4);assert.equal(c.main,parent);assert.equal(c.context,130);
 assert.equal(c.progress.fraction,1.3);assert.equal(c.status,'idle');
 const hostOnly={...root,main:{time:root.main.time,input_tokens:130}};
 assert.equal(groupConversations([parent,child],[hostOnly])[0].status,'idle');
 assert.deepEqual(c.parentPoints.map(p=>p.input_tokens),[70,130]);
 assert.equal(resolveSession([c],c.key).s,parent);
 assert.equal(resolveSession([c],c.key+'~codex:C').s,child);
 const [withoutSegments]=groupConversations([],[root]);
 assert.equal(withoutSegments.requests,2);assert.equal(withoutSegments.context,130);
 assert.equal(valueSummary([],[root]).activeSessions,1);
 assert.equal(valueSummary([],[root]).inputTokens,130);
});

test('the same segment can become current again, and only confirmed calls advance its context', async () => {
 const {groupConversations}=await import('../src/afu_context/web/view-model.mjs');
 const a={host:'claude',host_session:'H',id:'A',requests:3,latest_input_tokens:990,upstream_applications:1,
          host_recorded:{matched:2,checked:3}};
 const b={...a,id:'B',host_recorded:{matched:1,checked:1}};
 const root={host:'claude',host_session:'H',main:{segment:'A',input_tokens:80,threshold:120,applied:false}};
 const [c]=groupConversations([b,a],[root]);
 // A forwarded call does not undo earlier compaction of the same segment.
 assert.equal(c.main,a);assert.equal(c.progress.context,80);assert.equal(c.status,'compacted');
 const [changed]=groupConversations([a,b],[{...root,main:{segment:'B',input_tokens:16,applied:true,upstream_success:true}}]);
 assert.equal(changed.main,b);assert.equal(changed.context,16);assert.equal(changed.status,'compacted');
});

test('unsegmented memory receipts stay in the background and do not create an active chat', async () => {
 const {groupConversations,valueSummary}=await import('../src/afu_context/web/view-model.mjs');
 const root={host:'codex',host_session:'H',unsegmented_requests:2,unsegmented_usage:{input_tokens:18,usage_samples:2}};
 const memory={...root,activity:'memory_consolidation',unsegmented_requests:3};
 const [bg]=groupConversations([],[memory,{...root,unsegmented_requests:0}]);
 assert.equal(bg.key,'b:codex:H');assert.equal(bg.status,'idle');assert.equal(bg.requests,3);
 assert.equal(valueSummary([],[memory]).activeSessions,0);
 const mixed=groupConversations([],[root,memory]);
 assert.equal(mixed.length,2);assert.equal(mixed.find(c=>!c.background).requests,2);
 assert.equal(valueSummary([],[root,memory]).activeSessions,1);
});

test('a partially matched legacy segment never supplies its whole curve as parent usage', async () => {
 const {groupConversations}=await import('../src/afu_context/web/view-model.mjs');
 const mixed={host:'codex',host_session:'H',id:'mixed',requests:2,latest_input_tokens:400,
   host_recorded:{matched:1,checked:2,latest:true},observation:{request_points:[{input_tokens:60},{input_tokens:400}]}};
 const [c]=groupConversations([mixed]);
 // The segment's own points: the parent curve comes from the host's record only when there is one.
 assert.equal(c.main,mixed);assert.deepEqual(c.parentPoints.map(p=>p.input_tokens),[60,400]);assert.equal(c.context,400);
 const [estimated]=groupConversations([{...mixed,requests:1,latest_input_tokens:undefined,observation:{},
   estimated_input_tokens:500,host_recorded:{checked:1,matched:1,latest:true}}]);
 assert.equal(estimated.context,500);
});

test('a Claude sidechain remains a child even if its usage matches the latest parent call', async () => {
 const {groupConversations,segmentRole}=await import('../src/afu_context/web/view-model.mjs');
 const child={host:'claude',host_session:'H',id:'agent',requests:1,derived_thread:true,
              host_recorded:{matched:1,checked:1,latest:true}};
 const [c]=groupConversations([child]);
 assert.equal(segmentRole(child,c.main),'side');assert.equal(c.main,null);
});

test('a summary being prepared shows as compacting even when the latest call went out in full', async () => {
 const {groupConversations}=await import('../src/afu_context/web/view-model.mjs');
 // The trigger was crossed: the call was forwarded in full and a summary started in the background.
 const seg={host:'codex',host_session:'H',id:'S',requests:6,latest_input_tokens:150000,threshold:136000,
   host_recorded:{matched:5,checked:6,latest:true},last_seen:'2026-11-12T06:00:00Z',
   observation:{cycles:[{id:'x',status:'unconfirmed',started:'2026-11-12T06:00:00Z'}]}};
 const root={host:'codex',host_session:'H',main:{segment:'S',input_tokens:150000,threshold:136000,applied:false,upstream_success:true}};
 assert.equal(groupConversations([seg],[root])[0].status,'compacting');
 assert.equal(groupConversations([seg])[0].status,'compacting');
});

test('logs from gateways before reply tags still give every conversation a main line and a state', async () => {
 const {groupConversations,SESSION_STATES}=await import('../src/afu_context/web/view-model.mjs');
 // Claude receipts without "reply": the transcript cannot be matched at all.
 const used={host:'claude',host_session:'H',id:'A',requests:233,latest_input_tokens:120000,threshold:500000,upstream_applications:233,
   last_seen:'2026-11-11T11:00:00Z',observation:{cycles:[{id:'a',status:'applied',applications:233,started:'2026-11-11T09:00:00Z'}]}};
 const title={host:'claude',host_session:'H',id:'T',requests:1,latest_input_tokens:900,threshold:500000,last_seen:'2026-11-11T11:00:05Z'};
 const root={host:'claude',host_session:'H',main:{input_tokens:120000,threshold:500000}};
 for (const [c] of [groupConversations([used,title],[root]),groupConversations([used,title])]) {
  assert.equal(c.main,used);assert.equal(c.inferred,true);assert.equal(c.status,'compacted');
  assert.ok(SESSION_STATES.includes(c.status));
 }
});

test('a running Codex session goes compacting, ready, compacted, and compacting again when the compacted history reaches the trigger', async () => {
 const {sessionStatus}=await import('../src/afu_context/web/view-model.mjs');
 // Measured 2026-11-12 (session 311de3): started 07:59:28, ready 08:00:50,
 // second started 08:01:05, first used 08:01:40, second ready 08:02:32, used 08:02:54.
 const at=(cycles,points=[])=>sessionStatus({requests:40,threshold:163200,observation:{cycles,request_points:points}});
 const a={id:'a',status:'unconfirmed',started:'07:59:28'};
 const b={id:'b',status:'unconfirmed',started:'08:01:05'};
 const used=t=>({time:t,applied:true,upstream_success:true,input_tokens:60000});
 assert.equal(at([a]),'compacting');
 assert.equal(at([{...a,status:'waiting',ready:'08:00:50'}]),'ready');
 assert.equal(at([{...a,status:'waiting',ready:'08:00:50'},b]),'ready');
 assert.equal(at([{...a,status:'applied',ready:'08:00:50',applied_at:'08:01:40'},b],[used('08:01:40')]),'compacted');
 assert.equal(at([{...a,status:'applied',ready:'08:00:50',applied_at:'08:01:40'},{...b,status:'waiting',ready:'08:02:32'}],[used('08:02:23')]),'compacted');
 const both=[{...a,status:'applied',applied_at:'08:01:40'},{...b,status:'applied',ready:'08:02:32',applied_at:'08:02:54'}];
 assert.equal(at(both,[used('08:02:54')]),'compacted');
 // Later the compacted history grows past the trigger: a new summary starts
 // while requests still carry the current one.
 const c={id:'c',status:'unconfirmed',started:'08:40:00'};
 assert.equal(at([...both,c],[used('08:40:05')]),'compacting');
 assert.equal(at([...both,{...c,status:'waiting',ready:'08:41:00'}],[used('08:41:05')]),'ready');
 assert.equal(at([...both,{...c,status:'applied',ready:'08:41:00',applied_at:'08:41:30'}],[used('08:41:30')]),'compacted');
});
