"""Deterministic artifact lifecycle transitions."""

from __future__ import annotations

from collections.abc import Sequence

from afu_context_core.exceptions import InvariantViolationError
from afu_context_core.models import (
    ArtifactStatus,
    ContextArtifact,
    ContextPatch,
    PatchType,
)


def apply_artifact_patches(
    artifacts: Sequence[ContextArtifact],
    patches: Sequence[ContextPatch],
) -> list[ContextArtifact]:
    """Apply only explicit lifecycle patches; proposal patches are inert."""

    by_id = {artifact.id: artifact.model_copy(deep=True) for artifact in artifacts}
    order = [artifact.id for artifact in artifacts]

    for patch in patches:
        if patch.type == PatchType.PROPOSE:
            continue
        if patch.type == PatchType.PROMOTE:
            if not patch.evidence_ids:
                raise InvariantViolationError("artifact promotion requires evidence_ids")
            for target_id in patch.target_ids:
                target = _require_artifact(by_id, target_id)
                if target.status != ArtifactStatus.CANDIDATE:
                    raise InvariantViolationError(
                        f"only candidate artifacts can be promoted: {target_id!r}"
                    )
                by_id[target_id] = target.model_copy(
                    update={
                        "status": ArtifactStatus.ACTIVE,
                        "metadata": {
                            **target.metadata,
                            "promotion_evidence_ids": list(patch.evidence_ids),
                        },
                    }
                )
                for parent_id in target.parent_artifact_ids:
                    parent = by_id.get(parent_id)
                    if parent is not None and parent.status == ArtifactStatus.ACTIVE:
                        by_id[parent_id] = parent.model_copy(
                            update={"status": ArtifactStatus.SUPERSEDED}
                        )
            continue
        if patch.type == PatchType.INVALIDATE:
            for target_id in patch.target_ids:
                invalidated = by_id.get(target_id)
                if invalidated is None:
                    continue
                by_id[target_id] = invalidated.model_copy(
                    update={"status": ArtifactStatus.REJECTED}
                )
            continue
        if patch.type == PatchType.DEMOTE:
            for target_id in patch.target_ids:
                demoted = by_id.get(target_id)
                if demoted is None:
                    continue
                by_id[target_id] = demoted.model_copy(update={"status": ArtifactStatus.CANDIDATE})

    return [by_id[artifact_id] for artifact_id in order]


def _require_artifact(
    artifacts: dict[str, ContextArtifact],
    artifact_id: str,
) -> ContextArtifact:
    try:
        return artifacts[artifact_id]
    except KeyError as exc:
        raise InvariantViolationError(f"artifact patch target not found: {artifact_id!r}") from exc
