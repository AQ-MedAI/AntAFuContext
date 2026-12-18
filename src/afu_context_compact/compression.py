"""Incremental summary compaction with explicit artifacts and boundaries."""

from __future__ import annotations
from afu_context_compact.timeouts import SUMMARY_TIMEOUT_SECONDS

import asyncio
import hashlib
import inspect
import json
from collections.abc import Awaitable, Callable, Iterable, Sequence
from typing import Protocol

from afu_context_core import (
    ArtifactKind,
    ContextArtifact,
    ContextItem,
    ContextRequest,
    ContextStore,
    ContextStoreError,
    EvidenceStatus,
    ExecutionMode,
    ItemKind,
    PlaceholderMode,
    PlaceholderRef,
    SourceRef,
    StrategyAction,
    StrategyDecision,
    StrategyMetadata,
    StrategyResult,
    StrategyStage,
    persist_sources,
)
from afu_context_core.pipeline import fingerprint_context
from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from afu_context_compact.tokenizer import QwenTokenEstimator

DEFAULT_COMPACTION_TRIGGER_TOKENS = 20_000


class CompressionInput(BaseModel):
    """Framework-neutral payload supplied to a user-owned compressor."""

    model_config = ConfigDict(extra="forbid")
    items: list[ContextItem]
    previous_artifacts: list[ContextArtifact] = Field(default_factory=list)
    available_tokens: int = Field(gt=0)
    target_tokens: int | None = Field(default=None, gt=0)
    query: str = ""
    metadata: dict[str, JsonValue] = Field(default_factory=dict)


class CheckpointEntry(BaseModel):
    """One checkpoint statement with explicit source lineage."""

    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1)
    source_item_ids: list[str] = Field(min_length=1)
    exact: bool = False

    @model_validator(mode="after")
    def validate_source_ids(self) -> CheckpointEntry:
        if len(self.source_item_ids) != len(set(self.source_item_ids)):
            raise ValueError("checkpoint source_item_ids must be unique")
        return self


class ContextCheckpoint(BaseModel):
    """Restartable task state rather than an unconstrained prose summary."""

    model_config = ConfigDict(extra="forbid")
    objective: list[CheckpointEntry] = Field(default_factory=list)
    constraints: list[CheckpointEntry] = Field(default_factory=list)
    decisions: list[CheckpointEntry] = Field(default_factory=list)
    completed: list[CheckpointEntry] = Field(default_factory=list)
    current_state: list[CheckpointEntry] = Field(default_factory=list)
    evidence: list[CheckpointEntry] = Field(default_factory=list)
    failures: list[CheckpointEntry] = Field(default_factory=list)
    open_questions: list[CheckpointEntry] = Field(default_factory=list)
    next_steps: list[CheckpointEntry] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_nonempty(self) -> ContextCheckpoint:
        if not any(entries for _, entries in self.sections()):
            raise ValueError("checkpoint must contain at least one entry")
        return self

    def sections(self) -> tuple[tuple[str, list[CheckpointEntry]], ...]:
        return (
            ("Objective", self.objective),
            ("Hard constraints", self.constraints),
            ("Decisions", self.decisions),
            ("Completed work", self.completed),
            ("Current state", self.current_state),
            ("Evidence", self.evidence),
            ("Failures and rejected approaches", self.failures),
            ("Open questions", self.open_questions),
            ("Next steps", self.next_steps),
        )

    def render(self) -> str:
        rendered: list[str] = ["[afu_context compact checkpoint v1]"]
        for title, entries in self.sections():
            if not entries:
                continue
            rendered.append(f"\n## {title}")
            for entry in entries:
                source_ids = ",".join(entry.source_item_ids)
                exact = " exact" if entry.exact else ""
                rendered.append(f"- [sources={source_ids}{exact}] {entry.text}")
        return "\n".join(rendered)

    def source_item_ids(self) -> set[str]:
        return {
            source_id
            for _, entries in self.sections()
            for entry in entries
            for source_id in entry.source_item_ids
        }


class CompressionOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    content: str = ""
    checkpoint: ContextCheckpoint | None = None
    token_count: int | None = Field(default=None, ge=0)
    metadata: dict[str, JsonValue] = Field(default_factory=dict)

    @model_validator(mode="after")
    def materialize_checkpoint(self) -> CompressionOutput:
        if self.checkpoint is not None:
            self.content = self.checkpoint.render()
        if not self.content.strip():
            raise ValueError("compression output requires content or checkpoint")
        return self


class SummaryCompressor(Protocol):
    """A compressor may be synchronous or asynchronous."""

    def compress(
        self,
        request: CompressionInput,
    ) -> CompressionOutput | Awaitable[CompressionOutput]: ...


class TokenEstimator(Protocol):
    def count_text(self, text: str) -> int: ...

    def count_item(self, item: ContextItem) -> int: ...


def _weight(code):
    if 0x4E00 <= code <= 0x9FFF or 0x3400 <= code <= 0x4DBF:  # CJK ideographs
        return 1.0
    if 0xAC00 <= code <= 0xD7AF or 0x1100 <= code <= 0x11FF:  # Hangul
        return 1.0
    if 0x3040 <= code <= 0x30FF:  # Hiragana / Katakana
        return 1.0
    if code >= 0x1F000:  # Emoji and other astral symbols
        return 1.0
    if code >= 0x0370:  # Other non-Latin scripts (Greek, Cyrillic, Arabic, ...)
        return 0.5
    return 0.25


class HeuristicTokenEstimator:
    """Dependency-free estimate; hosts should inject their model tokenizer."""

    def count_text(self, text: str) -> int:
        if not text:
            return 0
        units = sum(_weight(ord(character)) for character in text)
        return max(1, int(units + 0.999))

    def count_item(self, item: ContextItem) -> int:
        if item.token_count is not None:
            return item.token_count
        if isinstance(item.content, str):
            content = item.content
        else:
            content = json.dumps(item.content, ensure_ascii=False, sort_keys=True)
        return self.count_text(content)


class ExtractiveSummaryCompressor:
    """Runnable no-model baseline that selects source lines without inventing facts."""

    def __init__(self, estimator: TokenEstimator | None = None) -> None:
        self._estimator = estimator or QwenTokenEstimator()

    def compress(self, request: CompressionInput) -> CompressionOutput:
        candidates: list[str] = []
        for artifact in request.previous_artifacts:
            candidates.append(f"[previous summary]\n{artifact.content}")
        for item in request.items:
            if isinstance(item.content, str):
                content = item.content.strip()
            else:
                content = json.dumps(item.content, ensure_ascii=False, sort_keys=True)
            if content:
                candidates.append(f"[{item.kind}] {content}")

        output_budget = request.target_tokens or request.available_tokens
        selected: list[str] = []
        used_tokens = 0
        for candidate in reversed(candidates):
            candidate_tokens = self._estimator.count_text(candidate)
            if selected and used_tokens + candidate_tokens > output_budget:
                continue
            if not selected and candidate_tokens > output_budget:
                candidate = _clip_to_token_budget(
                    candidate,
                    output_budget,
                    self._estimator,
                )
                candidate_tokens = self._estimator.count_text(candidate)
            selected.append(candidate)
            used_tokens += candidate_tokens
            if used_tokens >= output_budget:
                break

        selected.reverse()
        content = "\n".join(selected).strip()
        if not content:
            content = "[No source text retained by the extractive compressor.]"
        return CompressionOutput(
            content=content,
            token_count=self._estimator.count_text(content),
            metadata={"method": "extractive", "selected_segments": len(selected)},
        )


class IncrementalSummaryStrategy:
    """Replace an old history prefix with a reusable, query-independent summary.

    Only strategies explicitly declaring the ``query_aware`` capability receive
    the current query and request-level metadata. Execution timing does not
    change that boundary: forcing the default strategy synchronous is still
    query-independent.
    """

    metadata = StrategyMetadata(
        name="incremental_summary",
        version="0.1.0",
        stage=StrategyStage.COMPACT,
        execution_mode=ExecutionMode.ASYNC,
        capabilities={
            "sync_compressor",
            "async_compressor",
            "incremental",
            "artifacts",
            "structured_checkpoint",
            "reversible_store",
        },
    )

    def __init__(
        self,
        compressor: SummaryCompressor | None = None,
        *,
        strategy_name: str | None = None,
        execution_mode: ExecutionMode | None = None,
        capabilities: set[str] | None = None,
        trigger_tokens: int | None = DEFAULT_COMPACTION_TRIGGER_TOKENS,
        retain_recent_tokens: int = 0,
        target_summary_tokens: int | None = None,
        max_rounds: int = 3,
        compression_time_seconds: float = SUMMARY_TIMEOUT_SECONDS,
        fail_open: bool = True,
        estimator: TokenEstimator | None = None,
        context_store: ContextStore | None = None,
    ) -> None:
        if trigger_tokens is not None and trigger_tokens <= 0:
            raise ValueError("trigger_tokens must be positive")
        if retain_recent_tokens < 0:
            raise ValueError("retain_recent_tokens cannot be negative")
        if target_summary_tokens is not None and target_summary_tokens <= 0:
            raise ValueError("target_summary_tokens must be positive")
        if max_rounds <= 0:
            raise ValueError("max_rounds must be positive")
        if compression_time_seconds <= 0:
            raise ValueError("compression_time_seconds must be positive")
        metadata_updates: dict[str, object] = {}
        if strategy_name is not None:
            metadata_updates["name"] = strategy_name
        if execution_mode is not None:
            metadata_updates["execution_mode"] = execution_mode
        if capabilities is not None:
            metadata_updates["capabilities"] = capabilities
        self.metadata = type(self).metadata.model_copy(update=metadata_updates)
        self._estimator = estimator or QwenTokenEstimator()
        self._compressor = compressor or ExtractiveSummaryCompressor(self._estimator)
        self._trigger_tokens = trigger_tokens
        self._retain_recent_tokens = retain_recent_tokens
        self._target_summary_tokens = target_summary_tokens
        self._max_rounds = max_rounds
        self._compression_time_seconds = compression_time_seconds
        self._fail_open = fail_open
        self._context_store = context_store

    async def apply(
        self,
        request: ContextRequest,
        items: list[ContextItem],
    ) -> StrategyResult:
        total_tokens = sum(self._estimator.count_item(item) for item in items)
        working_set_tokens = sum(
            self._estimator.count_item(item)
            for item in items
            if not self._is_protected(item)
            # Historical user queries are deliberately carried verbatim beside
            # the Artifact. They must be supplied again when the next rolling
            # compression happens, but they are not newly accumulated source
            # text and must not retrigger compression on every following turn.
            and item.metadata.get("compact_retained_historical_query") is not True
        )
        protected_tokens = total_tokens - working_set_tokens
        trigger_tokens = min(
            request.token_budget,
            self._trigger_tokens or request.token_budget,
        )
        working_set_trigger_tokens = (
            trigger_tokens
            if self._trigger_tokens is not None and request.token_budget >= self._trigger_tokens
            else max(1, trigger_tokens - protected_tokens)
        )
        # The host measured the whole request (system prompt, tool definitions
        # and messages) with the provider's own accounting; the working set
        # above is a local estimate of the messages alone. When the host says
        # the context passed the trigger, follow it, as the dashboard does.
        # The host's number decides in both directions: a local estimate can
        # be far off (numeric tool output tokenizes very differently), and
        # compacting below the host's own measurement starts work the host
        # does not need yet.
        host_tokens = request.metadata.get("host_context_tokens")
        host_measured = (
            isinstance(host_tokens, int)
            and not isinstance(host_tokens, bool)
            and self._trigger_tokens is not None
        )
        if host_measured:
            below = host_tokens < trigger_tokens
        else:
            # Without the host's count, decide on the text itself, not on the
            # token_count a host adapter attached: those are quick character
            # weights (one token per CJK character, a quarter per ASCII one)
            # and price Chinese tool output at about twice what the model
            # charges. The adapter counts still size budgets and selections.
            measured_working_set = sum(
                self._measure_text(item)
                for item in items
                if not self._is_protected(item)
                and item.metadata.get("compact_retained_historical_query") is not True
            )
            below = measured_working_set < working_set_trigger_tokens
        # Sizes below are in this estimator's units. When the host measured the
        # same context as smaller (numeric tool output, for one, costs far
        # fewer real tokens than the estimate), scale the token limits so a
        # turn that fits the model is not treated as too large to summarize.
        scale = total_tokens / host_tokens if host_measured and host_tokens > 0 and total_tokens > host_tokens else 1.0
        if below:
            return self._skip(
                items,
                "compactable working set is within the compaction threshold",
                total_tokens,
                trigger_tokens=trigger_tokens,
                working_set_trigger_tokens=working_set_trigger_tokens,
                working_set_tokens=working_set_tokens,
            )

        configured_target_tokens = (
            min(self._target_summary_tokens, request.token_budget)
            if self._target_summary_tokens is not None
            else None
        )
        retain_recent_tokens = min(self._retain_recent_tokens, request.token_budget)
        # A current turn above half the trigger (and at least 8K) is "large".
        bounds = self._select_prefix(items, retain_recent_tokens, tail_limit=int(max(trigger_tokens // 2, 8_000) * scale))
        if bounds is None:
            return self._skip(
                items,
                "no safe history prefix is eligible",
                total_tokens,
                trigger_tokens=trigger_tokens,
            )
        start, end = bounds
        covered_items = items[start:end]
        preserved_items = items[:start] + items[end:]
        preserved_tokens = sum(self._estimator.count_item(item) for item in preserved_items)
        available_tokens = int(request.token_budget * scale) - preserved_tokens
        if available_tokens <= 0:
            return self._skip(
                items,
                "protected context exhausts the compaction budget",
                total_tokens,
                trigger_tokens=trigger_tokens,
                preserved_tokens=preserved_tokens,
            )
        target_summary_tokens = (
            min(configured_target_tokens, available_tokens)
            if configured_target_tokens is not None
            else None
        )

        try:
            parent_artifacts = self._resolve_parent_artifacts(covered_items, request.artifacts)
            source_items = [
                item
                for item in covered_items
                if item.placeholder is None or item.placeholder.mode != PlaceholderMode.MATERIALIZE
            ]
            persisted_refs: dict[str, SourceRef] = {}
            if self._context_store is not None:
                stored = persist_sources(source_items, self._context_store)
                persisted_refs = {
                    item.id: source_ref
                    for item, source_ref in zip(source_items, stored, strict=True)
                }
            artifacts, latest = await self._compress_rounds(
                request=request,
                source_items=source_items,
                parent_artifacts=parent_artifacts,
                persisted_refs=persisted_refs,
                available_tokens=available_tokens,
                target_summary_tokens=target_summary_tokens,
                trigger_tokens=working_set_trigger_tokens,
            )
        except Exception as exc:
            if not self._fail_open:
                raise
            return self._skip(
                items,
                "compaction failed; original context retained",
                total_tokens,
                error_type=type(exc).__name__,
                error_message=str(exc)[:500],
                trigger_tokens=trigger_tokens,
            )

        latest_covered_ids = set(latest.covered_item_ids)
        retained_user_items = []
        for item in source_items:
            already_retained = item.metadata.get("compact_retained_historical_query") is True
            if item.kind != ItemKind.USER or not (
                already_retained or item.id in latest_covered_ids
            ):
                continue
            original_item_id = str(item.metadata.get("compact_original_item_id", item.id))
            retained_user_items.append(
                item.model_copy(
                    deep=True,
                    update={
                        # The assistant/tool siblings from the original turn are
                        # represented by the Artifact. Use a stable derived ID so
                        # the original atomic group is fully replaced while the
                        # verbatim query remains available to future requests.
                        "id": (
                            item.id if already_retained else f"retained-query:{original_item_id}"
                        ),
                        "atomic_group": None,
                        "metadata": {
                            **item.metadata,
                            "compact_retained_historical_query": True,
                            "compact_original_item_id": original_item_id,
                            "compact_original_atomic_group": item.atomic_group,
                        },
                    },
                )
            )
        remaining_items = [
            item
            for item in covered_items
            if (item.placeholder is None or item.placeholder.mode != PlaceholderMode.MATERIALIZE)
            and item.id not in latest_covered_ids
            and item.metadata.get("compact_retained_historical_query") is not True
        ]
        replaced_logical_items = [
            item
            for item in covered_items
            if (
                item.placeholder is not None
                and item.placeholder.mode == PlaceholderMode.MATERIALIZE
            )
            or item.id in latest_covered_ids
        ]
        placeholder = ContextItem(
            id=f"placeholder:{latest.id}",
            kind=ItemKind.PLACEHOLDER,
            content=f"[context artifact reference: {latest.id}]",
            source=latest.source,
            # Budget the content that assembly will materialize, not the tiny
            # wire marker itself.
            token_count=latest.token_count,
            placeholder=PlaceholderRef(
                key=latest.id,
                mode=PlaceholderMode.MATERIALIZE,
                artifact_id=latest.id,
                evidence_status=EvidenceStatus.DERIVED,
            ),
            metadata={
                "strategy": self.metadata.name,
                "anchor_item_id": latest.anchor_item_id,
                "covered_item_count": len(latest.covered_item_ids),
                # A rolling compaction may cover a placeholder from the previous
                # snapshot. Runtime adapters must receive the original host item
                # IDs, not that internal placeholder ID, so they can validate and
                # commit the artifact against the native session surface.
                "replaced_item_ids": list(latest.covered_item_ids),
                "input_item_ids": [item.id for item in replaced_logical_items],
                "retained_item_ids": [item.id for item in retained_user_items],
            },
        )
        output = [
            *items[:start],
            *retained_user_items,
            placeholder,
            *remaining_items,
            *items[end:],
        ]
        metrics: dict[str, JsonValue] = {
            "input_tokens": total_tokens,
            "working_set_tokens": working_set_tokens,
            "trigger_tokens": trigger_tokens,
            "working_set_trigger_tokens": working_set_trigger_tokens,
            "covered_items": len(latest.covered_item_ids),
            "retained_user_items": len(retained_user_items),
            "uncompressed_items": len(remaining_items),
            "generated_artifacts": len(artifacts),
            "output_items": len(output),
            "target_summary_tokens": target_summary_tokens,
            "available_summary_tokens": available_tokens,
            "retain_recent_tokens": retain_recent_tokens,
            "reversible": bool(latest.recovery_refs),
            "recovery_sources": len(latest.recovery_refs),
            "preserve_user_messages": True,
        }
        return StrategyResult(
            items=output,
            artifacts=artifacts,
            decisions=[
                StrategyDecision(
                    strategy=self.metadata.name,
                    action=StrategyAction.REWRITE,
                    item_ids=[item.id for item in replaced_logical_items],
                    reason="eligible history prefix was replaced by a summary artifact reference",
                    details={
                        "artifact_id": latest.id,
                        "anchor_item_id": latest.anchor_item_id,
                        "rounds": len(artifacts),
                    },
                )
            ],
            metrics=metrics,
        )

    def _select_prefix(
        self,
        items: Sequence[ContextItem],
        retain_recent_tokens: int,
        tail_limit: int | None = None,
    ) -> tuple[int, int] | None:
        recent_start = len(items)
        if retain_recent_tokens > 0:
            recent_tokens = 0
            for index in range(len(items) - 1, -1, -1):
                item_tokens = self._estimator.count_item(items[index])
                recent_start = index
                recent_tokens += item_tokens
                if recent_tokens >= retain_recent_tokens:
                    break

        start = 0
        while start < recent_start and self._is_protected(items[start]):
            start += 1
        end = start
        while end < recent_start and not self._is_protected(items[end]):
            end += 1
        if end < len(items):
            # Never summarize a question while keeping its answer: end the prefix
            # at the start of the user turn that contains the first kept item.
            boundary = end
            while boundary > start and items[boundary].kind != ItemKind.USER:
                boundary -= 1
            # Only when an earlier complete turn remains to summarize; a single
            # long agentic turn (one prompt, many tool steps) keeps the old cut.
            # Also keep the old cut when the current turn alone is large: kept
            # verbatim it leaves the context above the trigger, and every
            # following turn would compact again without getting below it.
            tail_tokens = sum(self._estimator.count_item(item) for item in items[boundary:])
            if (
                boundary > start
                and items[boundary].kind == ItemKind.USER
                and items[end].kind != ItemKind.USER
                and (tail_limit is None or tail_tokens <= tail_limit)
            ):
                end = boundary
        if end <= start:
            return None

        candidate_ids = {item.id for item in items[start:end]}
        all_group_members: dict[str, set[str]] = {}
        for item in items:
            if item.atomic_group:
                all_group_members.setdefault(item.atomic_group, set()).add(item.id)
        for index in range(start, end):
            group = items[index].atomic_group
            if group and not all_group_members[group].issubset(candidate_ids):
                end = index
                break
        return (start, end) if end > start else None

    def _is_protected(self, item: ContextItem) -> bool:
        return item.required or item.kind == ItemKind.SYSTEM or item.scope.get("turn") == "current"

    def _measure_text(self, item: ContextItem) -> int:
        """The estimator's own count of an item's text, ignoring an attached token_count."""
        content = item.content if isinstance(item.content, str) else json.dumps(item.content, ensure_ascii=False, sort_keys=True)
        return self._estimator.count_text(content)

    def _resolve_parent_artifacts(
        self,
        items: Sequence[ContextItem],
        artifacts: Sequence[ContextArtifact],
    ) -> list[ContextArtifact]:
        artifact_by_id = {artifact.id: artifact for artifact in artifacts}
        parents: list[ContextArtifact] = []
        for item in items:
            placeholder = item.placeholder
            if placeholder is None or placeholder.mode != PlaceholderMode.MATERIALIZE:
                continue
            artifact = artifact_by_id.get(placeholder.artifact_id or "")
            if artifact is None:
                raise ValueError(f"unresolved compact artifact: {placeholder.artifact_id!r}")
            parents.append(artifact)
        return parents

    async def _compress_rounds(
        self,
        *,
        request: ContextRequest,
        source_items: list[ContextItem],
        parent_artifacts: list[ContextArtifact],
        persisted_refs: dict[str, SourceRef],
        available_tokens: int,
        target_summary_tokens: int | None,
        trigger_tokens: int,
    ) -> tuple[list[ContextArtifact], ContextArtifact]:
        parent_covered_ids = {
            item_id for artifact in parent_artifacts for item_id in artifact.covered_item_ids
        }
        previous_query_items = [
            item
            for item in source_items
            if item.kind == ItemKind.USER
            and (
                item.metadata.get("compact_retained_historical_query") is True
                or item.id in parent_covered_ids
            )
        ]
        previous_query_ids = {item.id for item in previous_query_items}
        remaining_items = [
            item
            for item in source_items
            if item.id not in parent_covered_ids and item.id not in previous_query_ids
        ]
        source_fingerprints: dict[str, JsonValue] = {}
        for parent in parent_artifacts:
            fingerprints = parent.metadata.get("source_fingerprints")
            if isinstance(fingerprints, dict):
                source_fingerprints.update(fingerprints)
        generated: list[ContextArtifact] = []
        round_parents = parent_artifacts
        query_items = previous_query_items
        previous_tokens = (
            sum(self._estimator.count_item(item) for item in query_items)
            + sum(self._estimator.count_item(item) for item in remaining_items)
            + sum(_artifact_tokens(artifact, self._estimator) for artifact in round_parents)
        )
        query_aware = "query_aware" in self.metadata.capabilities

        for round_number in range(1, self._max_rounds + 1):
            parent_tokens = sum(
                _artifact_tokens(artifact, self._estimator) for artifact in round_parents
            )
            query_tokens = sum(self._estimator.count_item(item) for item in query_items)
            batch = self._take_prefix_batch(
                remaining_items,
                # The trigger decides *when* to compact; it is not the model's
                # input ceiling. Once triggered, compact as much eligible delta
                # as the host/model budget allows. Otherwise a carried Artifact
                # plus verbatim historical queries can leave room for only one
                # turn per round and cause repeated three-round compactions.
                max(1, available_tokens - parent_tokens - query_tokens),
            )
            if not batch and not round_parents:
                break
            compression_items = [
                item.model_copy(
                    deep=True,
                    update={
                        "metadata": {
                            **item.metadata,
                            "compact_retained_historical_query": True,
                        }
                    },
                )
                for item in query_items
            ]
            compression_items.extend(item.model_copy(deep=True) for item in batch)
            compression_input = CompressionInput(
                items=compression_items,
                previous_artifacts=[artifact.model_copy(deep=True) for artifact in round_parents],
                available_tokens=available_tokens,
                target_tokens=target_summary_tokens,
                query=request.query if query_aware else "",
                metadata={
                    # Request metadata is arbitrary host data and can contain
                    # the current question too. Do not keyword-filter it.
                    **(request.metadata if query_aware else {}),
                    "round": round_number,
                    "session_id": request.session_id,
                    "query_aware": query_aware,
                    "artifact_update": "replace",
                },
            )
            output = await _call_compressor(
                self._compressor,
                compression_input,
                compression_time_seconds=self._compression_time_seconds,
            )
            covered_ids, source_refs = _merge_provenance(batch, round_parents)
            recovery_refs = _merge_recovery_refs(round_parents)
            recovery_refs.extend(
                persisted_refs[item.id] for item in batch if item.id in persisted_refs
            )
            recovery_refs = _deduplicate_source_refs(recovery_refs)
            source_fingerprints.update({item.id: fingerprint_context([item]) for item in batch})
            anchor_item_id = _last_source_item_id(batch, round_parents)
            if output.checkpoint is not None:
                unknown_ids = output.checkpoint.source_item_ids() - set(covered_ids)
                if unknown_ids:
                    unknown = ", ".join(sorted(unknown_ids))
                    raise ValueError(f"checkpoint references unknown source items: {unknown}")
                checkpoint, exact_metrics = _verify_exact_checkpoint_entries(
                    output.checkpoint,
                    source_items=compression_items,
                    recovery_refs=recovery_refs,
                    store=self._context_store,
                )
                output = output.model_copy(
                    update={
                        "checkpoint": checkpoint,
                        "content": checkpoint.render(),
                        "metadata": {
                            **output.metadata,
                            "checkpoint_schema": "afu_context.compact.checkpoint.v1",
                            **exact_metrics,
                        },
                    }
                )
            output_tokens = output.token_count
            if output_tokens is None:
                output_tokens = self._estimator.count_text(output.content)

            artifact = _build_artifact(
                output=output,
                output_tokens=output_tokens,
                covered_ids=covered_ids,
                source_refs=source_refs,
                recovery_refs=recovery_refs,
                anchor_item_id=anchor_item_id,
                parent_artifacts=round_parents,
                revision=_next_revision(parent_artifacts) + round_number,
                input_tokens=parent_tokens
                + query_tokens
                + sum(self._estimator.count_item(item) for item in batch),
            )
            artifact.metadata["source_fingerprints"] = source_fingerprints
            generated.append(artifact)
            if self._context_store is not None:
                self._context_store.put_artifact(artifact)
            del remaining_items[: len(batch)]
            post_tokens = output_tokens + sum(
                self._estimator.count_item(item) for item in remaining_items
            )
            if post_tokens <= trigger_tokens:
                break
            if post_tokens >= previous_tokens:
                break
            previous_tokens = post_tokens
            query_items = []
            round_parents = [artifact]

        if not generated or (generated[-1].token_count or 0) > available_tokens:
            raise ValueError("compressor did not produce an artifact within the host budget")
        return generated, generated[-1]

    def _take_prefix_batch(
        self,
        items: Sequence[ContextItem],
        token_budget: int,
    ) -> list[ContextItem]:
        """Take complete dialogue turns/atomic groups and always make progress."""

        batch: list[ContextItem] = []
        batch_tokens = 0
        index = 0
        while index < len(items):
            group = [items[index]]
            group_name = items[index].atomic_group
            index += 1
            if group_name is not None:
                while index < len(items) and items[index].atomic_group == group_name:
                    group.append(items[index])
                    index += 1
            elif group[0].kind == ItemKind.USER:
                # A user message and the assistant/tool messages that follow it
                # form one completed dialogue turn. Do not leave a question on
                # one side of a compression checkpoint and its answer on the
                # other merely because the token boundary falls between them.
                while index < len(items) and items[index].kind != ItemKind.USER:
                    group.append(items[index])
                    index += 1
            group_tokens = sum(self._estimator.count_item(item) for item in group)
            if batch and batch_tokens + group_tokens > token_budget:
                break
            batch.extend(group)
            batch_tokens += group_tokens
            if batch_tokens >= token_budget:
                break
        return batch

    def _skip(
        self,
        items: list[ContextItem],
        reason: str,
        total_tokens: int,
        **metrics: JsonValue,
    ) -> StrategyResult:
        return StrategyResult(
            items=list(items),
            decisions=[
                StrategyDecision(
                    strategy=self.metadata.name,
                    action=StrategyAction.SKIP,
                    reason=reason,
                    details={
                        key: value
                        for key, value in metrics.items()
                        if key in {"error_type", "error_message"}
                    },
                )
            ],
            metrics={"input_tokens": total_tokens, **metrics},
        )


async def _call_compressor(
    compressor: SummaryCompressor,
    request: CompressionInput,
    *,
    compression_time_seconds: float,
) -> CompressionOutput:
    async def invoke() -> CompressionOutput:
        result = await asyncio.to_thread(compressor.compress, request)
        if inspect.isawaitable(result):
            result = await result
        if not isinstance(result, CompressionOutput):
            raise TypeError("compressor must return CompressionOutput")
        return result

    return await asyncio.wait_for(invoke(), timeout=compression_time_seconds)


def _artifact_tokens(artifact: ContextArtifact, estimator: TokenEstimator) -> int:
    return (
        artifact.token_count
        if artifact.token_count is not None
        else estimator.count_text(artifact.content)
    )


def _merge_provenance(
    items: Sequence[ContextItem],
    parents: Sequence[ContextArtifact],
) -> tuple[list[str], list[SourceRef]]:
    covered_ids: list[str] = []
    refs: list[SourceRef] = []
    seen_ids: set[str] = set()
    seen_refs: set[tuple[str, str, str | None]] = set()

    for parent in parents:
        for item_id in parent.covered_item_ids:
            if item_id not in seen_ids:
                seen_ids.add(item_id)
                covered_ids.append(item_id)
        for source_ref in parent.source_refs:
            key = (source_ref.provider, source_ref.source_id, source_ref.version)
            if key not in seen_refs:
                seen_refs.add(key)
                refs.append(source_ref)

    for item in items:
        if item.placeholder and item.placeholder.mode == PlaceholderMode.MATERIALIZE:
            continue
        if item.id not in seen_ids:
            seen_ids.add(item.id)
            covered_ids.append(item.id)
        key = (item.source.provider, item.source.source_id, item.source.version)
        if key not in seen_refs:
            seen_refs.add(key)
            refs.append(item.source)
    return covered_ids, refs


def _merge_recovery_refs(parents: Sequence[ContextArtifact]) -> list[SourceRef]:
    return _deduplicate_source_refs(
        source_ref for parent in parents for source_ref in parent.recovery_refs
    )


def _deduplicate_source_refs(source_refs: Iterable[SourceRef]) -> list[SourceRef]:
    refs: list[SourceRef] = []
    seen: set[tuple[str, str, str | None]] = set()
    for source_ref in source_refs:
        key = (source_ref.provider, source_ref.source_id, source_ref.version)
        if key in seen:
            continue
        seen.add(key)
        refs.append(source_ref)
    return refs


def _verify_exact_checkpoint_entries(
    checkpoint: ContextCheckpoint,
    *,
    source_items: Sequence[ContextItem],
    recovery_refs: Sequence[SourceRef],
    store: ContextStore | None,
) -> tuple[ContextCheckpoint, dict[str, JsonValue]]:
    source_text: dict[str, str] = {}
    for item in source_items:
        source_text[item.id] = _item_text(item)
    if store is not None:
        for source_ref in recovery_refs:
            try:
                restored = store.get_item(source_ref)
            except ContextStoreError:
                continue
            source_text[restored.id] = _item_text(restored)

    requested = 0
    verified = 0
    updates: dict[str, list[CheckpointEntry]] = {}
    for section, entries in checkpoint.sections():
        field_name = _CHECKPOINT_SECTION_FIELDS[section]
        revised: list[CheckpointEntry] = []
        for entry in entries:
            if not entry.exact:
                revised.append(entry)
                continue
            requested += 1
            is_exact = any(
                entry.text in source_text[source_id]
                for source_id in entry.source_item_ids
                if source_id in source_text
            )
            if is_exact:
                verified += 1
                revised.append(entry)
            else:
                revised.append(entry.model_copy(update={"exact": False}))
        updates[field_name] = revised
    return checkpoint.model_copy(update=updates), {
        "checkpoint_exact_claims": requested,
        "checkpoint_exact_verified": verified,
        "checkpoint_exact_downgraded": requested - verified,
    }


_CHECKPOINT_SECTION_FIELDS = {
    "Objective": "objective",
    "Hard constraints": "constraints",
    "Decisions": "decisions",
    "Completed work": "completed",
    "Current state": "current_state",
    "Evidence": "evidence",
    "Failures and rejected approaches": "failures",
    "Open questions": "open_questions",
    "Next steps": "next_steps",
}


def _item_text(item: ContextItem) -> str:
    if isinstance(item.content, str):
        return item.content
    return json.dumps(item.content, ensure_ascii=False, sort_keys=True)


def _last_source_item_id(
    items: Sequence[ContextItem],
    parents: Sequence[ContextArtifact],
) -> str | None:
    for item in reversed(items):
        if item.placeholder is None or item.placeholder.mode != PlaceholderMode.MATERIALIZE:
            return item.id
    for parent in reversed(parents):
        if parent.anchor_item_id:
            return parent.anchor_item_id
    return None


def _next_revision(parents: Sequence[ContextArtifact]) -> int:
    revisions: list[int] = []
    for parent in parents:
        revision = parent.metadata.get("revision")
        if isinstance(revision, int):
            revisions.append(revision)
    return max(revisions, default=0)


def _build_artifact(
    *,
    output: CompressionOutput,
    output_tokens: int,
    covered_ids: list[str],
    source_refs: list[SourceRef],
    recovery_refs: list[SourceRef],
    anchor_item_id: str | None,
    parent_artifacts: Sequence[ContextArtifact],
    revision: int,
    input_tokens: int,
) -> ContextArtifact:
    digest_input = json.dumps(
        {
            "content": output.content,
            "covered_ids": covered_ids,
            "parents": [artifact.id for artifact in parent_artifacts],
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    artifact_id = f"summary:{hashlib.sha256(digest_input.encode()).hexdigest()[:20]}"
    return ContextArtifact(
        id=artifact_id,
        kind=ArtifactKind.SUMMARY,
        content=output.content,
        source=SourceRef(
            provider="afu_context.compact",
            source_id=artifact_id,
            version="0.1.0",
        ),
        covered_item_ids=covered_ids,
        source_refs=source_refs,
        recovery_refs=recovery_refs,
        anchor_item_id=anchor_item_id,
        parent_artifact_ids=[artifact.id for artifact in parent_artifacts],
        token_count=output_tokens,
        metadata={
            "strategy": "incremental_summary",
            "revision": revision,
            "input_tokens": input_tokens,
            **output.metadata,
        },
    )


def _clip_to_token_budget(
    text: str,
    target_tokens: int,
    estimator: TokenEstimator,
) -> str:
    low = 0
    high = len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if estimator.count_text(text[:middle]) <= target_tokens:
            low = middle
        else:
            high = middle - 1
    return text[:low]


CompressorCallable = Callable[
    [CompressionInput],
    CompressionOutput | Awaitable[CompressionOutput],
]


class CallableCompressor:
    """Small adapter for a sync or async function supplied by an application."""

    def __init__(self, function: CompressorCallable) -> None:
        self._function = function

    def compress(
        self,
        request: CompressionInput,
    ) -> CompressionOutput | Awaitable[CompressionOutput]:
        return self._function(request)
