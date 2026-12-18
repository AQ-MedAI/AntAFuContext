"""Compatibility entry point for the shared continuation prompt."""
from afu_context_compact.compression import CompressionInput
from afu_context_compact.prompt import build_compact_prompt


def build_coding_compact_prompt(request: CompressionInput) -> str:
    return build_compact_prompt(request)
