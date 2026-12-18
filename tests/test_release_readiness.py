"""Offline release gates: default boundaries, concurrent tenants and fail-open behavior."""
import asyncio
import json

import pytest
from aiohttp import ClientSession, web
from afu_context.local_proxy import LocalProxy, PROMPT
from test_local_proxy import response, serve


def history(marker='A'):
    return [
        {'role': 'user', 'content': ('Keep '+marker+' safely. ')*80},
        {'role': 'assistant', 'content': 'Acknowledged'},
        {'role': 'user', 'content': 'Continue'},
    ]


@pytest.mark.parametrize('window,threshold', [(200000, 120000), (1000000, 500000)])
@pytest.mark.parametrize('protocol', ['messages', 'responses'])
async def test_default_threshold_boundary_and_application(window, threshold, protocol):
    field = 'messages' if protocol == 'messages' else 'input'
    endpoint = '/v1/messages' if protocol == 'messages' else '/responses'
    count = 0
    rows = []
    async def upstream(req):
        nonlocal count
        body = await req.json()
        summary = body[field][-1]['content'] == PROMPT
        result = response(protocol, summary)
        if not summary:
            count += 1
            result['usage'] = {'input_tokens': threshold-1 if count==1 else threshold, 'output_tokens': 0}
        return web.json_response(result)
    async with serve(upstream) as base:
        proxy = await LocalProxy(base, protocol, window, log=lambda **r: rows.append(r)).start()
        try:
            assert proxy.threshold == threshold
            async with ClientSession() as client:
                for turn in range(3):
                    async with client.post(proxy.url+endpoint,json={'model':'fixture',field:history()}) as r:
                        assert r.status == 200
                        await r.read()
                    await asyncio.gather(*proxy.jobs.values())
                    if turn==0: assert not proxy.artifacts
            assert any(r.get('applied') and r.get('upstream_success') for r in rows)
        finally:
            await proxy.close()


@pytest.mark.parametrize('status',[401,429,503])
async def test_summary_errors_preserve_chat_and_do_not_log_secrets(status):
    secret='fixture-sensitive-key'
    rows=[]
    async def upstream(req):
        body=await req.json()
        if body['messages'][-1]['content']==PROMPT:
            return web.json_response({'error':secret},status=status)
        return web.json_response(response('messages'))
    async with serve(upstream) as base:
        proxy=await LocalProxy(base,'messages',200,log=lambda **r:rows.append(r)).start()
        try:
            async with ClientSession() as client:
                for _ in range(2):
                    async with client.post(proxy.url+'/v1/messages',json={'model':'fixture','messages':history(secret)},headers={'x-api-key':secret}) as r:
                        assert r.status==200
                        await r.read()
                    await asyncio.gather(*proxy.jobs.values())
            assert not proxy.artifacts
            assert any(r['event']=='summary_failed' and r['http_status']==status for r in rows)
            assert secret not in json.dumps(rows)
        finally:
            await proxy.close()


async def test_concurrent_clients_have_no_cross_model_or_credential_replacement():
    release=asyncio.Event()
    seen=[]
    async def upstream(req):
        body=await req.json()
        key=req.headers['x-api-key']
        summary=body['messages'][-1]['content']==PROMPT
        if summary:
            await release.wait()
            result=response('messages',True)
            result['content'][0]['text']='<summary>Owned by '+key+'</summary>'
            return web.json_response(result)
        seen.append((key,body))
        return web.json_response(response('messages'))
    async with serve(upstream) as base:
        proxy=await LocalProxy(base,'messages',200).start()
        try:
            async with ClientSession() as client:
                async def chat(key,model):
                    async with client.post(proxy.url+'/v1/messages',json={'model':model,'messages':history()},headers={'x-api-key':key,'x-session-id':'same-session-id'}) as r:
                        await r.read();assert r.status==200
                await asyncio.wait_for(asyncio.gather(chat('client-A','model-A'),chat('client-B','model-B')),2)
                assert len(proxy.jobs)==2
                release.set();await asyncio.gather(*proxy.jobs.values())
                await asyncio.gather(chat('client-A','model-A'),chat('client-B','model-B'))
                for key,body in seen[-2:]:
                    assert 'Owned by '+key in body['messages'][0]['content']
                await chat('client-A','model-B')
                assert seen[-1][1]['messages']==history()
        finally:
            await proxy.close()


async def test_closing_one_gateway_cancels_only_its_own_summary():
    started=asyncio.Event()
    unblock=asyncio.Event()
    async def upstream(req):
        body=await req.json()
        if body['messages'][-1]['content']==PROMPT:
            started.set();await unblock.wait()
        return web.json_response(response('messages'))
    async with serve(upstream) as base:
        a=await LocalProxy(base,'messages',200).start()
        b=await LocalProxy(base,'messages',200000).start()
        try:
            async with ClientSession() as client:
                async with client.post(a.url+'/v1/messages',json={'model':'fixture','messages':history()}) as r:await r.read()
                await asyncio.wait_for(started.wait(),2)
                await asyncio.wait_for(a.close(),2)
                async with client.post(b.url+'/v1/messages',json={'model':'fixture','messages':history()}) as r:
                    assert r.status==200;await r.read()
                assert not a.artifacts
        finally:
            unblock.set();await b.close()
