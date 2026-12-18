"""Windows-specific behaviour, exercised on any OS by simulating Windows."""

import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

from afu_context import native_install as n
from afu_context import windows_native as w

ROOT = Path(__file__).resolve().parents[1]


def load_autoload():
    spec = importlib.util.spec_from_file_location("host_autoload", ROOT / "packaging/host-autoload.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_codex_hook_command_for_cmd_exe():
    command = w.cmd_hook_command(Path(r"C:\Users\me\AppData\afu\native\codex-1"), python=r"C:\Py\python.exe")
    assert command == '"C:\\Py\\python.exe" "-m" "afu_context.native_install" "start" "--state" "C:\\Users\\me\\AppData\\afu\\native\\codex-1"'
    for bad in ('C:\\a"b', "C:\\100%", "C:\\a&b", "C:\\a|b"):
        with pytest.raises(ValueError):
            w.cmd_quote(bad)


def test_shell_neutral_status_line_command():
    command = w.shell_neutral_command([r"C:\Py\python.exe", "-m", "afu_context.statusline", "--state", r"C:\Users\me\afu"])
    assert command == '"C:/Py/python.exe" "-m" "afu_context.statusline" "--state" "C:/Users/me/afu"'
    with pytest.raises(ValueError):
        w.shell_neutral_command([r"C:\Users\$me"])


def test_git_bash_lookup(tmp_path, monkeypatch):
    bash = tmp_path / "Git/bin/bash.exe"
    bash.parent.mkdir(parents=True)
    bash.write_text("")
    for key in ("CLAUDE_CODE_GIT_BASH_PATH", "ProgramFiles(x86)", "LOCALAPPDATA"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("ProgramFiles", str(tmp_path))
    assert w.git_bash() == str(bash)
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "none"))
    assert w.git_bash() is None


def windows_install(tmp_path, monkeypatch, host):
    """Run the real installer with the Windows-only branches selected."""
    monkeypatch.setattr(n, "WINDOWS", lambda: True)
    monkeypatch.setattr(w, "secure_directory", lambda root: root.mkdir(parents=True, exist_ok=True))
    monkeypatch.setattr(w, "lock_byte", lambda fd, timeout=30: None)
    monkeypatch.setattr(w, "unlock_byte", lambda fd: None)
    monkeypatch.setattr(n, "start", lambda root: None)
    directory = tmp_path / "config"
    directory.mkdir()
    config = directory / ("settings.json" if host == "claude" else "config.toml")
    config.write_text(json.dumps({"statusLine": {"type": "command", "command": "bash ~/.line.sh"}}) if host == "claude" else 'model = "m"\n')
    root = tmp_path / "state/native" / host
    n.install(host, directory, root, upstream="http://127.0.0.1:9", autostart=False)
    return directory, root


@pytest.mark.skipif(os.name == "nt", reason="simulates Windows on POSIX")
def test_codex_installs_on_windows_with_cmd_hooks(tmp_path, monkeypatch):
    directory, root = windows_install(tmp_path, monkeypatch, "codex")
    hooks = json.loads((directory / "hooks.json").read_text())["hooks"]
    handler = hooks["SessionStart"][0]["hooks"][0]
    assert handler["commandWindows"] == handler["command"] and handler["command"].startswith('"')
    assert "shell" not in handler  # Codex uses cmd.exe /C, not a shell field
    assert 'openai_base_url = "http://127.0.0.1:' in (directory / "config.toml").read_text()
    skill = (directory / "skills/afuctx-status/SKILL.md").read_text()
    assert "& '" in skill and '"$env:CODEX_THREAD_ID"' in skill and "PowerShell" in skill


@pytest.mark.skipif(os.name == "nt", reason="simulates Windows on POSIX")
def test_claude_on_windows_uses_powershell_everywhere(tmp_path, monkeypatch):
    directory, root = windows_install(tmp_path, monkeypatch, "claude")
    settings = json.loads((directory / "settings.json").read_text())
    handler = settings["hooks"]["SessionStart"][-1]["hooks"][0]
    assert handler["shell"] == "powershell" and handler["command"].startswith("& '")
    line = settings["statusLine"]["command"]
    assert line.startswith('"') and "\\" not in line and n.STATUSLINE_MARKER in line
    assert json.loads((root / "statusline-chain.json").read_text())["command"] == "bash ~/.line.sh"
    status = (directory / "commands/afuctx/status.md").read_text()
    assert "shell: powershell" in status and "Select-Object -First 12" in status and "${CLAUDE_SESSION_ID}" in status
    admin = (directory / "commands/afuctx/dashboard.md").read_text()
    assert "shell: powershell" in admin and " 'ui' " in admin


def test_pi_extension_imports_file_url(tmp_path):
    autoload = load_autoload()
    adapter = tmp_path / "afu_host_integrations/pi/dist/index.js"
    adapter.parent.mkdir(parents=True)
    adapter.write_text("export default () => {}\n")
    os.environ["PI_CODING_AGENT_DIR"] = str(tmp_path / "agent")
    try:
        record = autoload.install_pi(tmp_path / "state", adapter, {"A": "1"}, {})
    finally:
        os.environ.pop("PI_CODING_AGENT_DIR")
    body = Path(record["entry"]).read_text()
    assert 'import register from "file://' in body and ".replace(/\\\\/g, '/')" in body


def test_dsh_command_uses_node_entry_on_windows(tmp_path, monkeypatch):
    autoload = load_autoload()
    shim = tmp_path / "npm" / "dsh.cmd"
    entry = tmp_path / "npm/node_modules/@deepseek-ai/dsh/lib/bin.js"
    entry.parent.mkdir(parents=True)
    entry.write_text("")
    (entry.parent.parent / "package.json").write_text(json.dumps({"name":"@deepseek-ai/dsh","bin":{"dsh":"lib/bin.js"}}))
    shim.write_text("@echo off\n")
    monkeypatch.setattr(autoload.shutil, "which", lambda name: str(shim) if name == "dsh" else None)
    monkeypatch.setattr(autoload, "WINDOWS", lambda: True)
    monkeypatch.setenv("AFU_NODE", r"C:\node\node.exe")
    command, script = autoload.dsh_command()
    assert command == [r"C:\node\node.exe", str(entry)] and script == str(entry)


def test_dsh_bundle_link_is_a_junction_on_windows(tmp_path, monkeypatch):
    autoload = load_autoload()
    calls = []

    def fake_junction(target, link):
        calls.append((target, link))
        Path(link).mkdir()

    monkeypatch.setattr(autoload, "WINDOWS", lambda: True)
    monkeypatch.setattr(autoload, "create_junction", fake_junction)
    link, target = tmp_path / "node_modules/afu-bundle", tmp_path / "bundle"
    link.parent.mkdir()
    target.mkdir()
    autoload.link_directory(link, target)
    assert calls == [(str(target), str(link))]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlink path")
def test_dsh_bundle_link_is_a_symlink_elsewhere(tmp_path):
    autoload = load_autoload()
    link, target = tmp_path / "link", tmp_path / "bundle"
    target.mkdir()
    autoload.link_directory(link, target)
    assert link.is_symlink() and autoload.is_link(link)
    autoload.unlink_directory(link)
    assert not link.exists() and target.exists()
