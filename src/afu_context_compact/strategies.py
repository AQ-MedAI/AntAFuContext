"""Deterministic strategies shipped with afu_context Compact."""

from __future__ import annotations

import json
import re

from afu_context_core import (
    ContextItem,
    ContextRequest,
    ContextStore,
    EvidenceStatus,
    ItemKind,
    PlaceholderMode,
    PlaceholderRef,
    StrategyAction,
    StrategyDecision,
    StrategyMetadata,
    StrategyResult,
    StrategyStage,
)

_WHITESPACE = re.compile(r"\s+")
DEFAULT_TOOL_RESULT_MAX_CHARS = 8_000


def _normalized_content(item: ContextItem) -> str:
    if isinstance(item.content, str):
        content = item.content
    else:
        content = json.dumps(item.content, ensure_ascii=False, sort_keys=True)
    return _WHITESPACE.sub(" ", content).strip().casefold()


class DeduplicateStrategy:
    """Drop later non-required exact duplicates while preserving atomic groups."""

    metadata = StrategyMetadata(
        name="deduplicate",
        version="0.1.0",
        stage=StrategyStage.COMPACT,
        capabilities={"deterministic", "no_model"},
    )

    async def apply(
        self,
        request: ContextRequest,
        items: list[ContextItem],
    ) -> StrategyResult:
        del request
        seen: set[tuple[str, str]] = set()
        retained: list[ContextItem] = []
        dropped: list[str] = []

        for item in items:
            key = (str(item.kind), _normalized_content(item))
            # Repeated user turns ("continue", "go on") are new requests, not
            # duplicates; dropping one can lose the latest instruction.
            protected = item.required or item.atomic_group is not None or item.kind == ItemKind.USER
            if not protected and key in seen:
                dropped.append(item.id)
                continue
            seen.add(key)
            retained.append(item)

        decisions = []
        if dropped:
            decisions.append(
                StrategyDecision(
                    strategy=self.metadata.name,
                    action=StrategyAction.DROP,
                    item_ids=dropped,
                    reason="later non-required items duplicated earlier normalized content",
                )
            )
        return StrategyResult(
            items=retained,
            decisions=decisions,
            metrics={"input_items": len(items), "output_items": len(retained)},
        )


class TruncateToolResultsStrategy:
    """Bound oversized text tool results without changing their identity."""

    metadata = StrategyMetadata(
        name="truncate_tool_results",
        version="0.1.0",
        stage=StrategyStage.COMPACT,
        capabilities={"deterministic", "no_model"},
    )

    def __init__(self, max_chars: int | None = None) -> None:
        if max_chars is not None and max_chars <= 0:
            raise ValueError("max_chars must be positive")
        self._max_chars = max_chars

    async def apply(
        self,
        request: ContextRequest,
        items: list[ContextItem],
    ) -> StrategyResult:
        del request
        output: list[ContextItem] = []
        decisions: list[StrategyDecision] = []

        for item in items:
            if (
                self._max_chars is not None
                and item.kind == ItemKind.TOOL
                and not item.required
                and item.scope.get("turn") != "current"
                and item.placeholder is None
                and item.metadata.get("reversible_compaction") is not True
                and isinstance(item.content, str)
                and len(item.content) > self._max_chars
            ):
                original_length = len(item.content)
                suffix = f"\n...[truncated {original_length - self._max_chars} chars]"
                rewritten = item.model_copy(
                    update={
                        "content": item.content[: self._max_chars] + suffix,
                        "token_count": None,
                        "metadata": {
                            **item.metadata,
                            "truncated": True,
                            "original_chars": original_length,
                        },
                    }
                )
                output.append(rewritten)
                decisions.append(
                    StrategyDecision(
                        strategy=self.metadata.name,
                        action=StrategyAction.TRUNCATE,
                        item_ids=[item.id],
                        reason="tool result exceeded the configured character limit",
                        details={"max_chars": self._max_chars},
                    )
                )
                continue
            output.append(item)

        return StrategyResult(
            items=output,
            decisions=decisions,
            metrics={"truncated_items": len(decisions)},
        )


class ReversibleToolResultStrategy:
    """Shrink old tool bodies only after storing their exact typed source."""

    metadata = StrategyMetadata(
        name="reversible_tool_results",
        version="0.1.0",
        stage=StrategyStage.COMPACT,
        capabilities={"deterministic", "no_model", "reversible", "content_aware"},
    )

    def __init__(
        self,
        context_store: ContextStore | None = None,
        *,
        max_chars: int | None = None,
        head_chars: int = 1_000,
        tail_chars: int = 1_000,
    ) -> None:
        if max_chars is not None and max_chars <= 0:
            raise ValueError("max_chars must be positive")
        if head_chars < 0 or tail_chars < 0:
            raise ValueError("head_chars and tail_chars cannot be negative")
        if max_chars is not None and head_chars + tail_chars > max_chars:
            raise ValueError("head_chars + tail_chars cannot exceed max_chars")
        self._context_store = context_store
        self._max_chars = max_chars
        self._head_chars = head_chars
        self._tail_chars = tail_chars

    async def apply(
        self,
        request: ContextRequest,
        items: list[ContextItem],
    ) -> StrategyResult:
        del request
        output: list[ContextItem] = []
        decisions: list[StrategyDecision] = []

        for item in items:
            if (
                self._context_store is None
                or self._max_chars is None
                or item.kind != ItemKind.TOOL
                or item.required
                or item.scope.get("turn") == "current"
                or item.metadata.get("reversible_compaction") is True
                or item.placeholder is not None
                or not isinstance(item.content, str)
                or len(item.content) <= self._max_chars
            ):
                output.append(item)
                continue

            try:
                recovery_ref = self._context_store.put_item(item.model_copy(deep=True))
            except Exception as exc:
                output.append(item)
                decisions.append(
                    StrategyDecision(
                        strategy=self.metadata.name,
                        action=StrategyAction.SKIP,
                        item_ids=[item.id],
                        reason="source persistence failed; original tool result retained",
                        details={"error_type": type(exc).__name__},
                    )
                )
                continue
            head = item.content[: self._head_chars]
            tail = item.content[len(item.content) - self._tail_chars :] if self._tail_chars else ""
            omitted = len(item.content) - len(head) - len(tail)
            marker = (
                "\n...[reversible tool result elision: "
                f"{omitted} chars omitted; source={recovery_ref.provider}:"
                f"{recovery_ref.source_id}@{recovery_ref.version}]...\n"
            )
            content = f"{head}{marker}{tail}"
            rewritten = item.model_copy(
                update={
                    "content": content,
                    "token_count": None,
                    "metadata": {
                        **item.metadata,
                        "reversible_compaction": True,
                        "original_chars": len(item.content),
                        "omitted_chars": omitted,
                        "recovery_ref": recovery_ref.model_dump(mode="json"),
                    },
                }
            )
            output.append(rewritten)
            decisions.append(
                StrategyDecision(
                    strategy=self.metadata.name,
                    action=StrategyAction.TRUNCATE,
                    item_ids=[item.id],
                    reason="old tool result was reduced after exact local persistence",
                    details={
                        "original_chars": len(item.content),
                        "omitted_chars": omitted,
                    },
                )
            )

        return StrategyResult(
            items=output,
            decisions=decisions,
            metrics={
                "reversible_tool_results": sum(
                    decision.action == StrategyAction.TRUNCATE for decision in decisions
                ),
                "persistence_failures": sum(
                    decision.action == StrategyAction.SKIP for decision in decisions
                ),
            },
        )


class ToolResultPlaceholderStrategy:
    """Unload selected historical tool bodies without breaking call/result pairing."""

    metadata = StrategyMetadata(
        name="tool_result_placeholder",
        version="0.1.0",
        stage=StrategyStage.COMPACT,
        capabilities={"deterministic", "no_model", "opaque_placeholder"},
    )

    def __init__(
        self,
        tool_names: set[str] | None = None,
        *,
        refresh_required: bool = True,
    ) -> None:
        self._tool_names = tool_names or set()
        self._refresh_required = refresh_required

    async def apply(
        self,
        request: ContextRequest,
        items: list[ContextItem],
    ) -> StrategyResult:
        del request
        output: list[ContextItem] = []
        decisions: list[StrategyDecision] = []

        for item in items:
            tool_name = _tool_name(item)
            if (
                item.kind != ItemKind.TOOL
                or item.required
                or (
                    tool_name not in self._tool_names
                    and item.metadata.get("compact_disposable") is not True
                )
                or item.scope.get("turn") == "current"
            ):
                output.append(item)
                continue

            tool_name = tool_name or "tool"
            key = str(item.metadata.get("tool_call_id") or item.id)
            if item.placeholder is not None and item.placeholder.mode == PlaceholderMode.OPAQUE:
                output.append(item)
                continue
            original_chars = len(item.content) if isinstance(item.content, str) else None
            marker = (
                f"[historical tool result unloaded: {tool_name}; "
                "body unavailable and not evidence"
                + ("; refresh before use" if self._refresh_required else "")
                + "]"
            )
            rewritten = item.model_copy(
                update={
                    "content": marker,
                    "token_count": None,
                    "placeholder": PlaceholderRef(
                        key=key,
                        mode=PlaceholderMode.OPAQUE,
                        evidence_status=EvidenceStatus.UNAVAILABLE,
                        refresh_required=self._refresh_required,
                    ),
                    "metadata": {
                        **item.metadata,
                        "tool_name": tool_name,
                        "tool_result_unloaded": True,
                        "original_chars": original_chars,
                        "evidence_status": EvidenceStatus.UNAVAILABLE,
                    },
                }
            )
            output.append(rewritten)
            decisions.append(
                StrategyDecision(
                    strategy=self.metadata.name,
                    action=StrategyAction.REWRITE,
                    item_ids=[item.id],
                    reason="historical tool result body was replaced by an opaque marker",
                    details={
                        "tool_name": tool_name,
                        "refresh_required": self._refresh_required,
                    },
                )
            )

        return StrategyResult(
            items=output,
            decisions=decisions,
            metrics={"unloaded_tool_results": len(decisions)},
        )


def _tool_name(item: ContextItem) -> str:
    value = item.metadata.get("tool_name") or item.scope.get("tool_name")
    return value if isinstance(value, str) else ""
