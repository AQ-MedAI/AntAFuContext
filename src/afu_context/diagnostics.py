"""Bounded, metadata-only local diagnostics. Never interpret logs as instructions.

Event logs are the dashboard's only data source. They live in <state>/logs as
JSON lines, one file per writing process (rotated to numbered, gzip-compressed
files), and are kept 30 days (garbage_collect.LOG_MAX_AGE). Format rule: fields
may be added; an existing field never changes its meaning.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import uuid
from collections import defaultdict, deque
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

HOSTS = ("claude", "codex", "pi", "dsh")
EVENTS = {
    "runtime_started",
    "runtime_stopped",
    "runtime_heartbeat",
    "request_observed",
    "request_receipt",
    "summary_started",
    "summary_ready",
    "summary_restored",
    "summary_failed",
    "summary_skipped",
    "summary_handoff",
    "summary_discarded",
    "host_compaction_receipt",
    "summary_applied",
    "adapter_error",
    "network_route_changed",
    "host_native_compaction",
    "host_compaction_continued",
    "journal_write_failed",
    "network_reroute",
    "network_reroute_failed",
    "summary_trimmed",
    "request_shape",
    "host_measure_unavailable",
}
NETWORK_REASONS = {
    "pac_unsupported", "transport_error", "proxy_unreachable", "proxy_timeout", "proxy_auth_required", "proxy_refused",
    "dns_error", "tls_certificate", "tls_error", "connect_timeout", "connection_refused",
    "connection_failed", "upstream_disconnected",
}
NUMBERS = {
    "pid",
    "threshold",
    "context_window",
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
    "duration_ms",
    "compression_wait_ms",
    "host_compaction_ms",
    "removed_tokens_estimate",
    "before_tokens",
    "after_tokens",
    "estimated_input_tokens",
    "anchor_position",
    "unknown_messages",
    "failed_writes",
    "instructions_chars",
    "tool_count",
    "input_items",
    "connect_ms",
    "first_byte_ms",
    "total_ms",
}
FLAGS = {"applied", "upstream_success", "cache_usage_known"}
TAGS = {
    "session",
    "host_session",
    "runtime_id",
    "artifact_id",
    "request_id",
    "reason",
    "version",
    "build",
    "host",
    "event",
    "time",
    "phase",
    "request_scope",
    "first_unknown_role",
    # request_shape: how a host request differs from the main line, no content.
    "thread_header",
    "cache_key",
    "originator",
    "user_agent",
    "subagent",
    "host_headers",
    "instructions_digest",
    "transport",
    "compaction_mark",
    "reply",
}


def state_root():
    return Path(
        os.environ.get("AFU_STATE_DIR", Path.home() / ".local/share/afu-context")
    ).expanduser()


DEFAULT_NPM_PACKAGE = "antafucontext"


def npm_package_spec():
    """npm package and update tag for this installation, including temporary scopes."""
    root = Path(os.environ.get("AFU_INSTALL_ROOT", Path(__file__).resolve().parents[2]))
    for manifest in (root / "release.json", Path(sys.prefix) / "afu-release.json"):
        try:
            release = json.loads(manifest.read_text())
            name = release.get("name")
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(name, str) and re.fullmatch(r"(@[a-z0-9_.-]+/)?[a-z0-9_.-]+", name):
            tag = "beta" if release.get("dist_tag") == "beta" else "latest"
            return f"{name}@{tag}"
    return DEFAULT_NPM_PACKAGE + "@beta"


def build_info():
    try:
        v = version("afu-context-local")
    except PackageNotFoundError:
        v = "0.1.2-beta"
    root = Path(os.environ.get("AFU_INSTALL_ROOT", Path(__file__).resolve().parents[2]))
    try:
        manifest = root / "release.json"
        if not manifest.exists():
            manifest = Path(sys.prefix) / "afu-release.json"
        m = json.loads(manifest.read_text())
        build = m["build"]
        if not re.fullmatch(r"[a-f0-9]{12,64}", build):
            raise ValueError()
        npm_version = m.get("version")
        if isinstance(npm_version, str) and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?", npm_version):
            v = npm_version
    except (OSError, ValueError, KeyError, TypeError):
        # Content identity, not a subprocess/git lookup on the chat path.
        h = hashlib.sha256()
        for name in ("local_proxy.py", "local_worker.py", "diagnostics.py"):
            h.update(Path(__file__).with_name(name).read_bytes())
        build = h.hexdigest()[:16]
    return {"version": v, "build": build}


def clean(row):
    if not isinstance(row, dict) or row.get("event") not in EVENTS:
        return None
    out = {}
    # field AND value allowlists exclude bodies, keys, URLs and raw errors.
    for k, v in row.items():
        if k in NUMBERS and type(v) in (int, float) and 0 <= v <= 10**15:
            out[k] = v
        elif k in FLAGS and type(v) is bool:
            out[k] = v
        elif (
            k in TAGS
            and isinstance(v, str)
            and len(v) <= 100
            and re.fullmatch(r"[A-Za-z0-9_.:+-]+", v)
        ):
            out[k] = v
        elif k == "http_status" and type(v) is int and 100 <= v <= 599:
            out[k] = v
    if out.get("host") not in HOSTS:
        out.pop("host", None)
    return out


ROTATE_BYTES = 2 * 1024 * 1024
# Read limits are protection against damaged data only; 30 days of a heavy
# user's logs are far below them.
MAX_LINE_BYTES = 1024 * 1024
MAX_EVENTS = 2_000_000
LOG_NAME = re.compile(r"events-(?:(?:claude|codex|pi|dsh|unknown)-[A-Za-z0-9]{1,40}-)?(\d+)-[0-9a-f]+"
                      r"(?:\.previous|\.\d+)?\.jsonl(?:\.gz)?")


class Journal:
    """Append-only event log of one process.

    Every writer (gateway generation, launcher, worker) writes <state>/logs so
    that removing a retired gateway generation never removes its history. At
    ROTATE_BYTES the file moves to a numbered, gzip-compressed sibling; nothing
    is overwritten. A failed write never breaks chat or compaction; the number
    of failures is recorded with the next successful write.
    """

    def __init__(self, host, root=None, *, generation=None):
        self.host = host
        self.root = Path(root) if root else state_root() / "logs"
        self.identity = build_info()
        self.runtime_id = uuid.uuid4().hex
        tag = f"{host}-{generation}-" if generation and re.fullmatch(r"[A-Za-z0-9]{1,40}", generation) else ""
        self.path = self.root / f"events-{tag}{os.getpid()}-{self.runtime_id}.jsonl"
        self.failed = 0

    def __call__(self, **fields):
        try:
            row = clean(
                {
                    **fields,
                    **self.identity,
                    "host": self.host,
                    "pid": os.getpid(),
                    "runtime_id": self.runtime_id,
                    "time": datetime.now(timezone.utc).isoformat(),
                }
            )
            if not row:
                return
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
            if self.path.exists() and self.path.stat().st_size > ROTATE_BYTES:
                self.rotate()
            lines = []
            if self.failed:
                lines.append(clean({"event": "journal_write_failed", "failed_writes": self.failed, **self.identity,
                                    "host": self.host, "pid": os.getpid(), "runtime_id": self.runtime_id,
                                    "time": row["time"]}))
            lines.append(row)
            fd = os.open(
                self.path,
                os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            try:
                os.write(fd, "".join(json.dumps(line) + "\n" for line in lines).encode())
            finally:
                os.close(fd)
            self.failed = 0
        except Exception:
            self.failed += 1  # Diagnostics must never break chat or compaction.

    def rotate(self):
        import gzip
        number = 1
        while any(self.path.with_name(f"{self.path.stem}.{number}.jsonl{ext}").exists() for ext in ("", ".gz")):
            number += 1
        plain = self.path.with_name(f"{self.path.stem}.{number}.jsonl")
        self.path.replace(plain)
        try:
            packed = plain.with_name(plain.name + ".gz")
            with plain.open("rb") as source, gzip.open(packed, "wb") as target:
                target.write(source.read())
            os.chmod(packed, 0o600)
            plain.unlink()
        except OSError:
            pass  # The plain numbered file is read as well.


def log_files(root):
    """Event logs in <state>/logs and, for gateways of older releases, native/*/logs."""
    directories = [root / "logs", *sorted((root / "native").glob("*/logs"))]
    files = []
    for directory in directories:
        if directory.is_symlink() or not directory.is_dir():
            continue
        for pattern in ("*.jsonl", "*.jsonl.gz"):
            files.extend(p for p in directory.glob(pattern) if not p.is_symlink())
    return files


def read_events(root=None, *, since=None, stats=None):
    """All events of the retained logs, oldest first.

    since: an epoch timestamp; older events are skipped while reading, so a
    time range is applied before (never after) the protective event limit.
    stats: an optional dict that receives read problems (damaged or overlong
    lines, unreadable files) and the earliest event time.
    """
    import gzip
    root = Path(root) if root else state_root()
    rows = []
    stopped = {}
    problems = {"damaged_lines": 0, "overlong_lines": 0, "unreadable_files": 0}
    for path in log_files(root):
        try:
            opener = gzip.open if path.suffix == ".gz" else open
            with opener(path, "rb") as f:
                for line in f:
                    if len(line) > MAX_LINE_BYTES:
                        problems["overlong_lines"] += 1
                        continue
                    if not line.strip():
                        continue
                    try:
                        row = clean(json.loads(line))
                    except (ValueError, TypeError):
                        problems["damaged_lines"] += 1
                        continue
                    if not row or "time" not in row:
                        continue
                    if since is not None and _instant(row["time"]) < since:
                        continue
                    # Lifecycle markers carry no session data; an older DSH
                    # adapter wrote runtime_stopped thousands of times.
                    if row.get("event") == "runtime_stopped":
                        if stopped.get(row.get("runtime_id")):
                            continue
                        stopped[row.get("runtime_id")] = True
                    rows.append(row)
        except (OSError, EOFError):
            # Journals rotate and GC removes generations concurrently; a file
            # that vanishes or is cut mid-write is counted, not fatal.
            problems["unreadable_files"] += 1
            continue
    # JS ("...00.123Z") and Python ("...00.123900+00:00") timestamps do not sort
    # correctly as strings; order by the instant they describe.
    rows.sort(key=lambda r: _instant(r["time"]))
    truncated = len(rows) > MAX_EVENTS
    if stats is not None:
        stats.update(problems, earliest=rows[0]["time"] if rows else None)
    return rows[-MAX_EVENTS:], truncated


def _instant(value):
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if moment.tzinfo is None:
            moment = moment.astimezone()
        return moment.timestamp()
    except ValueError:
        return float("-inf")


def host_conversations(sessions, rows):
    """Account for gateway requests without a physical compression segment."""
    roots = {}
    segments = {(s["host"], s["id"]): s for s in sessions}
    grouped = defaultdict(list)
    assigned = defaultdict(set)
    for row in rows:
        host = row.get("host")
        if host not in ("codex", "claude"):
            continue
        sid = row.get("session")
        segment = segments.get((host, sid), {})
        root = row.get("host_session") or segment.get("host_session")
        if not root:
            continue
        key = (host, root)
        background = segment.get("activity") == "memory_consolidation" or not sid and row.get("subagent") == "memory_consolidation"
        if background:
            key += ("memory_consolidation",)
        conversation = roots.setdefault(key, {"host": host, "host_session": root, "unsegmented_requests": 0})
        if background:
            conversation["activity"] = "memory_consolidation"
        conversation["last_seen"] = row["time"]
        if row["event"] not in ("request_observed", "request_receipt"):
            continue
        rid = row.get("request_id")
        if not sid:
            grouped[key].append(row)
        elif rid:
            assigned[key].add(rid)

    unsegmented = {}
    for key, events in grouped.items():
        counted, seen, totals, distinct = set(), set(), defaultdict(int), []
        for row in events:
            rid = row.get("request_id")
            if rid and (rid in assigned[key] or (rid, row["event"]) in seen):
                continue
            if rid:
                seen.add((rid, row["event"]))
                counted.add(rid)
            elif row["event"] == "request_receipt":
                counted.add(("legacy", len(distinct)))
            distinct.append(row)
            if row["event"] != "request_receipt":
                continue
            for field in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"):
                if field in row:
                    totals[field] += row[field]
            totals["usage_samples"] += "input_tokens" in row
            totals["output_usage_samples"] += "output_tokens" in row
            if "input_tokens" in row and row.get("cache_usage_known"):
                totals["cache_known_samples"] += 1
                totals["cache_known_input_tokens"] += row["input_tokens"]
        roots[key].update(unsegmented_requests=len(counted), unsegmented_usage=dict(totals))
        unsegmented[key] = distinct
    return roots, unsegmented


def snapshot(root=None, *, events=None, truncated=False):
    if events is None:
        rows, truncated = read_events(root)
    else:
        rows = events
    sessions = {}
    runtimes = {}
    counted_requests = set()
    seen_receipts = set()
    for row in rows:
        rid = row.get("runtime_id")
        if rid:
            runtimes[rid] = {
                k: row[k]
                for k in ("runtime_id", "pid", "host", "version", "build", "time")
                if k in row
            } | {"last_event": row["event"]}
        sid = row.get("session")
        if not sid:
            continue
        key = (row.get("host", "unknown"), sid)
        request_id = row.get("request_id")
        call_key = (key, request_id)
        if row["event"] == "request_receipt" and request_id:
            if call_key in seen_receipts:
                continue
            seen_receipts.add(call_key)
        s = sessions.setdefault(
            key,
            {
                "id": sid,
                "host": key[0],
                "requests": 0,
                "summaries": 0,
                "applications": 0,
                "upstream_applications": 0,
                "host_commits": 0,
                "cancellations": 0,
                "handoffs": 0,
                "errors": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 0,
                "usage_samples": 0,
                "output_usage_samples": 0,
                "cache_known_samples": 0,
                "summary_usage_samples": 0,
                "summary_cache_known_samples": 0,
                "summary_input_tokens": 0,
                "summary_output_tokens": 0,
                "summary_cache_read_input_tokens": 0,
                # The latest events only: the panel shows a bounded suffix.
                "events": deque(maxlen=200),
            },
        )
        s.setdefault("first_seen", row["time"])
        s["last_seen"] = row["time"]
        s["events"].append(row)
        event = row["event"]
        if event == "runtime_heartbeat":
            if row.get("context_window"):
                s["context_window"] = row["context_window"]
            if row.get("threshold"):
                s["threshold"] = row["threshold"]
        if event == "request_observed" and row.get("threshold"):
            s["threshold"] = row["threshold"]
        if event == "request_observed" and row.get("context_window"):
            s["context_window"] = row["context_window"]
        if event == "request_observed" and row.get("estimated_input_tokens"):
            s["estimated_input_tokens"] = row["estimated_input_tokens"]
        if row.get("host_session"):
            s["host_session"] = row["host_session"]
        if event in ("request_observed", "request_receipt") and row.get("phase") == "derived_thread":
            # Explicit host evidence for a sub-agent or side task.
            s["derived_thread"] = True
        if event in ("summary_started", "summary_ready", "summary_failed", "summary_skipped") or (event == "summary_discarded" and row.get("reason") == "unmatched"):
            s["last_summary"] = {"event": event, "reason": row.get("reason"), "http_status": row.get("http_status")}
        if event == "summary_restored":
            s["restored_runtime"] = row.get("runtime_id")
            if s.get("stall_reason") == "gateway_restarted":
                s.pop("stall_reason")
        if event in ("summary_applied", "host_native_compaction") or (event == "request_receipt" and row.get("applied") and row.get("upstream_success")):
            s.pop("last_summary", None)
            s.pop("stall_reason", None)
            s["applied_runtime"] = row.get("runtime_id")
        # Why compaction may have stopped since the last request that used a
        # summary: the latest skip or failure, or a gateway restart (a new
        # runtime serves the segment without observed recovery or reuse yet).
        if s.get("applied_runtime") or s.get("upstream_applications"):
            if event in ("summary_skipped", "summary_failed") and row.get("reason") != "summary_cancelled":
                s["stall_reason"] = row.get("reason") or ("http_" + str(row["http_status"]) if row.get("http_status") else "unknown")
            elif (event == "request_observed" and s.get("applied_runtime") and row.get("runtime_id")
                  and row["runtime_id"] not in (s["applied_runtime"], s.get("restored_runtime")) and "stall_reason" not in s):
                s["stall_reason"] = "gateway_restarted"
        if event == "host_native_compaction":
            s["host_native_compactions"] = s.get("host_native_compactions", 0) + 1
        if event == "host_compaction_continued" and row.get("compaction_mark"):
            # Starts from a host compaction (first seen; a gateway restart repeats it).
            s.setdefault("host_continuation", {"mark": row["compaction_mark"], "time": row["time"]})
        if event == "request_observed":
            s["last_request_at"] = row["time"]
        if event == "request_receipt" and row.get("request_scope") in (None, "host_session"):
            s["last_request"] = {"ok": bool(row.get("upstream_success")), "http_status": row.get("http_status"), "reason": row.get("reason")}
            if row.get("upstream_success"):
                s["recent_transport_errors"] = 0
                if row.get("input_tokens"):
                    s["latest_input_tokens"] = row["input_tokens"]
                    s.pop("estimated_input_tokens", None)
            elif row.get("reason") in NETWORK_REASONS:
                s["recent_transport_errors"] = s.get("recent_transport_errors", 0) + 1
        if event in ("request_observed", "request_receipt") and request_id:
            if call_key not in counted_requests:
                counted_requests.add(call_key)
                s["requests"] += 1
        elif event == "request_observed":
            s["requests"] += 1
        if event == "summary_ready":
            s["summaries"] += 1
        if event == "summary_handoff":
            s["handoffs"] += 1
        if event == "summary_applied" or (
            event == "request_receipt"
            and row.get("applied")
            and row.get("upstream_success")
        ):
            s["applications"] += 1
        if event == "summary_applied" and row.get("phase") == "host_commit":
            s["host_commits"] += 1
        if event == "request_receipt" and row.get("applied") and row.get("upstream_success"):
            s["upstream_applications"] += 1
        cancelled = event == "summary_failed" and row.get("reason") == "summary_cancelled"
        if cancelled:
            s["cancellations"] += 1
        if (event in ("summary_failed", "adapter_error") and not cancelled) or (
            event == "request_receipt" and row.get("upstream_success") is False
        ):
            s["errors"] += 1
        if event in ("summary_ready", "request_receipt"):
            prefix = "summary_" if event == "summary_ready" else ""
            for field in (
                "input_tokens",
                "output_tokens",
                "cache_read_input_tokens",
                "cache_creation_input_tokens",
            ):
                if field in row:
                    s[prefix + field] = s.get(prefix + field, 0) + row[field]
            if event == "request_receipt" and "output_tokens" in row:
                s["output_usage_samples"] += 1
            if "input_tokens" in row:
                s[prefix + "usage_samples"] += 1
            if "input_tokens" in row and row.get("cache_usage_known"):
                s[prefix + "cache_known_samples"] += 1
                if s["host"] in ("pi", "dsh"):
                    s[prefix + "cache_known_input_tokens"] = s.get(prefix + "cache_known_input_tokens", 0) + row["input_tokens"]
    for s in sessions.values():
        s["events"] = list(s["events"])
        s["stage"] = (
            "summary_applied"
            if s["applications"]
            else "summary_ready"
            if s["summaries"]
            else "request_observed"
            if s["requests"]
            else "no_request_evidence"
        )
        # Over the requests whose provider reported cache usage. Pi and DSH
        # learn that only from the first cache read, so earlier requests of a
        # session stay unknown rather than counting as misses or hiding all.
        partial_ok = s["host"] in ("pi", "dsh")
        known_input = s.get("cache_known_input_tokens", 0) if partial_ok else s["input_tokens"]
        s["cache_hit_ratio"] = (
            s["cache_read_input_tokens"] / known_input
            if known_input and s["cache_known_samples"]
            and (partial_ok or s["usage_samples"] == s["cache_known_samples"])
            else None
        )
    return {
        "disk": build_info(),
        "sessions": sorted(
            sessions.values(), key=lambda s: s["last_seen"], reverse=True
        ),
        "runtimes": list(runtimes.values()),
        "truncated": truncated,
        "scope": "retained_local_events",
        "cost_analysis": "not_available",
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
