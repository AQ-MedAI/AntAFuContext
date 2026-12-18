#!/usr/bin/env python3
"""Replay recorded Codex conversations through the gateway's summary matching.

For each recent rollout under ~/.codex/sessions with enough turns, a summary of
the history up to its middle user turn is prepared; every later turn's input
is then matched against it (LocalProxy.matching_artifact, exact prefix). The
script reports how often a summary would have been used, so a change to the
matching rule or to what Codex sends shows up here. Reads only; nothing is
sent anywhere.

    .venv/bin/python scripts/replay_codex_matching.py [--limit 40]
"""
import argparse
import glob
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from afu_context.local_proxy import (  # noqa: E402
    Artifact, LocalProxy, compact_replacement, prefix_digest, safe_prefix,
)


def history(path):
    items = []
    for line in open(path, encoding="utf-8"):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("type") == "response_item" and isinstance(row.get("payload"), dict):
            items.append(row["payload"])
    lead = 0
    while lead < len(items) and items[lead].get("role") in ("system", "developer"):
        lead += 1
    return items[lead:]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=40)
    args = parser.parse_args()
    root = os.environ.get("CODEX_HOME", os.path.expanduser("~/.codex"))
    files = sorted(glob.glob(os.path.join(root, "sessions/*/*/*/*.jsonl")), key=os.path.getmtime)[-args.limit:]
    stats = dict(sessions=0, requests=0, applied=0)
    for path in files:
        items = history(path)
        users = [k for k, m in enumerate(items) if m.get("role") == "user"]
        if len(users) < 4:
            continue
        middle = users[len(users) // 2]
        prefix = safe_prefix(items[: middle + 1], "responses")
        if not prefix:
            continue
        stats["sessions"] += 1
        proxy = LocalProxy("http://127.0.0.1:9", "responses", 200)
        proxy.artifacts["k"] = Artifact(len(prefix), compact_replacement(prefix, "S", "responses"),
                                        prefix_digest(prefix, "responses"))
        for later in users[users.index(middle) + 1:]:
            request = items[: later + 1]
            stats["requests"] += 1
            stats["applied"] += proxy.matching_artifact("k", request) is not None
    print(json.dumps(stats))
    return 0 if stats["applied"] == stats["requests"] else 1


if __name__ == "__main__":
    sys.exit(main())
