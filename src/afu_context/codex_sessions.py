"""Rebind Codex conversations created under AFU 0.1.2's own provider.

AFU 0.1.2 routed Codex through a custom provider named ``afu_native``. Codex
binds every conversation to the provider that created it, so once AFU routes
the built-in ``openai`` provider instead, those conversations can no longer be
resumed (Codex Desktop refuses them). The provider id ``afu_native`` was owned
by AFU, so changing exactly that value back to ``openai`` is safe. Nothing else
in Codex's data is touched; any failure leaves the record as it was.
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import time
from pathlib import Path

OLD = "afu_native"
NEW = "openai"
# A conversation still being written is skipped and retried on the next install.
QUIET_SECONDS = 120


def _inside(path: Path, root: Path) -> bool:
    try:
        return path.resolve().is_relative_to(root.resolve())
    except (OSError, ValueError):
        return False


def _rewrite_first_line(path: Path) -> bool:
    """Swap the provider in the leading session_meta line; True if changed."""
    if path.is_symlink() or not path.is_file():
        return False
    before = path.stat()
    if time.time() - before.st_mtime < QUIET_SECONDS:
        return False
    with path.open("rb") as source:
        first = source.readline()
        try:
            meta = json.loads(first)
        except ValueError:
            return False
        payload = meta.get("payload") if isinstance(meta, dict) else None
        if meta.get("type") != "session_meta" or not isinstance(payload, dict) or payload.get("model_provider") != OLD:
            return False
        payload["model_provider"] = NEW
        line = json.dumps(meta, ensure_ascii=False, separators=(",", ":")).encode() + (b"\n" if first.endswith(b"\n") else b"")
        fd, temp = tempfile.mkstemp(prefix=".afu-", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as target:
                if os.name != "nt":
                    os.fchmod(target.fileno(), before.st_mode & 0o777)
                target.write(line)
                while chunk := source.read(1 << 20):
                    target.write(chunk)
                target.flush()
                os.fsync(target.fileno())
            after = path.stat()
            if (after.st_size, after.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
                os.unlink(temp)  # Written meanwhile: leave it for a later run.
                return False
            if os.name == "nt":
                # Windows cannot replace an open source. ReplaceFile preserves
                # the existing session ACL instead of inheriting a new one.
                source.close()
                _windows_replace(path, temp)
            else:
                os.replace(temp, path)
            return True
        except BaseException:
            try:
                os.unlink(temp)
            except OSError:
                pass
            raise


def _windows_replace(path, temporary):
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    replace = kernel.ReplaceFileW
    replace.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR,
                        wintypes.DWORD, wintypes.LPVOID, wintypes.LPVOID]
    replace.restype = wintypes.BOOL
    # retain the existing file's ACL; no permission-error fallback.
    if not replace(str(path), str(temporary), None, 0, None, None):
        raise ctypes.WinError(ctypes.get_last_error())


def rebind(codex_home: Path) -> dict:
    codex_home = Path(codex_home)
    files = {}
    databases = sorted(codex_home.glob("state_*.sqlite"))
    for database in databases:
        try:
            with sqlite3.connect(f"file:{database}?mode=rw", uri=True, timeout=5) as db:
                rows = db.execute("select id, rollout_path from threads where model_provider = ?", (OLD,)).fetchall()
                for thread, rollout in rows:
                    files[thread] = (database, Path(rollout) if rollout else None)
        except sqlite3.Error:
            continue
    # Conversations the database does not list (older Codex, archived copies).
    listed = {str(r.resolve()) for _, r in files.values() if r is not None}
    for folder in ("sessions", "archived_sessions"):
        for rollout in (codex_home / folder).glob("**/rollout-*.jsonl"):
            if str(rollout.resolve()) in listed:
                continue
            try:
                with rollout.open("rb") as f:
                    head = f.readline(1 << 16)
            except OSError:
                continue
            if b'"model_provider":"afu_native"' in head:
                files.setdefault(str(rollout), (None, rollout))
    changed, deferred = 0, 0
    for thread, (database, rollout) in files.items():
        file_ok = True
        if rollout is not None and _inside(rollout, codex_home):
            try:
                with rollout.open("rb") as f:
                    pending = b'"model_provider":"afu_native"' in f.readline(1 << 16)
                if pending:
                    file_ok = _rewrite_first_line(rollout)
            except OSError:
                file_ok = False
        if not file_ok:
            deferred += 1
            continue
        if database is not None:
            try:
                with sqlite3.connect(f"file:{database}?mode=rw", uri=True, timeout=5) as db:
                    db.execute("update threads set model_provider = ? where id = ? and model_provider = ?", (NEW, thread, OLD))
            except sqlite3.Error:
                deferred += 1
                continue
        changed += 1
    return {"rebound": changed, "deferred": deferred}
