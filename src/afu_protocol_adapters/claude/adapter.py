"""JSON-wire Adapter for Claude Code transcripts and PreCompact hooks."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from afu_context_core import (
    CompactResult,
    ContextItem,
    ContextRequest,
    ItemKind,
    SourceRef,
)
from pydantic import BaseModel, ConfigDict, Field

from afu_protocol_adapters.shared.common import applied_summary, content_text


class CCCompactionPlan(BaseModel):
    """An advisory Claude Code compaction plan owned by the CC plugin bridge."""

    model_config = ConfigDict(extra="forbid")
    compacted: bool
    summary: list[dict[str, Any]] = Field(default_factory=list)
    compacted_uuids: list[str] = Field(default_factory=list)
    materialized_messages: list[dict[str, Any]] = Field(default_factory=list)
    diagnostics: dict[str, Any] = Field(default_factory=dict)
    trigger_turn: int | None = None


class CCAdapter:
    """Translate Claude Code transcript entries into the public AFU protocol.

    The adapter intentionally does not implement Claude Code's lifecycle or
    submit a native session mutation. The host bridge decides whether the AFU
    result is exposed through a PreCompact hook or another CC extension point.
    """

    def to_request(self, native_context: Mapping[str, Any]) -> ContextRequest:
        entries = native_context.get("messages")
        if entries is None and (transcript_path := native_context.get("transcript_path")):
            entries = _read_transcript(str(transcript_path))
        if not isinstance(entries, list):
            raise ValueError("Claude Code context requires a messages array or transcript_path")
        entries = _active_entries(entries)

        items: list[ContextItem] = []
        user_ids: list[str] = []
        for entry in entries:
            if not isinstance(entry, Mapping):
                raise ValueError("Claude Code message must be an object")
            if entry.get("isSidechain") is True:
                continue
            record_type = str(entry.get("type", ""))
            if _is_runtime_telemetry(entry):
                continue
            if record_type not in {"user", "assistant", "system", "summary"}:
                continue
            message, blocks = _message_blocks(entry)
            local_command = record_type == "system" and entry.get("subtype") == "local_command"
            message_role = str(message["role"]) if message and message.get("role") else record_type
            native_role = "user" if local_command else str(entry.get("role") or message_role)
            base_uuid = entry.get("uuid") or entry.get("id") or entry.get("seq")
            if base_uuid is None or str(base_uuid) == "":
                raise ValueError("Claude Code message requires a stable UUID")
            record_uuid = str(base_uuid)

            for block_index, block in enumerate(blocks):
                kind, content, atomic_group, block = _normalize_block(
                    record_type, native_role, message, block
                )
                # CC sends local command output as user context, not a system
                # instruction. Keep its text even when it starts with slash/XML.
                if local_command:
                    kind = ItemKind.USER
                if kind is None:
                    continue
                if (
                    kind == ItemKind.USER
                    and not local_command
                    and _is_local_command_text(_cc_block_text(block))
                ):
                    continue
                item_id = f"{record_uuid}:{block_index}"
                if kind == ItemKind.USER and not local_command:
                    user_ids.append(item_id)
                items.append(
                    ContextItem(
                        id=item_id,
                        kind=kind,
                        content=content,
                        source=SourceRef(provider="cc.transcript", source_id=record_uuid),
                        atomic_group=atomic_group,
                        token_count=_optional_int(block.get("token_count")),
                        metadata={
                            "adapter": "cc",
                            "native_role": native_role,
                            "native_record": dict(entry),
                            "native_block_offset": block_index,
                            "native_block": block,
                        },
                    )
                )

        if not items:
            raise ValueError("Claude Code transcript has no model-visible messages")

        required_ids = {str(item_id) for item_id in native_context.get("required_ids", [])}
        # A Stop worker owns a frozen, completed history, not an active query.
        current_user = (
            user_ids[-1] if user_ids and not native_context.get("completed_history") else ""
        )
        current_id = required_ids.union({current_user}) - {""}
        for item in items:
            item.required = item.id in current_id or item.kind == ItemKind.SYSTEM

        return ContextRequest(
            items=items,
            token_budget=int(native_context["token_budget"]),
            query=str(native_context.get("query", "")),
            session_id=str(native_context.get("session_id") or "cc-transcript"),
            mode=native_context.get("mode", "sync"),
            metadata={
                "adapter": "cc",
                "source_profile": {
                    "representation": "text",
                    "sequence_semantics": "append_only",
                    "atomic_unit": "turn",
                    "preserve_atomic_units": True,
                    "loss_tolerance": "low",
                },
                "query_aware": False,
            },
        )

    def from_result(
        self,
        native_context: Mapping[str, Any],
        result: CompactResult,
    ) -> CCCompactionPlan:
        trigger_turn = _conversation_turn_count(native_context)
        materialized = [_materialize_message(item) for item in result.items]
        summary = applied_summary(result)
        if summary is None:
            return CCCompactionPlan(
                compacted=False,
                materialized_messages=materialized,
                diagnostics=result.diagnostics,
            )

        placeholder, artifact, replaced = summary
        return CCCompactionPlan(
            compacted=True,
            summary=[
                {
                    "role": "user",
                    "content": [{"type": "text", "text": artifact.content}],
                }
            ],
            compacted_uuids=_unique_record_uuids(replaced),
            materialized_messages=materialized,
            diagnostics={
                **result.diagnostics,
                "placeholder_id": placeholder.id,
                "trigger_turn": trigger_turn,
            },
            trigger_turn=trigger_turn,
        )


def _conversation_turn_count(native_context: Mapping[str, Any]) -> int:
    entries = native_context.get("messages")
    if entries is None and (transcript_path := native_context.get("transcript_path")):
        entries = _read_transcript(str(transcript_path))
    if not isinstance(entries, list):
        return 0

    turn_count = 0
    for entry in _active_entries(entries):
        if not isinstance(entry, Mapping) or entry.get("type") != "user":
            continue
        if entry.get("isSidechain") is True:
            continue
        # CC sends its native summary as the first user message of the new
        # context, even though it is marked transcript-only in the JSONL.
        if entry.get("isCompactSummary") is True:
            turn_count += 1
            continue
        origin = entry.get("origin")
        if isinstance(origin, Mapping):
            if origin.get("kind") == "human":
                turn_count += 1
            continue
        if entry.get("isMeta") is True or entry.get("is_meta") is True:
            continue
        if entry.get("isVisibleInTranscriptOnly") is True:
            continue
        _, blocks = _message_blocks(entry)
        if any(_is_human_turn_block(block) for block in blocks):
            turn_count += 1
    return turn_count


def _is_human_turn_block(block: Any) -> bool:
    """Whether a block carries human-authored text rather than a tool result.

    Tool-result entries have no ``origin`` marker, so they fall through to the
    text check; counting them as turns desynchronizes ``trigger_turn`` from the
    human-turn numbering used by the replacement proxy.
    """

    if isinstance(block, Mapping) and block.get("type") == "tool_result":
        return False
    text = _cc_block_text(block).strip()
    if _is_local_command_text(text):
        return False
    return bool(text)


def _is_local_command_text(text: str) -> bool:
    stripped = text.strip()
    return (
        re.match(r"^/[A-Za-z][\w-]*(?:\s|$)", stripped) is not None
        or stripped.startswith("<command-name>")
        or stripped.startswith("<local-command-")
    )


def _cc_block_text(block: Any) -> str:
    if isinstance(block, Mapping):
        text = block.get("text")
        if isinstance(text, str):
            return text
        content = block.get("content")
        if isinstance(content, str):
            return content
    return content_text(block)


def _is_runtime_telemetry(entry: Mapping[str, Any]) -> bool:
    """Exclude known UI statistics, not actual model-visible system content.

    CC inserts these records between completed turns. Treating their empty
    content as protected instructions incorrectly ends the compactable prefix.
    Away summaries are UI-only even when they carry display text. Unknown
    subtypes and telemetry records carrying actual messages remain protected.
    """
    return entry.get("type") == "system" and (
        (
            entry.get("subtype") == "away_summary"
            and not any(entry.get(key) for key in ("message", "summary"))
        )
        or (
            entry.get("subtype") in {"stop_hook_summary", "turn_duration"}
            and not any(entry.get(key) for key in ("message", "content", "summary"))
        )
    )


def _active_entries(entries: list[Any]) -> list[Any]:
    """Discard archived history before the latest native compact boundary."""

    start = 0
    for index, entry in enumerate(entries):
        if (
            isinstance(entry, Mapping)
            and entry.get("type") == "system"
            and entry.get("subtype") == "compact_boundary"
            and entry.get("isSidechain") is not True
        ):
            start = index + 1
    return entries[start:]


def _read_transcript(path: str) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    with open(path, encoding="utf-8") as transcript:
        for line in transcript:
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict):
                entries.append(value)
    return _ordered_transcript(_active_entries(entries))


def _ordered_transcript(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Recover buffered Windows JSONL writes only from one complete UUID chain."""
    import sys

    if sys.platform != "win32":
        return entries
    positions = [
        i
        for i, entry in enumerate(entries)
        if entry.get("type") in {"user", "assistant"} and not entry.get("isSidechain")
    ]
    if len(positions) < 2 or any(
        entry.get("type") in {"system", "summary"} and not _is_runtime_telemetry(entry)
        for entry in entries
    ):
        return entries
    messages = [entries[i] for i in positions]
    nodes = {}
    for entry in messages:
        key, parent = entry.get("uuid"), entry.get("parentUuid")
        if (
            not isinstance(key, str)
            or not key
            or key in nodes
            or "parentUuid" not in entry
            or (parent is not None and not isinstance(parent, str))
        ):
            return entries
        nodes[key] = entry
    roots = [entry for entry in messages if entry["parentUuid"] not in nodes]
    if len(roots) != 1:
        return entries
    children = {}
    for entry in messages:
        parent = entry["parentUuid"]
        if parent in nodes:
            if parent in children:
                return entries
            children[parent] = entry
    # no timestamp sorting or partial-chain guessing. Preserve every
    # message and require a unique chain; cycles, forks and missing links fail
    # closed. Wire/transcript coverage validation still runs independently.
    ordered: list[dict[str, Any]] = []
    current = roots[0]
    while len(ordered) < len(messages):
        ordered.append(current)
        child = children.get(current["uuid"])
        if child is None:
            break
        current = child
    if len(ordered) != len(messages) or ordered[-1]["uuid"] in children:
        return entries
    result = list(entries)
    for index, entry in zip(positions, ordered, strict=True):
        result[index] = entry
    return result


def _message_blocks(entry: Mapping[str, Any]) -> tuple[Mapping[str, Any] | None, Sequence[Any]]:
    message = entry.get("message")
    if isinstance(message, Mapping):
        content = message.get("content", "")
    else:
        content = entry.get("summary", entry.get("content", ""))
    if isinstance(content, list):
        return message if isinstance(message, Mapping) else None, content
    return message if isinstance(message, Mapping) else None, [content]


def _normalize_block(
    record_type: str,
    native_role: str,
    message: Mapping[str, Any] | None,
    block: Any,
) -> tuple[ItemKind | None, str, str | None, dict[str, Any]]:
    normalized = dict(block) if isinstance(block, Mapping) else {"content": block}
    # Only the summarizer's text projection loses media. Keep native metadata
    # unchanged so retained messages can still materialize their original bytes.
    summary_block = _summary_block(block) if native_role == "user" else block
    block_type = str(normalized.get("type", ""))
    role_variants = {"user", "assistant", "system"}
    role = str(normalized.get("role") or native_role or record_type or "user").casefold()
    if role not in role_variants:
        role = record_type if record_type in role_variants else "user"

    if record_type == "summary":
        return ItemKind.ARTIFACT, content_text(block), None, normalized
    if record_type == "system" or role == "system":
        return ItemKind.SYSTEM, content_text(block), None, normalized

    tool_id = normalized.get("id") or normalized.get("toolUseID")
    if block_type == "tool_use":
        group = f"cc:tool:{tool_id}" if tool_id else None
        return ItemKind.TOOL, content_text(summary_block), group, normalized

    result_id = normalized.get("tool_use_id") or normalized.get("toolUseID")
    if block_type == "tool_result" or role.endswith("Result"):
        group = f"cc:tool:{result_id}" if result_id else None
        if result_id is None and message is not None:
            group = _tool_group_from_message(message)
        return ItemKind.TOOL, content_text(summary_block), group, normalized

    kind = ItemKind.ASSISTANT if role == "assistant" else ItemKind.USER
    return kind, content_text(summary_block), None, normalized


def _summary_block(block: Any) -> Any:
    """Mirror CC's lossy media placeholders without reading attachment sources."""
    if not isinstance(block, Mapping):
        return block
    if block.get("type") in {"image", "document"}:
        return {"type": "text", "text": f"[{block['type']}]"}
    if block.get("type") == "tool_result" and isinstance(block.get("content"), list):
        return {**block, "content": [_summary_block(item) for item in block["content"]]}
    return block


def _tool_group_from_message(message: Mapping[str, Any]) -> str | None:
    for key in ("toolUseID", "tool_use_id", "toolCallId", "tool_call_id"):
        if message.get(key):
            return f"cc:tool:{message[key]}"
    return None


def _materialize_message(item: ContextItem) -> dict[str, Any]:
    if item.kind == ItemKind.ARTIFACT:
        return {
            "role": "user",
            "content": [{"type": "text", "text": item.content}],
        }
    native_block = item.metadata.get("native_block")
    block = (
        dict(native_block)
        if isinstance(native_block, dict)
        else {"type": "text", "text": item.content}
    )
    role = str(item.metadata.get("native_role") or item.kind.value)
    if item.kind == ItemKind.TOOL and "tool_use_id" in block:
        role = "user"
    return {"role": role, "content": [block]}


def _unique_record_uuids(item_ids: Sequence[str]) -> list[str]:
    unique: list[str] = []
    for item_id in item_ids:
        record_uuid = item_id.split(":", 1)[0]
        if record_uuid and record_uuid not in unique:
            unique.append(record_uuid)
    return unique


def _optional_int(value: Any) -> int | None:
    return value if isinstance(value, int) and value >= 0 else None
