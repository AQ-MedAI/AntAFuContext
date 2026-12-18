"""Build a demo AFU state directory for dashboard screenshots.

All sessions are synthetic: made-up IDs, token counts and timings shaped like
real Claude Code / Codex / Pi traffic. No user data is read or written.

Usage: python scripts/dashboard_demo_state.py OUT_DIR
"""

import json
import random
import secrets
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path


def main(out: Path) -> None:
    rng = random.Random(20261106)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    build = {"version": "0.1.6", "build": "d" * 64}
    files = {}

    def emit(host, gen, row):
        path = out / "native" / f"{host}-demo{gen}" / "logs" / "events-1-demo.jsonl"
        if host == "pi":
            path = out / "logs" / "events-pi-demo.jsonl"
        files.setdefault(path, []).append({**build, "host": host, "runtime_id": f"demo-{host}", **row})

    def chat(host, sid, start, turns, window, ratio, per_turn, first, summary_s, cache=0.8):
        threshold = int(window * ratio)
        t = start
        context = first
        compacted_after = None
        artifact = None
        for turn in range(turns):
            t += timedelta(seconds=rng.randint(40, 140))
            emit(host, 1, {"event": "request_observed", "session": sid, "threshold": threshold,
                           "context_window": window, "request_scope": "host_session",
                           "request_id": secrets.token_hex(8), "time": t.isoformat()})
            applied = artifact is not None
            sent = compacted_after + (context - before) if applied else context
            row = {"event": "request_receipt", "session": sid, "request_scope": "host_session",
                   "upstream_success": True, "http_status": 200, "applied": applied,
                   "input_tokens": sent, "output_tokens": rng.randint(300, 2500),
                   "cache_read_input_tokens": int(sent * cache), "cache_usage_known": True,
                   "compression_wait_ms": 0, "request_id": secrets.token_hex(8),
                   "time": (t + timedelta(seconds=rng.randint(6, 30))).isoformat()}
            if applied:
                row.update(artifact_id=artifact, removed_tokens_estimate=before - compacted_after)
            emit(host, 1, row)
            emit(host, 1, {"event": "runtime_heartbeat", "session": sid, "context_window": window,
                           "threshold": threshold, "time": row["time"]})
            if artifact is None and context >= threshold:
                artifact = secrets.token_hex(12)
                st = datetime.fromisoformat(row["time"])
                emit(host, 1, {"event": "summary_started", "session": sid, "artifact_id": artifact,
                               "duration_ms": 0.0, "time": st.isoformat()})
                before = context
                compacted_after = int(context * rng.uniform(0.13, 0.2))
                emit(host, 1, {"event": "summary_ready", "session": sid, "artifact_id": artifact,
                               "duration_ms": summary_s * 1000, "input_tokens": context,
                               "output_tokens": rng.randint(2500, 6000),
                               "cache_read_input_tokens": int(context * 0.9), "cache_usage_known": True,
                               "time": (st + timedelta(seconds=summary_s)).isoformat()})
            context += per_turn + rng.randint(-per_turn // 3, per_turn // 3)

    day = now - timedelta(hours=7)
    chat("claude", "4f2a9c1d7e3b8a60", day, 26, 1_000_000, 0.4, 24_000, 82_000, 36)
    chat("codex", "9b1e6d3a5c7f2e48", day + timedelta(hours=1), 30, 272_000, 0.5, 6_500, 24_000, 81)
    chat("claude", "a7c3e9f15b2d4068", day + timedelta(hours=3), 18, 1_000_000, 0.4, 9_000, 30_000, 0)
    chat("codex", "2d8f4b6a1e9c7305", day + timedelta(hours=4), 22, 272_000, 0.5, 5_200, 18_000, 64)
    chat("codex", "6e1a9d4c3b7f8052", day + timedelta(hours=5, minutes=30), 9, 272_000, 0.5, 4_000, 12_000, 0)
    for path, rows in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(r) + "\n" for r in sorted(rows, key=lambda r: r["time"])))


if __name__ == "__main__":
    main(Path(sys.argv[1]))
