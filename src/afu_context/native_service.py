"""User-owned service registration; no root, shell wrappers, or auth-file access."""

import hashlib
import os
import plistlib
import subprocess
import sys
from pathlib import Path


# Network/TLS settings the gateway needs to reach the upstream like the host does.
SERVICE_ENV = (
    "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy",
    "NO_PROXY", "no_proxy", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE",
    "NODE_EXTRA_CA_CERTS", "LANG", "LC_ALL",
)


def service_environment(environ=None):
    environ = os.environ if environ is None else environ
    return {k: environ[k] for k in SERVICE_ENV if environ.get(k)}


def specification(root, *, system=None, home=None):
    root = Path(root).expanduser().resolve()
    system = system or sys.platform
    home = Path(home or Path.home())
    label = "org.afu-context." + hashlib.sha256(str(root).encode()).hexdigest()[:16]
    command = [
        sys.executable,
        "-m",
        "afu_context.native_install",
        "serve",
        "--state",
        str(root),
    ]
    if system == "darwin":
        path = home / "Library/LaunchAgents" / f"{label}.plist"
        content = plistlib.dumps(
            {
                "Label": label,
                "ProgramArguments": command,
                "RunAtLoad": True,
                # Restart after crashes only; a retired gateway exits cleanly.
                "KeepAlive": {"SuccessfulExit": False},
                "ThrottleInterval": 5,
                **({"EnvironmentVariables": inherited} if (inherited := service_environment()) else {}),
                "StandardOutPath": str(root / "daemon.log"),
                "StandardErrorPath": str(root / "daemon.log"),
                "WorkingDirectory": str(root),
            }
        ).decode()
        return (
            path,
            content,
            ["launchctl", "bootstrap", f"gui/{os.getuid()}", str(path)],
            ["launchctl", "disable", f"gui/{os.getuid()}/{label}"],
        )
    if system.startswith("linux"):
        path = home / ".config/systemd/user" / f"{label}.service"

        def quoted(s):
            # systemd argument syntax, not shell syntax. Escape specifiers too.
            return (
                '"'
                + str(s)
                .replace("\\", "\\\\")
                .replace('"', '\\"')
                .replace("%", "%%")
                .replace("$", "$$")
                + '"'
            )

        content = (
            "[Unit]\nDescription=AFU native model gateway\n[Service]\nType=simple\nExecStart="
            + " ".join(map(quoted, command))
            + "".join("\nEnvironment=" + quoted(f"{k}={v}") for k, v in service_environment().items())
            + "\nRestart=on-failure\nRestartSec=5\n[Install]\nWantedBy=default.target\n"
        )
        return (
            path,
            content,
            ["systemctl", "--user", "enable", "--now", path.name],
            ["systemctl", "--user", "disable", path.name],
        )
    raise ValueError("user service requires macOS launchd or Linux systemd --user")


class ServiceBlocked(ValueError):
    """The OS or endpoint policy refused a login-item registration."""


def register(root, *, home=None):
    from .native_install import atomic, write

    if sys.platform == "win32":
        from .windows_native import register as register_windows

        return register_windows(root)
    path, content, command, disable = specification(root, home=home)
    if path.exists():
        raise ValueError("service file already exists; reconcile before reinstalling")
    if sys.platform == "darwin":
        # Clear a disabled override left by older releases for this label.
        label = path.stem
        subprocess.run(["launchctl", "enable", f"gui/{os.getuid()}/{label}"], capture_output=True, timeout=15)
    try:
        atomic(path, content)
    except PermissionError:
        raise ServiceBlocked("user service file creation was denied") from None
    try:
        if sys.platform.startswith("linux"):
            subprocess.run(
                ["systemctl", "--user", "daemon-reload"],
                check=True,
                capture_output=True,
                timeout=15,
            )
        subprocess.run(command, check=True, capture_output=True, timeout=15)
        write(
            root / "autostart.json",
            {"path": str(path), "content": content, "disable": disable},
        )
    except (OSError, subprocess.SubprocessError):
        # Missing systemd --user, a denied launchctl bootstrap and similar
        # policy refusals all leave the hook-started gateway as the fallback.
        path.unlink(missing_ok=True)
        raise ServiceBlocked("user service registration was refused") from None


def disable(root):
    from .native_install import read

    path = root / "autostart.json"
    if not path.exists():
        return
    record = read(path)
    if record.get("kind") == "windows-task":
        from .windows_native import unregister

        return unregister(root)
    # Disabling is deliberately not stopping: existing hosts keep forwarding.
    # The gateway retires itself later and exits 0, which KeepAlive honours.
    subprocess.run(record["disable"], check=True, capture_output=True, timeout=15)
    service = Path(record["path"])
    if service.exists() and service.read_text() == record["content"]:
        service.unlink()


def unload(root):
    """Stop and unregister a service that no host was ever routed to."""
    from .native_install import read

    path = root / "autostart.json"
    if not path.exists():
        return
    record = read(path)
    if record.get("kind") == "windows-task":
        from .windows_native import unregister

        return unregister(root)
    command = list(record["disable"])
    if command[:2] == ["launchctl", "disable"]:
        target = command[2]
        subprocess.run(["launchctl", "bootout", target], capture_output=True, timeout=15)
        subprocess.run(["launchctl", "enable", target], capture_output=True, timeout=15)
    elif command[:3] == ["systemctl", "--user", "disable"]:
        subprocess.run([*command[:3], "--now", *command[3:]], capture_output=True, timeout=15)
    service = Path(record["path"])
    if service.exists() and service.read_text() == record["content"]:
        service.unlink()
    path.unlink(missing_ok=True)
