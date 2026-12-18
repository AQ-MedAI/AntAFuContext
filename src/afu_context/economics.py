"""Local usage pricing and explicitly hypothetical no-compression comparisons."""
from __future__ import annotations

import math

RATES = ('input', 'cache_read', 'cache_write', 'output')


def validate_prices(value):
    """Per-session prices avoid silently mixing models, providers or currencies."""
    if not isinstance(value, dict) or set(value) - {'unit', 'sessions'}:
        raise ValueError('prices must contain unit and sessions')
    if value.get('unit') not in ('USD', 'CNY', 'credit'):
        raise ValueError('unit must be USD, CNY or credit')
    sessions = value.get('sessions')
    if not isinstance(sessions, dict):
        raise ValueError('sessions must be an object')
    for key, rates in sessions.items():
        if not isinstance(key, str) or not isinstance(rates, dict):
            raise ValueError('invalid session prices')
        if set(rates) != set(RATES) | {'baseline_cache_hit'}:
            raise ValueError('four per-million rates and baseline_cache_hit required')
        if any(type(v) not in (int, float) or not math.isfinite(v) or v < 0 or v > 1e12 for v in rates.values()):
            raise ValueError('prices must be finite nonnegative numbers')
        if rates['baseline_cache_hit'] > 1:
            raise ValueError('baseline_cache_hit must be between zero and one')
    return value


def cost(row, rates):
    """input_tokens is normalized total input, including cache tokens."""
    if not row.get('cache_usage_known'):
        return None
    vals = [row.get(k) for k in ('input_tokens', 'output_tokens', 'cache_read_input_tokens')]
    write = row.get('cache_creation_input_tokens', 0)
    if any(type(v) not in (int, float) or not math.isfinite(v) or v < 0 for v in [*vals, write]):
        return None
    inp, out, read = vals
    if read + write > inp:
        return None
    return ((inp-read-write)*rates['input'] + read*rates['cache_read'] + write*rates['cache_write'] + out*rates['output'])/1e6


def analyze(rows, prices=None, *, truncated=False):
    if prices is not None:
        validate_prices(prices)
    groups = {}
    for row in rows:
        if row.get('session'):
            groups.setdefault(row.get('host', 'unknown')+':'+row['session'], []).append(row)
    results = {}
    from .observability import calibrate_savings
    for sid, events in groups.items():
        rates = prices['sessions'].get(sid) if prices else None
        savings = calibrate_savings(events)
        events = [{**r, 'removed_tokens_estimate': savings[r.get('request_id')]}
                  if r['event'] == 'request_receipt' and r.get('request_id') in savings else r for r in events]
        main = [r for r in events if r['event'] == 'request_receipt']
        summaries = [r for r in events if r['event'] == 'summary_ready']
        applications = [r for r in main if r.get('applied') and r.get('upstream_success')]
        missing = sum(cost(r, dict.fromkeys(RATES, 1)) is None for r in main+summaries)
        incomplete = truncated or missing > 0 or any(r['event'] in ('summary_failed', 'summary_skipped', 'adapter_error') for r in events)
        # Started but unfinished summaries and requests may still incur upstream billing.
        incomplete |= sum(r['event']=='summary_started' for r in events) != len(summaries)
        # Gateway hosts announce every request before sending it. Pi and DSH
        # record one observation per turn and a receipt per model call, so
        # only gateway rows are matched one to one.
        if not sid.startswith(('pi:', 'dsh:')):
            incomplete |= sum(r['event']=='request_observed' for r in events) != len(main)
        incomplete |= any(not r.get('upstream_success') for r in main)
        measured_main = sum(c for r in main if (c := cost(r, rates)) is not None) if rates else None
        measured_summary = sum(c for r in summaries if (c := cost(r, rates)) is not None) if rates else None
        result = dict(status='prices_missing' if not rates else 'incomplete' if incomplete else 'priced', unit=prices['unit'] if prices else None,
                      main_cost=measured_main, summary_cost=measured_summary,
                      observed_cost=(measured_main+measured_summary) if rates else None,
                      missing_usage_records=missing, confirmed_applications=len(applications),
                      ready_without_confirmed_use=bool(summaries) and not applications,
                      baseline_cost=None, estimated_net_savings=None, estimated_payback='unknown',
                      baseline_cache_hit=rates['baseline_cache_hit'] if rates else None)
        # No fabricated benefits for host handoff-only records or legacy logs.
        eligible = rates and not incomplete and bool(applications) and all('removed_tokens_estimate' in r for r in applications)
        if eligible:
            baseline = 0
            for r in main:
                if r.get('applied') and r.get('upstream_success'):
                    total = r['input_tokens'] + r['removed_tokens_estimate']
                    hit = rates['baseline_cache_hit']
                    baseline += (total*((1-hit)*rates['input']+hit*rates['cache_read']) + r['output_tokens']*rates['output'])/1e6
                else:
                    baseline += cost(r, rates)
            net = baseline-result['observed_cost']
            result.update(baseline_cost=baseline, estimated_net_savings=net,
                          estimated_payback='estimated_paid_back' if net>=0 else 'estimated_not_paid_back')
        results[sid] = result
    return results
