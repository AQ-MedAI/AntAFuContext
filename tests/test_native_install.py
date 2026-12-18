import asyncio
import json
import os
import signal

import pytest
from aiohttp import ClientSession
from test_local_proxy import serve

from afu_context.native_install import (
    codex_artifact_store,
    healthy,
    install,
    read,
    remove_codex_artifact_store,
    remove_locked,
    start,
    url,
    write,
)


def cleanup(root):
    pidfile = root / "pid"
    if pidfile.exists():
        # Test-owned daemon under a unique temporary root, never global processes.
        try:
            os.kill(int(pidfile.read_text(encoding="utf-8")), signal.SIGTERM)
        except ProcessLookupError:
            pass


@pytest.mark.parametrize("host", ["claude", "codex"])
async def test_native_install_reuse_restart_restore_and_live_passthrough(
    tmp_path, host
):
    async def upstream(req):
        return __import__("aiohttp").web.json_response({"ok": True})

    directory, root = tmp_path / "config", tmp_path / "state"
    config = directory / ("settings.json" if host == "claude" else "config.toml")
    initial = (
        {
            "unrelated": "keep",
            "hooks": {
                "SessionStart": [
                    {"hooks": [{"type": "command", "command": "echo existing"}]}
                ]
            },
        }
        if host == "claude"
        else {"model": "my-model"}
    )
    write(config, initial)
    auth = directory / "auth.json"
    auth.write_text('{"fixture":"do not edit"}', encoding="utf-8")
    try:
        async with serve(upstream) as remote:
            result = await asyncio.to_thread(
                install, host, directory, root, upstream=remote
            )
            assert result["installed"]
            first = (root / "pid").read_text(encoding="utf-8")
            again = await asyncio.to_thread(install, host, directory, root)
            assert again["reused"] and (root / "pid").read_text(encoding="utf-8") == first
            assert auth.read_text(encoding="utf-8") == '{"fixture":"do not edit"}'
            cleanup(root)
            for _ in range(50):
                if not await asyncio.to_thread(healthy, read(root / "service.json")):
                    break
                await asyncio.sleep(0.05)
            await asyncio.to_thread(start, root)
            assert (root / "pid").read_text(encoding="utf-8") != first
            tree = read(config)
            tree["later_user_setting"] = "preserve"
            write(config, tree)
            if host == "codex" and os.name == "posix":
                cached = codex_artifact_store(root)
                cached.parent.mkdir(mode=0o700, exist_ok=True)
                cached.touch(mode=0o600)
            result = remove_locked(root)
            assert not result["settings_conflicts_preserved"]
            if host == "codex" and os.name == "posix":
                assert result["summary_cache_removed"] and not cached.parent.exists()
            restored = read(config)
            assert restored["later_user_setting"] == "preserve"
            for key, value in initial.items():
                if key != "hooks":
                    assert restored[key] == value
            if host == "claude":
                assert (
                    restored["hooks"]["SessionStart"]
                    == initial["hooks"]["SessionStart"]
                )
                assert "env" not in restored  # AFU created it; removal drops it again.
            else:
                assert "model_provider" not in restored and "openai_base_url" not in restored
            async with ClientSession() as c:  # noqa: SIM117 -- retain explicit response lifetime
                async with c.get(url(read(root / "service.json")) + "/anything") as r:
                    assert await r.json() == {"ok": True}
            assert auth.read_text(encoding="utf-8") == '{"fixture":"do not edit"}'
    finally:
        cleanup(root)


@pytest.mark.skipif(os.name != "posix", reason="private POSIX Codex cache")
def test_codex_summary_cache_is_shared_only_within_one_profile(tmp_path):
    root = tmp_path / "native" / "codex-profile"
    upgrade = root.with_name(root.name + "-generation-0123456789ab")
    other = root.with_name(root.name + "-generation-custom")
    path = codex_artifact_store(root)
    assert path == codex_artifact_store(upgrade)
    assert path != codex_artifact_store(other)
    path.parent.mkdir(parents=True, mode=0o700)
    path.touch(mode=0o600)
    unrelated = codex_artifact_store(other)
    unrelated.parent.mkdir(mode=0o700)
    unrelated.write_bytes(b"separate profile")
    from afu_context.garbage_collect import collect

    assert not any(r["kind"] == "gateway" for r in collect(tmp_path, dry_run=True))
    assert remove_codex_artifact_store(upgrade)
    assert not path.parent.exists()
    assert unrelated.read_bytes() == b"separate profile"
    path.parent.symlink_to(unrelated.parent, target_is_directory=True)
    assert not remove_codex_artifact_store(root)
    assert unrelated.read_bytes() == b"separate profile"


@pytest.mark.skipif(os.name != "posix", reason="private POSIX Codex cache")
def test_removing_retired_generation_keeps_current_summary_cache(tmp_path, monkeypatch):
    from afu_context import native_install, native_service

    directory, profile = native_install.default_paths("codex", tmp_path / "config")
    root = tmp_path / "native" / profile.name
    current = root.with_name(root.name + "-generation-a0123456789b")
    write(tmp_path / "integrations" / (profile.name + ".json"), {"location": current.name})
    write(root / "install.json", {"host": "codex", "directory": str(directory),
                                  "changes": [], "hooks_file": str(directory / "hooks.json")})
    cached = codex_artifact_store(current)
    cached.parent.mkdir(mode=0o700)
    cached.touch(mode=0o600)
    monkeypatch.setattr(native_service, "disable", lambda _: None)
    assert remove_locked(root)["removed"]
    assert cached.exists()


async def test_remove_preserves_user_changed_route_and_hooks(tmp_path):
    directory, root = tmp_path / "config", tmp_path / "state"
    try:
        await asyncio.to_thread(
            install, "claude", directory, root, upstream="http://127.0.0.1:9"
        )
        config = directory / "settings.json"
        tree = read(config)
        tree["env"]["ANTHROPIC_BASE_URL"] = "https://example.invalid/user-edited"
        extra = {"hooks": [{"type": "command", "command": "echo later"}]}
        tree["hooks"]["SessionStart"].append(extra)
        write(config, tree)
        result = remove_locked(root)
        assert result["settings_conflicts_preserved"] == ["env.ANTHROPIC_BASE_URL"]
        assert (
            read(config)["env"]["ANTHROPIC_BASE_URL"]
            == "https://example.invalid/user-edited"
        )
        assert read(config)["hooks"]["SessionStart"] == [extra]
    finally:
        cleanup(root)


def test_custom_provider_is_not_overwritten(tmp_path):
    directory, root = tmp_path / "config", tmp_path / "state"
    config = directory / "config.toml"
    write(config, {"model_provider": "existing"})
    before = config.read_bytes()
    expected = "custom provider"
    with pytest.raises(ValueError, match=expected):
        install("codex", directory, root)
    assert config.read_bytes() == before
    assert not (root / "service.json").exists()


def test_user_service_platform_specs(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "getuid", lambda: 1000, raising=False)
    import plistlib

    from afu_context.native_service import specification

    root = tmp_path / 'space % " and $dir'
    path, content, command, disable = specification(
        root, system="darwin", home=tmp_path
    )
    data = plistlib.loads(content.encode())
    assert data["ProgramArguments"][-1] == str(root)
    assert data["KeepAlive"] == {"SuccessfulExit": False} and command[1] == "bootstrap"
    assert disable[1] == "disable"  # Never stop other live clients on removal.
    path, content, command, disable = specification(root, system="linux", home=tmp_path)
    assert path.parent == tmp_path / ".config/systemd/user"
    assert "%%" in content and "$$dir" in content and '\\"' in content
    assert command[:3] == ["systemctl", "--user", "enable"]
    assert disable[:3] == ["systemctl", "--user", "disable"]


async def test_simultaneous_installs_share_one_daemon(tmp_path):
    directory, root = tmp_path / "config", tmp_path / "state"
    try:
        results = await asyncio.gather(
            *[
                asyncio.to_thread(
                    install, "claude", directory, root, upstream="http://127.0.0.1:9"
                )
                for _ in range(3)
            ]
        )
        assert sum(r.get("reused", False) for r in results) == 2
        assert len(read(directory / "settings.json")["hooks"]["SessionStart"]) == 1
    finally:
        cleanup(root)


def test_service_identity_normalizes_path_aliases(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "getuid", lambda: 1000, raising=False)
    from afu_context.native_service import specification

    first = specification(tmp_path / "state", system="darwin", home=tmp_path)
    second = specification(tmp_path / "unused/../state", system="darwin", home=tmp_path)
    assert first == second


def test_install_waits_for_cold_service_before_changing_route(tmp_path, monkeypatch):
    from afu_context import native_install, native_service

    elapsed = [0.0]
    config = tmp_path / "config/settings.json"
    write(
        config,
        {"env": {"ANTHROPIC_BASE_URL": "https://api.anthropic.com"}, "keep": True},
    )
    monkeypatch.setattr(native_install.time, "monotonic", lambda: elapsed[0])
    monkeypatch.setattr(
        native_install.time,
        "sleep",
        lambda seconds: elapsed.__setitem__(0, elapsed[0] + seconds),
    )
    monkeypatch.setattr(native_service, "register", lambda root, home=None: None)

    def ready(_):
        assert read(config)["env"]["ANTHROPIC_BASE_URL"] == "https://api.anthropic.com"
        return elapsed[0] >= 7

    monkeypatch.setattr(native_install, "healthy", ready)
    result = install("claude", config.parent, tmp_path / "state", autostart=True)
    assert result["installed"] and 7 <= elapsed[0] < 8
    assert read(config)["env"]["ANTHROPIC_BASE_URL"].startswith("http://127.0.0.1:")
    assert read(config)["keep"]


def test_install_timeout_preserves_original_route(tmp_path, monkeypatch):
    from afu_context import native_install, native_service

    elapsed = [0.0]
    cleaned = []
    config = tmp_path / "config/settings.json"
    write(config, {"env": {"ANTHROPIC_BASE_URL": "https://api.anthropic.com"}})
    before = config.read_bytes()
    monkeypatch.setattr(native_install.time, "monotonic", lambda: elapsed[0])
    monkeypatch.setattr(
        native_install.time,
        "sleep",
        lambda seconds: elapsed.__setitem__(0, elapsed[0] + seconds),
    )
    monkeypatch.setattr(native_service, "register", lambda root, home=None: None)
    monkeypatch.setattr(native_service, "unload", lambda root: cleaned.append(root))
    monkeypatch.setattr(native_install, "healthy", lambda _: False)
    with pytest.raises(ValueError, match="did not become healthy"):
        install("claude", config.parent, tmp_path / "state", autostart=True)
    assert 30 <= elapsed[0] < 31
    assert config.read_bytes() == before and cleaned
    # A failed install leaves nothing that blocks a clean retry.
    assert not (tmp_path / "state/install.json").exists()
    assert not (tmp_path / "state/service.json").exists()

@pytest.mark.parametrize('host', ['claude', 'codex'])
async def test_generation_upgrade_preserves_old_route_and_restores_baseline(tmp_path, host):
    from afu_context import native_install
    directory, old, new = tmp_path/'config', tmp_path/'old', tmp_path/'new'
    path = directory / ('settings.json' if host == 'claude' else 'config.toml')
    write(path, {'model': 'fixture', 'unrelated': 'preserve'})
    async def upstream(req):
        return __import__('aiohttp').web.json_response({'ok': True})
    try:
        async with serve(upstream) as remote:
            await asyncio.to_thread(install, host, directory, old, upstream=remote)
            old_pid=(old/'pid').read_text(encoding="utf-8")
            await asyncio.to_thread(install, host, directory, new, upstream=remote, previous_root=old, window=None)
            assert (old/'pid').read_text(encoding="utf-8") == old_pid
            assert await asyncio.to_thread(healthy, read(old/'service.json'))
            assert read(new/'service.json')['window'] is None
            async with ClientSession() as client:
                for root in (old,new):
                    async with client.get(url(read(root/'service.json'))+'/anything') as response:
                        assert await response.json() == {'ok':True}
            assert not (old/'disabled').exists()
            remove_locked(new)
            assert (old/"disabled").exists()
            assert await asyncio.to_thread(healthy, read(old/"service.json"))
            restored=read(path)
            assert restored['unrelated']=='preserve' and restored['model']=='fixture'
            assert 'afu_native' not in restored.get('model_providers', {}) and 'openai_base_url' not in restored
            assert 'ANTHROPIC_BASE_URL' not in restored.get('env', {})
    finally:
        cleanup(old);cleanup(new)

async def test_upgrade_refuses_changed_user_route(tmp_path):
    directory,old,new=tmp_path/'config',tmp_path/'old',tmp_path/'new'
    try:
        await asyncio.to_thread(install,'claude',directory,old,upstream='http://127.0.0.1:9')
        path=directory/'settings.json';tree=read(path)
        tree['env']['ANTHROPIC_BASE_URL']='https://example.invalid'
        write(path,tree);before=path.read_bytes()
        with pytest.raises(ValueError,match='settings changed'):
            await asyncio.to_thread(install,'claude',directory,new,previous_root=old)
        assert path.read_bytes()==before and not (new/'service.json').exists()
        assert await asyncio.to_thread(healthy,read(old/'service.json'))
    finally:
        cleanup(old);cleanup(new)

async def test_failed_upgrade_leaves_current_config_and_service(tmp_path,monkeypatch):
    from afu_context import native_install
    directory,old,new=tmp_path/'config',tmp_path/'old',tmp_path/'new'
    try:
        await asyncio.to_thread(install,'claude',directory,old,upstream='http://127.0.0.1:9')
        before=(directory/'settings.json').read_bytes()
        def fail(root):raise ValueError('candidate unavailable')
        monkeypatch.setattr(native_install,'start',fail)
        with pytest.raises(ValueError,match='candidate unavailable'):
            await asyncio.to_thread(install,'claude',directory,new,previous_root=old)
        assert (directory/'settings.json').read_bytes()==before
        assert await asyncio.to_thread(healthy,read(old/'service.json'))
    finally:
        cleanup(old);cleanup(new)


@pytest.mark.parametrize("host", ["claude", "codex"])
async def test_install_upgrade_remove_restores_files_byte_identical(tmp_path, host, monkeypatch):
    if os.name == "nt":
        pytest.skip("POSIX file layout")
    from afu_context import native_install as n
    monkeypatch.setattr(n, "start", lambda root: None)
    directory = tmp_path / "config"; directory.mkdir()
    config = directory / ("settings.json" if host == "claude" else "config.toml")
    config.write_text('{\n  "theme": "dark"\n}\n' if host == "claude" else '# mine\nmodel = "m"\n', encoding="utf-8")
    original = config.read_bytes()
    old, new = tmp_path / "native/old", tmp_path / "native/new"
    n.install(host, directory, old, upstream="http://127.0.0.1:9", autostart=False)
    n.install(host, directory, new, upstream="http://127.0.0.1:9", autostart=False, previous_root=old)
    with n.lock(new):
        n.remove_locked(new)
    assert config.read_bytes() == original
    assert sorted(p.name for p in directory.iterdir()) == [config.name]


@pytest.mark.parametrize("original", [
    '{"env":{"ANTHROPIC_BASE_URL":"https://example.invalid"}}',
    '\ufeff{\r\n    "model": "opus",\r\n    "theme": "dark"\r\n}\r\n',
    '{\n  "a": [1,2,3], "nested": {"x": "中文"}\n}',
])
@pytest.mark.parametrize("upgrade", [False, True])
def test_remove_restores_exact_user_formatting(tmp_path, monkeypatch, original, upgrade):
    from afu_context import native_install as n
    monkeypatch.setattr(n, "start", lambda root: None)
    directory = tmp_path / "config"; directory.mkdir()
    config = directory / "settings.json"
    config.write_bytes(original.encode("utf-8"))
    old, new = tmp_path / "native/old", tmp_path / "native/new"
    n.install("claude", directory, old, upstream="http://127.0.0.1:9", autostart=False)
    root = old
    if upgrade:
        n.install("claude", directory, new, upstream="http://127.0.0.1:9", autostart=False, previous_root=old)
        root = new
    with n.lock(root):
        n.remove_locked(root)
    assert config.read_bytes() == original.encode("utf-8")


def test_remove_keeps_later_user_edits_instead_of_old_text(tmp_path, monkeypatch):
    from afu_context import native_install as n
    monkeypatch.setattr(n, "start", lambda root: None)
    directory = tmp_path / "config"; directory.mkdir()
    config = directory / "settings.json"
    config.write_text('{"model":"opus"}', encoding="utf-8")
    root = tmp_path / "native/x"
    n.install("claude", directory, root, upstream="http://127.0.0.1:9", autostart=False)
    tree = n.read(config); tree["theme"] = "light"; n.write(config, tree)
    with n.lock(root):
        n.remove_locked(root)
    restored = n.read(config)
    assert restored == {"model": "opus", "theme": "light"}


def test_codex_toml_comments_and_spacing_survive_remove(tmp_path, monkeypatch):
    from afu_context import native_install as n
    monkeypatch.setattr(n, "start", lambda root: None)
    directory = tmp_path / "codex"; directory.mkdir()
    config = directory / "config.toml"
    original = '# top\nmodel    =   "m"   # aligned\n\n\n[features]\nweb=true\n'
    config.write_text(original, encoding="utf-8")
    root = tmp_path / "native/c"
    n.install("codex", directory, root, upstream="http://127.0.0.1:9", autostart=False)
    with n.lock(root):
        n.remove_locked(root)
    assert config.read_text(encoding="utf-8") == original
    assert sorted(p.name for p in directory.iterdir()) == ["config.toml"]


def test_remove_keeps_comment_added_after_install(tmp_path, monkeypatch):
    from afu_context import native_install as n
    monkeypatch.setattr(n, "start", lambda root: None)
    directory = tmp_path / "codex"; directory.mkdir()
    config = directory / "config.toml"; config.write_text('model = "m"\n', encoding="utf-8")
    root = tmp_path / "native/c"
    n.install("codex", directory, root, upstream="http://127.0.0.1:9", autostart=False)
    config.write_text("# my note\n" + config.read_text(encoding="utf-8"), encoding="utf-8")
    with n.lock(root):
        n.remove_locked(root)
    text = config.read_text(encoding="utf-8")
    assert "# my note" in text and "openai_base_url" not in text


def test_remove_does_not_recreate_deleted_files_or_half_remove_on_symlink(tmp_path, monkeypatch):
    from afu_context import native_install as n
    monkeypatch.setattr(n, "start", lambda root: None)
    directory = tmp_path / "config"; directory.mkdir()
    config = directory / "settings.json"; config.write_text("{}", encoding="utf-8")
    root = tmp_path / "native/x"
    n.install("claude", directory, root, upstream="http://127.0.0.1:9", autostart=False)
    config.unlink()
    with n.lock(root):
        n.remove_locked(root)
    assert not config.exists()
    other = tmp_path / "native/y"; directory2 = tmp_path / "config2"; directory2.mkdir()
    (directory2 / "settings.json").write_text("{}", encoding="utf-8")
    n.install("claude", directory2, other, upstream="http://127.0.0.1:9", autostart=False)
    real = tmp_path / "elsewhere.json"; real.write_text((directory2 / "settings.json").read_text(encoding="utf-8"), encoding="utf-8")
    (directory2 / "settings.json").unlink(); (directory2 / "settings.json").symlink_to(real)
    with pytest.raises(ValueError):
        with n.lock(other):
            n.remove_locked(other)
    assert not (other / "disabled").exists() and n.read(other / "install.json")["removed"] is False


def test_network_record_needs_a_real_proxy_and_upgrades_keep_it(tmp_path):
    from afu_context.native_install import remember_network, has_proxy, dotenv, read
    root = tmp_path / "gen2"
    root.mkdir()
    # NO_PROXY alone is not a proxy and never replaces a recorded one.
    assert not remember_network(root, {"NO_PROXY": "127.0.0.1,localhost"})
    assert not (root / "network-env.json").exists()
    assert remember_network(root, {"https_proxy": "http://127.0.0.1:3128", "NO_PROXY": "x"})
    assert not remember_network(root, {"NO_PROXY": "127.0.0.1"})
    assert read(root / "network-env.json")["https_proxy"] == "http://127.0.0.1:3128"
    assert has_proxy({"https_proxy": "http://p"}) and not has_proxy({"NO_PROXY": "a"}) and not has_proxy({})
    env = tmp_path / ".env"
    env.write_text("export https_proxy=http://127.0.0.1:13659\nall_proxy='socks5://127.0.0.1:13659'\nNO_PROXY=a.example\nOTHER=1\nhttp_proxy=$PROXY\n# comment\n", encoding="utf-8")
    assert dotenv(env) == {"https_proxy": "http://127.0.0.1:13659", "all_proxy": "socks5://127.0.0.1:13659", "NO_PROXY": "a.example"}
    assert dotenv(tmp_path / "missing") == {}


async def test_upgrade_from_a_terminal_without_proxy_keeps_the_proxy(tmp_path, monkeypatch):
    """The new gateway must reach the upstream through the proxy the host uses.

    Regression: an upgrade run from a terminal with only NO_PROXY set left the
    new Codex gateway without a proxy; every request failed (transport_error)
    until a Codex CLI hook happened to record the proxy again.
    """
    for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    directory, old, new, fresh = tmp_path / "config", tmp_path / "old", tmp_path / "new", tmp_path / "fresh"
    write(directory / "config.toml", {"model": "fixture"})

    async def upstream(req):
        return __import__("aiohttp").web.json_response({"ok": True})
    try:
        async with serve(upstream) as remote:
            await asyncio.to_thread(install, "codex", directory, old, upstream=remote)
            write(old / "network-env.json", {"https_proxy": "http://127.0.0.1:3128", "NO_PROXY": "a.example"})
            await asyncio.to_thread(install, "codex", directory, new, upstream=remote, previous_root=old)
            assert read(new / "network-env.json")["https_proxy"] == "http://127.0.0.1:3128"
            remove_locked(new)
            # A first install with no previous generation reads Codex's own .env.
            (directory / ".env").write_text("export https_proxy=http://127.0.0.1:13659\n", encoding="utf-8")
            await asyncio.to_thread(install, "codex", directory, fresh, upstream=remote)
            assert read(fresh / "network-env.json")["https_proxy"] == "http://127.0.0.1:13659"
    finally:
        cleanup(old); cleanup(new); cleanup(fresh)


def test_codex_hook_trust_lifecycle(tmp_path, monkeypatch):
    """Install trusts AFU's hooks, upgrade moves trust to the new ones, remove withdraws it."""
    import tomllib
    from afu_context import native_install
    from afu_context import codex_trust
    monkeypatch.setattr(native_install, "start", lambda root: None)
    directory, old, new = tmp_path / "config", tmp_path / "old", tmp_path / "new"
    directory.mkdir()
    # The user's own hook, trusted by Codex itself, confirms the recipe.
    user_hook = {"matcher": "", "hooks": [{"type": "command", "command": "echo hi", "timeout": 5}]}
    (directory / "hooks.json").write_text(json.dumps({"hooks": {"SessionStart": [user_hook]}}), encoding="utf-8")
    key = f"{directory / 'hooks.json'}:session_start:0:0"
    original_config = f'model = "m"\n\n[hooks.state.{json.dumps(key)}]\ntrusted_hash = "{codex_trust.hook_hash("SessionStart", user_hook, user_hook["hooks"][0])}"\n'
    (directory / "config.toml").write_text(original_config, encoding="utf-8")
    original_hooks = (directory / "hooks.json").read_bytes()

    result = install("codex", directory, old, upstream="http://127.0.0.1:9")
    assert result["hook_trust"] == "recorded" and not result["hook_trust_required"]
    receipt = read(old / "install.json")
    hooks = read(directory / "hooks.json")
    assert "matcher" not in hooks["hooks"]["UserPromptSubmit"][-1]
    state = tomllib.loads((directory / "config.toml").read_text(encoding="utf-8"))["hooks"]["state"]
    assert state[key]  # the user's own trust is untouched
    for k, v in receipt["hook_trust"].items():
        assert state[k]["trusted_hash"] == v
    from afu_context.management import codex_hook_trust
    assert codex_hook_trust(receipt) == "trusted"

    install("codex", directory, new, upstream="http://127.0.0.1:9", previous_root=old)
    receipt2 = read(new / "install.json")
    state = tomllib.loads((directory / "config.toml").read_text(encoding="utf-8"))["hooks"]["state"]
    assert codex_hook_trust(receipt2) == "trusted"
    assert set(state) == {key, *receipt2["hook_trust"]}  # old generation's trust is gone

    remove_locked(new)
    assert (directory / "config.toml").read_text(encoding="utf-8") == original_config
    assert (directory / "hooks.json").read_bytes() == original_hooks


def test_codex_trust_never_writes_a_duplicate_key():
    """Dotted hook state and split [hooks.state.*] tables stay valid TOML for Codex."""
    import tomllib
    import tomlkit
    from afu_context import codex_trust
    entries = {"/h/hooks.json:session_start:3:0": "sha256:a", "/h/hooks.json:user_prompt_submit:2:0": "sha256:b"}
    layouts = [
        'model = "m"\n[hooks]\nstate."/h/hooks.json:stop:0:0".trusted_hash = "x"\n[projects."/a"]\ntrust_level = "t"\n',
        'model = "m"\nhooks.state."/h/hooks.json:stop:0:0".trusted_hash = "x"\n[projects."/a"]\ntrust_level = "t"\n',
        'model = "m"\n[hooks.state]\n"/h/hooks.json:session_start:3:0".enabled = true\n[projects."/a"]\ntrust_level = "t"\n',
        'model = "m"\n[hooks.state."/h/hooks.json:stop:0:0"]\ntrusted_hash = "x"\n[projects."/a"]\ntrust_level = "t"\n'
        '[hooks.state."/h/hooks.json:stop:1:0"]\ntrusted_hash = "y"\n',
    ]
    for text in layouts:
        for _ in range(3):
            doc = tomlkit.parse(text)
            recorded = codex_trust.add(doc, entries)
            text = tomlkit.dumps(doc)
            state = tomllib.loads(text).get("hooks", {}).get("state", {})
            assert all(state[k]["trusted_hash"] == v for k, v in recorded.items())
            tomlkit.parse(text)
            # Codex appends its own trust entries as tables between AFU's writes.
            text += '\n[hooks.state."/h/hooks.json:stop:9:0"]\ntrusted_hash = "z"\n' if "stop:9:0" not in text else ""
            tomllib.loads(text)


def test_codex_hook_trust_falls_back_to_manual_when_codex_hashes_differently(tmp_path, monkeypatch):
    from afu_context import native_install
    monkeypatch.setattr(native_install, "start", lambda root: None)
    directory, root = tmp_path / "config", tmp_path / "state"
    directory.mkdir()
    user_hook = {"hooks": [{"type": "command", "command": "echo hi"}]}
    (directory / "hooks.json").write_text(json.dumps({"hooks": {"SessionStart": [user_hook]}}), encoding="utf-8")
    key = f"{directory / 'hooks.json'}:session_start:0:0"
    (directory / "config.toml").write_text(f'model = "m"\n[hooks.state.{json.dumps(key)}]\ntrusted_hash = "sha256:from-a-newer-codex"\n', encoding="utf-8")
    result = install("codex", directory, root, upstream="http://127.0.0.1:9")
    assert result["hook_trust"] == "manual" and result["hook_trust_required"]
    assert read(root / "install.json")["hook_trust"] == {}
    from afu_context.management import install_notices
    assert any("ACTION NEEDED" in line for line in install_notices("codex", result))


def test_removing_claude_removes_its_summary_cache(tmp_path, monkeypatch):
    """Claude Code summaries are kept on disk like Codex's; removal deletes them."""
    from afu_context import native_install as n
    monkeypatch.setattr(n, "start", lambda root: None)
    directory, root = tmp_path / "claude", tmp_path / "native" / "claude-fixture"
    install("claude", directory, root, upstream="http://127.0.0.1:9")
    cache = n.codex_artifact_store(root)
    cache.parent.mkdir(mode=0o700)
    cache.write_bytes(b"x"); cache.chmod(0o600)
    remove_locked(root)
    assert not cache.exists() and not cache.parent.exists()
