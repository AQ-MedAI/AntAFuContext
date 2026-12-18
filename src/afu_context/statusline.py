"""Learn Claude Code's context window from its status line input.

Claude Code does not send the model window to the API or to hooks, but it
passes it to the status line command on every refresh::

    {"model": {"id": "claude-opus-5-5"}, "context_window": {"context_window_size": 1000000}}

AFU installs itself as the status line command. It records the window per
model in the gateway state directory, then runs the user's own status line
command (if any) with the identical input and passes its output through, so
the status bar looks exactly as before.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

WINDOWS_FILE = "host-windows.json"
# The window per Claude Code session: requests carry the same session id
# (x-claude-code-session-id), so no model name has to match. Keyed by the
# same opaque tag the gateway logs (sha256 prefix), never the raw id.
SESSION_WINDOWS_FILE = "host-session-windows.json"
SESSION_LIMIT = 64
# Claude Code runs the status line often; keep it fast and never block it.
CHAIN_TIMEOUT_SECONDS = 5


def record(state: Path, data: dict) -> bool:
    """Store {model id: window} from one status line payload."""
    model = data.get("model")
    model_id = model.get("id") if isinstance(model, dict) else model
    window = (data.get("context_window") or {}).get("context_window_size")
    if not isinstance(model_id, str) or not model_id or len(model_id) > 200:
        return False
    if type(window) is not int or not 1 <= window <= 1_000_000_000:
        return False
    session = data.get("session_id")
    changed = False
    if isinstance(session, str) and 0 < len(session) <= 200:
        changed = _store(Path(state) / SESSION_WINDOWS_FILE, session_tag(session), {"model": model_id, "window": window})
    return _store(Path(state) / WINDOWS_FILE, model_id, window) or changed


def session_tag(session_id: str) -> str:
    """Same tag as the gateway's (local_proxy.session_tag), without importing it."""
    return hashlib.sha256(session_id.encode()).hexdigest()[:16]


def _store(path: Path, key: str, value) -> bool:
    try:
        current = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, ValueError):
        current = {}
    if not isinstance(current, dict):
        current = {}
    if current.get(key) == value:
        return False
    current.pop(key, None)
    current[key] = value  # newest last, so the limit drops the oldest
    if len(current) > SESSION_LIMIT:
        current = dict(list(current.items())[-SESSION_LIMIT:])
    from .native_install import write

    write(path, current)
    return True


def read_windows(state: Path) -> dict:
    try:
        value = json.loads((Path(state) / WINDOWS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in value.items() if isinstance(k, str) and type(v) is int and v > 0} if isinstance(value, dict) else {}


def read_session_windows(state: Path) -> dict:
    """{session tag: {"model": status line model id, "window": int}}."""
    try:
        value = json.loads((Path(state) / SESSION_WINDOWS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(value, dict):
        return {}
    return {k: v for k, v in value.items() if isinstance(k, str) and isinstance(v, dict)
            and isinstance(v.get("model"), str) and type(v.get("window")) is int and v["window"] > 0}


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    state = Path(args[args.index("--state") + 1]) if "--state" in args else None
    raw = sys.stdin.buffer.read()
    if state is not None:
        try:
            record(state, json.loads(raw or b"{}"))
        except Exception:  # noqa: BLE001 -- the status bar must never break.
            pass
    chained = None
    if state is not None:
        try:
            saved = json.loads((Path(state) / "statusline-chain.json").read_text(encoding="utf-8"))
            chained = saved.get("command") if isinstance(saved, dict) else None
        except (OSError, ValueError):
            chained = None
    if isinstance(chained, str) and chained.strip():
        try:
            if os.name == "nt":
                # Run the user's command in the shell Claude Code itself uses:
                # Git Bash when installed, otherwise PowerShell.
                from .windows_native import git_bash
                bash = git_bash()
                argv = ([bash, "-c", chained] if bash else
                        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", chained])
                result = subprocess.run(argv, input=raw, capture_output=True,
                                        timeout=CHAIN_TIMEOUT_SECONDS, env=os.environ.copy())
            else:
                result = subprocess.run(
                    chained, shell=True, input=raw, capture_output=True,
                    timeout=CHAIN_TIMEOUT_SECONDS, env=os.environ.copy(),
                )
            sys.stdout.buffer.write(result.stdout)
            return result.returncode
        except (OSError, subprocess.SubprocessError):
            return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
