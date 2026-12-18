"""Exercise the installed gateway entry point across real process boundaries."""

import asyncio
import json
import os
import sys
from contextlib import asynccontextmanager

import pytest
from aiohttp import ClientSession, web

from afu_context.diagnostics import read_events
from afu_context.local_proxy import PROMPT
from afu_context.native_install import codex_artifact_store, url, write
from test_local_proxy import response, serve, socket_upstream


pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Windows preview does not enable persistence")


HEADERS = {"session-id": "fixture-session", "Authorization": "Bearer fixture-secret"}
HISTORY = [
    {"role": "developer", "content": "fixture leading directive"},
    {"role": "user", "content": "fixture exact earlier question"},
    {"type": "reasoning", "encrypted_content": "fixture-opaque-reasoning"},
    {"role": "assistant", "content": "fixture original answer " * 80},
    {"role": "user", "content": "fixture current question"},
]
BODY = {"model": "fixture", "input": HISTORY, "instructions": "fixture stable instructions"}


class Provider:
    def __init__(self):
        self.chats = []
        self.summaries = []
        self.frames = []
        self.socket = socket_upstream(self.frames, self.summaries)
        self.reject = False
        self.input_tokens = 120

    async def handle(self, request):
        if request.headers.get("Upgrade", "").lower() == "websocket":
            return await self.socket(request)
        body = await request.json()
        if body["input"][-1]["content"] == PROMPT:
            self.summaries.append(body)
            return web.json_response(response("responses", summary=True))
        self.chats.append(body)
        if self.reject:
            return web.json_response({"error": {"code": "invalid_request_error"}}, status=422)
        result = response("responses")
        result["usage"]["input_tokens"] = self.input_tokens
        return web.json_response(result)


@asynccontextmanager
async def gateway(root, upstream, port):
    config = {"upstream": upstream, "protocol": "responses", "window": 200,
              "ratio": 0.5, "port": port, "capability": "fixture-gateway"}
    write(root / "service.json", config)
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "afu_context.native_install", "serve", "--no-standby", "--state", str(root),
        env={**os.environ, "AFU_STATE_DIR": str(root.parent.parent)},
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(10):
            while not (root / "pid").exists() or (root / "pid").read_text() != str(child.pid):
                assert child.returncode is None, (await child.stderr.read()).decode()
                await asyncio.sleep(0.02)
        yield url(config) + "/responses", child.pid
    finally:
        if child.returncode is None:
            child.terminate()
            try:
                await asyncio.wait_for(child.wait(), 5)
            except TimeoutError:
                child.kill()
                await child.wait()


async def event(state, pid, name, *, after=None, **expected):
    async with asyncio.timeout(5):
        while True:
            for row in read_events(state)[0]:
                if (row.get("pid") == pid and row["event"] == name and (not after or row["time"] > after["time"])
                        and all(row.get(k) == v for k, v in expected.items())):
                    return row
            await asyncio.sleep(0.02)


async def post(client, endpoint, body=BODY, headers=HEADERS, status=200):
    async with client.post(endpoint, json=body, headers=headers) as reply:
        assert reply.status == status
        payload = await reply.json()
        if status == 200:
            assert payload["status"] == "completed"


async def test_native_codex_reuses_summary_after_restart(tmp_path, unused_tcp_port_factory):
    provider = Provider()
    generation = tmp_path / "native" / "codex-fixture"
    next_generation = generation.with_name(generation.name + "-generation-a0123456789b")
    async with serve(provider.handle) as upstream, ClientSession() as client:
        async with gateway(generation, upstream, unused_tcp_port_factory()) as (endpoint, first):
            await post(client, endpoint)
            ready = await event(tmp_path, first, "summary_ready")
            assert provider.chats == [BODY]
            assert len(provider.summaries) == 1
            # This completed request provides the wire reference, including replayed directives/user words.
            await post(client, endpoint)
            rewritten = provider.chats[-1]
            assert rewritten["input"][0] == HISTORY[0] and rewritten["input"][-1] == HISTORY[-1]
            assert "Summary:\nKeep project constraints." in rewritten["input"][1]["content"]
            assert HISTORY[1]["content"] in json.dumps(rewritten)
            assert HISTORY[2] not in rewritten["input"] and HISTORY[3] not in rewritten["input"]

        # A cache can retain the formatted summary, but never the rest of the wire request.
        database = codex_artifact_store(generation)
        assert database.is_file()
        assert database.stat().st_mode & 0o077 == 0
        stored = b"".join(p.read_bytes() for p in database.parent.glob(database.name + "*") if p.is_file())
        for secret in (HEADERS["Authorization"], HEADERS["session-id"], BODY["instructions"],
                       HISTORY[0]["content"], HISTORY[1]["content"], HISTORY[2]["encrypted_content"],
                       "fixture original answer", HISTORY[-1]["content"]):
            assert secret.encode() not in stored

        async with gateway(next_generation, upstream, unused_tcp_port_factory()) as (endpoint, second):
            assert first != second
            # A fresh Codex socket replays its full input. Its very first turn must reuse the artifact.
            async with client.ws_connect(endpoint, headers=HEADERS) as ws:
                await socket_turn(ws)
            assert provider.frames[-1]["input"] == rewritten["input"]
            await event(tmp_path, second, "summary_restored", artifact_id=ready["artifact_id"])
            await event(tmp_path, second, "request_receipt", applied=True, upstream_success=True,
                        artifact_id=ready["artifact_id"], http_status=200, transport="websocket")

            # Avoid scheduling unrelated summaries in the isolation checks.
            provider.input_tokens = 1
            for body, headers in [
                ({**BODY, "input": [*HISTORY[:3], {**HISTORY[3], "content": "another branch"}, HISTORY[-1]]}, HEADERS),
                (BODY, {**HEADERS, "Authorization": "Bearer different-fixture"}),
                (BODY, {**HEADERS, "session-id": "different-session"}),
                (BODY, {"Authorization": HEADERS["Authorization"]}),
                (BODY, {**HEADERS, "ChatGPT-Account-Id": "different-account"}),
                (BODY, {**HEADERS, "OpenAI-Organization": "different-org"}),
                (BODY, {**HEADERS, "OpenAI-Project": "different-project"}),
                (BODY, {**HEADERS, "thread-id": "different-thread"}),
                ({**BODY, "previous_response_id": "server-held"}, HEADERS),
                ({**BODY, "conversation": "server-held"}, HEADERS),
            ]:
                await post(client, endpoint, body, headers)
                assert provider.chats[-1] == body
            (next_generation / "disabled").touch()
            await post(client, endpoint)
            assert provider.chats[-1] == BODY
            (next_generation / "disabled").unlink()
            await post(client, endpoint)
            assert provider.chats[-1] == rewritten
        assert len(provider.summaries) == 1
        assert not any(r["event"] == "summary_started" and r["pid"] == second for r in read_events(tmp_path)[0])

        async with serve(provider.handle) as changed_upstream:
            async with gateway(next_generation, changed_upstream, unused_tcp_port_factory()) as (endpoint, third):
                await post(client, endpoint)
                assert provider.chats[-1] == BODY
                await event(tmp_path, third, "request_receipt", applied=False, upstream_success=True)


async def test_upstream_rejection_survives_gateway_restart(tmp_path, unused_tcp_port_factory):
    provider = Provider()
    generation = tmp_path / "native" / "codex-fixture"
    async with serve(provider.handle) as upstream, ClientSession() as client:
        async with gateway(generation, upstream, unused_tcp_port_factory()) as (endpoint, first):
            await post(client, endpoint)
            ready = await event(tmp_path, first, "summary_ready")
        provider.reject = True
        async with gateway(generation, upstream, unused_tcp_port_factory()) as (endpoint, second):
            await post(client, endpoint, status=422)
            await event(tmp_path, second, "request_receipt", artifact_id=ready["artifact_id"],
                        applied=True, upstream_success=False, http_status=422)
            await event(tmp_path, second, "summary_discarded", artifact_id=ready["artifact_id"], reason="rejected_by_upstream")
        provider.reject = False
        async with gateway(generation, upstream, unused_tcp_port_factory()) as (endpoint, third):
            await post(client, endpoint)
            assert provider.chats[-1] == BODY
            new_ready = await event(tmp_path, third, "summary_ready")
            assert new_ready["artifact_id"] != ready["artifact_id"]
            assert len(provider.summaries) == 2


async def test_unavailable_summary_store_keeps_native_chat_working(tmp_path, unused_tcp_port_factory):
    provider = Provider()
    generation = tmp_path / "native" / "codex-fixture"
    # A file where the private cache directory should be fails even when running as root.
    blocked = codex_artifact_store(generation).parent
    blocked.parent.mkdir(parents=True)
    blocked.write_text("existing file")
    async with serve(provider.handle) as upstream, ClientSession() as client:
        async with gateway(generation, upstream, unused_tcp_port_factory()) as (endpoint, pid):
            await post(client, endpoint)
            ready = await event(tmp_path, pid, "summary_ready")
            assert provider.chats == [BODY]
            await post(client, endpoint)
            await event(tmp_path, pid, "request_receipt", applied=True, upstream_success=True,
                        artifact_id=ready["artifact_id"], http_status=200)
            assert "Keep project constraints." in provider.chats[-1]["input"][1]["content"]
            assert len(provider.summaries) == 1
    assert blocked.read_text() == "existing file"


async def socket_turn(ws, **changes):
    await ws.send_json({"type": "response.create", **BODY, "stream": True, **changes})
    while True:
        msg = await ws.receive_json(timeout=5)
        assert msg["type"] != "error", msg
        if msg["type"] == "response.completed":
            return msg["response"]["id"]


class RacingProvider(Provider):
    """Gate one summary and optionally one model response to order real network races."""

    def __init__(self):
        super().__init__()
        self.started, self.release = asyncio.Event(), asyncio.Event()
        self.reject_started, self.reject_release = asyncio.Event(), asyncio.Event()

    async def handle(self, request):
        if request.headers.get("Upgrade", "").lower() != "websocket":
            body = await request.json()
            if body["input"][-1]["content"] == PROMPT and not self.started.is_set():
                self.started.set()
                await asyncio.wait_for(self.release.wait(), 5)
            if request.headers.get("x-fixture-delay-rejection"):
                self.reject_started.set()
                await asyncio.wait_for(self.reject_release.wait(), 5)
                return web.json_response({"error": {"code": "invalid_request_error"}}, status=422)
        return await super().handle(request)


@asynccontextmanager
async def overlapping_gateways(state, port):
    provider = RacingProvider()
    root = state / "native" / "codex-fixture"
    other = root.with_name(root.name + "-generation-a0123456789b")
    async with (serve(provider.handle) as upstream, ClientSession() as client,
                gateway(root, upstream, port()) as first, gateway(other, upstream, port()) as second):
        try:
            yield provider, client, first, second
        finally:
            provider.release.set()
            provider.reject_release.set()


async def test_native_compaction_wins_over_an_old_inflight_summary_and_socket(tmp_path, unused_tcp_port_factory):
    current = {**BODY, "input": [
        HISTORY[0], {"type": "compaction", "id": "cmp_new", "encrypted_content": "fixture native compaction"},
        {"role": "user", "content": "new work"}, {"role": "assistant", "content": "new unshared history " * 80},
        {"role": "user", "content": "continue recent work"},
    ]}
    async with overlapping_gateways(tmp_path, unused_tcp_port_factory) as (provider, client, (a, pid_a), (b, pid_b)):
        provider.input_tokens = 1
        await post(client, b)  # The next native marker is a transition, not just the first seen for B.
        provider.input_tokens = 120
        async with client.ws_connect(a, headers=HEADERS) as ws:
            previous = await socket_turn(ws)
            await asyncio.wait_for(provider.started.wait(), 5)
            old = await event(tmp_path, pid_a, "summary_started")
            await post(client, b, current)
            await event(tmp_path, pid_b, "host_native_compaction")
            new = await event(tmp_path, pid_b, "summary_ready")
            provider.release.set()
            await event(tmp_path, pid_a, "summary_skipped", artifact_id=old["artifact_id"], reason="cache_superseded")
            delta = [{"role": "user", "content": "late request from old Codex socket"}]
            await socket_turn(ws, previous_response_id=previous, input=delta)
            assert provider.frames[-1]["previous_response_id"] == previous and provider.frames[-1]["input"] == delta

        provider.input_tokens = 1
        for endpoint in (a, b):
            await post(client, endpoint)
            assert provider.chats[-1] == BODY  # No stale ready entry, even in the old process's memory.
        await post(client, a, current)
        await event(tmp_path, pid_a, "request_receipt", applied=True, artifact_id=new["artifact_id"], upstream_success=True)
        assert provider.chats[-1]["input"][-1] == current["input"][-1]
        assert not any(r.get("applied") and r.get("artifact_id") == old["artifact_id"] for r in read_events(tmp_path)[0])


async def test_same_prefix_race_uses_one_id_and_late_rejection_preserves_newer_summary(tmp_path, unused_tcp_port_factory):
    async with overlapping_gateways(tmp_path, unused_tcp_port_factory) as (provider, client, (a, pid_a), (b, pid_b)):
        await post(client, a)
        await asyncio.wait_for(provider.started.wait(), 5)
        late = await event(tmp_path, pid_a, "summary_started")
        await post(client, b)
        winner = await event(tmp_path, pid_b, "summary_ready")
        provider.release.set()
        await event(tmp_path, pid_a, "summary_skipped", artifact_id=late["artifact_id"], reason="cache_superseded")
        assert winner["artifact_id"] != late["artifact_id"]
        await post(client, a)
        await event(tmp_path, pid_a, "request_receipt", applied=True, artifact_id=winner["artifact_id"], upstream_success=True)
        assert len(provider.summaries) == 2  # Both jobs started before a durable summary existed.

        # A's upstream rejects an older in-flight rewrite after B supersedes it with a longer prefix.
        delayed = asyncio.create_task(post(client, a, headers={**HEADERS, "x-fixture-delay-rejection": "1"}, status=422))
        try:
            await asyncio.wait_for(provider.reject_started.wait(), 5)
            extended = {**BODY, "input": [*HISTORY, {"role": "assistant", "content": "new material " * 80},
                                          {"role": "user", "content": "next question"}]}
            await post(client, b, extended)
            newer = await event(tmp_path, pid_b, "summary_ready", after=winner)
            assert newer["artifact_id"] != winner["artifact_id"]
        finally:
            provider.reject_release.set()
            await delayed
        await event(tmp_path, pid_a, "request_receipt", artifact_id=winner["artifact_id"], http_status=422)
        provider.input_tokens = 1
        await post(client, a, extended)
        await event(tmp_path, pid_a, "request_receipt", applied=True, artifact_id=newer["artifact_id"], upstream_success=True)
        assert len(provider.summaries) == 3


CLAUDE_HEADERS = {"x-claude-code-session-id": "fixture-claude-session", "x-api-key": "fixture-secret"}
CLAUDE_HISTORY = [
    {"role": "user", "content": [{"type": "text", "text": "fixture exact earlier question"}]},
    {"role": "assistant", "content": [{"type": "thinking", "thinking": "fixture private thought", "signature": "fixture-signature"},
                                      {"type": "text", "text": "fixture original answer " * 80}]},
    {"role": "user", "content": [{"type": "text", "text": "fixture current question"}]},
]
CLAUDE_BODY = {"model": "fixture", "messages": CLAUDE_HISTORY, "system": "fixture stable system prompt", "max_tokens": 100}


class ClaudeProvider:
    def __init__(self):
        self.chats, self.summaries = [], []

    async def handle(self, request):
        body = await request.json()
        if body["messages"][-1]["content"] == PROMPT:
            self.summaries.append(body)
            return web.json_response(response("messages", summary=True))
        self.chats.append(body)
        result = response("messages")
        result["usage"]["input_tokens"] = 120
        return web.json_response(result)


@asynccontextmanager
async def claude_gateway(root, upstream, port):
    config = {"upstream": upstream, "protocol": "messages", "window": 200,
              "ratio": 0.5, "port": port, "capability": "fixture-gateway"}
    write(root / "service.json", config)
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "afu_context.native_install", "serve", "--no-standby", "--state", str(root),
        env={**os.environ, "AFU_STATE_DIR": str(root.parent.parent)},
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(10):
            while not (root / "pid").exists() or (root / "pid").read_text() != str(child.pid):
                assert child.returncode is None, (await child.stderr.read()).decode()
                await asyncio.sleep(0.02)
        yield url(config) + "/v1/messages", child.pid
    finally:
        if child.returncode is None:
            child.terminate()
            try:
                await asyncio.wait_for(child.wait(), 5)
            except TimeoutError:
                child.kill()
                await child.wait()


async def test_native_claude_reuses_summary_after_restart(tmp_path, unused_tcp_port_factory):
    """Claude Code summaries were kept in memory only: after a gateway restart
    or upgrade the next compaction read the whole history again."""
    provider = ClaudeProvider()
    generation = tmp_path / "native" / "claude-fixture"
    next_generation = generation.with_name(generation.name + "-generation-a0123456789b")
    async with serve(provider.handle) as upstream, ClientSession() as client:
        async with claude_gateway(generation, upstream, unused_tcp_port_factory()) as (endpoint, first):
            async with client.post(endpoint, json=CLAUDE_BODY, headers=CLAUDE_HEADERS) as r:
                assert r.status == 200
            ready = await event(tmp_path, first, "summary_ready")
        database = codex_artifact_store(generation)
        assert database.is_file() and database.stat().st_mode & 0o077 == 0
        stored = b"".join(p.read_bytes() for p in database.parent.glob(database.name + "*") if p.is_file())
        for secret in (CLAUDE_HEADERS["x-api-key"], CLAUDE_HEADERS["x-claude-code-session-id"], CLAUDE_BODY["system"],
                       "fixture private thought", "fixture-signature", "fixture original answer", "fixture current question"):
            assert secret.encode() not in stored
        # A new turn after an upgrade: the summary from before is restored and applied.
        later = {**CLAUDE_BODY, "messages": [*CLAUDE_HISTORY, {"role": "assistant", "content": [{"type": "text", "text": "ok"}]},
                                             {"role": "user", "content": [{"type": "text", "text": "fixture next question"}]}]}
        async with claude_gateway(next_generation, upstream, unused_tcp_port_factory()) as (endpoint, second):
            async with client.post(endpoint, json=later, headers=CLAUDE_HEADERS) as r:
                assert r.status == 200
            await event(tmp_path, second, "summary_restored", artifact_id=ready["artifact_id"])
            await event(tmp_path, second, "request_receipt", applied=True, upstream_success=True, artifact_id=ready["artifact_id"])
            sent = provider.chats[-1]["messages"]
            assert sent[0]["content"].startswith("[AFU compact summary]")
            assert sent[-1] == later["messages"][-1]
            assert "fixture original answer" not in json.dumps(sent)
            # Claude Code compacting the conversation itself retires the stored summary.
            compacted = {**CLAUDE_BODY, "messages": [
                {"role": "user", "content": "This session is being continued from a previous conversation that ran out of context. The summary below covers the earlier portion of the conversation.\nhost summary"},
                {"role": "assistant", "content": [{"type": "text", "text": "ok"}]},
                {"role": "user", "content": [{"type": "text", "text": "fixture after host compaction"}]}]}
            async with client.post(endpoint, json=compacted, headers=CLAUDE_HEADERS) as r:
                assert r.status == 200
            assert provider.chats[-1]["messages"] == compacted["messages"]
        assert len(provider.summaries) >= 1
        assert provider.summaries[0]["messages"][0]["content"] == CLAUDE_HISTORY[0]["content"]
