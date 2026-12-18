import asyncio
import gzip
import json
from contextlib import asynccontextmanager

import pytest
from aiohttp import ClientSession, web
from afu_context.local_proxy import LocalProxy, Observation, reply_tag, safe_prefix, session_tag, PROMPT
from afu_context.local_cli import launch_command


@asynccontextmanager
async def serve(handler):
    app = web.Application()
    app.router.add_route("*", "/{path:.*}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    try:
        yield f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
    finally:
        await runner.cleanup()


def response(protocol, summary=False):
    text = (
        "<analysis>private drafting</analysis><summary>Keep project constraints.</summary>"
        if summary
        else "Hello"
    )
    if protocol == "messages":
        return {
            "type": "message",
            "stop_reason": "end_turn",
            "content": [{"type": "text", "text": text}],
            "usage": {
                "input_tokens": 120,
                "output_tokens": 5,
                "cache_read_input_tokens": 7,
            },
        }
    return {
        "status": "completed",
        "output": [
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": text}],
            }
        ],
        "usage": {
            "input_tokens": 120,
            "output_tokens": 5,
            "input_tokens_details": {"cached_tokens": 70},
        },
    }


@pytest.mark.parametrize("protocol", ["messages", "responses"])
async def test_async_summary_exact_prefix_receipt_and_isolation(protocol):
    seen = []
    release = asyncio.Event()
    started = asyncio.Event()
    rows = []

    async def upstream(req):
        b = await req.json()
        seen.append(b)
        history = b.get("messages", b.get("input"))
        summary = history[-1]["content"] == PROMPT
        if summary:
            started.set()
            await release.wait()
        return web.json_response(response(protocol, summary))

    async with serve(upstream) as url:
        proxy = await LocalProxy(
            url, protocol, 200, log=lambda **r: rows.append(r)
        ).start()
        try:
            field = "messages" if protocol == "messages" else "input"
            endpoint = "/v1/messages" if protocol == "messages" else "/responses"
            history = [
                {"role": "user", "content": "old question"},
                {"role": "assistant", "content": "old answer " * 40},
                {"role": "user", "content": "current"},
            ]
            b = {"model": "fixture", field: history, "stream": False, "tools": [{"name":"fixture", "description":"unchanged"}], ("system" if protocol == "messages" else "instructions"): "stable instructions", "prompt_cache_key":"fixture-key"}
            async with ClientSession() as c:
                # Summary is blocked deliberately; normal response must still finish.
                async with c.post(proxy.url + endpoint, json=b) as r:
                    assert await asyncio.wait_for(r.json(), 2) == response(protocol)
                await asyncio.wait_for(started.wait(), 2)
                release.set()
                await asyncio.gather(*proxy.jobs.values())
                summary_request = next(x for x in seen if x[field][-1]["content"] == PROMPT)
                assert summary_request[field][:-1] == history[:-1]
                for key in ("tools", "system" if protocol == "messages" else "instructions", "prompt_cache_key"):
                    assert summary_request[key] == b[key]
                async with c.post(proxy.url + endpoint, json=b) as r:
                    assert r.status == 200
                    await r.read()
                assert (
                    seen[-1][field][0]["content"]
                    == "[AFU compact summary]\nSummary:\nKeep project constraints."
                )
                assert seen[-1][field][-1] == history[-1]
                assert any(
                    r["event"] == "request_receipt"
                    and r["applied"]
                    and r["upstream_success"]
                    for r in rows
                )
                ready = next(r for r in rows if r['event'] == 'summary_ready')
                receipt = next(r for r in rows if r['event'] == 'request_receipt' and r.get('applied'))
                assert ready['artifact_id'] == receipt['artifact_id']
                assert ready['duration_ms'] >= 0
                assert receipt['compression_wait_ms'] == 0
                assert receipt['request_id']
                altered = {
                    **b,
                    field: [{**history[0], "content": "another branch"}, *history[1:]],
                }
                async with c.post(proxy.url + endpoint, json=altered) as r:
                    await r.read()
                assert seen[-1][field] == altered[field]
        finally:
            release.set()
            await proxy.close()


async def test_compressed_passthrough_keeps_encoding():
    blob = gzip.compress(b"unchanged telemetry bytes")

    async def upstream(req):
        return web.Response(body=blob, headers={"Content-Encoding": "gzip"})

    async with serve(upstream) as url:
        proxy = await LocalProxy(url, "messages", 200).start()
        try:
            async with ClientSession(auto_decompress=False) as c:
                async with c.get(proxy.url + "/telemetry") as r:
                    assert await r.read() == blob
                    assert r.headers["Content-Encoding"] == "gzip"
                async with c.get(
                    proxy.url.replace(proxy.capability, "wrong") + "/telemetry"
                ) as r:
                    assert r.status == 403
        finally:
            await proxy.close()


@pytest.mark.parametrize("protocol", ["messages", "responses"])
async def test_summary_failure_preserves_chat(protocol):
    calls = []

    async def upstream(req):
        b = await req.json()
        h = b.get("messages", b.get("input"))
        calls.append(h)
        if h[-1]["content"] == PROMPT:
            return web.Response(status=429, text="do not log secret")
        return web.json_response(response(protocol))

    async with serve(upstream) as url:
        rows = []
        proxy = await LocalProxy(
            url, protocol, 200, log=lambda **r: rows.append(r)
        ).start()
        try:
            field = "messages" if protocol == "messages" else "input"
            ep = "/v1/messages" if protocol == "messages" else "/responses"
            h = [
                {"role": "user", "content": "one"},
                {"role": "assistant", "content": "two"},
                {"role": "user", "content": "three"},
            ]
            async with ClientSession() as c:
                for _ in range(2):
                    async with c.post(
                        proxy.url + ep, json={"model": "test", field: h}
                    ) as r:
                        assert r.status == 200
                        await r.read()
                    await asyncio.gather(*proxy.jobs.values())
            assert not proxy.artifacts
            assert all(x == h or x[-1]["content"] == PROMPT for x in calls)
            assert "secret" not in json.dumps(rows)
        finally:
            await proxy.close()


def test_sse_requires_complete_response_and_handles_byte_splits():
    events = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 90}}},
        {
            "type": "message_delta",
            "usage": {"output_tokens": 2},
            "delta": {"stop_reason": "end_turn"},
        },
        {"type": "message_stop"},
    ]
    wire = "".join("data: " + json.dumps(x) + "\r\n\r\n" for x in events).encode()
    o = Observation("messages", True)
    for b in wire:
        o.feed(bytes([b]))
    assert o.end() and o.final_turn and o.tokens == 92
    incomplete = Observation("messages", True)
    incomplete.feed(wire[: wire.rfind(b"data:")])
    assert not incomplete.end()
    o.feed(b'data: {"type":"error"}\n\n')
    assert not o.end()
    r = Observation("responses", True)
    r.feed(
        (
            "data: "
            + json.dumps(
                {"type": "response.completed", "response": response("responses")}
            )
            + "\n\n"
        ).encode()
    )
    assert r.end() and r.tokens == 125


def test_codex_delegation_output_without_call_id_is_completed_history():
    delegation = {
        "type": "function_call_output", "id": "fco_1", "name": "send_message_to_thread", "namespace": "codex_app",
        "output": "<codex_delegation>\n  <source_thread_id>t</source_thread_id>\n</codex_delegation>",
        "internal_chat_message_metadata_passthrough": {"turn_id": "x"},
    }
    h = [
        {"role": "user", "content": "first"},
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "ok"}]},
        delegation,
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "noted"}]},
        {"role": "user", "content": "next"},
    ]
    assert safe_prefix(h, "responses") == h[:-1]
    # Inside the summarized range nothing needs a partner: an output whose
    # call is missing, or with an empty call id, is summarized away too.
    orphan = {"type": "function_call_output", "call_id": "missing", "output": "x"}
    assert safe_prefix([*h[:2], orphan, *h[3:]], "responses") == [*h[:2], orphan, h[3]]
    for odd in ({**delegation, "call_id": None}, {**delegation, "call_id": ""}):
        assert safe_prefix([*h[:2], odd, *h[3:]], "responses") == [*h[:2], odd, h[3]]


def test_tool_pair_boundary_and_instruction_protection():
    user = {"role": "user", "content": "next"}
    h = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "a"}]},
        user,
    ]
    # The call's result is not there yet: the call is summarized with the range.
    assert safe_prefix(h, "messages") == h[:-1]
    h.insert(
        2,
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "a", "content": "result"}
            ],
        },
    )
    assert safe_prefix(h, "messages") == h[:-1]
    assert (
        safe_prefix([{"role": "developer", "content": "rules"}, *h], "messages")
        == [{"role": "developer", "content": "rules"}, *h[:-1]]
    )
    # Two items before the only user message: summarizable as a whole.
    mixed = [{"type": "function_call", "call_id": "a"}, {"type": "function_call_output", "call_id": "b"}, user]
    assert safe_prefix(mixed, "responses") == mixed[:-1]
    # But a kept output that answers a call before the cut blocks it.
    assert safe_prefix([{"role": "user", "content": "q"}, {"type": "function_call", "call_id": "a"},
                        user, {"type": "function_call_output", "call_id": "a"}], "responses") == []


def test_launch_overrides_do_not_modify_environment():
    env = {"OPENAI_API_KEY": "fixture"}
    argv, updated = launch_command(
        "codex", "codex", ["exec", "hello"], env, url="http://127.0.0.1:1/cap"
    )
    assert env == {"OPENAI_API_KEY": "fixture"} and updated == env
    assert "fixture" not in " ".join(argv)
    assert argv[-2:] == ["exec", "hello"]


def test_only_cache_annotations_are_ignored_in_anthropic_prefix():
    from afu_context.local_proxy import prefix_digest

    first = [
        {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": "retain",
                    "cache_control": {"type": "ephemeral"},
                }
            ],
        }
    ]
    second = [{"role": "user", "content": [{"type": "text", "text": "retain"}]}]
    assert prefix_digest(first, "messages") == prefix_digest(second, "messages")
    second[0]["content"][0]["text"] = "changed"
    assert prefix_digest(first, "messages") != prefix_digest(second, "messages")


async def test_responses_preserves_leading_developer_message():
    seen = []

    async def upstream(req):
        b = await req.json()
        seen.append(b)
        return web.json_response(
            response("responses", b["input"][-1]["content"] == PROMPT)
        )

    async with serve(upstream) as url:
        proxy = await LocalProxy(url, "responses", 200).start()
        try:
            history = [
                {"role": "developer", "content": "obey project constraints"},
                {"role": "user", "content": "old " * 50},
                {"role": "assistant", "content": "answer"},
                {"role": "user", "content": "next"},
            ]
            async with ClientSession() as c:
                async with c.post(
                    proxy.url + "/responses", json={"model": "test", "input": history}
                ) as r:
                    await r.read()
                await asyncio.gather(*proxy.jobs.values())
                async with c.post(
                    proxy.url + "/responses", json={"model": "test", "input": history}
                ) as r:
                    await r.read()
            assert seen[-1]["input"][0] == history[0]
            assert "[AFU compact summary]" in seen[-1]["input"][1]["content"]
            assert seen[-1]["input"][-1] == history[-1]
        finally:
            await proxy.close()


def test_isolated_stop_marker_is_not_a_successful_response():
    o = Observation("messages", True)
    o.feed(b'data: {"type":"message_stop"}\n\n')
    assert not o.end()


@pytest.mark.parametrize("protocol", ["messages", "responses"])
async def test_summary_follows_selected_model_and_auth_across_switch(
    monkeypatch, protocol
):
    # A separately configured compressor model must not override the host request.
    monkeypatch.setenv("OPENAI_MODEL", "unrelated-summary-model")
    monkeypatch.setenv("ANTHROPIC_MODEL", "unrelated-summary-model")
    seen = []
    field = "messages" if protocol == "messages" else "input"
    endpoint = "/v1/messages" if protocol == "messages" else "/responses"

    async def upstream(req):
        body = await req.json()
        summary = body[field][-1]["content"] == PROMPT
        seen.append((body, req.headers.get("Authorization"), summary))
        return web.json_response(response(protocol, summary))

    async with serve(upstream) as url:
        proxy = await LocalProxy(url, protocol, 200).start()
        try:
            history = [
                {"role": "user", "content": "older constraints " * 30},
                {"role": "assistant", "content": "understood"},
                {"role": "user", "content": "continue"},
            ]
            async with ClientSession() as client:
                for model, credential in [
                    ("model-a", "fixture-a"),
                    ("model-b", "fixture-b"),
                ]:
                    payload = {"model": model, field: history, "temperature": 0.2}
                    async with client.post(
                        proxy.url + endpoint,
                        json=payload,
                        headers={"Authorization": "Bearer " + credential},
                    ) as r:
                        assert r.status == 200
                        await r.read()
                    await asyncio.gather(*proxy.jobs.values())
                    chat, summary = seen[-2:]
                    assert not chat[2] and summary[2]
                    assert chat[0][field] == history  # No cross-model replacement.
                    assert summary[0]["model"] == model
                    assert summary[0]["temperature"] == payload["temperature"]
                    assert summary[1] == "Bearer " + credential
                    async with client.post(
                        proxy.url + endpoint,
                        json=payload,
                        headers={"Authorization": "Bearer " + credential},
                    ) as r:
                        await r.read()
                    assert seen[-1][0][field][0]["content"].startswith(
                        "[AFU compact summary]"
                    )
        finally:
            await proxy.close()


@pytest.mark.parametrize("content_type", ["text/event-stream", "application/octet-stream"])
async def test_responses_summary_requires_complete_sse(content_type):
    summary_calls = []

    async def upstream(req):
        body = await req.json()
        if body["input"][-1]["content"] != PROMPT:
            return web.json_response(response("responses"))
        summary_calls.append(body)
        assert body["stream"] is True and body["store"] is False
        result = response("responses", True)
        event = (
            {"type": "response.completed", "response": result}
            if len(summary_calls) > 1
            else {
                "type": "response.incomplete",
                "response": {**result, "status": "incomplete"},
            }
        )
        return web.Response(
            text="data: " + json.dumps(event) + "\n\n", content_type=content_type
        )

    async with serve(upstream) as url:
        proxy = await LocalProxy(url, "responses", 200).start()
        try:
            history = [
                {"role": "user", "content": "old question" * 50},
                {"role": "assistant", "content": "old answer " * 40 * 50},
                {"role": "user", "content": "new"},
            ]
            async with ClientSession() as client:
                for successful in (False, True):
                    async with client.post(
                        proxy.url + "/responses",
                        json={"model": "same-model", "input": history},
                    ) as r:
                        assert r.status == 200
                        await r.read()
                    await asyncio.gather(*proxy.jobs.values())
                    assert bool(proxy.artifacts) == successful
                    # The same history is retried only after a backoff.
                    assert bool(proxy.failures) != successful
                    proxy.failures.clear()
        finally:
            await proxy.close()


def test_sse_without_content_type_split_prefix_and_completion():
    observer = Observation("responses", False)
    wire = b"event: response.completed\ndata: " + json.dumps(
        {"type": "response.completed", "response": response("responses")}
    ).encode() + b"\n\n"
    for byte in wire:
        observer.feed(bytes([byte]))
    assert observer.end()
    incomplete = Observation("responses", False)
    incomplete.feed(b"event: response.created\ndata: {}\n\n")
    assert not incomplete.end()


@pytest.mark.parametrize('protocol', ['messages', 'responses'])
async def test_inline_envelope_summary_applies_and_failed_refresh_preserves_it(protocol):
    rows, seen = [], []
    summaries = iter([
        '<summary>Retain BLUEBIRD42; return a <summary>...</summary> block.</summary>',
        '<summary>truncated',
    ])
    field = 'messages' if protocol == 'messages' else 'input'
    endpoint = '/v1/messages' if protocol == 'messages' else '/responses'

    async def upstream(req):
        body = await req.json()
        is_summary = body[field][-1]['content'] == PROMPT
        result = response(protocol)
        if is_summary:
            text = next(summaries)
            content = result['content'] if protocol == 'messages' else result['output'][0]['content']
            content[0]['text'] = text
        else:
            seen.append(body)
        if protocol == 'responses':
            return web.Response(body=('event: response.completed\ndata: '+json.dumps(
                {'type': 'response.completed', 'response': result})+'\n\n').encode())
        return web.json_response(result)

    async with serve(upstream) as url:
        proxy = await LocalProxy(url, protocol, 200, log=lambda **r: rows.append(r)).start()
        try:
            history = [
                {'role': 'user', 'content': 'Keep BLUEBIRD42 and project constraints. '*30},
                {'role': 'assistant', 'content': 'OK'},
                {'role': 'user', 'content': 'Continue'},
            ]
            async with ClientSession() as client:
                for turn in range(3):
                    async with client.post(proxy.url+endpoint, json={'model': 'fixture', field: history}) as r:
                        assert r.status == 200
                        await r.read()
                    await asyncio.gather(*proxy.jobs.values())
                    if turn == 0:
                        history += [{'role': 'assistant', 'content': 'OK'}, {'role': 'user', 'content': 'Again'}]
                    elif turn == 1:
                        # Prevent another refresh while checking that the last valid
                        # artifact survives a failed refresh and remains usable.
                        proxy.threshold = 10**9
            assert '[AFU compact summary]' in seen[1][field][0]['content']
            assert '[AFU compact summary]' in seen[2][field][0]['content']
            assert sum(r['event'] == 'summary_ready' for r in rows) == 1
            assert any(r['event'] == 'summary_failed' and r['reason'] == 'invalid_summary_envelope' for r in rows)
            assert sum(r.get('applied', False) and r.get('upstream_success', False) for r in rows) == 2
        finally:
            await proxy.close()


@pytest.mark.parametrize('complete', [True, False])
async def test_eof_disconnect_only_accepts_complete_payload(monkeypatch, complete):
    original_eof = web.StreamResponse.write_eof

    async def close_at_eof(self, *args, **kwargs):
        if type(self) is web.StreamResponse:
            raise ConnectionResetError('client closed after payload')
        return await original_eof(self, *args, **kwargs)

    monkeypatch.setattr(web.StreamResponse, 'write_eof', close_at_eof)
    rows = []

    async def upstream(req):
        result = response('responses')
        if not complete:
            result['status'] = 'incomplete'
        return web.json_response(result)

    async with serve(upstream) as url:
        proxy = await LocalProxy(url, 'responses', 200000, log=lambda **r: rows.append(r)).start()
        try:
            async with ClientSession() as client:
                async with client.post(proxy.url + '/responses', json={
                    'model': 'fixture', 'input': [{'role': 'user', 'content': 'hello'}]
                }) as result:
                    try:
                        await result.read()
                    except Exception:
                        pass  # The intentionally reset transport may be truncated.
            await asyncio.sleep(0.01)
            receipts = [r for r in rows if r['event'] == 'request_receipt']
            assert len(receipts) == 1
            assert receipts[0]['upstream_success'] is complete
        finally:
            await proxy.close()


def test_artifact_limit_refresh_idle_eviction_and_busy_protection():
    from afu_context.local_proxy import Artifact
    proxy = LocalProxy('http://127.0.0.1:1', 'messages', 200)
    from afu_context.local_proxy import ARTIFACT_LIMIT, ARTIFACT_BYTES
    assert (ARTIFACT_LIMIT, ARTIFACT_BYTES) == (1024, 128 * 1024 * 1024)
    proxy.artifacts = {str(i): Artifact(0, [], 'old') for i in range(ARTIFACT_LIMIT)}
    assert proxy.artifact_capacity('0')  # existing namespace can refresh at limit
    assert not proxy.artifact_capacity('new')  # recent sessions remain protected
    proxy.artifacts['0'].last_used = 0
    proxy.jobs['0'] = object()
    assert not proxy.artifact_capacity('new')  # an active summary is never evicted
    del proxy.jobs['0']
    assert proxy.artifact_capacity('new')
    assert '0' in proxy.artifacts  # admission check does not mutate cache
    assert proxy.artifact_capacity('new', 100, evict=True)
    assert '0' not in proxy.artifacts and len(proxy.artifacts) == ARTIFACT_LIMIT - 1


def test_artifact_replacement_does_not_double_count_old_memory():
    from afu_context.local_proxy import Artifact
    proxy = LocalProxy('http://127.0.0.1:1', 'messages', 200)
    from afu_context.local_proxy import ARTIFACT_BYTES
    big = ARTIFACT_BYTES // 2 + 1024 * 1024
    proxy.artifacts['active'] = Artifact(1, [{'content':'x'*big}], 'old')
    assert proxy.artifact_capacity('active', big, evict=True)
    assert 'active' in proxy.artifacts
    assert not proxy.artifact_capacity('new', big, evict=True)


@pytest.mark.parametrize("protocol", ["messages", "responses"])
async def test_mid_history_instructions_preserved_and_changes_invalidate(protocol):
    seen, events = [], []
    field = "messages" if protocol == "messages" else "input"
    endpoint = "/v1/messages" if protocol == "messages" else "/responses"
    pins = [
        {"role": "system", "content": "Never discard this rule", "metadata": {"source": "host"}},
        {"role": "developer", "content": [{"type": "text" if protocol == "messages" else "input_text", "text": "Keep this instruction"}]},
    ]
    history = [{"role": "user", "content": "old " * 500}, pins[0],
               {"role": "assistant", "content": "answer " * 500}, pins[1],
               {"role": "user", "content": "current"}]

    async def upstream(req):
        body = await req.json()
        seen.append(body)
        return web.json_response(response(protocol, body[field][-1]["content"] == PROMPT))

    async with serve(upstream) as url:
        proxy = await LocalProxy(url, protocol, 200, log=lambda **r: events.append(r)).start()
        try:
            async with ClientSession() as client:
                body = {"model": "fixture", field: history}
                async with client.post(proxy.url + endpoint, json=body) as res:
                    await res.read()
                await asyncio.gather(*proxy.jobs.values())
                assert any(e["event"] == "summary_ready" for e in events)
                assert seen[1][field][:-1] == history[:-1]  # Exact cache prefix retained.
                async with client.post(proxy.url + endpoint, json=body) as res:
                    await res.read()
                applied = seen[-1][field]
                assert applied[0]["content"].startswith("[AFU compact summary]")
                # Instructions survive verbatim and in order; the summarized
                # assistant reply is not replayed after them.
                assert [m for m in applied if m.get("role") in ("system", "developer")] == pins
                assert history[2] not in applied and applied[-1] == history[-1]
                if protocol == "messages":
                    # Anthropic: a system message must be followed by an assistant turn.
                    for i, m in enumerate(applied[:-1]):
                        if m.get("role") == "system":
                            assert applied[i + 1]["role"] == "assistant"
                assert any(e.get("applied") and e.get("upstream_success") for e in events)
                changed = [*history]
                changed[1] = {**pins[0], "content": "New rule"}
                async with client.post(proxy.url + endpoint, json={**body, field: changed}) as res:
                    await res.read()
                assert seen[-1][field] == changed
        finally:
            await proxy.close()


async def test_unsafe_history_has_skip_receipt():
    events = []
    async def upstream(req):
        return web.json_response(response("messages"))
    async with serve(upstream) as url:
        proxy = await LocalProxy(url, "messages", 200, log=lambda **r: events.append(r)).start()
        try:
            async with ClientSession() as client:
                async with client.post(proxy.url + "/v1/messages", json={"model": "fixture", "messages": [{"role": "user", "content": "first"}]}) as res:
                    assert res.status == 200
                    await res.read()
            assert any(e.get("reason") == "no_safe_history_prefix" for e in events)
            assert not proxy.jobs
        finally:
            await proxy.close()


async def test_pinned_instruction_bytes_do_not_create_fake_savings():
    events = []
    async def upstream(req):
        return web.json_response(response("messages", True))
    async with serve(upstream) as url:
        proxy = await LocalProxy(url, "messages", 200, log=lambda **r: events.append(r)).start()
        try:
            prefix = [{"role": "user", "content": "hi"},
                      {"role": "system", "content": "pinned instruction " * 1000},
                      {"role": "assistant", "content": "ok"}]
            await proxy.summarize("test", {"model": "fixture"}, prefix, {})
            assert not proxy.artifacts
            assert any(e.get("reason") == "no_gain" for e in events)
        finally:
            await proxy.close()


def test_system_boundary_and_pinned_tool_calls_stay_unmodified():
    history = [{"role": "user", "content": "old"}, {"role": "system", "content": "instruction"}]
    assert safe_prefix([*history, {"role": "user", "content": "now"}], "messages") == []
    # Real Claude Code layout: a tool call directly after a system message. The
    # replacement no longer replays that assistant, so the pair is summarized.
    history += [{"role": "assistant", "content": [{"type": "tool_use", "id": "a"}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "a", "content": "ok"}]},
                {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
                {"role": "user", "content": "now"}]
    assert safe_prefix(history, "messages") == history[:-1]
    # A result kept after the cut whose call is before it blocks that cut.
    split = [*history[:3], {"role": "user", "content": "now"}, history[3]]
    assert safe_prefix(split, "messages") == []


async def _gateway(handler, protocol="messages", rows=None):
    app = web.Application(client_max_size=64 * 1024 * 1024)
    app.router.add_route("*", "/{path:.*}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
    proxy = await LocalProxy(url, protocol, 200, log=(rows.append if rows is not None else None) and (lambda **r: rows.append(r))).start()
    return runner, proxy


async def _settle(proxy):
    for _ in range(100):
        if not proxy.jobs:
            return
        await asyncio.sleep(0.02)


async def test_unattributed_conversations_keep_separate_summaries():
    summaries, rows = [], []

    async def upstream(req):
        history = (await req.json())["messages"]
        summary = history[-1]["content"] == PROMPT
        if summary:
            summaries.append(history[0]["content"][:2])
        return web.json_response(response("messages", summary))

    runner, proxy = await _gateway(upstream, rows=rows)
    try:
        conversations = {
            name: [
                {"role": "user", "content": name + "1" + "x" * 300},
                {"role": "assistant", "content": name + "2" + "y" * 300},
                {"role": "user", "content": name + "3"},
            ]
            for name in ("A", "B")
        }
        async with ClientSession() as client:
            for name in ("A", "B", "A"):
                async with client.post(proxy.url + "/v1/messages", json={"model": "m", "messages": conversations[name]}) as r:
                    await r.read()
                await _settle(proxy)
        assert summaries == ["A1", "B1"]
        receipts = [r for r in rows if r["event"] == "request_receipt"]
        assert receipts[-1]["applied"] is True
    finally:
        await proxy.close()
        await runner.cleanup()


async def test_upstream_rejection_drops_summary_and_falls_back():
    rows, state = [], {"reject": False}

    async def upstream(req):
        history = (await req.json())["messages"]
        if history[-1]["content"] == PROMPT:
            return web.json_response(response("messages", True))
        if state["reject"] and any("[AFU compact summary]" in str(m.get("content")) for m in history):
            return web.json_response({"type": "error"}, status=400)
        return web.json_response(response("messages"))

    runner, proxy = await _gateway(upstream, rows=rows)
    history = [
        {"role": "user", "content": "q" + "x" * 300},
        {"role": "assistant", "content": "a" + "y" * 300},
        {"role": "user", "content": "next"},
    ]
    try:
        async with ClientSession() as client:
            async def send():
                async with client.post(proxy.url + "/v1/messages", json={"model": "m", "messages": history}, headers={"x-claude-code-session-id": "s"}) as r:
                    await r.read()
                    return r.status
            assert await send() == 200
            await _settle(proxy)
            state["reject"] = True
            assert await send() == 400
            assert await send() == 200
        assert any(r["event"] == "summary_discarded" and r.get("reason") == "rejected_by_upstream" for r in rows)
    finally:
        await proxy.close()
        await runner.cleanup()


async def test_truncated_upstream_stream_is_an_error_for_the_client():
    async def upstream(req):
        await req.read()
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(req)
        await resp.write(b'event: message_start\ndata: {"type":"message_start","message":{"usage":{"input_tokens":1}}}\n\n')
        req.transport.close()
        return resp

    runner, proxy = await _gateway(upstream)
    try:
        async with ClientSession() as client:
            with pytest.raises(Exception):
                async with client.post(proxy.url + "/v1/messages", json={"model": "m", "messages": [{"role": "user", "content": "x"}]}) as r:
                    await r.read()
    finally:
        await proxy.close()
        await runner.cleanup()


@pytest.mark.parametrize("header", ["x-claude-code-session-id", "session-id", "session_id", "x-session-id"])
async def test_host_session_headers_are_recognised(header):
    rows = []

    async def upstream(req):
        await req.read()
        return web.json_response(response("messages"))

    runner, proxy = await _gateway(upstream, rows=rows)
    try:
        async with ClientSession() as client:
            async with client.post(proxy.url + "/v1/messages", json={"model": "m", "messages": [{"role": "user", "content": "x"}]}, headers={header: "abc"}) as r:
                await r.read()
        receipt = next(r for r in rows if r["event"] == "request_receipt")
        assert receipt["request_scope"] == "host_session"
        # Each request opens its own upstream connection; its time is recorded.
        assert receipt["transport"] == "http"
        assert receipt["connect_ms"] >= 0 and receipt["first_byte_ms"] >= 0 and receipt["total_ms"] >= receipt["first_byte_ms"]
    finally:
        await proxy.close()
        await runner.cleanup()


def test_replacement_follows_real_claude_code_history_layout():
    from afu_context.local_proxy import compact_replacement
    env = {"role": "system", "content": "# Environment\nYou have been invoked in the following environment"}
    budget = lambda n: {"role": "system", "content": f"<total_tokens>{n} tokens left</total_tokens>"}
    reply = {"role": "assistant", "content": [{"type": "thinking", "thinking": "x", "signature": "s"}, {"type": "text", "text": "long answer " * 200}]}
    prefix = [{"role": "user", "content": "q1"}, env, reply, {"role": "user", "content": "q2"}, budget(900), reply,
              {"role": "user", "content": "q3"}, budget(800), reply]
    out = compact_replacement(prefix, "S")
    assert out[0] == {"role": "user", "content": "[AFU compact summary]\nS"}
    assert [m["content"] for m in out if m["role"] == "system"] == [env["content"], budget(800)["content"]]
    assert reply not in out
    roles = [m["role"] for m in out]
    for i, role in enumerate(roles):
        if role == "system":
            assert roles[i - 1] == "user" and roles[i + 1] == "assistant"
    assert len(json.dumps(out)) < len(json.dumps(prefix)) / 3


async def test_a_claude_receipt_carries_a_tag_of_the_provider_reply_id():
    """Claude Code records the reply id in its transcript; the gateway logs only its tag."""
    from afu_context.diagnostics import clean
    from afu_context.local_proxy import reply_tag
    rows = []
    events = [
        {"type": "message_start", "message": {"id": "msg_01ABC", "type": "message", "role": "assistant", "content": [], "usage": {"input_tokens": 5}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "hi"}},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 1}},
        {"type": "message_stop"},
    ]

    async def upstream(req):
        body = await req.json()
        if body.get("stream"):
            return web.Response(body="".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events),
                                content_type="text/event-stream")
        return web.json_response({**response("messages"), "id": "msg_02DEF"})

    runner, proxy = await _gateway(upstream, rows=rows)
    try:
        async with ClientSession() as client:
            for stream in (True, False):
                async with client.post(proxy.url + "/v1/messages", headers={"x-claude-code-session-id": "s"},
                                       json={"model": "m", "stream": stream, "messages": [{"role": "user", "content": "x"}]}) as r:
                    await r.read()
        receipts = [clean(r) for r in rows if r["event"] == "request_receipt"]
        assert [r.get("reply") for r in receipts] == [reply_tag("msg_01ABC"), reply_tag("msg_02DEF")]
        assert "msg_01ABC" not in json.dumps(receipts)
    finally:
        await proxy.close()
        await runner.cleanup()


async def test_streaming_summary_follows_host_transport_and_thinking_rules():
    seen = []

    def sse(text):
        events = [
            {"type": "message_start", "message": {"id": "m", "type": "message", "role": "assistant", "content": [], "usage": {"input_tokens": 150}}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 2}},
            {"type": "message_stop"},
        ]
        return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)

    async def upstream(req):
        body = await req.json()
        seen.append((dict(req.headers), body))
        summary = body["messages"][-1]["content"] == PROMPT
        return web.Response(text=sse("<summary>S</summary>" if summary else "ok"), content_type="text/event-stream")

    rows = []
    runner, proxy = await _gateway(upstream, rows=rows)
    history = [{"role": "user", "content": "q" + "x" * 400}, {"role": "assistant", "content": "a" + "y" * 400}, {"role": "user", "content": "next"}]
    headers = {"x-claude-code-session-id": "s", "anthropic-beta": "claude-code-20250219,interleaved-thinking-2025-05-14"}
    try:
        async with ClientSession() as client:
            async with client.post(proxy.url + "/v1/messages", json={"model": "m", "stream": True, "messages": history}, headers=headers) as r:
                await r.read()
            await _settle(proxy)
        summary_headers, summary_body = next((h, b) for h, b in seen if b["messages"][-1]["content"] == PROMPT)
        assert summary_body["stream"] is True
        assert "tool_choice" not in summary_body
        assert any(r["event"] == "summary_ready" for r in rows)
    finally:
        await proxy.close()
        await runner.cleanup()


def _bound_upstream(seen, reject_status=None):
    def has_compact(history):
        return any("[AFU compact summary]" in str(m.get("content")) for m in history)

    async def upstream(req):
        body = await req.json()
        history = body["messages"]
        summary = history[-1]["content"] == PROMPT
        seen.append({"summary": summary, "history": history})
        signed = [b for m in history if m["role"] == "assistant" and isinstance(m["content"], list) for b in m["content"] if b.get("type") == "thinking"]
        if any(b["signature"] != ("compact" if has_compact(history) else "original") for b in signed):
            return web.json_response({"type": "error", "error": {"type": "invalid_request_error", "message": "Invalid signature in thinking block"}}, status=400)
        if reject_status and has_compact(history):
            return web.json_response({"type": "error", "error": {"type": "rate_limit_error"}}, status=reject_status)
        reply = response("messages", summary)
        if not summary:
            reply["content"] = [{"type": "thinking", "thinking": "t", "signature": "compact" if has_compact(history) else "original"}, *reply["content"]]
        return web.json_response(reply)
    return upstream


async def test_thinking_signed_under_compacted_history_never_breaks_later_requests():
    seen = []
    runner, proxy = await _gateway(_bound_upstream(seen))
    headers = {"x-claude-code-session-id": "s"}
    history = [{"role": "user", "content": "q" + "x" * 600}, {"role": "assistant", "content": [{"type": "text", "text": "a" * 600}]}, {"role": "user", "content": "two"}]
    try:
        async with ClientSession() as client:
            async def turn():
                async with client.post(proxy.url + "/v1/messages", json={"model": "m", "messages": history}, headers=headers) as r:
                    data = await r.json()
                await _settle(proxy)
                return r.status, data
            statuses = []
            for n in range(4):
                status, data = await turn()
                statuses.append(status)
                history.extend([{"role": "assistant", "content": data["content"]}, {"role": "user", "content": f"next {n}"}])
            assert statuses == [200, 200, 200, 200]
            assert any("[AFU compact summary]" in str(s["history"][0]) for s in seen)
            proxy.artifacts.clear()
            status, _ = await turn()
            assert status == 200
            proxy.enabled = lambda: False
            status, _ = await turn()
            assert status == 200
    finally:
        await proxy.close()
        await runner.cleanup()


async def test_rate_limit_on_compacted_request_keeps_the_summary():
    seen, rows = [], []
    runner, proxy = await _gateway(_bound_upstream(seen, reject_status=429), rows=rows)
    history = [{"role": "user", "content": "q" + "x" * 600}, {"role": "assistant", "content": "a" * 600}, {"role": "user", "content": "two"}]
    try:
        async with ClientSession() as client:
            for expected in (200, 429, 429):
                async with client.post(proxy.url + "/v1/messages", json={"model": "m", "messages": history}, headers={"x-claude-code-session-id": "s"}) as r:
                    await r.read()
                    assert r.status == expected
                await _settle(proxy)
        assert proxy.artifacts
        assert not any(r.get("reason") == "rejected_by_upstream" for r in rows)
    finally:
        await proxy.close()
        await runner.cleanup()


async def test_rewritten_sessions_survive_restart(tmp_path):
    store = tmp_path / "claude-x.rewritten-sessions"
    seen = []
    runner, proxy = await _gateway(_bound_upstream(seen))
    await proxy.close()
    proxy = await LocalProxy(proxy.upstream, "messages", 200, rewritten_store=store).start()
    proxy.mark_strip_thinking("a" * 64)
    await proxy.close()
    restarted = LocalProxy("http://127.0.0.1:1", "messages", 200, rewritten_store=store)
    assert "a" * 64 in restarted.strip_thinking
    store.write_text("not-a-key\n" + "b" * 64 + "\n")
    assert list(LocalProxy("http://127.0.0.1:1", "messages", 200, rewritten_store=store).strip_thinking) == ["b" * 64]
    await runner.cleanup()


def test_generations_merge_rewritten_sessions(tmp_path):
    store = tmp_path / "claude-x.rewritten-sessions"
    a = LocalProxy("http://127.0.0.1:1", "messages", 200, rewritten_store=store)
    b = LocalProxy("http://127.0.0.1:1", "messages", 200, rewritten_store=store)
    a.mark_strip_thinking("a" * 64)
    b.mark_strip_thinking("b" * 64)
    assert sorted(store.read_text().split()) == ["a" * 64, "b" * 64]


def test_live_tool_turn_keeps_thinking_after_rewrite():
    from afu_context.local_proxy import without_thinking
    old = {"role": "assistant", "content": [{"type": "thinking", "thinking": "t", "signature": "old"}, {"type": "text", "text": "a"}]}
    live = {"role": "assistant", "content": [{"type": "thinking", "thinking": "t", "signature": "new"}, {"type": "tool_use", "id": "x", "name": "n", "input": {}}]}
    msgs = [{"role": "user", "content": "q1"}, old, {"role": "user", "content": "q2"}, live,
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "x", "content": "ok"}]}]
    out = without_thinking(msgs)
    assert [b["type"] for b in out[1]["content"]] == ["text"]
    assert out[3] is live


async def test_zstd_request_body_is_decoded_for_compaction():
    try:
        from compression import zstd
    except ImportError:
        from backports import zstd
    seen = []

    async def upstream(req):
        # aiohttp decodes the body; Content-Length is what crossed the wire.
        body = json.loads(await req.read())
        seen.append({"encoding": req.headers.get("Content-Encoding"), "body": body,
                     "wire": int(req.headers.get("Content-Length", 0)), "plain": len(json.dumps(body))})
        history = seen[-1]["body"]["input"]
        return web.json_response(response("responses", history[-1]["content"] == PROMPT))

    async with serve(upstream) as url:
        rows = []
        proxy = await LocalProxy(url, "responses", 200, log=lambda **r: rows.append(r)).start()
        try:
            history = [
                {"role": "user", "content": "old question"},
                {"role": "assistant", "content": "old answer " * 40},
                {"role": "user", "content": "current"},
            ]
            body = json.dumps({"model": "fixture", "input": history, "stream": False}).encode()
            async with ClientSession() as c:
                for _ in range(2):
                    async with c.post(proxy.url + "/responses", data=zstd.compress(body),
                                      headers={"Content-Encoding": "zstd", "Content-Type": "application/json", "session-id": "s"}) as r:
                        assert r.status == 200
                        await r.read()
                    await asyncio.gather(*proxy.jobs.values())
            conversation = [s for s in seen if s["body"]["input"][-1]["content"] != PROMPT]
            assert all(s["encoding"] == "zstd" and s["wire"] < s["plain"] for s in conversation)
            assert all(s["encoding"] is None for s in seen if s not in conversation)
            assert seen[0]["body"]["input"] == history
            assert any(s["body"]["input"][-1]["content"] == PROMPT for s in seen)
            assert seen[-1]["body"]["input"][0]["content"].startswith("[AFU compact summary]")
            assert any(r["event"] == "request_receipt" and r.get("applied") for r in rows)
        finally:
            await proxy.close()


def socket_upstream(frames, summaries, interrupt_at=None, incomplete_at=None, unfinished_at=None):
    """Fake Responses server: WebSocket turns chained by previous_response_id, HTTP summaries."""
    stored = {}

    async def handler(req):
        if req.headers.get("Upgrade", "").lower() != "websocket":
            body = await req.json()
            summaries.append(body)
            return web.json_response(response("responses", body["input"][-1]["content"] == PROMPT))
        ws = web.WebSocketResponse()
        ws.headers["x-codex-turn-state"] = "turn-state-1"
        await ws.prepare(req)
        async for message in ws:
            frame = json.loads(message.data)
            frames.append(frame)
            previous = frame.get("previous_response_id")
            if previous and previous not in stored:
                await ws.send_str(json.dumps({"type": "error", "error": {"code": "previous_response_not_found"}}))
                continue
            history = [*(stored.get(previous) or []), *frame["input"]]
            rid = f"resp_{len(frames)}"
            item = {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": f"answer {len(frames)}"}]}
            stored[rid] = [*history, item]
            if frame.get("generate") is False:
                await ws.send_str(json.dumps({"type": "response.completed", "response": {"id": rid, "status": "completed", "output": []}}))
                stored[rid] = history
                continue
            await ws.send_str(json.dumps({"type": "response.created", "response": {"id": rid}}))
            await ws.send_str(json.dumps({"type": "response.output_item.added", "output_index": 0, "item": {"type": "message"}}))
            if len(frames) == unfinished_at:
                # Cut short while its only item was still being written: the
                # host keeps no item of it and continues from it.
                stored[rid] = history
                await ws.send_str(json.dumps({"type": "response.incomplete", "response": {
                    "id": rid, "status": "incomplete", "previous_response_id": previous, "output": [],
                    "incomplete_details": {"reason": "interrupted"}, "usage": {"input_tokens": 130}}}))
                continue
            if len(frames) == interrupt_at:
                stored[rid] = history
                await ws.send_json({"type": "response.output_item.interrupted", "output_index": 0})
                await ws.send_json({"type": "response.completed", "response": {
                    "id": rid, "status": "completed", "output": [], "usage": {"input_tokens": 321}}})
                continue
            await ws.send_str(json.dumps({"type": "response.output_item.done", "output_index": 0, "item": item}))
            if len(frames) == incomplete_at:
                # Stored and continued by the host like a completed reply.
                await ws.send_str(json.dumps({"type": "response.incomplete", "response": {
                    "id": rid, "status": "incomplete", "previous_response_id": previous, "output": [],
                    "incomplete_details": {"reason": "max_output_tokens"}, "usage": {"input_tokens": 130}}}))
                continue
            await ws.send_str(json.dumps({"type": "response.completed", "response": {
                "id": rid, "status": "completed", "output": [],
                "usage": {"input_tokens": 120, "output_tokens": 5, "input_tokens_details": {"cached_tokens": 70}}}}))
        return ws
    return handler


async def test_websocket_turns_are_relayed_and_summarized():
    frames, summaries, rows = [], [], []
    async with serve(socket_upstream(frames, summaries)) as url:
        proxy = await LocalProxy(url, "responses", 200, log=lambda **r: rows.append(r)).start()
        try:
            base = {"model": "fixture", "instructions": "stable", "tools": [], "store": False, "stream": True}
            async with ClientSession() as c:
                async with c.ws_connect(proxy.url + "/responses", headers={"session-id": "s",
                                        "OpenAI-Beta": "responses_websockets=2026-02-06"}) as ws:
                    assert ws._response.headers.get("x-codex-turn-state") == "turn-state-1"

                    async def turn(items, previous=None, **extra):
                        await ws.send_str(json.dumps({"type": "response.create", **base, "input": items,
                                                      **({"previous_response_id": previous} if previous else {}), **extra}))
                        while True:
                            event = json.loads((await ws.receive(timeout=5)).data)
                            if event["type"] in ("response.completed", "error"):
                                return event

                    first = [{"role": "user", "content": "old question"}]
                    warm = await turn(first, generate=False)
                    done = await turn([], warm["response"]["id"])
                    assert frames[-1]["previous_response_id"] == warm["response"]["id"]
                    done = await turn([{"role": "user", "content": "second " * 40}], done["response"]["id"])
                    await asyncio.gather(*proxy.jobs.values())
                    assert summaries and summaries[-1]["input"][-1]["content"] == PROMPT
                    assert "previous_response_id" not in summaries[-1] and "generate" not in summaries[-1]
                    assert summaries[-1]["input"][0] == first[0]

                    done = await turn([{"role": "user", "content": "third"}], done["response"]["id"])
                    applied = frames[-1]
                    assert "previous_response_id" not in applied
                    assert applied["input"][0]["content"].startswith("[AFU compact summary]")
                    assert applied["input"][-1] == {"role": "user", "content": "third"}
                    assert done["type"] == "response.completed"

                    await turn([{"role": "user", "content": "fourth"}], done["response"]["id"])
                    assert frames[-1]["previous_response_id"] == done["response"]["id"]
                    assert frames[-1]["input"] == [{"role": "user", "content": "fourth"}]
            receipts = [r for r in rows if r["event"] == "request_receipt"]
            assert [r["applied"] for r in receipts] == [False, False, True, True]
            assert all(r["upstream_success"] for r in receipts)
            assert receipts[0]["input_tokens"] == 120 and receipts[0]["cache_read_input_tokens"] == 70
            # One upstream connection: its opening time comes with the first turn only.
            assert all(r["transport"] == "websocket" and r["first_byte_ms"] >= 0 for r in receipts)
            assert receipts[0]["connect_ms"] >= 0 and not any("connect_ms" in r for r in receipts[1:])
        finally:
            await proxy.close()


async def test_a_reply_cut_short_keeps_the_summary_and_the_socket_observed():
    """Measured on Codex (2026-11-12): a reply with the summary applied ended as
    response.incomplete. The event carries "previous_response_id" (null), which
    the rejection check matched, so a working summary was discarded; and the
    incomplete reply was not kept as the chain anchor, so every later turn
    (continued from it) was relayed unobserved for 58 minutes and nothing was
    summarized while the conversation grew past the trigger."""
    frames, summaries, rows = [], [], []
    async with serve(socket_upstream(frames, summaries, incomplete_at=4)) as url:
        proxy = await LocalProxy(url, "responses", 200, log=lambda **r: rows.append(r)).start()
        try:
            base = {"model": "fixture", "instructions": "stable", "tools": [], "store": False, "stream": True}
            async with ClientSession() as c:
                async with c.ws_connect(proxy.url + "/responses", headers={"session-id": "s",
                                        "OpenAI-Beta": "responses_websockets=2026-02-06"}) as ws:
                    async def turn(items, previous=None, **extra):
                        await ws.send_str(json.dumps({"type": "response.create", **base, "input": items,
                                                      **({"previous_response_id": previous} if previous else {}), **extra}))
                        while True:
                            event = json.loads((await ws.receive(timeout=5)).data)
                            if event["type"] in ("response.completed", "response.incomplete", "error"):
                                return event

                    warm = await turn([{"role": "user", "content": "old question"}], generate=False)
                    done = await turn([], warm["response"]["id"])
                    done = await turn([{"role": "user", "content": "second " * 40}], done["response"]["id"])
                    await asyncio.gather(*proxy.jobs.values())
                    # Frame 4 carries the summary and is cut short.
                    cut = await turn([{"role": "user", "content": "third"}], done["response"]["id"])
                    assert cut["type"] == "response.incomplete"
                    assert frames[-1]["input"][0]["content"].startswith("[AFU compact summary]")
                    # The host continues from the cut-short reply: still observed, summary still used.
                    await turn([{"role": "user", "content": "fourth"}], cut["response"]["id"])
                    assert frames[-1]["previous_response_id"] == cut["response"]["id"]
            assert not any(r["event"] == "summary_discarded" for r in rows)
            assert not any(r["event"] == "request_shape" and r.get("phase") == "bypass" for r in rows)
            receipts = [r for r in rows if r["event"] == "request_receipt"]
            assert [(r["applied"], r["upstream_success"], r.get("reason")) for r in receipts] == [
                (False, True, None), (False, True, None), (True, False, "incomplete"), (True, True, None)]
            assert all(r.get("session") for r in receipts)
        finally:
            await proxy.close()


async def test_a_reply_cut_short_mid_item_keeps_the_socket_observed():
    """Measured on Codex Desktop (2026-11-12, 0.1.29): the user sent a second
    message while a reply with the summary applied had only started an item;
    the reply ended response.incomplete with that item unfinished. The
    unfinished item made the reply unreadable, the chain was dropped, and
    every later turn (continued from it) was relayed unobserved: the context
    went from 158K past the 163K trigger to 191K and nothing was summarized.
    The finished items are the reply; the unfinished one is dropped, as Codex
    drops it from its own history."""
    frames, summaries, rows = [], [], []
    async with serve(socket_upstream(frames, summaries, unfinished_at=4)) as url:
        proxy = await LocalProxy(url, "responses", 200, log=lambda **r: rows.append(r)).start()
        try:
            base = {"model": "fixture", "instructions": "stable", "tools": [], "store": False, "stream": True}
            async with ClientSession() as c:
                async with c.ws_connect(proxy.url + "/responses", headers={"session-id": "s",
                                        "OpenAI-Beta": "responses_websockets=2026-02-06"}) as ws:
                    async def turn(items, previous=None, **extra):
                        await ws.send_str(json.dumps({"type": "response.create", **base, "input": items,
                                                      **({"previous_response_id": previous} if previous else {}), **extra}))
                        while True:
                            event = json.loads((await ws.receive(timeout=5)).data)
                            if event["type"] in ("response.completed", "response.incomplete", "error"):
                                return event

                    warm = await turn([{"role": "user", "content": "old question"}], generate=False)
                    done = await turn([], warm["response"]["id"])
                    done = await turn([{"role": "user", "content": "second " * 40}], done["response"]["id"])
                    await asyncio.gather(*proxy.jobs.values())
                    cut = await turn([{"role": "user", "content": "third"}], done["response"]["id"])
                    assert cut["type"] == "response.incomplete"
                    assert frames[-1]["input"][0]["content"].startswith("[AFU compact summary]")
                    later = await turn([{"role": "user", "content": "fourth " * 40}], cut["response"]["id"])
                    assert frames[-1]["previous_response_id"] == cut["response"]["id"]
                    await asyncio.gather(*proxy.jobs.values())
                    started = len(summaries)
                    await turn([{"role": "user", "content": "fifth"}], later["response"]["id"])
            assert not any(r["event"] == "request_shape" and r.get("phase") == "bypass" for r in rows)
            receipts = [r for r in rows if r["event"] == "request_receipt"]
            assert [(r["applied"], r["upstream_success"], r.get("reason")) for r in receipts] == [
                (False, True, None), (False, True, None), (True, False, "incomplete"), (True, True, None), (True, True, None)]
            # Turns after the cut are still planned: the conversation keeps being summarized.
            assert started >= 2 and summaries[-1]["input"][-1]["content"] == PROMPT
        finally:
            await proxy.close()


def test_only_the_error_itself_marks_a_request_as_refused():
    from afu_context.local_proxy import Observation
    def seen(event):
        o = Observation("responses", True)
        o.event(event)
        return o.rejected_request()
    # Every Responses object names previous_response_id; that is not a refusal.
    assert not seen({"type": "response.incomplete", "response": {"id": "r", "previous_response_id": None,
                     "incomplete_details": {"reason": "max_output_tokens"}}})
    assert not seen({"type": "response.failed", "response": {"id": "r", "previous_response_id": "p",
                     "error": {"code": "server_error", "message": "try again"}}})
    assert seen({"type": "error", "error": {"code": "previous_response_not_found"}})
    assert seen({"type": "error", "error": {"type": "invalid_request_error", "message": "bad input"}})
    assert seen({"type": "response.failed", "response": {"error": {"code": "invalid_request_error"}}})


async def test_websocket_unknown_chain_and_garbage_are_relayed_unchanged():
    frames, summaries, rows = [], [], []
    async with serve(socket_upstream(frames, summaries)) as url:
        proxy = await LocalProxy(url, "responses", 200, log=lambda **r: rows.append(r)).start()
        try:
            async with ClientSession() as c:
                async with c.ws_connect(proxy.url + "/responses") as ws:
                    for extra in ({"generate": False}, {}):
                        await ws.send_json({"type": "response.create", "model": "m", "input": [],
                                            "previous_response_id": "resp_elsewhere", **extra})
                        assert (await ws.receive_json(timeout=5))["type"] == "error"
                        assert frames[-1]["previous_response_id"] == "resp_elsewhere"
            assert len([r for r in rows if r["event"] == "request_receipt"]) == 1
        finally:
            await proxy.close()


async def test_late_websocket_terminals_leave_the_newer_confirmed_anchor():
    from afu_context.local_proxy import SocketState

    rows = []
    proxy = LocalProxy("http://127.0.0.1:9", "responses", 200, log=lambda **row: rows.append(row))
    headers = {"session-id": "main", "thread-id": "main"}
    state = SocketState(headers, "host_session", headers)
    for label in ("old", "new"):
        await proxy.socket_request(state, json.dumps({"type": "response.create", "model": "m",
                                                      "input": [{"role": "user", "content": label}]}))
        await proxy.socket_event(state, json.dumps({"type": "response.created", "response": {"id": label}}))
    def terminal(label):
        return json.dumps({"type": "response.completed", "response": {"id": label, "status": "completed", "output": []}})
    await proxy.socket_event(state, terminal("new"))
    await proxy.socket_event(state, terminal("old"))
    await proxy.socket_request(state, json.dumps({"type": "response.create", "previous_response_id": "new", "input": []}))
    await proxy.socket_event(state, terminal("old"))  # A duplicate cannot close the latest request.
    assert len(state.pending) == 1 and state.pending[0].full == [{"role": "user", "content": "new"}]
    await proxy.socket_event(state, terminal("continued"))
    receipts = [row for row in rows if row["event"] == "request_receipt"]
    assert [row["reply"] for row in receipts] == [reply_tag(label) for label in ("new", "old", "continued")]
    assert all(row["upstream_success"] for row in receipts)


async def test_websocket_interruption_recovers_only_the_confirmed_history():
    frames, summaries, rows = [], [], []
    async with serve(socket_upstream(frames, summaries, interrupt_at=2)) as url:
        proxy = await LocalProxy(url, "responses", 200, log=lambda **row: rows.append(row)).start()
        try:
            async with ClientSession() as c:
                async def send(ws, items, previous=None):
                    frame = {"type": "response.create", "model": "m", "input": items}
                    if previous:
                        frame["previous_response_id"] = previous
                    await ws.send_json(frame)
                    while True:
                        event = await ws.receive_json(timeout=5)
                        if event["type"] == "response.completed":
                            return event["response"]["id"]

                endpoint = proxy.url + "/responses"
                headers = {"session-id": "main", "thread-id": "main"}
                old = {"role": "user", "content": "old question " * 100}
                interrupted = {"role": "user", "content": "interrupted request"}
                correction = {"role": "user", "content": "user correction"}
                async with c.ws_connect(endpoint, headers=headers) as ws:
                    anchor = await send(ws, [old])
                    partial = await send(ws, [interrupted], anchor)
                    assert not summaries
                    # The server can continue its partial reply. AFU cannot
                    # reconstruct that history and must leave this delta intact.
                    await send(ws, [correction], partial)
                    assert frames[-1]["previous_response_id"] == partial and frames[-1]["input"] == [correction]
                    assert not summaries
                    # Codex explicitly branches from its last completed reply and
                    # includes the interrupted prompt and new instruction itself.
                    resumed = await send(ws, [interrupted, correction], anchor)
                    assert frames[-1]["previous_response_id"] == anchor
                    await asyncio.gather(*proxy.jobs.values())
                    assert summaries and summaries[-1]["input"][0] == old
                    applied = await send(ws, [{"role": "user", "content": "next"}], resumed)
                    assert "previous_response_id" not in frames[-1]
                    assert frames[-1]["input"][0]["content"].startswith("[AFU compact summary]")
                    assert interrupted in frames[-1]["input"] and correction in frames[-1]["input"]
                    # The host's native compact begins a new full history.
                    compact = [{"type": "compaction", "id": "cmp", "encrypted_content": "opaque"}, correction]
                    fresh = await send(ws, compact)
                    assert frames[-1]["input"] == compact
                    await send(ws, [correction], applied)
                    assert frames[-1]["previous_response_id"] == applied
                # A reconnect and a side thread may both have a server-held id;
                # neither can borrow the prior socket's trusted chain or summary.
                for thread in ("main", "side"):
                    async with c.ws_connect(endpoint, headers={**headers, "thread-id": thread}) as ws:
                        await send(ws, [correction], fresh)
                        assert frames[-1]["input"] == [correction] and frames[-1]["previous_response_id"] == fresh
                async with c.ws_connect(endpoint, headers={**headers, "x-openai-subagent": "memory_consolidation"}) as ws:
                    await send(ws, [old, correction])
                    assert frames[-1]["input"] == [old, correction]
            receipts = [r for r in rows if r["event"] == "request_receipt"]
            assert [bool(r.get("session")) for r in receipts] == [True, True, False, True, True, True, False, False, False, False]
            assert [r["upstream_success"] for r in receipts] == [True, False] + [True] * 8
            assert receipts[1]["input_tokens"] == 321 and "reply" not in receipts[1]
            assert receipts[4]["applied"] and receipts[4]["reply"] == reply_tag(applied)
            assert all(r["host_session"] == session_tag("main") for r in receipts)
            assert all(r["thread_header"] == "same" for r in receipts[:-2])
            assert receipts[-2]["thread_header"] == "different" and receipts[-2]["phase"] == "derived_thread"
            assert receipts[-1]["thread_header"] == "same" and receipts[-1]["phase"] == "derived_thread"
            assert receipts[-1]["subagent"] == "memory_consolidation"
            for i in (2, 6, 7, 8, 9):
                receipt = receipts[i]
                assert receipt["input_tokens"] == 120 and receipt["cache_read_input_tokens"] == 70
                assert receipt["reply"] == reply_tag("resp_" + str(i + 1)) and not receipt["applied"]
            assert len({r["request_id"] for r in receipts}) == len(receipts)
            assert any(r["event"] == "host_native_compaction" for r in rows)
        finally:
            await proxy.close()


async def test_websocket_upgrade_falls_back_with_426_when_upstream_refuses():
    async def upstream(req):
        return web.Response(status=404)

    async with serve(upstream) as url:
        proxy = await LocalProxy(url, "responses", 200).start()
        try:
            async with ClientSession() as c:
                async with c.get(proxy.url + "/responses", headers={"Connection": "Upgrade", "Upgrade": "websocket",
                                                                    "Sec-WebSocket-Version": "13", "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ=="}) as r:
                    assert r.status == 426
        finally:
            await proxy.close()


async def test_websocket_upgrade_is_refused_with_426_for_messages():
    async def upstream(req):
        raise AssertionError("WebSocket upgrades must not reach the upstream")

    async with serve(upstream) as url:
        proxy = await LocalProxy(url, "messages", 200).start()
        try:
            async with ClientSession() as c:
                async with c.get(proxy.url + "/v1/messages", headers={"Connection": "Upgrade", "Upgrade": "websocket",
                                                                      "Sec-WebSocket-Version": "13", "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ=="}) as r:
                    assert r.status == 426
        finally:
            await proxy.close()


def test_summary_timeout_is_ten_minutes_everywhere():
    import inspect
    from afu_context_compact.timeouts import SUMMARY_TIMEOUT_SECONDS
    from afu_context import local_proxy, compact, bundle
    from afu_context_compact import compression

    assert SUMMARY_TIMEOUT_SECONDS == 600
    assert "SUMMARY_TIMEOUT_SECONDS" in inspect.getsource(local_proxy.LocalProxy._summary_request)
    assert inspect.signature(compact.build_default_plugin).parameters["compression_time_seconds"].default == 600
    assert inspect.signature(bundle.build_default_registry).parameters["compression_time_seconds"].default == 600
    assert inspect.signature(compression.IncrementalSummaryStrategy.__init__).parameters["compression_time_seconds"].default == 600


async def test_summary_starts_in_the_middle_of_a_codex_tool_loop():
    """A long agentic turn must not wait for its end: Codex compacts itself first."""
    seen, rows = [], []

    async def upstream(req):
        body = await req.json()
        seen.append(body)
        if body["input"][-1].get("content") == PROMPT:
            return web.json_response(response("responses", True))
        # Every chat reply calls a tool: the turn never ends in this test.
        return web.json_response({"status": "completed", "output": [{"type": "custom_tool_call", "call_id": f"c{len(seen)}", "name": "exec", "input": "ls"}], "usage": {"input_tokens": 500}})

    runner, proxy = await _gateway(upstream, "responses", rows)
    history = [
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "old " * 200}]},
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "done " * 200}]},
        {"type": "configuration_update", "reasoning": {"effort": "medium"}},
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "now run the tools"}]},
    ]
    try:
        async with ClientSession() as client:
            async def send():
                async with client.post(proxy.url + "/responses", json={"model": "m", "input": history}, headers={"session_id": "s"}) as r:
                    data = await r.json()
                await _settle(proxy)
                return data
            data = await send()
            assert proxy.artifacts, "summary prepared although the reply called a tool"
            # The tool loop continues; the next request already carries the summary.
            history.extend([*data["output"], {"type": "custom_tool_call_output", "call_id": data["output"][0]["call_id"], "output": "x"}])
            await send()
            chat = [b for b in seen if b["input"][-1].get("content") != PROMPT][-1]["input"]
            assert chat[0]["content"].startswith("[AFU compact summary]")
            # The setting change is kept verbatim, not summarized away.
            assert {"type": "configuration_update", "reasoning": {"effort": "medium"}} in chat
            assert chat[-2:] == history[-2:]
            assert sum(1 for b in seen if b["input"][-1].get("content") == PROMPT) == 1
    finally:
        await proxy.close()
        await runner.cleanup()


async def test_messages_summary_applies_only_from_the_first_request_of_a_turn():
    """Anthropic signs thinking in the current tool loop: never switch mid-turn."""
    seen = []

    async def upstream(req):
        body = await req.json()
        history = body["messages"]
        if history[-1]["content"] == PROMPT:
            return web.json_response(response("messages", True))
        seen.append(history)  # chat requests only
        return web.json_response({"type": "message", "role": "assistant", "content": [{"type": "tool_use", "id": f"t{len(seen)}", "name": "n", "input": {}}], "stop_reason": "tool_use", "usage": {"input_tokens": 500, "output_tokens": 1}})

    runner, proxy = await _gateway(upstream)
    history = [{"role": "user", "content": "q" + "x" * 900}, {"role": "assistant", "content": [{"type": "text", "text": "a" * 900}]}, {"role": "user", "content": "work"}]
    headers = {"x-claude-code-session-id": "s"}
    try:
        async with ClientSession() as client:
            async def send():
                async with client.post(proxy.url + "/v1/messages", json={"model": "m", "messages": history}, headers=headers) as r:
                    data = await r.json()
                await _settle(proxy)
                return data
            data = await send()
            assert proxy.artifacts, "summary prepared in the middle of the tool loop"
            # Same turn, next tool step: sent unchanged.
            history.extend([{"role": "assistant", "content": data["content"]}, {"role": "user", "content": [{"type": "tool_result", "tool_use_id": data["content"][0]["id"], "content": "ok"}]}])
            await send()
            assert not str(seen[-1][0]["content"]).startswith("[AFU compact summary]")
            # A new user message starts a new turn: the summary is used from here on.
            data = await send()
            history.extend([{"role": "assistant", "content": data["content"]}, {"role": "user", "content": [{"type": "tool_result", "tool_use_id": data["content"][0]["id"], "content": "ok"}]}, ])
            history.append({"role": "assistant", "content": [{"type": "text", "text": "done"}]})
            history.append({"role": "user", "content": "next question"})
            data = await send()
            assert str(seen[-1][0]["content"]).startswith("[AFU compact summary]")
            # And it stays on for the rest of that turn.
            history.extend([{"role": "assistant", "content": data["content"]}, {"role": "user", "content": [{"type": "tool_result", "tool_use_id": data["content"][0]["id"], "content": "ok"}]}])
            await send()
            assert str(seen[-1][0]["content"]).startswith("[AFU compact summary]")
    finally:
        await proxy.close()
        await runner.cleanup()


async def test_failed_summary_backs_off_and_skips_are_logged_once():
    rows, calls = [], []

    async def upstream(req):
        body = await req.json()
        if body["input"][-1].get("content") == PROMPT:
            calls.append(1)
            return web.json_response({"error": "busy"}, status=500)
        return web.json_response(response("responses"))

    runner, proxy = await _gateway(upstream, "responses", rows)
    good = [{"role": "user", "content": "old " * 300}, {"role": "assistant", "content": "done " * 300}, {"role": "user", "content": "now"}]
    bad = [{"role": "user", "content": "only one turn " * 300}]
    try:
        async with ClientSession() as client:
            for history in (good, good, good, bad, bad, bad):
                async with client.post(proxy.url + "/responses", json={"model": "m", "input": history}) as r:
                    await r.read()
                await _settle(proxy)
        assert len(calls) == 1
        assert sum(1 for r in rows if r.get("reason") == "no_safe_history_prefix") == 1
    finally:
        await proxy.close()
        await runner.cleanup()


async def test_summary_without_gain_is_not_repeated_for_the_same_history():
    calls = []

    async def upstream(req):
        body = await req.json()
        if body["input"][-1].get("content") == PROMPT:
            calls.append(1)
            # Longer than the history it replaces: no gain.
            return web.json_response({"status": "completed", "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "<summary>" + "s" * 5000 + "</summary>"}]}], "usage": {"input_tokens": 500}})
        return web.json_response(response("responses"))

    runner, proxy = await _gateway(upstream, "responses")
    history = [{"role": "user", "content": "q" * 200}, {"role": "assistant", "content": "a" * 200}, {"role": "user", "content": "now"}]
    try:
        async with ClientSession() as client:
            for _ in range(4):
                async with client.post(proxy.url + "/responses", json={"model": "m", "input": history}) as r:
                    await r.read()
                await _settle(proxy)
        assert len(calls) == 1
    finally:
        await proxy.close()
        await runner.cleanup()


async def test_large_codex_histories_do_not_fill_the_summary_cache():
    """Several conversations with megabytes of history each keep their summaries.

    The cache holds only the replacement, not the summarized history, so three
    long Codex conversations (7 MB of encrypted reasoning each, as seen in practice) all fit.
    """
    rows = []

    async def upstream(req):
        body = await req.json()
        if body["input"][-1].get("content") == PROMPT:
            return web.json_response(response("responses", True))
        return web.json_response(response("responses"))

    runner, proxy = await _gateway(upstream, "responses", rows)
    try:
        async with ClientSession() as client:
            for n in range(3):
                history = [
                    {"type": "message", "role": "user", "content": [{"type": "input_text", "text": f"conversation {n}"}]},
                    {"type": "reasoning", "summary": [], "encrypted_content": "e" * (7 * 1024 * 1024)},
                    {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "done"}]},
                    {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "next"}]},
                ]
                async with client.post(proxy.url + "/responses", json={"model": "m", "input": history}, headers={"session_id": f"s{n}"}) as r:
                    await r.read()
                await _settle(proxy)
        assert len(proxy.artifacts) == 3
        assert not any(r.get("reason") == "memory_limit" for r in rows)
    finally:
        await proxy.close()
        await runner.cleanup()


def test_segments_the_conversation_moved_past_are_dropped():
    from afu_context.local_proxy import Artifact, STALE_SEGMENT_SECONDS
    import time
    rows = []
    proxy = LocalProxy('http://127.0.0.1:1', 'responses', 200, log=lambda **r: rows.append(r))
    old = time.monotonic() - STALE_SEGMENT_SECONDS - 1
    proxy.artifacts = {
        'old-segment': Artifact(1, [], 'f', last_used=old, artifact_id='a1', conversation='C'),
        'sub-agent': Artifact(1, [], 'f', artifact_id='a2', conversation='C'),       # recently used
        'busy': Artifact(1, [], 'f', last_used=old, artifact_id='a3', conversation='C'),
        'other-chat': Artifact(1, [], 'f', last_used=old, artifact_id='a4', conversation='D'),
        'unknown': Artifact(1, [], 'f', last_used=old, artifact_id='a5'),
    }
    proxy.jobs['busy'] = object()
    proxy.drop_stale_segments('main', '')       # no host session id: nothing is dropped
    assert len(proxy.artifacts) == 5
    proxy.drop_stale_segments('main', 'C')
    assert set(proxy.artifacts) == {'sub-agent', 'busy', 'other-chat', 'unknown'}
    assert [r['reason'] for r in rows if r['event'] == 'summary_discarded'] == ['stale_segment']
    proxy.drop_stale_segments('old-segment', 'C')  # the current segment itself is never dropped
    assert 'sub-agent' in proxy.artifacts


@pytest.mark.parametrize("platform", ["nt", "posix"])
@pytest.mark.parametrize("upstream,loopback", [
    ("http://127.0.0.1:1234", True),
    ("https://127.0.0.2:1234", True),
    ("http://localhost:1234", True),
    ("http://[::1]:1234", True),
    ("https://model.example.invalid", False),
    ("https://192.0.2.1:1234", False),
])
async def test_proxy_policy_preserves_external_and_posix_settings(monkeypatch, platform, upstream, loopback):
    """A local upstream is never sent through a proxy; an external one uses the
    configured proxy. Routing is explicit, so aiohttp never picks its own."""
    from afu_context import local_proxy
    monkeypatch.setattr(local_proxy.LocalProxy, "system_proxy", lambda self: None)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.invalid:3128")
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example.invalid:3128")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    proxy = await LocalProxy(upstream, "messages", 200).start()
    try:
        assert proxy.client.trust_env is False
        assert proxy.route.kind == ("direct" if loopback else "http")
    finally:
        await proxy.close()


async def test_applied_summary_survives_a_background_request_of_the_same_session():
    """Codex sends background requests (memories, titles) with the conversation's
    session id but a different history. A summary of that other history must not
    displace the conversation's applied summary: the next turn would go out
    uncompressed and start another summary right after the first was used."""
    rows, seen = [], []

    async def upstream(req):
        body = await req.json()
        seen.append(body)
        history = body["input"]
        if history[-1]["content"] == PROMPT:
            return web.json_response(response("responses", summary=True))
        # Report a context above the trigger for uncompressed requests only.
        usage = {"input_tokens": 50 if history[0]["content"].startswith("[AFU") else 400, "output_tokens": 1}
        return web.json_response({**response("responses"), "usage": usage})

    async with serve(upstream) as url:
        proxy = await LocalProxy(url, "responses", 400, ratio=0.5, log=lambda **r: rows.append(r)).start()
        try:
            headers = {"session_id": "codex-thread-1"}
            convo = [
                {"role": "user", "content": "old question"},
                {"role": "assistant", "content": "old answer " * 60},
                {"role": "user", "content": "q1"},
            ]
            background = [
                {"role": "user", "content": "memory consolidation source"},
                {"role": "assistant", "content": "notes " * 60},
                {"role": "user", "content": "summarize memories"},
            ]
            async def send(history):
                async with ClientSession() as c:
                    async with c.post(proxy.url + "/responses", json={"model": "m", "input": history, "stream": False}, headers=headers) as r:
                        await r.read()
                await asyncio.gather(*list(proxy.jobs.values()))

            await send(convo)                                  # passes the trigger: summary of the conversation
            convo += [{"role": "assistant", "content": "a1"}, {"role": "user", "content": "q2"}]
            await send(convo)                                  # uses it
            assert seen[-1]["input"][0]["content"].startswith("[AFU")
            await send(background)                             # other request line, same session: summarized too
            convo += [{"role": "assistant", "content": "a2"}, {"role": "user", "content": "q3"}]
            await send(convo)                                  # the conversation still uses its summary
            assert seen[-1]["input"][0]["content"].startswith("[AFU")
            started = [r for r in rows if r["event"] == "summary_started"]
            assert len(started) == 2                           # one per request line, no re-compaction
            applied = [r for r in rows if r["event"] == "request_receipt" and r.get("applied")]
            assert len(applied) == 2 and len({r["artifact_id"] for r in applied}) == 1
        finally:
            await proxy.close()


async def test_gateway_matching_stays_exact_and_reports_a_mismatch_once():
    rows = []

    async def upstream(req):
        body = await req.json()
        return web.json_response(response("responses", body["input"][-1]["content"] == PROMPT))

    async with serve(upstream) as url:
        proxy = await LocalProxy(url, "responses", 200, log=lambda **r: rows.append(r)).start()
        try:
            history = [{"role": "user", "content": "old " * 200}, {"role": "assistant", "content": "answer " * 200},
                       {"role": "user", "content": "now"}]
            async with ClientSession() as c:
                async def send(items):
                    async with c.post(proxy.url + "/responses", json={"model": "m", "input": items}, headers={"session-id": "s"}) as r:
                        await r.read()
                await send(history)
                await asyncio.gather(*proxy.jobs.values())
                # One item inserted into the summarized range: exact matching does not apply it.
                edited = [history[0], {"role": "user", "content": "inserted"}, *history[1:]]
                for _ in range(3):
                    await send(edited)
                    await asyncio.gather(*proxy.jobs.values())
            skipped = [r for r in rows if r["event"] == "summary_skipped" and r.get("reason") == "request_prefix_mismatch"]
            assert len(skipped) >= 1
            assert len({r["artifact_id"] for r in skipped}) == len(skipped)  # once per summary
            assert not any(r["event"] == "summary_discarded" and r.get("reason") == "unmatched" for r in rows)
        finally:
            await proxy.close()


async def test_a_codex_derived_thread_is_its_own_segment():
    """A sub-agent or side task sends the conversation's session id with its own thread id."""
    seen, rows = [], []

    async def upstream(req):
        body = await req.json()
        seen.append(body)
        return web.json_response(response("responses", body["input"][-1]["content"] == PROMPT))

    async with serve(upstream) as url:
        proxy = await LocalProxy(url, "responses", 200, log=lambda **r: rows.append(r)).start()
        try:
            main = [{"role": "user", "content": "old " * 200}, {"role": "assistant", "content": "answer " * 200},
                    {"role": "user", "content": "now"}]
            side = [{"role": "user", "content": "old " * 200}, {"role": "assistant", "content": "other " * 200},
                    {"role": "user", "content": "side task"}]
            sid = "00000000-0000-7000-8000-000000000003"
            async with ClientSession() as c:
                async def send(items, thread, extra=None):
                    async with c.post(proxy.url + "/responses", json={"model": "m", "input": items},
                                      headers={"session-id": sid, "thread-id": thread, **(extra or {})}) as r:
                        await r.read()
                await send(main, sid)
                await asyncio.gather(*proxy.jobs.values())
                main_key = next(r["session"] for r in rows if r["event"] == "request_observed")
                await send(side, "00000000-0000-7000-8000-000000000004")
                await asyncio.gather(*proxy.jobs.values())
                await send(main, sid)
                assert seen[-1]["input"][0]["content"].startswith("[AFU compact summary]")
                await send(main, sid, {"x-openai-subagent": "memory_consolidation"})
            observed = [r for r in rows if r["event"] == "request_observed"]
            side_key = observed[1]["session"]
            assert side_key != main_key and observed[2]["session"] == main_key
            assert observed[1].get("phase") == "derived_thread" and "phase" not in observed[0]
            # Same conversation for the dashboard; the side task never reports a
            # mismatch against, or replaces, the main thread's summary.
            assert observed[0]["host_session"] == observed[1]["host_session"]
            assert not any(r["event"] == "summary_skipped" and r.get("session") == main_key for r in rows)
            assert seen[-1]["input"] == main and len(observed) == 3
            memory = [r for r in rows if r["event"] == "request_receipt"][-1]
            assert "session" not in memory and memory["host_session"] == observed[0]["host_session"]
            assert memory["subagent"] == "memory_consolidation" and memory["phase"] == "derived_thread"
        finally:
            await proxy.close()


def test_without_a_thread_header_the_session_is_unchanged():
    from afu_context.local_proxy import derived_thread
    proxy = LocalProxy("http://127.0.0.1:9", "responses", 200)
    body = {"model": "m"}
    assert proxy.key(body, {"session-id": "s"}) == proxy.key(body, {"session-id": "s", "thread-id": "s"})
    assert proxy.key(body, {"session-id": "s"}) != proxy.key(body, {"session-id": "s", "thread-id": "t"})
    assert derived_thread({"thread-id": "t"}, "") == ""   # no session id: nothing to derive from


async def test_claude_agent_id_isolates_same_config_agents_and_parent():
    rows, calls = [], []
    async def upstream(req):
        body = await req.json()
        calls.append(body)
        return web.json_response(response("messages", body["messages"][-1]["content"] == PROMPT))

    history = [{"role": "user", "content": "old " * 200}, {"role": "assistant", "content": "answer " * 200},
               {"role": "user", "content": "current task"}]
    async with serve(upstream) as url:
        proxy = await LocalProxy(url, "messages", 200, log=lambda **row: rows.append(row)).start()
        try:
            async with ClientSession() as c:
                for agent in ("", "agent-A", "root"):
                    headers = {"x-claude-code-session-id": "root"}
                    if agent:
                        headers["x-claude-code-agent-id"] = agent
                    for attempt in range(2):
                        async with c.post(proxy.url + "/v1/messages", headers=headers,
                                          json={"model": "same", "messages": history}) as r:
                            await r.read()
                        receipt = [row for row in rows if row["event"] == "request_receipt"][-1]
                        assert receipt["applied"] == bool(attempt) and receipt["upstream_success"]
                        assert receipt.get("phase") == ("derived_thread" if agent else None)
                        await asyncio.gather(*proxy.jobs.values())
            observed = [row for row in rows if row["event"] == "request_observed"]
            assert len({row["session"] for row in observed}) == 3
            assert {row["host_session"] for row in observed} == {session_tag("root")}
            assert [row.get("phase") for row in observed] == [None] * 2 + ["derived_thread"] * 4
            assert len([body for body in calls if body["messages"][-1]["content"] == PROMPT]) == 3
        finally:
            await proxy.close()


def test_a_call_with_several_outputs_is_completed_history():
    """Codex exec answers one call several times ("still running", then its output)."""
    call = {"type": "custom_tool_call", "call_id": "c1", "name": "exec", "input": "run"}
    first = {"type": "custom_tool_call_output", "call_id": "c1", "output": "Script running with cell ID 31"}
    other = {"type": "function_call", "call_id": "c2", "name": "ls", "arguments": "{}"}
    other_out = {"type": "function_call_output", "call_id": "c2", "output": "files"}
    rest = [{"type": "custom_tool_call_output", "call_id": "c1", "output": f"part {k}"} for k in range(8)]
    h = [{"role": "user", "content": "go"}, call, first, other, other_out, *rest,
         {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "done"}]},
         {"role": "user", "content": "next"}]
    assert safe_prefix(h, "responses") == h[:-1]
    # Refused: the call before the cut and one of its outputs after it.
    assert safe_prefix([h[0], call, first, h[-1], *rest], "responses") == []


def test_superseded_codex_directives_keep_only_the_latest():
    from afu_context.local_proxy import compact_replacement
    dev = lambda text: {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": text}]}
    prefix = [
        {"role": "user", "content": "a " * 300},
        dev("<model_instructions> The following instructions replace the previous base instructions: OLD BASE</model_instructions>"),
        dev("<model_instructions> The current model is gpt-6-astra. </model_instructions>"),
        dev("<multi_agent_role>You are `/root` v1</multi_agent_role>"),
        dev("<skills_instructions>## Host skills update ### Added: a</skills_instructions>"),
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "b " * 300}]},
        dev("<model_instructions> The following instructions replace the previous base instructions: NEW BASE</model_instructions>"),
        dev("<multi_agent_role>You are `/root` v2</multi_agent_role>"),
        dev("<skills_instructions>## Host skills update ### Added: b</skills_instructions>"),
    ]
    texts = [m["content"][0]["text"] for m in compact_replacement(prefix, "S", "responses", user_words=False)[1:]]
    assert not any("OLD BASE" in t for t in texts) and any("NEW BASE" in t for t in texts)
    assert any("The current model is" in t for t in texts)         # its own kind, kept
    assert sum("multi_agent_role" in t for t in texts) == 1 and any("v2" in t for t in texts)
    assert sum("skills_instructions" in t for t in texts) == 2      # skill updates add up: both kept
    # Claude Code (messages) keeps every distinct directive as before.
    sys_ = lambda text: {"role": "system", "content": text}
    claude = [{"role": "user", "content": "x"}, sys_("<model_instructions>A</model_instructions>"),
              {"role": "assistant", "content": "y"}, sys_("<model_instructions>B</model_instructions>")]
    kept = [m["content"] for m in compact_replacement(claude, "S", "messages") if m.get("role") == "system"]
    assert len(kept) == 2


def test_codex_user_words_are_kept_verbatim_after_the_summary():
    from afu_context.local_proxy import compact_replacement
    prefix = [
        {"role": "user", "content": [{"type": "input_text", "text": "<environment_context>cwd</environment_context>"}]},
        {"role": "user", "content": [{"type": "input_text", "text": "整理一下我的简历"}]},
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "r " * 400}]},
        {"role": "user", "content": [{"type": "input_text", "text": "x" * 5000}]},       # a long paste: summarized
        {"role": "user", "content": [{"type": "input_text", "text": "写得会不会有点简单"}]},
        {"role": "user", "content": [{"type": "input_text", "text": "img"}, {"type": "input_image", "image_url": "data:"}]},
    ]
    rep = compact_replacement(prefix, "S", "responses")
    words = rep[-1]["content"][0]["text"]
    assert "整理一下我的简历" in words and "写得会不会有点简单" in words
    assert "environment_context" not in words and "x" * 100 not in words and "img" not in words


def codex_turn(question, steps, size=4000):
    """A finished earlier turn, then a long current turn of tool steps."""
    items = [{"role": "user", "content": "earlier question"},
             {"type": "message", "role": "assistant", "phase": "final_answer", "content": [{"type": "output_text", "text": "earlier answer"}]},
             {"role": "user", "content": question}]
    for k in range(steps):
        items.append({"type": "reasoning", "summary": []})
        items.append({"type": "custom_tool_call", "call_id": f"c{k}", "name": "exec", "input": "read"})
        items.append({"type": "custom_tool_call_output", "call_id": f"c{k}", "output": "code " * size})
    return items


def test_a_long_current_turn_is_summarized_up_to_its_latest_steps():
    from afu_context.local_proxy import turn_prefix, KEEP_TURN_MIN_STEPS
    items = codex_turn("看一下本地代码，+80k上下文", 12)
    before = safe_prefix(items, "responses")
    assert len(before) == 2                         # the old rule: only the finished turn
    deep = turn_prefix(items, before)
    assert len(deep) > len(before) + 1             # reaches into the current turn
    kept = items[len(deep):]
    calls = {i["call_id"] for i in kept if i["type"] == "custom_tool_call"}
    outputs = {i["call_id"] for i in kept if i["type"] == "custom_tool_call_output"}
    assert calls == outputs and len(calls) >= KEEP_TURN_MIN_STEPS  # whole steps, never a split pair
    # The question that opened the turn is repeated after the summary.
    from afu_context.local_proxy import compact_replacement
    rep = compact_replacement(deep, "S", "responses")
    assert rep[-1] == items[2]
    # A short current turn, or one that is small next to the history, is left alone.
    assert turn_prefix(codex_turn("q", 2), safe_prefix(codex_turn("q", 2), "responses")) == []
    small = [*[{"role": "user", "content": "w " * 40000}, {"type": "message", "role": "assistant", "phase": "final_answer", "content": [{"type": "output_text", "text": "ok"}]}] * 3, *codex_turn("q", 8, size=50)]
    assert turn_prefix(small, safe_prefix(small, "responses")) == []


def test_a_call_still_answering_is_never_cut_from_its_outputs():
    from afu_context.local_proxy import turn_prefix
    items = codex_turn("q", 8)
    # The last call is still answering (several outputs, more to come): the cut
    # never falls between it and any of its outputs.
    items += [{"type": "custom_tool_call", "call_id": "live", "name": "exec", "input": "run"}]
    items += [{"type": "custom_tool_call_output", "call_id": "live", "output": "part " * 3000} for _ in range(10)]
    deep = turn_prefix(items, safe_prefix(items, "responses"))
    assert deep and all(i.get("call_id") != "live" for i in deep)


async def test_gateway_summarizes_into_a_long_codex_turn():
    seen = []

    async def upstream(req):
        body = await req.json()
        seen.append(body)
        return web.json_response(response("responses", body["input"][-1].get("content") == PROMPT))

    async with serve(upstream) as url:
        proxy = await LocalProxy(url, "responses", 200).start()
        try:
            items = codex_turn("+80k上下文", 12)
            async with ClientSession() as c:
                for _ in range(2):
                    async with c.post(proxy.url + "/responses", json={"model": "m", "input": items}) as r:
                        await r.read()
                    await asyncio.gather(*proxy.jobs.values())
            sent = seen[-1]["input"]
            assert sent[0]["content"].startswith("[AFU compact summary]")
            assert {"role": "user", "content": "+80k上下文"} in sent        # the question, verbatim
            assert len(json.dumps(sent)) < len(json.dumps(items)) * 0.6
            assert sent[-1] == items[-1]
        finally:
            await proxy.close()


# --- Only the cut is checked ---

def test_codex_unknown_items_and_contents_inside_the_range_are_summarizable():
    agent_message = {"type": "agent_message", "author": "/root/reviewer", "encrypted_content": "gAAAA..."}
    h = [{"role": "user", "content": "review this"},
         agent_message,
         {"type": "something_new", "x": 1},
         {"type": "message", "role": "user", "content": [{"type": "input_audio", "audio": "..."}]},
         {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "ok"}]},
         {"role": "user", "content": "next"}]
    assert safe_prefix(h, "responses") == h[:-1]
    # A kept output of a call made before the cut moves the cut earlier.
    call = {"type": "function_call", "call_id": "c", "name": "ls", "arguments": "{}"}
    late = {"type": "function_call_output", "call_id": "c", "output": "x"}
    h2 = [{"role": "user", "content": "a"}, {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "b"}]},
          {"role": "user", "content": "c"}, call, {"role": "user", "content": "d"}, late]
    # Cutting at "d" would keep c's output without its call: the cut is "c".
    assert safe_prefix(h2, "responses") == h2[:2]
    from afu_protocol_adapters.shared.history import boundary
    assert boundary([{"role": "user", "content": "x"}], "responses") == ([], "too_short")
    assert boundary([{"type": "message", "role": "assistant", "content": []}], "responses") == ([], "no_user_cut")


def test_claude_pasted_images_documents_and_server_tools_are_summarizable():
    image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBOR"}}
    doc = {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": "JVBER"}}
    h = [{"role": "user", "content": [image, {"type": "text", "text": "what is this"}]},
         {"role": "assistant", "content": [{"type": "thinking", "thinking": "t", "signature": "sig"},
                                           {"type": "server_tool_use", "id": "srv", "name": "web_search", "input": {}},
                                           {"type": "web_search_tool_result", "tool_use_id": "srv", "content": []},
                                           {"type": "text", "text": "a chart"}]},
         {"role": "user", "content": [doc, {"type": "something_new"}]},
         {"role": "assistant", "content": [{"type": "text", "text": "read it"}]},
         {"role": "user", "content": "now"}]
    assert safe_prefix(h, "messages") == h[:-1]
    # A tool_result kept after the cut for a tool_use before it is refused.
    use = {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "read", "input": {}}]}
    res = {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": [image]}]}
    assert safe_prefix([h[0], use, {"role": "user", "content": "now"}, res], "messages") == []
    # An image inside a tool_result stays summarizable (regression).
    assert safe_prefix([h[0], use, res, h[3], {"role": "user", "content": "now"}], "messages")
    # Dropping signed thinking keeps images and unknown blocks.
    from afu_context.local_proxy import without_thinking
    out = without_thinking(h)
    assert out[0]["content"][0] == image and {"type": "something_new"} in out[2]["content"]
    assert all(b.get("type") != "thinking" for b in out[1]["content"])


@pytest.mark.parametrize("protocol", ["messages", "responses"])
async def test_gateway_summarizes_history_with_a_pasted_image_or_agent_message(protocol):
    seen = []
    field = "messages" if protocol == "messages" else "input"
    path = "/v1/messages" if protocol == "messages" else "/responses"

    async def upstream(req):
        body = await req.json()
        seen.append(body)
        last = body[field][-1]
        return web.json_response(response(protocol, isinstance(last, dict) and last.get("content") == PROMPT))

    odd = ({"role": "user", "content": [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBOR" * 200}}]}
           if protocol == "messages" else {"type": "agent_message", "author": "/root/x", "encrypted_content": "gAAAA" * 200})
    history = [{"role": "user", "content": "old " * 100}, {"role": "assistant", "content": "answer " * 100}, odd,
               {"role": "assistant", "content": "seen"}, {"role": "user", "content": "now"}]
    async with serve(upstream) as url:
        proxy = await LocalProxy(url, protocol, 200).start()
        try:
            async with ClientSession() as c:
                for _ in range(2):
                    async with c.post(proxy.url + path, json={"model": "m", field: history}) as r:
                        await r.read()
                    await asyncio.gather(*proxy.jobs.values())
            summary_request = next(b for b in seen if b[field][-1].get("content") == PROMPT)
            assert odd in summary_request[field]                    # sent as it was
            assert seen[-1][field][0]["content"].startswith("[AFU compact summary]")
            assert odd not in seen[-1][field]                       # and replaced with the rest
        finally:
            await proxy.close()


# --- Summary request too large: drop the oldest turns and retry (part B) ---

def turns(n, protocol):
    items = []
    for k in range(n):
        items.append({"role": "user", "content": f"question {k} " + "x" * 200})
        if protocol == "messages":
            items.append({"role": "assistant", "content": [{"type": "tool_use", "id": f"t{k}", "name": "read", "input": {}}]})
            items.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"t{k}", "content": "r" * 200}]})
        else:
            items.append({"type": "function_call", "call_id": f"c{k}", "name": "read", "arguments": "{}"})
            items.append({"type": "function_call_output", "call_id": f"c{k}", "output": "r" * 200})
        items.append({"role": "assistant", "content": f"answer {k}"})
    return items + [{"role": "user", "content": "now"}]


@pytest.mark.parametrize("protocol", ["messages", "responses"])
async def test_a_too_large_summary_request_is_summarized_in_rounds(protocol):
    """A history too large for one summary request is summarized in rounds:
    the earliest part first, then that summary with the next part, until the
    whole prefix is covered. Nothing is dropped unsummarized (the old way
    dropped the oldest turns)."""
    field = "messages" if protocol == "messages" else "input"
    path = "/v1/messages" if protocol == "messages" else "/responses"
    requests, seen, rows = [], [], []
    limit = 10  # items the fake model accepts in a summary request

    async def upstream(req):
        body = await req.json()
        seen.append(body)
        items = body[field]
        if items[-1].get("content") != PROMPT:
            return web.json_response(response(protocol))
        requests.append(items)
        if len(items) > limit:
            error = ({"type": "error", "error": {"type": "invalid_request_error", "message": "prompt is too long: 250000 tokens > 200000 maximum"}}
                     if protocol == "messages" else {"error": {"code": "context_length_exceeded", "message": "Your input exceeds the context window"}})
            return web.json_response(error, status=400)
        return web.json_response(response(protocol, True))

    history = turns(6, protocol)
    async with serve(upstream) as url:
        proxy = await LocalProxy(url, protocol, 200, log=lambda **r: rows.append(r)).start()
        try:
            async with ClientSession() as c:
                for _ in range(2):
                    async with c.post(proxy.url + path, json={"model": "m", field: history}) as r:
                        await r.read()
                    await asyncio.gather(*proxy.jobs.values())
        finally:
            await proxy.close()
    ready = [r for r in rows if r["event"] == "summary_ready"]
    assert ready and ready[0]["phase"] == "rounds"
    accepted = [items for items in requests if len(items) <= limit]
    assert len(accepted) >= 2  # at least two rounds
    # Every original item reached some accepted round (nothing dropped).
    covered = json.dumps(accepted)
    for k in range(6):
        assert f"t{k}" in covered or f"c{k}" in covered or f"question {k}" in covered or f"answer {k}" in covered
    # Later rounds read the earlier round's summary, not the history it covers.
    assert any(json.dumps(items[0]).find("[AFU compact summary]") >= 0 for items in accepted[1:])
    # The whole range is replaced: none of its tool calls or results is sent again.
    sent = seen[-1][field]
    assert sent[0]["content"].startswith("[AFU compact summary]") and sent[-1] == history[-1]
    assert not any("t0" in json.dumps(m) or "c0" in json.dumps(m) for m in sent if m.get("type") != "message" or m.get("role") != "user" or "[AFU]" not in json.dumps(m))


async def test_a_summary_request_that_never_fits_or_fails_otherwise_gives_up():
    rows, calls = [], []

    async def always_too_large(req):
        body = await req.json()
        if body["input"][-1].get("content") != PROMPT:
            return web.json_response(response("responses"))
        calls.append(1)
        return web.Response(status=413, text="request entity too large")

    async with serve(always_too_large) as url:
        proxy = await LocalProxy(url, "responses", 200, log=lambda **r: rows.append(r)).start()
        try:
            async with ClientSession() as c:
                async with c.post(proxy.url + "/responses", json={"model": "m", "input": turns(12, "responses")}) as r:
                    await r.read()
                await asyncio.gather(*proxy.jobs.values())
        finally:
            await proxy.close()
    from afu_context.local_proxy import SUMMARY_TRIM_ATTEMPTS
    assert len(calls) == SUMMARY_TRIM_ATTEMPTS + 1
    assert [r.get("reason") for r in rows if r["event"] == "summary_failed"] == ["summary_context_exceeded"]

    rows.clear(); calls.clear()

    async def refuses(req):
        body = await req.json()
        if body["input"][-1].get("content") != PROMPT:
            return web.json_response(response("responses"))
        calls.append(1)
        return web.json_response({"error": {"message": "unsupported parameter"}}, status=400)

    async with serve(refuses) as url:
        proxy = await LocalProxy(url, "responses", 200, log=lambda **r: rows.append(r)).start()
        try:
            async with ClientSession() as c:
                for _ in range(2):
                    async with c.post(proxy.url + "/responses", json={"model": "m", "input": turns(4, "responses")}) as r:
                        await r.read()
                    await asyncio.gather(*proxy.jobs.values())
        finally:
            await proxy.close()
    assert len(calls) == 1 and not any(r["event"] == "summary_trimmed" for r in rows)
    assert [r.get("http_status") for r in rows if r["event"] == "summary_failed"] == [400]


async def test_claude_turn_whose_prompt_is_followed_by_a_budget_line_gets_the_summary():
    """Claude Code appends <total_tokens>... as a system message after the user's prompt."""
    seen = []

    async def upstream(req):
        body = await req.json()
        seen.append(body)
        last = body["messages"][-1]
        return web.json_response(response("messages", last.get("content") == PROMPT))

    budget = {"role": "system", "content": "<total_tokens>15000000 tokens left</total_tokens>"}
    base = [{"role": "user", "content": "old " * 200}, budget, {"role": "assistant", "content": "answer " * 200}]
    async with serve(upstream) as url:
        proxy = await LocalProxy(url, "messages", 200).start()
        try:
            async with ClientSession() as c:
                history = [*base, {"role": "user", "content": "next"}, budget]
                async with c.post(proxy.url + "/v1/messages", json={"model": "m", "messages": history}) as r:
                    await r.read()
                await asyncio.gather(*proxy.jobs.values())
                history = [*history, {"role": "assistant", "content": "ok"}, {"role": "user", "content": "again"}, budget]
                async with c.post(proxy.url + "/v1/messages", json={"model": "m", "messages": history}) as r:
                    await r.read()
            assert seen[-1]["messages"][0]["content"].startswith("[AFU compact summary]")
        finally:
            await proxy.close()


def test_codex_history_matches_after_a_restart():
    """A resumed Codex writes the same history with different bookkeeping (captured from Codex 0.153.4)."""
    from afu_context.local_proxy import prefix_digest
    turn = "00000000-0000-7000-8000-000000000005"
    live = [
        {"type": "message", "role": "user", "id": "msg_1", "content": [{"type": "input_text", "text": "run it"}]},
        {"type": "message", "role": "assistant", "id": "msg_2", "phase": "commentary", "status": "completed",
         "metadata": {"turn_id": turn},
         "internal_chat_message_metadata_passthrough": {"content_token_count": 10, "create_time": 1.5, "turn_id": turn},
         "content": [{"type": "output_text", "text": "I'll run it.\n", "annotations": [], "logprobs": []}]},
        {"type": "custom_tool_call", "id": "ctc_1", "call_id": "c1", "name": "exec", "input": "echo one",
         "status": "completed", "metadata": {"turn_id": turn}},
    ]
    resumed = [
        live[0],
        {"type": "message", "role": "assistant", "id": "msg_2", "phase": "commentary",
         "internal_chat_message_metadata_passthrough": {"turn_id": turn, "create_time": 1.5, "content_item_kinds": ["unknown"]},
         "content": [{"type": "output_text", "text": "I'll run it.\n"}]},
        {"type": "custom_tool_call", "id": "ctc_1", "call_id": "c1", "name": "exec", "input": "echo one", "status": "completed"},
    ]
    assert prefix_digest(live, "responses") == prefix_digest(resumed, "responses")
    # What the model reads still counts.
    changed = [live[0], {**resumed[1], "content": [{"type": "output_text", "text": "something else"}]}, resumed[2]]
    assert prefix_digest(live, "responses") != prefix_digest(changed, "responses")
    annotated = [live[0], {**resumed[1], "content": [{"type": "output_text", "text": "I'll run it.\n", "annotations": [{"url": "x"}]}]}, resumed[2]]
    assert prefix_digest(live, "responses") != prefix_digest(annotated, "responses")


@pytest.mark.parametrize("protocol", ["responses", "messages"])
async def test_host_own_compaction_retires_afu_summaries(protocol):
    """Codex keeps its compaction item in every later request; Claude Code opens
    the compacted conversation with a continuation message. Either way the AFU
    summary covers a history that is never sent again."""
    rows, release, never = [], asyncio.Event(), asyncio.Event()
    path = "/responses" if protocol == "responses" else "/v1/messages"
    field = "input" if protocol == "responses" else "messages"

    async def upstream(req):
        body = await req.json()
        if body[field][-1]["content"] == PROMPT:
            if release.is_set():
                await never.wait()
            return web.json_response(response(protocol, True))
        return web.json_response(response(protocol))

    if protocol == "responses":
        compacted = [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "old question"}]},
                     {"type": "compaction", "id": "cmp_1", "encrypted_content": "gAAAA"}]
    else:
        compacted = [{"role": "user", "content": "This session is being continued from a previous conversation that ran out of context. The summary below covers the earlier portion of the conversation.\n\nSummary: ..."}]

    async with serve(upstream) as url:
        proxy = await LocalProxy(url, protocol, 200, log=lambda **r: rows.append(r)).start()
        try:
            history = [{"role": "user", "content": "old " * 200}, {"role": "assistant", "content": "answer " * 200},
                       {"role": "user", "content": "now"}]
            async with ClientSession() as c:
                async def send(items):
                    async with c.post(proxy.url + path, json={"model": "m", "max_tokens": 10, field: items},
                                      headers={"session-id": "s", "x-claude-code-session-id": "s"}) as r:
                        await r.read()
                async def started():
                    # The reply is sent before the gateway schedules the summary.
                    for _ in range(200):
                        if proxy.jobs:
                            return next(iter(proxy.jobs.values()))
                        await asyncio.sleep(0.005)
                    return None
                await send(history)
                await asyncio.gather(*[j for j in [await started()] if j])
                assert proxy.artifacts
                before_compaction = {a.artifact_id for k in proxy.artifacts for a in proxy.artifacts_of(k)}
                # A later, still longer history starts a second summary that is still running...
                release.set()
                await send([*history, {"role": "assistant", "content": "more " * 200}, {"role": "user", "content": "next"}])
                job = await started()
                # ...when the host compacts with its own summarizer.
                after = [*compacted, {"role": "user", "content": "go on"}]
                await send(after)
                await send([*after, {"role": "assistant", "content": "ok"}, {"role": "user", "content": "again"}])
                assert job is not None
                await asyncio.gather(job, return_exceptions=True)
                assert job.cancelled()
                never.set()
            native = [r for r in rows if r["event"] == "host_native_compaction"]
            assert len(native) == 1 and native[0]["host_session"]
            assert any(r["event"] == "summary_discarded" and r.get("reason") == "host_compacted" for r in rows)
            # The summaries of the history before the host's compaction are gone. A
            # summary of the compacted history may already have started since.
            left = {a.artifact_id for k in list(proxy.artifacts) for a in proxy.artifacts_of(k)}
            assert not (left & before_compaction)
            assert any(r["event"] == "summary_failed" and r.get("reason") == "summary_cancelled" for r in rows)
        finally:
            await proxy.close()


def test_host_compaction_is_new_only_for_a_session_seen_without_it():
    """After a gateway restart the first request may already carry an old compaction."""
    rows = []
    proxy = LocalProxy("http://127.0.0.1:9", "responses", 200, log=lambda **r: rows.append(r))
    comp = {"type": "compaction", "id": "cmp_1", "encrypted_content": "x"}
    proxy.note_host_compaction("k", [comp, {"role": "user", "content": "a"}])
    proxy.note_host_compaction("k", [comp, {"role": "user", "content": "a"}, {"role": "user", "content": "b"}])
    proxy.note_host_compaction("k", [{"role": "user", "content": "background request"}])
    assert not any(r["event"] == "host_native_compaction" for r in rows)
    proxy.note_host_compaction("k", [{**comp, "id": "cmp_2"}, {"role": "user", "content": "c"}])
    assert [r["event"] for r in rows] == ["host_native_compaction"]
    # Claude Code's own summary request has no continuation message yet; a plain
    # user message mentioning the phrase later in the history does not count.
    claude = LocalProxy("http://127.0.0.1:9", "messages", 200, log=lambda **r: rows.append(r))
    claude.note_host_compaction("c", [{"role": "user", "content": "hi"}])
    claude.note_host_compaction("c", [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "x"},
                                      {"role": "user", "content": "This session is being continued from a previous conversation"}])
    assert [r["event"] for r in rows] == ["host_native_compaction"]


def test_a_claude_conversation_continued_after_its_own_compaction_is_marked():
    """Claude Code's compacted conversation is a new segment; the dashboard ends the old one by this mark."""
    from afu_context.diagnostics import clean, snapshot
    rows = []
    claude = LocalProxy("http://127.0.0.1:9", "messages", 200,
                        log=lambda **r: rows.append({**r, "host": "claude", "time": f"2026-11-11T11:35:{len(rows):02d}+00:00"}))
    continued = [{"role": "user", "content": "This session is being continued from a previous conversation that ran out of context. Summary: secret"},
                 {"role": "user", "content": "go on"}]
    claude.note_host_compaction("new", continued, "host-1")
    claude.note_host_compaction("new", [*continued, {"role": "assistant", "content": "x"}, {"role": "user", "content": "y"}], "host-1")
    claude.note_host_compaction("old", [{"role": "user", "content": "hi"}], "host-1")
    assert [r["event"] for r in rows] == ["host_compaction_continued"]
    row = clean(rows[0])
    assert row["compaction_mark"] and len(row["compaction_mark"]) == 16 and "secret" not in str(row)
    assert row["host_session"]
    s = next(x for x in snapshot(events=[row])["sessions"] if x["id"] == "new")
    assert s["host_continuation"] == {"mark": row["compaction_mark"], "time": row["time"]}
    # Codex keeps its compacted history in the same segment: no mark needed.
    codex_rows = []
    codex = LocalProxy("http://127.0.0.1:9", "responses", 200, log=lambda **r: codex_rows.append(r))
    codex.note_host_compaction("k", [{"type": "compaction", "id": "cmp_1"}, {"role": "user", "content": "a"}])
    assert codex_rows == []


async def test_request_shape_tells_side_requests_apart_without_content():
    """Each segment's request shape is logged once (and again when it changes), never secrets or content."""
    from afu_context.diagnostics import clean
    rows = []

    async def upstream(req):
        body = await req.json()
        return web.json_response(response("responses", body["input"][-1]["content"] == PROMPT))

    async with serve(upstream) as url:
        proxy = await LocalProxy(url, "responses", 200, log=lambda **r: rows.append(r)).start()
        try:
            sid = "00000000-0000-7000-8000-000000000003"
            items = [{"role": "user", "content": "secret question"}]
            async with ClientSession() as c:
                async def send(headers, body=None):
                    payload = {"model": "m", "instructions": "be brief", "prompt_cache_key": sid,
                               "input": items, **(body or {})}
                    async with c.post(proxy.url + "/responses", json=payload,
                                      headers={"session-id": sid, "authorization": "Bearer sk-secret", **headers}) as r:
                        await r.read()
                main = {"originator": "Codex Desktop", "user-agent": "codex_cli_rs/0.167.0 (Mac OS)",
                        "x-codex-turn-metadata": "{}", "thread-id": sid}
                await send(main)
                await send(main)  # same shape: not logged again
                await send({"originator": "Codex Desktop", "x-openai-subagent": "memory"},
                           {"instructions": "summarize memory", "prompt_cache_key": "other"})
            shapes = [clean(r) for r in rows if r["event"] == "request_shape"]
            assert len(shapes) == 2
            first, side = shapes
            assert first["thread_header"] == "same" and first["cache_key"] == "same"
            assert first["originator"] == "Codex_Desktop" and first["user_agent"] == "codex_cli_rs_0.167.0"
            assert first["host_headers"] == "x-codex-turn-metadata" and first["subagent"] == "absent"
            assert first["instructions_chars"] == len("be brief") and first["input_items"] == 1
            assert side["thread_header"] == "absent" and side["cache_key"] == "different"
            assert side["subagent"] == "memory" and side["instructions_digest"] != first["instructions_digest"]
            logged = json.dumps(shapes)
            assert "sk-secret" not in logged and "secret question" not in logged and sid not in logged
        finally:
            await proxy.close()


async def test_a_bypassed_model_request_records_its_shape_and_reason_once():
    """Requests AFU forwards without planning (server-held history, no input) are still identifiable."""
    from afu_context.diagnostics import clean
    rows = []

    async def upstream(req):
        await req.read()
        return web.json_response({**response("responses", False), "id": "upstream-reply"})

    async with serve(upstream) as url:
        proxy = await LocalProxy(url, "responses", 200, log=lambda **r: rows.append(r)).start()
        try:
            sid = "00000000-0000-7000-8000-000000000003"
            async with ClientSession() as c:
                async def send(payload, raw=None):
                    async with c.post(proxy.url + "/responses", headers={"session-id": sid, "originator": "Codex Desktop"},
                                      **({"data": raw} if raw is not None else {"json": payload})) as r:
                        await r.read()
                chained = {"model": "m", "previous_response_id": "resp_secret", "input": [{"role": "user", "content": "hi"}]}
                await send(chained)
                await send(chained)                       # same shape and reason: logged once
                await send({"model": "m"})                # no input
                await send(None, raw=b"not json")
            shapes = [clean(r) for r in rows if r["event"] == "request_shape"]
            assert [s["reason"] for s in shapes] == ["previous_response_id", "no_input", "not_json"]
            assert all(s["phase"] == "bypass" and s["originator"] == "Codex_Desktop" for s in shapes)
            assert shapes[0]["input_items"] == 1 and "host_session" in shapes[0]
            assert not any(r["event"] == "request_observed" for r in rows)
            receipts = [r for r in rows if r["event"] == "request_receipt"]
            assert len(receipts) == 2 and receipts[0]["request_id"] != receipts[1]["request_id"]
            assert all(r["upstream_success"] and r["reply"] == reply_tag("upstream-reply") for r in receipts)
            assert all(r["host_session"] == session_tag(sid) and r["thread_header"] == "absent" for r in receipts)
            assert all("session" not in r and not r["applied"] and r["input_tokens"] == 120 for r in receipts)
            assert "resp_secret" not in json.dumps(shapes)
        finally:
            await proxy.close()


async def test_claude_turn_keeps_the_summary_when_the_cache_breakpoint_moves():
    """Claude Code moves cache_control to the newest message on every tool step of a turn."""
    seen = []

    async def upstream(req):
        body = await req.json()
        history = body["messages"]
        if history[-1]["content"] == PROMPT or history[-1]["content"] == [{"type": "text", "text": PROMPT}]:
            return web.json_response(response("messages", True))
        seen.append(history)
        return web.json_response({"type": "message", "role": "assistant", "content": [{"type": "tool_use", "id": f"t{len(seen)}", "name": "n", "input": {}}], "stop_reason": "tool_use", "usage": {"input_tokens": 500, "output_tokens": 1}})

    def marked(history):
        """The request as Claude Code sends it: the breakpoint on the last block of the last message."""
        out = [dict(m) for m in history]
        last = out[-1]
        blocks = [dict(b) for b in last["content"]]
        blocks[-1] = {**blocks[-1], "cache_control": {"type": "ephemeral"}}
        out[-1] = {**last, "content": blocks}
        return out

    runner, proxy = await _gateway(upstream)
    text = lambda value: [{"type": "text", "text": value}]
    history = [{"role": "user", "content": text("q" + "x" * 900)}, {"role": "assistant", "content": text("a" * 900)}, {"role": "user", "content": text("work")}]
    headers = {"x-claude-code-session-id": "s"}
    try:
        async with ClientSession() as client:
            async def send():
                async with client.post(proxy.url + "/v1/messages", json={"model": "m", "messages": marked(history)}, headers=headers) as r:
                    data = await r.json()
                await _settle(proxy)
                return data
            data = await send()
            assert proxy.artifacts
            history.extend([{"role": "assistant", "content": data["content"]}, {"role": "user", "content": [{"type": "tool_result", "tool_use_id": data["content"][0]["id"], "content": "ok"}]}])
            data = await send()
            history.extend([{"role": "assistant", "content": data["content"]}, {"role": "user", "content": [{"type": "tool_result", "tool_use_id": data["content"][0]["id"], "content": "ok"}]}])
            history.append({"role": "assistant", "content": text("done")})
            history.append({"role": "user", "content": text("next question")})
            data = await send()
            assert str(seen[-1][0]["content"]).startswith("[AFU compact summary]")
            # Next tool steps of the same turn: the breakpoint moved off the
            # user's message, and the summary stays on.
            for _ in range(2):
                history.extend([{"role": "assistant", "content": data["content"]}, {"role": "user", "content": [{"type": "tool_result", "tool_use_id": data["content"][0]["id"], "content": "ok"}]}])
                data = await send()
                assert str(seen[-1][0]["content"]).startswith("[AFU compact summary]")
    finally:
        await proxy.close()
        await runner.cleanup()


async def test_claude_turn_keeps_the_summary_when_earlier_history_is_rewritten_mid_turn():
    """Claude Code drops signed thinking from earlier replies and clears old tool
    results in the middle of a turn (its own transcript records these as
    thinking_drop attachments). The turn is still the same turn."""
    seen = []

    async def upstream(req):
        body = await req.json()
        history = body["messages"]
        if history[-1]["content"] == PROMPT or history[-1]["content"] == [{"type": "text", "text": PROMPT}]:
            return web.json_response(response("messages", True))
        seen.append(history)
        return web.json_response({"type": "message", "role": "assistant", "content": [
            {"type": "thinking", "thinking": "hmm", "signature": f"sig{len(seen)}"},
            {"type": "tool_use", "id": f"t{len(seen)}", "name": "n", "input": {}}],
            "stop_reason": "tool_use", "usage": {"input_tokens": 500, "output_tokens": 1}})

    runner, proxy = await _gateway(upstream)
    text = lambda value: [{"type": "text", "text": value}]
    history = [{"role": "user", "content": text("q" + "x" * 900)}, {"role": "assistant", "content": text("a" * 900)}, {"role": "user", "content": text("work")}]
    headers = {"x-claude-code-session-id": "s"}
    try:
        async with ClientSession() as client:
            async def send():
                async with client.post(proxy.url + "/v1/messages", json={"model": "m", "messages": history}, headers=headers) as r:
                    data = await r.json()
                await _settle(proxy)
                return data

            def step(data):
                history.extend([{"role": "assistant", "content": data["content"]},
                                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": data["content"][-1]["id"], "content": "ok"}]}])

            data = await send()
            assert proxy.artifacts
            step(data)
            data = await send()
            step(data)
            history.append({"role": "assistant", "content": text("done")})
            history.append({"role": "user", "content": text("next question")})
            data = await send()
            assert str(seen[-1][0]["content"]).startswith("[AFU compact summary]")
            start = len(history) - 1
            step(data)
            data = await send()
            assert str(seen[-1][0]["content"]).startswith("[AFU compact summary]")
            # Claude Code now rewrites history before this turn: thinking is
            # dropped from an earlier assistant reply and an old tool result
            # is cleared. The next tool step of the same turn keeps the summary.
            history[3] = {"role": "assistant", "content": [b for b in history[3]["content"] if b["type"] != "thinking"]}
            history[4] = {"role": "user", "content": [{**history[4]["content"][0], "content": "[Old tool result content cleared]"}]}
            step(data)
            data = await send()
            assert str(seen[-1][0]["content"]).startswith("[AFU compact summary]")
            # And a thinking drop inside the current turn (before this step) too.
            history[start + 1] = {"role": "assistant", "content": [b for b in history[start + 1]["content"] if b["type"] != "thinking"]}
            step(data)
            await send()
            assert str(seen[-1][0]["content"]).startswith("[AFU compact summary]")
            # A new turn that is not opened as a first request does not get it.
            history.append({"role": "assistant", "content": text("done")})
            history.append({"role": "user", "content": text("another")})
            history.extend([{"role": "assistant", "content": [{"type": "tool_use", "id": "late", "name": "n", "input": {}}]},
                            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "late", "content": "ok"}]}])
            await send()
            assert not str(seen[-1][0]["content"]).startswith("[AFU compact summary]")
    finally:
        await proxy.close()
        await runner.cleanup()


async def test_claude_turn_keeps_the_summary_when_the_prompt_changes_from_a_block_to_a_string():
    """Captured from Claude Code 2.1.293: the user's prompt opens the turn as
    one text block carrying the cache breakpoint, and is a plain string on the
    turn's later requests."""
    seen = []

    async def upstream(req):
        body = await req.json()
        history = body["messages"]
        if history[-1]["content"] == PROMPT or history[-1]["content"] == [{"type": "text", "text": PROMPT}]:
            return web.json_response(response("messages", True))
        seen.append(history)
        return web.json_response({"type": "message", "role": "assistant", "content": [{"type": "tool_use", "id": f"t{len(seen)}", "name": "n", "input": {}}], "stop_reason": "tool_use", "usage": {"input_tokens": 500, "output_tokens": 1}})

    runner, proxy = await _gateway(upstream)
    text = lambda value: [{"type": "text", "text": value}]
    history = [{"role": "user", "content": text("q" + "x" * 900)}, {"role": "assistant", "content": text("a" * 900)}, {"role": "user", "content": "work"}]
    headers = {"x-claude-code-session-id": "s"}
    try:
        async with ClientSession() as client:
            async def send(messages):
                async with client.post(proxy.url + "/v1/messages", json={"model": "m", "messages": messages}, headers=headers) as r:
                    data = await r.json()
                await _settle(proxy)
                return data

            def step(data):
                history.extend([{"role": "assistant", "content": data["content"]},
                                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": data["content"][-1]["id"], "content": "ok"}]}])

            step(await send(history))
            assert proxy.artifacts
            history.append({"role": "assistant", "content": text("done")})
            prompt = "next question"
            # First request of the turn: the prompt as a block with the breakpoint.
            history.append({"role": "user", "content": [{"type": "text", "text": prompt, "cache_control": {"type": "ephemeral"}}]})
            data = await send(history)
            assert str(seen[-1][0]["content"]).startswith("[AFU compact summary]")
            # Later requests of the turn: the prompt as a string, the breakpoint on the newest tool_use.
            history[-1] = {"role": "user", "content": prompt}
            for _ in range(3):
                step(data)
                history[-2] = {**history[-2], "content": [{**history[-2]["content"][-1], "cache_control": {"type": "ephemeral"}}]}
                data = await send(history)
                assert str(seen[-1][0]["content"]).startswith("[AFU compact summary]")
                history[-2] = {**history[-2], "content": [{k: v for k, v in history[-2]["content"][-1].items() if k != "cache_control"}]}
    finally:
        await proxy.close()
        await runner.cleanup()


@pytest.mark.parametrize("opener", ["agent_message", "none"])
async def test_a_long_tool_loop_without_a_user_message_is_summarized(opener):
    """A Codex sub-agent's thread opens with its parent's task (agent_message), or
    a resumed loop has no opener at all: both used to report no_user_cut forever."""
    seen, rows = [], []

    async def upstream(req):
        body = await req.json()
        seen.append(body)
        return web.json_response(response("responses", body["input"][-1].get("content") == PROMPT))

    task = {"type": "agent_message", "author": "/root", "recipient": "/root/worker",
            "content": [{"type": "input_text", "text": "review the gateway"}]}
    steps = codex_turn("unused", 12)[3:]
    items = ([task] if opener == "agent_message" else []) + steps
    async with serve(upstream) as url:
        proxy = await LocalProxy(url, "responses", 200, log=lambda **r: rows.append(r)).start()
        try:
            async with ClientSession() as c:
                for _ in range(2):
                    async with c.post(proxy.url + "/responses", json={"model": "m", "input": items}) as r:
                        await r.read()
                    await asyncio.gather(*proxy.jobs.values())
            sent = seen[-1]["input"]
            assert sent[0]["content"].startswith("[AFU compact summary]")
            assert len(json.dumps(sent)) < len(json.dumps(items)) * 0.6
            assert sent[-1] == items[-1]
            if opener == "agent_message":
                assert task in sent                            # the task, verbatim
            assert not any(r.get("reason") == "no_safe_history_prefix" for r in rows)
        finally:
            await proxy.close()


def test_the_reported_reason_is_why_the_latest_cut_failed():
    from afu_protocol_adapters.shared.history import boundary
    call = {"type": "function_call", "call_id": "c", "name": "ls", "arguments": "{}"}
    late = {"type": "function_call_output", "call_id": "c", "output": "x"}
    h = [{"role": "user", "content": "a"}, call, {"role": "user", "content": "steer"}, late]
    assert boundary(h, "responses") == ([], "split_tool_pair")


def claude_subagent(steps, size=4000):
    """A Claude Code sub-agent: its task, then only tool steps (one turn)."""
    items = [{"role": "user", "content": "Explore the gateway and report"}]
    for k in range(steps):
        items.append({"role": "assistant", "content": [
            {"type": "thinking", "thinking": "plan", "signature": f"sig{k}"},
            {"type": "tool_use", "id": f"t{k}", "name": "Read", "input": {"n": k}}]})
        items.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"t{k}", "content": "code " * size}]})
    return items


async def test_a_claude_subagent_is_summarized_inside_its_one_turn():
    """Before: the only cut was the task (too_short), and a summary was only
    switched on at the next turn, which a sub-agent never has."""
    seen, rows = [], []

    async def upstream(req):
        body = await req.json()
        seen.append(body)
        last = body["messages"][-1]
        return web.json_response(response("messages", last.get("content") == PROMPT))

    items = claude_subagent(12)
    headers = {"x-claude-code-session-id": "s"}
    async with serve(upstream) as url:
        proxy = await LocalProxy(url, "messages", 200, log=lambda **r: rows.append(r)).start()
        try:
            async with ClientSession() as c:
                for _ in range(2):
                    async with c.post(proxy.url + "/v1/messages", json={"model": "m", "messages": items}, headers=headers) as r:
                        assert r.status == 200
                    await asyncio.gather(*proxy.jobs.values())
            sent = seen[-1]["messages"]
            assert sent[0]["content"].startswith("[AFU compact summary]")
            assert sent[1] == items[0]                                   # the task, verbatim
            assert sent[2]["role"] == "assistant"                        # then the kept steps
            assert len(json.dumps(sent)) < len(json.dumps(items)) * 0.6
            kept_uses = {b["id"] for m in sent if m["role"] == "assistant" for b in m["content"] if b.get("type") == "tool_use"}
            answered = {b["tool_use_id"] for m in sent if isinstance(m["content"], list) for b in m["content"] if b.get("type") == "tool_result"}
            assert answered <= kept_uses                                  # no result without its call
            roles = [m["role"] for m in sent[1:]]
            assert all(a != b for a, b in zip(roles, roles[1:]))         # strictly alternating after the summary
            assert not any(r.get("reason") == "no_safe_history_prefix" for r in rows)
        finally:
            await proxy.close()


def test_a_claude_summary_of_earlier_turns_still_waits_for_the_next_turn():
    from afu_context.local_proxy import Artifact
    proxy = LocalProxy("http://127.0.0.1:9", "messages", 200)
    history = [{"role": "user", "content": "a"}, {"role": "assistant", "content": [{"type": "text", "text": "b"}]},
               {"role": "user", "content": "c"},
               {"role": "assistant", "content": [{"type": "tool_use", "id": "t", "name": "x", "input": {}}]},
               {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "r"}]}]
    before = Artifact(2, [], "d")         # ends before the current turn ("c")
    into = Artifact(4, [], "d")           # reaches into it
    assert not proxy.may_rewrite("k", history, before)
    assert proxy.may_rewrite("k", history, into)


async def test_a_one_off_codex_side_request_starts_no_summary():
    rows = []

    async def upstream(req):
        return web.json_response(response("responses"))

    items = codex_turn("q", 12)
    async with serve(upstream) as url:
        proxy = await LocalProxy(url, "responses", 200, log=lambda **r: rows.append(r)).start()
        try:
            async with ClientSession() as c:
                side = {"session-id": "s", "thread-id": "side"}
                async with c.post(proxy.url + "/responses", json={"model": "m", "input": items}, headers=side) as r:
                    await r.read()
                assert not proxy.jobs
                assert any(r.get("reason") == "side_request" for r in rows)
                async with c.post(proxy.url + "/responses", json={"model": "m", "input": items}, headers=side) as r:
                    await r.read()
                assert proxy.jobs                                          # it continued: summarized
                await asyncio.gather(*proxy.jobs.values())
        finally:
            await proxy.close()


@pytest.mark.parametrize("call,output", [("local_shell_call", "function_call_output"),
                                         ("multi_agent_call", "multi_agent_call_output"),
                                         ("tool_search_call", "tool_search_output")])
def test_every_codex_call_type_keeps_its_output_on_the_same_side(call, output):
    h = [{"role": "user", "content": "a"}, {"type": "message", "role": "assistant", "content": []},
         {"role": "user", "content": "b"}, {"type": call, "call_id": "c"},
         {"role": "user", "content": "steer"}, {"type": output, "call_id": "c", "output": "x"}]
    assert safe_prefix(h, "responses") == h[:2]


async def test_after_a_summary_a_long_claude_tool_turn_is_summarized_into():
    """Seen on a Claude Code machine: after one summary was in use, a single
    turn of file reads grew the context past the trigger again. The next
    summary was cut before that turn (the turn was a small share of the
    original history the host sends, though most of what the model saw), so
    it re-summarized the same old history and saved ~11K of 300K."""
    from afu_context.local_proxy import visible_tokens_estimate
    seen = []

    async def upstream(req):
        body = await req.json()
        msgs = body["messages"]
        if msgs[-1]["content"] == PROMPT:
            seen.append(("summary", len(msgs)))
            return web.json_response(response("messages", True))
        seen.append(("main", visible_tokens_estimate({"input": msgs})))
        return web.json_response({"type": "message", "role": "assistant", "content": [{"type": "tool_use", "id": f"t{len(seen)}", "name": "Read", "input": {}}],
                                  "stop_reason": "tool_use", "usage": {"input_tokens": visible_tokens_estimate({"input": msgs}), "output_tokens": 1}})

    rows = []
    runner, proxy = await _gateway(upstream, rows=rows)
    proxy.threshold = 2_000
    text = lambda v: [{"type": "text", "text": v}]
    old = []
    # The summarized history is three times the turn that follows (on that
    # machine 620K were summarized and the turn grew to 200K).
    for i in range(10):
        old += [{"role": "user", "content": text(f"q{i} " + "x" * 6000)}, {"role": "assistant", "content": text("a w " * 3000)}]
    history = [*old, {"role": "user", "content": text("read the repo")}]
    headers = {"x-claude-code-session-id": "s"}
    try:
        async with ClientSession() as client:
            async def send():
                async with client.post(proxy.url + "/v1/messages", json={"model": "m", "messages": history}, headers=headers) as r:
                    data = await r.json()
                await _settle(proxy)
                return data
            data = await send()
            first = dict(proxy.artifacts)[next(iter(proxy.artifacts))]
            assert first.length == len(old)  # the summary covers everything before the turn
            # One long turn of reads, the old history replaced by the summary.
            for step in range(14):
                history += [{"role": "assistant", "content": data["content"]},
                            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": data["content"][0]["id"], "content": "code " * 1200}]}]
                data = await send()
            latest = proxy.artifacts[next(iter(proxy.artifacts))]
            # A newer summary reaches into the turn: only its latest steps stay verbatim.
            assert latest.length > len(old) + 10
            sent_after = seen[-1][1]
            assert sent_after < 0.5 * visible_tokens_estimate({"input": history[len(old):]})
    finally:
        await proxy.close()
        await runner.cleanup()


@pytest.mark.parametrize("protocol", ["messages", "responses"])
async def test_a_new_summary_builds_on_the_one_in_use(protocol):
    """The second summary reads the first summary and the history after it,
    not the whole original history again; it still covers the whole prefix
    and is applied the same way."""
    field = "messages" if protocol == "messages" else "input"
    path = "/v1/messages" if protocol == "messages" else "/responses"
    summary_requests, main, rows = [], [], []

    async def upstream(req):
        body = await req.json()
        items = body[field]
        if items[-1].get("content") == PROMPT:
            summary_requests.append(items)
            return web.json_response(response(protocol, True))
        main.append(items)
        return web.json_response(response(protocol))

    history = turns(6, protocol)
    async with serve(upstream) as url:
        proxy = await LocalProxy(url, protocol, 200, log=lambda **r: rows.append(r)).start()
        try:
            async with ClientSession() as c:
                async def send():
                    async with c.post(proxy.url + path, json={"model": "m", field: history}, headers={"session_id": "s"}) as r:
                        await r.read()
                    await asyncio.gather(*proxy.jobs.values())
                await send()
                first = summary_requests[-1]
                assert "question 0" in json.dumps(first)  # the first summary reads the history
                # The conversation goes on (new turns); the first summary is in use.
                more = []
                for k in range(4):
                    more.append({"role": "user", "content": f"later {k} " + "y" * 200})
                    if protocol == "messages":
                        more.append({"role": "assistant", "content": [{"type": "tool_use", "id": f"n{k}", "name": "read", "input": {}}]})
                        more.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"n{k}", "content": "s" * 200}]})
                    else:
                        more.append({"type": "function_call", "call_id": f"n{k}", "name": "read", "arguments": "{}"})
                        more.append({"type": "function_call_output", "call_id": f"n{k}", "output": "s" * 200})
                    more.append({"role": "assistant", "content": f"reply {k}"})
                history = history[:-1] + more + [{"role": "user", "content": "later now"}]
                await send()
                await send()
        finally:
            await proxy.close()
    ready = [r for r in rows if r["event"] == "summary_ready"]
    assert [r["phase"] for r in ready][:2] == ["full", "incremental"]
    second = summary_requests[1]
    text = json.dumps(second)
    # It starts from the first summary, not the history that summary covers:
    # none of the old tool calls or results is read again.
    assert "[AFU compact summary]" in json.dumps(second[0])
    for k in range(6):
        assert f'"t{k}"' not in text and f'"c{k}"' not in text and f"answer {k}" not in text
    assert "later 0" in text  # the new history is read
    # It is applied like any summary: the latest request starts with it and ends with the new message.
    assert main[-1][0]["content"].startswith("[AFU compact summary]") and main[-1][-1] == history[-1]
    # One summary replaces both: the earlier summary is merged into it, not kept beside it.
    assert json.dumps(main[-1], ensure_ascii=False).count("[AFU compact summary]") == 1
