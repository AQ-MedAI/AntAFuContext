"""afuctx off/on, afuctx doctor and gateway self-repair."""
import asyncio
import json
import os
import time
from pathlib import Path

import pytest
import tomllib
from aiohttp import ClientSession, web

from afu_context import management as m
from afu_context import native_install as n
from afu_context.doctor import classify_scutil, doctor
from afu_context.local_proxy import LocalProxy

posix = pytest.mark.skipif(os.name == "nt", reason="POSIX native layout")


def install_codex(tmp_path, monkeypatch, upstream="http://127.0.0.1:9"):
    monkeypatch.setattr(n, "start", lambda root: None)
    state = Path(os.environ["AFU_STATE_DIR"])
    codex = tmp_path / "codex"
    codex.mkdir()
    (codex / "config.toml").write_text('model = "m"\n', encoding="utf-8")
    assert m.main(["install", "codex", "--config-dir", str(codex), "--state", str(state), "--no-autostart",
                   "--upstream", upstream]) == 0
    _, location, _ = m.native_location(state, "codex", str(codex))
    return state, codex, location


def base_url(codex):
    return tomllib.loads((codex / "config.toml").read_text()).get("openai_base_url")


@posix
def test_off_routes_codex_directly_and_on_routes_it_back(tmp_path, monkeypatch, capsys):
    state, codex, location = install_codex(tmp_path, monkeypatch)
    routed = base_url(codex)
    assert routed and routed.startswith("http://127.0.0.1:")
    hooks = (codex / "hooks.json").read_text()
    assert m.main(["off", "codex", "--state", str(state)]) == 0
    assert base_url(codex) is None                       # straight to the model again
    assert (codex / "hooks.json").read_text() == hooks   # hooks stay; they do nothing while paused
    assert (location / "install.json").exists() and (location / "paused").exists()
    assert m.install_status("codex", root=state, config_dir=str(codex))["paused"] is True
    assert "paused" in capsys.readouterr().out
    # The hook does not start the gateway while paused.
    started = []
    monkeypatch.setattr(n, "start", lambda root: started.append(root))
    assert n.main(["start", "--state", str(location)]) == 0 and started == []
    assert m.main(["on", "codex", "--state", str(state)]) == 0
    assert base_url(codex) == routed and not (location / "paused").exists()
    assert started == [location]


@posix
def test_on_keeps_a_route_the_user_changed_while_paused(tmp_path, monkeypatch):
    state, codex, location = install_codex(tmp_path, monkeypatch)
    m.pause(state, "codex")
    (codex / "config.toml").write_text('model = "m"\nopenai_base_url = "https://my-gateway.example"\n')
    result = m.pause(state, "codex", resume=True)
    assert result[0]["settings_conflicts_preserved"] == ["openai_base_url"]
    assert base_url(codex) == "https://my-gateway.example"


@posix
def test_update_keeps_paused_and_remove_restores(tmp_path, monkeypatch):
    state, codex, location = install_codex(tmp_path, monkeypatch)
    original = 'model = "m"\n'
    m.pause(state, "codex")
    assert m.main(["upgrade", "codex", "--config-dir", str(codex), "--state", str(state), "--no-autostart"]) == 0
    _, new_location, _ = m.native_location(state, "codex", str(codex))
    assert new_location != location and (new_location / "paused").exists()
    assert base_url(codex) is None
    assert m.main(["remove", "codex", "--config-dir", str(codex), "--state", str(state)]) == 0
    assert tomllib.loads((codex / "config.toml").read_text()) == tomllib.loads(original)
    assert not (codex / "hooks.json").exists() or "afu_context" not in (codex / "hooks.json").read_text()


def test_pi_and_dsh_pause_flag(tmp_path):
    state = tmp_path
    for host in ("pi", "dsh"):
        n.write(state / "integrations" / f"{host}.json", {"host": host, "removed": False})
    results = m.pause(state)
    assert {r["host"] for r in results} == {"pi", "dsh"}
    assert all(n.read(state / "integrations" / f"{h}.json")["paused"] for h in ("pi", "dsh"))
    assert m.install_status("pi", root=state)["paused"] is True
    m.pause(state, "pi", resume=True)
    assert n.read(state / "integrations" / "pi.json")["paused"] is False
    assert n.read(state / "integrations" / "dsh.json")["paused"] is True


def test_system_proxy_loopback_classification():
    socks = """<dictionary> {
  ExceptionsList : <array> {
    0 : *.local
    1 : 169.254/16
  }
  SOCKSEnable : 1
  SOCKSPort : 13659
  SOCKSProxy : 127.0.0.1
}"""
    status, detail = classify_scutil(socks)
    assert status == "action_needed" and "127.0.0.1 and localhost" in detail and "SOCKS" in detail
    fixed = socks.replace("    1 : 169.254/16", "    1 : 127.0.0.1\n    2 : localhost")
    assert classify_scutil(fixed)[0] == "ok"
    assert classify_scutil(socks.replace("    1 : 169.254/16", "    1 : 127.0.0.0/8\n    2 : localhost"))[0] == "ok"
    assert classify_scutil("<dictionary> {\n  ProxyAutoConfigEnable : 1\n}")[0] == "unknown"
    assert classify_scutil("<dictionary> {\n  HTTPEnable : 0\n}")[0] == "ok"


@posix
def test_doctor_starts_a_stopped_gateway_and_reports_the_model_route(tmp_path, monkeypatch):
    state, codex, location = install_codex(tmp_path, monkeypatch)
    started = []
    monkeypatch.setattr(n, "start", lambda root: started.append(root))
    monkeypatch.setattr("afu_context.doctor.system_proxy_loopback", lambda: ("ok", "no system proxy is enabled"))
    report = doctor(state, "codex")
    checks = {c["check"]: c for c in report["hosts"][0]["checks"]}
    assert started == [location]
    assert checks["gateway"]["status"] == "failed"     # start() was a stub: still not healthy
    assert checks["model_route"]["status"] == "failed"  # 127.0.0.1:9 is closed
    assert report["status"] == "failed" and "afuctx off" in report["next"]
    assert json.loads(json.dumps(report)) == report    # --json is plain data
    m.pause(state, "codex")
    report = doctor(state, "codex")
    assert [c["check"] for c in report["hosts"][0]["checks"]] == ["paused"]


@posix
def test_doctor_text_and_cli(tmp_path, monkeypatch, capsys):
    state, codex, location = install_codex(tmp_path, monkeypatch)
    monkeypatch.setattr("afu_context.doctor.system_proxy_loopback",
                        lambda: ("action_needed", "the system SOCKS proxy does not exempt 127.0.0.1 and localhost: add them"))
    assert m.main(["doctor", "codex", "--state", str(state)]) == 1
    out = capsys.readouterr().out
    assert "[TODO] the system SOCKS proxy does not exempt" in out and "codex:" in out


async def test_gateway_finds_a_new_route_after_repeated_failures():
    hits = []

    async def upstream(req):
        hits.append(1)
        return web.json_response({"status": "completed", "output": [], "usage": {"input_tokens": 1, "output_tokens": 1}})

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", upstream)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    good = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
    rows, searches = [], []
    proxy = None

    def reroute():
        searches.append(time.monotonic())
        proxy.upstream = good  # stands in for recording a working route
        return "direct"

    proxy = await LocalProxy(good, "responses", 200, log=lambda **r: rows.append(r), reroute=reroute).start()
    try:
        async with ClientSession() as c:
            async def send():
                async with c.post(proxy.url + "/responses", json={"model": "m", "input": []}) as r:
                    return r.status
            assert await send() == 200          # the route worked once
            proxy.upstream = "http://127.0.0.1:9"  # then the network changed
            for _ in range(proxy.REROUTE_AFTER):
                assert await send() == 502
            await asyncio.sleep(0.2)
            assert len(searches) == 1
            assert any(r["event"] == "network_reroute" for r in rows)
            assert await send() == 200
            # Within the cooldown a new run of failures does not search again.
            proxy.upstream = "http://127.0.0.1:9"
            for _ in range(proxy.REROUTE_AFTER):
                await send()
            await asyncio.sleep(0.2)
            assert len(searches) == 1
    finally:
        await proxy.close()
        await runner.cleanup()


async def test_answers_like_401_or_429_never_trigger_a_route_search():
    searches = []

    async def upstream(req):
        return web.json_response({"error": "rate"}, status=429)

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", upstream)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
    proxy = await LocalProxy(url, "responses", 200, reroute=lambda: searches.append(1)).start()
    try:
        async with ClientSession() as c:
            for _ in range(6):
                async with c.post(proxy.url + "/responses", json={"model": "m", "input": []}) as r:
                    assert r.status == 429
        assert searches == [] and proxy.route_failures == 0
        # A gateway that never reached the model does not search either (a setup problem).
        fresh = await LocalProxy("http://127.0.0.1:9", "responses", 200, reroute=lambda: searches.append(1)).start()
        try:
            async with ClientSession() as c:
                for _ in range(6):
                    async with c.post(fresh.url + "/responses", json={"model": "m", "input": []}) as r:
                        assert r.status == 502
            await asyncio.sleep(0.1)
            assert searches == []
        finally:
            await fresh.close()
    finally:
        await proxy.close()
        await runner.cleanup()


@posix
def test_remove_after_pause_restores_original_bytes_and_reinstall_is_active(tmp_path, monkeypatch):
    monkeypatch.setattr(n, "start", lambda root: None)
    state = Path(os.environ["AFU_STATE_DIR"])
    codex = tmp_path / "codex"
    codex.mkdir()
    original = 'model = "m"\n# my note\n[profiles.x]\nmodel = "y"\n'
    (codex / "config.toml").write_text(original)
    args = ["--config-dir", str(codex), "--state", str(state), "--no-autostart", "--upstream", "http://127.0.0.1:9"]
    assert m.main(["install", "codex", *args]) == 0
    m.pause(state, "codex")
    m.pause(state, "codex", resume=True)
    m.pause(state, "codex")
    assert m.main(["remove", "codex", "--config-dir", str(codex), "--state", str(state)]) == 0
    assert (codex / "config.toml").read_text() == original
    assert m.main(["install", "codex", *args]) == 0
    _, location, _ = m.native_location(state, "codex", str(codex))
    assert not (location / "paused").exists() and base_url(codex)


@posix
def test_resume_never_recreates_a_file_deleted_while_paused(tmp_path, monkeypatch):
    state, codex, location = install_codex(tmp_path, monkeypatch)
    m.pause(state, "codex")
    (codex / "config.toml").unlink()
    result = m.pause(state, "codex", resume=True)[0]
    assert not (codex / "config.toml").exists() and result["settings_conflicts_preserved"] == ["openai_base_url"]


def test_launcher_update_keeps_pi_paused_and_remove_clears_it(tmp_path, monkeypatch):
    from afu_context import local_cli
    adapter = tmp_path / "src/afu_host_integrations/pi/dist/index.js"
    adapter.parent.mkdir(parents=True)
    adapter.write_text("")
    monkeypatch.setattr(local_cli, "install_root", lambda: tmp_path)
    state = tmp_path / "state"
    assert m.main(["install", "pi", "--state", str(state)]) == 0
    m.pause(state, "pi")
    assert m.main(["install", "pi", "--state", str(state)]) == 0
    assert n.read(state / "integrations" / "pi.json")["paused"] is True
    assert m.main(["remove", "pi", "--state", str(state)]) == 0
    assert m.main(["install", "pi", "--state", str(state)]) == 0
    assert not n.read(state / "integrations" / "pi.json").get("paused")


def test_doctor_simulates_only_http_proxies():
    from afu_context.doctor import gateway_reachable
    ok, why = gateway_reachable({"port": 1, "capability": "x"}, {"ALL_PROXY": "socks5://127.0.0.1:1"})
    assert not ok and why == "URLError"  # tried directly, not through an unsupported SOCKS handler


async def test_websocket_connection_failures_count_toward_a_route_search():
    async def upstream(req):
        ws = web.WebSocketResponse()
        await ws.prepare(req)
        await ws.close()
        return ws

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", upstream)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    good = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
    searches = []
    proxy = await LocalProxy(good, "responses", 200, reroute=lambda: searches.append(1) or "direct").start()
    try:
        async with ClientSession() as c:
            async with c.ws_connect(proxy.url + "/responses") as ws:
                await ws.close()
            assert proxy.route_worked
            proxy.upstream = "http://127.0.0.1:9"
            for _ in range(proxy.REROUTE_AFTER):
                async with c.get(proxy.url + "/responses", headers={"Connection": "Upgrade", "Upgrade": "websocket",
                                 "Sec-WebSocket-Version": "13", "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ=="}) as r:
                    assert r.status == 426
        await asyncio.sleep(0.2)
        assert searches == [1]
    finally:
        await proxy.close()
        await runner.cleanup()


def _unreadable(path, monkeypatch):
    real = n.read

    def read(p, *a, **k):
        if Path(p) == path:
            raise PermissionError(13, "Permission denied", str(p))
        return real(p, *a, **k)
    monkeypatch.setattr(n, "read", read)


def test_doctor_reports_an_unreadable_record_instead_of_crashing(tmp_path, monkeypatch, capsys):
    record = tmp_path / "integrations" / "pi.json"
    n.write(record, {"host": "pi", "removed": False})
    _unreadable(record, monkeypatch)
    report = doctor(tmp_path)
    pi = next(h for h in report["hosts"] if h["host"] == "pi")
    assert pi["status"] == "failed" and pi["checks"][0]["check"] == "state_file"
    assert pi["checks"][0]["reason"] == "permission_denied"
    assert "integrations/pi.json" in pi["checks"][0]["detail"] and "chown" in pi["checks"][0]["detail"]
    assert str(tmp_path) not in pi["checks"][0]["detail"].split("Fix:")[0]
    assert m.main(["doctor", "--state", str(tmp_path)]) == 1
    assert "[FAIL] integrations/pi.json is not readable" in capsys.readouterr().out


def test_doctor_reports_a_damaged_codex_pointer(tmp_path):
    (tmp_path / "integrations").mkdir()
    (tmp_path / "integrations" / "codex-abc.json").write_text("{not json", encoding="utf-8")
    report = doctor(tmp_path)
    codex = next(h for h in report["hosts"] if h["host"] == "codex")
    assert codex["status"] == "failed" and codex["checks"][0]["reason"] == "unreadable"


def test_off_and_on_name_an_unreadable_host_and_still_change_the_others(tmp_path, monkeypatch, capsys):
    for host in ("pi", "dsh"):
        n.write(tmp_path / "integrations" / f"{host}.json", {"host": host, "removed": False})
    _unreadable(tmp_path / "integrations" / "pi.json", monkeypatch)
    assert m.main(["off", "--state", str(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert "pi: not changed:" in out and "dsh: paused" in out
    monkeypatch.undo()
    assert n.read(tmp_path / "integrations" / "dsh.json")["paused"] is True


def test_doctor_reports_records_owned_by_another_user(tmp_path, monkeypatch):
    n.write(tmp_path / "integrations" / "dsh.json", {"host": "dsh", "removed": False})
    monkeypatch.setattr(os, "getuid", lambda: os.stat(tmp_path).st_uid + 1)
    report = doctor(tmp_path)
    state = next(h for h in report["hosts"] if h["host"] == "state")
    assert state["status"] == "failed" and "integrations/dsh.json" in state["checks"][0]["detail"]


def test_refuses_to_run_under_sudo(monkeypatch, capsys):
    from afu_context import local_cli
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setenv("SUDO_USER", "someone")
    assert local_cli.main(["doctor"]) == 2
    assert "without sudo" in capsys.readouterr().err
    assert local_cli.main(["--version"]) == 0
