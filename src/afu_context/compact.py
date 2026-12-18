"""Public one-call Compact plugin for afu_context."""

from __future__ import annotations
from afu_context_compact.timeouts import SUMMARY_TIMEOUT_SECONDS

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, TypeVar

from afu_context_compact import (
    DEFAULT_COMPACTION_TRIGGER_TOKENS,
    DEFAULT_TOOL_RESULT_MAX_CHARS,
    QwenTokenEstimator,
    SummaryCompressor,
    TokenEstimator,
)
from afu_context_core import (
    BackgroundExecutor,
    CompactResult,
    CompactSnapshot,
    CompactStore,
    ContextAdapter,
    ContextCompactor,
    ContextItem,
    ContextRequest,
    ContextStore,
    ContextStoreError,
    PlanStep,
    SourceRef,
    SQLiteCompactStore,
    SQLiteContextStore,
    StrategyPlan,
    StrategyStage,
)

from afu_context.bundle import build_default_registry

NativeContextT = TypeVar("NativeContextT")
NativeResultT = TypeVar("NativeResultT")


class CompactPlugin:
    """Native context in, complete compacted context out.

    Deterministic pruning, placeholdering, truncation and assembly run on the
    request path. Model-backed compression prepares snapshots in the background
    by default. Requests may override the plugin's configured mode.
    """

    def __init__(
        self,
        compactor: ContextCompactor,
        *,
        context_store: ContextStore | None = None,
        mode: str = "async",
    ) -> None:
        if mode not in {"sync", "async", "active"}:
            raise ValueError("mode must be 'sync' or 'async' ('active' is a legacy async alias)")
        self.compactor = compactor
        self._context_store = context_store
        self.mode = "async" if mode == "active" else mode

    def restore_item(self, source: SourceRef) -> ContextItem:
        """Restore an exact stored item; the host decides when to expose it."""
        if self._context_store is None:
            raise ContextStoreError("no ContextStore configured for source recovery")
        return self._context_store.get_item(source)

    async def compact(self, request: ContextRequest) -> CompactResult:
        # model_copy(update=...) bypasses validation. Check only the override,
        # without serializing a potentially large context on the hot path.
        if request.mode not in (None, "sync", "async", "active"):
            raise ValueError("request mode must be 'sync', 'async', 'active' or None")
        mode = request.mode or self.mode
        resolved = request.model_copy(update={"mode": "async" if mode == "active" else mode})
        return await self.compactor.compact(resolved)

    async def compact_json(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """Run the stable JSON-wire protocol without coupling a host to Pydantic."""

        typed_request = ContextRequest.model_validate(dict(request))
        result = await self.compact(typed_request)
        return result.model_dump(mode="json")

    async def compact_native(
        self,
        adapter: ContextAdapter[NativeContextT, NativeResultT],
        native_context: NativeContextT,
    ) -> NativeResultT:
        request = adapter.to_request(native_context)
        result = await self.compact(request)
        return adapter.from_result(native_context, result)

    async def prepare(self, request: ContextRequest) -> CompactSnapshot:
        """Explicitly prepare an async artifact for queue/worker integrations."""

        return await self.compactor.prepare_async(request)

    async def drain(self) -> None:
        """Wait for in-process background work; intended for tests and shutdown."""

        await self.compactor.drain()

    def latest_snapshot(self, session_id: str) -> CompactSnapshot | None:
        """Inspect completed state without coupling an Adapter to the store."""

        return self.compactor.latest_snapshot(session_id)


def build_default_plugin(
    *,
    mode: str = "async",
    state_path: str | Path | None = ".afu_context/state.sqlite",
    compressor: SummaryCompressor | None = None,
    estimator: TokenEstimator | None = None,
    context_store: ContextStore | None = None,
    compact_store: CompactStore | None = None,
    background: BackgroundExecutor | None = None,
    trigger_tokens: int | None = DEFAULT_COMPACTION_TRIGGER_TOKENS,
    retain_recent_tokens: int = 0,
    max_rounds: int = 3,
    compression_time_seconds: float = SUMMARY_TIMEOUT_SECONDS,
    tool_result_max_chars: int | None = DEFAULT_TOOL_RESULT_MAX_CHARS,
    truncate_tool_result_max_chars: int | None = None,
    unload_tool_names: set[str] | None = None,
    sync_steps: Sequence[str] | None = None,
) -> CompactPlugin:
    """Build Compact with local persistence and reversible trimming by default.

    Mode defaults to async; an explicit request mode overrides it for one call.
    Pass state_path=None to disable local persistence; without an injected
    ContextStore, reversible trimming then safely leaves source text unchanged.
    Pass tool_result_max_chars=None to disable reversible trimming explicitly.
    """

    if mode not in {"sync", "async", "active"}:
        raise ValueError("mode must be 'sync' or 'async' ('active' is a legacy async alias)")
    artifact_store = context_store
    snapshot_store = compact_store
    if state_path is not None and (artifact_store is None or snapshot_store is None):
        state_file = Path(state_path)
        state_file.parent.mkdir(parents=True, exist_ok=True)
        artifact_store = artifact_store or SQLiteContextStore(state_file)
        snapshot_store = snapshot_store or SQLiteCompactStore(state_file)

    estimator = estimator or QwenTokenEstimator()
    registry = build_default_registry(
        compressor=compressor,
        estimator=estimator,
        context_store=artifact_store,
        trigger_tokens=trigger_tokens,
        retain_recent_tokens=retain_recent_tokens,
        max_rounds=max_rounds,
        compression_time_seconds=compression_time_seconds,
        tool_result_max_chars=tool_result_max_chars,
        truncate_tool_result_max_chars=truncate_tool_result_max_chars,
        unload_tool_names=unload_tool_names,
    )
    configured_sync_steps = (
        (
            "deduplicate",
            "reversible_tool_results",
            "tool_result_placeholder",
            "truncate_tool_results",
        )
        if sync_steps is None
        else tuple(sync_steps)
    )
    sync_plans = (
        [
            StrategyPlan(
                stage=StrategyStage.COMPACT,
                steps=[PlanStep(strategy=name) for name in configured_sync_steps],
            )
        ]
        if configured_sync_steps
        else []
    )
    async_plans = [
        StrategyPlan(
            stage=StrategyStage.COMPACT,
            steps=[PlanStep(strategy="incremental_summary")],
        )
    ]
    return CompactPlugin(
        ContextCompactor(
            registry,
            sync_plans=sync_plans,
            async_plans=async_plans,
            store=snapshot_store,
            background=background,
            token_counter=estimator.count_item,
        ),
        context_store=artifact_store,
        mode=mode,
    )
