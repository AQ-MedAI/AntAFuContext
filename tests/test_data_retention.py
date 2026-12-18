"""Dashboard data is complete for the retained 30 days."""
import gzip
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from afu_context import native_install as n
from afu_context.diagnostics import Journal, read_events, snapshot
from afu_context.garbage_collect import collect, keep_generation_logs

posix = pytest.mark.skipif(os.name == "nt", reason="POSIX process probing")


def event(event, minutes_ago=0, **fields):
    at = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    return {"event": event, "time": at.isoformat(), "host": fields.pop("host", "codex"), **fields}


def write(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "wt") as f:
        for row in rows:
            f.write(json.dumps(row) + "\n")


def retired_generation(state, name, rows):
    root = state / "native" / name
    n.write(root / "install.json", {"host": "codex", "directory": str(state / "cfg"), "lifecycle_protocol": 1})
    n.atomic(root / "retired", "yes\n")
    n.atomic(root / "retirement-complete", "yes\n")
    (root / "pid").write_text("2000000001")
    (root / "leases").mkdir()
    # Released: the last client is long gone (lifecycle.lease_state).
    untracked = root / "untracked-client"
    untracked.write_text("x")
    os.utime(untracked, (time.time() - 10 * 86400, time.time() - 10 * 86400))
    write(root / "logs" / ("events-2000000001-" + "a" + "0" * 31 + ".jsonl"), rows)
    return root


@posix
def test_upgrade_cleanup_moves_old_generation_logs_and_keeps_statistics(tmp_path):
    state = tmp_path
    old = [event("request_receipt", 60, session="s1", applied=False, upstream_success=True, input_tokens=100)]
    new = [event("request_receipt", 1, session="s2", applied=False, upstream_success=True, input_tokens=50)]
    root = retired_generation(state, "codex-x-generation-111111111111", old)
    write(state / "logs" / ("events-codex-222222222222-2000000002-" + "b" + "0" * 31 + ".jsonl"), new)
    before = {s["id"] for s in snapshot(state)["sessions"]}
    entries = collect(state, dry_run=False, runtime_dir=tmp_path / "cache")
    assert any(e["kind"] == "gateway" and e["action"] == "removed" for e in entries)
    assert not root.exists()
    moved = list((state / "logs").glob("events-codex-111111111111-*.jsonl"))
    assert len(moved) == 1
    assert {s["id"] for s in snapshot(state)["sessions"]} == before == {"s1", "s2"}


def test_keep_generation_logs_never_overwrites(tmp_path):
    root = tmp_path / "native" / "claude-x-generation-abc"
    write(root / "logs" / ("events-7-" + "c" * 32 + ".jsonl"), [event("request_observed", host="claude", session="a")])
    keep_generation_logs(tmp_path, root)
    keep_generation_logs(tmp_path, root)
    assert [p.name for p in (tmp_path / "logs").iterdir()] == ["events-claude-abc-7-" + "c" * 32 + ".jsonl"]


def test_no_small_read_limits(tmp_path):
    # More than 64 files, a file above 512 KB, more than 10,000 events, long lines.
    for f in range(70):
        write(tmp_path / "logs" / f"events-{3_000_000 + f}-{f:032x}.jsonl",
              [event("request_observed", 10, session=f"s{f}", estimated_input_tokens=k) for k in range(200)])
    big = tmp_path / "logs" / ("events-4000000-" + "f" * 32 + ".jsonl")
    write(big, [event("request_observed", 5, session="big", phase="x" * 90) for _ in range(6000)])
    assert big.stat().st_size > 512 * 1024
    stats = {}
    rows, truncated = read_events(tmp_path, stats=stats)
    assert len(rows) == 70 * 200 + 6000 and not truncated
    assert stats["damaged_lines"] == stats["overlong_lines"] == stats["unreadable_files"] == 0


def test_time_range_is_applied_before_the_event_limit(tmp_path, monkeypatch):
    from afu_context import diagnostics
    monkeypatch.setattr(diagnostics, "MAX_EVENTS", 100)
    week = [event("request_observed", 6 * 24 * 60, session="old-but-in-range")]
    today = [event("request_observed", k, session="today") for k in range(500)]
    write(tmp_path / "logs" / ("events-5000000-" + "1" * 32 + ".jsonl"), week + today)
    rows, truncated = read_events(tmp_path, since=(datetime.now(timezone.utc) - timedelta(days=7)).timestamp())
    assert truncated  # protection triggered, and reported
    monkeypatch.setattr(diagnostics, "MAX_EVENTS", 10_000)
    rows, truncated = read_events(tmp_path, since=(datetime.now(timezone.utc) - timedelta(days=7)).timestamp())
    assert not truncated and any(r["session"] == "old-but-in-range" for r in rows)
    rows, _ = read_events(tmp_path, since=(datetime.now(timezone.utc) - timedelta(days=1)).timestamp())
    assert {r["session"] for r in rows} == {"today"}


def test_rotation_keeps_every_file_and_counts_once(tmp_path, monkeypatch):
    from afu_context import diagnostics
    monkeypatch.setattr(diagnostics, "ROTATE_BYTES", 2000)
    journal = Journal("codex", tmp_path / "logs", generation="abc123")
    for k in range(300):
        journal(event="request_observed", session="s", estimated_input_tokens=k)
    names = sorted(p.name for p in (tmp_path / "logs").iterdir())
    assert any(name.endswith(".1.jsonl.gz") for name in names) and any(name.endswith(".3.jsonl.gz") for name in names)
    assert all(name.startswith("events-codex-abc123-") for name in names)
    rows, _ = read_events(tmp_path)
    assert sorted(r["estimated_input_tokens"] for r in rows) == list(range(300))


def test_failed_writes_are_counted_and_reported(tmp_path):
    journal = Journal("codex", tmp_path / "logs")
    (tmp_path / "logs").write_text("not a directory")  # every write fails
    journal(event="request_observed", session="s")
    journal(event="request_observed", session="s")
    assert journal.failed == 2
    (tmp_path / "logs").unlink()
    journal(event="request_observed", session="s")
    rows, _ = read_events(tmp_path)
    failure = next(r for r in rows if r["event"] == "journal_write_failed")
    assert failure["failed_writes"] == 2 and journal.failed == 0


def test_reads_logs_of_older_gateways_and_damaged_lines(tmp_path):
    legacy = tmp_path / "native" / "codex-x-generation-1" / "logs" / ("events-9-" + "9" * 32 + ".jsonl")
    write(legacy, [event("request_observed", session="legacy")])
    with legacy.open("a") as f:
        f.write("{not json\n")
    previous = tmp_path / "logs" / ("events-9-" + "8" * 32 + ".previous.jsonl")
    write(previous, [event("request_observed", session="previous")])
    stats = {}
    rows, _ = read_events(tmp_path, stats=stats)
    assert {r["session"] for r in rows} == {"legacy", "previous"}
    assert stats["damaged_lines"] == 1 and stats["earliest"]


def test_gateway_journal_goes_to_the_shared_logs(tmp_path):
    from afu_context.native_install import generation_tag
    root = tmp_path / "native" / "codex-0123456789abcdef-generation-0123456789ab"
    assert generation_tag(root) == "0123456789ab"
    assert generation_tag(tmp_path / "native" / "claude-abcdef0123456789") == "base"
    import inspect
    from afu_context import native_install
    assert 'root.parent.parent / "logs"' in inspect.getsource(native_install.serve)


def test_same_conversation_after_a_model_switch_is_one_conversation_with_two_segments():
    import subprocess
    sessions = [
        {"host": "codex", "id": "k1", "host_session": "conv", "last_seen": "2026-11-09T10:00:00+00:00", "requests": 2, "events": []},
        {"host": "codex", "id": "k2", "host_session": "conv", "last_seen": "2026-11-09T10:05:00+00:00", "requests": 1, "events": []},
    ]
    script = ("import {groupConversations as conversations} from './src/afu_context/web/view-model.mjs';"
              f"const c=conversations({json.dumps(sessions)});"
              "console.log(JSON.stringify(c.map(x=>x.segments.length)))")
    out = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True,
                         cwd=Path(__file__).parents[1], timeout=60)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == [2]


def test_dashboard_build_is_linear_in_sessions(tmp_path):
    """36k events / 1000 sessions stays fast."""
    rows = []
    for s in range(1000):
        for k in range(18):
            rows.append(event("request_observed", 100 - k, session=f"s{s}", request_id=f"r{s}-{k}", estimated_input_tokens=1000))
            rows.append(event("request_receipt", 100 - k, session=f"s{s}", request_id=f"r{s}-{k}", applied=False,
                              upstream_success=True, input_tokens=900, request_scope="host_session"))
    write(tmp_path / "logs" / ("events-6000000-" + "6" * 32 + ".jsonl"), rows)
    import asyncio
    from aiohttp import ClientSession
    from afu_context.dashboard import start_dashboard

    async def fetch():
        runner, origin, token = await start_dashboard(tmp_path)
        try:
            async with ClientSession() as c:
                started = time.monotonic()
                async with c.get(origin + "/api/snapshot", headers={"Authorization": "Bearer " + token}) as r:
                    data = await r.json()
                return data, time.monotonic() - started
        finally:
            await runner.cleanup()
    data, seconds = asyncio.run(fetch())
    assert len(data["sessions"]) == 1000 and seconds < 20
    assert data["data_range"]["retention_days"] == 30 and data["data_range"]["earliest"]
