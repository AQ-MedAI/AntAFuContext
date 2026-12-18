import pytest
from afu_context.economics import analyze, cost, validate_prices

R = dict(input=10, cache_read=1, cache_write=12, output=20, baseline_cache_hit=1)
P = dict(unit='credit', sessions={'claude:s': R})
def row(event, **kw):
    return dict(event=event, host='claude', session='s', **kw)
def usage(**kw):
    return dict(input_tokens=1000, output_tokens=100, cache_read_input_tokens=500, cache_creation_input_tokens=100, cache_usage_known=True, **kw)
def events():
    return [row('summary_started'), row('summary_ready', **usage()),row('request_observed'),row('request_receipt', **usage(applied=True, upstream_success=True, removed_tokens_estimate=10000))]

def test_cost_counts_total_input_once():
    assert cost(usage(), R)==pytest.approx((400*10+500+100*12+100*20)/1e6)
    assert cost({'input_tokens':100}, R) is None
    assert cost({**usage(), 'cache_read_input_tokens':1001},R) is None

def test_payback_includes_summary_and_cache_assumption():
    v=analyze(events(),P)['claude:s']
    assert v['observed_cost']==pytest.approx(.0154)
    assert v['baseline_cost']==pytest.approx(.013)
    assert v['estimated_net_savings']==pytest.approx(-.0024)
    assert v['estimated_payback']=='estimated_not_paid_back'
    p={'unit':'credit','sessions':{'claude:s':{**R,'baseline_cache_hit':0}}}
    assert analyze(events(),p)['claude:s']['estimated_payback']=='estimated_paid_back'

@pytest.mark.parametrize('extra',[[row('summary_failed')],[row('summary_started')],[row('request_observed')]])
def test_missing_costs_never_claim_payback(extra):
    v=analyze(events()+extra,P)['claude:s']
    assert v['status']=='incomplete' and v['estimated_net_savings'] is None

def test_missing_prices_truncation_legacy_handoff():
    assert analyze(events())['claude:s']['observed_cost'] is None
    assert analyze(events(),P,truncated=True)['claude:s']['baseline_cost'] is None
    ev=events();del ev[-1]['removed_tokens_estimate']
    assert analyze(ev,P)['claude:s']['baseline_cost'] is None
    ev=[row('summary_started'),row('summary_ready',**usage()),row('summary_handoff')]
    v=analyze(ev,P)['claude:s']
    assert v['ready_without_confirmed_use'] and v['baseline_cost'] is None

@pytest.mark.parametrize('bad',[float('nan'),float('inf'),-1,True])
def test_prices_validation(bad):
    with pytest.raises(ValueError):validate_prices({'unit':'USD','sessions':{'claude:s':{**R,'input':bad}}})

async def test_priced_dashboard_api(tmp_path):
    from aiohttp import ClientSession
    from afu_context.dashboard import start_dashboard
    from afu_context.diagnostics import Journal
    journal=Journal('claude',tmp_path/'logs')
    for e in events():journal(**e)
    runner,url,token=await start_dashboard(tmp_path,prices=P)
    try:
        async with ClientSession() as client:
            response=await client.get(url+'/api/snapshot',headers={'Authorization':'Bearer '+token})
            data=await response.json()
            econ=data['sessions'][0]['economics']
            assert econ['estimated_net_savings']==pytest.approx(-.0024)
            assert data['cost_analysis']=='usage_pricing_and_hypothetical_baseline'
            assert (await client.get(url+'/api/snapshot')).status==403
            for asset in ('/','/?view=session&id=claude:s','/app.js','/style.css','/view-model.mjs','/i18n.mjs','/logo.png'):
                response=await client.get(url+asset)
                assert response.status==200
            icon=await client.get(url+'/favicon.ico')
            assert icon.status==200 and icon.content_type=='image/png'
            page=await (await client.get(url+'/')).text()
            assert '<title>AntAFuContext</title>' in page and 'rel="icon"' in page and 'href="/logo.png"' in page
    finally:
        await runner.cleanup()


def test_pi_request_level_summary_use_counts_as_applied():
    from afu_context.observability import observe
    rows = [
        {"event": "summary_started", "artifact_id": "a", "time": "2026-01-01T00:00:00+00:00"},
        {"event": "summary_ready", "artifact_id": "a", "time": "2026-01-01T00:00:05+00:00", "duration_ms": 5000},
        {"event": "summary_applied", "artifact_id": "a", "phase": "host_request", "removed_tokens_estimate": 900, "time": "2026-01-01T00:00:06+00:00"},
        {"event": "summary_applied", "artifact_id": "a", "phase": "host_request", "removed_tokens_estimate": 900, "time": "2026-01-01T00:00:09+00:00"},
    ]
    o = observe(rows)
    cycle = o["cycles"][0]
    assert cycle["status"] == "applied" and cycle["applications"] == 2
    assert cycle["wait_to_use_ms"] == 1000
    assert o["removed_estimate"] == 1800
