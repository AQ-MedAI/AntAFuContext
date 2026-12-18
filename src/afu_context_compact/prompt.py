"""Shared query-independent rolling Compact prompt for model integrations."""

from __future__ import annotations

import json
from collections import defaultdict

from afu_context_core import ContextItem
from afu_context_compact.compression_prompt import COMPRESSION_PROMPT

from afu_context_compact.compression import CompressionInput


def build_compact_prompt(request: CompressionInput) -> str:
    """Build one replacement Artifact from the prior Artifact and new source.

    Neither the current query, arbitrary host metadata, nor a fixed target
    length enters the prompt.
    """

    historical_queries = [
        item
        for item in request.items
        if item.metadata.get("compact_retained_historical_query") is True
    ]
    new_items = [
        item
        for item in request.items
        if item.metadata.get("compact_retained_historical_query") is not True
    ]
    query_text = _render_sessions(historical_queries)
    source_text = _render_sessions(new_items)
    previous = "\n\n".join(
        artifact.content.strip()
        for artifact in request.previous_artifacts
        if artifact.content.strip()
    )
    query_section = query_text or "(none; this is the first Compact generation)"
    previous_section = previous or "(none; this is the first Compact round)"
    source_section = source_text or "(none; consolidate the previous Artifact)"
    return f"""{COMPRESSION_PROMPT}
Source scope: historical queries, the previous summary and new source below are
all evidence for one replacement summary. Historical queries remain separately
available to the host; do not copy them all verbatim into the summary.

<historical_user_queries>
{query_section}
</historical_user_queries>

<previous_compact_artifact>
{previous_section}
</previous_compact_artifact>

<new_source_sessions>
{source_section}
</new_source_sessions>
"""


def build_prefix_compact_prompt(request: CompressionInput) -> str:
    """Append previous state without reserializing the cache-sensitive host prefix."""
    previous = "\n\n".join(a.content.strip() for a in request.previous_artifacts if a.content.strip())
    if not previous:
        return COMPRESSION_PROMPT
    return COMPRESSION_PROMPT + "\nPrevious summary to carry forward with the selected source messages:\n<previous_compact_artifact>\n" + previous + "\n</previous_compact_artifact>\n"


def _render_sessions(items: list[ContextItem]) -> str:
    sessions: dict[tuple[str, str], list[str]] = defaultdict(list)
    for item in items:
        content = (
            item.content
            if isinstance(item.content, str)
            else json.dumps(item.content, ensure_ascii=False, sort_keys=True)
        )
        session_id = str(item.metadata.get("session_id", item.atomic_group or item.id))
        session_date = str(item.metadata.get("session_date", "unknown-date"))
        role = str(item.metadata.get("role", item.kind)).upper()
        body = content.split("\n", 1)[1] if content.startswith("[session_id=") else content
        sessions[(session_date, session_id)].append(f"{role}: {body.strip()}")

    return "\n\n".join(
        f"### {date} | {session_id}\n" + "\n".join(messages)
        for (date, session_id), messages in sessions.items()
    )
