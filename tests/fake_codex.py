"""A stand-in for ``codex app-server --stdio`` (tests point AFU_CODEX_BIN here).

Reads and writes ``$CODEX_HOME/config.toml`` the way the real app-server
does for AFU's purposes: ``config/read`` returns the user layer with a version
derived from the parsed content, ``config/batchWrite`` applies dotted keyPath
edits (``null`` removes) when ``expectedVersion`` matches. Behaviour switches
are files in CODEX_HOME:

- ``conflicts``: a number; that many writes fail with configVersionConflict,
  and before each the file is changed by an "external" writer.
- ``no_method``: config/* methods answer -32601 (an older Codex).
- ``exit_early``: the process exits right away (does not start).
"""
import hashlib
import json
import os
import sys
import tomllib
from pathlib import Path

import tomlkit

HOME = Path(os.environ["CODEX_HOME"])
CONFIG = HOME / "config.toml"


def send(message):
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def version():
    text = CONFIG.read_text(encoding="utf-8") if CONFIG.exists() else ""
    data = tomllib.loads(text)
    return "sha256:" + hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()


def quoted_path(path):
    parts, current, quote = [], "", None
    i = 0
    while i < len(path):
        c = path[i]
        if quote:
            if c == "\\":
                current += path[i + 1]
                i += 2
                continue
            if c == quote:
                quote = None
            else:
                current += c
        elif c in "\"'":
            quote = c
        elif c == ".":
            parts.append(current)
            current = ""
        else:
            current += c
        i += 1
    parts.append(current)
    return parts


def apply(edits):
    document = tomlkit.parse(CONFIG.read_text(encoding="utf-8")) if CONFIG.exists() else tomlkit.document()
    for edit in edits:
        keys = quoted_path(edit["keyPath"])
        tree = document
        if edit["value"] is None:
            for key in keys[:-1]:
                if key not in tree:
                    tree = None
                    break
                tree = tree[key]
            if tree is not None:
                tree.pop(keys[-1], None)
            continue
        for key in keys[:-1]:
            if key not in tree:
                tree[key] = tomlkit.table()
            tree = tree[key]
        tree[keys[-1]] = edit["value"]
    text = tomlkit.dumps(document)
    tomllib.loads(text)
    CONFIG.write_text(text, encoding="utf-8")
    (HOME / "fake_writes").write_text(str(int((HOME / "fake_writes").read_text() if (HOME / "fake_writes").exists() else 0) + 1))


def main():
    if (HOME / "exit_early").exists():
        return 3
    for line in sys.stdin:
        message = json.loads(line)
        ident = message.get("id")
        method = message.get("method")
        params = message.get("params") or {}
        if ident is None:
            continue
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": ident, "result": {"userAgent": "fake", "codexHome": str(HOME)}})
            continue
        if (HOME / "no_method").exists():
            send({"jsonrpc": "2.0", "id": ident, "error": {"code": -32601, "message": "Method not found"}})
            continue
        try:
            if method == "config/read":
                data = tomllib.loads(CONFIG.read_text(encoding="utf-8")) if CONFIG.exists() else {}
                layer = {"name": {"type": "user", "file": str(CONFIG), "profile": None}, "version": version(), "config": data}
                send({"jsonrpc": "2.0", "id": ident, "result": {"config": data, "origins": {}, "layers": [layer]}})
            elif method == "config/batchWrite":
                conflicts = HOME / "conflicts"
                remaining = int(conflicts.read_text()) if conflicts.exists() else 0
                if remaining:
                    conflicts.write_text(str(remaining - 1))
                    CONFIG.write_text((CONFIG.read_text(encoding="utf-8") if CONFIG.exists() else "") + f'\nexternal_{remaining} = true\n', encoding="utf-8")
                    send({"jsonrpc": "2.0", "id": ident, "error": {"code": -32600, "message": "Configuration was modified since last read.",
                                                                     "data": {"config_write_error_code": "configVersionConflict"}}})
                    continue
                if params.get("expectedVersion") not in (None, version()):
                    send({"jsonrpc": "2.0", "id": ident, "error": {"code": -32600, "message": "Configuration was modified since last read.",
                                                                     "data": {"config_write_error_code": "configVersionConflict"}}})
                    continue
                apply(params["edits"])
                send({"jsonrpc": "2.0", "id": ident, "result": {"status": "ok", "version": version(), "filePath": str(CONFIG)}})
            else:
                send({"jsonrpc": "2.0", "id": ident, "error": {"code": -32601, "message": "Method not found"}})
        except tomllib.TOMLDecodeError as error:
            send({"jsonrpc": "2.0", "id": ident, "error": {"code": -32603, "message": f"failed to read configuration layers: {error}"}})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
