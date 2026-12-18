"""History reset, repeated compaction and complex payload acceptance gates."""
import asyncio
import copy
import pytest
from aiohttp import ClientSession, web
from afu_context.local_proxy import LocalProxy, PROMPT, safe_prefix
from test_local_proxy import serve, response
from test_release_readiness import history

@pytest.mark.parametrize('protocol', ['messages', 'responses'])
async def test_native_reset_while_summary_pending_never_applies_stale_prefix(protocol):
    field = 'messages' if protocol == 'messages' else 'input'
    path = '/v1/messages' if protocol == 'messages' else '/responses'
    release, started = asyncio.Event(), asyncio.Event()
    seen, rows = [], []
    async def upstream(req):
        body = await req.json()
        summary = body[field][-1]['content'] == PROMPT
        if summary:
            started.set()
            await release.wait()
        else:
            seen.append(body[field])
        return web.json_response(response(protocol, summary))
    async with serve(upstream) as base:
        proxy = await LocalProxy(base, protocol, 200, log=lambda **r: rows.append(r)).start()
        try:
            async with ClientSession() as client:
                async def chat(items):
                    # One host session whose history is reset by native compaction.
                    async with client.post(proxy.url+path, json={'model':'fixture',field:items}, headers={'session_id':'one-session'}) as r:
                        assert r.status == 200
                        await r.read()
                await chat(history('OLD'))
                await asyncio.wait_for(started.wait(), 2)
                reset = history('NATIVE_RESET')
                await asyncio.wait_for(chat(reset), 2)
                release.set()
                await asyncio.gather(*list(proxy.jobs.values()))
                await chat(reset)
                assert seen[-1] == reset  # old task completed after native compact
                await asyncio.gather(*list(proxy.jobs.values()))
                await chat(reset)
                assert seen[-1] != reset  # regenerated summary for the new history
                assert any(r.get('applied') and r.get('upstream_success') for r in rows)
        finally:
            release.set()
            await proxy.close()

@pytest.mark.parametrize('protocol', ['messages', 'responses'])
async def test_three_compaction_cycles_and_restart_resume(protocol):
    field = 'messages' if protocol == 'messages' else 'input'
    path = '/v1/messages' if protocol == 'messages' else '/responses'
    rows, seen = [], []
    async def upstream(req):
        body = await req.json()
        summary = body[field][-1]['content'] == PROMPT
        if not summary: seen.append(body[field])
        return web.json_response(response(protocol, summary))
    async with serve(upstream) as base:
        proxy = await LocalProxy(base, protocol, 200, log=lambda **r: rows.append(r)).start()
        items = history()
        async with ClientSession() as client:
            async def chat():
                async with client.post(proxy.url+path,json={'model':'fixture',field:items}) as r:
                    assert r.status == 200
                    await r.read()
                await asyncio.gather(*list(proxy.jobs.values()))
            try:
                for _ in range(4):
                    await chat()
                    items += [{'role':'assistant','content':'Retain constraints. '*60}, {'role':'user','content':'Continue'}]
                assert sum(bool(r.get('applied') and r.get('upstream_success')) for r in rows) == 3
                await proxy.close()
                proxy = await LocalProxy(base, protocol, 200).start()
                await chat()
                assert seen[-1] == items  # resumed client history, no stale process state
                await chat()
                assert seen[-1] != items
            finally:
                await proxy.close()

@pytest.mark.parametrize('protocol', ['messages', 'responses'])
@pytest.mark.parametrize('defect', ['none', 'missing', 'duplicate', 'image'])
async def test_parallel_tools_and_multimodal_passthrough(protocol, defect):
    first = history()[0]
    if protocol == 'messages':
        calls = {'role':'assistant','content':[{'type':'tool_use','id':key,'name':'read','input':{}} for key in ['a','b']]}
        results = {'role':'user','content':[{'type':'tool_result','tool_use_id':key,'content':'result '*100} for key in ['b','a']]}
        items = [first,calls,results,{'role':'assistant','content':'Done'},history()[-1]]
        if defect == 'missing': results['content'].pop()
        if defect == 'duplicate': results['content'].append(copy.deepcopy(results['content'][0]))
        if defect == 'image': first['content'] = [{'type':'image','source':{'type':'base64','media_type':'image/png','data':'fixture'}}]
    else:
        items = [first] + [{'type':'function_call','call_id':key,'name':'read','arguments':'{}'} for key in ['a','b']] + [{'type':'function_call_output','call_id':key,'output':'result '*100} for key in ['b','a']] + [history()[-1]]
        if defect == 'missing': items.pop(-2)
        if defect == 'duplicate': items.insert(-1,copy.deepcopy(items[-2]))
        if defect == 'image': first['content'] = [{'type':'input_image','image_url':'data:image/png;base64,fixture'}]
    # Only the cut is checked: whatever the summarized range holds (a pasted
    # image, a call whose result is missing, a repeated result) was accepted
    # before and is removed as a whole, for both hosts.
    compactable = True
    assert bool(safe_prefix(items,protocol)) == compactable
    field = 'messages' if protocol == 'messages' else 'input'
    path = '/v1/messages' if protocol == 'messages' else '/responses'
    seen = []
    async def upstream(req):
        body = await req.json()
        summary = body[field][-1]['content'] == PROMPT
        if not summary: seen.append(body[field])
        return web.json_response(response(protocol,summary))
    async with serve(upstream) as base:
        proxy = await LocalProxy(base,protocol,200).start()
        try:
            async with ClientSession() as client:
                for _ in range(2):
                    async with client.post(proxy.url+path,json={'model':'fixture',field:items}) as r:
                        assert r.status == 200
                        await r.read()
                    await asyncio.gather(*list(proxy.jobs.values()))
            assert (seen[-1] != items) == compactable
        finally:
            await proxy.close()


@pytest.mark.parametrize('protocol', ['messages', 'responses'])
async def test_unattributed_history_change_never_applies_another_prefix(protocol):
    field = 'messages' if protocol == 'messages' else 'input'
    path = '/v1/messages' if protocol == 'messages' else '/responses'
    seen = []
    async def upstream(req):
        body = await req.json()
        summary = body[field][-1]['content'] == PROMPT
        if not summary:
            seen.append(body[field])
        return web.json_response(response(protocol, summary))
    async with serve(upstream) as base:
        proxy = await LocalProxy(base, protocol, 200).start()
        try:
            async with ClientSession() as client:
                async def chat(items):
                    async with client.post(proxy.url+path, json={'model':'fixture',field:items}) as r:
                        assert r.status == 200
                        await r.read()
                    await asyncio.gather(*list(proxy.jobs.values()))
                old, reset = history('OLD'), history('NATIVE_RESET')
                await chat(old)
                await chat(reset)
                await chat(reset)
                # Whatever is applied must summarize this exact history's own prefix.
                applied = seen[-1]
                assert 'OLD' not in str(applied)
                assert applied[-1] == reset[-1]
        finally:
            await proxy.close()
