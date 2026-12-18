"""Registration of the official afu_context Compact strategy bundle."""

from afu_context_compact.timeouts import SUMMARY_TIMEOUT_SECONDS
from afu_context_compact import (
    DEFAULT_TOOL_RESULT_MAX_CHARS,
    DeduplicateStrategy,
    IncrementalSummaryStrategy,
    ReversibleToolResultStrategy,
    SummaryCompressor,
    TokenEstimator,
    ToolResultPlaceholderStrategy,
    TruncateToolResultsStrategy,
)
from afu_context_core import ContextStore, StrategyRegistry


def build_default_registry(
    *,
    compressor: SummaryCompressor | None = None,
    estimator: TokenEstimator | None = None,
    context_store: ContextStore | None = None,
    trigger_tokens: int | None = 20_000,
    retain_recent_tokens: int = 0,
    max_rounds: int = 3,
    compression_time_seconds: float = SUMMARY_TIMEOUT_SECONDS,
    tool_result_max_chars: int | None = DEFAULT_TOOL_RESULT_MAX_CHARS,
    truncate_tool_result_max_chars: int | None = None,
    unload_tool_names: set[str] | None = None,
) -> StrategyRegistry:
    """Build the batteries-included registry without owning model or source clients."""

    registry = StrategyRegistry()
    registry.register(DeduplicateStrategy())
    registry.register(
        IncrementalSummaryStrategy(
            compressor=compressor,
            context_store=context_store,
            estimator=estimator,
            trigger_tokens=trigger_tokens,
            retain_recent_tokens=retain_recent_tokens,
            max_rounds=max_rounds,
            compression_time_seconds=compression_time_seconds,
        )
    )
    registry.register(
        ReversibleToolResultStrategy(
            context_store=context_store,
            max_chars=tool_result_max_chars,
        )
    )
    registry.register(ToolResultPlaceholderStrategy(tool_names=unload_tool_names))
    registry.register(TruncateToolResultsStrategy(max_chars=truncate_tool_result_max_chars))
    return registry
