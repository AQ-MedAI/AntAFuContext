"""Stable-ID indexing and mutation records for complete context lists."""

from __future__ import annotations

from collections.abc import Sequence
from enum import StrEnum

from afu_context_core.exceptions import InvariantViolationError
from afu_context_core.models import ContextItem, ContextMutation, StrategyAction


class ContextSegment(StrEnum):
    SYSTEM = "system"
    HISTORY = "history"
    CURRENT_WORKING = "current_working"
    RUNTIME_PATCH = "runtime_patch"


class ContextIndex:
    """Lookup structure whose identities survive trimming and reassembly."""

    def __init__(self, items: Sequence[ContextItem]) -> None:
        self.items = list(items)
        self.positions: dict[str, int] = {}
        for position, item in enumerate(self.items):
            if item.id in self.positions:
                raise InvariantViolationError(f"duplicate context item ID: {item.id!r}")
            self.positions[item.id] = position

    def contiguous_range(self, item_ids: Sequence[str]) -> tuple[int, int] | None:
        """Return ``[start, end)`` only when every ID forms one ordered span."""

        if not item_ids:
            return None
        try:
            positions = [self.positions[item_id] for item_id in item_ids]
        except KeyError:
            return None
        if positions != sorted(positions):
            return None
        start = positions[0]
        end = positions[-1] + 1
        if positions != list(range(start, end)):
            return None
        return start, end

    def replace(
        self,
        item_ids: Sequence[str],
        replacements: Sequence[ContextItem],
    ) -> list[ContextItem]:
        bounds = self.contiguous_range(item_ids)
        if bounds is None:
            raise InvariantViolationError("replacement target is not one contiguous ID range")
        start, end = bounds
        return [*self.items[:start], *replacements, *self.items[end:]]


def diff_context(
    original: Sequence[ContextItem],
    candidate: Sequence[ContextItem],
) -> list[ContextMutation]:
    """Describe final changes using stable IDs rather than offsets or text matching."""

    original_by_id = {item.id: item for item in original}
    candidate_by_id = {item.id: item for item in candidate}
    removed = [item.id for item in original if item.id not in candidate_by_id]
    added = [item.id for item in candidate if item.id not in original_by_id]
    changed = [
        item.id
        for item in candidate
        if item.id in original_by_id and item != original_by_id[item.id]
    ]

    mutations: list[ContextMutation] = []
    if removed or added:
        mutations.append(
            ContextMutation(
                action=StrategyAction.REWRITE if added else StrategyAction.DROP,
                target_ids=removed,
                replacement_ids=added,
                reason="logical context changed by stable item identity",
            )
        )
    if changed:
        mutations.append(
            ContextMutation(
                action=StrategyAction.TRUNCATE,
                target_ids=changed,
                replacement_ids=changed,
                reason="retained context item content or metadata changed",
            )
        )
    return mutations
