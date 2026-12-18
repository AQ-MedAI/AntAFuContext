"""Read-only lookup of conversation titles that hosts already store locally.

AFU logs only a 16-hex tag of each host session id (sha256 prefix). To label
dashboard rows, list the hosts' own session files, hash their ids the same
way, and read the title the host saved. Nothing is written; titles never enter
AFU logs. Results are cached by file size and mtime so the dashboard's polling
does not re-read large transcripts.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
from collections import defaultdict, deque
from pathlib import Path

TAIL_BYTES = 2 * 1024 * 1024
MAX_TITLE = 120
_cache: dict[tuple[Path, str, bool], tuple[tuple[int, int], object]] = {}
_lock = threading.Lock()


def tag(host_session_id: str) -> str:
    return hashlib.sha256(host_session_id.encode()).hexdigest()[:16]


def clean(value) -> str | None:
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())
    if not text:
        return None
    return text if len(text) <= MAX_TITLE else text[: MAX_TITLE - 1] + "…"


def cached(path: Path, read, raw=False):
    try:
        stat = path.stat()
    except OSError:
        return None
    # One transcript supplies both a display title and structured reply data.
    cache_key = (path, read.__qualname__, raw)
    revision = (stat.st_size, stat.st_mtime_ns)
    if path.suffix == ".sqlite":
        # SQLite in WAL mode (Codex's state DB) writes new rows to <db>-wal;
        # the main file changes only at a checkpoint, so a new thread's
        # title would stay hidden until then.
        try:
            wal = Path(str(path) + "-wal").stat()
            revision += (wal.st_size, wal.st_mtime_ns)
        except OSError:
            pass
    with _lock:
        hit = _cache.get(cache_key)
    if hit and hit[0] == revision:
        return hit[1]
    try:
        value = read(path)
        value = value if raw else clean(value)
    except (OSError, ValueError, TypeError, AttributeError, RecursionError, sqlite3.Error, EOFError):
        value = None
    with _lock:
        _cache[cache_key] = (revision, value)
    return value


def lines_backwards(path: Path):
    """Last TAIL_BYTES first (titles are re-saved often), then the whole file."""
    with path.open("rb") as f:
        size = f.seek(0, os.SEEK_END)
        f.seek(max(0, size - TAIL_BYTES))
        tail = f.read().splitlines()
    yield from reversed(tail[1:] if size > TAIL_BYTES else tail)
    if size > TAIL_BYTES:
        with path.open("rb") as f:
            yield from reversed(f.read().splitlines())


# Claude Code: <config>/projects/<project>/<session-id>.jsonl
def claude_title(path: Path):
    ai = None
    for raw in lines_backwards(path):
        if b'"custom-title"' in raw:
            title = json.loads(raw).get("customTitle")
            if clean(title):
                return title
        elif ai is None and b'"ai-title"' in raw:
            ai = json.loads(raw).get("aiTitle")
    if ai:
        return ai
    with path.open("rb") as f:
        for raw in f:
            if b'"user"' not in raw:
                continue
            row = json.loads(raw)
            if row.get("type") != "user":
                continue
            content = (row.get("message") or {}).get("content")
            if isinstance(content, str) and not row.get("isMeta") and not content.startswith("<"):
                return content
    return None


def claude_titles(directory: Path, wanted: set[str]):
    found = {}
    for path in (directory / "projects").glob("*/*.jsonl"):
        t = tag(path.stem)
        if t in wanted and t not in found:
            title = cached(path, claude_title)
            if title:
                found[t] = title
    return found


# Codex: session_index.jsonl (renamed threads), then state_N.sqlite threads.
def codex_titles(directory: Path, wanted: set[str]):
    found = {}
    index = directory / "session_index.jsonl"
    if index.is_file():
        def read_index(path):
            names = {}
            for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    row = json.loads(raw)
                except ValueError:
                    continue
                if row.get("id") and clean(row.get("thread_name")):
                    names[tag(row["id"])] = clean(row["thread_name"])
            return json.dumps(names)
        names = json.loads(cached(index, read_index, raw=True) or "{}")
        found.update({k: v for k, v in names.items() if k in wanted})
    databases = sorted(directory.glob("state_*.sqlite"), key=lambda p: p.stat().st_mtime, reverse=True)
    if databases and wanted - set(found):
        def read_db(path):
            db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1)
            try:
                columns = {row[1] for row in db.execute("pragma table_info(threads)")}
                pick = [c for c in ("title", "first_user_message") if c in columns]
                if "id" not in columns or not pick:
                    return "{}"
                titles = {}
                for row in db.execute(f"select id, {', '.join(pick)} from threads"):
                    title = next((clean(v) for v in row[1:] if clean(v)), None)
                    if title:
                        titles[tag(row[0])] = title
                return json.dumps(titles)
            finally:
                db.close()
        names = json.loads(cached(databases[0], read_db, raw=True) or "{}")
        for k, v in names.items():
            if k in wanted:
                found.setdefault(k, v)
    return found


# Pi: <agent>/sessions/<cwd>/<time>_<session-id>.jsonl; session_info names it.
def pi_title(path: Path):
    for raw in lines_backwards(path):
        if b'"session_info"' in raw:
            row = json.loads(raw)
            if row.get("type") == "session_info":
                return row.get("name")
    with path.open("rb") as f:
        for raw in f:
            if b'"user"' not in raw:
                continue
            message = json.loads(raw).get("message") or {}
            if message.get("role") != "user":
                continue
            content = message.get("content")
            if isinstance(content, list):
                content = " ".join(p.get("text", "") for p in content if isinstance(p, dict))
            if clean(content):
                return content
    return None


def pi_titles(directory: Path, wanted: set[str]):
    found = {}
    for path in (directory / "sessions").glob("*/*.jsonl"):
        t = tag(path.stem.split("_", 1)[-1])
        if t in wanted:
            title = cached(path, pi_title)
            if title:
                found[t] = title
    return found


# DSH: <home>/sessions/<cwd>/<session-id>/session*.jsonl.zstd; session/title.
def dsh_title(path: Path):
    from backports import zstd

    title = None
    for raw in zstd.decompress(path.read_bytes()).splitlines():
        if b'"session/title"' in raw:
            try:
                title = (json.loads(raw).get("data") or {}).get("title") or title
            except ValueError:
                continue  # A partially written last line.
    return title


def dsh_titles(directory: Path, wanted: set[str]):
    found = {}
    # The file name depends on the DSH release (session.jsonl.zstd,
    # session.v3.jsonl.zstd); each session directory holds one of them.
    for path in (directory / "sessions").glob("*/*/session*.jsonl.zstd"):
        t = tag(path.parent.name)
        if t in wanted:
            title = cached(path, dsh_title)
            if title:
                found[t] = title
    return found


def host_directories(root: Path):
    """Host config folders AFU integrated with, plus each host's default."""
    dirs = {
        "claude": {Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")},
        "codex": {Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")},
        "pi": {Path(os.environ.get("PI_CODING_AGENT_DIR") or Path.home() / ".pi/agent")},
        "dsh": {Path(os.environ.get("DSH_HOME") or Path.home() / ".dsh")},
    }
    for receipt in (root / "native").glob("*/install.json"):
        try:
            record = json.loads(receipt.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if record.get("host") in ("claude", "codex") and record.get("directory"):
            dirs[record["host"]].add(Path(record["directory"]))
    # Pi and DSH may run with their own agent/home directory (PI_CODING_AGENT_DIR,
    # DSH_HOME); the autoload receipts record where AFU was registered.
    for host, locate in (("pi", _pi_agent_dir), ("dsh", _dsh_home)):
        try:
            record = json.loads((root / "integrations" / f"{host}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for entry in (record.get("autoload") or {}).values() if isinstance(record, dict) else ():
            found = locate(entry) if isinstance(entry, dict) else None
            if found:
                dirs[host].add(found)
    return dirs


def _pi_agent_dir(entry):
    """<agent>/extensions/afu-context.ts -> <agent>."""
    path = Path(entry.get("entry") or "")
    return path.parent.parent if path.parent.name == "extensions" else None


def _dsh_home(entry):
    """<home>/profiles/<profile>/package.json -> <home>."""
    path = Path(entry.get("manifest") or "")
    return path.parent.parent.parent if path.parent.parent.name == "profiles" else None


READERS = {"claude": claude_titles, "codex": codex_titles, "pi": pi_titles, "dsh": dsh_titles}


def lookup_tag(session):
    """Tag of the host's own session id. Pi and DSH log that tag as the id."""
    if session.get("host") in ("pi", "dsh"):
        return session.get("id")
    return session.get("host_session")


def titles(root, sessions):
    """{(host, session id): title} for sessions whose host stored a title."""
    root = Path(root)
    wanted: dict[str, set[str]] = {}
    for s in sessions:
        t = lookup_tag(s)
        if t and s.get("host") in READERS:
            wanted.setdefault(s["host"], set()).add(t)
    found: dict[str, dict[str, str]] = {}
    for host, dirs in host_directories(root).items():
        if host not in wanted:
            continue
        found[host] = {}
        for directory in dirs:
            if directory.is_dir():
                try:
                    for k, v in READERS[host](directory, wanted[host] - set(found[host])).items():
                        found[host].setdefault(k, v)
                except OSError:
                    continue
    result = {}
    for s in sessions:
        title = found.get(s.get("host"), {}).get(lookup_tag(s) or "")
        if title:
            result[(s["host"], s["id"])] = title
    return result


# Bound work when a live transcript grows between polls. Only provider call
# metadata and native compaction boundaries leave the transcript reader.
USAGE_TAIL_BYTES = 8 * 1024 * 1024
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
RECORD_SLACK_SECONDS = 5
MAX_PARENT_POINTS = 1000


def tail_rows(path, needles):
    with path.open("rb") as f:
        size = f.seek(0, os.SEEK_END)
        if size > USAGE_TAIL_BYTES:
            f.seek(size - USAGE_TAIL_BYTES - 1)
            f.readline()
        else:
            f.seek(0)
        for raw in f:
            if any(needle in raw for needle in needles):
                try:
                    row = json.loads(raw)
                except (ValueError, UnicodeError, RecursionError):
                    continue
                if isinstance(row, dict):
                    yield row


def codex_usage(path: Path):
    sid = UUID.search(path.stem).group()
    with path.open("rb") as f:
        first = f.readline(1024 * 1024)
    if b'"session_meta"' in first:
        try:
            header_row = json.loads(first)
        except ValueError:
            header_row = None
        header = header_row.get("payload") if isinstance(header_row, dict) and header_row.get("type") == "session_meta" else None
        if isinstance(header, dict) and header.get("id", sid) != sid:
            return []
    calls, epoch = [], 0
    pending_counts, last_total, seen_replies = None, None, set()
    for row in tail_rows(path, (b'"token_usage_record"', b'"token_count"', b'"compacted"')):
        payload = row.get("payload")
        if not isinstance(payload, dict):
            continue
        kind = row.get("type")
        if kind == "compacted":
            epoch += 1
            pending_counts = None
            continue
        if kind == "token_usage_record":
            usage = payload.get("usage")
            reply = payload.get("response_id")
        elif kind == "event_msg" and payload.get("type") == "token_count":
            info = payload.get("info")
            if not isinstance(info, dict):
                continue
            usage = info.get("last_token_usage")
            reply = None
        else:
            continue
        if not isinstance(usage, dict) or _instant(row.get("timestamp")) is None:
            continue
        counts = tuple(usage.get(k) for k in ("input_tokens", "cached_input_tokens", "output_tokens"))
        # An all-zero count is no provider call (Codex writes one around an
        # interrupted turn or a compaction); it is not context.
        if not all(type(v) is int and v >= 0 for v in counts) or not any(counts):
            continue
        if kind == "token_usage_record":
            # New Codex also writes an event_msg mirror, including for a call
            # from another thread. Consume its mirror without counting it.
            pending_counts = counts
            if payload.get("thread_id", sid) != sid:
                continue
        else:
            total = info.get("total_token_usage")
            total = total.get("total_tokens") if isinstance(total, dict) else None
            duplicate = pending_counts == counts or (type(total) is int and last_total == (total, counts))
            pending_counts, last_total = None, (total, counts)
            if duplicate:
                continue
        call = {"time": row["timestamp"], "counts": counts, "epoch": epoch}
        if isinstance(reply, str) and reply:
            call["reply"] = tag(reply)
            if call["reply"] in seen_replies:
                continue
            seen_replies.add(call["reply"])
        calls.append(call)
    return calls


def codex_recorded(directory: Path, wanted: set[str]):
    paths = defaultdict(list)
    for parent, pattern in (("sessions", "*/*/*/rollout-*.jsonl"), ("archived_sessions", "rollout-*.jsonl")):
        for path in (directory / parent).glob(pattern):
            sid = UUID.search(path.stem)
            if sid and tag(sid.group()) in wanted:
                paths[sid.group()].append(path)
    found = {}
    ambiguous = {sid for sid, candidates in paths.items() if len(candidates) > 1}
    if ambiguous:
        # Resumes can leave multiple files for one root. The host DB names
        # the active rollout. Directory iteration order is not chronology.
        databases = sorted(directory.glob("state_*.sqlite"), key=lambda p: p.stat().st_mtime, reverse=True)
        if databases:
            try:
                db = sqlite3.connect(f"file:{databases[0]}?mode=ro", uri=True, timeout=1)
                try:
                    for sid in ambiguous:
                        row = db.execute("select rollout_path from threads where id = ?", (sid,)).fetchone()
                        if row and row[0] and Path(row[0]) in paths[sid]:
                            paths[sid] = [Path(row[0])]
                finally:
                    db.close()
            except sqlite3.Error:
                pass
    for sid, candidates in paths.items():
        if len(candidates) == 1:
            calls = cached(candidates[0], codex_usage, raw=True)
            if calls:
                found[tag(sid)] = calls
    return found


def claude_replies(path: Path):
    calls, seen, epoch = [], {}, 0
    for row in tail_rows(path, (b'"assistant"', b'"compact_boundary"')):
        if row.get("isSidechain") or row.get("sessionId", path.stem) != path.stem:
            continue
        kind = row.get("type")
        if kind == "system" and row.get("subtype") == "compact_boundary":
            epoch += 1
            continue
        if kind != "assistant" or _instant(row.get("timestamp")) is None:
            continue
        message = row.get("message")
        if not isinstance(message, dict):
            continue
        reply = message.get("id")
        if not isinstance(reply, str) or not reply or message.get("model") == "<synthetic>":
            continue
        usage = message.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        # Anthropic reports fresh input, cache reads and cache creation separately.
        counts = [usage.get("input_tokens"), usage.get("cache_read_input_tokens") or 0,
                  usage.get("cache_creation_input_tokens") or 0]
        # One reply is written as several entries. Some providers
        # report zero usage on all but the last: the call keeps
        # its first time, and the last non-zero count.
        total = sum(counts) if all(type(v) is int and v >= 0 for v in counts) else 0
        call = seen.get(reply)
        if call is None:
            call = seen[reply] = {"time": row["timestamp"], "reply": tag(reply), "epoch": epoch}
            calls.append(call)
        if total:
            call["input_tokens"] = total
    return calls


def claude_recorded(directory: Path, wanted: set[str]):
    found = {}
    for path in (directory / "projects").glob("*/*.jsonl"):
        t = tag(path.stem)
        if t in wanted and t not in found:
            calls = cached(path, claude_replies, raw=True)
            if calls:
                found[t] = calls
    return found


def _instant(value):
    from datetime import datetime
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def match_calls(host, calls, receipts):
    """One-to-one across the whole conversation, never per-segment independently."""
    by_reply, by_counts = defaultdict(list), defaultdict(list)
    for index, (_, receipt, derived) in enumerate(receipts):
        if derived:
            continue
        if receipt.get("reply"):
            by_reply[receipt["reply"]].append(index)
        if host == "codex":
            counts = tuple(receipt.get(k) for k in ("input_tokens", "cache_read_input_tokens", "output_tokens"))
            by_counts[counts].append(index)
    matched = {}
    used = set()
    for index, call in enumerate(calls):
        candidates = by_reply.get(call.get("reply"), [])
        if len(candidates) == 1 and candidates[0] not in used:
            matched[index] = candidates[0]
            used.add(candidates[0])
    options = {}
    eligible = defaultdict(list)
    if host == "codex":
        for index, call in enumerate(calls):
            if index in matched:
                continue
            time = _instant(call["time"])
            candidates = []
            for candidate in by_counts.get(call["counts"], ()):
                if candidate in used:
                    continue
                receipt = receipts[candidate][1]
                if call.get("reply") and receipt.get("reply"):
                    continue  # Different provider response IDs are decisive.
                when = _instant(receipt.get("time"))
                if when is not None and abs(time - when) <= RECORD_SLACK_SECONDS:
                    candidates.append(candidate)
                    eligible[candidate].append(index)
            if len(candidates) == 1:
                options[index] = candidates[0]
    matched.update((i, r) for i, r in options.items() if len(eligible[r]) == 1)
    return matched


def recorded(root, sessions, events_by_session, conversations=None, unsegmented=None, *, since=None):
    """Match physical receipts and project the parent line in its native call order."""
    readers = {"codex": codex_recorded, "claude": claude_recorded}
    groups = defaultdict(list)
    for session in sessions:
        if session.get("host") in readers and session.get("host_session"):
            groups[session["host"], session["host_session"]].append(session)
    for key in conversations or {}:
        groups.setdefault(key, [])
    dirs = host_directories(Path(root))
    result = {}
    for host, read in readers.items():
        wanted = {root_id for name, root_id in groups if name == host}
        if not wanted:
            continue
        records = {}
        for directory in dirs[host]:
            try:
                records.update(read(directory, wanted - records.keys()))
            except OSError:
                continue
        for root_id, calls in records.items():
            root_key = (host, root_id)
            receipts, limits, seen_receipts = [], {}, set()
            for segment in groups[root_key]:
                sid = segment["id"]
                for r in events_by_session.get((host, sid), []):
                    if r.get("event") == "request_observed" and r.get("request_id"):
                        limits[r["request_id"]] = r
                    if r.get("event") == "request_receipt" and r.get("upstream_success"):
                        rid = r.get("request_id")
                        if rid and rid in seen_receipts:
                            continue
                        if rid:
                            seen_receipts.add(rid)
                        receipts.append((sid, r, r.get("phase") == "derived_thread" or r.get("thread_header") == "different"
                                         or segment.get("activity") == "memory_consolidation"
                                         or segment.get("derived_thread") and r.get("thread_header") != "same"))
            for r in (unsegmented or {}).get(root_key, ()):
                if r.get("event") == "request_observed" and r.get("request_id"):
                    limits[r["request_id"]] = r
                if r.get("event") == "request_receipt" and r.get("upstream_success"):
                    receipts.append((None, r, r.get("phase") == "derived_thread" or r.get("thread_header") == "different"))
            matched = match_calls(host, calls, receipts)
            covered_since = _instant(calls[0]["time"])
            matched_receipts = set(matched.values())
            for index, (sid, r, _) in enumerate(receipts):
                if sid is None or (host == "claude" and not r.get("reply")):
                    continue
                when = _instant(r.get("time"))
                if index not in matched_receipts and (when is None or when < covered_since - RECORD_SLACK_SECONDS):
                    continue
                status = result.setdefault((host, sid), {"checked": 0, "matched": 0})
                status["checked"] += 1
                status["matched"] += index in matched_receipts
            points, last_segment, superseded = deque(maxlen=MAX_PARENT_POINTS), None, set()
            for index, call in enumerate(calls):
                if since is not None and _instant(call["time"]) < since:
                    continue
                point = {"time": call["time"]}
                if "counts" in call:
                    point.update(input_tokens=call["counts"][0], cache_read_input_tokens=call["counts"][1], cache_usage_known=True)
                elif "input_tokens" in call:
                    point["input_tokens"] = call["input_tokens"]
                if index in matched:
                    sid, r, _ = receipts[matched[index]]
                    for field in ("input_tokens", "cache_read_input_tokens", "cache_usage_known", "applied", "upstream_success", "artifact_id"):
                        if field in r:
                            point.setdefault(field, r[field])
                    if sid is not None:
                        point["segment"] = last_segment = sid
                        # Attribute native retirement only when the adjacent
                        # parent calls on both sides identify different segments.
                        previous = points[-1].get("segment") if points else None
                        if previous and previous != sid and calls[index - 1]["epoch"] < call["epoch"]:
                            superseded.add(previous)
                        superseded.discard(sid)  # a physical key can recur later
                    observed = limits.get(r.get("request_id")) or {}
                    for field in ("context_window", "threshold"):
                        if observed.get(field):
                            point[field] = observed[field]
                points.append(point)
            if not points:
                continue
            main = dict(points[-1])
            if last_segment:
                main["last_segment"] = last_segment
            if "segment" in main:
                result[(host, main["segment"])]["latest"] = True
            for sid in superseded:
                result[(host, sid)]["superseded"] = True
            main["request_points"] = list(points)
            if conversations is not None and root_key in conversations:
                conversations[root_key]["main"] = main
    return result
