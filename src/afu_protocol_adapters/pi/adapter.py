"""JSON-wire Adapter for Pi session messages."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from afu_context_core import (
    CompactResult,
    ContextItem,
    ContextRequest,
    ItemKind,
    SourceRef,
)
from pydantic import BaseModel, ConfigDict, Field

from afu_protocol_adapters.shared.common import (
    applied_summary,
    content_text,
    next_retained_id,
    require_stable_id,
)


class PiCompactionPlan(BaseModel):
    """Plan consumed by a small Pi bridge; afu_context does not mutate Pi state."""

    model_config = ConfigDict(extra="forbid")
    compacted: bool
    summary: str | None = None
    replaced_entry_ids: list[str] = Field(default_factory=list)
    first_kept_entry_id: str | None = None
    tokens_before: int
    materialized_messages: list[dict[str, Any]] = Field(default_factory=list)
    diagnostics: dict[str, Any] = Field(default_factory=dict)


class PiAdapter:
    """Translate Pi's JSON session view without importing its TypeScript runtime."""

    def to_request(self, native_context: Mapping[str, Any]) -> ContextRequest:
        entries = native_context.get("messages")
        if not isinstance(entries, list):
            raise ValueError("Pi context requires a messages array")
        required_ids = {str(item) for item in native_context.get("required_ids", [])}
        items: list[ContextItem] = []
        for entry in entries:
            if not isinstance(entry, Mapping):
                raise ValueError("Pi message must be an object")
            item_id = require_stable_id(entry, "id", "entryId")
            role = str(entry.get("role", "user"))
            kind = {
                "system": ItemKind.SYSTEM,
                "user": ItemKind.USER,
                "assistant": ItemKind.ASSISTANT,
                "tool": ItemKind.TOOL,
                "toolResult": ItemKind.TOOL,
                "compactionSummary": ItemKind.ARTIFACT,
            }.get(role, ItemKind.USER)
            call_id = entry.get("toolCallId") or entry.get("callId")
            items.append(
                ContextItem(
                    id=item_id,
                    kind=kind,
                    content=content_text(entry.get("content", entry.get("summary", ""))),
                    source=SourceRef(provider="pi.session", source_id=item_id),
                    required=item_id in required_ids,
                    atomic_group=f"tool:{call_id}" if call_id else None,
                    token_count=_optional_int(entry.get("tokenCount")),
                    metadata={
                        "adapter": "pi",
                        "native_role": role,
                        "native_message": dict(entry),
                    },
                )
            )
        return ContextRequest(
            items=items,
            token_budget=int(native_context["token_budget"]),
            query=str(native_context.get("query", "")),
            session_id=str(native_context["session_id"]),
            mode=native_context.get("mode"),
            metadata={
                "adapter": "pi",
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
    ) -> PiCompactionPlan:
        original_ids = [item.id for item in self.to_request(native_context).items]
        summary = applied_summary(result)
        materialized = [_materialize_message(item) for item in result.items]
        if summary is None:
            return PiCompactionPlan(
                compacted=False,
                tokens_before=result.usage.input_tokens,
                materialized_messages=materialized,
                diagnostics=result.diagnostics,
            )
        _placeholder, artifact, replaced = summary
        return PiCompactionPlan(
            compacted=True,
            summary=artifact.content,
            replaced_entry_ids=replaced,
            first_kept_entry_id=next_retained_id(original_ids, replaced),
            tokens_before=result.usage.input_tokens,
            materialized_messages=materialized,
            diagnostics=result.diagnostics,
        )


def _materialize_message(item: ContextItem) -> dict[str, Any]:
    if item.kind == ItemKind.ARTIFACT:
        return {
            "id": item.id,
            "role": "compactionSummary",
            "summary": item.content,
            "metadata": item.metadata,
        }
    native = item.metadata.get("native_message")
    output: dict[str, Any] = dict(native) if isinstance(native, dict) else {"id": item.id}
    output["content"] = item.content
    output.setdefault("role", item.metadata.get("native_role", str(item.kind)))
    return output


def _optional_int(value: Any) -> int | None:
    return value if isinstance(value, int) and value >= 0 else None
