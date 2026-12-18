"""Evidence-only compression cycles over bounded, sanitized events."""
from datetime import datetime


def millis(start, end):
    try:
        return max(0, (datetime.fromisoformat(end)-datetime.fromisoformat(start)).total_seconds()*1000)
    except (ValueError, TypeError):
        return None


# Without a measured ratio, never claim more than this multiple of the
# pre-request estimate as the uncompressed size.
FALLBACK_RATIO = 1.5

# summary_skipped reasons for a ready summary that did not fit one request.
MATCH_REASONS = ('anchor_not_found', 'anchor_in_current_turn', 'low_overlap', 'content_changed',
                 'request_prefix_mismatch')


def calibrate_savings(rows):
    """{request_id: tokens a summary removed}, in the provider's own units.

    The gateway's own estimate of the history it replaced counts characters;
    Codex histories carry encrypted reasoning whose characters cost far fewer
    tokens, so that estimate can be ten times the real request. Each request
    has an estimate before sending (request_observed) and the provider's
    count after (request_receipt). Within a conversation segment, requests
    sent unchanged give the ratio real/estimate; a request that used a
    summary would have cost estimate x ratio, so the summary removed that
    minus what it actually cost.
    """
    estimates = {}
    ratio = {}
    saved = {}
    for r in rows:
        rid = r.get('request_id')
        if r['event'] == 'request_observed' and rid and isinstance(r.get('estimated_input_tokens'), int):
            estimates[rid] = r['estimated_input_tokens']
            continue
        if r['event'] != 'request_receipt' or not r.get('upstream_success'):
            continue
        actual, estimate = r.get('input_tokens'), estimates.get(rid)
        if not isinstance(actual, int) or actual <= 0:
            continue
        key = r.get('session')
        if not r.get('applied'):
            if estimate:
                ratio[key] = actual / estimate
            continue
        if estimate:
            if key in ratio:
                saved[rid] = max(0, round(estimate * ratio[key]) - actual)
            else:
                legacy = r.get('removed_tokens_estimate')
                cap = max(0, round(estimate * FALLBACK_RATIO) - actual)
                saved[rid] = min(legacy, cap) if isinstance(legacy, int) else cap
        elif isinstance(r.get('removed_tokens_estimate'), int):
            saved[rid] = r['removed_tokens_estimate']
    return saved


def observe(rows):
    savings = calibrate_savings(rows)
    rows = [{**r, 'removed_tokens_estimate': savings[r.get('request_id')]}
            if r['event'] == 'request_receipt' and r.get('request_id') in savings else r for r in rows]
    cycles = {}
    requests = []
    host_times = []
    host_uses = []
    for r in rows:
        aid = r.get('artifact_id')
        event = r['event']
        # A restored checkpoint represents an earlier cycle. Do not create a
        # phantom generation when that cycle predates the selected log range.
        if aid and event.startswith('summary_') and event != 'summary_restored':
            c = cycles.setdefault(aid, dict(id=aid, status='unknown', applications=0, host_commits=0))
            if event == 'summary_started':
                c.update(started=r['time'], status='unconfirmed')
            elif event == 'summary_ready':
                c.update(ready=r['time'], duration_ms=r.get('duration_ms'), status='waiting')
                # How the summary was made: whole history, on top of the one in
                # use, or in rounds (too large for one request).
                if r.get('phase') in ('full', 'incremental', 'rounds'):
                    c['method'] = r['phase']
                if isinstance(r.get('input_tokens'), int):
                    c['summary_input_tokens'] = r['input_tokens']
            elif event == 'summary_handoff':
                c['handoff_at'] = r['time']
            elif event == 'summary_applied' and r.get('phase') == 'host_commit':
                c.update(status='committed', host_commits=c['host_commits']+1, committed_at=r['time'])
            elif event == 'summary_applied' and r.get('phase') == 'host_request':
                # Pi: the summary replaced history in a model request, like a gateway receipt.
                if c['status'] != 'committed':
                    c['status'] = 'applied'
                c['applications'] += 1
                if 'applied_at' not in c:
                    c.update(applied_at=r['time'], removed_estimate=r.get('removed_tokens_estimate'))
                host_uses.append(r)
            elif event == 'summary_discarded':
                # Discarding an already-used artifact never erases that success.
                disposition = 'superseded' if r.get('reason') == 'superseded' else 'unused'
                c.update(disposition=disposition, ended=r['time'], reason=r.get('reason'))
                if not c['applications'] and not c['host_commits']:
                    c['status'] = disposition
            elif event == 'summary_skipped' and r.get('reason') in MATCH_REASONS:
                # A ready summary did not fit this request; it stays ready and
                # is tried again (dropped after a few misses: summary_discarded).
                c['missed_requests'] = c.get('missed_requests', 0) + 1
                c['miss_reason'] = r.get('reason')
            elif event in ('summary_failed', 'summary_skipped'):
                status = 'skipped' if event == 'summary_skipped' else 'cancelled' if r.get('reason') == 'summary_cancelled' else 'failed'
                c.update(ended=r['time'], duration_ms=r.get('duration_ms'), status=status, reason=r.get('reason'))
        if event == 'host_native_compaction':
            # The host compacted with its own summarizer: the AFU attempts
            # before it are settled, whatever state they ended in.
            cycles.setdefault('host:' + r['time'], dict(id=None, status='host_native', applications=0, host_commits=0,
                                                       started=r['time'], ended=r['time'], removed_estimate=r.get('removed_tokens_estimate')))
        if event == 'host_compaction_receipt' and 'host_compaction_ms' in r:
            host_times.append(r['host_compaction_ms'])
        if event == 'request_receipt':
            requests.append(r)
            if aid and r.get('applied') and r.get('upstream_success'):
                c = cycles.setdefault(aid, dict(id=aid, status='unknown', applications=0, host_commits=0))
                c.update(status='applied', applications=c['applications']+1)
                if 'applied_at' not in c:
                    c.update(applied_at=r['time'], removed_estimate=r.get('removed_tokens_estimate'))
                # The context the first confirmed use left. A host-side use
                # (Pi's summary_applied, a DSH commit) has no token count of
                # its own; the next receipt carrying the summary does.
                if c.get('after_tokens') is None and r.get('input_tokens') is not None:
                    c['after_tokens'] = r.get('input_tokens')
    for c in cycles.values():
        c['wait_to_use_ms'] = millis(c.get('ready'), c.get('applied_at'))
        c['wait_to_commit_ms'] = millis(c.get('ready'), c.get('committed_at'))
        end = c.get('ready') or c.get('ended')
        c['concurrent_requests'] = sum(r.get('upstream_success') is True and c['started'] <= r['time'] <= end for r in requests) if requests and c.get('started') and end else None
    fields = ('time','input_tokens','applied','upstream_success','artifact_id','removed_tokens_estimate',
              'cache_read_input_tokens','cache_usage_known')
    points = [{k:r[k] for k in fields if k in r} for r in requests]
    if not requests:
        points = host_points(rows)
    # Full summary-call history for the dashboard's cache chart; the event list
    # sent with a session is a bounded suffix and would cut it off.
    summary_points = [{k:r[k] for k in ('time','input_tokens','cache_read_input_tokens','cache_usage_known') if k in r}
                      for r in rows if r['event'] == 'summary_ready']
    waits = [r['compression_wait_ms'] for r in requests if 'compression_wait_ms' in r]
    durations = [c['duration_ms'] for c in cycles.values() if c.get('ready') and c.get('duration_ms') is not None]
    windows = {r['context_window'] for r in rows if r['event'] == 'runtime_heartbeat' and r.get('context_window', 0) > 0}
    return dict(context_window=next(iter(windows)) if len(windows) == 1 else None,
                cycles=list(cycles.values()), request_points=points, summary_points=summary_points,
                compression_wait_ms=sum(waits) if requests and len(waits)==len(requests) else None,
                host_compaction_ms=sum(host_times) if host_times else None,
                mean_duration_ms=sum(durations)/len(durations) if durations else None,
                removed_estimate=removed_total(requests, host_uses))


def host_points(rows):
    """Context per turn for hosts that do not route through the gateway (Pi, DSH).

    Each turn the adapter records the host's own measurement of the context
    (request_observed.estimated_input_tokens). A turn after which a summary
    was used is marked applied, with the summary's id and the tokens it took out.
    """
    points = []
    used = None
    for r in rows:
        if r['event'] == 'summary_applied' and r.get('phase') == 'host_request':
            used = r
        elif r['event'] == 'request_observed' and isinstance(r.get('estimated_input_tokens'), int):
            point = {'time': r['time'], 'input_tokens': r['estimated_input_tokens'], 'upstream_success': True, 'applied': used is not None}
            if used is not None:
                point['artifact_id'] = used.get('artifact_id')
                if isinstance(used.get('removed_tokens_estimate'), int):
                    point['removed_tokens_estimate'] = used['removed_tokens_estimate']
            points.append(point)
            used = None
    return points


def removed_total(requests, host_uses):
    """Tokens taken out of model requests by summaries; None when never measured."""
    used = [r for r in requests if r.get('applied') and r.get('upstream_success') and 'removed_tokens_estimate' in r]
    if not used:
        # Older Pi logs: no per-request receipt, only the summary uses.
        used = [r for r in host_uses if 'removed_tokens_estimate' in r]
    return sum(r['removed_tokens_estimate'] for r in used) if used else None
