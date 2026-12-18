"""Subscription streams may omit repeated output in response.completed."""
import asyncio
import json
import pytest
from aiohttp import ClientSession, web
from afu_context.local_proxy import LocalProxy, Observation, PROMPT
from test_local_proxy import serve
from test_release_readiness import history


def item(text='<summary>Keep BLUEBIRD42.</summary>'):
    return {'type':'message','id':'fixture-output','role':'assistant','status':'completed','content':[{'type':'output_text','text':text}]}


def done(value=None, index=0):
    return {'type':'response.output_item.done','output_index':index,'item':value or item()}


def completed(output=None):
    return {'type':'response.completed','response':{'status':'completed','output':output or [],'usage':{'input_tokens':120,'output_tokens':5}}}


def wire(events):
    return ''.join('data: '+json.dumps(e,ensure_ascii=False)+'\r\n\r\n' for e in events).encode()


@pytest.mark.parametrize('final_output', [None, []])
def test_completed_stream_reassembles_indexed_items_without_duplicate_text(final_output):
    o=Observation('responses',True)
    events=[done(item('第二段'),1),done(item('第一段'),0),done(item('第一段'),0)]
    final=completed()
    if final_output is None:del final['response']['output']
    data=wire(events+[final])
    for start in range(0,len(data),7):o.feed(data[start:start+7])
    assert o.end()
    assert [x['content'][0]['text'] for x in o.result['output']]==['第一段','第二段']
    assert o.tokens==125


@pytest.mark.parametrize('events', [
    [done()],
    [done(),{'type':'response.incomplete'},completed()],
    [done(),{'type':'error'},completed()],
    [done(index=1),completed()],
    [done(),done(item('conflict')),completed()],
    [done(index=-1),completed()],
    [done(index=True),completed()],
    [done({**item(),'status':'incomplete'}),completed()],
    [done(),{'type':'response.output_item.added','output_index':1},completed()],
    [{'type':'response.output_item.added','output_index':0},completed()],
])
def test_partial_or_inconsistent_stream_is_not_success(events):
    o=Observation('responses',True);o.feed(wire(events));assert not o.end()


def test_final_nonempty_output_is_authoritative_and_deltas_alone_not_recovered():
    o=Observation('responses',True)
    o.feed(wire([done(item('older')),completed([item('final')])]))
    assert o.end() and o.result['output'][0]['content'][0]['text']=='final'
    o=Observation('responses',True)
    o.feed(wire([{'type':'response.output_text.delta','delta':'partial'},completed()]))
    assert o.result['output']==[]


def test_done_storage_is_bounded(monkeypatch):
    monkeypatch.setattr('afu_context.local_proxy.LIMIT',200)
    o=Observation('responses',True)
    o.event(done(item('x'*300)))
    assert o.failed and not o.output_items


@pytest.mark.parametrize('tool', [False,True])
async def test_summary_and_receipt_from_done_events_only(tool):
    rows=[]; seen=[]
    async def upstream(req):
        body=await req.json();is_summary=body['input'][-1]['content']==PROMPT
        seen.append((body,is_summary))
        output=item() if is_summary else item('Chat unchanged')
        if tool and is_summary:output={'type':'function_call','call_id':'a','name':'read','arguments':'{}','status':'completed'}
        return web.Response(body=wire([done(output),completed()]),content_type='text/event-stream')
    async with serve(upstream) as base:
        proxy=await LocalProxy(base,'responses',200,log=lambda **r:rows.append(r)).start()
        try:
            async with ClientSession() as c:
                for _ in range(2):
                    async with c.post(proxy.url+'/responses',json={'model':'fixture','input':history()}) as r:
                        assert r.status==200
                        assert await r.read()==wire([done(item('Chat unchanged')),completed()])
                    await asyncio.gather(*list(proxy.jobs.values()))
            assert any(r.get('applied') and r.get('upstream_success') for r in rows)==(not tool)
            assert bool(proxy.artifacts)==(not tool)
            if tool:assert any(r.get('reason')=='incomplete_summary' for r in rows)
        finally:await proxy.close()


def test_main_tool_turn_is_not_classified_as_final_turn():
    o=Observation('responses',True)
    o.feed(wire([done({'type':'function_call','call_id':'a','name':'read','arguments':'{}'}),completed()]))
    assert o.end() and not o.final_turn
