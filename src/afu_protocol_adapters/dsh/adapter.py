"""JSON-wire Adapter for the DeepSeek Harness model-visible surface."""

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
from pydantic import BaseModel, ConfigDict, Field, model_validator

from afu_protocol_adapters.shared.common import applied_summary, content_text, require_stable_id


class DshCompactionPlan(BaseModel):
    """A commit plan; DSH itself allocates lifecycle event sequence numbers."""

    model_config = ConfigDict(extra="forbid")
    compacted: bool
    summary: list[dict[str, Any]] = Field(default_factory=list)
    shadowed_range: dict[str, int] | None = None
    shadowed_seqs: list[int] = Field(default_factory=list)
    shadowed_token_count: int = 0
    materialized_messages: list[dict[str, Any]] = Field(default_factory=list)
    diagnostics: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def require_commit_fields(self) -> DshCompactionPlan:
        if self.compacted and (not self.shadowed_seqs or self.shadowed_range is None):
            raise ValueError("a DSH compaction plan requires an ordered shadowed surface range")
        return self


class DshAdapter:
    """Translate DSH surface nodes; never fabricate start/summary/end event seqs."""

    def to_request(self, native_context: Mapping[str, Any]) -> ContextRequest:
        surface = native_context.get("surface")
        if not isinstance(surface, list):
            raise ValueError("DSH context requires a surface array")
        required_seqs = {str(item) for item in native_context.get("required_seqs", [])}
        items: list[ContextItem] = []
        for event in surface:
            if not isinstance(event, Mapping):
                raise ValueError("DSH surface event must be an object")
            item_id = require_stable_id(event, "seq")
            message = _event_message(event)
            role = str(message.get("role", "user"))
            kind = {
                "system": ItemKind.SYSTEM,
                "user": ItemKind.USER,
                "assistant": ItemKind.ASSISTANT,
                "tool": ItemKind.TOOL,
            }.get(role, ItemKind.USER)
            call_id = message.get("toolCallId") or message.get("tool_call_id")
            items.append(
                ContextItem(
                    id=item_id,
                    kind=kind,
                    content=content_text(message.get("content", "")),
                    source=SourceRef(provider="dsh.surface", source_id=item_id),
                    required=item_id in required_seqs,
                    atomic_group=f"tool:{call_id}" if call_id else None,
                    token_count=_optional_int(event.get("tokens")),
                    metadata={
                        "adapter": "dsh",
                        "native_role": role,
                        "native_event": dict(event),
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
                "adapter": "dsh",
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
    ) -> DshCompactionPlan:
        request = self.to_request(native_context)
        original_by_id = {item.id: item for item in request.items}
        materialized = [_materialize_message(item) for item in result.items]
        summary = applied_summary(result)
        if summary is None:
            return DshCompactionPlan(
                compacted=False,
                materialized_messages=materialized,
                diagnostics=result.diagnostics,
            )
        _placeholder, artifact, replaced = summary
        surface_ids = [item.id for item in request.items]
        shadowed = [int(item_id) for item_id in surface_ids if item_id in set(replaced)]
        if not shadowed:
            raise ValueError("compact artifact does not cover the current DSH surface")
        return DshCompactionPlan(
            compacted=True,
            summary=[{"type": "text", "text": artifact.content}],
            shadowed_range={"start": shadowed[0], "end": shadowed[-1]},
            shadowed_seqs=shadowed,
            shadowed_token_count=sum(original_by_id[str(seq)].token_count or 0 for seq in shadowed),
            materialized_messages=materialized,
            diagnostics=result.diagnostics,
        )


def _event_message(event: Mapping[str, Any]) -> Mapping[str, Any]:
    data = event.get("data")
    if isinstance(data, Mapping):
        nested = data.get("message")
        if isinstance(nested, Mapping):
            return nested
        return data
    message = event.get("message")
    if isinstance(message, Mapping):
        return message
    raise ValueError("DSH surface event has no model-visible message")


def _materialize_message(item: ContextItem) -> dict[str, Any]:
    if item.kind == ItemKind.ARTIFACT:
        return {
            "role": "user",
            "content": [{"type": "text", "text": item.content}],
        }
    native_event = item.metadata.get("native_event")
    if isinstance(native_event, dict):
        native_message = _event_message(native_event)
        output = dict(native_message)
    else:
        output = {}
    output["role"] = item.metadata.get("native_role", str(item.kind))
    output["content"] = item.content
    return output


def _optional_int(value: Any) -> int | None:
    return value if isinstance(value, int) and value >= 0 else None
