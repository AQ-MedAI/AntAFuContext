"""V1 uniform Compact strategies and supported extension contracts."""

from afu_context_compact.checkpoint import (
    build_checkpoint_prompt,
    build_checkpoint_repair_prompt,
    parse_checkpoint_response,
)
from afu_context_compact.compression import (
    DEFAULT_COMPACTION_TRIGGER_TOKENS,
    CallableCompressor,
    CheckpointEntry,
    CompressionInput,
    CompressionOutput,
    ContextCheckpoint,
    ExtractiveSummaryCompressor,
    HeuristicTokenEstimator,
    IncrementalSummaryStrategy,
    SummaryCompressor,
    TokenEstimator,
)
from afu_context_compact.prompt import build_compact_prompt
from afu_context_compact.strategies import (
    DEFAULT_TOOL_RESULT_MAX_CHARS,
    DeduplicateStrategy,
    ReversibleToolResultStrategy,
    ToolResultPlaceholderStrategy,
    TruncateToolResultsStrategy,
)
from afu_context_compact.tokenizer import QwenTokenEstimator

__all__ = [
    "DEFAULT_COMPACTION_TRIGGER_TOKENS",
    "DEFAULT_TOOL_RESULT_MAX_CHARS",
    "CallableCompressor",
    "CheckpointEntry",
    "CompressionInput",
    "CompressionOutput",
    "ContextCheckpoint",
    "DeduplicateStrategy",
    "ExtractiveSummaryCompressor",
    "HeuristicTokenEstimator",
    "IncrementalSummaryStrategy",
    "QwenTokenEstimator",
    "ReversibleToolResultStrategy",
    "SummaryCompressor",
    "TokenEstimator",
    "ToolResultPlaceholderStrategy",
    "TruncateToolResultsStrategy",
    "build_checkpoint_prompt",
    "build_checkpoint_repair_prompt",
    "build_compact_prompt",
    "parse_checkpoint_response",
]
