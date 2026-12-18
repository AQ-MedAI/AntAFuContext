"""Public AFU continuation prompt and strict summary-envelope parser.

The legacy constant name is retained for adapter compatibility. This prompt is
maintained here and does not depend on private host prompts or source maps.
"""
from __future__ import annotations
import re
from afu_context_compact.compression import CompressionInput

from afu_context_compact.compression_prompt import COMPRESSION_PROMPT

# Compatibility alias; this is AFU's public policy, not a private host prompt.
CC_NATIVE_COMPACT_PROMPT = COMPRESSION_PROMPT


def build_cc_compact_prompt(request: CompressionInput) -> str:
    """Compatibility wrapper around the shared source packaging."""
    from afu_context_compact.prompt import build_compact_prompt
    return build_compact_prompt(request)


def format_cc_compact_summary(response: str) -> str:
    """Match CC's formatCompactSummary; never persist the drafting block."""
    # complete Markdown code spans quote data, not control tags. Mask
    # them only for structural checks; retain their exact text in the summary.
    # An unclosed span remains unmasked and cannot hide a truncated envelope.
    markers = re.sub(
        r"(?<!`)(`+)(?!`)[\s\S]*?(?<!`)\1(?!`)",
        lambda match: " " * len(match[0]),
        response,
    )
    # The envelope surrounds arbitrary prose, which may mention a tag without
    # Markdown quoting (e.g. "produce an <analysis> block"). Require the real
    # outer close at EOF before interpreting those inline mentions as data.
    envelope = re.fullmatch(
        r"\s*(?:<analysis>[\s\S]*?</analysis>\s*)?<summary>([\s\S]*?)</summary>\s*",
        markers,
    )
    if envelope:
        # nested/unclosed structural blocks on their own line still
        # fail closed; quoted examples have already been masked above.
        inner = envelope[1]
        if (
            re.search(r"(?m)^\s*</?(?:analysis|summary)>|</analysis>", inner)
            or inner.count("<summary>") != inner.count("</summary>")
        ):
            raise ValueError("CC compression returned an incomplete summary")
        content = response[envelope.start(1) : envelope.end(1)].strip()
        if not content:
            raise ValueError("CC compression returned no summary")
        return re.sub(r"\n\n+", "\n\n", "Summary:\n" + content).strip()
    analysis = re.search(r"<analysis>[\s\S]*?</analysis>", markers)
    summary = response
    if analysis:
        summary = summary[: analysis.start()] + summary[analysis.end() :]
        markers = markers[: analysis.start()] + markers[analysis.end() :]
    # An unfinished analysis block cannot become model-visible history.
    unfinished = markers.find("<analysis>")
    if unfinished >= 0:
        summary, markers = summary[:unfinished], markers[:unfinished]
    # A tagged but unfinished response is not a usable replacement for history.
    # Plain text remains supported for providers that omit the wrapper entirely.
    if markers.count("<summary>") != markers.count("</summary>"):
        raise ValueError("CC compression returned an incomplete summary")
    match = re.search(r"<summary>([\s\S]*?)</summary>", markers)
    if match:
        content = summary[match.start(1) : match.end(1)].strip()
        if not content:
            raise ValueError("CC compression returned no summary")
        summary = summary[: match.start()] + "Summary:\n" + content + summary[match.end() :]
    summary = re.sub(r"\n\n+", "\n\n", summary).strip()
    if not summary:
        raise ValueError("CC compression returned no summary")
    return summary
