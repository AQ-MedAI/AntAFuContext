import json
import os
import sys
from pathlib import Path

import pytest

from afu_context import management as m
from afu_context import native_install as n
from afu_context import native_service
from afu_context.diagnostics import snapshot
from afu_context.local_proxy import session_tag

posix = pytest.mark.skipif(os.name == "nt", reason="POSIX native layout")


def installed(tmp_path, monkeypatch, host, **kwargs):
    monkeypatch.setattr(n, "start", lambda root: None)
    directory = tmp_path / "config"
    directory.mkdir(parents=True, exist_ok=True)
    config = directory / ("settings.json" if host == "claude" else "config.toml")
    if not config.exists():
        config.write_text("{}" if host == "claude" else 'model = "m"\n')
    root = tmp_path / "state/native" / host
    result = n.install(host, directory, root, upstream="http://127.0.0.1:9", **kwargs)
    return directory, root, result


@posix
@pytest.mark.parametrize("host", ["claude", "codex"])
def test_refused_login_service_falls_back_to_hook_startup(tmp_path, monkeypatch, host):
    def refuse(root, home=None):
        raise native_service.ServiceBlocked("denied")

    monkeypatch.setattr(native_service, "register", refuse)
    directory, root, result = installed(tmp_path, monkeypatch, host, autostart=True)
    assert result["installed"] and result["startup"] == "hooks"
    receipt = n.read(root / "install.json")
    assert receipt["startup"] == "hooks"
    hooks = n.read(directory / ("settings.json" if host == "claude" else "hooks.json"))["hooks"]
    assert receipt["hook"] in hooks["SessionStart"] and n.owned_hook(receipt, "UserPromptSubmit") in hooks["UserPromptSubmit"]
    assert not (root / "autostart.json").exists()
    notices = m.install_notices(host, result)
    assert any("refused by system policy" in line for line in notices)


@posix
def test_denied_plist_write_is_reported_as_blocked(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(os, "getuid", lambda: 1000, raising=False)
    monkeypatch.setattr(native_service.subprocess, "run", lambda *a, **k: None)

    def deny(path, text):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(n, "atomic", deny)
    with pytest.raises(native_service.ServiceBlocked):
        native_service.register(tmp_path / "state", home=tmp_path)


@posix
def test_other_registration_errors_still_fail_install(tmp_path, monkeypatch):
    def broken(root, home=None):
        raise ValueError("service file already exists; reconcile before reinstalling")

    monkeypatch.setattr(native_service, "register", broken)
    monkeypatch.setattr(native_service, "unload", lambda root: None)
    with pytest.raises(ValueError, match="already exists"):
        installed(tmp_path, monkeypatch, "claude", autostart=True)
    assert not (tmp_path / "state/native/claude/install.json").exists()


@posix
def test_network_settings_recorded_and_adopted(tmp_path, monkeypatch):
    root = tmp_path / "state"
    root.mkdir()
    assert not n.remember_network(root, {"PATH": "/bin"})
    assert not (root / "network-env.json").exists()
    proxy = {"HTTPS_PROXY": "http://127.0.0.1:13659", "NO_PROXY": "localhost"}
    assert n.remember_network(root, proxy)
    assert n.read(root / "network-env.json") == proxy
    # A shell without proxy variables never erases what a host recorded.
    assert not n.remember_network(root, {})
    assert n.read(root / "network-env.json") == proxy
    for key in n.NETWORK_ENV:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(n, "_OWN_NETWORK_ENV", None)
    n.apply_network(root)
    assert os.environ["HTTPS_PROXY"] == "http://127.0.0.1:13659"
    n.write(root / "network-env.json", {"HTTPS_PROXY": "http://127.0.0.1:7000"})
    n.apply_network(root)
    assert os.environ["HTTPS_PROXY"] == "http://127.0.0.1:7000" and "NO_PROXY" not in os.environ


@posix
def test_gateway_started_with_proxy_keeps_its_own(tmp_path, monkeypatch):
    root = tmp_path / "state"
    n.write(root / "network-env.json", {"HTTPS_PROXY": "http://recorded"})
    monkeypatch.setenv("HTTPS_PROXY", "http://own")
    monkeypatch.setattr(n, "_OWN_NETWORK_ENV", None)
    n.apply_network(root)
    assert os.environ["HTTPS_PROXY"] == "http://own"


@posix
def test_install_records_proxy_and_upgrade_inherits_it(tmp_path, monkeypatch):
    for key in n.NETWORK_ENV:
        if key.lower() in n.PROXY_VARS:
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:13659")
    directory, root, _ = installed(tmp_path, monkeypatch, "codex", autostart=False)
    assert n.read(root / "network-env.json")["HTTPS_PROXY"] == "http://127.0.0.1:13659"
    monkeypatch.delenv("HTTPS_PROXY")
    new = root.with_name("codex-generation-x")
    n.install("codex", directory, new, upstream="http://127.0.0.1:9", autostart=False, previous_root=root)
    assert n.read(new / "network-env.json")["HTTPS_PROXY"] == "http://127.0.0.1:13659"


@posix
@pytest.mark.parametrize("host,relative,name", [
    ("claude", "commands/afuctx/status.md", "/afuctx:status"),
    ("codex", "skills/afuctx-status/SKILL.md", "$afuctx-status"),
])
def test_status_slash_command_installed_and_removed(tmp_path, monkeypatch, host, relative, name):
    directory, root, result = installed(tmp_path, monkeypatch, host, autostart=False)
    command = directory / relative
    assert result["status_command"] == name and command.is_file()
    text = command.read_text()
    assert n.COMMAND_MARKER in text and "status" in text and "--brief" in text
    ui = command.parent.parent / ("afuctx/dashboard.md" if host == "claude" else "afuctx-dashboard/SKILL.md")
    assert ui.is_file() and " ui --state " in ui.read_text()
    assert result["ui_command"] == ("/afuctx:dashboard" if host == "claude" else "$afuctx-dashboard")
    assert str(tmp_path / "state") in text
    if host == "claude":
        assert "${CLAUDE_SESSION_ID}" in text and text.lstrip().startswith("---")
    with n.lock(root):
        n.remove_locked(root)
    assert not command.exists() and not ui.exists()
    # Only directories AFU created are removed.
    assert not (directory / relative.split("/")[0]).exists()
    assert (directory / ("settings.json" if host == "claude" else "config.toml")).exists()


@posix
def test_user_command_with_same_name_is_preserved(tmp_path, monkeypatch):
    directory = tmp_path / "config"
    own = directory / "commands/afuctx/status.md"
    own.parent.mkdir(parents=True)
    own.write_text("my own command\n")
    _, root, result = installed(tmp_path, monkeypatch, "claude", autostart=False)
    assert result["status_command"] is None and own.read_text() == "my own command\n"
    with n.lock(root):
        n.remove_locked(root)
    assert own.read_text() == "my own command\n"


@posix
def test_edited_command_survives_remove(tmp_path, monkeypatch):
    directory, root, _ = installed(tmp_path, monkeypatch, "codex", autostart=False)
    command = directory / "skills/afuctx-status/SKILL.md"
    command.write_text(command.read_text() + "my note\n")
    with n.lock(root):
        n.remove_locked(root)
    assert command.read_text().endswith("my note\n")


def rows(*events):
    base = {"host": "codex", "session": "s1", "time": "2026-11-05T00:00:00+00:00"}
    return [{**base, **e} for e in events]


def test_brief_reports_progress_toward_threshold():
    result = snapshot(events=rows(
        {"event": "request_observed", "threshold": 100000, "host_session": session_tag("abc")},
        {"event": "request_receipt", "upstream_success": True, "input_tokens": 45000, "request_scope": "host_session"},
    ))
    s = result["sessions"][0]
    assert (s["latest_input_tokens"], s["threshold"]) == (45000, 100000)
    line = m.session_line(s)
    assert "below threshold" in line and "45.0K / threshold 100.0K (45%)" in line
    result["installations"] = [{"host": "codex", "installed": True, "healthy": True, "startup_mode": "hooks"}]
    text = m.brief(result, session="abc")
    assert "starts with host sessions" in text and "45%" in text
    assert "no AFU requests recorded yet" in m.brief(result, session="other")


def test_brief_uses_heartbeat_threshold_and_flags_unreachable_upstream():
    result = snapshot(events=rows(
        {"event": "request_observed", "threshold": 0},
        {"event": "runtime_heartbeat", "context_window": 200000, "threshold": 100000},
        {"event": "request_receipt", "upstream_success": False, "reason": "transport_error", "request_scope": "host_session"},
        {"event": "request_receipt", "upstream_success": False, "reason": "transport_error", "request_scope": "host_session"},
    ))
    line = m.session_line(result["sessions"][0])
    assert "threshold 100.0K" in line and "afuctx repair codex --network" in line


def test_brief_applied_stage():
    result = snapshot(events=rows(
        {"event": "request_observed", "threshold": 1000},
        {"event": "request_receipt", "upstream_success": True, "applied": True, "input_tokens": 600, "request_scope": "host_session"},
    ))
    assert "compaction applied" in m.session_line(result["sessions"][0])


def test_brief_session_picks_main_chat_and_reports_summary_failure():
    tag = session_tag("conversation")
    chat = [{"event": "request_observed", "threshold": 4000, "host_session": tag, "session": "main"},
            {"event": "request_receipt", "upstream_success": True, "input_tokens": 5000, "request_scope": "host_session", "session": "main"}] * 3
    side = [{"event": "request_observed", "threshold": 4000, "host_session": tag, "session": "side"}]
    failed = [{"event": "summary_started", "session": "main"},
              {"event": "summary_failed", "http_status": 400, "session": "main"},
              {"event": "request_receipt", "upstream_success": False, "http_status": 400, "request_scope": "host_session", "session": "main"}]
    result = snapshot(events=rows(*chat, *failed, *side))
    result["installations"] = []
    text = m.brief(result, session="conversation")
    assert text.startswith("this session: codex main:") and "side" not in text
    assert "last summary failed (HTTP 400)" in text and "last request failed (HTTP 400)" in text


@posix
def test_codex_hook_trust_detection(tmp_path, monkeypatch):
    from afu_context import codex_trust
    # Automatic trust is the default: both AFU hooks run without a prompt.
    directory, root, _ = installed(tmp_path / "auto", monkeypatch, "codex", autostart=False)
    receipt = n.read(root / "install.json")
    assert m.codex_hook_trust(receipt) == "trusted"
    assert set(receipt["hook_trust"]) and all(v.startswith("sha256:") for v in receipt["hook_trust"].values())
    # With automatic trust disabled the user must trust them in Codex, and is told so.
    monkeypatch.setenv("AFU_CODEX_TRUST_HOOKS", "0")
    directory, root, result = installed(tmp_path / "manual", monkeypatch, "codex", autostart=False)
    receipt = n.read(root / "install.json")
    assert receipt["hook_trust"] == {} and result["hook_trust_required"]
    assert any("ACTION NEEDED" in line and "Trust all and continue" in line for line in m.install_notices("codex", result))
    assert m.codex_hook_trust(receipt) == "not_trusted"
    status = m.startup_status(root, receipt, "codex")
    assert status["hook_trust"] == "not_trusted" and "trust the hooks" in status["startup_help"]
    hooks = n.read(directory / "hooks.json")
    config = n.read(directory / "config.toml")
    hooks_file = str(directory / "hooks.json")
    # A stale entry (trusted for an older version of the hook) needs review.
    stale = {k: {"trusted_hash": "sha256:old"} for k in codex_trust.owned_entries(hooks_file, hooks, receipt["hook"], ("SessionStart",))}
    stale.update({k: {"trusted_hash": v} for k, v in codex_trust.owned_entries(hooks_file, hooks, receipt["prompt_hook"], ("UserPromptSubmit",)).items()})
    config["hooks"] = {"state": stale}
    n.write(directory / "config.toml", config)
    assert m.codex_hook_trust(receipt) == "needs_review"
    codex_trust.add(config, codex_trust.owned_entries(hooks_file, hooks, receipt["hook"], ("SessionStart",)))
    n.write(directory / "config.toml", config)
    assert m.codex_hook_trust(receipt) == "trusted"


@posix
def test_status_brief_cli(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AFU_STATE_DIR", str(tmp_path / "state"))
    assert m.main(["status", "codex", "--brief", "--state", str(tmp_path / "state")]) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0] == "codex: not installed"
    assert "{" not in out


@posix
def test_codex_legacy_prompt_replaced_by_skill(tmp_path, monkeypatch):
    directory = tmp_path / "config"
    legacy = directory / "prompts/afu-status.md"
    legacy.parent.mkdir(parents=True)
    legacy.write_text(n.COMMAND_MARKER + "\n`python -m afu_context.local_cli status codex --brief`\n")
    (directory / "prompts/feedback.md").write_text("mine\n")
    _, root, result = installed(tmp_path, monkeypatch, "codex", autostart=False)
    assert result["status_command"] == "$afuctx-status"
    assert not legacy.exists() and (directory / "prompts/feedback.md").exists()
    skill = (directory / "skills/afuctx-status/SKILL.md").read_text()
    assert skill.startswith("---\nname: afuctx-status\n") and "--brief" in skill


def test_estimate_shows_context_before_first_reply():
    result = snapshot(events=rows(
        {"event": "request_observed", "threshold": 136000, "context_window": 272000, "estimated_input_tokens": 18000},
    ))
    line = m.session_line(result["sessions"][0])
    assert "context ~18.0K / threshold 136.0K (13%)" in line
    result = snapshot(events=rows(
        {"event": "request_observed", "threshold": 136000, "estimated_input_tokens": 18000},
        {"event": "request_receipt", "upstream_success": True, "input_tokens": 17130, "request_scope": "host_session"},
    ))
    assert "context 17.1K / threshold" in m.session_line(result["sessions"][0])


def test_gateway_process_state_when_probe_is_blocked(tmp_path):
    assert m.gateway_process(tmp_path) == "not_running"
    (tmp_path / "pid").write_text(str(os.getpid()))
    assert m.gateway_process(tmp_path) == "running"
    (tmp_path / "pid").write_text("999999999")
    assert m.gateway_process(tmp_path) == "not_running"
    result = {"installations": [{"host": "codex", "installed": True, "healthy": False, "gateway_process": "running"}], "sessions": []}
    assert m.brief(result).startswith("codex: installed, running")
    result["installations"][0]["gateway_process"] = "not_running"
    assert "gateway not running" in m.brief(result)


async def test_observed_request_carries_known_window_and_estimate(tmp_path):
    from aiohttp import ClientSession, web
    from afu_context.local_proxy import LocalProxy

    async def upstream(req):
        return web.json_response({"status": "completed", "output": []})

    app = web.Application(); app.router.add_route("*", "/{p:.*}", upstream)
    runner = web.AppRunner(app); await runner.setup(); site = web.TCPSite(runner, "127.0.0.1", 0); await site.start()
    port = site._server.sockets[0].getsockname()[1]
    cache = tmp_path / "models_cache.json"
    cache.write_text(json.dumps({"models": [{"slug": "gpt-x", "context_window": 272000}]}))
    rows_ = []
    proxy = await LocalProxy(f"http://127.0.0.1:{port}", "responses", None, log=lambda **r: rows_.append(r), host_catalog=cache).start()
    try:
        body = {"model": "gpt-x", "input": [{"role": "user", "content": "x" * 4000}]}
        async with ClientSession() as c:
            async with c.post(proxy.url + "/responses", json=body, headers={"session-id": "s"}) as r:
                await r.read()
        observed = next(r for r in rows_ if r["event"] == "request_observed")
        assert observed["context_window"] == 272000 and observed["threshold"] == 163200
        assert 900 < observed["estimated_input_tokens"] < 1200
    finally:
        await proxy.close(); await runner.cleanup()


def test_codex_skill_scopes_status_to_this_conversation(tmp_path, monkeypatch):
    directory, root, _ = installed(tmp_path, monkeypatch, "codex", autostart=False)
    text = (directory / "skills/afuctx-status/SKILL.md").read_text()
    assert ('"$env:CODEX_THREAD_ID"' if os.name == "nt" else '--session "$CODEX_THREAD_ID"') in text


def test_brief_marks_this_session_and_falls_back_without_id():
    tag = session_tag("thread-1")
    result = snapshot(events=rows(
        {"event": "request_observed", "threshold": 1000, "host_session": tag, "session": "mine"},
        {"event": "request_observed", "threshold": 1000, "host_session": session_tag("other"), "session": "other"},
    ))
    result["installations"] = []
    only = m.brief(result, session="thread-1")
    assert only.startswith("this session: codex mine") and "other" not in only
    # An empty id (host did not export it) lists recent sessions instead.
    assert "mine" in m.brief(result, session="") and "other" in m.brief(result, session="")


def test_visible_token_estimate_skips_encrypted_and_image_payloads():
    from afu_context.local_proxy import visible_tokens_estimate

    text = {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "x" * 4000}]}
    opaque = [{"type": "compaction", "encrypted_content": "e" * 400000},
              {"type": "reasoning", "encrypted_content": "e" * 400000},
              {"type": "message", "role": "user", "content": [{"type": "input_image", "image_url": "data:" + "i" * 400000}]}]
    assert 990 < visible_tokens_estimate({"input": [text, *opaque]}) < 1100


def test_brief_prefers_newest_gateway_generation_after_upgrade():
    tag = session_tag("thread")
    old = [{"event": "request_observed", "threshold": 136000, "host_session": tag, "session": "oldgen",
            "time": "2026-11-05T13:54:%02d+00:00" % i} for i in range(40)]
    new = [{"event": "request_observed", "threshold": 136000, "host_session": tag, "session": "newgen",
            "time": "2026-11-05T14:01:0%d+00:00" % i} for i in range(5)]
    side = [{"event": "request_observed", "threshold": 136000, "host_session": tag, "session": "side",
             "time": "2026-11-05T14:00:50+00:00"}]
    rows_ = [{"host": "codex", **r} for r in old + side + new]
    result = snapshot(events=rows_)
    result["installations"] = []
    text = m.brief(result, session="thread")
    assert "codex newgen:" in text and "oldgen" not in text and "side" not in text


def test_brief_explains_history_that_cannot_be_compacted():
    result = snapshot(events=rows(
        {"event": "request_observed", "threshold": 1000},
        {"event": "request_receipt", "upstream_success": True, "input_tokens": 1500, "request_scope": "host_session"},
        {"event": "summary_skipped", "reason": "no_safe_history_prefix"},
    ))
    assert "cannot be compacted safely" in m.session_line(result["sessions"][0])


@posix
def test_afu_shortcut_folder_created_and_path_hint(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(m.Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("PATH", "/usr/bin")
    # No ~/.local/bin (new Linux machines, servers, containers): created and written.
    result = m.install_shortcut(tmp_path / "state")
    assert result["written"] == ["afuctx-admin", "afuctx"] and result["on_path"] is False
    assert os.access(home / ".local/bin/afuctx", os.X_OK)
    notes = m.shortcut_notes(result)
    assert len(notes) == 1 and "not on PATH" in notes[0] and 'export PATH="$HOME/.local/bin:$PATH"' in notes[0]
    monkeypatch.setenv("PATH", str(home / ".local/bin") + ":/usr/bin")
    result = m.install_shortcut(tmp_path / "state")
    assert result["on_path"] is True
    assert m.shortcut_notes(result) == ["open the dashboard any time with: afuctx dashboard   (status: afuctx status, help: afuctx --help)"]
    # A command the user owns is kept and the installer says so.
    m.remove_shortcut()
    (home / ".local/bin/afuctx").write_text("#!/bin/sh\necho mine\n")
    result = m.install_shortcut(tmp_path / "state")
    assert result["kept_existing"] == ["afuctx"] and "mine" in (home / ".local/bin/afuctx").read_text()
    assert any("belongs to another program" in n for n in m.shortcut_notes(result))
    assert m.shortcut_notes(None) == []


@posix
def test_afuctx_for_pi_and_kept_until_every_host_is_removed(tmp_path, monkeypatch):
    import importlib.util
    import sys as _sys
    home = Path(os.environ["HOME"])
    state = home / ".local/share/afu-context"
    monkeypatch.setenv("PATH", str(home / ".local/bin") + ":/usr/bin")
    shortcut = home / ".local/bin/afuctx"
    # Pi registers through host-autoload; its adapter and release are fixtures.
    platform = tmp_path / "platform"
    (platform / "src/afu_host_integrations/pi/dist").mkdir(parents=True)
    (platform / "src/afu_host_integrations/pi/dist/index.js").write_text("export default () => {};\n")
    (platform / "release.json").write_text(json.dumps({"build": "b", "version": "0"}))
    monkeypatch.setenv("AFU_INSTALL_ROOT", str(platform))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(home / ".pi/agent"))
    spec = importlib.util.spec_from_file_location("host_autoload_sc", Path(__file__).parents[1] / "packaging/host-autoload.py")
    ha = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ha)
    def autoload(*argv):
        monkeypatch.setattr(_sys, "argv", ["host-autoload.py", *argv, "--state", str(state)])
        ha.main()
    autoload("install", "pi")
    assert shortcut.is_file()
    # Codex installed too; removing it keeps afuctx while Pi is still installed.
    monkeypatch.setattr(n, "start", lambda root: None)
    codex = home / ".codex"
    codex.mkdir()
    assert m.main(["install", "codex", "--config-dir", str(codex), "--state", str(state), "--no-autostart",
                   "--upstream", "http://127.0.0.1:9"]) == 0
    assert m.main(["remove", "codex", "--config-dir", str(codex), "--state", str(state)]) == 0
    assert shortcut.is_file()
    autoload("remove", "pi")
    assert not shortcut.exists()


@posix
def test_afu_shortcut_on_path_only_when_safe(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".local/bin").mkdir(parents=True)
    monkeypatch.setattr(m.Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("PATH", str(home / ".local/bin") + ":/usr/bin")
    # Shortcuts written by AFU before 0.1.12 are replaced by the afuctx names.
    (home / ".local/bin/afu-ctx-admin").write_text("#!/bin/sh\n# Managed by AFU Context; removed by `afu remove`.\n")
    result = m.install_shortcut(tmp_path / "state")
    path = str(home / ".local/bin/afuctx-admin")
    admin = (home / ".local/bin/afuctx-admin").read_text()
    status = (home / ".local/bin/afuctx").read_text()
    assert "afuctx-admin" in result["written"] and m.SHORTCUT_MARKER in admin and "local_cli ui --state" in admin
    assert "status --brief" in status and "dashboard|ui|admin)" in status and "--version" in status and "--help" in status
    assert os.access(path, os.X_OK) and not (home / ".local/bin/afu-ctx-admin").exists()
    assert m.remove_shortcut() and not any((home / ".local/bin" / n).exists() for n in m.SHORTCUT_NAMES)
    (home / ".local/bin/afuctx").write_text("#!/bin/sh\necho mine\n")
    (home / ".local/bin/afu").write_text("#!/bin/sh\necho also mine\n")
    assert "afuctx-admin" in m.install_shortcut(tmp_path / "state")["written"]  # dashboard command still added
    assert "mine" in (home / ".local/bin/afuctx").read_text()  # user's own command wins
    m.remove_shortcut()
    assert "mine" in (home / ".local/bin/afuctx").read_text()
    assert "also mine" in (home / ".local/bin/afu").read_text()


def test_afuctx_help_and_version(capsys):
    from afu_context.local_cli import main
    assert main(["--version"]) == 0 and capsys.readouterr().out.strip()
    assert main(["--help"]) == 0
    out = capsys.readouterr().out
    assert "afuctx dashboard" in out and "afuctx --version" in out and "install" in out


async def test_dashboard_idle_exit_waits_for_quiet_period(monkeypatch):
    import asyncio
    from afu_context import dashboard

    loop = asyncio.get_running_loop()
    clock = {"now": 0.0}
    monkeypatch.setattr(loop, "time", lambda: clock["now"])

    async def fast_sleep(seconds):
        clock["now"] += seconds

    monkeypatch.setattr(dashboard.asyncio, "sleep", fast_sleep)
    activity = {"last": 0.0}
    await dashboard.idle_until_quiet(activity, 30)
    assert clock["now"] >= 30 * 60


@posix
@pytest.mark.parametrize("host,old_rel,new_rel", [
    ("claude", "commands/afu/ctx-admin.md", "commands/afuctx/dashboard.md"),
    ("codex", "skills/afu-ctx-admin/SKILL.md", "skills/afuctx-dashboard/SKILL.md"),
])
def test_upgrade_renames_dashboard_command(tmp_path, monkeypatch, host, old_rel, new_rel):
    directory, root, _ = installed(tmp_path, monkeypatch, host, autostart=False)
    old = directory / old_rel
    old.parent.mkdir(parents=True, exist_ok=True)
    text = n.COMMAND_MARKER + "\nold ui command\n"
    old.write_text(text)
    receipt = n.read(root / "install.json")
    import hashlib
    receipt["ui_command"] = {"path": str(old), "digest": hashlib.sha256(text.encode()).hexdigest(), "created_dirs": [str(old.parent)] if host == "codex" else []}
    n.write(root / "install.json", receipt)
    new = root.with_name(root.name + "-gen2")
    n.install(host, directory, new, upstream="http://127.0.0.1:9", autostart=False, previous_root=root)
    assert not old.exists() and (directory / new_rel).is_file()
    if host == "codex":
        assert not old.parent.exists()


@posix
@pytest.mark.parametrize("pkg_name,release_tag,expected", [
    ("antafucontext", "beta", "antafucontext@beta"),
    ("antafucontext", None, "antafucontext@latest"),
    ("afucontext", "beta", "afucontext@beta"),
    (None, None, "antafucontext@beta"),
])
def test_afuctx_install_update_and_remove_run_the_npm_package(tmp_path, monkeypatch, pkg_name, release_tag, expected):
    """Installed shims stay on their release channel and default to antafucontext@beta without a manifest."""
    import subprocess
    if pkg_name is not None:
        manifest = {"name": pkg_name}
        if release_tag:
            manifest["dist_tag"] = release_tag
        (tmp_path / "release.json").write_text(json.dumps(manifest))
    monkeypatch.setenv("AFU_INSTALL_ROOT", str(tmp_path))
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(m.Path, "home", classmethod(lambda cls: home))
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "npx").write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
    (fake / "npx").chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake}:{home / '.local/bin'}:/usr/bin:/bin")
    m.install_shortcut(tmp_path / "state")
    for args in (["install", "dsh", "--profile", "web"], ["update"], ["remove", "codex"], ["upgrade", "pi"]):
        out = subprocess.run([str(home / ".local/bin/afuctx"), *args], capture_output=True, text=True, check=True).stdout
        assert out.split() == ["--yes", "--registry=https://registry.npmjs.org", expected, *args]


@posix
def test_legacy_and_current_owned_markers_upgrade_and_remove_cleanly(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".local/bin").mkdir(parents=True)
    monkeypatch.setattr(m.Path, "home", classmethod(lambda cls: home))
    # Legacy AFU Context shortcut is recognized and upgraded in place.
    (home / ".local/bin/afuctx").write_text("#!/bin/sh\n# Managed by AFU Context; removed by `afuctx remove`.\necho old\n")
    res = m.install_shortcut(tmp_path / "state")
    assert "afuctx" in res["written"] and m.SHORTCUT_MARKER in (home / ".local/bin/afuctx").read_text()
    assert m.remove_shortcut() and not (home / ".local/bin/afuctx").exists()

    # Legacy AFU Context slash command file is recognized and upgraded in place.
    claude_dir = tmp_path / "claude"
    cmd_path = n.status_command_file("claude", claude_dir, "status")
    cmd_path.parent.mkdir(parents=True)
    cmd_path.write_text("<!-- Managed by AFU Context; removed by `afuctx remove`. -->\nold status\n")
    rec = n.install_status_command("claude", claude_dir, tmp_path / "state", kind="status")
    assert rec is not None and n.COMMAND_MARKER in cmd_path.read_text()
    n.remove_status_command(rec)
    assert not cmd_path.exists()
