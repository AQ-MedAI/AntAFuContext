from afu_context.observability import observe

def row(event,t,**kw):return dict(event=event,time=f'2026-10-29T10:00:{t:02d}+00:00',**kw)
def test_cycles_join_by_artifact_not_timing_and_wait_unknown():
 r=[row('summary_started',1,artifact_id='a'),row('summary_started',2,artifact_id='b'),row('request_receipt',3,upstream_success=True,input_tokens=100),row('summary_ready',5,artifact_id='a',duration_ms=4000),row('request_receipt',7,artifact_id='a',applied=True,upstream_success=True,input_tokens=20,removed_tokens_estimate=80,compression_wait_ms=0),row('summary_failed',8,artifact_id='b',reason='summary_cancelled')]
 o=observe(r);a,b=o['cycles'];assert a['status']=='applied' and b['status']=='cancelled';assert a['wait_to_use_ms']==2000;assert a['concurrent_requests']==1;assert o['compression_wait_ms'] is None;assert o['removed_estimate']==80

def test_missing_start_and_failed_application_do_not_claim_success():
 o=observe([row('summary_ready',1,artifact_id='a'),row('request_receipt',2,artifact_id='a',applied=True,upstream_success=False)])
 assert o['cycles'][0]['status']=='waiting';assert o['cycles'][0]['concurrent_requests'] is None;assert o['removed_estimate'] is None

def test_measured_zero_is_distinct_from_missing():
 assert observe([row('request_receipt',1,compression_wait_ms=0)])['compression_wait_ms']==0
 assert observe([])['compression_wait_ms'] is None


def test_host_commit_is_not_a_model_request_or_a_zero_wait():
    o=observe([row('summary_started',1,artifact_id='a'),row('summary_ready',2,artifact_id='a',duration_ms=1000),row('summary_handoff',3,artifact_id='a'),row('summary_applied',4,artifact_id='a',phase='host_commit'),row('host_compaction_receipt',5,host_compaction_ms=7)])
    c=o['cycles'][0]
    assert c['status']=='committed' and c['applications']==0 and c['host_commits']==1
    assert c['wait_to_commit_ms']==2000 and c['wait_to_use_ms'] is None
    assert c['concurrent_requests'] is None
    assert o['compression_wait_ms'] is None and o['host_compaction_ms']==7
    assert o['removed_estimate'] is None


def test_supersession_and_shutdown_do_not_erase_confirmed_usage():
    for applied in (True,False):
        rows=[row('summary_ready',1,artifact_id='a')]
        if applied: rows.append(row('request_receipt',2,artifact_id='a',applied=True,upstream_success=True))
        rows.append(row('summary_discarded',3,artifact_id='a',reason='superseded'))
        c=observe(rows)['cycles'][0]
        assert c['status']==('applied' if applied else 'superseded')
        assert c['disposition']=='superseded'
    o=observe([row('summary_ready',1,artifact_id='a'),row('summary_discarded',2,artifact_id='a',reason='service_stopped')])
    assert o['cycles'][0]['status']=='unused'


def test_absent_termination_is_never_inferred_as_unused():
    assert observe([row('summary_ready',1,artifact_id='a'),row('runtime_stopped',2)])['cycles'][0]['status']=='waiting'


def test_a_ready_summary_that_missed_a_request_stays_waiting():
    rows = [row('summary_ready', 1, artifact_id='a')]
    rows += [row('summary_skipped', 2 + k, artifact_id='a', reason='anchor_not_found') for k in range(3)]
    c = observe(rows)['cycles'][0]
    assert c['status'] == 'waiting' and c['missed_requests'] == 3 and c['miss_reason'] == 'anchor_not_found'
    # Dropped after the misses: unused, with the reason.
    c = observe(rows + [row('summary_discarded', 9, artifact_id='a', reason='unmatched')])['cycles'][0]
    assert c['status'] == 'unused' and c['reason'] == 'unmatched'
    # Used later after all: applied.
    c = observe(rows + [row('request_receipt', 9, artifact_id='a', applied=True, upstream_success=True)])['cycles'][0]
    assert c['status'] == 'applied'


def test_a_host_side_use_takes_its_context_from_the_next_receipt():
    """Pi records summary_applied (host_request) before the model answers; the
    record should not show 'context down to unknown' when the receipt that
    follows carries the size."""
    from afu_context.observability import observe
    rows = [
        {"event": "summary_started", "artifact_id": "a", "time": "2026-11-11T00:00:00Z"},
        {"event": "summary_ready", "artifact_id": "a", "time": "2026-11-11T00:00:10Z", "duration_ms": 10_000},
        {"event": "summary_applied", "artifact_id": "a", "phase": "host_request", "time": "2026-11-11T00:00:20Z", "removed_tokens_estimate": 900},
        {"event": "request_receipt", "artifact_id": "a", "applied": True, "upstream_success": True, "time": "2026-11-11T00:00:22Z", "input_tokens": 1800},
        {"event": "request_receipt", "artifact_id": "a", "applied": True, "upstream_success": True, "time": "2026-11-11T00:00:30Z", "input_tokens": 9500},
    ]
    cycle = next(c for c in observe(rows)["cycles"] if c["id"] == "a")
    assert cycle["after_tokens"] == 1800
    assert cycle["applied_at"] == "2026-11-11T00:00:20Z"


def test_a_compaction_record_says_how_its_summary_was_made():
    from afu_context.observability import observe
    rows = [
        {"event": "summary_started", "artifact_id": "a", "time": "2026-11-12T00:00:00Z"},
        {"event": "summary_ready", "artifact_id": "a", "time": "2026-11-12T00:00:05Z", "phase": "incremental", "input_tokens": 12_000},
        {"event": "summary_started", "artifact_id": "b", "time": "2026-11-12T00:01:00Z"},
        {"event": "summary_ready", "artifact_id": "b", "time": "2026-11-12T00:01:05Z"},
    ]
    cycles = {c["id"]: c for c in observe(rows)["cycles"]}
    assert cycles["a"]["method"] == "incremental" and cycles["a"]["summary_input_tokens"] == 12_000
    assert "method" not in cycles["b"]  # older logs: nothing is invented
