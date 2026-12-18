import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from types import SimpleNamespace

import pytest

from afu_context import windows_native as win
from afu_context.native_install import read, remove_locked, write

SID = "S-1-5-21-100-200-300-1001"


def test_windows_xml_user_scope_unicode_and_no_password(tmp_path):
    root = tmp_path / "中文 空格 & apostrophe' $value"
    label, content = win.task_specification(
        root, sid=SID, python=r"C:\Program Files\Python\python.exe"
    )
    document = ET.fromstring(content)
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}

    def value(name):
        return document.find(".//t:" + name, ns).text

    assert value("LogonType") == "InteractiveToken"
    assert value("RunLevel") == "LeastPrivilege"
    assert value("UserId") == SID
    assert value("ExecutionTimeLimit") == "PT0S"
    assert value("DisallowStartIfOnBatteries") == "false"
    assert value("StopIfGoingOnBatteries") == "false"
    assert value("MultipleInstancesPolicy") == "IgnoreNew"
    assert value("Command") == r"C:\Program Files\Python\python.exe"
    assert value("Arguments") == subprocess.list2cmdline(
        ["-m", "afu_context.native_install", "serve", "--state", str(root.resolve())]
    )
    assert label == win.task_specification(root / "../" / root.name, sid=SID)[0]
    assert label != win.task_specification(root, sid=SID + "1")[0]
    assert "Password" not in content and "HighestAvailable" not in content
    with pytest.raises(ValueError):
        win.task_specification(root, sid="invalid<xml>")


def test_powershell_literal_path_never_expands():
    command = win.hook_command(
        r"C:\中文 空格\O'Brien\$HOME`x", python=r"C:\Python Space\python.exe"
    )
    assert command.startswith("& 'C:\\Python Space\\python.exe'")
    assert "'C:\\中文 空格\\O''Brien\\$HOME`x'" in command
    assert command.endswith("; exit $LASTEXITCODE")
    assert "ExecutionPolicy" not in command


def test_private_acl_uses_current_sid_not_username(tmp_path, monkeypatch):
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(stdout=('"domain\\中文 用户","' + SID + '"').encode())

    monkeypatch.setattr(win.subprocess, "run", run)
    win.secure_directory(tmp_path / "state")
    assert calls[1][-3:] == ["/inheritance:r", "/grant:r", "*" + SID + ":(OI)(CI)F"]
    assert str(tmp_path / "state") in calls[1]


def test_windows_registration_failure_deletes_only_created_task(tmp_path, monkeypatch):
    monkeypatch.setattr(win, "current_sid", lambda: SID)
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        assert not kwargs.get("shell", False)
        if "/Run" in command:
            raise subprocess.CalledProcessError(1, command)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(win.subprocess, "run", run)
    with pytest.raises(ValueError, match="registration failed"):
        win.register(tmp_path)
    assert [x[1] for x in calls] == ["/Create", "/Run", "/Delete"]
    assert "/F" not in calls[0] and "/F" in calls[-1]
    assert calls[0][3] == calls[-1][3]
    assert not (tmp_path / "autostart.json").exists()


def test_windows_registration_collision_does_not_delete_existing_task(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(win, "current_sid", lambda: SID)
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(win.subprocess, "run", run)
    with pytest.raises(ValueError):
        win.register(tmp_path)
    assert len(calls) == 1 and calls[0][1] == "/Create"
    assert "/Delete" not in calls[0] and "/F" not in calls[0]


def test_windows_remove_unregisters_without_ending_live_process(tmp_path, monkeypatch):
    monkeypatch.setattr(win, "current_sid", lambda: SID)
    calls = []
    monkeypatch.setattr(
        win.subprocess, "run", lambda command, **kw: calls.append(command)
    )
    win.register(tmp_path)
    win.run_registered(tmp_path)
    win.unregister(tmp_path)
    win.unregister(tmp_path)  # idempotent after successful removal
    assert [x[1] for x in calls] == ["/Create", "/Run", "/Run", "/Delete"]
    assert all("/End" not in c and "*" not in c for c in calls)


def test_windows_byte_lock_acquires_and_releases_same_byte(tmp_path, monkeypatch):
    positions = []
    fake = SimpleNamespace(LK_NBLCK=1, LK_UNLCK=2)
    fake.locking = lambda fd, mode, count: positions.append(
        (os.lseek(fd, 0, os.SEEK_CUR), mode, count)
    )
    monkeypatch.setitem(sys.modules, "msvcrt", fake)
    with (tmp_path / "lock").open("w+b") as stream:
        win.lock_byte(stream.fileno())
        win.unlock_byte(stream.fileno())
    assert positions == [(0, 1, 1), (0, 2, 1)]


def test_windows_lock_timeout_does_not_steal_lock(tmp_path, monkeypatch):
    def occupied(*args):
        raise OSError("busy")

    monkeypatch.setitem(
        sys.modules, "msvcrt", SimpleNamespace(LK_NBLCK=1, locking=occupied)
    )
    with (tmp_path / "lock").open("w+b") as stream, pytest.raises(TimeoutError):
        win.lock_byte(stream.fileno(), timeout=0)


def test_native_config_reads_utf8_bom_and_preserves_unicode(tmp_path):
    config = tmp_path / "settings.json"
    config.write_text('{"name":"中文路径"}', encoding="utf-8-sig")
    assert read(config)["name"] == "中文路径"
    write(config, read(config))
    assert read(config)["name"] == "中文路径"


def test_cleanup_failure_does_not_undo_restored_chat_config(tmp_path, monkeypatch):
    from afu_context import native_service

    config = tmp_path / "settings.json"
    write(config, {"env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1/afu"}})
    write(
        tmp_path / "install.json",
        {
            "changes": [
                {
                    "file": str(config),
                    "keys": ["env", "ANTHROPIC_BASE_URL"],
                    "installed": "http://127.0.0.1/afu",
                    "existed": False,
                    "previous": None,
                }
            ],
            "hooks_file": str(config),
            "hook": {},
            "removed": False,
        },
    )

    def failed(_):
        raise subprocess.CalledProcessError(1, ["schtasks"])

    monkeypatch.setattr(native_service, "disable", failed)
    result = remove_locked(tmp_path)
    assert result["removed"] and not result["service_autostart_removed"]
    assert "ANTHROPIC_BASE_URL" not in read(config)["env"]
    assert (tmp_path / "disabled").exists()


def test_task_created_then_receipt_write_failure_is_cleaned(tmp_path, monkeypatch):
    from afu_context import native_install

    monkeypatch.setattr(win, "current_sid", lambda: SID)
    calls = []
    monkeypatch.setattr(
        win.subprocess, "run", lambda command, **kwargs: calls.append(command)
    )

    def disk_full(*args):
        raise OSError("disk full")

    monkeypatch.setattr(native_install, "write", disk_full)
    with pytest.raises(ValueError):
        win.register(tmp_path)
    assert [c[1] for c in calls] == ["/Create", "/Delete"]
    assert not (tmp_path / "windows-task.xml").exists()


def test_windows_launcher_unicode_and_shell_characters():
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "afu_installer_test", Path(__file__).parents[1] / "scripts/install.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    generation = r"C:\用户\O'Brien 空格\%TEMP% $x`y &"
    ps, cmd = module.windows_launcher_text(
        generation, generation + r"\Scripts\python.exe"
    )
    assert "O''Brien" in ps and "'%TEMP%" not in ps
    assert "$x`y &" in ps and " @args" in ps
    assert generation not in cmd and cmd.isascii()
    assert "%~dp0afu.ps1" in cmd
    assert "ExecutionPolicy" not in ps + cmd


@pytest.mark.parametrize("name", ["afuctx-status", "afuctx-dashboard"])
def test_skill_inherits_only_host_leaf_acl(tmp_path, monkeypatch, name):
    path = tmp_path / "skills" / name / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text("non-secret skill")
    calls = []
    monkeypatch.setattr(win.subprocess, "run", lambda argv, **kwargs: calls.append((argv, kwargs)))
    win.inherit_skill_permissions(path)
    assert [call[0][1:] for call in calls] == [
        [str(path.parent), "/inheritance:e"], [str(path), "/inheritance:e"],
    ]
    assert all(not options.get("shell") and options["check"] for _, options in calls)


def test_skill_permissions_reject_private_state(tmp_path):
    with pytest.raises(ValueError, match="not an AFU skill"):
        win.inherit_skill_permissions(tmp_path / "native" / "service.json")


@pytest.mark.skipif(sys.platform != "win32", reason="real Windows ACL regression")
def test_installed_skills_inherit_read_acl_but_private_state_does_not(tmp_path):
    from afu_context import native_install as native
    skills = tmp_path / "host" / "skills"
    skills.mkdir(parents=True)
    # A test host's existing read policy, not a machine-wide ACL change.
    subprocess.run([win.executable("icacls.exe"), str(skills), "/grant", "*S-1-5-32-545:(OI)(CI)RX"], check=True, capture_output=True)
    state = tmp_path / "private-state"
    win.secure_directory(state)
    native.write(state / "service.json", {"test": True})
    def acl(path):
        return subprocess.run([win.executable("icacls.exe"), str(path)], check=True, capture_output=True).stdout
    before = acl(state / "service.json")
    for kind, name in [("status", "afuctx-status"), ("dashboard", "afuctx-dashboard")]:
        path = skills / name / "SKILL.md"
        # Reproduce 0.1.8's owner-only directory and temp-file installation.
        native.atomic(path, native.status_command_text("codex", state, kind))
        record = native.install_status_command("codex", skills.parent, state, kind=kind)
        assert record
        assert b"(I)(RX)" in acl(path)
        assert ("request the required access" if kind == "status" else "--link-only") in path.read_text(encoding="utf-8")
        native.install_status_command("codex", skills.parent, state, previous=record, kind=kind)
        assert b"(I)(RX)" in acl(path)
    assert acl(state / "service.json") == before


def test_user_skill_is_never_repermissioned(tmp_path, monkeypatch):
    from afu_context import native_install as native
    path = tmp_path / "skills" / "afuctx-status" / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text("user content")
    monkeypatch.setattr(win, "inherit_skill_permissions", lambda _: pytest.fail("must not change user ACL"))
    assert native.install_status_command("codex", tmp_path, tmp_path / "state") is None
    assert path.read_text() == "user content"


def test_skill_reparse_parent_is_refused_without_acl_changes(tmp_path, monkeypatch):
    import stat
    from pathlib import Path
    path = tmp_path / "skills" / "afuctx-status" / "SKILL.md"
    original = Path.lstat
    def lstat(p):
        if p == path.parent:
            return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0x400)
        return original(p)
    monkeypatch.setattr(Path, "lstat", lstat)
    monkeypatch.setattr(win.subprocess, "run", lambda *a, **k: pytest.fail("must not change ACL"))
    with pytest.raises(ValueError, match="redirected skill"):
        win.inherit_skill_permissions(path)
