/* no HTML interpolation; all diagnostic values use textContent. */
import {mainCacheTrend,summaryCacheTrend,cacheHitFraction,trend,diagnose,sessionKey,accessToken,partitionSessions,valueSummary,sessionStatus,currentContext,cycleTookEffect,durationParts as splitDuration,firstTime,groupConversations,segmentRole,segmentContext,triggerProgress,resolveSession,stallReason,discardReason} from '/view-model.mjs';
import {detectLang,translator,LANGS} from '/i18n.mjs';
// capability remains tab-scoped; never put it in links or query strings.
let token='';
try{token=accessToken(location.hash.slice(1)||sessionStorage.getItem('afu-panel-token')||'',location.origin);sessionStorage.setItem('afu-panel-token',token)}catch{token=''}
history.replaceState(null,'',location.pathname+location.search);
const $=id=>document.getElementById(id);let data,lastSnapshot;
const VIEWS=['overview','session','status'];
const LEGACY_VIEWS={diagnostics:'status'};

function stored(key){try{return localStorage.getItem(key)}catch{return null}}
function store(key,value){try{localStorage.setItem(key,value)}catch{}}
let lang=detectLang(stored('afu-panel-lang'),navigator.languages),t=translator(lang);
let theme=['light','dark','system'].includes(stored('afu-panel-theme'))?stored('afu-panel-theme'):'dark';
const systemDark=matchMedia('(prefers-color-scheme: dark)');
function applyTheme(){
 document.documentElement.dataset.theme=theme==='system'?(systemDark.matches?'dark':'light'):theme;
 document.querySelectorAll('[data-theme-choice]').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.themeChoice===theme)));
}
function applyStatic(){
 document.documentElement.lang=lang==='zh'?'zh-CN':'en';
 document.querySelectorAll('[data-i18n]').forEach(e=>{e.textContent=t(e.dataset.i18n)});
 document.querySelectorAll('[data-i18n-aria]').forEach(e=>e.setAttribute('aria-label',t(e.dataset.i18nAria)));
 document.querySelectorAll('[data-lang-choice]').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.langChoice===lang)));
}
applyTheme();applyStatic();
systemDark.addEventListener('change',()=>theme==='system'&&applyTheme());
document.querySelectorAll('[data-theme-choice]').forEach(b=>b.onclick=()=>{theme=b.dataset.themeChoice;store('afu-panel-theme',theme);applyTheme()});
document.querySelectorAll('[data-lang-choice]').forEach(b=>b.onclick=()=>{
 if(!LANGS.includes(b.dataset.langChoice)||b.dataset.langChoice===lang)return;
 lang=b.dataset.langChoice;t=translator(lang);store('afu-panel-lang',lang);applyStatic();
 if(data){render();updateNotice()}else{renderPage();if(!token)unavailable(true)}
});

/* Formatting */
const hostNames={claude:'Claude Code',codex:'Codex',pi:'Pi',dsh:'DSH'};
const hostName=h=>hostNames[h]||h||t('unknown');
const locale=()=>lang==='zh'?'zh-CN':'en-US';
const timeOf=v=>new Date(v).toLocaleTimeString(locale());
const dateTimeOf=v=>new Date(v).toLocaleString(locale());
const known=k=>t(k)!==k;
const eventLabel=r=>r.event==='summary_failed'&&r.reason==='summary_cancelled'?t('event.cancelled'):(known('event.'+r.event)?t('event.'+r.event):r.event);
function el(tag,text,cls){const e=document.createElement(tag);if(text!==undefined)e.textContent=String(text);if(cls)e.className=cls;return e}
function formatTokens(value){
 if(!Number.isFinite(value))return t('unknown');
 if(value>=1e6)return String(Number((value/1e6).toFixed(2)))+'M';
 return value<1000?String(Math.round(value)):String(Number((value/1000).toFixed(1)))+'k';
}
const withUnit=v=>Number.isFinite(v)?formatTokens(v)+' '+t('unit.tokens'):t('unknown');
function durationParts(ms){
 const d=splitDuration(ms);if(!d)return null;
 if(!d.minutes)return [String(d.seconds),t('unit.seconds')];
 return [String(d.minutes),t('unit.minutes')+(d.seconds?' '+d.seconds+' '+t('unit.seconds'):'')];
}
const duration=ms=>{const p=durationParts(ms);return p?p.join(' '):t('noData')};
const percent=f=>f===null?t('unknown'):(f*100).toFixed(1)+'%';
const cachePercent=(sessions,prefix='')=>percent(cacheHitFraction(sessions,prefix));
function table(headers,rows,numeric=[]){const wrap=el('div',undefined,'table-wrap'),tb=el('table'),head=el('tr');headers.forEach((h,i)=>head.append(el('th',h,numeric.includes(i)?'num':undefined)));tb.append(head);rows.forEach(row=>{const tr=el('tr');row.forEach((value,i)=>{const td=el('td',undefined,numeric.includes(i)?'num':undefined);td.append(value instanceof Node?value:document.createTextNode(String(value)));tr.append(td)});tb.append(tr)});wrap.append(tb);return wrap}
function card(label,value,unit,hint,cls){
 const c=el('div',undefined,'card'+(cls?' '+cls:'')),v=el('strong',value);
 if(unit)v.append(' ',el('small',unit));
 c.append(el('span',label,'card-label'),v);
 if(hint)c.append(el('span',hint,'card-hint'));
 return c;
}

/* Overview */
function render(){
 const byHost=s=>!$('host').value||s.host===$('host').value;
 const {attributed:list}=partitionSessions(data.sessions.filter(byHost));
 const roots=(data.host_conversations||[]).filter(byHost);
 $('source').textContent=data.source.labeled?' · '+t('source',{label:data.source.label}):'';
 renderValue(list,roots);
 const groups=groupConversations(list,roots),chats=groups.filter(c=>!c.background),background=groups.filter(c=>c.background);
 $('sessions').replaceChildren(chats.length?sessionTable(chats):el('div',t('sessions.empty'),'empty'));
 $('background-panel').hidden=!background.length;
 $('background-tasks').replaceChildren(...(background.length?[sessionTable(background,'col.task')]:[]));
 renderStatus();
 renderPage();
}
function renderValue(list,roots){
 const v=valueSummary(list,roots),tokens=n=>Number.isFinite(n)?[formatTokens(n),t('unit.tokens')]:[t('noData')];
 const avg=duration(v.averageMs);
 $('hero').replaceChildren(
  card(t('card.saved'),...tokens(v.savedTokens),v.savedPartial?t('card.saved.partial'):t('card.saved.hint'),'accent'),
  card(t('card.compactions'),String(v.applied),t('unit.times'),v.generated?t('card.compactions.hint',{generated:v.generated,avg}):t('card.compactions.none')),
 );
 $('stats').replaceChildren(
  card(t('card.input'),...tokens(v.inputTokens)),
  card(t('card.cacheHit'),cachePercent([...list,...roots.map(r=>r.unsegmented_usage).filter(Boolean)])),
  card(t('card.cost'),...tokens(v.compactionTokens)),
  card(t('card.sessions'),String(v.activeSessions)),
 );
}
const stateTone={compacted:'ok',host_compacted:'info',ready:'',compacting:'info',stalled:'unknown',failed:'danger',idle:'neutral',none:'neutral'};
function badge(k,s){
 const b=el('span',t('state.'+k),'badge '+stateTone[k]);b.title=t('state.'+k+'.hint');
 const why=k==='stalled'&&s?stallReason(s,lang):null;
 if(!why)return b;
 const box=el('span',undefined,'state-with-reason');box.append(b,el('span',why,'state-reason'));box.title=b.title;return box;
}
function stateBadge(s){return badge(sessionStatus(s),s)}
// Context of the main line against AFU's trigger: how far until a background summary starts.
function progressBar(p,context){
 const box=el('div',undefined,'progress');
 if(!p){box.append(el('span',Number.isFinite(context)?withUnit(context):t('dash'),'muted'));box.title=t('progress.unknown');return box}
 const pct=Math.min(100,Math.round(p.fraction*100)),tone=p.fraction>=1?'over':p.fraction>=0.8?'near':'';
 const track=el('div',undefined,'progress-track'),fill=el('div',undefined,'progress-fill '+tone);fill.style.width=pct+'%';track.append(fill);
 box.append(el('span',formatTokens(p.context)+' / '+formatTokens(p.threshold),'progress-text'),track,
  el('span',p.fraction>=1?t('progress.reached'):t('progress.remaining',{n:formatTokens(p.remaining)}),'progress-note'+(tone?' '+tone:'')));
 box.title=t('progress.hint',{pct:Math.round(p.fraction*100)});
 return box;
}
function sessionTable(conversations,firstColumn='col.session'){
 return table([t(firstColumn),t('col.status'),t('col.progress'),t('col.requests'),t('col.compactions'),t('col.saved'),t('col.cacheHit'),t('col.lastSeen')],conversations.map(c=>{
  const cell=el('div',undefined,'session-cell'),b=el('button',undefined,'link session-link');
  const id=c.id+(c.segments.length>1?' · '+t('segments.count',{n:c.segments.length}):'');
  const title=c.background?t('activity.memory_consolidation'):c.title;
  if(title)b.append(el('span',title,'session-title'));
  b.append(el('span',id,'session-id'));
  if(c.mixed)b.append(el('span',t('activity.mixed'),'state-reason'));
  b.title=[title,c.id].filter(Boolean).join(' · ');
  b.onclick=()=>navigate('session',c.key);cell.append(el('span',hostName(c.host),'host-tag'),b);
  return[cell,badge(c.status,c.main),progressBar(c.progress,c.context),c.requests,c.compactions,Number.isFinite(c.saved)?formatTokens(c.saved):t('dash'),cachePercent(c.usage),c.last_seen?timeOf(c.last_seen):t('dash')];
 }),[3,4,5,6,7]);
}
function segmentList(c,current){
 const box=$('segments');box.replaceChildren();
 if(!c.segments.length||(c.segments.length===1&&c.main&&!c.call)){box.hidden=true;return}
 box.hidden=false;box.append(el('h3',t(c.background?'background.segments':'segments.title',{n:c.segments.length})));
 if(!c.background)box.append(el('p',t('segments.hint'),'muted'));
 box.append(table([t('segments.col.segment'),t('segments.col.role'),t('col.progress'),t('col.requests'),t('segments.col.time')],c.segments.map(s=>{
  const role=segmentRole(s,c.main),b=el('button',s.id,'link');b.onclick=()=>navigate('session',c.key+'~'+sessionKey(s));
  if(s===current)b.setAttribute('aria-current','true');
  return[b,el('span',s.activity?t('activity.'+s.activity):t('segments.role.'+role),'badge '+(role==='main'?'info':'neutral')),progressBar(triggerProgress(s)),s.requests,timeOf(s.first_seen||s.last_seen)+' – '+timeOf(s.last_seen)];
 }),[3]));
}

/* Session detail */
function clearDetail(){
 for(const id of ['metrics','context-chart','compactions','economics','cache-trends','timeline','detail-id','detail-progress','segments'])$(id).replaceChildren();
 $('timeline').parentNode.hidden=true;
}
function showDetail(s,c,overview){
 const parentView=overview&&!c.background&&(c.host==='codex'||c.host==='claude');
 $('detail-title').textContent=[hostName(c.host),c.background?t('activity.memory_consolidation'):c.title,c.id].filter(Boolean).join(' · ');
 if(!s){
  clearDetail();
  $('detail-id').textContent=t('detail.noSegment');
  $('detail-progress').replaceChildren(badge(c.status),el('span',t('col.progress'),'muted'),progressBar(c.progress,c.context));
  showContext({observation:{request_points:c.parentPoints,context_window:c.call?.context_window}},!c.background);
  return;
 }
 $('timeline').parentNode.hidden=false;
 const o=s.observation||{},cycles=o.cycles||[],ready=cycles.filter(c=>c.ready&&Number.isFinite(c.duration_ms));
 $('detail-id').textContent=[t('detail.segment',{id:s.id}),parentView?t('detail.segmentScope'):null,parentView&&c.inferred?t('detail.inferred'):null,s.activity==='mixed'?t('activity.mixed'):null].filter(Boolean).join(' · ');
 const context=parentView?c.context:segmentContext(s);
 $('detail-progress').replaceChildren(parentView?badge(c.status,s):stateBadge(s),el('span',t('col.progress'),'muted'),progressBar(parentView?c.progress:triggerProgress(s),context));
 const summaryTokens=s.summary_usage_samples?(s.summary_input_tokens||0)+(s.summary_output_tokens||0):null;
 $('metrics').replaceChildren(...[
  ['metric.saved',Number.isFinite(o.removed_estimate)?withUnit(o.removed_estimate):t('noData')],
  ['metric.compactions',String(cycles.filter(cycleTookEffect).length)+(t('unit.times')?' '+t('unit.times'):'')],
  ['metric.wait',duration(o.compression_wait_ms)],
  ['metric.background',ready.length?duration(ready.reduce((a,c)=>a+c.duration_ms,0)):t('noData')],
  ['metric.context',withUnit(context)],
  ['metric.cost',summaryTokens==null?t('noData'):withUnit(summaryTokens)],
 ].map(([k,v])=>{const chip=el('span',undefined,'chip');chip.append(el('span',t(k)),el('strong',v));return chip}));
 const chart=parentView?{observation:{request_points:c.parentPoints,context_window:c.call?.context_window??o.context_window}}:s;
 showContext(chart,parentView);showCompactions(s);showEconomics(s);showTrends(s);
 $('timeline').replaceChildren(...[...s.events].reverse().map(r=>{const e=el('div',undefined,'event');e.append(el('small',dateTimeOf(r.time)),el('div',eventLabel(r)),el('pre',Object.entries(r).filter(([k])=>!['time','event','session','host','runtime_id','version','build','pid'].includes(k)).map(([k,v])=>k+'='+(/(?:^|_)tokens(?:_|$)/.test(k)||k==='threshold'||k==='context_window'?formatTokens(v):v)).join('  ')));return e}));
}
function interactiveChart(svg,count,left,right,describe){
 const wrap=el('div',undefined,'interactive-chart'),tip=el('div',undefined,'chart-tooltip');
 tip.hidden=true;wrap.append(svg,tip);
 function show(e){
  const matrix=svg.getScreenCTM();if(!matrix)return;
  const x=new DOMPoint(e.clientX,e.clientY).matrixTransform(matrix.inverse()).x;
  tip.textContent=describe(Math.round(Math.max(0,Math.min(1,(x-left)/(right-left)))*(count-1)));tip.hidden=false;
  const bounds=wrap.getBoundingClientRect(),localX=e.clientX-bounds.left,localY=e.clientY-bounds.top;
  tip.style.left=Math.max(0,Math.min(localX+12,bounds.width-tip.offsetWidth))+'px';
  tip.style.top=(localY>tip.offsetHeight+10?localY-tip.offsetHeight-8:localY+12)+'px';
 }
 svg.addEventListener('pointermove',show);svg.addEventListener('pointerdown',show);svg.addEventListener('pointerleave',()=>{tip.hidden=true});
 return wrap;
}
function tokenCount(value){return Number.isFinite(value)?value.toLocaleString('en-US')+' '+t('unit.tokens'):t('unknown')}
function showContext(s,parentView=false){
 const box=$('context-chart'),observation=s.observation||{},points=observation.request_points||[];
 box.replaceChildren(el('h3',t(parentView?'story.parentTitle':'story.title')));
 if(!points.some(p=>Number.isFinite(p.input_tokens))){box.append(el('p',t('story.empty'),'empty'));return}
 const svg=document.createElementNS('http://www.w3.org/2000/svg','svg');
 svg.setAttribute('viewBox','0 0 840 245');svg.setAttribute('role','img');svg.setAttribute('aria-label',t('story.aria'));
 const draw=(tag,attrs)=>{const n=document.createElementNS(svg.namespaceURI,tag);for(const [k,v] of Object.entries(attrs))n.setAttribute(k,v);svg.append(n);return n};
 const before=p=>Number.isFinite(p.input_tokens)&&p.applied&&p.upstream_success&&Number.isFinite(p.removed_tokens_estimate)?p.input_tokens+p.removed_tokens_estimate:null;
 const limit=observation.context_window,measured=points.map(p=>p.input_tokens).filter(Number.isFinite);
 const low=Math.min(...measured),high=Math.max(...measured),padding=Math.max((high-low)*0.15,high*0.015,1);
 const floor=Math.max(0,Math.floor(low-padding)),peak=Math.ceil(high+padding);
 const x=i=>65+745*i/Math.max(1,points.length-1),y=v=>197-157*(v-floor)/(peak-floor);
 for(let i=0;i<=4;i++){const value=floor+(peak-floor)*i/4,h=y(value);draw('line',{x1:65,x2:810,y1:h,y2:h,class:'chart-grid'});draw('text',{x:55,y:h+4,'text-anchor':'end',class:'chart-label'}).textContent=formatTokens(value)}
 const seen=new Set(),applications=[];let line=[];
 const flush=()=>{if(!line.length)return;draw('polygon',{points:[line[0][0]+',197',...line,line.at(-1)[0]+',197'].join(' '),class:'ctx-area'});draw('polyline',{points:line.join(' '),class:'ctx-line'});if(line.length===1)draw('circle',{cx:line[0][0],cy:line[0][1],r:2,class:'ctx-dot'});line=[]};
 points.forEach((p,i)=>{if(Number.isFinite(p.input_tokens))line.push([x(i),y(p.input_tokens)]);else flush()});flush();
 if(limit&&limit<=peak&&limit>=floor){draw('line',{x1:65,x2:810,y1:y(limit),y2:y(limit),class:'ctx-limit'});draw('text',{x:810,y:y(limit)-5,'text-anchor':'end',class:'ctx-limit-label'}).textContent=t('story.window',{n:formatTokens(limit)})}
 points.forEach((p,i)=>{if(p.applied&&p.upstream_success&&p.artifact_id&&!seen.has(p.artifact_id)){seen.add(p.artifact_id);applications.push({point:p,index:i+1});draw('line',{x1:x(i),x2:x(i),y1:37,y2:197,class:'mark-line'});if(Number.isFinite(p.input_tokens))draw('circle',{cx:x(i),cy:y(p.input_tokens),r:5,class:'mark-dot'})}});
 const ticks=[...new Set([0,Math.floor((points.length-1)/2),points.length-1])];
 ticks.forEach((i,n)=>draw('text',{x:x(i),y:221,'text-anchor':ticks.length>1&&n===0?'start':ticks.length>1&&n===ticks.length-1?'end':'middle',class:'chart-label'}).textContent=t('chart.request',{n:i+1})+(points[i]?.time?' · '+timeOf(points[i].time):''));
 box.append(interactiveChart(svg,points.length,65,810,i=>{
  const p=points[i],lines=[t('chart.request',{n:i+1})+(applications.some(a=>a.index===i+1)?t('chart.firstUse'):''),t('chart.time',{v:dateTimeOf(p.time)}),t('chart.actual',{v:tokenCount(p.input_tokens)})];
  if(before(p)!==null)lines.push(t('chart.before',{v:tokenCount(before(p))}),t('chart.saved',{v:tokenCount(p.removed_tokens_estimate)}));
  return lines.join('\n');
 }),el('p',t('story.legend')+(limit?t('story.windowNote',{n:formatTokens(limit)}):''),'muted'));
 if(observation.host_compaction_ms!=null)box.append(el('p',t('story.hostCompaction',{v:duration(observation.host_compaction_ms)}),'muted'));
 // Every request with its time, newest first.
 const all=el('details');all.append(el('summary',t('story.allRequests',{n:points.length})));
 all.append(table([t('story.col.request'),t('trend.col.time'),t('story.col.after'),t('trend.col.summary')],
  points.map((p,i)=>[t('chart.request',{n:i+1}),dateTimeOf(p.time),withUnit(p.input_tokens),p.upstream_success===false?t('trend.failed'):p.applied?t('trend.applied'):p.applied===false?t('trend.notApplied'):t('unknown')]).reverse(),[2]));
 box.append(all);
 if(applications.length){
  const details=el('details'),latest=applications.at(-1);
  const reduction=p=>Number.isFinite(p.removed_tokens_estimate)?t('approx',{v:withUnit(p.removed_tokens_estimate)}):t('unknown');
  details.append(el('summary',t('story.applications',{count:applications.length,index:latest.index,after:withUnit(latest.point.input_tokens),saved:reduction(latest.point)})));
  details.append(table([t('story.col.request'),t('trend.col.time'),t('story.col.after'),t('story.col.saved')],applications.map(({point,index})=>[t('chart.request',{n:index}),dateTimeOf(point.time),withUnit(point.input_tokens),reduction(point)]),[2,3]));
  box.append(details);
 }
}
function showCompactions(s){
 const box=$('compactions'),cycles=s.observation?.cycles||[];
 box.replaceChildren(el('h3',t('records.title')));
 const statuses=['applied','waiting','failed','cancelled','committed','superseded','unused','skipped','unknown','unconfirmed'];
 if(!cycles.length)box.append(el('p',t('records.empty'),'empty'));
 for(const c of [...cycles].reverse()){
  const tone=c.status==='applied'?' issue-ok':c.status==='failed'?' issue-error':['waiting','committed','unconfirmed','unknown'].includes(c.status)?' issue-unknown':'';
  const item=el('article',undefined,'issue'+tone),head=el('div',undefined,'issue-head');
  head.append(el('h4',statuses.includes(c.status)?t('cycle.'+c.status):t('cycle.other')),el('small',(when=>when?dateTimeOf(when):t('unknown'))(firstTime(c.started,c.ready,c.applied_at,c.committed_at,c.ended))));
  item.append(head);
  if(c.applied_at)item.append(el('p',t('records.applied',{after:withUnit(c.after_tokens),saved:withUnit(c.removed_estimate),wait:duration(c.wait_to_use_ms)}),'strong'));
  item.append(el('p',t('records.duration',{d:duration(c.duration_ms),n:c.concurrent_requests??t('dash')})));
  if(c.method)item.append(el('p',t('records.method.'+c.method,{v:c.summary_input_tokens!=null?withUnit(c.summary_input_tokens):t('unknown')}),'muted'));
  if(c.committed_at&&!c.applications)item.append(el('p',t('records.committed',{wait:duration(c.wait_to_commit_ms)})));
  const why=c.reason?discardReason(c.reason,lang):null;
  if(c.disposition&&c.applications)item.append(el('p',why?t('records.retired',{v:why}):t('records.disposed',{v:c.disposition}),'muted'));
  else if(c.reason)item.append(el('p',why??t('records.reason',{v:c.reason}),'muted'));
  box.append(item);
 }
 if(cycles.length)box.append(el('p',t('records.note'),'muted'));
}
function showEconomics(s){
 const box=$('economics'),v=s.economics||{};box.replaceChildren(el('h3',t('econ.title')));
 box.append(el('p',['prices_missing','incomplete','priced'].includes(v.status)?t('econ.'+v.status):t('econ.none'),'muted'));
 if(v.status==='prices_missing'){box.append(el('p',t('econ.howto',{key:s.host+':'+s.id}),'empty'));return}
 const money=x=>x==null?t('unknown'):Number(x).toFixed(6)+' '+v.unit;
 box.append(table([t('econ.col.metric'),t('econ.col.value')],[
  [t('econ.net'),money(v.estimated_net_savings)],
  [t('econ.payback'),v.estimated_payback==='estimated_paid_back'?t('econ.paid'):v.estimated_payback==='estimated_not_paid_back'?t('econ.notPaid'):t('econ.undetermined')],
  [t('econ.baseline'),money(v.baseline_cost)],
  [t('econ.observed'),money(v.observed_cost)],
  [t('econ.main'),money(v.main_cost)],[t('econ.summary'),money(v.summary_cost)],
  [t('econ.confirmed'),v.confirmed_applications??0],[t('econ.missingUsage'),v.missing_usage_records??0]],[1]));
 box.append(el('p',t('econ.assumption',{hit:v.baseline_cache_hit==null?t('econ.unset'):(v.baseline_cache_hit*100).toFixed(1)+'%'}),'muted'));
 if(v.ready_without_confirmed_use)box.append(el('p',t('econ.readyUnused'),'empty'));
}
function showTrends(s){
 const box=$('cache-trends');box.replaceChildren(el('h3',t('trend.title')),el('p',t('trend.hint'),'muted'));
 for(const [event,nameKey] of [['request_receipt','trend.main'],['summary_ready','trend.summary']]){
  const name=t(nameKey),points=event==='request_receipt'?mainCacheTrend(s):summaryCacheTrend(s),wrap=el('section',undefined,'chart-card');
  wrap.append(el('h4',t('trend.heading',{name,v:cachePercent([s],event==='request_receipt'?'':'summary_')})));
  if(!points.some(p=>p.ratio!==null)){wrap.append(el('p',t('trend.empty'),'empty'));box.append(wrap);continue}
  const ns='http://www.w3.org/2000/svg',svg=document.createElementNS(ns,'svg');svg.setAttribute('viewBox','0 0 680 190');svg.setAttribute('role','img');svg.setAttribute('aria-label',t('trend.aria',{name}));
  const shape=(tag,attrs,text)=>{const n=document.createElementNS(ns,tag);for(const [k,v] of Object.entries(attrs))n.setAttribute(k,String(v));if(text)n.textContent=text;svg.append(n);return n};
  for(const v of [0,.5,1]){const y=150-v*120;shape('line',{x1:46,y1:y,x2:660,y2:y,class:'chart-grid'});shape('text',{x:38,y:y+4,'text-anchor':'end',class:'chart-label'},(v*100)+'%')}
  if(event==='request_receipt')wrap.append(el('p',t('trend.axisNote'),'muted'));
  let previous=null;
  for(const [i,p] of points.entries()){
   const x=46+(points.length===1?0:i/(points.length-1)*610),y=p.ratio===null?null:150-p.ratio*120;
   if(p.firstUse)shape('line',{x1:x,x2:x,y1:30,y2:150,class:'mark-line'});
   if(y===null){previous=null;continue}
   if(previous)shape('line',{x1:previous.x,y1:previous.y,x2:x,y2:y,class:'chart-line'});
   shape('circle',{cx:x,cy:y,r:p.applied?5:3.5,class:p.applied?'chart-applied':'chart-point'});previous={x,y};
  }
  shape('text',{x:46,y:178,class:'chart-label'},t('chart.request',{n:points[0].index})+' · '+timeOf(points[0].time));shape('text',{x:656,y:178,'text-anchor':'end',class:'chart-label'},t('chart.request',{n:points.at(-1).index})+' · '+timeOf(points.at(-1).time));
  wrap.append(interactiveChart(svg,points.length,46,656,i=>{const p=points[i];return [t('chart.request',{n:p.index})+(p.firstUse?t('chart.firstUse'):''),t('chart.time',{v:dateTimeOf(p.time)}),t('trend.tipHit',{name,v:percent(p.ratio)}),t('trend.tipCached',{v:tokenCount(p.cached)}),t('trend.tipTotal',{v:tokenCount(p.total)})].join('\n')}));
  const details=el('details');details.append(el('summary',t('trend.details')),table([t('trend.col.index'),t('trend.col.time'),t('trend.col.hit'),t('trend.col.tokens'),t('trend.col.summary')],points.map(p=>[p.index,timeOf(p.time),percent(p.ratio),formatTokens(p.total)+' / '+formatTokens(p.cached),p.failed?t('trend.failed'):p.applied?t('trend.applied'):p.applied===false?t('trend.notApplied'):t('unknown')]),[0,2,3]));
  wrap.append(details);box.append(wrap);
 }
}

/* Status */
function renderStatus(){
 $('version').textContent=t('status.disk',{version:data.disk.version,build:data.disk.build});
 $('installs').replaceChildren(...data.installations.map(i=>{
  const c=el('div',undefined,'install'),head=el('div',undefined,'install-head');
  head.append(el('strong',hostName(i.host)),el('span',i.installed?t('status.installed'):t('status.notInstalled'),i.installed?'badge ok':'badge neutral'));
  c.append(head,el('div',t('status.mode',{v:known('mode.'+i.mode)?t('mode.'+i.mode):(i.mode||t('unknown'))}),'muted'),el('div',i.running?.build?t('status.running',{v:i.running.build}):(['launcher','host'].includes(i.mode)?t('status.launcher'):t('status.serviceUnknown')),'muted'));
  return c;
 }));
 $('runtimes').replaceChildren(table([t('status.col.host'),t('status.col.build'),t('status.col.match'),t('status.col.time')],data.runtimes.map(r=>[hostName(r.host),r.build||t('unknown'),r.matches_disk?t('yes'):t('no'),r.time?dateTimeOf(r.time):t('unknown')])));
 renderIssues();
}
function renderIssues(){
 const issues=diagnose(data,lang),filter=$('severity').value,list=issues.filter(i=>!filter||i.level===filter);
 if(!list.length){$('issue-list').replaceChildren(el('p',issues.length?t('status.filteredEmpty'):t('status.empty'),'empty'));return}
 $('issue-list').replaceChildren(...list.map(i=>{
  const item=el('article',undefined,'issue issue-'+i.level),head=el('div',undefined,'issue-head');
  head.append(el('span',t('sev.'+i.level),'badge'),el('h3',i.title));
  if(i.time)head.append(el('small',dateTimeOf(i.time)));
  item.append(head,el('p',i.detail));
  if(i.command){
   const row=el('div',undefined,'command-row'),code=el('code',i.command),copy=el('button',t('repair.copy'),'secondary');
   copy.onclick=async()=>{try{await navigator.clipboard.writeText(i.command);copy.textContent=t('repair.copied')}catch{copy.textContent=t('repair.copyFailed')}};
   row.append(code,copy);item.append(row);
  }
  if(i.key){const b=el('button',t('status.viewSession')+' · '+i.key,'link');b.onclick=()=>navigate('session',i.key);item.append(b)}
  return item;
 }));
}

/* Routing and data */
function currentView(){const v=new URLSearchParams(location.search).get('view')||'overview';return LEGACY_VIEWS[v]||v}
function navigate(view,id){const q=new URLSearchParams({view});if(id)q.set('id',id);history.pushState(null,'','?'+q);renderPage();window.scrollTo(0,0)}
window.addEventListener('popstate',()=>renderPage());
document.querySelectorAll('a[href^="?view="]').forEach(a=>a.addEventListener('click',e=>{if(e.ctrlKey||e.metaKey||e.shiftKey)return;e.preventDefault();navigate(a.dataset.view||new URL(a.href).searchParams.get('view'))}));
function renderPage(){
 let view=currentView();
 if(!VIEWS.includes(view)){navigate('overview');return}
 document.querySelectorAll('.page-nav a').forEach(a=>{if(a.dataset.view===(view==='session'?'overview':view))a.setAttribute('aria-current','page');else a.removeAttribute('aria-current')});
 $('page-title').textContent=t('nav.'+view);
 document.title='AntAFuContext';
 if(!data)return;
 $('overview').hidden=view!=='overview';$('detail').hidden=view!=='session';$('status').hidden=view!=='status';
 if(view==='session'){
  // id is a conversation key, optionally "~host:segment" to pick one segment; old links use the segment key alone.
  const id=new URLSearchParams(location.search).get('id')||'';
  const {c,s,overview}=resolveSession(groupConversations(data.sessions,data.host_conversations),id);
  if(c){showDetail(s,c,overview);segmentList(c,s)}else{clearDetail();$('detail-title').textContent=t('detail.missing')}
 }
}
function unavailable(auth){
 data=undefined;lastSnapshot=undefined;
 for(const id of ['overview','detail','status'])$(id).hidden=true;
 $('source').textContent=' · '+t('source.none');$('access').hidden=!auth;
 $('notice').textContent=auth?t('notice.auth'):t('notice.offline');
}
function updateNotice(){if(!data)return;const r=data.data_range||{},problems=(r.damaged_lines||0)+(r.overlong_lines||0)+(r.unreadable_files||0);$('notice').textContent=t('notice.updated',{time:timeOf(data.generated_at)})+(r.retention_days?t('notice.range',{days:r.retention_days,earliest:r.earliest?timeOf(r.earliest):t('dash')}):'')+(data.truncated||r.truncated?t('notice.truncated'):'')+(problems?t('notice.readProblems',{n:problems}):'')}
let inflight=null;
async function refresh(options={}){
 if(!token){unavailable(true);return}
 if(options.background&&inflight)return;  // Auto-refresh never cancels a load.
 // A newer refresh (e.g. a range change) replaces the one in flight, so an
 // older response can never overwrite the current filter's data.
 inflight?.abort();
 const controller=new AbortController(),mine=controller;inflight=controller;
 const timer=setTimeout(()=>controller.abort(),10000);
 try{
  const r=await fetch('/api/snapshot?range='+$('range').value,{headers:{Authorization:'Bearer '+token},signal:controller.signal});
  if(inflight!==mine)return;
  if(r.status===403){unavailable(true);return}
  if(!r.ok)throw Error();
  const fresh=await r.json();if(inflight!==mine)return;if(fresh.dashboard_schema!==2||!fresh.source)throw Error();
  data=fresh;$('access').hidden=true;$('access-error').textContent='';
  const snapshot=JSON.stringify({...data,generated_at:null});if(snapshot!==lastSnapshot){render();lastSnapshot=snapshot}
  updateNotice();
 }catch{if(inflight===mine)unavailable(false)}finally{clearTimeout(timer);if(inflight===mine)inflight=null}
}
$('access-form').onsubmit=e=>{e.preventDefault();try{token=accessToken($('access-token').value,location.origin);sessionStorage.setItem('afu-panel-token',token);$('access-token').value='';refresh()}catch{$('access-error').textContent=t('access.error')}};
$('refresh').onclick=()=>refresh();$('range').onchange=()=>{lastSnapshot=null;refresh()};$('host').onchange=()=>data&&render();$('severity').onchange=()=>data&&renderIssues();
const copyButton=$('copy-status');
copyButton.onclick=async()=>{if(!data)return;try{await navigator.clipboard.writeText(JSON.stringify({disk:data.disk,truncated:data.truncated,issues:diagnose(data,lang),sessions:data.sessions.map(s=>({host:s.host,id:s.id,requests:s.requests,summaries:s.summaries,applications:s.applications,observation:s.observation}))},null,2));copyButton.textContent=t('status.copied')}catch{copyButton.textContent=t('status.copyFailed')}};
renderPage();refresh();setInterval(()=>refresh({background:true}),5000);
