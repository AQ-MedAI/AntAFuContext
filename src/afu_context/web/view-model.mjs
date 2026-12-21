// Pure projections: missing telemetry never becomes success or a zero-percent hit.
export const sessionKey = s => s.host + ':' + s.id;
// Weight by input tokens over the requests that reported cache usage.
export function cacheHitFraction(sessions, prefix = '') {
  let input = 0, cached = 0;
  for (const session of sessions) {
    // Only requests whose provider reported cache usage count; the rest
    // (and sessions with none) are unknown, never misses.
    if (!session[prefix + 'usage_samples'] || !session[prefix + 'cache_known_samples']) continue;
    const known = session[prefix + 'cache_known_input_tokens'];
    const total = Number.isFinite(known) && known > 0 ? known : session[prefix + 'input_tokens'];
    const read = session[prefix + 'cache_read_input_tokens'];
    if (!Number.isFinite(known) && session[prefix + 'cache_known_samples'] !== session[prefix + 'usage_samples']) continue;
    if (!Number.isFinite(total) || !Number.isFinite(read) || read < 0 || read > total) return null;
    input += total;
    cached += read;
  }
  return input > 0 ? cached / input : null;
}
export function trend(events, event) {
  return events.filter(r => r.event === event).map((r, index) => {
    const total=r.input_tokens, cached=r.cache_read_input_tokens;
    const known=r.cache_usage_known === true && Number.isFinite(total) && total>0 && Number.isFinite(cached) && cached>=0 && cached<=total;
    return {index:index+1,time:r.time,ratio:known?cached/total:null,total:Number.isFinite(total)?total:null,cached:known?cached:null,applied:r.applied===true&&r.upstream_success===true,failed:r.upstream_success===false};
  });
}
// Whole-session cache history. The session's event table is a bounded suffix
// (the last 200 events), so charts use the observation's full point lists and
// fall back to the events only for older data that lacks them.
export function mainCacheTrend(session) {
  const receipts = session.observation?.request_points;
  const full = Array.isArray(receipts) && receipts.some(r => 'cache_usage_known' in r || 'cache_read_input_tokens' in r);
  const points = full ? trend(receipts.map(r => ({event:'request_receipt', ...r})), 'request_receipt') : trend(session.events, 'request_receipt');
  const offset = full || !Array.isArray(receipts) || receipts.length < points.length ? 0 : receipts.length - points.length;
  if (!full && offset && !points.every((p, i) => p.time === receipts[offset + i].time)) return points;
  const firstUses = new Set(), seen = new Set();
  (full ? receipts : receipts || []).forEach((r, i) => {
    if (r.applied && r.upstream_success && r.artifact_id && !seen.has(r.artifact_id)) {
      firstUses.add(i);
      seen.add(r.artifact_id);
    }
  });
  return points.map((p, i) => ({...p, index:offset + i + 1, firstUse:firstUses.has(offset + i)}));
}
export function summaryCacheTrend(session) {
  const calls = session.observation?.summary_points;
  return Array.isArray(calls) ? trend(calls.map(r => ({event:'summary_ready', ...r})), 'summary_ready') : trend(session.events, 'summary_ready');
}
// Reasons emitted by the native gateway (local_proxy.py) and the Pi/DSH adapters.
const SKIP_REASONS = {
  zh: {
    no_safe_history_prefix:'当前历史里没有可以安全压缩的部分（例如工具调用还没结束）。',
    side_request:'Codex 的一次性旁路请求，不为它单独做摘要。',
    request_prefix_mismatch:'摘要已生成，但这次请求的历史和摘要覆盖的范围对不上，请求按原样发送；摘要留待宿主自身压缩时使用。',
    anchor_not_found:'摘要已生成，但这次请求里找不到它覆盖的最后一条消息（可能换了分支或回退了历史），请求按原样发送。',
    anchor_in_current_turn:'摘要覆盖到了当前这一轮，替换会删掉正在处理的问题，这次按原样发送。',
    low_overlap:'这次请求里摘要认识的消息太少，可能是偶然对上，为安全起见按原样发送。',
    content_changed:'摘要覆盖的消息内容已被改写（例如宿主编辑了上下文），这次按原样发送。',
    host_prepared_unused:'预先生成的摘要没对上这次的历史，改为当场生成摘要。',
    manual_window_required:'无法自动获取模型的上下文窗口，需要用 afu install <宿主> --context-window <token 数> 手动指定。',
    no_gain_or_memory_limit:'压缩后不会更短，或本地摘要缓存已满。',
    no_gain:'压缩后不会更短，这次不需要压缩。',
    memory_limit:'本地摘要缓存已满（其他对话的摘要正在使用），这次没有保存摘要。',
  },
  en: {
    no_safe_history_prefix:'No part of the current history can be safely compacted yet (for example, a tool call is still open).',
    side_request:'A one-off Codex side request; it gets no summary of its own.',
    request_prefix_mismatch:'A summary is ready, but this request’s history does not match the range it covers; the request was sent unchanged and the summary waits for the host’s own compaction.',
    anchor_not_found:'A summary is ready, but the last message it covers is not in this request (another branch or rewound history); the request was sent unchanged.',
    anchor_in_current_turn:'The summary reaches into the current turn; applying it would remove the question being worked on, so the request was sent unchanged.',
    low_overlap:'Too few messages in this request are ones the summary covers; it may have matched by chance, so the request was sent unchanged.',
    content_changed:'A message the summary covers was rewritten (for example, the host edited its context); the request was sent unchanged.',
    host_prepared_unused:'The summary prepared in advance did not fit this history; a summary was made on the spot instead.',
    manual_window_required:'The model’s context window could not be detected; set it with afu install <host> --context-window <tokens>.',
    no_gain_or_memory_limit:'Compaction would not make the history shorter, or the local summary cache is full.',
    no_gain:'Compaction would not make the history shorter; nothing to do this time.',
    memory_limit:'The local summary cache is full (other conversations are using their summaries); this summary was not kept.',
  },
};
// Why compaction stopped (diagnostics.snapshot stall_reason), in a few words.
export const STALL_REASONS = {
  zh: {
    no_safe_history_prefix:'历史里有暂时不能安全压缩的内容',
    side_request:'一次性旁路请求，不单独摘要',
    gateway_restarted:'网关已重启，尚未观察到此前的摘要被恢复或再次使用',
    request_prefix_mismatch:'历史和摘要对不上',
    manual_window_required:'不知道模型的上下文窗口',
    no_gain:'压缩后不会更短',
    memory_limit:'本地摘要缓存已满',
    summary_timeout:'生成摘要超时',
    summary_limit:'摘要过长',
    incomplete_summary:'摘要没有生成完整',
    empty_summary:'模型返回了空摘要',
    summary_output_limit:'摘要超出输出上限',
    summary_rate_limited:'生成摘要时被限流',
    summary_context_exceeded:'历史超出模型窗口',
  },
  en: {
    no_safe_history_prefix:'the history holds something that cannot be compacted safely yet',
    side_request:'a one-off side request, not summarized on its own',
    gateway_restarted:'the gateway restarted; no recovery or reuse of the previous summary has been observed yet',
    request_prefix_mismatch:'the history no longer matches the summary',
    manual_window_required:'the model window is unknown',
    no_gain:'compaction would not make it shorter',
    memory_limit:'the local summary cache is full',
    summary_timeout:'summarizing timed out',
    summary_limit:'the summary was too long',
    incomplete_summary:'the summary was incomplete',
    empty_summary:'the model returned an empty summary',
    summary_output_limit:'the summary hit the output limit',
    summary_rate_limited:'summarizing was rate limited',
    summary_context_exceeded:'the history exceeds the model window',
  },
};
export function stallReason(s, lang = 'zh') {
  const reason = s.stall_reason;
  if (!reason) return null;
  const table = STALL_REASONS[lang] || STALL_REASONS.zh;
  return table[reason] ?? (NETWORK_REASONS[lang] || NETWORK_REASONS.zh)[reason] ?? reason;
}
const DISCARD_REASONS = {
  zh: { unmatched:'连续几次请求都没对上，已丢弃，下一轮会按当前历史重新生成。', host_compacted:'宿主已经用自己的摘要压缩了这段历史，AFU 的摘要不再需要。',
        superseded:'对话继续变长后生成了覆盖更多历史的新摘要，后续请求改用新摘要。这是正常更替。',
        host_commit_failed:'宿主没能采用这份摘要，这一次改用宿主自己的压缩。', rejected_by_upstream:'模型服务拒绝了带这份摘要的请求，已停用，下一轮重新生成。',
        stale_segment:'对话已经切到别的分段，这份摘要不再需要。', service_stopped:'网关已停止，摘要随之释放。' },
  en: { unmatched:'It did not fit several requests in a row and was dropped; the next turn prepares one for the current history.', host_compacted:'The host compacted this history with its own summary; the AFU summary is no longer needed.',
        superseded:'The conversation grew and a newer summary covering more history replaced it. This is a normal handover.',
        host_commit_failed:'The host could not accept this summary; it used its own compaction this time.', rejected_by_upstream:'The model service rejected a request carrying this summary; it was retired and the next turn prepares a new one.',
        stale_segment:'The conversation moved on to another segment; this summary is no longer needed.', service_stopped:'The gateway stopped and released the summary.' },
};
/** A plain-language explanation of why a summary was retired, or null when unknown. */
export function discardReason(reason, lang = 'zh') {
  return (DISCARD_REASONS[lang] || DISCARD_REASONS.zh)[reason] ?? null;
}
// Upstream connection failures the gateway classifies (network_route.classify).
export const NETWORK_REASONS = {
  zh: {
    pac_unsupported:'无法解析 macOS PAC 自动代理。请配置可用的 HTTPS_PROXY，再运行 afuctx doctor。',
    proxy_unreachable:'代理连不上：确认代理软件在运行，端口没有变化。',
    proxy_timeout:'代理没有及时响应。',
    proxy_auth_required:'代理要求登录（HTTP 407）：把用户名密码写进 HTTPS_PROXY，或在代理里放行。',
    proxy_refused:'代理拒绝了连接。',
    dns_error:'解析不了模型服务的域名（DNS）。',
    tls_certificate:'模型服务的证书不受信任：公司 CA 请通过 SSL_CERT_FILE 指定。',
    tls_error:'与模型服务的 TLS 握手失败。',
    connect_timeout:'连接模型服务超时。',
    connection_refused:'模型服务拒绝了连接。',
    connection_failed:'连不上模型服务。',
    upstream_disconnected:'模型服务在回复中途断开。',
    transport_error:'连接模型服务失败。',
  },
  en: {
    pac_unsupported:'Cannot evaluate macOS PAC. Set HTTPS_PROXY to an approved proxy and run afuctx doctor.',
    proxy_unreachable:'Proxy not reachable: check that your proxy app is running and its port has not changed.',
    proxy_timeout:'The proxy did not answer in time.',
    proxy_auth_required:'The proxy asks for a login (HTTP 407): put user:password in HTTPS_PROXY or allow this app in the proxy.',
    proxy_refused:'The proxy refused the connection.',
    dns_error:'The model server name could not be resolved (DNS).',
    tls_certificate:'The model server certificate is not trusted: set SSL_CERT_FILE to your company CA.',
    tls_error:'TLS handshake with the model server failed.',
    connect_timeout:'Connecting to the model server timed out.',
    connection_refused:'The model server refused the connection.',
    connection_failed:'Could not connect to the model server.',
    upstream_disconnected:'The model server closed the connection mid-reply.',
    transport_error:'Connecting to the model server failed.',
  },
};
export const repairCommand = host => `afuctx repair ${host} --network`;

const DIAGNOSIS_TEXT = {
  zh: {
    truncated:['日志超过读取上限','日志条数超过读取上限，统计只覆盖最新的部分。'],
    summaryFailed:'压缩失败', adapterError:'接入异常', requestFailed:'对话请求失败',
    networkFailed:'连不上模型服务', networkFix:'在终端运行下面的命令，会重新查找代理并验证能连通后再生效，不影响正在进行的对话。',
    failureDetail:(reason,status)=>`原因：${reason??'未记录'}；HTTP 状态：${status??'未知'}。这是当时的记录，不代表现在仍有问题。`,
    failedRun:(n,first,last)=>`连续 ${n} 次请求失败（宿主在自动重试）。`,
    recovered:' 之后的请求已恢复正常。',
    cancelled:['压缩已取消','压缩在完成前被取消，不算失败；已经发出的模型调用仍可能产生费用。'],
    unmeasured:['宿主没有上下文计量','宿主没有提供自己的上下文大小，压缩触发改按 AFU 自己对文本的计数判断。只影响触发时机，不影响对话。'],
    discarded:['摘要已停用',reason=>DISCARD_REASONS.zh[reason]??`原因：${reason??'未记录'}。是否用上过可以在会话的压缩历史里查看。`],
    skipped:['跳过压缩',reason=>`${SKIP_REASONS.zh[reason]??'原因：'+(reason??'未记录')+'。'}跳过不影响对话，只是这一次没有压缩。`],
    unapplied:['摘要还没用上','摘要已经生成，但还没有请求用上它，可能在等下一次对话。'],
    unmatched:['摘要连续没对上',(n,reason)=>`摘要已生成，但连续 ${n} 次请求都没用上（${SKIP_REASONS.zh[reason]??reason??'原因未记录'}）。宿主的上下文可能和 AFU 认识的不一致，可以把这个会话的日志反馈给我们。`],
    noRequests:['还没收到对话请求','暂时没有记录到这个会话的对话请求，可以发一条消息再看。'],
    cacheGap:['部分请求缺少缓存数据',n=>`最近有 ${n} 次请求没有返回缓存用量，这些请求的命中率显示为未知。`],
    rerouted:['已自动换用新的网络路线','连续几次连不上模型服务，AFU 重新查找并验证了一条能用的路线，之后的请求走新路线。'],
    rerouteFailed:['自动换路线失败','连续几次连不上模型服务，AFU 没有找到能用的路线。在终端运行 afuctx doctor 检查；急用可先 afuctx off 让宿主直连模型。'],
    paused:['AFU 已暂停','这个宿主现在直连模型，不经过 AFU。运行 afuctx on 恢复。'],
    buildDrift:['运行版本与安装版本不同',(host,run,disk)=>`${host??'未知宿主'}：运行中 ${run??'未知'}，已安装 ${disk??'未知'}。新开会话会使用新版本，不需要中断正在进行的对话。`],
  },
  en: {
    truncated:['Logs exceed the read limit','There are more log events than the reader keeps; stats only cover the newest part.'],
    summaryFailed:'Compaction failed', adapterError:'Integration error', requestFailed:'Conversation request failed',
    networkFailed:'Cannot reach the model server', networkFix:'Run the command below in a terminal: it finds the proxy again and applies it only after verifying the connection. Running conversations are not affected.',
    failureDetail:(reason,status)=>`Reason: ${reason??'not recorded'}; HTTP status: ${status??'unknown'}. This is a past record, not necessarily a current problem.`,
    failedRun:(n,first,last)=>`${n} requests in a row failed (the host was retrying). `,
    recovered:' Later requests succeeded again.',
    cancelled:['Compaction cancelled','Compaction was cancelled before finishing. Not a failure, though model calls already made may still cost money.'],
    unmeasured:['No host context measurement','The host did not provide its own context size; the compaction trigger follows AFU’s own count of the text. Only the timing is affected.'],
    discarded:['Summary retired',reason=>DISCARD_REASONS.en[reason]??`Reason: ${reason??'not recorded'}. Check the session’s compaction history to see whether it was used.`],
    skipped:['Compaction skipped',reason=>`${SKIP_REASONS.en[reason]??'Reason: '+(reason??'not recorded')+'.'} Skipping does not affect the conversation; this round was simply not compacted.`],
    unapplied:['Summary not used yet','A summary is ready but no request has used it yet; it may be waiting for the next message.'],
    unmatched:['Summary keeps missing',(n,reason)=>`A summary is ready, but ${n} requests in a row did not use it (${SKIP_REASONS.en[reason]??reason??'reason not recorded'}). The host’s context may differ from what AFU expects; please send us this session’s log.`],
    noRequests:['No conversation requests yet','No requests recorded for this session yet. Send a message and check again.'],
    cacheGap:['Some requests lack cache data',n=>`${n} recent request(s) did not report cache usage, so their hit rate shows as unknown.`],
    rerouted:['Switched to a new network route','The model service could not be reached several times in a row; AFU found and verified another route, used from the next request.'],
    rerouteFailed:['Automatic route switch failed','The model service could not be reached several times in a row and AFU found no working route. Run afuctx doctor in a terminal; afuctx off sends the host straight to the model meanwhile.'],
    paused:['AFU is paused','This host talks to its model directly, not through AFU. Run afuctx on to resume.'],
    buildDrift:['Running version differs from installed',(host,run,disk)=>`${host??'unknown host'}: running ${run??'unknown'}, installed ${disk??'unknown'}. New sessions pick up the new version; no need to interrupt ongoing ones.`],
  },
};
// A ready summary that missed this many requests in a row is worth a look.
export const UNMATCHED_ALERT = 3;
export function diagnose(data, lang = 'zh') {
  const T=DIAGNOSIS_TEXT[lang]||DIAGNOSIS_TEXT.zh;
  const issues=[];
  const add=(level,title,detail,s=null,time=null)=>issues.push({level,title,detail,key:s?sessionKey(s):null,time});
  if(data.truncated||data.data_range?.truncated)add('unknown',...T.truncated);
  for(const s of data.sessions||[]) {
    // Failed conversation requests in a row (one outage, the host retrying)
    // are one entry: when it started, how many, and whether a later request
    // succeeded.
    let run=null;
    const flush=recovered=>{
      if(!run)return;
      const network=run.reasons.map(r=>(NETWORK_REASONS[lang]||NETWORK_REASONS.zh)[r]).find(Boolean);
      const statuses=[...new Set(run.statuses.filter(v=>v!=null))];
      const reasons=[...new Set(run.reasons.filter(Boolean))];
      const head=run.count>1?T.failedRun(run.count,run.first,run.last):'';
      const tail=recovered?T.recovered:'';
      if(network&&['claude','codex'].includes(s.host))
        issues.push({level:recovered?'info':'error',title:T.networkFailed,detail:head+network+' '+(recovered?tail:T.networkFix),key:sessionKey(s),time:run.first,...(recovered?{}:{command:repairCommand(s.host)})});
      else add(recovered?'info':'error',T.requestFailed,head+T.failureDetail(reasons.join(', ')||null,statuses.join(', ')||null)+tail,s,run.first);
      run=null;
    };
    for(const r of s.events||[]) {
      if(r.event==='request_receipt'&&r.upstream_success===false&&r.reason!=='client_disconnected'){
        run??={count:0,first:r.time,last:r.time,reasons:[],statuses:[]};
        run.count++;run.last=r.time;run.reasons.push(r.reason||null);run.statuses.push(r.http_status??null);
        continue;
      }
      if(r.event==='request_receipt'&&r.upstream_success===true)flush(true);
      if(['summary_failed','adapter_error'].includes(r.event)&&r.reason!=='summary_cancelled')
        add('error',r.event==='summary_failed'?T.summaryFailed:T.adapterError,T.failureDetail(r.reason||null,r.http_status),s,r.time);
      if(r.event==='summary_failed'&&r.reason==='summary_cancelled')add('info',...T.cancelled,s,r.time);
      if(r.event==='summary_discarded')add('info',T.discarded[0],T.discarded[1](r.reason||null),s,r.time);
      if(r.event==='summary_skipped')add('info',T.skipped[0],T.skipped[1](r.reason||null),s,r.time);
      if(r.event==='host_measure_unavailable')add('info',...T.unmeasured,s,r.time);
      if(r.event==='network_reroute')add('info',...T.rerouted,s,r.time);
      if(r.event==='network_reroute_failed')add('error',...T.rerouteFailed,s,r.time);
    }
    flush(false);
    const missing=(s.observation?.cycles||[]).filter(c=>c.status==='waiting'&&(c.missed_requests||0)>=UNMATCHED_ALERT).at(-1);
    if(missing)add('unknown',T.unmatched[0],T.unmatched[1](missing.missed_requests,missing.miss_reason||null),s,s.last_seen);
    else if(s.summaries>0&&!s.applications&&(!s.observation||s.observation.cycles.some(c=>c.status==='waiting')))add('unknown',...T.unapplied,s,s.last_seen);
    if(!s.requests)add('unknown',...T.noRequests,s,s.last_seen);
    // A failed request never reports usage; only successful ones count here.
    const unknown=trend(s.events||[],'request_receipt').filter(p=>p.ratio===null&&!p.failed).length;
    if(unknown)add('unknown',T.cacheGap[0],T.cacheGap[1](unknown),s,s.last_seen);
  }
  for(const i of data.installations||[])if(i.paused)add('info',T.paused[0],T.paused[1],null,null);
  // An older runtime still serving earlier sessions is expected after an
  // upgrade; it is worth a note only when no runtime of that host runs the
  // installed build. A runtime whose last event is its stop is not running.
  const runtimes=(data.runtimes||[]).filter(r=>r.last_event!=='runtime_stopped');
  const current=new Set(runtimes.filter(r=>r.matches_disk!==false).map(r=>r.host));
  for(const r of runtimes)if(r.matches_disk===false&&!current.has(r.host))add('info',T.buildDrift[0],T.buildDrift[1](r.host||null,r.build||null,data.disk?.build||null),null,r.time);
  return issues;
}

// A link from another port belongs to another dashboard: never send its capability here.
export function accessToken(value, origin) {
  let token=value.trim();
  if (token.includes('://')) {
    const url=new URL(token);
    if (url.origin!==origin || url.username || url.password) throw new Error('wrong_dashboard');
    token=url.hash.slice(1);
  }
  if (!/^[A-Za-z0-9_-]{32,100}$/.test(token)) throw new Error('invalid_capability');
  return token;
}
export function partitionSessions(sessions) {
  return { attributed:sessions.filter(s=>s.attribution==='host_session'), unattributed:sessions.filter(s=>s.attribution!=='host_session') };
}

// A compaction took effect when a request used it (Claude Code/Codex) or the
// host committed it into session history (Pi/DSH).
export const cycleTookEffect = c => Boolean(c && (c.applied_at || c.committed_at));

// Split milliseconds into a whole number and its unit(s); rounding is done once
// so 59.96 s becomes 1 min and 119.6 s becomes 2 min, never "1 min 60 s".
export function durationParts(ms) {
  if (!Number.isFinite(ms)) return null;
  const tenths = Math.round(ms / 100);
  if (tenths < 100) return {value: tenths / 10, minutes: 0, seconds: tenths / 10};
  const total = Math.round(ms / 1000);
  if (total < 60) return {value: total, minutes: 0, seconds: total};
  return {value: Math.floor(total / 60), minutes: Math.floor(total / 60), seconds: total % 60};
}

// First valid timestamp among candidates, or null.
export function firstTime(...values) {
  for (const value of values) {
    if (value && Number.isFinite(new Date(value).getTime())) return value;
  }
  return null;
}

// What the plugin did for the user. Unknown stays null; wait is unknown if any active session lacks it.
// savedPartial marks a total that omits sessions without a measurement.
export function valueSummary(sessions, hostConversations = []) {
  const obs = sessions.map(s => s.observation || {});
  const cycles = obs.flatMap(o => o.cycles || []);
  const ready = cycles.filter(c => c.ready && Number.isFinite(c.duration_ms));
  const savedKnown = obs.filter(o => Number.isFinite(o.removed_estimate));
  const active = sessions.filter(s => s.requests > 0);
  const waitKnown = active.every(s => Number.isFinite(s.observation?.compression_wait_ms));
  const loose = hostConversations.filter(c => c.unsegmented_requests > 0);
  const usage = [...sessions, ...loose.map(c => c.unsegmented_usage || {})].filter(s => s.usage_samples > 0);
  const summaryUsage = sessions.filter(s => s.summary_usage_samples > 0);
  const sum = (list, f) => list.reduce((a, x) => a + f(x), 0);
  return {
    savedTokens: savedKnown.length ? sum(savedKnown, o => o.removed_estimate) : null,
    savedPartial: savedKnown.length > 0 && savedKnown.length < sessions.filter(s => (s.observation?.cycles || []).some(cycleTookEffect)).length,
    applied: cycles.filter(cycleTookEffect).length,
    generated: cycles.filter(c => c.ready).length,
    averageMs: ready.length ? sum(ready, c => c.duration_ms) / ready.length : null,
    backgroundMs: ready.length ? sum(ready, c => c.duration_ms) : null,
    waitMs: active.length && waitKnown ? sum(active, s => s.observation.compression_wait_ms) : null,
    inputTokens: usage.length ? sum(usage, s => s.input_tokens) : null,
    compactionTokens: summaryUsage.length ? sum(summaryUsage, s => (s.summary_input_tokens || 0) + (s.summary_output_tokens || 0)) : null,
    activeSessions: new Set([...active.filter(s => !isMemoryTask(s)), ...loose.filter(s => !isMemoryTask(s))].map(conversationKey)).size,
  };
}

// Session state = the most recent compaction that tells the user something.
// Cancelled, skipped, superseded and incomplete cycles are neutral and do not override it.
// host_native: the host compacted with its own summarizer after AFU could not.
const DECISIVE = {applied:'compacted', committed:'compacted', host_native:'host_compacted', waiting:'ready', unconfirmed:'compacting', failed:'failed'};
export const SESSION_STATES = ['compacted','host_compacted','ready','compacting','stalled','failed','idle','none'];
// Requests in a row, above the trigger and without a summary, after which a
// session that compacted before is shown as stalled, not as compacted.
export const STALLED_AFTER = 3;
function stalled(s) {
  const points = (s.observation?.request_points || []).filter(p => p.upstream_success !== false && Number.isFinite(p.input_tokens));
  const recent = points.slice(-STALLED_AFTER);
  return recent.length === STALLED_AFTER && Number.isFinite(s.threshold) && s.threshold > 0
    && recent.every(p => !p.applied && p.input_tokens >= s.threshold);
}
export function sessionStatus(s) {
  if (s.host_recorded?.superseded) return 'host_compacted';
  const cycles = s.observation?.cycles || [];
  // Cycles are keyed by artifact id in first-seen order; order by time so a
  // later host-native compaction outranks earlier failed attempts.
  const ordered = [...cycles].sort((a, b) => String(a.started || '').localeCompare(String(b.started || '')));
  const latest = [...ordered].reverse().find(c => DECISIVE[c.status]);
  // The host compacted with its own summarizer, or the latest attempt failed:
  // that is what the user needs to know now.
  if (latest && (latest.status === 'host_native' || latest.status === 'failed')) return DECISIVE[latest.status];
  // When the summary in use first took effect. Its later requests do not
  // move this (each one carries the same summary).
  const firstUses = cycles.map(c => c.applied_at || c.committed_at).filter(Boolean);
  const inUseSince = firstUses.length ? firstUses.reduce((a, b) => (b > a ? b : a)) : null;
  const inUse = inUseSince || s.upstream_applications || s.host_commits
    || ordered.some(c => c.status === 'applied' || c.status === 'committed')
    || (s.observation?.request_points || []).some(p => p.applied && p.upstream_success !== false);
  // Summaries begun after the one in use took effect: the compacted history
  // reached the trigger again, so the session is compacting (then ready)
  // again. One begun before it was overtaken by that use (seen live as
  // compacting, ready, compacting, compacted within two minutes).
  const pending = ordered.filter(c => !inUse || (inUseSince && c.started && c.started > inUseSince));
  if (pending.some(c => c.status === 'waiting')) return 'ready';
  if (pending.some(c => c.status === 'unconfirmed')) return 'compacting';
  if (inUse) return stalled(s) ? 'stalled' : 'compacted';
  return s.requests ? 'idle' : 'none';
}

export function currentContext(s) {
  const points = (s.observation?.request_points || []).filter(p => Number.isFinite(p.input_tokens));
  return points.length ? points.at(-1).input_tokens : null;
}

// One host conversation can reach AFU as several segments: AFU keys a history by
// host session id plus its leading instructions, tools and model, so a host-side
// compaction, a side request (titles) or a sub-agent starts a new segment.
export const conversationId = s => (s.host === 'pi' || s.host === 'dsh') ? s.id : (s.host_session || s.id);
export const conversationKey = s => 'c:' + s.host + ':' + conversationId(s);
const isMemoryTask = s => s.host === 'codex' && s.activity === 'memory_consolidation';
const groupKey = s => isMemoryTask(s) ? 'b:codex:' + conversationId(s) : conversationKey(s);
// Latest context of a segment: provider count first, then the request history, then the host's own estimate.
export function segmentContext(s) {
  if (Number.isFinite(s.latest_input_tokens)) return s.latest_input_tokens;
  const seen = currentContext(s);
  if (Number.isFinite(seen)) return seen;
  return Number.isFinite(s.estimated_input_tokens) ? s.estimated_input_tokens : null;
}
const time = v => { const n = new Date(v).getTime(); return Number.isFinite(n) ? n : 0; };
const hostRecorded = s => (s.host_recorded?.matched || 0) > 0;
const transcriptHost = host => host === 'codex' || host === 'claude';
const newest = (a, b) => time(b.last_seen) > time(a.last_seen) ? b : a;
const RECENT_MS = 15 * 60 * 1000;

// Without the host's own record (older gateway logs, a transcript AFU cannot
// find): the largest recent context among the conversation's own segments.
// A late title request or a small side request is never chosen this way.
function inferredMain(segments) {
  // A child thread (sub-agent, side task) never stands in for the main line.
  let pool = segments.filter(s => !s.derived_thread && !s.host_recorded?.superseded);
  // Claude Code's own compaction continues in a new segment (it opens with
  // the continuation message); segments that ended before it were replaced.
  const resumed = pool.filter(s => s.host_continuation?.time);
  if (resumed.length) {
    const at = Math.min(...resumed.map(s => time(s.host_continuation.time)));
    const live = pool.filter(s => s.host_continuation || time(s.last_request_at ?? s.last_seen) > at);
    if (live.length) pool = live;
  }
  if (!pool.length) return null;
  const last = Math.max(...pool.map(s => time(s.last_seen)));
  const recent = pool.filter(s => time(s.last_seen) >= last - RECENT_MS);
  const sized = recent.filter(s => Number.isFinite(segmentContext(s)));
  if (!sized.length) return recent.reduce(newest);
  return sized.reduce((a, b) => segmentContext(b) > segmentContext(a) ? b : a);
}
// The host's transcript names the main line when it can: the segment that
// made the latest recorded call, else a recorded one. Otherwise inferred.
export function mainSegment(segments) {
  const recorded = segments.filter(s => !s.derived_thread && !s.host_recorded?.superseded && hostRecorded(s));
  const latest = recorded.filter(s => s.host_recorded.latest);
  if (latest.length) return latest.reduce(newest);
  return inferredMain(recorded.length ? recorded : segments);
}
// main: the line the user is on; earlier: replaced or ended before it; side: anything else.
export function segmentRole(s, main) {
  if (s === main) return 'main';
  if (s.derived_thread) return 'side';
  if (s.host_recorded?.superseded) return 'earlier';
  if (main && time(s.last_seen) <= time(main.first_seen ?? main.last_seen)) return 'earlier';
  return 'side';
}
// Progress of the main line toward AFU's trigger. null when either side is unknown.
export function triggerProgress(s) {
  const context = segmentContext(s), threshold = s.threshold;
  if (!Number.isFinite(context) || !Number.isFinite(threshold) || threshold <= 0) return null;
  return {context, threshold, fraction: context / threshold, remaining: Math.max(0, threshold - context)};
}
// Physical segments own the compression records. A host-only receipt can
// contribute conversation usage without creating a segment or selecting one.
export function groupConversations(sessions, hostConversations = []) {
  const groups = new Map();
  function group(key, host, id) {
    if (!groups.has(key)) groups.set(key, {key, host, id, segments:[]});
    return groups.get(key);
  }
  for (const s of sessions) {
    group(groupKey(s), s.host, conversationId(s)).segments.push(s);
  }
  for (const root of hostConversations) {
    const key = groupKey(root);
    if (groups.has(key) || root.unsegmented_requests > 0) group(key, root.host, root.host_session).root = root;
  }
  return [...groups.values()].map(({key, host, id, segments, root}) => {
    const background = key.startsWith('b:');
    const useTranscript = transcriptHost(host) && !background;
    const call = useTranscript ? root?.main : undefined;
    // The segment that made the host's latest recorded call, else the best
    // the records allow (see mainSegment): a conversation always has a main
    // line and a status as long as AFU saw one of its requests.
    const named = call && segments.find(s => !s.derived_thread && s.id === (call.segment ?? call.last_segment));
    const main = !useTranscript ? (segments.length ? segments.reduce(newest) : null) : named || mainSegment(segments);
    const inferred = useTranscript && !!main && !named && !main.host_recorded?.latest;
    segments.sort((a, b) => (b === main) - (a === main) || time(b.last_seen) - time(a.last_seen));
    const observations = segments.map(s => s.observation || {});
    const saved = observations.filter(o => Number.isFinite(o.removed_estimate));
    // The host's own record of the main thread, when its latest call is the
    // main segment's (or no segment is known); else the segment's own points.
    // (A latest call no gateway receipt names is still the main thread's.)
    const ownCall = call && (!main || call.segment == null || call.segment === main.id);
    const parentPoints = (ownCall && call.request_points?.length) ? call.request_points : main?.observation?.request_points || [];
    const context = ownCall && Number.isFinite(call.input_tokens) ? call.input_tokens : main ? segmentContext(main) : null;
    const threshold = call?.threshold ?? main?.threshold;
    const progress = triggerProgress({latest_input_tokens:context, threshold});
    // The main segment's own compaction state. What happened to earlier
    // segments (a host compaction yesterday, an older compacted line) stays in
    // the segment list and the compaction count; it does not describe now.
    const status = main ? sessionStatus(main) : call?.applied === true && call.upstream_success === true ? 'compacted' : (call || root) ? 'idle' : 'none';
    const usage = root?.unsegmented_usage ? [...segments, root.unsegmented_usage] : segments;
    return {
      key, host, id, background, main, inferred, segments, call, parentPoints, status, context, progress, usage,
      mixed: segments.some(s => s.activity === 'mixed'),
      title: root?.title || segments.find(s => s.title)?.title || null,
      requests: segments.reduce((n, s) => n + (s.requests || 0), root?.unsegmented_requests || 0),
      compactions: observations.reduce((n, o) => n + (o.cycles || []).filter(cycleTookEffect).length, 0),
      saved: saved.length ? saved.reduce((n, o) => n + o.removed_estimate, 0) : null,
      last_seen: segments.reduce((v, s) => time(s.last_seen) > time(v) ? s.last_seen : v, root?.last_seen),
    };
  }).sort((a, b) => time(b.last_seen) - time(a.last_seen));
}

// Segment links remain addressable even when the host has not recorded a
// parent call. Opening the conversation itself always follows its main line.
export function resolveSession(groups, id) {
  const [key, segment] = id.split('~');
  for (const c of groups) {
    const chatKey = 'c:' + c.host + ':' + c.id;
    if (segment && (c.key === key || chatKey === key)) {
      const s = c.segments.find(s => sessionKey(s) === segment);
      if (s) return {c, s};
    } else if (!segment) {
      if (c.key === key) return {c, s:c.main, overview:true};
      const s = c.segments.find(s => sessionKey(s) === key);
      if (s) return {c, s};
    }
  }
  const c = !segment && groups.find(c => c.background && 'c:codex:' + c.id === key);
  return c ? {c, s:c.main, overview:true} : {};
}
