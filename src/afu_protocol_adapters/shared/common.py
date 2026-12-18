"""Shared helpers for JSON-wire runtime adapters."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from afu_context_core import CompactResult, ContextArtifact, ContextItem


def require_stable_id(message: Mapping[str, Any], *keys: str) -> str:
    for key in keys:
        value = message.get(key)
        if isinstance(value, (str, int)) and str(value):
            return str(value)
    raise ValueError(f"runtime message requires a stable ID in one of: {', '.join(keys)}")


def content_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts: list[str] = []
        for block in value:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, Mapping):
                text = block.get("text")
                if isinstance(text, str):
                    parts.append(text)
                elif block.get("content") is not None:
                    parts.append(str(block["content"]))
        return "\n".join(parts)
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def applied_summary(
    result: CompactResult,
) -> tuple[ContextItem, ContextArtifact, list[str]] | None:
    artifact_by_id = {artifact.id: artifact for artifact in result.artifacts}
    for item in result.logical_items:
        placeholder = item.placeholder
        if placeholder is None or placeholder.artifact_id is None:
            continue
        artifact = artifact_by_id.get(placeholder.artifact_id)
        targets = item.metadata.get("replaced_item_ids")
        if artifact is not None and isinstance(targets, list):
            return item, artifact, [str(target) for target in targets]
    return None


def next_retained_id(original_ids: Sequence[str], replaced_ids: Sequence[str]) -> str | None:
    replaced = set(replaced_ids)
    seen_replaced = False
    for item_id in original_ids:
        if item_id in replaced:
            seen_replaced = True
            continue
        if seen_replaced:
            return item_id
    return None
