"""Core invariants that no strategy may bypass."""

from collections import defaultdict
from collections.abc import Sequence

from afu_context_core.exceptions import InvariantViolationError
from afu_context_core.models import ContextItem


def validate_context_result(
    original: Sequence[ContextItem],
    candidate: Sequence[ContextItem],
) -> None:
    """Validate identity, required-item, and atomic-group invariants."""

    candidate_ids = [item.id for item in candidate]
    if len(candidate_ids) != len(set(candidate_ids)):
        raise InvariantViolationError("context item IDs must be unique")

    candidate_id_set = set(candidate_ids)
    missing_required = {
        item.id for item in original if item.required and item.id not in candidate_id_set
    }
    if missing_required:
        missing = ", ".join(sorted(missing_required))
        raise InvariantViolationError(f"required context items were removed: {missing}")

    groups: dict[str, set[str]] = defaultdict(set)
    for item in original:
        if item.atomic_group is not None:
            groups[item.atomic_group].add(item.id)

    for group, member_ids in groups.items():
        retained = member_ids & candidate_id_set
        if retained and retained != member_ids:
            raise InvariantViolationError(f"atomic group {group!r} was only partially retained")
