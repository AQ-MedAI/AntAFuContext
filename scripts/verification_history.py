"""Read local host transcripts without storing their contents."""
import json
from datetime import datetime
from pathlib import Path

from afu_context.local_proxy import (
    codex_user_group_start, compact_replacement, is_pinned, session_tag,
    turn_prefix, visible_tokens_estimate,
)
from afu_protocol_adapters.shared.history import boundary, safe_cut


def stamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def records(path, limit=None):
    with path.open("rb") as stream:
        for ordinal, line in enumerate(stream):
            if limit is not None and ordinal >= limit:
                break
            if line.strip():
                yield json.loads(line)


def transcript_index(home):
    found = {}
    for root, pattern, host in [(home / ".codex/sessions", "*/*/*/rollout-*.jsonl", "codex"),
                                (home / ".codex/archived_sessions", "rollout-*.jsonl", "codex"),
                                (home / ".claude/projects", "*/*.jsonl", "claude")]:
        for p in root.glob(pattern):
            uid = p.stem[-36:] if host == "codex" else p.stem
            found[host, session_tag(uid)] = p
    return found


def inherited(meta, index, visited=()):
    uid = meta.get("forked_from_id")
    if not uid:
        return []
    if uid in visited:
        raise ValueError("cycle in Codex fork metadata")
    parent = index.get(("codex", session_tag(uid)))
    if not parent:
        raise ValueError("parent transcript unavailable")
    limit = meta.get("forked_from_ordinal_exclusive")
    if not isinstance(limit, int):
        raise ValueError("fork ordinal unavailable")
    history = []
    for row in records(parent, limit):
        if row["type"] == "session_meta":
            history = inherited(row["payload"], index, (*visited, uid))
        else:
            advance(history, row)
    return history


def advance(items, row):
    if row["type"] == "compacted":
        replacement = row["payload"].get("replacement_history")
        if replacement is None:
            raise ValueError("host compaction lacks replacement_history")
        items[:] = replacement
    elif row["type"] == "response_item":
        items.append(row["payload"])


def claude_steps(path):
    chains = {}
    turns = {}
    for row in records(path):
        msg = row.get("message") or {}
        parent = chains.get(row.get("parentUuid"), [])
        if row.get("type") not in ("user", "assistant") or msg.get("role") not in ("user", "assistant"):
            if row.get("uuid"):
                chains[row["uuid"]] = parent
            continue
        item = {"role": msg["role"], "content": msg["content"]}
        # Streaming transcript rows can split one assistant message into blocks.
        same = bool(parent and msg.get("id") and parent[-1][0] == msg["id"])
        chain = parent[:-1] if same else parent[:]
        if same and isinstance(item["content"], list):
            item["content"] = [*parent[-1][1]["content"], *item["content"]]
        chain.append((msg.get("id"), item))
        chains[row.get("uuid")] = chain
        if msg["role"] == "assistant" and parent:
            key = (row.get("agentId"), msg.get("id") or row.get("uuid"))
            if key not in turns:
                turns[key] = dict(input=[x[1] for x in parent], side=row.get("agentId") or
                                  ("side" if row.get("isSidechain") else ""), time=row["timestamp"])
            turns[key].update(output=item["content"], usage=msg.get("usage", {}))
    yield from turns.values()


def breakdown(path, index, trigger, applied, summary_tokens, protocol="responses"):
    if protocol == "messages":
        steps = [s for s in claude_steps(path) if not s.get("side")]
        # The transcript timestamps the assistant output, after the request began.
        def next_input(start):
            hit = next((s for s in steps if stamp(s["time"]) >= start), None)
            return hit["input"] if hit and stamp(hit["time"]) - start < 180 else []
        original = next_input(trigger)
        items = next_input(applied)
        before, _ = boundary(original, protocol)
        prefix = turn_prefix(original, before, protocol) or before
        result = components(items, 0, original, prefix, protocol, summary_tokens)
        result["leading_estimate"] = None  # Request-level system and tools are absent from the transcript.
        return result
    items = []
    prefix = None
    original = []
    first = 0
    for row in records(path):
        when = stamp(row["timestamp"])
        if prefix is None and when > trigger:
            while first < len(items) and items[first].get("role") in ("system", "developer"):
                first += 1
            original = items[first:]
            before, _ = boundary(original, "responses")
            cut = codex_user_group_start(original, len(before))
            if cut != len(before):
                prefix = original[:cut] if not safe_cut(original, cut, "responses") else []
            else:
                prefix = turn_prefix(original, before) or before
        if when > applied:
            break
        if row["type"] == "session_meta":
            items = inherited(row["payload"], index)
        else:
            advance(items, row)
    return components(items, first, original, prefix, protocol, summary_tokens)


def components(items, first, original, prefix, protocol, summary_tokens):
    if not prefix or items[first:first + len(prefix)] != prefix:
        return {"unavailable": "summary boundary could not be aligned"}
    size = lambda xs: visible_tokens_estimate({"input": xs})
    kept = compact_replacement(prefix, "", protocol)
    return dict(leading_estimate=size(items[:first]), pinned_estimate=size([x for x in kept if is_pinned(x)]),
                retained_suffix_estimate=size(items[first + len(prefix):]),
                retained_at_trigger_estimate=size(original[len(prefix):]),
                other_replacement_estimate=size([x for x in kept[1:] if not is_pinned(x)]),
                summary_output_tokens=summary_tokens)


def compactions(path, host, since):
    marker = b"This session is being continued from a previous conversation"
    with path.open("rb") as stream:
        for line_no, line in enumerate(stream, 1):
            if (b'"compacted"' if host == "codex" else marker) not in line:
                continue
            row = json.loads(line)
            time = row.get("timestamp")
            if not time or stamp(time) < since:
                continue
            if host == "codex":
                matched = row.get("type") == "compacted"
            else:
                msg = row.get("message", {})
                content = msg.get("content", "")
                blocks = content if isinstance(content, list) else [{"text": content}]
                matched = msg.get("role") == "user" and any(isinstance(b, dict) and
                    str(b.get("text", "")).startswith(marker.decode()) for b in blocks)
            if matched:
                yield dict(event="host_compacted", time=time, evidence=f"{path.name}:{line_no}")
