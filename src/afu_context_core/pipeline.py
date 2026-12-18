"""One-call context compact with strategy-level sync/async execution."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import Awaitable, Callable, Sequence
from typing import Protocol, runtime_checkable

from pydantic import JsonValue

from afu_context_core.compact_store import (
    AtomicCompactStore,
    CompactStore,
    InMemoryCompactStore,
)
from afu_context_core.exceptions import ContextStoreError
from afu_context_core.index import ContextIndex, diff_context
from afu_context_core.materialize import materialize_placeholders
from afu_context_core.models import (
    ArtifactStatus,
    AsyncJobInfo,
    AsyncJobStatus,
    CompactResult,
    CompactSnapshot,
    CompactUsage,
    ContextArtifact,
    ContextItem,
    ContextRequest,
    ExecutionMode,
    PlaceholderMode,
    StepExecution,
    StrategyPlan,
)
from afu_context_core.orchestrator import StrategyOrchestrator
from afu_context_core.strategy import StrategyRegistry

TaskFactory = Callable[[], Awaitable[None]]
RequestPredicate = Callable[[ContextRequest], bool]
PlanPredicate = Callable[[ContextRequest, list[ContextItem]], bool]


@runtime_checkable
class BackgroundExecutor(Protocol):
    """Replaceable execution seam for asynchronous preparation work."""

    def submit(self, job_id: str, factory: TaskFactory) -> bool: ...

    def status(self, job_id: str) -> AsyncJobStatus: ...

    def error(self, job_id: str) -> str | None: ...

    async def wait(self, job_id: str) -> None: ...

    async def drain(self) -> None: ...


class InProcessBackgroundExecutor:
    """Small embeddable executor; hosts may replace it with their own queue.

    Jobs sharing a lane (the session for compaction jobs) run one at a time.
    While a lane is busy only the newest submission is kept; superseded queued
    jobs never call the model. Finished jobs keep only their outcome.
    """

    _HISTORY = 256

    def __init__(self) -> None:
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._errors: dict[str, str] = {}
        self._done: dict[str, None] = {}
        self._queued: dict[str, tuple[str, TaskFactory]] = {}
        self._lane_running: dict[str, str] = {}
        self._waiters: dict[str, asyncio.Event] = {}

    @staticmethod
    def _lane(job_id: str) -> str:
        return job_id.rsplit(":", 1)[0] if job_id.startswith("async:") else job_id

    def submit(self, job_id: str, factory: TaskFactory) -> bool:
        if self.status(job_id) in (AsyncJobStatus.RUNNING, AsyncJobStatus.SCHEDULED):
            return False
        self._errors.pop(job_id, None)
        self._done.pop(job_id, None)
        lane = self._lane(job_id)
        self._waiters.setdefault(job_id, asyncio.Event()).clear()
        if lane in self._lane_running:
            previous = self._queued.get(lane)
            if previous is not None and previous[0] != job_id:
                waiter = self._waiters.pop(previous[0], None)
                if waiter is not None:
                    waiter.set()  # Superseded before it ran: never marked done.
            self._queued[lane] = (job_id, factory)
            return True
        self._start(lane, job_id, factory)
        return True

    def _start(self, lane: str, job_id: str, factory: TaskFactory) -> None:
        self._lane_running[lane] = job_id
        task = asyncio.create_task(self._run(job_id, factory))
        self._tasks[job_id] = task
        task.add_done_callback(lambda _t, lane=lane, job_id=job_id: self._finished(lane, job_id))

    def _finished(self, lane: str, job_id: str) -> None:
        self._tasks.pop(job_id, None)
        self._settle(job_id)
        if self._lane_running.get(lane) == job_id:
            del self._lane_running[lane]
        queued = self._queued.pop(lane, None)
        if queued is not None:
            self._start(lane, *queued)

    def _settle(self, job_id: str) -> None:
        self._done[job_id] = None
        while len(self._done) > self._HISTORY:
            old = next(iter(self._done))
            del self._done[old]
            self._errors.pop(old, None)
            self._waiters.pop(old, None)
        waiter = self._waiters.get(job_id)
        if waiter is not None:
            waiter.set()

    def status(self, job_id: str) -> AsyncJobStatus:
        if job_id in self._tasks:
            return AsyncJobStatus.RUNNING
        if any(queued[0] == job_id for queued in self._queued.values()):
            return AsyncJobStatus.SCHEDULED
        if job_id in self._errors:
            return AsyncJobStatus.FAILED
        if job_id in self._done:
            return AsyncJobStatus.COMPLETED
        return AsyncJobStatus.NOT_SCHEDULED

    def error(self, job_id: str) -> str | None:
        return self._errors.get(job_id)

    async def wait(self, job_id: str) -> None:
        waiter = self._waiters.get(job_id)
        if waiter is not None:
            await waiter.wait()

    async def drain(self) -> None:
        while self._tasks or self._queued:
            tasks = list(self._tasks.values())
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            else:
                await asyncio.sleep(0)

    async def _run(self, job_id: str, factory: TaskFactory) -> None:
        try:
            await factory()
        except Exception as exc:  # Background failures must not fail the hot request.
            self._errors[job_id] = f"{type(exc).__name__}: {exc}"


class ContextCompactor:
    """Execute synchronous transforms now and prepare model artifacts off-path."""

    def __init__(
        self,
        registry: StrategyRegistry,
        *,
        sync_plans: Sequence[StrategyPlan] = (),
        async_plans: Sequence[StrategyPlan] = (),
        store: CompactStore | None = None,
        background: BackgroundExecutor | None = None,
        async_request_filter: RequestPredicate | None = None,
        predicates: dict[str, PlanPredicate] | None = None,
        token_counter: Callable[[ContextItem], int] | None = None,
    ) -> None:
        self._registry = registry
        self._count_tokens = (
            (lambda items: sum(token_counter(item) for item in items))
            if token_counter is not None
            else _estimate_tokens
        )
        self._orchestrator = StrategyOrchestrator(registry, predicates)
        self._sync_plans = tuple(sync_plans)
        self._async_plans = tuple(async_plans)
        self._store = store or InMemoryCompactStore()
        self._background = background or InProcessBackgroundExecutor()
        self._failed_retry: dict[str, float] = {}
        self._async_request_filter = async_request_filter or (lambda _: True)
        self._validate_plans(self._sync_plans, ExecutionMode.SYNC)
        self._validate_plans(self._async_plans, ExecutionMode.ASYNC)

    async def compact(self, request: ContextRequest) -> CompactResult:
        """Return the complete model-ready context for one host request."""

        input_tokens = self._count_tokens(request.items)
        source_fingerprint = fingerprint_context(request.items)
        force_sync = request.mode == "sync" or request.metadata.get("force_sync") is True
        async_eligible = self._async_request_filter(request)
        snapshot: CompactSnapshot | None = None
        async_job: AsyncJobInfo

        if force_sync and async_eligible:
            try:
                snapshot = await self.prepare_async(request)
                async_job = AsyncJobInfo(
                    status=AsyncJobStatus.COMPLETED,
                    job_id=f"sync:{source_fingerprint}",
                    source_fingerprint=source_fingerprint,
                )
            except Exception as exc:
                if request.session_id is not None:
                    snapshot = self._store.get_latest_snapshot(request.session_id)
                async_job = AsyncJobInfo(
                    status=AsyncJobStatus.FAILED,
                    source_fingerprint=source_fingerprint,
                    error=f"{type(exc).__name__}: {exc}",
                )
        elif force_sync or not async_eligible:
            async_job = AsyncJobInfo(
                status=AsyncJobStatus.NOT_SCHEDULED,
                source_fingerprint=source_fingerprint,
            )
        elif request.session_id is not None:
            snapshot = self._store.get_latest_snapshot(request.session_id)
            async_job = self._schedule_async(request, source_fingerprint, snapshot)
        else:
            async_job = AsyncJobInfo(
                status=AsyncJobStatus.NOT_SCHEDULED,
                source_fingerprint=source_fingerprint,
                error="session_id is required for asynchronous artifact reuse",
            )

        logical_items = list(request.items)
        artifacts = list(request.artifacts)
        applied_snapshot_id: str | None = None
        snapshot_reason = "no completed snapshot"
        snapshot_executions: list[StepExecution] = []
        if snapshot is not None:
            logical_items, snapshot_artifacts, applied, snapshot_reason = apply_snapshot(
                request.items,
                snapshot,
            )
            if applied:
                artifacts = _merge_artifacts(artifacts, snapshot_artifacts)
                applied_snapshot_id = snapshot.id
                snapshot_executions = snapshot.executions

        sync_executions: list[StepExecution] = []
        for plan in self._sync_plans:
            stage_request = request.model_copy(
                update={"items": logical_items, "artifacts": artifacts}
            )
            result = await self._orchestrator.execute(stage_request, plan)
            logical_items = result.items
            artifacts = result.artifacts
            sync_executions.extend(result.executions)

        model_items = materialize_placeholders(logical_items, artifacts)
        output_tokens = self._count_tokens(model_items)
        overflow_tokens = max(0, output_tokens - request.token_budget)
        diagnostics: dict[str, JsonValue] = {
            "execution_boundary": "strategy",
            "sync_strategy_count": len(sync_executions),
            "async_plan_count": len(self._async_plans),
            "async_eligible": async_eligible,
            "applied_snapshot_id": applied_snapshot_id,
            "snapshot_reason": snapshot_reason,
            "force_sync": force_sync,
            "within_token_budget": overflow_tokens == 0,
            "overflow_tokens": overflow_tokens,
        }
        executions = [*snapshot_executions, *sync_executions]
        return CompactResult(
            items=model_items,
            logical_items=logical_items,
            artifacts=artifacts,
            mutations=diff_context(request.items, logical_items),
            executions=executions,
            usage=CompactUsage(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                saved_tokens=max(0, input_tokens - output_tokens),
                token_budget=request.token_budget,
                within_budget=overflow_tokens == 0,
                overflow_tokens=overflow_tokens,
            ),
            async_job=async_job,
            diagnostics=diagnostics,
        )

    async def prepare_async(self, request: ContextRequest) -> CompactSnapshot:
        """Generate and persist the next reusable artifact snapshot.

        A previous completed summary is overlaid before the next compression.
        Repeated asynchronous work is incremental: the compressor sees retained
        historical user queries, the previous Artifact, and the complete raw
        dialogue after its coverage point.
        """

        source_fingerprint = fingerprint_context(request.items)
        logical_items = list(request.items)
        artifacts = list(request.artifacts)
        executions: list[StepExecution] = []
        previous: CompactSnapshot | None = None

        if request.session_id is not None:
            previous = self._store.get_latest_snapshot(request.session_id)
            if (
                previous is not None
                and previous.source_fingerprint == source_fingerprint
                and not _snapshot_failed(previous)
            ):
                return previous
            if previous is not None:
                overlaid, previous_artifacts, applied, _ = apply_snapshot(
                    request.items,
                    previous,
                )
                if applied:
                    logical_items = overlaid
                    artifacts = _merge_artifacts(artifacts, previous_artifacts)
                    request = _rescale_host_measurement(request, self._count_tokens, request.items, logical_items, artifacts)

        for plan in self._async_plans:
            stage_request = request.model_copy(
                update={"items": logical_items, "artifacts": artifacts}
            )
            result = await self._orchestrator.execute(stage_request, plan)
            logical_items = result.items
            artifacts = result.artifacts
            executions.extend(result.executions)

        session_id = request.session_id or f"stateless:{source_fingerprint[:16]}"
        snapshot_id = _snapshot_id(session_id, source_fingerprint, logical_items, artifacts)
        snapshot = CompactSnapshot(
            id=snapshot_id,
            session_id=session_id,
            source_fingerprint=source_fingerprint,
            source_item_ids=[item.id for item in request.items],
            items=logical_items,
            artifacts=artifacts,
            executions=executions,
        )
        if request.session_id is not None:
            if isinstance(self._store, AtomicCompactStore):
                accepted = self._store.compare_and_set_snapshot(
                    snapshot, previous.id if previous else None
                )
                if not accepted:
                    # Never activate the losing generation. The caller will
                    # still validate the winner's coverage before using it.
                    winner = self._store.get_latest_snapshot(request.session_id)
                    if winner is None:
                        raise ContextStoreError("snapshot changed during atomic publication")
                    return winner
                return snapshot
            latest = self._store.get_latest_snapshot(request.session_id)
            # An overlapping job may have advanced the session while this model
            # call was in flight. Do not overwrite that completed generation.
            if (latest.id if latest else None) == (previous.id if previous else None):
                self._store.put_snapshot(snapshot)
        return snapshot

    async def wait_for_background(self, session_id: str, items: Sequence[ContextItem]) -> None:
        await self._background.wait(_job_id(session_id, fingerprint_context(items)))

    async def drain(self) -> None:
        await self._background.drain()

    def latest_snapshot(self, session_id: str) -> CompactSnapshot | None:
        """Return a defensive copy of the latest completed session snapshot."""

        return self._store.get_latest_snapshot(session_id)

    def _schedule_async(
        self,
        request: ContextRequest,
        source_fingerprint: str,
        latest: CompactSnapshot | None,
    ) -> AsyncJobInfo:
        assert request.session_id is not None
        if not self._async_plans:
            return AsyncJobInfo(
                status=AsyncJobStatus.NOT_SCHEDULED,
                source_fingerprint=source_fingerprint,
            )
        if (
            latest is not None
            and latest.source_fingerprint == source_fingerprint
            and not _snapshot_failed(latest)
        ):
            return AsyncJobInfo(
                status=AsyncJobStatus.COMPLETED,
                job_id=_job_id(request.session_id, source_fingerprint),
                source_fingerprint=source_fingerprint,
            )

        job_id = _job_id(request.session_id, source_fingerprint)
        # A failed summary of this same history is retried after a pause, not
        # on every request (each retry is a full model call).
        now = time.monotonic()
        failed = self._background.status(job_id) == AsyncJobStatus.FAILED or (
            latest is not None and latest.source_fingerprint == source_fingerprint
        )
        if failed and self._failed_retry.get(job_id, 0.0) > now:
            return AsyncJobInfo(
                status=AsyncJobStatus.FAILED,
                job_id=job_id,
                source_fingerprint=source_fingerprint,
                error=self._background.error(job_id) or "summary failed; retrying later",
            )
        self._failed_retry[job_id] = now + FAILED_RETRY_SECONDS
        while len(self._failed_retry) > 256:
            del self._failed_retry[next(iter(self._failed_retry))]
        frozen = request.model_copy(deep=True)
        submitted = self._background.submit(job_id, lambda: self._prepare_job(frozen))
        status = AsyncJobStatus.SCHEDULED if submitted else self._background.status(job_id)
        return AsyncJobInfo(
            status=status,
            job_id=job_id,
            source_fingerprint=source_fingerprint,
            error=self._background.error(job_id),
        )

    async def _prepare_job(self, request: ContextRequest) -> None:
        await self.prepare_async(request)

    def _validate_plans(
        self,
        plans: Sequence[StrategyPlan],
        expected: ExecutionMode,
    ) -> None:
        for plan in plans:
            for step in plan.steps:
                strategy = self._registry.get(step.strategy)
                configured = step.execution_mode or strategy.metadata.execution_mode
                if str(configured) != str(expected):
                    raise ValueError(
                        f"strategy {step.strategy!r} is {configured!r}, not {expected!r}; "
                        "set PlanStep.execution_mode explicitly for a deliberate fallback"
                    )


def _rescale_host_measurement(request, count, before, after, artifacts):
    """The host measured the history before the ready summary replaces it.

    A request queued while that summary was being made (Pi and DSH ask after
    every turn) still carries the pre-summary size. Scale it by how much the
    summary shrinks the same history, so the trigger sees the context the host
    will send once it uses the summary, not a context that is already covered.
    """
    host = request.metadata.get("host_context_tokens")
    if not isinstance(host, int) or isinstance(host, bool) or host <= 0:
        return request
    full, kept = count(list(before)), count(materialize_placeholders(list(after), list(artifacts)))
    if full <= 0 or kept >= full:
        return request
    return request.model_copy(update={"metadata": {**request.metadata, "host_context_tokens": max(1, round(host * kept / full))}})


FAILED_RETRY_SECONDS = 300.0


def _snapshot_failed(snapshot: CompactSnapshot) -> bool:
    return any(
        decision.reason.startswith("compaction failed;")
        for execution in snapshot.executions
        for decision in execution.decisions
    )


def fingerprint_context(items: Sequence[ContextItem]) -> str:
    payload = [item.model_dump(mode="json", exclude={"created_at"}) for item in items]
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(encoded.encode()).hexdigest()


def apply_snapshot(
    current_items: Sequence[ContextItem],
    snapshot: CompactSnapshot,
) -> tuple[list[ContextItem], list[ContextArtifact], bool, str]:
    """Overlay validated artifacts on full history or a checkpoint plus suffix.

    Stable IDs alone do not prove coverage: source bodies may have changed.
    New artifacts carry per-item fingerprints; older snapshots fail open when
    their source content cannot be verified.
    """

    current = list(current_items)
    artifact_by_id = {artifact.id: artifact for artifact in snapshot.artifacts}
    placeholders = [
        item
        for item in snapshot.items
        if item.placeholder is not None and item.placeholder.mode == PlaceholderMode.MATERIALIZE
    ]
    if not placeholders:
        return current, [], False, "completed snapshot contains no materialized artifact"

    applied_artifacts: list[ContextArtifact] = []
    for placeholder in placeholders:
        artifact_id = placeholder.placeholder.artifact_id if placeholder.placeholder else None
        artifact = artifact_by_id.get(artifact_id or "")
        if artifact is None or artifact.status != ArtifactStatus.ACTIVE:
            continue
        retained_ids_value = placeholder.metadata.get("retained_item_ids")
        retained_ids = (
            [str(item_id) for item_id in retained_ids_value]
            if isinstance(retained_ids_value, list)
            else []
        )
        retained_id_set = set(retained_ids)
        retained_by_id = {item.id: item for item in snapshot.items if item.id in retained_id_set}
        existing = next((item for item in current if item.id == placeholder.id), None)
        if existing is not None:
            if _matches_checkpoint(existing, placeholder, artifact):
                current_ids = {item.id for item in current}
                restored = [
                    retained_by_id[item_id]
                    for item_id in retained_ids
                    if item_id in retained_by_id and item_id not in current_ids
                ]
                position = current.index(existing)
                current = [
                    *current[:position],
                    *restored,
                    placeholder,
                    *current[position + 1 :],
                ]
                applied_artifacts.append(artifact)
            continue
        index = ContextIndex(current)
        replacement_targets = placeholder.metadata.get(
            "input_item_ids", placeholder.metadata.get("replaced_item_ids")
        )
        candidate_targets = (
            [str(item_id) for item_id in replacement_targets]
            if isinstance(replacement_targets, list)
            else []
        )
        current_ids = {item.id for item in current}
        missing_targets = set(candidate_targets) - current_ids
        if missing_targets and not missing_targets.issubset(retained_id_set):
            candidate_targets = []
            bounds = None
        else:
            candidate_targets = [item_id for item_id in candidate_targets if item_id in current_ids]
            bounds = index.contiguous_range(candidate_targets)
        targets = candidate_targets
        if bounds is None:
            targets = artifact.covered_item_ids
            bounds = index.contiguous_range(targets)
        if bounds is None:
            continue
        start, end = bounds
        if any(item.required or item.scope.get("turn") == "current" for item in current[start:end]):
            continue
        fingerprints = artifact.metadata.get("source_fingerprints")
        if not isinstance(fingerprints, dict):
            continue
        ancestors = set(artifact.parent_artifact_ids)
        pending = list(ancestors)
        while pending:
            ancestor = artifact_by_id.get(pending.pop())
            if ancestor is not None:
                unseen = set(ancestor.parent_artifact_ids) - ancestors
                ancestors.update(unseen)
                pending.extend(unseen)
        valid = True
        for item in current[start:end]:
            parent = next(
                (value for value in snapshot.artifacts if item.id == f"placeholder:{value.id}"),
                None,
            )
            if parent is not None:
                ref = item.placeholder
                valid = parent.id in ancestors and (
                    (ref is not None and ref.artifact_id == parent.id)
                    or (
                        item.metadata.get("artifact_id") == parent.id
                        and item.content == parent.content
                    )
                )
            else:
                valid = fingerprints.get(item.id) == fingerprint_context([item])
            if not valid:
                break
        if not valid:
            continue
        current_by_id = {item.id: item for item in current[start:end]}
        replacement = [
            current_by_id.get(item_id, retained_by_id[item_id])
            for item_id in retained_ids
            if item_id in current_by_id or item_id in retained_by_id
        ]
        replacement.append(placeholder)
        current = index.replace(targets, replacement)
        applied_artifacts.append(artifact)

    if not applied_artifacts:
        return list(current_items), [], False, "artifact coverage is not a safe current range"
    return current, applied_artifacts, True, "latest completed artifact applied"


def _matches_checkpoint(
    item: ContextItem,
    placeholder: ContextItem,
    artifact: ContextArtifact,
) -> bool:
    if item.required or item.scope.get("turn") == "current":
        return False
    if item.placeholder is not None:
        return item.placeholder == placeholder.placeholder and item.content == placeholder.content
    return item.metadata.get("artifact_id") == artifact.id and item.content == artifact.content


def _estimate_tokens(items: Sequence[ContextItem]) -> int:
    total = 0
    for item in items:
        if item.token_count is not None:
            total += item.token_count
            continue
        if isinstance(item.content, str):
            content = item.content
        else:
            content = json.dumps(item.content, ensure_ascii=False, sort_keys=True)
        units = sum(1.0 if "\u4e00" <= char <= "\u9fff" else 0.25 for char in content)
        total += max(1, int(units + 0.999)) if content else 0
    return total


def _merge_artifacts(
    current: Sequence[ContextArtifact],
    updates: Sequence[ContextArtifact],
) -> list[ContextArtifact]:
    merged = {artifact.id: artifact for artifact in current}
    order = [artifact.id for artifact in current]
    for artifact in updates:
        if artifact.id not in merged:
            order.append(artifact.id)
        merged[artifact.id] = artifact
    return [merged[artifact_id] for artifact_id in order]


def _job_id(session_id: str, source_fingerprint: str) -> str:
    return f"async:{session_id}:{source_fingerprint[:20]}"


def _snapshot_id(
    session_id: str,
    source_fingerprint: str,
    items: Sequence[ContextItem],
    artifacts: Sequence[ContextArtifact],
) -> str:
    payload = {
        "session_id": session_id,
        "source_fingerprint": source_fingerprint,
        "item_ids": [item.id for item in items],
        "artifact_ids": [artifact.id for artifact in artifacts],
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return f"snapshot:{hashlib.sha256(encoded.encode()).hexdigest()[:24]}"
