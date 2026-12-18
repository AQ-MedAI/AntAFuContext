import asyncio
import json
import os

import pytest
from aiohttp import ClientSession, web
from test_local_proxy import response, serve
from test_native_install import cleanup

from afu_context.dashboard import start_dashboard
from afu_context.diagnostics import Journal, clean, snapshot
from afu_context.local_cli import JsonLog
from afu_context.local_proxy import PROMPT, LocalProxy, usage_fields
from afu_context.management import main, native_location, report


def test_evidence_not_health_and_redaction(tmp_path):
    log = Journal("claude", tmp_path / "logs")
    log(event="runtime_started")
    assert snapshot(tmp_path)["sessions"] == []
    log(event="request_observed", session="abc", authorization="secret", body="private")
    log(event="summary_ready", session="abc", input_tokens=20)
    log(
        event="request_receipt",
        session="abc",
        applied=True,
        upstream_success=False,
        reason="client_disconnected",
    )
    s = snapshot(tmp_path)["sessions"][0]
    assert s["stage"] == "summary_ready" and s["applications"] == 0 and s["errors"] == 1
    log(
        event="request_receipt",
        session="abc",
        applied=True,
        upstream_success=True,
        input_tokens=100,
        cache_read_input_tokens=40,
        cache_usage_known=True,
    )
    s = snapshot(tmp_path)["sessions"][0]
    assert s["stage"] == "summary_applied" and s["cache_hit_ratio"] == 0.4
    assert (
        "private" not in log.path.read_text() and "secret" not in log.path.read_text()
    )
    assert clean({"event": "adapter_error", "reason": "Bearer SECRET"}) == {
        "event": "adapter_error"
    }
    log(event="request_receipt", session="abc", input_tokens=100, upstream_success=True)
    assert snapshot(tmp_path)["sessions"][0]["cache_hit_ratio"] is None


def test_usage_normalization():
    assert (
        usage_fields(
            {
                "input_tokens": 10,
                "cache_read_input_tokens": 90,
                "cache_creation_input_tokens": 5,
            },
            "messages",
        )["input_tokens"]
        == 105
    )
    assert (
        usage_fields(
            {"input_tokens": 100, "input_tokens_details": {"cached_tokens": 90}},
            "responses",
        )["input_tokens"]
        == 100
    )
    assert not usage_fields({"input_tokens": 100}, "responses")["cache_usage_known"]


async def test_dashboard_capability_origin_and_no_body(tmp_path):
    Journal("pi", tmp_path / "logs")(
        event="summary_handoff", session="safe", body="<script>secret</script>"
    )
    runner, url, token = await start_dashboard(tmp_path)
    try:
        async with ClientSession() as c:
            assert (await c.get(url + "/api/snapshot")).status == 403
            h = {"Authorization": "Bearer " + token}
            r = await c.get(url + "/api/snapshot", headers=h)
            assert r.status == 200
            data = await r.json()
            assert data["sessions"][0]["applications"] == 0
            assert "secret" not in json.dumps(data)
            assert (
                await c.get(
                    url + "/api/snapshot", headers={**h, "Origin": "https://evil.test"}
                )
            ).status == 403
            assert (
                await c.get(url + "/api/snapshot", headers={**h, "Host": "evil.test"})
            ).status == 403
            assert (await c.post(url + "/api/snapshot", headers=h)).status == 405
            assert (await c.get(url + "/service.json", headers=h)).status == 404
            r = await c.get(url + "/")
            assert (
                r.status == 200
                and "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]
            )
    finally:
        await runner.cleanup()


@pytest.mark.parametrize("protocol", ["messages", "responses"])
@pytest.mark.parametrize("with_session", [True, False])
async def test_real_forwarding_journal_stages(protocol, with_session, tmp_path):
    async def remote(req):
        body = await req.json()
        history = body.get("messages", body.get("input"))
        return web.json_response(response(protocol, history[-1]["content"] == PROMPT))

    host = "claude" if protocol == "messages" else "codex"
    async with serve(remote) as url:
        proxy = await LocalProxy(
            url, protocol, 200, log=JsonLog(tmp_path / "logs", quiet=True, host=host)
        ).start()
        try:
            field = "messages" if protocol == "messages" else "input"
            body = {
                "model": "fixture",
                field: [
                    {"role": "user", "content": "old question"},
                    {"role": "assistant", "content": "old answer"},
                    {"role": "user", "content": "current"},
                ],
            }
            endpoint = "/v1/messages" if protocol == "messages" else "/responses"
            async with ClientSession() as c:
                for _ in range(2):
                    r = await c.post(proxy.url + endpoint, json=body, headers={"x-session-id":"fixture"} if with_session else {})
                    assert r.status == 200
                    await r.read()
                    await asyncio.gather(*proxy.jobs.values())
            s = snapshot(tmp_path)["sessions"][0]
            assert s["requests"] == 2 and s["summaries"] >= 1 and s["applications"] == 1
            assert s["input_tokens"] > 0 and s["summary_input_tokens"] > 0
            assert s["cache_hit_ratio"] is not None
            assert all(r["request_scope"] == ("host_session" if with_session else "unattributed") for r in s["events"] if r["event"] in ("request_observed","request_receipt"))
        finally:
            await proxy.close()


@pytest.mark.parametrize("host", ["claude", "codex"])
async def test_unified_lifecycle_reinstall_preserves_old_clients(
    tmp_path, host, capsys
):
    state = tmp_path / "state"
    config = tmp_path / "config"
    roots = []
    args = [host, "--state", str(state), "--config-dir", str(config), "--json"]
    try:
        for _ in range(2):
            assert (
                await asyncio.to_thread(
                    main,
                    [
                        "install",
                        *args,
                        "--no-autostart",
                        "--upstream",
                        "http://127.0.0.1:9",
                    ],
                )
                == 0
            )
            _, root, _ = native_location(state, host, config)
            roots.append(root)
            r = await asyncio.to_thread(report, host, root=state, config_dir=config)
            assert (
                r["installations"][0]["healthy"]
                and r["installations"][0]["running"]["build"] == r["disk"]["build"]
            )
            assert await asyncio.to_thread(main, ["remove", *args]) == 0
            assert (root / "disabled").exists()
        assert roots[0] != roots[1] and (roots[0] / "disabled").exists()
    finally:
        for root in roots:
            cleanup(root)


def test_log_write_failure_cannot_break_chat(tmp_path, monkeypatch):
    import afu_context.diagnostics as diagnostics

    log = Journal("claude", tmp_path / "logs")

    def denied(*args, **kwargs):
        raise PermissionError("fixture")

    monkeypatch.setattr(diagnostics.os, "open", denied)
    log(event="request_receipt", session="safe", upstream_success=True)


def test_daemon_version_without_launcher_environment(tmp_path, monkeypatch):
    import afu_context.diagnostics as diagnostics

    monkeypatch.setenv("AFU_INSTALL_ROOT", str(tmp_path / "absent-package"))
    monkeypatch.setattr(diagnostics.sys, "prefix", str(tmp_path))
    (tmp_path / "afu-release.json").write_text(json.dumps({"build": "a" * 64}))
    assert diagnostics.build_info()["build"] == "a" * 64


def test_host_commit_cancellation_and_upstream_receipt_remain_distinct(tmp_path):
    log=Journal('pi',tmp_path/'logs')
    log(event='summary_failed',session='s',reason='summary_cancelled')
    log(event='summary_applied',session='s',phase='host_commit',artifact_id='a')
    s=snapshot(tmp_path)['sessions'][0]
    assert s['errors']==0 and s['cancellations']==1
    assert s['host_commits']==1 and s['upstream_applications']==0


async def test_dashboard_reuse_binds_data_source_and_prices(tmp_path,monkeypatch):
    from afu_context.dashboard import existing_dashboard,source_identity
    from afu_context.native_install import write
    import hashlib
    runner,url,token=await start_dashboard(tmp_path,label='Isolated acceptance')
    descriptor=dict(origin=url,token=token,prices_digest=hashlib.sha256(b'null').hexdigest())
    write(tmp_path/'dashboard.json',descriptor)
    monkeypatch.setenv('HTTP_PROXY','http://127.0.0.1:1')
    monkeypatch.setenv('NO_PROXY','')
    try:
        assert await asyncio.to_thread(existing_dashboard,tmp_path)==url+'/#'+token
        assert await asyncio.to_thread(existing_dashboard,tmp_path,{'different':True}) is None
        other=tmp_path/'other';other.mkdir();write(other/'dashboard.json',descriptor)
        assert await asyncio.to_thread(existing_dashboard,other) is None
        # A dashboard started by another build (an older install) is not reused:
        # it would keep serving that build's web page.
        import afu_context.diagnostics as diagnostics_module
        real=diagnostics_module.build_info
        monkeypatch.setattr(diagnostics_module,'build_info',lambda: {**real(),'build':'0'*16})
        assert await asyncio.to_thread(existing_dashboard,tmp_path) is None
        monkeypatch.setattr(diagnostics_module,'build_info',real)
        async with ClientSession() as c:
            r=await c.get(url+'/api/snapshot',headers={'Authorization':'Bearer '+token})
            assert (await r.json())['source']==dict(id=source_identity(tmp_path),label='Isolated acceptance',labeled=True,scope='local_retained_logs')
        if os.name == "posix":
            assert (tmp_path/'dashboard.json').stat().st_mode & 0o777==0o600
    finally: await runner.cleanup()
    assert await asyncio.to_thread(existing_dashboard,tmp_path) is None


async def test_dashboard_attribution_requires_host_evidence(tmp_path):
    Journal('claude',tmp_path/'logs')(event='request_observed',session='unknown')
    Journal('codex',tmp_path/'logs')(event='request_observed',session='known',request_scope='host_session')
    Journal('pi',tmp_path/'logs')(event='request_observed',session='pi-session',phase='host_turn_settled')
    runner,url,token=await start_dashboard(tmp_path)
    try:
        async with ClientSession() as c:
            r=await c.get(url+'/api/snapshot',headers={'Authorization':'Bearer '+token})
            body=await r.json()
            values={s['id']:s['attribution'] for s in body['sessions']}
            assert values=={'unknown':'unattributed','known':'host_session','pi-session':'host_session'}
            assert body['source']['labeled'] is False
    finally: await runner.cleanup()


def test_stall_reason_is_the_latest_skip_or_a_gateway_restart():
    from afu_context.diagnostics import snapshot
    def row(event, t, **kw):
        return {"event": event, "time": f"2026-11-09T12:{t:02d}:00+00:00", "host": "codex", "session": "s", **kw}
    used = [row("request_observed", 1, runtime_id="r1"),
            row("request_receipt", 2, runtime_id="r1", applied=True, upstream_success=True, request_scope="host_session")]
    s = snapshot(events=used + [row("summary_skipped", 3, runtime_id="r1", reason="no_safe_history_prefix")])["sessions"][0]
    assert s["stall_reason"] == "no_safe_history_prefix"
    s = snapshot(events=used + [row("request_observed", 4, runtime_id="r2")])["sessions"][0]
    assert s["stall_reason"] == "gateway_restarted"
    s = snapshot(events=used + [row("summary_skipped", 3, runtime_id="r1", reason="x"),
                                row("request_receipt", 4, runtime_id="r1", applied=True, upstream_success=True)])["sessions"][0]
    assert "stall_reason" not in s
    # A session that never used a summary has no stall reason.
    s = snapshot(events=[row("summary_skipped", 3, runtime_id="r1", reason="no_safe_history_prefix")])["sessions"][0]
    assert "stall_reason" not in s


def test_recovery_clears_restart_diagnosis_without_claiming_a_generation_or_application():
    from afu_context.observability import observe
    def event(kind, runtime, **fields):
        return dict(event=kind, runtime_id=runtime, time="2026-11-11T10:00:00Z",
                    host="codex", session="s", artifact_id="a", **fields)

    rows = [event("summary_ready", "old"), event("request_receipt", "old", applied=True, upstream_success=True),
            event("request_observed", "new")]
    assert snapshot(events=rows)["sessions"][0]["stall_reason"] == "gateway_restarted"
    restored = event("summary_restored", "new")
    assert clean(restored) == restored
    assert observe([restored])["cycles"] == []
    rows += [restored, event("request_receipt", "new", applied=True, upstream_success=False),
             event("request_observed", "new")]
    segment = snapshot(events=rows)["sessions"][0]
    assert "stall_reason" not in segment
    assert (segment["summaries"], segment["applications"]) == (1, 1)
    assert observe(rows)["cycles"][0]["applications"] == 1
    rows.append(event("request_receipt", "new", applied=True, upstream_success=True))
    assert snapshot(events=rows)["sessions"][0]["applications"] == 2
    assert observe(rows)["cycles"][0]["applications"] == 2
