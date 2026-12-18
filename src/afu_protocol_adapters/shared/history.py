"""Where a summary may end in a host's history (Messages and Responses).

A summary replaces a leading run of the history with one message. What the
run contains does not matter: it was accepted by the provider before, it is
sent unchanged to be summarized, and it is removed as a whole. Only the cut
matters: it falls before a real user message, and nothing kept after it may
answer a tool call made before it (the provider would reject an output whose
call is gone). This is how Codex's own compaction treats history too.
"""

# Every Responses item that makes a call answered by a later item with its
# call_id (a cut must never keep the answer without the call).
TOOL_CALLS = ("function_call", "custom_tool_call", "local_shell_call", "tool_search_call", "multi_agent_call")
TOOL_OUTPUTS = ("function_call_output", "custom_tool_call_output", "tool_search_output", "multi_agent_call_output")
# Codex's own compaction leaves an encrypted, provider-readable summary of the
# earlier conversation. It is already-completed history, so it may sit inside
# the summarized prefix (the provider still reads it for AFU's summary).
OPAQUE_HISTORY = ("compaction", "compaction_summary")
# Codex records setting changes (e.g. reasoning effort) as history items with no
# role. They are instructions, not dialogue: kept verbatim, never summarized.
PINNED_TYPES = ("configuration_update",)


def is_pinned(item) -> bool:
    return isinstance(item, dict) and (
        item.get("role") in ("system", "developer") or item.get("type") in PINNED_TYPES
    )


def _user_cut(item, protocol) -> bool:
    """A user message that opens a turn (a Claude message of only tool results does not)."""
    if not isinstance(item, dict) or item.get("role") != "user":
        return False
    if protocol == "responses":
        return True
    content = item.get("content")
    return not (isinstance(content, list) and content and all(
        isinstance(b, dict) and b.get("type") == "tool_result" for b in content))


def call_ids(item, protocol) -> set:
    """Ids of the tool calls an item makes (any block or item type that carries one)."""
    if not isinstance(item, dict):
        return set()
    if protocol == "messages":
        content = item.get("content")
        if item.get("role") != "assistant" or not isinstance(content, list):
            return set()
        return {b["id"] for b in content if isinstance(b, dict) and isinstance(b.get("id"), str)
                and b.get("type") not in ("text", "thinking", "redacted_thinking")}
    key = item.get("call_id")
    if isinstance(key, str) and key and item.get("type") in TOOL_CALLS:
        return {key}
    return set()


def answered_ids(item, protocol) -> set:
    """Ids of the tool calls an item answers."""
    if not isinstance(item, dict):
        return set()
    if protocol == "messages":
        content = item.get("content")
        if not isinstance(content, list):
            return set()
        return {b["tool_use_id"] for b in content if isinstance(b, dict) and isinstance(b.get("tool_use_id"), str)}
    key = item.get("call_id")
    # Unknown item types that carry a call id are treated as outputs.
    if isinstance(key, str) and key and item.get("type") not in TOOL_CALLS:
        return {key}
    return set()


def safe_cut(items: list, cut: int, protocol: str) -> str | None:
    """None when history can be summarized up to cut, else the reason it cannot."""
    if cut < 2:
        return "too_short"
    if isinstance(items[cut - 1], dict) and items[cut - 1].get("role") == "system":
        # A trailing system directive would move before the summary prompt.
        return "system_at_cut"
    made = set()
    for item in items[:cut]:
        made |= call_ids(item, protocol)
    for item in items[cut:]:
        if answered_ids(item, protocol) & made:
            return "split_tool_pair"
    return None


def boundary(items: list[dict], protocol: str) -> tuple[list[dict], str | None]:
    """The summarizable prefix and, when there is none, why (for diagnostics).

    The cut is the latest user message that opens a turn, so the current turn
    stays verbatim; an earlier user message is used when the latest would
    separate a tool output from its call.
    """
    cuts = [i for i, m in enumerate(items) if _user_cut(m, protocol)]
    if not cuts:
        return [], "no_user_cut"
    reason = None
    for cut in reversed(cuts):
        found = safe_cut(items, cut, protocol)
        if found is None:
            return items[:cut], None
        # Report why the latest cut failed, not that the earliest was too short.
        reason = reason or found
        if found == "too_short":
            break
    return [], reason


def safe_prefix(items: list[dict], protocol: str) -> list[dict]:
    """Never summarize the current user turn or split a call/result pair."""
    return boundary(items, protocol)[0]


def completed(prefix: list[dict], protocol: str) -> bool:
    """Every call in prefix is answered inside it (used for steps within a turn)."""
    made, answered = set(), set()
    for item in prefix:
        made |= call_ids(item, protocol)
        answered |= answered_ids(item, protocol)
    return made <= answered
