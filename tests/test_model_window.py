import pytest
from aiohttp import ClientSession, web
from test_local_proxy import serve
from afu_context.model_window import declared_window, ModelWindows


def test_declared_window_is_exact_and_unambiguous():
    assert declared_window({'id':'a','max_input_tokens':1_000_000},'a')==1_000_000
    assert declared_window({'id':'a','max_input_tokens':True},'a') is None
    assert declared_window({'id':'A','max_input_tokens':200000},'a') is None
    assert declared_window({'data':[{'id':'a','context_window':200000},{'id':'a','context_window':100000}]},'a') is None

@pytest.mark.parametrize('protocol',['messages','responses'])
async def test_catalog_switch_cache_failure_and_auth_filter(protocol):
    calls=[]
    async def upstream(req):
        calls.append(req)
        assert req.headers['Authorization']=='Bearer fixture'
        assert 'X-Private' not in req.headers
        if len(calls)>2:return web.Response(status=401)
        rows=[{'id':'a','max_input_tokens':1_000_000},{'id':'b','max_input_tokens':200000}]
        return web.json_response(rows[len(calls)-1] if protocol=='messages' else {'data':rows})
    windows=ModelWindows()
    async with serve(upstream) as remote, ClientSession() as client:
        headers={'Authorization':'Bearer fixture','X-Private':'never forward'}
        for key,model,expected in [('a','a',1_000_000),('a','a',1_000_000),('b','b',200000),('c','missing',None)]:
            assert await windows.resolve(key,model,protocol,remote,headers,client)==expected
    # A full catalog (responses) also declares model b, so it needs no request.
    assert len(calls)==(3 if protocol=='messages' else 2)
    assert windows.records['c']['status']=='manual_window_required'

@pytest.mark.parametrize('protocol',['messages','responses'])
async def test_slow_or_missing_catalog_never_blocks_normal_chat(protocol):
    import asyncio
    from afu_context.local_proxy import LocalProxy
    from test_local_proxy import response
    gate=asyncio.Event();catalog=asyncio.Event();rows=[]
    async def upstream(req):
        if req.method=='GET':
            catalog.set();await gate.wait();return web.json_response({'data':[]})
        return web.json_response(response(protocol))
    async with serve(upstream) as remote:
        proxy=await LocalProxy(remote,protocol,None,log=lambda **r:rows.append(r)).start()
        try:
            field='messages' if protocol=='messages' else 'input'
            endpoint='/v1/messages' if protocol=='messages' else '/responses'
            body={'model':'fixture',field:[{'role':'user','content':'past'},{'role':'assistant','content':'answer'},{'role':'user','content':'now'}]}
            async with ClientSession() as client:
                async with client.post(proxy.url+endpoint,json=body) as r:
                    assert await asyncio.wait_for(r.json(),1)==response(protocol)
                await asyncio.wait_for(catalog.wait(),1)
                gate.set();await asyncio.gather(*proxy.jobs.values())
            assert any(r.get('reason')=='manual_window_required' for r in rows)
            assert not proxy.artifacts
        finally:
            gate.set();await proxy.close()

@pytest.mark.parametrize('platform,large,small', [('win32',500000,120000),('linux',500000,120000),('darwin',500000,120000)])
async def test_window_ratios_and_explicit_override(monkeypatch, platform, large, small):
    monkeypatch.setattr('afu_protocol_adapters.claude.budget.sys.platform', platform)
    from afu_context.local_proxy import LocalProxy
    rows=[];calls=[]
    proxy=LocalProxy('http://127.0.0.1:9','messages',None,log=lambda **r:rows.append(r))
    async def resolve(key,*args):return {'large':1_000_000,'small':200000}[key]
    async def summarize(key,*args):calls.append(key)
    proxy.windows.resolve=resolve;proxy.summarize=summarize
    for key,tokens in [('large',large-1),('large',large),('small',small-1),('small',small)]:
        await proxy.prepare_summary(key,{'model':key},[],{},[],tokens)
    assert calls==['large','small']
    assert rows[0]['context_window']==1_000_000 and rows[0]['threshold']==large
    proxy.explicit_window=1000;proxy.explicit_ratio=.1
    await proxy.prepare_summary('override',{},[],{},[],100)
    assert calls[-1]=='override'


def test_host_catalog_is_observed_and_reused():
    import asyncio
    from afu_context.model_window import ModelWindows

    windows = ModelWindows()
    windows.observe_catalog({"models": [{"slug": "gpt-x", "context_window": 272000}, {"slug": "bad", "context_window": -1}]},
                            "client_version=0.153.4")
    assert windows.observed == {"gpt-x": 272000} and windows.client_version == "0.153.4"

    class NoClient:
        def get(self, *a, **k):
            raise AssertionError("an observed catalog needs no extra request")

    assert asyncio.run(windows.resolve("k", "gpt-x", "responses", "http://u", {}, NoClient())) == 272000


def test_host_catalog_cache_is_used_and_refreshed(tmp_path):
    import asyncio, json, os
    from afu_context.model_window import ModelWindows

    cache = tmp_path / "models_cache.json"
    cache.write_text(json.dumps({"client_version": "0.153.4", "models": [{"slug": "gpt-x", "context_window": 272000}]}))
    windows = ModelWindows(cache)

    class NoClient:
        def get(self, *a, **k):
            raise AssertionError("cached catalog needs no network request")

    assert asyncio.run(windows.resolve("k", "gpt-x", "responses", "http://u", {}, NoClient())) == 272000
    assert windows.client_version == "0.153.4"
    cache.write_text(json.dumps({"models": [{"slug": "gpt-y", "context_window": 500000}]}))
    os.utime(cache, (1, 1))
    assert asyncio.run(windows.resolve("k2", "gpt-y", "responses", "http://u", {}, NoClient())) == 500000


def test_missing_or_broken_host_catalog_is_ignored(tmp_path):
    from afu_context.model_window import ModelWindows

    ModelWindows(tmp_path / "absent.json").load_host_catalog()
    (tmp_path / "bad.json").write_text("{not json")
    windows = ModelWindows(tmp_path / "bad.json")
    windows.load_host_catalog()
    assert windows.observed == {}


def test_gateway_reads_codex_catalog_named_by_late_receipt(tmp_path):
    import asyncio, json
    from afu_context import native_install as n
    from afu_context.local_proxy import LocalProxy

    root = tmp_path / "state"
    root.mkdir()
    proxy = LocalProxy("http://127.0.0.1:9", "responses", None, host_catalog=lambda: n.host_catalog_path(root))
    (tmp_path / "codex").mkdir()
    (tmp_path / "codex/models_cache.json").write_text(json.dumps({"models": [{"slug": "m", "context_window": 272000}]}))
    # The receipt appears only after the gateway is already running.
    n.write(root / "install.json", {"host": "codex", "directory": str(tmp_path / "codex")})

    class NoClient:
        def get(self, *a, **k):
            raise AssertionError("no network")

    assert asyncio.run(proxy.windows.resolve("k", "m", "responses", proxy.upstream, {}, NoClient())) == 272000
