import asyncio
import hashlib
import json
import subprocess
import webbrowser
from datetime import datetime, timezone
from pathlib import Path

import pytest
from aiohttp import ClientSession

from afu_context import dashboard as d
from afu_context.diagnostics import Journal
from afu_context.session_titles import tag


def test_link_only_missing_never_creates_state(tmp_path, monkeypatch, capsys):
    state = tmp_path / "absent"
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("must not spawn"))
    monkeypatch.setattr(webbrowser, "open", lambda *a: pytest.fail("must not open browser"))
    assert d.main(["--state", str(state), "--link-only"]) == 1
    assert not state.exists()
    assert "Traceback" not in capsys.readouterr().err


async def test_link_only_real_server_readonly_and_authenticated(tmp_path, monkeypatch, capsys):
    runner, origin, token = await d.start_dashboard(tmp_path)
    descriptor = tmp_path / "dashboard.json"
    descriptor.write_text(json.dumps(dict(origin=origin, token=token, prices_digest=hashlib.sha256(b"null").hexdigest())))
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("must not spawn"))
    monkeypatch.setattr(webbrowser, "open", lambda *a: pytest.fail("must not open browser"))
    try:
        assert await asyncio.to_thread(d.main, ["--state", str(tmp_path), "--link-only"]) == 0
        assert origin + "/#" + token in capsys.readouterr().out
        assert {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()} == before
        descriptor.write_text(descriptor.read_text().replace(token, "x" * 43))
        assert await asyncio.to_thread(d.main, ["--state", str(tmp_path), "--link-only"]) == 1
        assert origin not in capsys.readouterr().out
    finally:
        await runner.cleanup()


async def test_snapshot_keeps_titles_and_latest_recorded_replies_for_both_hosts(tmp_path, isolated_home):
    def write_rows(path, *rows):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

    timestamp = datetime.now(timezone.utc).isoformat()
    claude_id = "00000000-0000-4000-8000-000000000001"
    codex_id = "00000000-0000-7000-8000-000000000002"
    write_rows(isolated_home / ".claude/projects/-work" / f"{claude_id}.jsonl",
               {"type": "ai-title", "aiTitle": "Claude thread"},
               {"type": "assistant", "timestamp": timestamp, "message": {"id": "msg-1", "model": "m"}})
    codex = isolated_home / ".codex"
    write_rows(codex / "session_index.jsonl", {"id": codex_id, "thread_name": "Codex thread"})
    usage = {"input_tokens": 100, "cached_input_tokens": 60, "output_tokens": 5}
    write_rows(codex / "sessions/2026/11/11" / f"rollout-2026-11-11T10-00-00-{codex_id}.jsonl",
               {"type": "event_msg", "timestamp": timestamp,
                "payload": {"type": "token_count", "info": {"last_token_usage": usage}}})
    for host, sid, receipt in [("claude", claude_id, {"reply": tag("msg-1")}),
                               ("codex", codex_id, {"input_tokens": 100, "cache_read_input_tokens": 60, "output_tokens": 5})]:
        Journal(host, tmp_path / "logs")(event="request_receipt", session="main", host_session=tag(sid),
                                         request_scope="host_session", upstream_success=True, **receipt)

    runner, origin, token = await d.start_dashboard(tmp_path)
    try:
        async with ClientSession(headers={"Authorization": "Bearer " + token}) as client:
            for _ in range(2):
                async with client.get(origin + "/api/snapshot") as response:
                    assert response.status == 200
                    sessions = (await response.json())["sessions"]
                assert {s["host"]: s.get("title") for s in sessions} == {
                    "claude": "Claude thread", "codex": "Codex thread"}
                recorded = {"matched": 1, "checked": 1, "latest": True}
                assert {s["host"]: s.get("host_recorded") for s in sessions} == {"claude": recorded, "codex": recorded}
    finally:
        await runner.cleanup()


async def test_snapshot_identifies_only_explicit_codex_memory_activity(tmp_path, monkeypatch):
    rows = []
    def add(host, sid, event, **extra):
        rows.append(dict(time="2026-11-11T10:00:00Z", host=host, session=sid, host_session="H",
                         request_scope="host_session", event=event, **extra))

    for sid, host, shapes in [
        ("background", "codex", ["memory_consolidation"]),
        ("mixed", "codex", ["absent", "memory_consolidation"]),
        ("mixed-reversed", "codex", ["memory_consolidation", "absent"]),
        ("other-agent", "codex", ["worker"]),
        ("legacy", "codex", []),
        ("other-host", "claude", ["memory_consolidation"]),
    ]:
        for shape in shapes:
            add(host, sid, "request_shape", subagent=shape)
        add(host, sid, "request_observed")
        add(host, sid, "request_receipt", upstream_success=True, input_tokens=11)
    for _ in range(200):
        add("codex", "background", "runtime_heartbeat")
    monkeypatch.setattr(d, "read_events", lambda *a, **kw: (rows, False))
    runner, origin, token = await d.start_dashboard(tmp_path)
    try:
        async with ClientSession(headers={"Authorization": "Bearer " + token}) as client:
            async with client.get(origin + "/api/snapshot") as response:
                assert response.status == 200
                sessions = {s["id"]: s for s in (await response.json())["sessions"]}
        assert {sid: s.get("activity") for sid, s in sessions.items()} == {
            "background": "memory_consolidation", "mixed": "mixed", "mixed-reversed": "mixed",
            "other-agent": None, "legacy": None, "other-host": None}
        assert all(s["requests"] == 1 and s["input_tokens"] == 11 for s in sessions.values())
        assert all(r["event"] != "request_shape" for r in sessions["background"]["events"])
    finally:
        await runner.cleanup()


def test_startup_permission_error_is_actionable_without_exception_leak(monkeypatch, capsys):
    def denied(*args):
        raise PermissionError("private-token-that-must-not-be-printed")
    monkeypatch.setattr(d, "background", denied)
    assert d.main([]) == 1
    result = capsys.readouterr()
    assert "own terminal" in result.err
    assert "private-token" not in result.err
    assert "Traceback" not in result.err


@pytest.mark.parametrize("windows", [False, True])
def test_codex_ui_skill_uses_readonly_query_and_terminal_fallback(tmp_path, monkeypatch, windows):
    from afu_context import native_install as n
    monkeypatch.setattr(n, "WINDOWS", lambda: windows)
    content = n.status_command_text("codex", tmp_path, "dashboard")
    assert "--link-only" in content
    assert "own terminal" in content
    assert "Do not start a server in the sandbox" in content


async def test_snapshot_counts_host_only_calls_without_inventing_a_segment(tmp_path, isolated_home):
    sid = "00000000-0000-7000-8000-000000000002"
    t = datetime.now(timezone.utc).isoformat()
    path = isolated_home / ".codex/sessions/2026/11/12" / f"rollout-main-{sid}.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"type": "token_usage_record", "timestamp": t, "payload":
                    {"thread_id": sid, "response_id": "main", "usage":
                     {"input_tokens": 1234, "cached_input_tokens": 500, "output_tokens": 4}}}))
    log = Journal("codex", tmp_path / "logs")
    base = {"host_session": tag(sid), "request_scope": "host_session"}
    usage = {"cache_usage_known": True, "input_tokens": 1234, "cache_read_input_tokens": 500, "output_tokens": 4}
    log(event="request_observed", request_id="p", **base)
    for _ in range(2):
        log(event="request_receipt", request_id="p", reply=tag("main"), upstream_success=True, applied=False, **base, **usage)
    log(event="request_receipt", request_id="s", phase="derived_thread", upstream_success=True, applied=False, **base, **usage)
    log(event="request_receipt", request_id="b", phase="derived_thread", subagent="memory_consolidation",
        upstream_success=True, applied=False, **base, **usage)
    runner, origin, token = await d.start_dashboard(tmp_path)
    try:
        async with ClientSession(headers={"Authorization": "Bearer " + token}) as client:
            async with client.get(origin + "/api/snapshot") as response:
                assert response.status == 200
                data = await response.json()
        assert data["sessions"] == []
        roots = {r.get("activity"): r for r in data["host_conversations"]}
        assert roots[None]["unsegmented_requests"] == 2
        assert roots[None]["unsegmented_usage"]["input_tokens"] == 2468
        assert roots[None]["unsegmented_usage"]["cache_known_input_tokens"] == 2468
        assert roots["memory_consolidation"]["unsegmented_requests"] == 1
        assert "main" not in roots["memory_consolidation"]
        main = roots[None]["main"]
        assert "segment" not in main and "last_segment" not in main
        assert main["input_tokens"] == 1234 and main["applied"] is False
    finally:
        await runner.cleanup()
