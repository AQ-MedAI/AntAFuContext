"""Windows native integration helpers. No elevation or stored login credentials."""

from __future__ import annotations

import hashlib
import os
import re
import stat
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path


def executable(name):
    # resolve OS tools from System32, not a project-controlled PATH.
    return str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / name)


def current_sid():
    result = subprocess.run(
        [executable("whoami.exe"), "/user", "/fo", "csv", "/nh"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
        timeout=10,
    )
    match = re.search(rb"\bS-1-\d+(?:-\d+)+\b", result.stdout)
    if not match:
        raise ValueError("unable to identify current Windows user")
    return match.group().decode("ascii")


def secure_directory(root):
    root.mkdir(parents=True, exist_ok=True)
    sid = current_sid()
    # chmod(0700) does not protect Windows capabilities. Restrict new
    # AFU state to the logged-in user; never apply this to host config folders.
    subprocess.run(
        [
            executable("icacls.exe"),
            str(root),
            "/inheritance:r",
            "/grant:r",
            f"*{sid}:(OI)(CI)F",
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
        timeout=10,
    )


def redirected_skill_path(path):
    """Include junctions on supported Python 3.11, which lacks is_junction()."""
    for part in (Path(path), *Path(path).parents):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            return True
    return False


def inherit_skill_permissions(path):
    """Inherit the host skills ACL for AFU's non-secret generated skill only."""
    path = Path(path)
    if path.name != "SKILL.md" or path.parent.name not in {"afuctx-status", "afuctx-dashboard"} or path.parent.parent.name != "skills":
        raise ValueError("not an AFU skill path")
    # never follow junctions/symlinks or recursively grant access to private
    # runtime state. Keep explicit ACLs (including denies); inherit only the host's
    # existing policy on the generated leaf directory and non-secret skill text.
    if redirected_skill_path(path):
        raise ValueError("redirected skill path")
    for target in (path.parent, path):
        subprocess.run(
            [executable("icacls.exe"), str(target), "/inheritance:e"],
            stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=10,
        )


def lock_byte(fd, *, timeout=30):
    import msvcrt

    if os.fstat(fd).st_size == 0:
        os.write(fd, b"0")
    deadline = time.monotonic() + timeout
    while True:
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return
        except OSError:
            if time.monotonic() >= deadline:
                raise TimeoutError("AFU installation is busy") from None
            time.sleep(0.05)


def unlock_byte(fd):
    import msvcrt

    os.lseek(fd, 0, os.SEEK_SET)
    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


def powershell_quote(value):
    # literal arguments must not expand $, backticks, or apostrophes.
    return "'" + str(value).replace("'", "''") + "'"


def hook_command(root, python=None):
    args = [
        python or sys.executable,
        "-m",
        "afu_context.native_install",
        "start",
        "--state",
        str(root),
    ]
    return "& " + " ".join(powershell_quote(x) for x in args) + "; exit $LASTEXITCODE"


def cmd_quote(value):
    """Quote one argument for a cmd.exe command line (Codex runs hooks via cmd /C).

    Arguments that cmd would expand or split are refused instead of escaped:
    AFU only passes its own interpreter and state paths here.
    """
    text = str(value)
    if any(ch in text for ch in '"%!^&|<>\r\n'):
        raise ValueError("unsupported character in Windows hook path")
    return '"' + text + '"'


def cmd_hook_command(root, python=None):
    """Codex on Windows runs hook commands as: cmd.exe /C "<command>"."""
    args = [python or sys.executable, "-m", "afu_context.native_install", "start", "--state", str(root)]
    return " ".join(cmd_quote(x) for x in args)


def shell_neutral_command(args):
    """A command line that runs the same in Git Bash and PowerShell.

    Paths use forward slashes (valid for Windows programs) inside double
    quotes. Characters either shell would expand are refused.
    """
    parts = []
    for arg in args:
        text = str(arg).replace("\\", "/")
        if any(ch in text for ch in '"$`!%^&|<>;\r\n'):
            raise ValueError("unsupported character in Windows status line path")
        parts.append('"' + text + '"')
    return " ".join(parts)


def git_bash():
    """Git Bash as Claude Code finds it (CLAUDE_CODE_GIT_BASH_PATH or Git for Windows)."""
    candidates = [os.environ.get("CLAUDE_CODE_GIT_BASH_PATH")]
    for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)"),
                 os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs")):
        if base:
            candidates.append(os.path.join(base, "Git", "bin", "bash.exe"))
    return next((c for c in candidates if c and os.path.isfile(c)), None)


def task_specification(root, *, sid=None, python=None):
    root = Path(root).expanduser().resolve()
    sid = sid or current_sid()
    if not re.fullmatch(r"S-1-\d+(?:-\d+)+", sid):
        raise ValueError("invalid Windows SID")
    label = (
        "AFU-Context-"
        + hashlib.sha256((sid + "\0" + str(root).casefold()).encode()).hexdigest()[:20]
    )
    interpreter = Path(python or sys.executable)
    pythonw = interpreter.with_name("pythonw.exe")
    if pythonw.exists():
        interpreter = pythonw
    # XML serializer and Windows argv quoting preserve Unicode/shell metacharacters.
    task = ET.Element(
        "Task",
        {
            "version": "1.2",
            "xmlns": "http://schemas.microsoft.com/windows/2004/02/mit/task",
        },
    )

    def add(parent, name, value=None):
        node = ET.SubElement(parent, name)
        node.text = value
        return node

    registration = add(task, "RegistrationInfo")
    add(registration, "Description", "AFU local model gateway for the current user")
    trigger = add(add(task, "Triggers"), "LogonTrigger")
    add(trigger, "Enabled", "true")
    add(trigger, "UserId", sid)
    principal = ET.SubElement(add(task, "Principals"), "Principal", {"id": "Author"})
    add(principal, "UserId", sid)
    add(principal, "LogonType", "InteractiveToken")
    add(principal, "RunLevel", "LeastPrivilege")
    settings = add(task, "Settings")
    for name, value in [
        ("MultipleInstancesPolicy", "IgnoreNew"),
        ("DisallowStartIfOnBatteries", "false"),
        ("StopIfGoingOnBatteries", "false"),
        ("StartWhenAvailable", "true"),
        ("Enabled", "true"),
        ("ExecutionTimeLimit", "PT0S"),
    ]:
        add(settings, name, value)
    restart = add(settings, "RestartOnFailure")
    add(restart, "Interval", "PT1M")
    add(restart, "Count", "3")
    actions = ET.SubElement(task, "Actions", {"Context": "Author"})
    action = add(actions, "Exec")
    add(action, "Command", str(interpreter))
    add(
        action,
        "Arguments",
        subprocess.list2cmdline(
            ["-m", "afu_context.native_install", "serve", "--state", str(root)]
        ),
    )
    add(action, "WorkingDirectory", str(root))
    return label, '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(
        task, encoding="unicode"
    )


def register(root):
    from .native_install import atomic, write

    label, content = task_specification(root)
    xml = root / "windows-task.xml"
    receipt = root / "autostart.json"
    if receipt.exists():
        raise ValueError("existing service registration requires reconciliation")
    atomic(xml, content)
    tool = executable("schtasks.exe")
    created = False
    try:
        # No /F on create: never overwrite a task that we do not own.
        subprocess.run(
            [tool, "/Create", "/TN", label, "/XML", str(xml)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
            timeout=20,
        )
        created = True
        write(
            receipt,
            {
                "kind": "windows-task",
                "task": label,
                "path": str(xml),
                "content": content,
            },
        )
        subprocess.run(
            [tool, "/Run", "/TN", label],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        if created:
            # We know this invocation created the task, even if persisting the
            # receipt failed. Delete only that exact task; never an existing one.
            subprocess.run(
                [tool, "/Delete", "/TN", label, "/F"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                check=True,
                timeout=20,
            )
            receipt.unlink(missing_ok=True)
            xml.unlink(missing_ok=True)
        else:
            xml.unlink(missing_ok=True)
        raise ValueError(
            "Windows task registration failed; host route was not changed"
        ) from None


def unregister(root):
    from .native_install import read

    receipt = root / "autostart.json"
    if not receipt.exists():
        return
    record = read(receipt)
    label = record.get("task", "")
    if record.get("kind") != "windows-task" or not re.fullmatch(
        r"AFU-Context-[0-9a-f]{20}", label
    ):
        raise ValueError("unexpected Windows service ownership receipt")
    # /Delete does not terminate an already-running task. No /End, wildcard,
    # process-name kill, credentials, or elevation is used.
    subprocess.run(
        [executable("schtasks.exe"), "/Delete", "/TN", label, "/F"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
        timeout=20,
    )
    xml = Path(record["path"])
    if xml.exists() and xml.read_text(encoding="utf-8") == record["content"]:
        xml.unlink()
    receipt.unlink()


def run_registered(root):
    from .native_install import read

    record = read(root / "autostart.json")
    label = record.get("task", "")
    if record.get("kind") != "windows-task" or not re.fullmatch(
        r"AFU-Context-[0-9a-f]{20}", label
    ):
        raise ValueError("unexpected Windows service ownership receipt")
    subprocess.run(
        [executable("schtasks.exe"), "/Run", "/TN", label],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
        timeout=5,
    )
