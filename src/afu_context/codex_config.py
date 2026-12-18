"""Write Codex's config.toml through Codex itself (``codex app-server``).

Codex's app-server edits the user config the way Codex reads it (no duplicate
keys, comments kept) and refuses a write when the file changed since it was
read (``expectedVersion``). AFU reads the user layer, computes its edits from
that content, and writes them with the version it read; on a conflict it reads
again and recomputes, up to three times.

``Unavailable`` means this Codex cannot do it (not found, too old, does not
start): callers fall back to editing the file themselves. A config Codex cannot
parse is not a reason to fall back; it is reported.
"""

from __future__ import annotations

import json
import os
import platform
import queue
import shutil
import subprocess
import sys
import threading
from pathlib import Path

ATTEMPTS = 3
TIMEOUT = 20
PACKAGES = {
    ("darwin", "arm64"): ("@openai/codex-darwin-arm64", "aarch64-apple-darwin"),
    ("darwin", "x64"): ("@openai/codex-darwin-x64", "x86_64-apple-darwin"),
    ("linux", "arm64"): ("@openai/codex-linux-arm64", "aarch64-unknown-linux-musl"),
    ("linux", "x64"): ("@openai/codex-linux-x64", "x86_64-unknown-linux-musl"),
    ("win32", "arm64"): ("@openai/codex-win32-arm64", "aarch64-pc-windows-msvc"),
    ("win32", "x64"): ("@openai/codex-win32-x64", "x86_64-pc-windows-msvc"),
}
DESKTOP = ("/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex",
           "/Applications/Codex.app/Contents/Resources/codex")


class Unavailable(Exception):
    """This Codex cannot write its config for AFU; edit the file directly."""


class Conflict(ValueError):
    """The config kept changing while AFU tried to write it; nothing was written."""


class Rejected(ValueError):
    """Codex refused the config or the edit (for example it cannot parse the file)."""

    def __init__(self, reason="codex_rejected_config"):
        super().__init__(reason)


class NoWrite(Exception):
    """Raised by a ``mutate`` callback: keep the file as it is, return ``result``."""

    def __init__(self, result=None):
        super().__init__()
        self.result = result


def _machine():
    system = {"darwin": "darwin", "linux": "linux", "win32": "win32"}.get(sys.platform)
    arch = platform.machine().lower()
    if sys.platform == "darwin" and arch == "x86_64":
        # An x86_64 Python under Rosetta reports x86_64 on Apple silicon.
        try:
            if subprocess.run(["sysctl", "-n", "hw.optional.arm64"], capture_output=True,
                              text=True, timeout=5).stdout.strip() == "1":
                arch = "arm64"
        except (OSError, subprocess.SubprocessError):
            pass
    arch = {"x86_64": "x64", "amd64": "x64", "arm64": "arm64", "aarch64": "arm64"}.get(arch, arch)
    return system, arch


def _native_from_npm(launcher: Path):
    """The native binary an npm ``@openai/codex`` launcher (bin/codex.js) runs."""
    package_root = launcher.resolve().parent.parent
    manifest = package_root / "package.json"
    try:
        if json.loads(manifest.read_text(encoding="utf-8")).get("name") != "@openai/codex":
            return None
    except (OSError, ValueError):
        return None
    found = PACKAGES.get(_machine())
    if not found:
        return None
    package, triple = found
    name = "codex.exe" if sys.platform == "win32" else "codex"
    for vendor in (package_root / "node_modules" / package / "vendor",
                   package_root.parent / package / "vendor",
                   package_root / "vendor"):
        candidate = vendor / triple / "bin" / name
        # only the binary inside the fixed Codex package layout.
        if candidate.is_file() and candidate.resolve().is_relative_to(vendor.resolve()):
            return candidate
    return None


def executable(env=None):
    """The Codex binary to run, or None."""
    env = os.environ if env is None else env
    override = env.get("AFU_CODEX_BIN")
    if override is not None:
        return Path(override) if override and Path(override).is_file() else None
    found = shutil.which("codex", path=env.get("PATH"))
    if found:
        path = Path(found)
        if path.resolve().suffix == ".js" or path.suffix.lower() in (".cmd", ".ps1"):
            native = _native_from_npm(path.resolve() if path.resolve().suffix == ".js"
                                      else path.parent / "node_modules" / "@openai" / "codex" / "bin" / "codex.js")
            if native:
                return native
        else:
            return path
    if sys.platform == "darwin":
        for candidate in DESKTOP:
            if Path(candidate).is_file():
                return Path(candidate)
    return None


class AppServer:
    """One short-lived ``codex app-server --stdio`` for a config directory."""

    def __init__(self, directory: Path, env=None):
        binary = executable(env)
        if binary is None:
            raise Unavailable("codex_not_found")
        environment = dict(os.environ if env is None else env)
        environment["CODEX_HOME"] = str(directory)
        try:
            self.process = subprocess.Popen(
                [str(binary), "app-server", "--stdio"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, env=environment, text=True, encoding="utf-8",
            )
        except OSError as error:
            raise Unavailable("codex_start_failed") from error
        self.lines: queue.Queue = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()
        self.next_id = 0
        try:
            self.call("initialize", {"clientInfo": {"name": "afu-context", "version": "1"}})
            self._send({"jsonrpc": "2.0", "method": "initialized"})
        except Rejected as error:
            self.close()
            raise Unavailable("codex_initialize_failed") from error
        except Exception:
            self.close()
            raise

    def _read(self):
        for line in self.process.stdout:
            self.lines.put(line)
        self.lines.put(None)

    def _send(self, message):
        try:
            self.process.stdin.write(json.dumps(message) + "\n")
            self.process.stdin.flush()
        except (OSError, ValueError) as error:
            raise Unavailable("codex_exited") from error

    def call(self, method, params):
        self.next_id += 1
        ident = self.next_id
        self._send({"jsonrpc": "2.0", "id": ident, "method": method, "params": params})
        while True:
            try:
                line = self.lines.get(timeout=TIMEOUT)
            except queue.Empty as error:
                raise Unavailable("codex_timeout") from error
            if line is None:
                raise Unavailable("codex_exited")
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if not isinstance(message, dict) or message.get("id") != ident:
                continue  # Notifications (status changes) and unrelated output.
            error = message.get("error")
            if error:
                code = error.get("code")
                text = str(error.get("message", ""))
                data = error.get("data") if isinstance(error.get("data"), dict) else {}
                if data.get("config_write_error_code") == "configVersionConflict":
                    raise Conflict("config_version_conflict")
                if code == -32601 or "unknown variant" in text:
                    raise Unavailable("method_not_supported")
                raise Rejected("codex_rejected_config")
            return message.get("result") or {}

    def user_layer(self):
        result = self.call("config/read", {"includeLayers": True})
        for layer in result.get("layers") or []:
            name = layer.get("name") if isinstance(layer, dict) else None
            if isinstance(name, dict) and name.get("type") == "user":
                return layer.get("version"), layer.get("config") or {}
        raise Unavailable("no_user_layer")

    def close(self):
        process = getattr(self, "process", None)
        if process is None:
            return
        try:
            process.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def key_path(keys):
    """Codex's dotted key path; segments other than bare keys are quoted."""
    parts = []
    for key in keys:
        if key and all(c.isalnum() or c in "_-" for c in key):
            parts.append(key)
        else:
            parts.append(json.dumps(key))
    return ".".join(parts)


def changes(before, after, keys=()):
    """Edits turning one config into another: ``(keys, value)``, None removes.

    Only what differs is written, so content AFU does not change is left as
    Codex keeps it. A table removed as a whole is one removal (no empty table
    header is left behind).
    """
    edits = []
    for key in list(before) + [k for k in after if k not in before]:
        path = (*keys, key)
        if key not in after:
            edits.append((list(path), None))
        elif key not in before:
            edits.append((list(path), after[key]))
        elif isinstance(before[key], dict) and isinstance(after[key], dict):
            edits.extend(changes(before[key], after[key], path))
        elif before[key] != after[key]:
            edits.append((list(path), after[key]))
    return edits


def edit(directory: Path, mutate, env=None):
    """Change the user config through Codex, based on its latest content.

    ``mutate(config)`` changes a plain copy of the current user config in
    place and returns a result; raising ``NoWrite(result)`` keeps the file
    untouched. After a conflict it runs again on the newer content. Returns
    the result of the attempt that was written (or that needed no change).
    """
    import copy
    server = AppServer(directory, env)
    try:
        for _ in range(ATTEMPTS):
            version, config = server.user_layer()
            wanted = copy.deepcopy(config)
            try:
                result = mutate(wanted)
            except NoWrite as skip:
                return skip.result
            edits = changes(config, wanted)
            if not edits:
                return result
            payload = [{"keyPath": key_path(keys), "value": value, "mergeStrategy": "replace"}
                       for keys, value in edits]
            try:
                server.call("config/batchWrite", {"edits": payload, "expectedVersion": version})
                return result
            except Conflict:
                continue
        raise Conflict("config_version_conflict")
    finally:
        server.close()
