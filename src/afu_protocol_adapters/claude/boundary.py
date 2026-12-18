"""Frozen transcript boundaries; wire message ordinals are not human turns."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any

from .adapter import _active_entries, _conversation_turn_count


def atoms(message: Mapping[str, Any]) -> list[str]:
    content = message.get("content", [])
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    if not isinstance(content, list):
        return []
    result = []
    for block in content:
        if not isinstance(block, dict):
            continue
        # Thinking/signatures can be omitted by the client on subsequent calls.
        if block.get("type") in {"thinking", "redacted_thinking"}:
            continue
        block = {key: value for key, value in block.items() if key != "cache_control"}
        encoded = json.dumps(
            [message.get("role"), block], sort_keys=True, ensure_ascii=False, separators=(",", ":")
        )
        result.append(hashlib.sha256(encoded.encode()).hexdigest())
    return result


def freeze_boundary(entries: list[dict[str, Any]]) -> dict[str, Any]:
    """Capture before rolling snapshots replace old entries with a summary.

    Store hashes only, never a second copy of user/tool content. UUID is for
    diagnostics; it is not assumed to exist in the outgoing API body.
    """
    hashes: list[str] = []
    checkpoints: list[dict[str, Any]] = []
    turn = 0
    last_uuid = None

    def checkpoint() -> None:
        if turn and hashes:
            checkpoints.append({"turn": turn, "suffix": hashes[-3:], "end_uuid": last_uuid})

    for entry in _active_entries(entries):
        if entry.get("isSidechain") is True:
            continue
        if _conversation_turn_count({"messages": [entry]}):
            checkpoint()
            turn += 1
        message = entry.get("message")
        if not isinstance(message, dict) or message.get("role") not in {"user", "assistant"}:
            continue
        new_hashes = atoms(message)
        if new_hashes:
            hashes.extend(new_hashes)
            last_uuid = entry.get("uuid")
    checkpoint()
    return {"version": 1, "checkpoints": checkpoints}


def locate_boundary(
    messages: list[dict[str, Any]], proof: object, turn: int
) -> tuple[int | None, str]:
    # missing/ambiguous evidence must never authorize deleting history.
    # Older state has no proof: regenerate a summary instead of guessing by turn.
    if (
        not isinstance(proof, dict)
        or type(proof.get("version")) is not int
        or proof.get("version") != 1
    ):
        return None, "coverage_boundary_missing"
    checkpoints = proof.get("checkpoints")
    if not isinstance(checkpoints, list):
        return None, "coverage_boundary_invalid"
    selected = [item for item in checkpoints if isinstance(item, dict) and item.get("turn") == turn]
    if len(selected) != 1:
        return None, "coverage_boundary_invalid"
    suffix = selected[0].get("suffix")
    if (
        not isinstance(suffix, list)
        or not 1 <= len(suffix) <= 3
        or any(not isinstance(h, str) or len(h) != 64 for h in suffix)
    ):
        return None, "coverage_boundary_invalid"
    hashes: list[str] = []
    candidates = []
    for index, message in enumerate(messages):
        # Hosts may insert wire-only system context between conversation messages.
        # It is excluded from transcript proofs and preserved verbatim by the
        # replacement builder, never certified as summarized conversation.
        if message.get("role") == "system":
            continue
        current = atoms(message)
        hashes.extend(current)
        if current and hashes[-len(suffix) :] == suffix:
            candidates.append(index + 1)
    if len(candidates) != 1:
        return None, "coverage_boundary_ambiguous" if candidates else "coverage_boundary_mismatch"
    cut = candidates[0]
    # do not split tool_use/tool_result pairs or replace the current turn.
    calls, results = set(), set()
    for message in messages[:cut]:
        content = message.get("content")
        for block in content if isinstance(content, list) else []:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                identity = block.get("id")
                if not isinstance(identity, str) or not identity or identity in calls:
                    return None, "coverage_boundary_tool_pair"
                calls.add(identity)
            if isinstance(block, dict) and block.get("type") == "tool_result":
                identity = block.get("tool_use_id")
                if not isinstance(identity, str) or identity not in calls or identity in results:
                    return None, "coverage_boundary_tool_pair"
                results.add(identity)
    if calls != results:
        return None, "coverage_boundary_tool_pair"
    if cut >= len(messages) or messages[cut].get("role") != "user":
        return None, "coverage_boundary_no_tail"
    for message in messages[cut:]:
        content = message.get("content")
        for block in content if isinstance(content, list) else []:
            if (
                isinstance(block, dict)
                and block.get("type") == "tool_result"
                and isinstance(block.get("tool_use_id"), str)
                and block["tool_use_id"] in calls
            ):
                return None, "coverage_boundary_tool_pair"
    return cut, "applied"
