"""Turn typed Compact placeholders into a model-visible context view."""

from __future__ import annotations

from collections.abc import Sequence

from afu_context_core.exceptions import UnresolvedArtifactError
from afu_context_core.models import (
    ArtifactStatus,
    ContextArtifact,
    ContextItem,
    EvidenceStatus,
    ItemKind,
    PlaceholderMode,
)


def materialize_placeholders(
    items: Sequence[ContextItem],
    artifacts: Sequence[ContextArtifact],
) -> list[ContextItem]:
    """Resolve summary references and retain intentional opaque tool markers.

    A missing artifact fails closed. Sending an unresolved reference to a model
    would make the existence of a placeholder look like evidence that its hidden
    content was actually available.
    """

    artifact_by_id = {artifact.id: artifact for artifact in artifacts}
    output: list[ContextItem] = []

    for item in items:
        placeholder = item.placeholder
        if placeholder is None or placeholder.mode == PlaceholderMode.OPAQUE:
            output.append(item)
            continue

        artifact_id = placeholder.artifact_id
        artifact = artifact_by_id.get(artifact_id or "")
        if artifact is None:
            raise UnresolvedArtifactError(
                f"placeholder {placeholder.key!r} references missing artifact {artifact_id!r}"
            )
        if artifact.status != ArtifactStatus.ACTIVE:
            raise UnresolvedArtifactError(
                f"placeholder {placeholder.key!r} references non-active artifact "
                f"{artifact.id!r} ({artifact.status})"
            )

        output.append(
            item.model_copy(
                update={
                    "kind": ItemKind.ARTIFACT,
                    "content": artifact.content,
                    "source": artifact.source,
                    "token_count": artifact.token_count,
                    "placeholder": None,
                    "metadata": {
                        **item.metadata,
                        "artifact_id": artifact.id,
                        "artifact_kind": str(artifact.kind),
                        "anchor_item_id": artifact.anchor_item_id,
                        "covered_item_ids": artifact.covered_item_ids,
                        "parent_artifact_ids": artifact.parent_artifact_ids,
                        "recovery_refs": [
                            source.model_dump(mode="json") for source in artifact.recovery_refs
                        ],
                        "evidence_status": EvidenceStatus.DERIVED,
                    },
                }
            )
        )

    return output
