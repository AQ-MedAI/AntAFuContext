"""Codex's config.toml is written by Codex itself (``codex app-server``).

A fake app-server (tests/fake_codex.py) stands in for Codex; the last test
runs against a real ``codex`` when one is installed.
"""
import asyncio
import json
import os
import shutil
import stat
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from afu_context import codex_config, native_install as n
from afu_context.native_install import install, read, remove_locked, write
from test_native_install import cleanup

FAKE = Path(__file__).parent / "fake_codex.py"


@pytest.fixture
def fake_codex(tmp_path, monkeypatch):
    if os.name == "nt":
        pytest.skip("the fake app-server is a POSIX shell wrapper")
    launcher = tmp_path / "bin" / "codex"
    launcher.parent.mkdir()
    launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE}" "$@"\n', encoding="utf-8")
    launcher.chmod(launcher.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("AFU_CODEX_BIN", str(launcher))
    monkeypatch.setattr(n, "start", lambda root: None)
    return launcher


def writes(directory):
    marker = directory / "fake_writes"
    return int(marker.read_text()) if marker.exists() else 0


def test_key_path_quotes_segments_codex_cannot_read_bare():
    assert codex_config.key_path(["openai_base_url"]) == "openai_base_url"
    assert codex_config.key_path(["hooks", "state", "/a/b.json:session_start:0:0", "trusted_hash"]) == \
        'hooks.state."/a/b.json:session_start:0:0".trusted_hash'


def test_changes_are_only_what_differs():
    before = {"a": 1, "t": {"x": 1, "y": 2}, "gone": {"k": 1}}
    after = {"a": 1, "t": {"x": 1, "y": 3, "z": 4}, "new": "v"}
    assert codex_config.changes(before, after) == [
        (["t", "y"], 3), (["t", "z"], 4), (["gone"], None), (["new"], "v")]


def test_edit_retries_after_a_conflict_and_recomputes(tmp_path, fake_codex):
    home = tmp_path / "codex"
    home.mkdir()
    (home / "config.toml").write_text('model = "m"\n', encoding="utf-8")
    (home / "conflicts").write_text("1")
    seen = []

    def mutate(config):
        seen.append(dict(config))
        config["openai_base_url"] = "http://127.0.0.1:1/x"
        return "done"

    assert codex_config.edit(home, mutate) == "done"
    assert len(seen) == 2 and "external_1" in seen[1]  # the second attempt saw the external change
    data = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
    assert data["openai_base_url"] == "http://127.0.0.1:1/x" and data["external_1"] is True


def test_edit_gives_up_after_three_conflicts_without_writing(tmp_path, fake_codex):
    home = tmp_path / "codex"
    home.mkdir()
    (home / "config.toml").write_text('model = "m"\n', encoding="utf-8")
    (home / "conflicts").write_text("3")
    with pytest.raises(codex_config.Conflict):
        codex_config.edit(home, lambda c: c.__setitem__("openai_base_url", "x"))
    assert "openai_base_url" not in (home / "config.toml").read_text(encoding="utf-8")


def test_edit_reports_unavailable_for_an_old_or_missing_codex(tmp_path, fake_codex, monkeypatch):
    home = tmp_path / "codex"
    home.mkdir()
    (home / "no_method").touch()
    with pytest.raises(codex_config.Unavailable):
        codex_config.edit(home, lambda c: c.__setitem__("a", 1))
    (home / "no_method").unlink()
    (home / "exit_early").touch()
    with pytest.raises(codex_config.Unavailable):
        codex_config.edit(home, lambda c: c.__setitem__("a", 1))
    monkeypatch.setenv("AFU_CODEX_BIN", str(tmp_path / "missing"))
    with pytest.raises(codex_config.Unavailable):
        codex_config.edit(home, lambda c: c.__setitem__("a", 1))


def test_edit_does_not_fall_back_when_codex_cannot_parse_the_file(tmp_path, fake_codex):
    home = tmp_path / "codex"
    home.mkdir()
    (home / "config.toml").write_text('a = 1\na = 2\n', encoding="utf-8")
    with pytest.raises(codex_config.Rejected):
        codex_config.edit(home, lambda c: c.__setitem__("b", 1))
    assert (home / "config.toml").read_text(encoding="utf-8") == 'a = 1\na = 2\n'


def test_edit_runs_no_write_when_nothing_changes(tmp_path, fake_codex):
    home = tmp_path / "codex"
    home.mkdir()
    (home / "config.toml").write_text('model = "m"\n', encoding="utf-8")
    assert codex_config.edit(home, lambda c: "same") == "same"
    assert writes(home) == 0


def test_install_pause_resume_remove_go_through_codex(tmp_path, fake_codex):
    directory, root = tmp_path / "codex", tmp_path / "state"
    directory.mkdir()
    original = 'model = "m"\n# a comment Codex keeps\n\n[projects."/p"]\ntrust_level = "trusted"\n'
    (directory / "config.toml").write_text(original, encoding="utf-8")
    try:
        result = install("codex", directory, root, upstream="http://127.0.0.1:9")
        assert result["installed"] and result["hook_trust"] == "recorded_unverified"
        assert writes(directory) == 1
        receipt = read(root / "install.json")
        data = tomllib.loads((directory / "config.toml").read_text(encoding="utf-8"))
        assert data["openai_base_url"] == n.url(read(root / "service.json"))
        assert "# a comment Codex keeps" in (directory / "config.toml").read_text(encoding="utf-8")
        for key, value in receipt["hook_trust"].items():
            assert data["hooks"]["state"][key]["trusted_hash"] == value
        assert len(receipt["hook_trust"]) == 2
        assert not (root / "upgrade-pending.json").exists()

        assert n.pause_locked(root)["settings_conflicts_preserved"] == []
        assert writes(directory) == 2
        data = tomllib.loads((directory / "config.toml").read_text(encoding="utf-8"))
        assert "openai_base_url" not in data and len(data["hooks"]["state"]) == 2

        assert n.resume_locked(root, start_gateway=False)["resumed"]
        assert writes(directory) == 3
        data = tomllib.loads((directory / "config.toml").read_text(encoding="utf-8"))
        assert data["openai_base_url"] == n.url(read(root / "service.json"))

        result = remove_locked(root)
        assert result["removed"] and result["settings_conflicts_preserved"] == []
        # Nothing but AFU's keys ever changed: the user's bytes come back as they were.
        assert (directory / "config.toml").read_text(encoding="utf-8") == original
    finally:
        cleanup(root)


def test_remove_through_codex_keeps_user_edits_made_after_install(tmp_path, fake_codex):
    directory, root = tmp_path / "codex", tmp_path / "state"
    directory.mkdir()
    (directory / "config.toml").write_text('model = "m"\n', encoding="utf-8")
    try:
        install("codex", directory, root, upstream="http://127.0.0.1:9")
        path = directory / "config.toml"
        path.write_text('later = "keep"\n' + path.read_text(encoding="utf-8"), encoding="utf-8")
        result = remove_locked(root)
        assert result["settings_conflicts_preserved"] == []
        data = tomllib.loads((directory / "config.toml").read_text(encoding="utf-8"))
        assert data == {"model": "m", "later": "keep"}
    finally:
        cleanup(root)


def test_install_keeps_a_change_codex_made_during_preparation(tmp_path, fake_codex, monkeypatch):
    """Codex (or the desktop app) edits config.toml while AFU prepares: kept, not overwritten."""
    directory, root = tmp_path / "codex", tmp_path / "state"
    directory.mkdir()
    (directory / "config.toml").write_text('model = "m"\n', encoding="utf-8")
    original = n.verify_network

    def verify(*args, **kwargs):
        with open(directory / "config.toml", "a", encoding="utf-8") as f:
            f.write('model_reasoning_effort = "high"\n')
        return original(*args, **kwargs)

    monkeypatch.setattr(n, "verify_network", verify)
    try:
        install("codex", directory, root, upstream="http://127.0.0.1:9")
        data = tomllib.loads((directory / "config.toml").read_text(encoding="utf-8"))
        assert data["model_reasoning_effort"] == "high"
        assert data["openai_base_url"] == n.url(read(root / "service.json"))
    finally:
        cleanup(root)


def test_install_refuses_when_the_owned_key_changed_during_preparation(tmp_path, fake_codex, monkeypatch):
    directory, root = tmp_path / "codex", tmp_path / "state"
    directory.mkdir()
    (directory / "config.toml").write_text('model = "m"\n', encoding="utf-8")
    original = n.verify_network

    def verify(*args, **kwargs):
        with open(directory / "config.toml", "a", encoding="utf-8") as f:
            f.write('openai_base_url = "https://corp.example/v1"\n')
        return original(*args, **kwargs)

    monkeypatch.setattr(n, "verify_network", verify)
    try:
        with pytest.raises(ValueError, match="configuration changed during preparation"):
            install("codex", directory, root, upstream="http://127.0.0.1:9")
        assert not (root / "install.json").exists() and not (root / "upgrade-pending.json").exists()
        data = tomllib.loads((directory / "config.toml").read_text(encoding="utf-8"))
        assert data["openai_base_url"] == "https://corp.example/v1" and "hooks" not in data
        assert not (directory / "hooks.json").exists()
    finally:
        cleanup(root)


def test_install_replans_hooks_when_codex_changed_hooks_json_during_preparation(tmp_path, fake_codex, monkeypatch):
    directory, root = tmp_path / "codex", tmp_path / "state"
    directory.mkdir()
    (directory / "config.toml").write_text('model = "m"\n', encoding="utf-8")
    user = {"matcher": "", "hooks": [{"type": "command", "command": "echo user", "timeout": 5}]}
    original = n.verify_network

    def verify(*args, **kwargs):
        write(directory / "hooks.json", {"hooks": {"SessionStart": [user]}})
        return original(*args, **kwargs)

    monkeypatch.setattr(n, "verify_network", verify)
    try:
        result = install("codex", directory, root, upstream="http://127.0.0.1:9")
        assert result["installed"]
        hooks = read(directory / "hooks.json")["hooks"]
        receipt = read(root / "install.json")
        assert hooks["SessionStart"] == [user, receipt["hook"]]
        data = tomllib.loads((directory / "config.toml").read_text(encoding="utf-8"))
        # Trust was recorded for AFU's group at its real index (1), not the planned 0.
        assert f"{directory / 'hooks.json'}:session_start:1:0" in receipt["hook_trust"]
        for key, value in receipt["hook_trust"].items():
            assert data["hooks"]["state"][key]["trusted_hash"] == value
        remove_locked(root)
        assert read(directory / "hooks.json") == {"hooks": {"SessionStart": [user]}}
    finally:
        cleanup(root)


def test_install_falls_back_to_its_own_writer_for_an_old_codex(tmp_path, fake_codex):
    directory, root = tmp_path / "codex", tmp_path / "state"
    directory.mkdir()
    (directory / "config.toml").write_text('model = "m"\n', encoding="utf-8")
    (directory / "no_method").touch()
    try:
        result = install("codex", directory, root, upstream="http://127.0.0.1:9")
        assert result["installed"] and writes(directory) == 0
        data = tomllib.loads((directory / "config.toml").read_text(encoding="utf-8"))
        assert data["openai_base_url"] == n.url(read(root / "service.json"))
        assert len(data["hooks"]["state"]) == 2
        remove_locked(root)
        assert (directory / "config.toml").read_text(encoding="utf-8") == 'model = "m"\n'
    finally:
        cleanup(root)


def test_install_reports_a_config_codex_cannot_read(tmp_path, fake_codex):
    directory, root = tmp_path / "codex", tmp_path / "state"
    directory.mkdir()
    (directory / "config.toml").write_text('model = "m"\n', encoding="utf-8")
    # tomlkit (AFU's reader) accepts this layout; Codex's reader (tomllib in
    # the fake) sees a redefined table.
    broken = 'model = "m"\n[x]\n[y]\n[x.z]\nq = 1\n[x]\nw = 2\n'
    with open(directory / "config.toml", "w", encoding="utf-8") as f:
        f.write(broken)
    try:
        with pytest.raises(ValueError, match="codex_rejected_config"):
            install("codex", directory, root, upstream="http://127.0.0.1:9")
        assert (directory / "config.toml").read_text(encoding="utf-8") == broken
        assert not (root / "install.json").exists()
    finally:
        cleanup(root)


def test_upgrade_through_codex_moves_trust_and_route(tmp_path, fake_codex):
    directory, old, new = tmp_path / "codex", tmp_path / "old", tmp_path / "new"
    directory.mkdir()
    (directory / "config.toml").write_text('model = "m"\n', encoding="utf-8")
    try:
        install("codex", directory, old, upstream="http://127.0.0.1:9")
        first = read(old / "install.json")
        install("codex", directory, new, upstream="http://127.0.0.1:9", previous_root=old)
        second = read(new / "install.json")
        data = tomllib.loads((directory / "config.toml").read_text(encoding="utf-8"))
        assert data["openai_base_url"] == n.url(read(new / "service.json"))
        assert set(data["hooks"]["state"]) == set(second["hook_trust"])
        for key, value in second["hook_trust"].items():
            assert data["hooks"]["state"][key]["trusted_hash"] == value
        assert second["hook_trust"] != first["hook_trust"]
        remove_locked(new)
        assert (directory / "config.toml").read_text(encoding="utf-8") == 'model = "m"\n'
    finally:
        cleanup(old)
        cleanup(new)


def test_interrupted_install_after_codex_wrote_is_completed_by_recovery(tmp_path, fake_codex, monkeypatch):
    """Killed between Codex's write and the journal settle: recovery knows the keys."""
    from afu_context.upgrade_transaction import recover
    directory, root = tmp_path / "codex", tmp_path / "state"
    directory.mkdir()
    (directory / "config.toml").write_text('model = "m"\n', encoding="utf-8")
    calls = []

    def settle_once(root_, path, after):
        calls.append(path)
        raise OSError("killed")

    from afu_context import upgrade_transaction
    monkeypatch.setattr(upgrade_transaction, "settle", settle_once)
    try:
        with pytest.raises(OSError):
            install("codex", directory, root, upstream="http://127.0.0.1:9")
        assert (root / "upgrade-pending.json").exists()
        record = read(root / "upgrade-pending.json")
        pending = [d for d in record["documents"] if d["after"] is None]
        assert len(pending) == 1 and pending[0]["expect"]
        monkeypatch.undo()
        monkeypatch.setattr(n, "start", lambda root: None)
        assert recover(root) == "committed"
        receipt = read(root / "install.json")
        assert str(directory / "config.toml") in receipt["written_digest"]
        data = tomllib.loads((directory / "config.toml").read_text(encoding="utf-8"))
        assert data["openai_base_url"] == n.url(read(root / "service.json"))
    finally:
        cleanup(root)


def test_interrupted_install_before_codex_wrote_is_rolled_back(tmp_path, fake_codex, monkeypatch):
    from afu_context.upgrade_transaction import recover
    directory, root = tmp_path / "codex", tmp_path / "state"
    directory.mkdir()
    (directory / "config.toml").write_text('model = "m"\n', encoding="utf-8")

    def never(root_, path, mutate):
        raise OSError("killed")

    monkeypatch.setattr(n, "codex_edit", never)
    try:
        with pytest.raises(OSError):
            install("codex", directory, root, upstream="http://127.0.0.1:9")
        # Nothing reached config.toml and hooks.json was not yet written: no journal to recover.
        assert not (root / "upgrade-pending.json").exists()
        assert (directory / "config.toml").read_text(encoding="utf-8") == 'model = "m"\n'
    finally:
        cleanup(root)


REAL = shutil.which("codex") or next((p for p in codex_config.DESKTOP if Path(p).is_file()), None)


@pytest.mark.skipif(REAL is None or os.name == "nt", reason="a real codex is not installed")
def test_real_codex_writes_a_file_codex_reads_back(tmp_path, monkeypatch):
    monkeypatch.delenv("AFU_CODEX_BIN")
    binary = codex_config.executable()
    assert binary is not None
    monkeypatch.setenv("AFU_CODEX_BIN", str(binary))
    monkeypatch.setattr(n, "start", lambda root: None)
    directory, root = tmp_path / "codex", tmp_path / "state"
    directory.mkdir()
    original = 'model = "m"\n# keep\nhooks.state."/u/hooks.json:stop:0:0".trusted_hash = "sha256:u"\n\n[projects."/p"]\ntrust_level = "trusted"\n'
    (directory / "config.toml").write_text(original, encoding="utf-8")
    try:
        result = install("codex", directory, root, upstream="http://127.0.0.1:9")
        assert result["installed"]
        text = (directory / "config.toml").read_text(encoding="utf-8")
        data = tomllib.loads(text)
        assert "# keep" in text and data["projects"]["/p"]["trust_level"] == "trusted"
        assert data["openai_base_url"] == n.url(read(root / "service.json"))
        assert len(data["hooks"]["state"]) == 3
        n.pause_locked(root)
        assert "openai_base_url" not in tomllib.loads((directory / "config.toml").read_text(encoding="utf-8"))
        n.resume_locked(root, start_gateway=False)
        remove_locked(root)
        assert (directory / "config.toml").read_text(encoding="utf-8") == original
    finally:
        cleanup(root)
