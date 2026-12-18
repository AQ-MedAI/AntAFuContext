"""Serializable protocol objects shared by all afu_context packages."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator


class ItemKind(StrEnum):
    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"
    MEMORY = "memory"
    DOCUMENT = "document"
    STATE = "state"
    ARTIFACT = "artifact"
    PLACEHOLDER = "placeholder"


class ArtifactKind(StrEnum):
    SUMMARY = "summary"
    TOOL_RESULT = "tool_result"


class ArtifactStatus(StrEnum):
    ACTIVE = "active"
    CANDIDATE = "candidate"
    REJECTED = "rejected"
    SUPERSEDED = "superseded"


class PlaceholderMode(StrEnum):
    MATERIALIZE = "materialize"
    OPAQUE = "opaque"


class EvidenceStatus(StrEnum):
    AVAILABLE = "available"
    DERIVED = "derived"
    UNAVAILABLE = "unavailable"


class StrategyStage(StrEnum):
    COMPACT = "compact"
    ASSEMBLE = "assemble"


class ExecutionMode(StrEnum):
    """Where a strategy normally executes.

    Execution mode belongs to the strategy, not to the whole Compact pipeline.
    Lightweight transforms stay on the synchronous request path, while model-
    backed compression may prepare artifacts asynchronously.
    """

    SYNC = "sync"
    ASYNC = "async"


class AsyncJobStatus(StrEnum):
    NOT_SCHEDULED = "not_scheduled"
    SCHEDULED = "scheduled"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class StrategyAction(StrEnum):
    KEEP = "keep"
    DROP = "drop"
    REWRITE = "rewrite"
    TRUNCATE = "truncate"
    PATCH = "patch"
    SKIP = "skip"


class PatchType(StrEnum):
    PROPOSE = "propose"
    PROMOTE = "promote"
    DEMOTE = "demote"
    MERGE = "merge"
    SPLIT = "split"
    EXPAND = "expand"
    RECOMPRESS = "recompress"
    INVALIDATE = "invalidate"
    REQUEST_REFRESH = "request_refresh"


class ErrorPolicy(StrEnum):
    ABORT = "abort"
    CONTINUE = "continue"


class StepStatus(StrEnum):
    COMPLETED = "completed"
    SKIPPED = "skipped"
    FALLBACK = "fallback"
    FAILED = "failed"


class ProtocolModel(BaseModel):
    """Base model with stable serialization defaults."""

    model_config = ConfigDict(extra="forbid", use_enum_values=True)
    schema_version: str = "1"


class SourceRef(ProtocolModel):
    provider: str = Field(min_length=1)
    source_id: str = Field(min_length=1)
    version: str | None = None


class PlaceholderRef(ProtocolModel):
    """Typed placeholder semantics; a marker alone is never hidden evidence."""

    key: str = Field(min_length=1)
    mode: PlaceholderMode
    artifact_id: str | None = None
    evidence_status: EvidenceStatus = EvidenceStatus.UNAVAILABLE
    refresh_required: bool = False

    @model_validator(mode="after")
    def validate_materialized_reference(self) -> PlaceholderRef:
        if self.mode == PlaceholderMode.MATERIALIZE and not self.artifact_id:
            raise ValueError("materialize placeholders require artifact_id")
        return self


class ContextItem(ProtocolModel):
    id: str = Field(min_length=1)
    kind: ItemKind
    content: str | list[dict[str, JsonValue]]
    source: SourceRef
    scope: dict[str, str] = Field(default_factory=dict)
    required: bool = False
    atomic_group: str | None = None
    token_count: int | None = Field(default=None, ge=0)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    metadata: dict[str, JsonValue] = Field(default_factory=dict)
    placeholder: PlaceholderRef | None = None


class ContextArtifact(ProtocolModel):
    """Persistable output produced by Compact."""

    id: str = Field(min_length=1)
    kind: ArtifactKind
    status: ArtifactStatus = ArtifactStatus.ACTIVE
    content: str
    source: SourceRef
    covered_item_ids: list[str] = Field(default_factory=list)
    source_refs: list[SourceRef] = Field(default_factory=list)
    recovery_refs: list[SourceRef] = Field(default_factory=list)
    anchor_item_id: str | None = None
    parent_artifact_ids: list[str] = Field(default_factory=list)
    token_count: int | None = Field(default=None, ge=0)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    metadata: dict[str, JsonValue] = Field(default_factory=dict)


class ContextRequest(ProtocolModel):
    items: list[ContextItem]
    artifacts: list[ContextArtifact] = Field(default_factory=list)
    token_budget: int = Field(gt=0)
    query: str = ""
    session_id: str | None = None
    mode: Literal["sync", "async", "active"] | None = None
    metadata: dict[str, JsonValue] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_unique_protocol_ids(self) -> ContextRequest:
        item_ids = [item.id for item in self.items]
        if len(item_ids) != len(set(item_ids)):
            raise ValueError("ContextRequest item IDs must be unique")
        artifact_ids = [artifact.id for artifact in self.artifacts]
        if len(artifact_ids) != len(set(artifact_ids)):
            raise ValueError("ContextRequest artifact IDs must be unique")
        return self


class StrategyMetadata(ProtocolModel):
    name: str = Field(min_length=1, pattern=r"^[a-z0-9][a-z0-9._-]*$")
    version: str = Field(min_length=1)
    stage: StrategyStage
    execution_mode: ExecutionMode = ExecutionMode.SYNC
    api_version: str = "1"
    requires: set[str] = Field(default_factory=set)
    capabilities: set[str] = Field(default_factory=set)


class StrategyDecision(ProtocolModel):
    strategy: str
    action: StrategyAction
    item_ids: list[str] = Field(default_factory=list)
    reason: str
    details: dict[str, JsonValue] = Field(default_factory=dict)


class ContextPatch(ProtocolModel):
    type: PatchType
    target_ids: list[str]
    reason: str
    evidence_ids: list[str] = Field(default_factory=list)
    payload: dict[str, JsonValue] = Field(default_factory=dict)


class StrategyResult(ProtocolModel):
    items: list[ContextItem]
    artifacts: list[ContextArtifact] = Field(default_factory=list)
    decisions: list[StrategyDecision] = Field(default_factory=list)
    patches: list[ContextPatch] = Field(default_factory=list)
    metrics: dict[str, JsonValue] = Field(default_factory=dict)


class PlanStep(ProtocolModel):
    strategy: str
    when: str = "always"
    fallback: str | None = None
    on_error: ErrorPolicy = ErrorPolicy.ABORT
    execution_mode: ExecutionMode | None = None


class StrategyPlan(ProtocolModel):
    stage: StrategyStage
    steps: list[PlanStep]


class StepExecution(ProtocolModel):
    strategy: str
    status: StepStatus
    selected_by: str
    decisions: list[StrategyDecision] = Field(default_factory=list)
    artifacts: list[ContextArtifact] = Field(default_factory=list)
    patches: list[ContextPatch] = Field(default_factory=list)
    error: str | None = None


class OrchestrationResult(ProtocolModel):
    items: list[ContextItem]
    artifacts: list[ContextArtifact] = Field(default_factory=list)
    executions: list[StepExecution]
    patches: list[ContextPatch] = Field(default_factory=list)


class AssembledContext(ProtocolModel):
    items: list[ContextItem]
    estimated_tokens: int = Field(ge=0)
    trace_id: str | None = None


class ContextMutation(ProtocolModel):
    """Stable-ID change record derived from final logical context."""

    action: StrategyAction
    target_ids: list[str] = Field(default_factory=list)
    replacement_ids: list[str] = Field(default_factory=list)
    reason: str


class CompactUsage(ProtocolModel):
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    saved_tokens: int = Field(ge=0)
    token_budget: int = Field(gt=0)
    within_budget: bool = True
    overflow_tokens: int = Field(default=0, ge=0)


class AsyncJobInfo(ProtocolModel):
    status: AsyncJobStatus
    job_id: str | None = None
    source_fingerprint: str | None = None
    error: str | None = None


class CompactSnapshot(ProtocolModel):
    """A completed asynchronous artifact generation over one source snapshot."""

    id: str = Field(min_length=1)
    session_id: str = Field(min_length=1)
    source_fingerprint: str = Field(min_length=1)
    source_item_ids: list[str]
    items: list[ContextItem]
    artifacts: list[ContextArtifact] = Field(default_factory=list)
    executions: list[StepExecution] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class CompactResult(ProtocolModel):
    """The only result a host needs to apply for the current model request."""

    items: list[ContextItem]
    logical_items: list[ContextItem]
    artifacts: list[ContextArtifact] = Field(default_factory=list)
    mutations: list[ContextMutation] = Field(default_factory=list)
    executions: list[StepExecution] = Field(default_factory=list)
    usage: CompactUsage
    async_job: AsyncJobInfo
    diagnostics: dict[str, JsonValue] = Field(default_factory=dict)
