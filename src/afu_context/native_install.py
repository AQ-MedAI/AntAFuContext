"""Opt-in native CLI integration. Credentials remain owned by the host.

A private, fixed loopback route is installed once. Hooks restart its daemon;
removal restores owned settings and leaves live clients a passthrough route.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import copy
import hashlib
import json
import os
import re
import secrets
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path

import tomlkit

from afu_host_integrations import claude as claude_host
from afu_host_integrations import codex as codex_host

from .local_proxy import LocalProxy, checked_upstream


def WINDOWS():
    """Whether host integrations are written for Windows (patchable in tests)."""
    return os.name == "nt"


def atomic(path, text):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink():
        raise ValueError("refusing to replace a symlink configuration")
    fd, name = tempfile.mkstemp(prefix=".afu-", dir=path.parent)
    try:
        if os.name == "posix" and path.exists():
            # Keep the user's permissions on files we edit in place.
            os.fchmod(fd, path.stat().st_mode & 0o777)
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, path)
        if os.name == "posix":
            directory_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def read(path):
    if path.is_symlink():
        raise ValueError("symlink configuration is not supported")
    if not path.exists():
        return tomlkit.document() if path.suffix == ".toml" else {}
    text = path.read_text(encoding="utf-8-sig")
    return tomlkit.parse(text) if path.suffix == ".toml" else json.loads(text)


def dumps(path, value):
    if path.suffix == ".toml":
        return tomlkit.dumps(value)
    return json.dumps(value, indent=2, ensure_ascii=False) + "\n"


def text(path):
    """Exact current file text; '' when the file does not exist."""
    if path.is_symlink():
        raise ValueError("symlink configuration is not supported")
    return path.read_text(encoding="utf-8-sig") if path.exists() else ""


def atomic_bytes(path, data):
    """atomic() for exact bytes (BOM, CRLF and spacing preserved)."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink():
        raise ValueError("refusing to replace a symlink configuration")
    fd, name = tempfile.mkstemp(prefix=".afu-", dir=path.parent)
    try:
        if os.name == "posix" and path.exists():
            os.fchmod(fd, path.stat().st_mode & 0o777)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, path)
        if os.name == "posix":
            directory_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def parsed(path, value):
    """Parse document text the same way read() does; None when unparseable."""
    try:
        document = tomlkit.parse(value) if path.suffix == ".toml" else json.loads(value.lstrip("\ufeff"))
        return json.loads(json.dumps(plain(document)))
    except (ValueError, TypeError):
        return None


def write(path, value):
    """Write a parsed document, or exact text when value is already a string."""
    atomic(path, value if isinstance(value, str) else dumps(path, value))


@contextmanager
def lock(root, name="install.lock", *, blocking=True):
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(
        root / name, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600
    )
    try:
        if os.name == "nt":
            from .windows_native import lock_byte, unlock_byte

            lock_byte(fd)
            try:
                yield
            finally:
                unlock_byte(fd)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            yield
    finally:
        os.close(fd)


def get(tree, keys):
    for key in keys:
        if key not in tree:
            return False, None
        tree = tree[key]
    # Strip TOML wrappers before saving the ownership receipt.
    return True, plain(tree)


def plain(value):
    """JSON-safe copy of a TOML/JSON value; TOML dates become ISO strings."""
    if isinstance(value, dict):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if hasattr(value, "unwrap"):
        return plain(value.unwrap())
    return value


def put(tree, keys, exists, value):
    for key in keys[:-1]:
        tree = tree.setdefault(key, {})
    if exists:
        tree[keys[-1]] = value
    else:
        tree.pop(keys[-1], None)


def url(config):
    return f"http://127.0.0.1:{config['port']}/{config['capability']}"


def health_info(config):
    try:
        # Do not send localhost capabilities through a user's HTTP proxy.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url(config) + "/_afu/health", timeout=0.5) as r:
            value = json.load(r)
            return value if isinstance(value, dict) else {}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def healthy(config):
    return health_info(config).get("service") == "afu-native-1"


NETWORK_ENV = (
    "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy",
    "NO_PROXY", "no_proxy", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE",
    # Set only by `afuctx repair --network`: a verified route (or verified direct).
    "AFU_VERIFIED", "AFU_DIRECT",
)
PROXY_VARS = ("https_proxy", "http_proxy", "all_proxy")


COMMAND_MARKER = "<!-- Managed by AntAFuContext; removed by `afuctx remove`. -->"
LEGACY_COMMAND_MARKERS = ("<!-- Managed by AFU Context; removed by `afuctx remove`. -->",)


def _is_owned_command_text(text):
    return COMMAND_MARKER in text or any(m in text for m in LEGACY_COMMAND_MARKERS)
# Shell comment appended to the status line command AFU installs.
STATUSLINE_MARKER = "# afu-context-statusline"


def status_command_file(host, directory, kind="status"):
    """Where the host looks for an AFU command.

    Claude Code: commands/afuctx/<kind>.md -> /afuctx:<kind>
    Codex: skills/afuctx-<kind>/SKILL.md -> $afuctx-<kind> (Codex 0.15x no longer
    lists custom prompts, but loads user skills from $CODEX_HOME/skills).
    """
    if host == "claude":
        return directory / "commands" / "afuctx" / f"{kind}.md"
    return directory / "skills" / f"afuctx-{kind}" / "SKILL.md"


COMMAND_KINDS = ("status", "dashboard")
STATUS_COMMAND_NAME = {"claude": "/afuctx:status", "codex": "$afuctx-status"}
UI_COMMAND_NAME = {"claude": "/afuctx:dashboard", "codex": "$afuctx-dashboard"}
# Earlier 0.1.3 builds placed a Codex prompt here; removed on upgrade if unedited.
LEGACY_CODEX_PROMPT = Path("prompts") / "afu-status.md"


def status_command_text(host, state, kind="status"):
    """Command file bodies. Windows hosts run these in PowerShell."""
    windows = WINDOWS()
    permission_note = (
        "If sandbox permissions block the command, request the required access "
        "through the host permission flow, then retry. Do not change ACLs or "
        "copy private runtime state.\n\n"
    ) if windows else ""
    if windows:
        from .windows_native import powershell_quote as q
        def run(args):
            return "& " + " ".join(q(a) for a in args)
    else:
        q = shlex.quote
        def run(args):
            return shlex.join(args)
    base = [sys.executable, "-m", "afu_context.local_cli"]
    if kind == "dashboard":
        call = run([*base, "ui", "--state", str(state)])
        if host == "claude":
            return (
                "---\n"
                "description: Open the afuctx dashboard in the browser\n"
                + ("shell: powershell\n" if windows else "")
                + "---\n"
                f"{COMMAND_MARKER}\n"
                + (f"!`{call} 2>&1 | Select-Object -First 3`\n\n" if windows else f"!`{call} 2>&1 | head -n 3`\n\n")
                + "Tell the user in their language that the afuctx dashboard was opened in the "
                "browser, and show the link above in case it did not open. Do nothing else.\n"
            )
        link_call = run([*base, "ui", "--state", str(state), "--link-only"])
        return (
            "---\n"
            "name: afuctx-dashboard\n"
            "description: Open the afuctx dashboard in the browser. Use only when the user "
            "invokes $afuctx-dashboard or explicitly asks to open the AFU dashboard.\n"
            "---\n"
            f"{COMMAND_MARKER}\n"
            f"Run this read-only {'PowerShell' if windows else 'shell'} command:\n\n`{link_call}`\n\n"
            "Show the verified dashboard URL as a clickable link. If a browser-opening tool "
            "is available and permitted, open that exact URL. Do not say it opened unless confirmed.\n\n"
            "If the command is denied or no dashboard is running, show the user this command "
            "to run in their own terminal, then retry the read-only command after they start it:\n\n"
            f"`{call}`\n\n"
            "Do not start a server in the sandbox, change ACLs, copy private state, "
            "or invent a dashboard URL. Do not change any files.\n"
        )
    status = [*base, "status", host, "--brief", "--state", str(state), "--session"]
    if host == "claude":
        # ${CLAUDE_SESSION_ID} is substituted by Claude Code before running,
        # so it selects this conversation on every platform.
        call = run(status) + ' "${CLAUDE_SESSION_ID}"'
        return (
            "---\n"
            "description: Show AFU context compaction status for this session\n"
            + ("shell: powershell\n" if windows else "")
            + "---\n"
            f"{COMMAND_MARKER}\n"
            + (f"!`{call} 2>&1 | Select-Object -First 12`\n\n" if windows else f"!`{call} 2>&1 | head -n 12`\n\n")
            + "Report the AFU status above to the user briefly and in their language. "
            "Do not run other commands or change anything.\n"
        )
    # Codex exports the conversation id to shell commands as CODEX_THREAD_ID;
    # it is the same id the gateway sees, so only this conversation is shown.
    call = run(status) + (' "$env:CODEX_THREAD_ID"' if windows else ' "$CODEX_THREAD_ID"')
    return (
        "---\n"
        "name: afuctx-status\n"
        "description: Show AFU context-compaction status for Codex. Use only when the user "
        "invokes $afuctx-status or explicitly asks for AFU status.\n"
        "---\n"
        f"{COMMAND_MARKER}\n"
        + (f"Run this read-only PowerShell command:\n\n`{call}`\n\n" if windows else
         f"Run exactly this read-only shell command once and nothing else:\n\n`{call}`\n\n")
        + permission_note
        + "Then report its output to the user briefly and in their language; it describes "
        "this conversation. Do not change any files.\n"
    )


def install_status_command(host, directory, state, previous=None, kind="status"):
    """Best effort: a missing slash command never blocks the integration."""
    if previous and previous.get("path") != str(status_command_file(host, directory, kind)):
        remove_status_command(previous)
        previous = None
    if host == "codex" and kind == "status":
        legacy = directory / LEGACY_CODEX_PROMPT
        try:
            text = legacy.read_text(encoding="utf-8", errors="replace") if legacy.is_file() and not legacy.is_symlink() else ""
            # Only a file AFU generated (marker plus generated command line).
            if _is_owned_command_text(text) and "afu_context.local_cli" in text:
                legacy.unlink()
        except OSError:
            pass
    path = status_command_file(host, directory, kind)
    text = status_command_text(host, state, kind)
    try:
        if path.is_symlink():
            return None
        if path.exists() and not _is_owned_command_text(path.read_text(encoding="utf-8", errors="replace")):
            return None  # The user's own command of the same name wins.
        created = [] if not previous else list(previous.get("created_dirs", []))
        parent = path.parent
        while parent != directory and not parent.exists():
            created.append(str(parent))
            parent = parent.parent
        if WINDOWS() and host == "codex":
            # reject redirected parents before writing an executable skill.
            from .windows_native import redirected_skill_path
            if redirected_skill_path(path):
                return None
        atomic(path, text)
        if WINDOWS() and host == "codex":
            from .windows_native import inherit_skill_permissions
            inherit_skill_permissions(path)
        return {"path": str(path), "digest": hashlib.sha256(text.encode()).hexdigest(),
                "created_dirs": created}
    except OSError:
        return None


def remove_status_command(record):
    if not record:
        return
    path = Path(record["path"])
    try:
        if path.is_file() and not path.is_symlink() and hashlib.sha256(path.read_bytes()).hexdigest() == record["digest"]:
            path.unlink()
        # Deepest first; only directories AFU created and that are now empty.
        for created in sorted(record.get("created_dirs", []), key=len, reverse=True):
            folder = Path(created)
            if folder.is_dir() and not folder.is_symlink() and not any(folder.iterdir()):
                folder.rmdir()
    except OSError:
        pass


def remember_network(root, environ=None):
    """Record proxy/TLS settings seen by the installer or a host hook.

    The gateway reaches the same upstream as the host, so it needs the host's
    proxy. A later non-empty view replaces the stored one; an empty view (for
    example a terminal without proxy variables) never erases it.
    """
    environ = os.environ if environ is None else environ
    current = {k: environ[k] for k in NETWORK_ENV if environ.get(k) and not k.startswith("AFU_")}
    # NO_PROXY alone is an exception list, not a proxy: such a view must not
    # replace a recorded proxy (an upgrade run from a plain terminal would
    # leave the new gateway trying direct connections).
    if not any(k.lower() in PROXY_VARS for k in current):
        return False
    path = root / "network-env.json"
    existing = read(path)
    if existing.get("AFU_VERIFIED") == "1" or existing.get("AFU_DIRECT") == "1":
        # A route verified by `afuctx repair --network` is kept until the next
        # repair; a hook's view of a terminal's variables is not verified.
        return False
    if existing == current:
        return False
    write(path, current)
    return True


def reroute(root):
    """Look for a working route to the model again and record it (gateway self-repair).

    The same discovery and verification as `afuctx repair --network`; only a
    route that answered is written to this generation's network-env.json,
    which the running gateway re-reads on its next request.
    """
    from .management import repair_network
    receipt = read(root / "install.json")
    if not receipt or receipt.get("removed"):
        return None
    result = repair_network(root.parent.parent, receipt["host"], receipt.get("directory"), location=root)
    if result.get("status") != "repaired":
        return None
    apply_network(root)
    route = result.get("route") or "direct"
    return "direct" if route == "direct" else route.split("://", 1)[0]


def dotenv(path):
    """Network variables from a dotenv file (KEY=VALUE or export KEY=VALUE)."""
    values = {}
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 1024 * 1024:
            return values
        lines = path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    except OSError:
        return values
    for line in lines:
        line = line.strip()
        if line.startswith("export "):
            line = line[len("export "):].strip()
        key, sep, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not sep or key not in NETWORK_ENV or key.startswith("AFU_"):
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        if value and "$" not in value and "`" not in value:
            values[key] = value
    return values


def has_proxy(record):
    return isinstance(record, dict) and any(
        isinstance(k, str) and k.lower() in PROXY_VARS and v for k, v in record.items())


_OWN_NETWORK_ENV = None


def apply_network(root):
    """Adopt recorded proxy/TLS settings in a running gateway.

    Variables the gateway process was started with always win; values adopted
    from the record are refreshed when a host hook records a newer view.
    aiohttp reads proxy variables per request, so no restart is needed.
    """
    global _OWN_NETWORK_ENV
    if _OWN_NETWORK_ENV is None:
        _OWN_NETWORK_ENV = {k for k in NETWORK_ENV if os.environ.get(k)}
    try:
        recorded = read(root / "network-env.json")
    except (OSError, ValueError):
        return
    # A route `afuctx repair --network` verified replaces even the variables
    # the gateway was started with: those may name a proxy port that changed.
    verified = isinstance(recorded, dict) and (recorded.get("AFU_VERIFIED") == "1" or recorded.get("AFU_DIRECT") == "1")
    for key in NETWORK_ENV:
        if key in _OWN_NETWORK_ENV and not verified:
            continue
        value = recorded.get(key) if isinstance(recorded, dict) else None
        if isinstance(value, str) and value:
            os.environ[key] = value
        else:
            os.environ.pop(key, None)


def start(root):
    with lock(root, "startup.lock"):
        config = read(root / "service.json")
        if healthy(config):
            return
        if os.name == "nt" and (root / "autostart.json").exists():
            from .windows_native import run_registered

            run_registered(root)
            for _ in range(80):
                if healthy(config):
                    return
                time.sleep(0.05)
            raise ValueError("registered Windows gateway did not become healthy")
        output = os.open(
            root / "daemon.log",
            os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        try:
            child = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "afu_context.native_install",
                    "serve",
                    "--state",
                    str(root),
                    "--no-standby",
                ],
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=output,
                close_fds=True,
                start_new_session=os.name != "nt",
                creationflags=(
                    subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                )
                if os.name == "nt"
                else 0,
            )
        finally:
            os.close(output)
        for _ in range(100):
            if healthy(config):
                return
            if child.poll() is not None:
                break
            time.sleep(0.05)
        raise ValueError(
            "local gateway failed to start; host settings were not activated"
        )


def host_windows(root):
    """Windows Claude Code reported to the AFU status line, by model id."""
    from .statusline import read_windows
    return read_windows(root)


def host_session_windows(root):
    """Windows Claude Code reported to the AFU status line, by session."""
    from .statusline import read_session_windows
    return read_session_windows(root)


def host_catalog_path(root):
    """Codex's local model catalog cache in the integrated config directory."""
    try:
        receipt = read(root / "install.json")
    except (OSError, ValueError):
        return None
    if receipt.get("host") != "codex" or not receipt.get("directory"):
        return None
    path = Path(receipt["directory"]) / "models_cache.json"
    return None if path.is_symlink() else path


def generation_tag(root):
    """Short tag of a gateway generation for its log file names."""
    name = Path(root).name
    tag = name.split("-generation-")[1] if "-generation-" in name else "base"
    return re.sub(r"[^A-Za-z0-9]", "", tag)[:40] or "base"


def codex_artifact_store(root: Path) -> Path:
    """Keep ready summaries with their host profile (Codex or Claude Code) across gateway restarts and upgrades."""
    base = re.sub(r"-generation-[0-9a-f]{12}$", "", root.name)
    return root.with_name(base + ".summaries") / "ready.sqlite3"


def remove_codex_artifact_store(root: Path) -> bool:
    from .platform_runtime import validate_owned

    path = codex_artifact_store(root)
    try:
        validate_owned(path.parent, private=True)
    except FileNotFoundError:
        return True
    except (OSError, ValueError):
        return False
    try:
        for suffix in ("", "-journal", "-wal", "-shm"):
            path.with_name(path.name + suffix).unlink(missing_ok=True)
        path.parent.rmdir()
        return True
    except OSError:
        return False


def verified_pac_fallback(root):
    """Only reuse a direct probe made after PAC detection for this installation."""
    try:
        check = read(root / "network-check.json")
        route = check.get("route", {})
        return (check.get("status") == "reachable" and route.get("route") == "direct"
                and route.get("ok") is True and any(
                    a.get("source") == "system" and a.get("reason") == "pac_unsupported"
                    for a in check.get("attempts", [])))
    except (OSError, ValueError, AttributeError, TypeError):
        return False


async def serve(root, standby=True):
    from .local_cli import JsonLog

    config = read(root / "service.json")
    apply_network(root)
    # Another process may already serve this route. A supervised service stands
    # by instead of crash-looping on the port; a hook-started daemon just leaves.
    while await asyncio.to_thread(healthy, config):
        if not standby or (root / "retirement-complete").exists():
            return False
        await asyncio.sleep(5)
    proxy = LocalProxy(
        config["upstream"],
        config["protocol"],
        config["window"],
        config["ratio"],
        # <state>/logs, shared by all generations: removing a retired
        # generation's directory never removes its history.
        JsonLog(
            root.parent.parent / "logs",
            quiet=True,
            host="claude" if config["protocol"] == "messages" else "codex",
            generation=generation_tag(root),
        ),
        port=config["port"],
        capability=config["capability"],
        enabled=lambda: not (root / "disabled").exists(),
        # Shared by all generations of this integration (same parent dir).
        rewritten_store=root.parent / (root.name.split("-generation-")[0] + ".rewritten-sessions"),
        artifact_store=codex_artifact_store(root) if not WINDOWS() else None,
        host_catalog=lambda: host_catalog_path(root),
        host_windows=lambda: host_windows(root),
        host_session_windows=lambda: host_session_windows(root),
        reroute=lambda: reroute(root),
        pac_direct_verified=verified_pac_fallback(root),
    )
    from .lifecycle import GatewayLifecycle
    stop = asyncio.Event()
    lifecycle = GatewayLifecycle(root, stop)
    lifecycle.proxy = proxy
    proxy.lifecycle = lifecycle
    watcher = None
    try:
        await proxy.start()
        watcher = asyncio.create_task(lifecycle.watch())
        atomic(root / "pid", str(os.getpid()))
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            if os.name == "nt":
                signal.signal(sig, lambda _s, _f: loop.call_soon_threadsafe(stop.set))
            else:
                loop.add_signal_handler(sig, stop.set)
        await stop.wait()
    finally:
        stop.set()
        if watcher:
            await watcher
        await proxy.close()


def install(
    host,
    directory,
    root,
    *,
    upstream=None,
    window=None,
    ratio=None,
    auth="chatgpt",
    autostart=False,
    service_home=None,
    previous_root=None,
    management_pointer=None,
):
    directory = directory.expanduser().resolve()
    root = root.expanduser().resolve()
    if WINDOWS():
        from .windows_native import secure_directory

        secure_directory(root)
    elif not WINDOWS() and os.name != "posix":
        raise ValueError("unsupported native integration platform")
    with lock(root):
        receipt_path = root / "install.json"
        if receipt_path.exists():
            receipt = read(receipt_path)
            if receipt["host"] != host or receipt["directory"] != str(directory):
                raise ValueError("state directory belongs to a different host")
            if receipt.get("removed"):
                raise ValueError(
                    "this installation was removed; use a new state directory"
                )
            # A later user edit must never be silently overwritten on reinstall.
            for change in receipt["changes"]:
                exists, value = get(read(Path(change["file"])), change["keys"])
                if not exists or value != change["installed"]:
                    raise ValueError(
                        "host settings changed; remove/reconcile AFU before reinstalling"
                    )
            start(root)
            return {"installed": True, "reused": True, "host": host}
        config_path = directory / (
            "settings.json" if host == "claude" else "config.toml"
        )
        previous = read(Path(previous_root) / "install.json") if previous_root else None
        originals = {}
        original_text = {}
        def baseline(path):
            current = read(path)
            originals[path] = copy.deepcopy(current)
            # Keep exact bytes only for ordinary config sizes; larger files are
            # restored through the structured edit path instead.
            if path.exists() and not path.is_symlink() and path.stat().st_size <= 1024 * 1024:
                original_text[str(path)] = base64.b64encode(path.read_bytes()).decode()
            if previous:
                if previous.get("host") != host or previous.get("directory") != str(directory):
                    raise ValueError("upgrade ownership mismatch")
                for change in reversed(previous["changes"]):
                    if Path(change["file"]) != path:
                        continue
                    if get(current, change["keys"]) != (True, change["installed"]):
                        raise ValueError("host settings changed; upgrade refused")
                    put(current, change["keys"], change["existed"], change["previous"])
                if path == Path(previous["hooks_file"]):
                    for event in ("SessionStart", "UserPromptSubmit"):
                        entries = current.get("hooks", {}).get(event, [])
                        owned = owned_hook(previous, event)
                        if owned not in entries:
                            raise ValueError("owned hook changed; upgrade refused")
                        entries.remove(owned)
                if previous.get("hook_trust") and path == config_path:
                    # Trust for the previous generation's hooks goes with them.
                    from .codex_trust import drop
                    drop(current, previous["hook_trust"])
            return current
        tree = baseline(config_path)
        if host == "claude":
            if tree.get("disableAllHooks"):
                raise ValueError(
                    "host hooks are disabled; native integration was not installed"
                )
            upstream = (
                upstream
                or tree.get("env", {}).get("ANTHROPIC_BASE_URL")
                or os.environ.get("ANTHROPIC_BASE_URL")
                or "https://api.anthropic.com"
            )
        else:
            if tree.get("model_provider", "openai") != "openai":
                raise ValueError(
                    "existing custom provider requires explicit integration; nothing was changed"
                )
            if (
                tree.get("features", {}).get("hooks") is False
                or tree.get("features", {}).get("codex_hooks") is False
            ):
                raise ValueError(
                    "host hooks are disabled; native integration was not installed"
                )
            # Profile-specific providers would bypass the installed route.
            if any("model_provider" in p for p in tree.get("profiles", {}).values()):
                raise ValueError(
                    "profile provider overrides require explicit integration; nothing was changed"
                )
            # A user-set openai_base_url (company gateway etc.) stays the upstream.
            upstream = upstream or tree.get("openai_base_url") or (
                "https://chatgpt.com/backend-api/codex"
                if auth == "chatgpt"
                else "https://api.openai.com/v1"
            )
        upstream = checked_upstream(upstream)
        # Validate settings before reserving any persistent route.
        LocalProxy(
            upstream, "messages" if host == "claude" else "responses", window, ratio
        )
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        config = {
            "upstream": upstream,
            "protocol": "messages" if host == "claude" else "responses",
            "window": window,
            "auth": auth,
            "ratio": ratio,
            "port": port,
            "capability": secrets.token_urlsafe(32),
        }
        command = shlex.join(
            [
                sys.executable,
                "-m",
                "afu_context.native_install",
                "start",
                "--state",
                str(root),
            ]
        )
        handler = {"type": "command", "command": command, "timeout": 10}
        if WINDOWS():
            if host == "claude":
                # Claude Code runs a hook in PowerShell when shell is set.
                from .windows_native import hook_command

                handler.update(command=hook_command(root), shell="powershell")
            else:
                # Codex runs hooks through cmd.exe /C and prefers commandWindows.
                from .windows_native import cmd_hook_command

                handler.update(command=cmd_hook_command(root), commandWindows=cmd_hook_command(root))
        hook = {
            "matcher": "",
            "hooks": [handler],
        }
        # Codex ignores a matcher on UserPromptSubmit and hashes the hook as if
        # it had none; an empty matcher there makes a trust entry the CLI wrote
        # look modified. Claude Code keeps the same group for both events.
        prompt_hook = {"hooks": [handler]} if host == "codex" else hook
        changes = []

        existing_parents = []

        def change(path, document, keys, value):
            if len(keys) > 1 and get(document, keys[:-1])[0]:
                existing_parents.append(keys[:-1])
            existed, previous = get(document, keys)
            changes.append(
                {
                    "file": str(path),
                    "keys": keys,
                    "existed": existed,
                    "previous": previous,
                    "installed": value,
                }
            )
            put(document, keys, True, value)

        if host == "claude":
            change(config_path, tree, ["env", "ANTHROPIC_BASE_URL"], url(config))
            # Claude Code reports the model window only to its status line
            # command. Wrap the user's command (kept and run unchanged) so the
            # gateway learns the window without a manual --context-window.
            existing_line = get(tree, ["statusLine"])[1]
            if isinstance(existing_line, dict) and STATUSLINE_MARKER in str(existing_line.get("command", "")):
                existing_line = None  # A previous AFU wrapper, not the user's.
            chained = existing_line.get("command") if isinstance(existing_line, dict) and existing_line.get("type") == "command" else None
            if existing_line is None or chained:
                write(root / "statusline-chain.json", {"command": chained})
                wrapper = dict(existing_line) if isinstance(existing_line, dict) else {"type": "command", "padding": 0}
                wrapper["type"] = "command"
                if WINDOWS():
                    # Claude Code runs the status line in Git Bash when present,
                    # otherwise in PowerShell. Forward-slash paths in double
                    # quotes, without "&", run unchanged in both; the marker is a
                    # comment in both shells.
                    from .windows_native import shell_neutral_command
                    wrapper["command"] = shell_neutral_command([sys.executable, "-m", "afu_context.statusline", "--state", str(root)]) + " " + STATUSLINE_MARKER
                else:
                    wrapper["command"] = shlex.join([sys.executable, "-m", "afu_context.statusline", "--state", str(root)]) + " " + STATUSLINE_MARKER
                change(config_path, tree, ["statusLine"], wrapper)
            hooks_path, hooks = config_path, tree
        else:
            # Route Codex's built-in "openai" provider through AFU instead of
            # adding a provider: Codex binds each conversation to its
            # provider, so a separate provider would strand existing sessions
            # (and sessions created while AFU is installed after removal).
            change(config_path, tree, ["openai_base_url"], url(config))
            hooks_path = directory / "hooks.json"
            hooks = baseline(hooks_path)
        # Save just our hook groups separately so removal preserves later hooks.
        tree_base = copy.deepcopy(tree) if host == "codex" else None

        def plan_hooks(hooks):
            """Add AFU's hook groups; for Codex, the trust entries that go with them.

            Can run again on a newer hooks.json (Codex adds hooks there too):
            the trust entries then start from the config as first read.
            """
            nonlocal tree
            for event in ("SessionStart", "UserPromptSubmit"):
                hooks.setdefault("hooks", {}).setdefault(event, []).append(prompt_hook if event == "UserPromptSubmit" else hook)
            trust_entries, hook_trust, fallback_trust = {}, "not_required", {}
            if host == "codex":
                tree = copy.deepcopy(tree_base)
                # The desktop app never asks to trust hooks; record trust for AFU's
                # own two hooks when the recipe is confirmed against this file.
                from . import codex_trust
                check = codex_trust.recipe_check(str(hooks_path), hooks, codex_trust.state_table(tree))
                if check == "mismatch" or os.environ.get("AFU_CODEX_TRUST_HOOKS", "1") == "0":
                    hook_trust = "manual"
                else:
                    wanted = {**codex_trust.owned_entries(str(hooks_path), hooks, hook, ("SessionStart",)),
                              **codex_trust.owned_entries(str(hooks_path), hooks, prompt_hook, ("UserPromptSubmit",))}
                    # Entries tomlkit can place safely (the fallback); Codex itself
                    # lays the table out and records them all.
                    fallback_trust = codex_trust.add(tree, wanted)
                    trust_entries = dict(wanted)
                    hook_trust = "recorded" if check == "verified" else "recorded_unverified"
            return trust_entries, hook_trust, fallback_trust

        trust_entries, hook_trust, fallback_trust = plan_hooks(hooks)
        from .diagnostics import build_info

        receipt = {
            **build_info(),
            "host": host,
            "directory": str(directory),
            "changes": changes,
            "hook": hook,
            "prompt_hook": prompt_hook,
            "hook_trust": trust_entries,
            "hooks_file": str(hooks_path),
            "removed": False,
            "previous_generation": str(previous_root) if previous_root else None,
            # An upgrade starts from files the previous generation already
            # changed; what existed before AFU is the previous record.
            "existing_parents": previous.get("existing_parents", []) if previous else existing_parents,
            "created_files": previous.get("created_files", []) if previous else [str(f) for f in (config_path, hooks_path) if not f.exists()],
            # Exact pre-AFU file text, so removal restores formatting byte for
            # byte when the user changed nothing else. Upgrades keep the first.
            "original_text": previous.get("original_text", {}) if previous else {f: original_text[f] for f in original_text if original_text[f]},
            "runtime_prefix": sys.prefix,
            "lifecycle_protocol": 1,
        }
        write(root / "service.json", config)
        remember_network(root)
        loopback_hint = loopback_bypass_hint(dict(os.environ, **(dotenv(directory / ".env") if host == "codex" else {})))
        # The system proxy (macOS) can also catch the host's requests to the
        # local gateway: hosts then keep reconnecting through the proxy app.
        try:
            from .doctor import system_proxy_loopback
            status, detail = system_proxy_loopback()
            system_hint = detail if status in ("action_needed", "unknown") and os.environ.get("AFU_SKIP_SYSTEM_PROXY_CHECK") != "1" else None
        except Exception:  # noqa: BLE001 - advice only; never blocks install
            system_hint = None
        if host == "codex" and not has_proxy(read(root / "network-env.json")):
            # Codex loads <CODEX_HOME>/.env into its own process (and its hooks),
            # so a proxy kept there is the one Codex uses, even when the
            # installing terminal has none.
            remember_network(root, dotenv(directory / ".env"))
        if previous_root and not has_proxy(read(root / "network-env.json")):
            # This run saw no proxy; keep the one the previous gateway was using.
            inherited = read(Path(previous_root) / "network-env.json")
            if has_proxy(inherited):
                write(root / "network-env.json", inherited)
        # Verify the gateway can reach the model before taking over the host's
        # route: a first install that cannot connect keeps the host as it was,
        # and an upgrade keeps the previous generation that works.
        network = verify_network(upstream, read(root / "network-env.json"))
        if network["status"] == "unreachable" and os.environ.get("AFU_SKIP_NETWORK_CHECK") != "1":
            raise ValueError("cannot reach " + upstream_label(upstream) + " (" + network["reason"] + "); "
                             + "nothing was changed. " + network["hint"])
        if network.get("route", {}).get("source") == "system" and not has_proxy(read(root / "network-env.json")):
            note = {"system_proxy": network["route"]["route"]}
        else:
            note = {}
        write(root / "network-check.json", {**network, **note})
        # Register/start before changing the native route. Installation failure
        # cannot leave the host routed to a missing service, and must not leave
        # a receipt or a running gateway that blocks a clean retry.
        committed = journaled = False
        startup = "manual"
        try:
            if autostart:
                from .native_service import ServiceBlocked, register

                try:
                    register(root, home=service_home)
                    startup = "service"
                except ServiceBlocked:
                    # Endpoint policy may forbid writing login items. The hooks
                    # already restart the gateway for every new host session.
                    startup = "hooks"
                    autostart = False
            if autostart:
                # A freshly installed interpreter/dependency tree may take several
                # seconds to load. Never activate the host route before readiness.
                deadline = time.monotonic() + 30
                while not healthy(config) and time.monotonic() < deadline:
                    time.sleep(0.05)
                if not healthy(config):
                    raise ValueError("registered gateway did not become healthy")
            else:
                start(root)
            receipt["startup"] = startup
            write(receipt_path, receipt)
            # Journal is durable before the first host config mutation. Pointer and
            # configs are completed/recovered as one logical transaction.
            from .upgrade_transaction import prepare, recover, holds
            if host == "codex":
                # hooks.json may have gained entries (Codex writes it too) since
                # it was read: plan AFU's hook groups again on the newer file.
                for _ in range(3):
                    if read(hooks_path) == originals[hooks_path]:
                        break
                    hooks = baseline(hooks_path)
                    trust_entries, hook_trust, fallback_trust = plan_hooks(hooks)
                    receipt["hook_trust"] = trust_entries
                    if not previous:
                        receipt["original_text"] = {f: original_text[f] for f in original_text if original_text[f]}
                        receipt["created_files"] = [str(f) for f in (config_path, hooks_path) if not f.exists()]
                    write(receipt_path, receipt)
            candidates = {hooks_path: hooks, config_path: tree}
            pending = {}
            if host == "codex":
                # Codex writes its own config.toml (see codex_config); the
                # journal knows the keys until the written text is known.
                expected = [{"keys": c["keys"], "value": c["installed"]} for c in changes if Path(c["file"]) == config_path]
                expected += [{"keys": ["hooks", "state", k, "trusted_hash"], "value": v} for k, v in trust_entries.items()]
                pending = {config_path: expected}
                candidates.pop(config_path)
            # Codex recomputes its edits from the file's current content, so
            # only the documents AFU writes itself must still be as read.
            if any(read(path) != original for path, original in originals.items() if path in candidates):
                raise ValueError("configuration changed during preparation")
            prepare(root, receipt, originals, candidates, management_pointer, pending)
            # From here the journal owns recovery (finish or exact rollback).
            journaled = (root / "upgrade-pending.json").exists()
            if pending:
                try:
                    recorded = _install_codex_config(root, config_path, tree, originals[config_path], previous, changes, trust_entries, fallback_trust)
                except Exception:
                    if not holds(config_path, expected):
                        # Nothing reached the host file: no recovery to run.
                        (root / "upgrade-pending.json").unlink(missing_ok=True)
                        journaled = False
                    raise
                if recorded != trust_entries:
                    hook_trust = "manual"
                    receipt["hook_trust"] = recorded
                    write(receipt_path, receipt)
            if recover(root) != "committed":
                raise ValueError("candidate unavailable; original route retained")
            committed = True
        finally:
            if not committed and not journaled:
                abandon(root)
        state = Path(management_pointer).parent.parent if management_pointer else root.parent.parent
        command_record = install_status_command(host, directory, state, (previous or {}).get("status_command"))
        ui_record = install_status_command(host, directory, state, (previous or {}).get("ui_command"), kind="dashboard")
        if command_record and ui_record:
            # Directories created for either command are AFU's; remove them
            # (when empty) whichever command is removed last.
            shared = sorted(set(command_record["created_dirs"]) | set(ui_record["created_dirs"]))
            command_record["created_dirs"] = ui_record["created_dirs"] = shared
        if ui_record:
            receipt = read(receipt_path)
            receipt["ui_command"] = ui_record
            write(receipt_path, receipt)
        if command_record:
            receipt = read(receipt_path)
            receipt["status_command"] = command_record
            write(receipt_path, receipt)
        return {
            "installed": True,
            "host": host,
            "startup": startup,
            "status_command": STATUS_COMMAND_NAME[host] if command_record else None,
            "ui_command": UI_COMMAND_NAME[host] if ui_record else None,
            "hook_trust_required": host == "codex" and hook_trust == "manual",
            "hook_trust": hook_trust,
            "restart_existing_clients": True,
            **({"network_hint": loopback_hint} if loopback_hint else {}),
            **({"system_proxy_hint": system_hint} if system_hint else {}),
            **({"network_route": read(root / "network-check.json").get("route", {}).get("route")} if (root / "network-check.json").exists() else {}),
        }


def loopback_bypass_hint(environ):
    """A note when the host would send its local-gateway requests through a proxy.

    The host reaches AFU at http://127.0.0.1; with HTTP_PROXY/ALL_PROXY set and
    no NO_PROXY entry for loopback, some clients route even that through the
    proxy, which cannot reach the user's machine.
    """
    proxy = any(environ.get(k) for k in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"))
    if not proxy:
        return None
    entries = {e.strip().lower() for e in (environ.get("NO_PROXY") or environ.get("no_proxy") or "").split(",")}
    if {"127.0.0.1", "localhost"} & entries or "*" in entries:
        return None
    return ("your proxy variables do not exclude the local gateway; if requests fail with proxy errors, "
            "add 127.0.0.1,localhost to NO_PROXY (for example in ~/.zshrc or <CODEX_HOME>/.env)")


def upstream_label(upstream):
    from urllib.parse import urlsplit
    parts = urlsplit(upstream)
    return f"{parts.scheme}://{parts.hostname}"


def verify_network(upstream, recorded=None, environ=None, timeout=10):
    """Probe the routes the gateway would use; no credentials or request body are sent."""
    import asyncio
    from .network_route import candidate_routes, choose_route, Route
    from .local_proxy import LocalProxy
    from urllib.parse import urlsplit
    import ipaddress
    host = urlsplit(upstream).hostname or ""
    try:
        loopback = host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = False
    environ = os.environ if environ is None else environ
    routes = [Route(None, "direct")] if loopback else candidate_routes(
        upstream, environ, recorded if has_proxy(recorded) else {}, system=LocalProxy.system_proxy_now)
    def probe():
        return asyncio.run(choose_route(upstream, routes, timeout=timeout))

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        good, attempts = probe()
    else:
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(1) as pool:
            good, attempts = pool.submit(probe).result()
    result = {"status": "reachable" if good else "unreachable",
              "attempts": [a.summary() for a in attempts]}
    if good:
        result["route"] = good.summary()
        return result
    reasons = [a.reason for a in attempts]
    reason = next((r for r in reasons if r.startswith("proxy_")), reasons[0] if reasons else "transport_error")
    from .management import NETWORK_HINTS, REPAIR_HINT
    result.update(reason=reason, hint=NETWORK_HINTS.get(reason, "").replace(
        REPAIR_HINT, "check your proxy, then run the install again"))
    return result


def codex_edit(root, path, mutate):
    """Change config.toml through Codex; record what it wrote as AFU's own.

    ``mutate(tree)`` edits a plain mapping of the user config and returns a
    result. Returns ``(result, True)`` when Codex did the write, or
    ``(None, False)`` when this Codex cannot (the caller edits the file
    itself). A config Codex rejects, or that keeps changing, is an error.
    """
    from . import codex_config
    try:
        result = codex_config.edit(path.parent, mutate)
    except codex_config.Unavailable:
        return None, False
    except codex_config.Conflict as error:
        raise ValueError("config_version_conflict") from error
    except codex_config.Rejected as error:
        raise ValueError("codex_rejected_config") from error
    return result, True


def _install_codex_config(root, path, tree, original, previous, changes, trust_entries, fallback_trust):
    """Apply an install's config.toml changes through Codex, then settle the journal.

    The edits are recomputed from the content Codex reads at write time, so a
    change made by Codex or the desktop app since ``baseline`` is kept rather
    than overwritten; the keys AFU owns are checked again on that content.
    Returns the trust entries actually recorded.
    """
    from . import codex_trust
    from .upgrade_transaction import settle
    mine = [c for c in changes if Path(c["file"]) == path]

    def mutate(current):
        for change in mine:
            exists, value = get(current, change["keys"])
            if (exists, value) != (change["existed"], change["previous"]):
                if previous and (exists, value) == (True, previous_value(previous, change["keys"])):
                    continue  # The previous generation's route: replaced below.
                raise ValueError("configuration changed during preparation")
        if previous and previous.get("hook_trust"):
            codex_trust.drop(current, previous["hook_trust"])
        for change in mine:
            put(current, change["keys"], True, change["installed"])
        if trust_entries:
            codex_trust.add(current, trust_entries)
        return None

    _, done = codex_edit(root, path, mutate)
    if not done:
        # This Codex cannot write for AFU: write the prepared document ourselves.
        if read(path) != original:
            raise ValueError("configuration changed during preparation")
        rendered = dumps(path, tree).rstrip("\n") + "\n"
        settle(root, path, rendered)
        write(path, rendered)
        return fallback_trust
    settle(root, path, text(path))
    return trust_entries


def previous_value(previous, keys):
    for change in previous.get("changes", []):
        if change["keys"] == keys:
            return change["installed"]
    return None


def owned_hook(receipt, event):
    """AFU's hook group for an event; older receipts used one group for both."""
    if event == "UserPromptSubmit" and "prompt_hook" in receipt:
        return receipt["prompt_hook"]
    return receipt["hook"]


def created_files(receipt):
    return {Path(f) for f in receipt.get("created_files", [])}


def had_parent(receipt, change):
    """Whether the parent container existed before install (recorded per install)."""
    return tuple(change["keys"][:-1]) in {tuple(k) for k in receipt.get("existing_parents", [])}


def abandon(root):
    """Undo a failed, uncommitted install: no host settings were changed yet."""
    from .native_service import unload

    try:
        unload(root)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    pid_file = root / "pid"
    try:
        pid = int(pid_file.read_text())
        # Only stop our own gateway: the pid must still answer on this
        # install's private route, never an unrelated process that reused it.
        config = read(root / "service.json")
        info = health_info(config) if config else {}
        if pid > 0 and pid != os.getpid() and info.get("pid") == pid:
            os.kill(pid, signal.SIGTERM)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    for name in ("install.json", "upgrade-pending.json", "service.json", "pid"):
        (root / name).unlink(missing_ok=True)


def _write_owned(root, receipt, documents):
    """Write host files AFU changes and remember their bytes as AFU's own.

    Removal restores the user's original bytes when a file still holds exactly
    what AFU last wrote (written_digest); pause and resume write such files
    too, so they update that record.
    """
    written = dict(receipt.get("written_digest") or {})
    for path, tree in documents.items():
        rendered = dumps(path, tree)
        if path.suffix == ".toml":
            rendered = rendered.rstrip("\n") + "\n" if rendered.strip() else ""
        atomic(path, rendered)
        if str(path) in written:
            written[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
    if written != receipt.get("written_digest"):
        receipt["written_digest"] = written
        write(root / "install.json", receipt)


def _apply_owned(root, receipt, mutate):
    """Apply ``mutate(path, tree)`` to each file AFU changed and write it.

    Codex's config.toml goes through Codex (codex_edit) when this Codex can
    write it, with ``mutate`` run on the content Codex reads at that moment;
    every other file is read, changed and written by AFU. Returns the
    conflicts ``mutate`` reported.
    """
    conflicts = []
    documents = {}
    files = []
    for change in receipt["changes"]:
        path = Path(change["file"])
        if path not in files:
            files.append(path)
    written = dict(receipt.get("written_digest") or {})
    for path in files:
        if path.is_symlink():
            raise ValueError("symlink configuration is not supported")
        if not path.exists():
            conflicts.extend(mutate(path, None))
            continue
        if receipt.get("host") == "codex" and path.name == "config.toml":
            result, done = codex_edit(root, path, lambda current: mutate(path, current))
            if done:
                conflicts.extend(result)
                if str(path) in written:
                    written[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
                continue
        tree = read(path)
        conflicts.extend(mutate(path, tree))
        documents[path] = tree
    if written != receipt.get("written_digest"):
        receipt["written_digest"] = written
        write(root / "install.json", receipt)
    _write_owned(root, receipt, documents)
    return conflicts


def pause_locked(root, reason="user"):
    """Send the host straight to its model again; keep everything else.

    The routing keys AFU set (Codex openai_base_url, Claude ANTHROPIC_BASE_URL
    and status line) go back to their values before install, only where the
    current value is still AFU's. Hooks, hook trust, the receipt, runtime,
    logs and summaries stay; the hooks do nothing while paused. A running
    gateway keeps forwarding for sessions already connected to it.
    """
    receipt = read(root / "install.json")
    if not receipt or receipt.get("removed"):
        raise ValueError("not installed")
    files = {Path(change["file"]) for change in receipt["changes"]}
    for path in files:
        if path.is_symlink():
            raise ValueError("symlink configuration is not supported")
    if (root / "paused").exists():
        return {"paused": True, "already_paused": True, "settings_conflicts_preserved": []}
    atomic(root / "paused", json.dumps({"time": time.time(), "reason": reason}) + "\n")
    atomic(root / "disabled", "compression paused; existing clients retain forwarding\n")

    def mutate(path, tree):
        conflicts = []
        if tree is None:
            return conflicts
        for change in reversed(receipt["changes"]):
            if Path(change["file"]) != path:
                continue
            existed, current = get(tree, change["keys"])
            if existed and current == change["installed"]:
                put(tree, change["keys"], change["existed"], change["previous"])
            elif (existed, current) != (change["existed"], change["previous"]):
                conflicts.append(".".join(change["keys"]))
        return conflicts

    conflicts = _apply_owned(root, receipt, mutate)
    return {"paused": True, "settings_conflicts_preserved": conflicts}


def resume_locked(root, *, start_gateway=True):
    """Route the host through AFU again (undo pause_locked).

    A key is written back only if it still has its value from before install;
    one the user changed while paused is left alone and reported.
    """
    receipt = read(root / "install.json")
    if not receipt or receipt.get("removed"):
        raise ValueError("not installed")
    if not (root / "paused").exists():
        return {"resumed": False, "not_paused": True, "settings_conflicts_preserved": []}

    def mutate(path, tree):
        conflicts = []
        for change in receipt["changes"]:
            if Path(change["file"]) != path:
                continue
            if tree is None:
                # Deleted by the user while paused: never recreate it.
                conflicts.append(".".join(change["keys"]))
                continue
            existed, current = get(tree, change["keys"])
            if (existed, current) == (change["existed"], change["previous"]):
                put(tree, change["keys"], True, change["installed"])
            elif not (existed and current == change["installed"]):
                conflicts.append(".".join(change["keys"]))
        return conflicts

    conflicts = _apply_owned(root, receipt, mutate)
    (root / "paused").unlink(missing_ok=True)
    (root / "disabled").unlink(missing_ok=True)
    if start_gateway:
        start(root)
    return {"resumed": True, "settings_conflicts_preserved": conflicts}


def remove_locked(root):
    receipt = read(root / "install.json")
    files = {Path(change["file"]) for change in receipt["changes"]} | {Path(receipt["hooks_file"])}
    # Validate before changing anything, so a failure never leaves a half-removed
    # install (disabled compression but the host still routed to the gateway).
    for path in files:
        if path.is_symlink():
            raise ValueError("symlink configuration is not supported")
    missing = {path for path in files if not path.exists()}
    atomic(
        root / "disabled", "compression disabled; existing clients retain forwarding\n"
    )
    hooks_file = Path(receipt["hooks_file"])
    codex = receipt.get("host") == "codex"
    config_file = Path(receipt["directory"]) / "config.toml" if receipt.get("hook_trust") and receipt.get("directory") else None
    if config_file and config_file.exists():
        files.add(config_file)

    def restore(path, tree):
        """Undo everything AFU put into one document; returns the conflicts found."""
        conflicts = []
        mine = [c for c in receipt["changes"] if Path(c["file"]) == path]
        for change in reversed(mine):
            existed, current = get(tree, change["keys"])
            if existed and current == change["installed"]:
                put(tree, change["keys"], change["existed"], change["previous"])
            elif (existed, current) != (change["existed"], change["previous"]):
                conflicts.append(".".join(change["keys"]))
        if path == hooks_file:
            hooks = tree.get("hooks", {})
            for event in ("SessionStart", "UserPromptSubmit"):
                entries = hooks.get(event, [])
                if owned_hook(receipt, event) in entries:
                    entries.remove(owned_hook(receipt, event))
                    if not entries:
                        hooks.pop(event, None)
        if path == config_file:
            from .codex_trust import drop
            drop(tree, receipt["hook_trust"])
        if path == hooks_file and "hooks" in tree and not tree["hooks"]:
            tree.pop("hooks")
        for change in mine:
            # Drop parent tables AFU created (e.g. Claude "env") once emptied again.
            parent = change["keys"][:-1]
            # Receipts from older releases lack this record; keep their containers.
            if parent and not change["existed"] and "existing_parents" in receipt:
                found, value = get(tree, parent)
                if found and value == {} and not had_parent(receipt, change):
                    put(tree, parent, False, None)
        return conflicts

    conflicts = []
    written_digests = dict(receipt.get("written_digest") or {})
    for path in sorted(files, key=str):
        if path in missing:
            continue  # The user deleted it after install; never recreate it.
        tree = read(path)
        found = restore(path, tree)
        if not tree and path in created_files(receipt):
            conflicts.extend(found)
            path.unlink(missing_ok=True)
            continue
        saved = receipt.get("original_text", {}).get(str(path))
        written = written_digests.get(str(path))
        untouched = written is not None and hashlib.sha256(path.read_bytes()).hexdigest() == written
        if saved is not None and untouched:
            raw = base64.b64decode(saved)
            if parsed(path, raw.decode("utf-8-sig", errors="replace")) == json.loads(json.dumps(plain(tree))):
                conflicts.extend(found)
                atomic_bytes(path, raw)
                continue
        if codex and path.name == "config.toml":
            result, done = codex_edit(root, path, lambda current: restore(path, current))
            if done:
                conflicts.extend(result)
                continue
        conflicts.extend(found)
        rendered = dumps(path, tree)
        if path.suffix == ".toml":
            rendered = rendered.rstrip("\n") + "\n" if rendered.strip() else ""
        atomic(path, rendered)
    from .native_service import disable

    try:
        disable(root)
        service_cleanup = True
    except (OSError, ValueError, subprocess.SubprocessError):
        service_cleanup = False
    # Older clients keep forwarding, but removal disables compression across
    # only this integration's recorded generations. Never rewrite their routes.
    previous = receipt.get("previous_generation")
    visited = {root.resolve()}
    while previous:
        ancestor = Path(previous).resolve()
        if ancestor in visited or ancestor.parent != root.resolve().parent:
            break
        visited.add(ancestor)
        old = read(ancestor / "install.json")
        if old.get("host") != receipt["host"] or old.get("directory") != receipt["directory"]:
            break
        atomic(ancestor / "disabled", "compression disabled; forwarding retained\n")
        try:
            disable(ancestor)
        except (OSError, ValueError, subprocess.SubprocessError):
            service_cleanup = False
        previous = old.get("previous_generation")
    atomic(root / "retired", "integration removed; retire after tracked clients exit\n")
    remove_status_command(receipt.get("status_command"))
    remove_status_command(receipt.get("ui_command"))
    cache_removed = None
    if receipt.get("host") in ("codex", "claude") and receipt.get("directory") and not WINDOWS():
        # A low-level remove --state may target a retired generation directly.
        # A newer installation using the profile still owns the shared cache.
        _, profile = default_paths(receipt["host"], receipt["directory"])
        pointer = root.parent.parent / "integrations" / (profile.name + ".json")
        if root.parent.name != "native" or read(pointer).get("location", root.name) == root.name:
            cache_removed = remove_codex_artifact_store(root)
    receipt["removed"] = True
    write(root / "install.json", receipt)
    return {
        "removed": True,
        "settings_conflicts_preserved": conflicts,
        "existing_clients": "passthrough",
        **({"summary_cache_removed": cache_removed} if cache_removed is not None else {}),
        "service_autostart_removed": service_cleanup,
        "service_error": None if service_cleanup else "autostart_cleanup_failed",
    }


def default_paths(host, directory=None):
    env = claude_host.CONFIG_ENV if host == "claude" else codex_host.CONFIG_ENV
    directory = (
        Path(
            directory
            or os.environ.get(
                env, Path.home() / (claude_host.CONFIG_DIRECTORY if host == "claude" else codex_host.CONFIG_DIRECTORY)
            )
        )
        .expanduser()
        .resolve()
    )
    suffix = hashlib.sha256(str(directory).encode()).hexdigest()[:16]
    return (
        directory,
        Path.home() / ".local/share/afu-context/native" / f"{host}-{suffix}",
    )


def main(argv=None):
    values = list(sys.argv[1:] if argv is None else argv)
    if values and values[0] in ("install", "upgrade", "status", "remove") and len(values)>1 and values[1] in ("claude", "codex"):
        from .management import main as manage
        return manage(values)
    p = argparse.ArgumentParser(
        description="Install native CLI routing without changing login credentials"
    )
    p.add_argument("action", choices=["install", "remove", "start", "serve", "status"])
    p.add_argument("host", nargs="?", choices=["claude", "codex"])
    p.add_argument("--config-dir")
    p.add_argument("--state", type=Path)
    p.add_argument("--no-standby", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--upstream")
    p.add_argument(
        "--no-autostart",
        action="store_true",
        help="start without registering an OS user service; rerun after reboot",
    )
    p.add_argument("--context-window", type=lambda x: None if x == "auto" else int(x), default=None)
    p.add_argument("--ratio", type=lambda x: None if x == "auto" else float(x))
    p.add_argument("--auth", choices=["chatgpt", "api-key"], default="chatgpt")
    args = p.parse_args(argv)
    if args.host:
        directory, root = default_paths(args.host, args.config_dir)
    elif args.state:
        directory, root = None, args.state
    else:
        p.error("host or --state is required")
    root = (args.state or root).resolve()
    try:
        if args.action == "install":
            if not args.host:
                p.error("install requires a host")
            result = install(
                args.host,
                directory,
                root,
                upstream=args.upstream,
                window=args.context_window,
                ratio=args.ratio,
                auth=args.auth,
                autostart=not args.no_autostart,
            )
        elif args.action == "remove":
            with lock(root):
                result = remove_locked(root)
        elif args.action == "status":
            result = {
                "healthy": healthy(read(root / "service.json")),
                "disabled": (root / "disabled").exists(),
            }
        elif args.action == "start":
            from .lifecycle import register_hook_client
            from .upgrade_transaction import recover
            if (root / "paused").exists():
                return 0  # Paused by the user (afuctx off): the hook does nothing.
            with lock(root, "lifecycle.lock"):
                register_hook_client(root)
                try:
                    remember_network(root)
                except (OSError, ValueError):
                    pass
                recover(root)
                start(root)
            return 0  # Hook output must not inject text into the conversation.
        else:
            if asyncio.run(serve(root, standby=not args.no_standby)) is False:
                return 0
            # launchd/systemd restart a gateway that stopped for any reason
            # other than retirement (KeepAlive SuccessfulExit=false).
            return 0 if (root / "retirement-complete").exists() else 75
        print(json.dumps(result))
        return 0
    except Exception:  # noqa: BLE001 -- CLI boundary must not expose credentials.
        # Never include raw config, upstream URLs, headers, or auth details.
        print(
            "AFU native integration failed; settings conflict or local service unavailable. See AFU state directory.",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
