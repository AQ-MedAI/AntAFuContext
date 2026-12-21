"""Session-local Anthropic/Responses gateway; no global proxy or client config changes.

AFU prepares summaries off the request path and applies only exact, tool-paired
prefixes. Original response bytes are streamed unchanged. Failed or unknown
protocols never manufacture successful compression receipts.
"""

from __future__ import annotations
from afu_protocol_adapters.claude.budget import default_trigger_ratio
from afu_context_compact.timeouts import SUMMARY_TIMEOUT_SECONDS

import asyncio
import contextvars
import hashlib
import ipaddress
import json
import os
import re
import secrets
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from aiohttp import ClientError, ClientSession, ClientTimeout, ClientWSTimeout, TCPConnector, TraceConfig, web
from multidict import CIMultiDict

from afu_context_compact.cc_prompt import (
    CC_NATIVE_COMPACT_PROMPT as PROMPT,
)
from afu_context_compact.cc_prompt import (
    format_cc_compact_summary,
)
from afu_protocol_adapters.providers.tls import client_ssl_context
from afu_protocol_adapters.shared.history import TOOL_CALLS, TOOL_OUTPUTS, PINNED_TYPES, is_pinned

LIMIT = 32 * 1024 * 1024
# One WebSocket frame carries a whole turn (up to a full history after a summary).
WS_MESSAGE_LIMIT = 64 * 1024 * 1024
# Ready summaries held in memory per gateway. One entry is the summary plus
# the instructions kept verbatim (about 0.15 MB for a long Codex conversation).
ARTIFACT_LIMIT = 1024
ARTIFACT_BYTES = 128 * 1024 * 1024
# A segment of a conversation is replaced by a newer one when the host compacts
# its own history: the old beginning is never sent again. Its summary is
# dropped once another segment of the same conversation is in use and the old
# one has been idle this long. Sub-agents run in parallel and stay active.
STALE_SEGMENT_SECONDS = 12 * 60 * 60
HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
}


# Host conversation identifiers. Codex sends "session-id" (hyphen) since 0.15x
# and "session_id" in older releases; Claude Code sends its own header.
SESSION_HEADERS = ("x-claude-code-session-id", "session-id", "session_id", "x-session-id")
# Codex sends the thread a request belongs to. The main thread's id equals the
# session id; a thread derived from it (sub-agent, side task) has its own.
THREAD_HEADERS = ("thread-id", "thread_id")


def derived_thread(headers, session_id: str) -> str:
    """The id of a thread derived from the conversation, or "" for its main thread."""
    thread = next((headers.get(k) for k in THREAD_HEADERS if headers.get(k)), "")
    return thread if thread and session_id and thread != session_id else ""


def request_owner(headers, protocol) -> dict:
    """Host evidence shared by requests with and without reconstructable history."""
    session = next((headers.get(k) for k in SESSION_HEADERS if headers.get(k)), "")
    fields = {"host_session": session_tag(session)} if session else {}
    if protocol == "messages":
        if headers.get("x-claude-code-agent-id"):
            fields["phase"] = "derived_thread"
        return fields
    if session:
        thread = next((headers.get(k) for k in THREAD_HEADERS if headers.get(k)), "")
        fields["thread_header"] = "absent" if not thread else "same" if thread == session else "different"
    if headers.get("x-openai-subagent"):
        fields["subagent"] = _tag(headers["x-openai-subagent"])
    if fields.get("thread_header") == "different" or "subagent" in fields:
        fields["phase"] = "derived_thread"
    return fields


# Header name prefixes hosts use for their own request metadata.
HOST_HEADER_PREFIXES = ("x-codex-", "x-openai-", "openai-", "chatgpt-", "x-claude-", "anthropic-", "x-stainless-")


def _tag(value) -> str:
    return re.sub(r"[^A-Za-z0-9_.:+-]", "_", str(value))[:100]


def request_shape(body, headers, session_id: str) -> dict:
    """What tells one kind of host request from another, without content.

    Hosts send side requests (background tasks of a desktop app, sub-agents)
    with the conversation's session id. These fields show how such a request
    differs from the main line: header relations, header names, the host's
    own labels and a digest of the instructions. Never values that identify
    the user or carry content (authorization, ids, bodies).
    """
    relation = lambda v: "absent" if not v else "same" if v == session_id else "different"
    thread = next((headers.get(k) for k in THREAD_HEADERS if headers.get(k)), "")
    names = sorted({k.lower() for k in headers.keys() if k.lower().startswith(HOST_HEADER_PREFIXES)})
    instructions = body.get("instructions") if isinstance(body.get("instructions"), str) else json.dumps(
        body.get("system"), sort_keys=True, ensure_ascii=False) if body.get("system") is not None else ""
    field = body.get("input") if isinstance(body.get("input"), list) else body.get("messages")
    shape = {
        "thread_header": relation(thread),
        "cache_key": relation(body.get("prompt_cache_key")),
        "originator": _tag(headers.get("originator", "")) or "absent",
        "user_agent": _tag(headers.get("user-agent", "").split(" ")[0]) or "absent",
        "subagent": _tag(headers.get("x-openai-subagent", "")) or "absent",
        "host_headers": _tag("+".join(n for n in names)) or "absent",
        "instructions_digest": hashlib.sha256(instructions.encode()).hexdigest()[:12] if instructions else "absent",
        "instructions_chars": len(instructions),
        "tool_count": len(body["tools"]) if isinstance(body.get("tools"), list) else 0,
        "input_items": len(field) if isinstance(field, list) else 0,
    }
    return shape


# Fields that are large on the wire but not counted as visible prompt text
# (encrypted reasoning/compaction blobs, inline images, signatures).
_OPAQUE_FIELDS = {"encrypted_content", "image_url", "data", "signature", "source"}


def visible_tokens_estimate(body: dict) -> int:
    """About four characters per token over text the model actually reads."""
    total = 0
    stack = [body]
    while stack:
        value = stack.pop()
        if isinstance(value, dict):
            for key, child in value.items():
                if key in _OPAQUE_FIELDS:
                    continue
                if isinstance(child, str):
                    total += len(child)
                else:
                    stack.append(child)
        elif isinstance(value, list):
            stack.extend(value)
        elif isinstance(value, str):
            total += len(value)
    return total // 4


def session_tag(host_session_id: str) -> str:
    """Opaque tag that lets `afu status --session ID` find the host's session."""
    return hashlib.sha256(host_session_id.encode()).hexdigest()[:16]


def digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode()
    ).hexdigest()


def prefix_digest(items, protocol):
    # Anthropic moves cache breakpoints as history grows. They do not change
    # conversation meaning; strip only these protocol-defined annotations.
    if protocol != "messages":
        return digest([responses_identity(item) for item in items])
    normalized = []
    for item in items:
        if not isinstance(item, dict):
            normalized.append(item)
            continue
        message = {k: v for k, v in item.items() if k != "cache_control"}
        if isinstance(message.get("content"), list):
            blocks = [
                messages_block_identity(block) for block in message["content"]
                if not (isinstance(block, dict) and block.get("type") in ("thinking", "redacted_thinking"))
            ]
            # Claude Code sends the prompt that opens a turn as one text block
            # (to carry a cache breakpoint) and as a plain string on the turn's
            # later requests. Same message.
            if len(blocks) == 1 and isinstance(blocks[0], dict) and blocks[0].get("type") == "text" \
                    and set(blocks[0]) == {"type", "text"} and isinstance(blocks[0]["text"], str):
                blocks = blocks[0]["text"]
            message["content"] = blocks
        normalized.append(message)
    return digest(normalized)


def messages_block_identity(block):
    """What identifies a Claude content block across Claude Code's own rewrites.

    Claude Code edits history in place during a conversation: it drops signed
    thinking from earlier replies (not read by the model after AFU's rewrite
    either) and clears old tool results to "[Old tool result content
    cleared]". A tool result is identified by the call it answers (the call,
    with its input, is hashed in the assistant message), not by its text.
    """
    if not isinstance(block, dict):
        return block
    if block.get("type") == "tool_result" and isinstance(block.get("tool_use_id"), str):
        return {"type": "tool_result", "tool_use_id": block["tool_use_id"]}
    return {k: v for k, v in block.items() if k != "cache_control"}


# Bookkeeping Codex attaches to history items and writes differently in a
# running session and in one resumed after a restart (a turn id, a completion
# status, token counts, empty annotation lists). The model never reads them;
# a summary of a history is matched on everything else.
RESPONSES_BOOKKEEPING = {"metadata", "status", "internal_chat_message_metadata_passthrough"}
EMPTY_PART_FIELDS = ("annotations", "logprobs")


def responses_identity(item):
    if not isinstance(item, dict):
        return item
    out = {k: v for k, v in item.items() if k not in RESPONSES_BOOKKEEPING}
    content = out.get("content")
    if isinstance(content, list):
        out["content"] = [
            {k: v for k, v in part.items() if not (k in EMPTY_PART_FIELDS and v in ([], None))}
            if isinstance(part, dict) else part
            for part in content
        ]
    return out


def zstd_compress(data: bytes) -> bytes:
    try:
        from compression import zstd
    except ImportError:
        from backports import zstd
    return zstd.compress(data)


def clean_headers(headers, *, response=False):
    blocked = HOP | {
        s.strip().lower() for s in headers.get("connection", "").split(",")
    }
    return CIMultiDict((k, v) for k, v in headers.items() if k.lower() not in blocked)


def checked_upstream(value: str) -> str:
    u = urlsplit(value)
    if (
        u.scheme not in ("http", "https")
        or not u.hostname
        or u.username
        or u.password
        or u.query
        or u.fragment
    ):
        raise ValueError(
            "upstream must be an http(s) base URL without credentials or query"
        )
    if u.scheme == "http" and u.hostname not in ("localhost", "127.0.0.1", "::1"):
        raise ValueError("unencrypted upstream is allowed only on loopback")
    return value.rstrip("/")


BUDGET = re.compile(r"<total_tokens>\s*\d+ tokens left\s*</total_tokens>")
# Codex developer messages that replace an earlier message of the same kind
# (the newer one says so, or the kind only ever holds the current state). The
# summary keeps the latest of each; an older one is no longer in force.
SUPERSEDING_TAGS = {
    "model_instructions", "model_switch", "multi_agent_role", "multi_agent_mode", "collaboration_mode",
    "codex_apps_client_time_context", "codex_apps_open_page_instructions", "codex_apps_selected_page_instructions_0000",
    "app-context", "apps_instructions", "heartbeat_instructions", "permissions instructions",
}
TAG = re.compile(r"\s*<([A-Za-z_][\w -]*?)>")
# Short user messages kept verbatim after a summary, as Codex's own compaction
# keeps them: the user's words, not a paraphrase. Long pastes (files, logs)
# stay summarized.
KEEP_USER_MESSAGES = 20
KEEP_USER_CHARS = 2000


def _text(item) -> str:
    content = item.get("content") if isinstance(item, dict) else None
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(b.get("text", "") for b in content if isinstance(b, dict) and isinstance(b.get("text"), str))
    return ""


CLAUDE_CONTINUATION = "This session is being continued from a previous conversation"
CODEX_COMPACTION_TYPES = ("compaction", "compaction_summary")


def host_compaction_mark(items, protocol) -> str:
    """An identifier of the host's own compaction this history starts from, or "".

    Codex keeps the item its compaction produced in every later request; Claude
    Code opens the compacted conversation with a fixed continuation message.
    """
    if protocol == "responses":
        for item in reversed(items):
            if isinstance(item, dict) and item.get("type") in CODEX_COMPACTION_TYPES:
                return item.get("id") or digest(item.get("encrypted_content") or item.get("summary") or item)
        return ""
    for item in items[:2]:
        if isinstance(item, dict) and item.get("role") == "user":
            text = _text(item)
            if CLAUDE_CONTINUATION in text:
                return digest(text)
    return ""


def directive_key(item):
    """Which earlier directive this one replaces (None: it replaces nothing)."""
    text = _text(item)
    if BUDGET.fullmatch(text.strip()):
        return ("budget",)
    if item.get("type") in PINNED_TYPES:
        return (item["type"],)
    m = TAG.match(text)
    if m and m.group(1) in SUPERSEDING_TAGS:
        if m.group(1) == "model_instructions":
            # Two kinds share this tag: full base instructions ("replace the
            # previous base instructions") and a one-line current-model note.
            # Each replaces only its own kind.
            body = text[m.end():]
            kind = ("base" if "replace the previous base instructions" in body else
                    "current_model" if body.strip().startswith("The current model is") else None)
            return ("tag", m.group(1), kind) if kind else None
        return ("tag", m.group(1))
    return None


def _user_words(item, protocol) -> bool:
    """A user message the user typed (not a host-injected block or a tool result)."""
    if not isinstance(item, dict) or item.get("role") != "user":
        return False
    content = item.get("content")
    if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") not in ("text", "input_text")
                                         for b in content):
        return False
    text = _text(item).strip()
    return bool(text) and len(text) <= KEEP_USER_CHARS and not text.startswith("<")


def compact_replacement(prefix: list[dict], summary: str, protocol: str = "messages", *, user_words=True) -> list[dict]:
    """Replace dialogue with one summary while keeping the instructions in force.

    Hosts insert system/developer directives into history (Claude Code adds an
    environment block and a token budget after user turns). The summary takes
    the first dialogue position; each distinct directive is kept once, at its
    latest version and in its original relative order. A Codex directive that
    replaces an earlier one of its kind (new base instructions, a new
    multi-agent role) keeps only the latest. The dialogue between directives
    is summarized. Anthropic only accepts a mid-history system message after a
    user message or before an assistant one, so a directive is followed by a
    short assistant acknowledgement instead of the original (summarized)
    reply, and consecutive directives are separated the same way.

    For Codex the user's own short messages are also kept verbatim after the
    summary, like Codex's own compaction does: the summary tells what happened,
    the user's words stay exact.
    """
    pinned = []
    seen = {}
    for item in prefix:
        if is_pinned(item):
            # Exact repeats collapse to one; a running budget line, a Codex
            # setting change and a superseding directive keep only their
            # latest value. Other distinct instructions are never merged.
            key = (directive_key(item) if protocol == "responses" or BUDGET.fullmatch(_text(item).strip()) else None) or (
                (item["type"],) if item.get("type") in PINNED_TYPES else
                (item.get("role"), json.dumps(item.get("content"), sort_keys=True, ensure_ascii=False)))
            if key in seen:
                pinned[seen[key]] = None
            seen[key] = len(pinned)
            pinned.append(item)
    pinned = [item for item in pinned if item is not None]
    result = [{"role": "user", "content": "[AFU compact summary]\n" + summary}]
    for index, item in enumerate(pinned):
        result.append(item)
        if protocol == "messages":
            result.append({"role": "assistant", "content": [{"type": "text", "text": "Noted."}]})
            if index < len(pinned) - 1:
                result.append({"role": "user", "content": [{"type": "text", "text": "Continue."}]})
    if protocol == "messages":
        # A summary that reaches into the current turn: the task that opened
        # it is repeated, and the kept steps (assistant first) follow a user
        # message.
        question = _open_turn_message(prefix)
        if question is not None:
            result.append(question)
    if protocol == "responses" and user_words:
        words = [item for item in prefix if _user_words(item, protocol)][-KEEP_USER_MESSAGES:]
        if words:
            result.append({"role": "user", "content": [{"type": "input_text", "text":
                "[AFU] The user's earlier messages, verbatim (the summary above covers what was done):\n"
                + "\n".join("- " + _text(item).strip().replace("\n", " ") for item in words)}]})
        # A summary that reaches into the current turn ends with that turn's
        # own steps: the question that opened it is repeated as it was.
        question = _open_turn_question(prefix)
        if question is not None:
            result.append(question)
    return result


def _open_turn_message(prefix):
    """The Messages user message that opened a turn still running at the end of prefix, or None."""
    if not prefix or not _only_tool_results(prefix[-1]):
        return None
    start = _turn_start(prefix)
    return prefix[start] if start is not None and not _only_tool_results(prefix[start]) else None


def _only_tool_results(item) -> bool:
    content = item.get("content") if isinstance(item, dict) and item.get("role") == "user" else None
    return isinstance(content, list) and bool(content) and all(
        isinstance(b, dict) and b.get("type") == "tool_result" for b in content)


def _open_turn_question(prefix):
    """The user message that opened a turn still running at the end of prefix, or None.

    A turn is still running when the prefix ends inside its tool steps (as
    turn_prefix cuts it): its last item is a tool call, output or reasoning,
    not an assistant reply.
    """
    if not prefix or not isinstance(prefix[-1], dict):
        return None
    last = prefix[-1]
    if last.get("role") == "assistant" or last.get("type") not in (*TOOL_CALLS, *TOOL_OUTPUTS, "reasoning"):
        return None

    def running(index):
        after = prefix[index + 1:]
        reply = any(isinstance(i, dict) and i.get("role") == "assistant" and i.get("type", "message") == "message"
                    and i.get("phase") == "final_answer" for i in after)
        tools = any(isinstance(i, dict) and i.get("type") in TOOL_CALLS for i in after)
        return tools and not reply and bool(after)

    for index in range(len(prefix) - 1, -1, -1):
        item = prefix[index]
        if isinstance(item, dict) and item.get("role") == "user" and item.get("type", "message") == "message":
            return item if running(index) else None
    # A Codex sub-agent's turn opens with the task its parent sent
    # (agent_message), not a user message.
    if isinstance(prefix[0], dict) and prefix[0].get("type") in TASK_OPENERS and running(0):
        return prefix[0]
    return None


def _turn_start(items: list) -> int:
    """Index of the user message that opened the current turn.

    Tool results are user messages too; the turn starts at the last user
    message that is not only tool results.
    """
    for index in range(len(items) - 1, -1, -1):
        item = items[index]
        if not isinstance(item, dict) or item.get("role") != "user":
            continue
        content = item.get("content")
        if isinstance(content, list) and content and all(
            isinstance(b, dict) and b.get("type") == "tool_result" for b in content
        ):
            continue
        return index
    return 0


def without_thinking(items: list) -> list:
    """Drop signed thinking from completed turns only.

    Anthropic requires the current tool loop to keep its thinking blocks, and
    those were signed after the rewrite, so they remain valid.
    """
    keep_from = _turn_start(items)
    result = []
    for position, item in enumerate(items):
        if position >= keep_from:
            result.append(item)
            continue
        content = item.get("content") if isinstance(item, dict) else None
        if isinstance(item, dict) and item.get("role") == "assistant" and isinstance(content, list):
            kept = [b for b in content if not (isinstance(b, dict) and b.get("type") in ("thinking", "redacted_thinking"))]
            if len(kept) != len(content):
                item = {**item, "content": kept or [{"type": "text", "text": "(continued)"}]}
        result.append(item)
    return result


def safe_prefix(items: list[dict], protocol: str) -> list[dict]:
    # Keep this public gateway helper compatible with existing callers.
    from afu_protocol_adapters.claude.history import safe_prefix as messages_prefix
    from afu_protocol_adapters.codex.history import safe_prefix as responses_prefix
    return (messages_prefix if protocol == "messages" else responses_prefix)(items)


def codex_user_group_start(items, cut):
    """Keep an unanswered prompt with follow-up instructions Codex replays beside it."""
    if cut >= len(items) or not isinstance(items[cut], dict) or items[cut].get("role") != "user":
        return cut
    start = cut
    for index in range(cut - 1, -1, -1):
        item = items[index]
        if is_pinned(item):
            continue
        if not isinstance(item, dict) or item.get("role") != "user":
            break
        start = index
    return start


# Inside the current turn, the latest steps (a tool call with its outputs, a
# reasoning or reply item) are kept verbatim; only earlier ones are summarized.
# Kept: at least KEEP_TURN_MIN_STEPS steps, then more until KEEP_TURN_STEPS
# steps or KEEP_TURN_TOKENS tokens (one Codex exec call can return dozens of
# large outputs, so a step count alone could keep most of the turn).
KEEP_TURN_STEPS = 6
# Items that open a Codex turn besides a user message: a sub-agent's task from
# its parent thread.
TASK_OPENERS = ("agent_message",)
KEEP_TURN_MIN_STEPS = 2
KEEP_TURN_TOKENS = 20_000
# The current turn is summarized into only when it is at least this share of
# the history (the case where summarizing before the turn barely helps).
TURN_SHARE = 0.5


def turn_prefix(items: list[dict], before_turn: list[dict], protocol: str = "responses", sent: int | None = None) -> list[dict]:
    """A summarizable prefix that reaches into the current turn, or [].

    Codex's own compaction summarizes a turn in progress (all of it); AFU is
    more careful: the user's question that opened the turn and its latest
    steps stay verbatim (see KEEP_TURN_*), and the cut is placed only right
    after a completed step (every call before it has its outputs, none after
    it answers a call before it). The question is repeated after the summary
    in compact_replacement, so the model still sees it. A Claude Code
    sub-agent is one such turn: its task, then only tool steps.

    ``sent`` is the size of what actually goes to the model when a summary
    already replaces the start of ``items`` (the host sends the original
    history; AFU swaps the covered part itself). The turn's share is judged
    against that, not against history the model no longer sees.
    """
    from afu_protocol_adapters.shared.history import completed, safe_cut
    start = len(before_turn)
    if start >= len(items) or not isinstance(items[start], dict):
        return []
    if items[start].get("role") != "user" and items[start].get("type") not in TASK_OPENERS:
        if before_turn:
            return []
        # No message opened this history (a resumed tool loop): it is one
        # turn made only of steps.
        start = -1
    turn = items[start + 1:]
    # Text the model reads (encrypted reasoning is large in bytes, not tokens).
    size = lambda xs: visible_tokens_estimate({"input": xs})
    total = sent if sent is not None else size(items)
    if len(turn) <= KEEP_TURN_MIN_STEPS or size(turn) < TURN_SHARE * total:
        return []
    # Step boundaries: before a call, a reasoning item or an assistant message
    # (Messages: before an assistant message, so the cut ends on tool results).
    boundaries = [k for k in range(1, len(turn)) if isinstance(turn[k], dict) and (
        turn[k].get("role") == "assistant" if protocol == "messages" else
        turn[k].get("type") in (*TOOL_CALLS, "reasoning") or
        (turn[k].get("type", "message") == "message" and turn[k].get("role") == "assistant"))]
    if len(boundaries) <= KEEP_TURN_MIN_STEPS:
        return []
    # The latest cut that keeps enough of the turn verbatim.
    latest = None
    for position in range(len(boundaries) - KEEP_TURN_MIN_STEPS, -1, -1):
        kept_steps = len(boundaries) - position
        if kept_steps >= KEEP_TURN_STEPS or size(turn[boundaries[position]:]) >= KEEP_TURN_TOKENS:
            latest = position
            break
    if latest is None:
        return []
    for cut in reversed(boundaries[:latest + 1]):
        head = turn[:cut]
        # A call still running (no output yet) stays with its future output;
        # no kept item may answer a call before the cut.
        if not completed(head, protocol) or safe_cut(items, start + 1 + cut, protocol):
            continue
        if any(isinstance(i, dict) and i.get("role") in ("system", "developer") for i in head[-1:]):
            continue
        return items[:start + 1 + cut]
    return []


class Observation:
    """Bounded SSE/JSON observation; transport data is never rewritten."""

    def __init__(self, protocol: str, sse: bool):
        self.protocol, self.sse = protocol, sse
        self.buffer = bytearray()
        self.result = None
        self.usage: dict = {}
        self.failed = False
        self.completed = False
        self.final_turn = False
        self.started = False
        self.stopped = False
        self.output_items: dict[int, dict] = {}
        self.output_started: set[int] = set()
        self.output_bytes = 0
        self.error = ""
        self.error_event = None
        # A Responses reply cut short (response.incomplete): the provider
        # processed the input and stored the reply; the host builds on it.
        self.incomplete = False
        # Hash only when emitted. A host can correlate its own reply/transcript.
        self.reply_id = ""

    def error_text(self) -> str:
        return (self.error or bytes(self.buffer[:4096]).decode("utf-8", "replace")).lower()

    def rejected_request(self) -> bool:
        """Whether the provider refused the request itself (not a reply cut short).

        Only the error's own type, code and message are read: every Responses
        object carries a previous_response_id field, so searching the whole
        event matched any failed or incomplete reply.
        """
        event = self.error_event
        if event is None:
            text = self.error_text()
        elif event.get("type") == "response.incomplete":
            return False
        else:
            error = event.get("error")
            if error is None and isinstance(event.get("response"), dict):
                error = event["response"].get("error")
            if isinstance(error, dict):
                text = " ".join(str(error.get(k) or "") for k in ("type", "code", "message"))
            else:
                text = str(error or "")
            text = text.lower()
        return any(marker in text for marker in ("invalid_request", "bad request", "previous_response_not_found"))

    def event(self, data: dict):
        kind = data.get("type")
        if kind in ("error", "response.failed", "response.incomplete"):
            self.failed = True
            self.error = json.dumps(data, ensure_ascii=False)[:4096]
            self.error_event = data
            if kind == "response.incomplete" and self.protocol == "responses":
                self.incomplete = True
                self.result = self.assembled(data.get("response"), cut_short=True)
        if self.protocol == "responses":
            if kind == "response.output_item.interrupted":
                # An interrupted item is not confirmed history, even if the
                # provider closes the response with a completed envelope.
                self.failed = True
            elif kind == "response.output_item.added":
                index = data.get("output_index")
                if (
                    type(index) is not int
                    or index < 0
                    or len(self.output_started) >= 4096
                ):
                    self.failed = True
                    return
                self.output_started.add(index)
            elif kind == "response.output_item.done":
                index, item = data.get("output_index"), data.get("item")
                # retain only completed items within a bounded budget;
                # deltas or conflicting indexes cannot manufacture a summary.
                if (
                    type(index) is not int
                    or index < 0
                    or not isinstance(item, dict)
                    or item.get("status") not in (None, "completed")
                ):
                    self.failed = True
                    return
                if index in self.output_items:
                    self.failed |= self.output_items[index] != item
                    return
                self.output_bytes += len(json.dumps(item, ensure_ascii=False).encode())
                if self.output_bytes > LIMIT or len(self.output_items) >= 4096:
                    self.failed = True
                    self.output_items.clear()
                    return
                self.output_items[index] = item
            elif kind in ("response.completed", "response.done"):
                # Still require response.completed; never promote a
                # truncated stream or a partial text delta to success.
                result = self.assembled(data.get("response"))
                if result is None:
                    self.failed = True
                    return
                self.finish(result)
        elif self.protocol == "messages":
            if kind == "message_start":
                if self.started:
                    self.failed = True  # One message per response; never merge two.
                    return
                self.started = True
                message = data.get("message", {})
                self.usage.update(message.get("usage", {}))
                if isinstance(message.get("id"), str):
                    self.reply_id = message["id"]
                self.message = {**message, "content": []}
                self.blocks: dict[int, dict] = {}
            elif kind == "content_block_start" and self.started:
                index, block = data.get("index"), data.get("content_block")
                if type(index) is int and isinstance(block, dict) and len(self.blocks) < 4096:
                    self.blocks[index] = dict(block)
            elif kind == "content_block_delta" and self.started:
                block, delta = self.blocks.get(data.get("index")), data.get("delta") or {}
                if block is not None and delta.get("type") == "text_delta" and isinstance(delta.get("text"), str):
                    block["text"] = block.get("text", "") + delta["text"]
                    self.output_bytes += len(delta["text"])
                    if self.output_bytes > LIMIT:
                        self.failed = True
            if kind == "message_delta":
                self.usage.update(data.get("usage", {}))
                self.stopped = bool(data.get("delta", {}).get("stop_reason"))
                self.final_turn = data.get("delta", {}).get("stop_reason") == "end_turn"
                if self.started:
                    self.message["stop_reason"] = data.get("delta", {}).get("stop_reason")
            if kind == "message_stop":
                self.completed = self.started and self.stopped
                if self.completed and not self.failed:
                    # Assembled for summary requests only; client bytes are
                    # always streamed through unchanged.
                    self.result = {**self.message, "type": "message",
                                   "content": [self.blocks[i] for i in sorted(self.blocks)],
                                   "usage": dict(self.usage)}

    def assembled(self, result, cut_short=False):
        """The reply with its output items, or None when they are inconsistent.

        Codex may send output only in output_item.done, with an empty final
        output array. A reply cut short (the user sent another message) can
        end with an item started and never finished; the reply is its
        finished items, as Codex keeps it in its own history.
        """
        if not isinstance(result, dict):
            return None
        if result.get("output") in (None, []) and (self.output_items or self.output_started):
            done = sorted(self.output_items)
            # Finished items must be the first ones; only a cut-short reply
            # may leave later items unfinished.
            if done != list(range(len(done))) or (
                    not cut_short and not self.output_started.issubset(self.output_items)):
                return None
            result = {**result, "output": [self.output_items[i] for i in done]}
        return result

    def feed(self, chunk: bytes):
        if self.failed:
            return
        self.buffer.extend(chunk)
        # Some subscription gateways omit the SSE content type. Recognize
        # framing across chunk boundaries without weakening completion checks.
        if not self.sse and self.buffer.lstrip().startswith(
            (b"event:", b"data:", b":")
        ):
            self.sse = True
        if len(self.buffer) > LIMIT:
            self.failed = True
            self.buffer.clear()
            return
        if self.sse:
            # SSE events end at a blank line; supports CRLF and split UTF-8.
            while True:
                split = self.buffer.find(b"\n\n")
                crlf = self.buffer.find(b"\r\n\r\n")
                if crlf >= 0 and (split < 0 or crlf < split):
                    split, sep = crlf, 4
                else:
                    sep = 2
                if split < 0:
                    break
                frame = bytes(self.buffer[:split])
                del self.buffer[: split + sep]
                data = b"\n".join(
                    line[5:].lstrip(b" ")
                    for line in frame.splitlines()
                    if line.startswith(b"data:")
                )
                if not data or data == b"[DONE]":
                    continue
                try:
                    self.event(json.loads(data))
                except (ValueError, TypeError, AttributeError):
                    self.failed = True

    def finish(self, body: dict):
        self.result = body
        self.usage = body["usage"] if isinstance(body.get("usage"), dict) else {}
        if isinstance(body.get("id"), str):
            self.reply_id = body["id"]
        if self.protocol == "responses":
            self.completed = body.get("status") == "completed"
            output = body.get("output", [])
            if not isinstance(output, list) or any(
                    not isinstance(item, dict) or item.get("status") not in (None, "completed") for item in output):
                self.failed = True
                return
            # A reply that calls a tool is not the end of the user's turn.
            self.final_turn = not any(item.get("type") in TOOL_CALLS for item in output)
        else:
            self.completed = body.get("type") == "message" and bool(
                body.get("stop_reason")
            )
            self.final_turn = body.get("stop_reason") == "end_turn"

    def end(self):
        if not self.sse and not self.failed:
            try:
                self.finish(json.loads(self.buffer))
            except (ValueError, TypeError, AttributeError):
                self.failed = True
        return self.completed and not self.failed

    @property
    def tokens(self):
        keys = (
            "input_tokens",
            "output_tokens",
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
        )
        # Responses input_tokens already includes cached input; do not count it twice.
        return sum(
            v for k in keys if isinstance((v := self.usage.get(k)), int) and v >= 0
        )


@dataclass
class Artifact:
    """A ready summary for one history prefix.

    Only what applying it needs is kept: the prefix length and fingerprint to
    recognise the same history, and the replacement items (summary plus the
    instructions kept verbatim). The summarized history itself is not held:
    Codex histories carry megabytes of encrypted reasoning, and keeping them
    filled the cache after two or three long conversations.
    """
    length: int
    replacement: list
    fingerprint: str
    last_used: float = field(default_factory=time.monotonic)
    artifact_id: str = ""
    # Opaque tag of the host conversation (host session id); empty when unknown.
    conversation: str = ""
    # Requests that used it: an applied summary is never replaced by one made
    # from another request line of the same session (see LocalProxy.store).
    applied: int = 0
    # A request of this conversation did not match it (reported once).
    mismatch_reported: bool = False
    durable: bool = False

    @property
    def size(self) -> int:
        return len(json.dumps(self.replacement, ensure_ascii=False).encode())


@dataclass
class Plan:
    """How one model request is sent: possibly with a summary applied."""
    body: dict
    key: str
    host_id: str
    original: list
    leading: list
    artifact: Artifact | None = None
    removed: int = 0
    allow_summary: bool = True


# Upstream timing of the request being forwarded in this task: how long
# opening the connection (proxy + TLS) took, so a slow route can be told
# apart from a slow model. Filled by the session's trace hooks.
UPSTREAM_TIMING = contextvars.ContextVar("afu_upstream_timing", default=None)


def ms_since(start):
    return round((time.monotonic() - start) * 1000)


def upstream_trace():
    trace = TraceConfig()

    async def started(session, context, params):
        timing = UPSTREAM_TIMING.get()
        if timing is not None:
            timing["connect_started"] = time.monotonic()

    async def ended(session, context, params):
        timing = UPSTREAM_TIMING.get()
        if timing is not None and "connect_started" in timing:
            timing["connect_ms"] = ms_since(timing["connect_started"])

    trace.on_connection_create_start.append(started)
    trace.on_connection_create_end.append(ended)
    return trace


def timing_fields(timing, transport):
    """transport, connect_ms (only when a connection was opened) and first_byte_ms/total_ms."""
    fields = {"transport": transport}
    if timing:
        for name in ("connect_ms", "first_byte_ms"):
            if timing.get(name) is not None:
                fields[name] = timing[name]
        if timing.get("start") is not None:
            fields["total_ms"] = ms_since(timing["start"])
    return fields


@dataclass
class SocketTurn:
    """One response.create on a WebSocket, until its final event."""
    request_id: str
    observation: Observation = field(default_factory=lambda: Observation("responses", True))
    full: list | None = None
    body: dict | None = None
    plan: Plan | None = None
    applied: bool = False
    artifact_id: str = ""
    removed: int = 0
    chain: str = ""
    response_id: str = ""
    quiet: bool = False
    started: float = field(default_factory=time.monotonic)
    first_byte_ms: int | None = None


@dataclass
class SocketState:
    """History the server holds for one Codex WebSocket connection."""
    headers: Any
    scope: str
    raw_headers: Any
    pending: list = field(default_factory=list)
    # Latest response id -> full history it continues from.
    histories: dict = field(default_factory=dict)
    # Latest response id -> summary the server already holds ("" when none).
    chains: dict = field(default_factory=dict)
    anchor_started: float = 0
    # Ignore late events after a terminal frame, including interrupted replies.
    finished_ids: deque = field(default_factory=lambda: deque(maxlen=16))
    # Opening this connection upstream; reported with its first turn only.
    connect_ms: int | None = None


SOCKET_FINAL_EVENTS = ("response.completed", "response.failed", "response.incomplete",
                       "response.cancelled", "response.done", "error")


def summary_headers(headers):
    """Handshake headers reused for HTTP requests (summaries, model catalog)."""
    result = CIMultiDict(headers)
    beta = [part.strip() for part in result.get("OpenAI-Beta", "").split(",")
            if part.strip() and not part.strip().startswith("responses_websockets")]
    result.popall("OpenAI-Beta", None)
    if beta:
        result["OpenAI-Beta"] = ",".join(beta)
    result["Accept-Encoding"] = "identity"
    return result


class LocalProxy:
    def __init__(
        self,
        upstream: str,
        protocol: str,
        window: int | None,
        ratio: float | None = None,
        log=None,
        *,
        port=0,
        capability=None,
        enabled=None,
        rewritten_store=None,
        artifact_store=None,
        host_catalog=None,
        host_windows=None,
        host_session_windows=None,
        reroute=None,
        pac_direct_verified=False,
    ):
        if protocol not in ("messages", "responses") or (window is not None and window < 1):
            raise ValueError("invalid proxy configuration")
        self.upstream, self.protocol = checked_upstream(upstream), protocol
        from .model_window import ModelWindows
        self.windows = ModelWindows(host_catalog, host_windows, host_session_windows)
        self.explicit_window, self.explicit_ratio = window, ratio
        self.ratio = (
            ratio if ratio is not None else default_trigger_ratio(window)
        )
        if not 0 < self.ratio < 1:
            raise ValueError("ratio must be between 0 and 1")
        self.threshold = int(window * self.ratio) if window else 0
        self.capability = capability or secrets.token_urlsafe(32)
        self.port = port
        self.enabled = enabled or (lambda: True)
        from .ready_cache import ReadyCache
        self.ready_cache = ReadyCache(artifact_store, self.enabled) if artifact_store is not None else None
        self.cache_route = digest([protocol, self.upstream])
        self.rejected_ids: dict[str, None] = {}
        self.artifacts: dict[str, Artifact] = {}
        # Summaries of other request lines in the same session. Codex sends
        # background requests (memories, titles) with the conversation's
        # session id but a differently shaped history; their summaries are
        # kept here instead of displacing the one the conversation uses.
        self.alternates: dict[str, list[Artifact]] = {}
        self.jobs: dict[str, asyncio.Task] = {}
        self.window_notices: dict[str, float] = {}
        self.skip_notices: dict[tuple, float] = {}
        # Last request shape recorded per conversation segment.
        self.shapes: dict[str, str] = {}
        self.failures: dict[str, tuple[str, float]] = {}
        self.rewritten_turns: dict[str, str] = {}
        self.strip_thinking: dict[str, None] = {}
        # The host's own compactions seen in each session's histories.
        self.host_marks: dict[str, set[str]] = {}
        # Requests seen per derived Codex thread (see consider_summary).
        self.derived_requests: dict[str, int] = {}
        # Sessions whose history was rewritten must keep dropping signed
        # thinking blocks across restarts and upgrade generations.
        self.rewritten_store = rewritten_store
        if rewritten_store is not None:
            try:
                for line in rewritten_store.read_text(encoding="utf-8").split():
                    if len(line) == 64 and all(c in "0123456789abcdef" for c in line):
                        self.strip_thinking[line] = None
            except OSError:
                pass
        self.log = log or (lambda **row: None)
        # Finds and records a working route to the model; returns its kind
        # ("direct", "http", "socks") or None. Run in a thread.
        self.reroute = reroute
        self.route_failures = 0
        self.pac_direct_verified = pac_direct_verified
        self.client = None
        self.runner = None
        self.lifecycle = None
        from .diagnostics import build_info

        self.identity = {**build_info(), "pid": os.getpid()}

    def emit(self, event, **fields):
        # Fixed scalars only; never bodies, headers, URL, raw errors or credentials.
        allowed = {
            "applied",
            "upstream_success",
            "http_status",
            "input_tokens",
            "output_tokens",
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
            "cache_usage_known",
            "removed_tokens_estimate",
            "artifact_id", "request_id", "duration_ms", "compression_wait_ms",
            "threshold",
            "context_window",
            "phase",
            "request_scope",
            "reason",
            "session",
            "host_session",
            "estimated_input_tokens",
            # request_shape (see request_shape()): sanitized labels and counts only.
            "thread_header", "cache_key", "originator", "user_agent", "subagent", "host_headers",
            "instructions_digest", "instructions_chars", "tool_count", "input_items",
            # Upstream timing (see UPSTREAM_TIMING): route speed vs model speed.
            "transport", "connect_ms", "first_byte_ms", "total_ms",
            "compaction_mark",
            "reply",
        }
        try:
            self.log(event=event, **{k: v for k, v in fields.items() if k in allowed})
        except Exception:
            pass

    async def start(self):
        hostname = urlsplit(self.upstream).hostname
        loopback = hostname == "localhost"
        try:
            loopback = loopback or ipaddress.ip_address(hostname).is_loopback
        except ValueError:
            pass
        self.loopback_upstream = loopback
        route = self.current_route()
        if route.kind != "pac":
            self.client = self.session_for(route)
        app = web.Application(client_max_size=LIMIT)
        app.router.add_route("*", "/{tail:.*}", self.handle)
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", self.port)
        await site.start()
        self.url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/{self.capability}"
        self.emit("runtime_started")
        return self

    def current_route(self):
        """The route for the next request.

        Proxy variables (the gateway's own, or a view a host hook recorded)
        are used as before. With none, the operating system's proxy settings
        apply: a host started from the Dock has no proxy variables but still
        reaches the model through the system proxy.
        """
        from .network_route import Route, candidate_routes
        if self.loopback_upstream or os.environ.get("AFU_DIRECT") == "1":
            return Route(None, "direct")
        route = candidate_routes(self.upstream, os.environ, {}, system=self.system_proxy)[0]
        if route.kind == "pac" and route.source == "system" and self.pac_direct_verified:
            return Route(None, "direct")
        return route

    @staticmethod
    def system_proxy_now():
        from .network_route import macos_system_proxy
        return macos_system_proxy()

    def system_proxy(self):
        from .network_route import macos_system_proxy
        now = time.monotonic()
        cached = getattr(self, "_system_proxy", None)
        if cached is None or now - cached[0] > 30:
            cached = (now, macos_system_proxy())
            self._system_proxy = cached
        return cached[1]

    def session_for(self, route):
        from .network_route import connector_for
        # Linux sandbox reproduced stalled pooled connections after alternating
        # normal/summary requests. Fresh connections preserve correctness;
        # provider prefix caching is independent of TCP connection reuse.
        connector, proxy = connector_for(route, client_ssl_context())
        session = ClientSession(
            connector=connector,
            auto_decompress=False,
            # Routing is decided here (environment, recorded view, system
            # settings); aiohttp must not pick a different proxy on its own.
            trust_env=False,
            proxy=proxy,
            trace_configs=[upstream_trace()],
            timeout=ClientTimeout(total=None, connect=30, sock_read=180),
        )
        self.route = route
        return session

    def refresh_route(self):
        """Switch later requests to a changed route; in-flight ones keep theirs."""
        route = self.current_route()
        if route.kind == "pac":
            return False
        if route == getattr(self, "route", None):
            return True
        old = self.client
        self.client = self.session_for(route)
        self.emit("network_route_changed", reason=route.kind)
        if old is not None:
            asyncio.get_event_loop().call_later(600, lambda: asyncio.ensure_future(old.close()))
        return True

    # Failed requests in a row that make the gateway look for another route,
    # and the least time between two such searches.
    REROUTE_AFTER = 3
    REROUTE_COOLDOWN = 300
    # Failures a different route can fix (not 401/429 etc.: those are answers).
    REROUTABLE = {"proxy_unreachable", "proxy_timeout", "proxy_refused", "dns_error", "tls_error",
                  "connect_timeout", "connection_refused", "connection_failed", "transport_error"}

    def route_failed(self, reason, session=""):
        """Count a request that could not reach the model; search for a route after a few.

        The search runs in the background (the host retries the request
        itself). A route found is recorded by the reroute callback, which the
        gateway reads on its next request; nothing of the user's is changed.
        """
        # Only a route that worked and stopped: a gateway that never reached
        # the model has a setup problem for afuctx doctor, not a changed proxy.
        if reason not in self.REROUTABLE or self.reroute is None or not getattr(self, "route_worked", False):
            return
        self.route_failures = getattr(self, "route_failures", 0) + 1
        now = time.monotonic()
        if (self.route_failures < self.REROUTE_AFTER or now < getattr(self, "reroute_after", 0)
                or getattr(self, "rerouting", None) is not None):
            return
        self.reroute_after = now + self.REROUTE_COOLDOWN
        old = getattr(self, "route", None)

        async def search():
            try:
                found = await asyncio.to_thread(self.reroute)
            except Exception:  # noqa: BLE001 - a failed search is reported, never raised
                found = None
            if found:
                self.route_failures = 0
                self.emit("network_reroute", reason=reason, session=session,
                          phase=(old.kind if old else "unknown") + "_to_" + found)
                self.refresh_route()
            else:
                self.emit("network_reroute_failed", reason=reason, session=session)

        self.rerouting = asyncio.ensure_future(search())
        self.rerouting.add_done_callback(lambda _t: setattr(self, "rerouting", None))

    async def close(self):
        for task in self.jobs.values():
            task.cancel()
        await asyncio.gather(*self.jobs.values(), return_exceptions=True)
        if self.runner:
            await self.runner.cleanup()
        if self.client:
            await self.client.close()
        for key, artifact in self.artifacts.items():
            if artifact.artifact_id and not artifact.durable:
                self.emit("summary_discarded", session=key[:16], artifact_id=artifact.artifact_id, reason="service_stopped")
        self.emit("runtime_stopped")

    def key(self, body, headers):
        identity = next(
            (
                headers.get(k)
                for k in SESSION_HEADERS
                if headers.get(k)
            ),
            "",
        )
        parts = [
            identity,
            body.get("model"),
            body.get("instructions"),
            body.get("system"),
            body.get("tools"),
            headers.get("authorization"),
            headers.get("x-api-key"),
        ]
        account = {name: headers.get(name) for name in ("chatgpt-account-id", "openai-organization", "openai-project")
                   if headers.get(name)}
        if account and self.protocol == "responses":
            parts.append(account)
        thread = derived_thread(headers, identity)
        if thread:
            # A thread Codex derives from the conversation (sub-agent, side
            # task) sends the conversation's session id with its own thread
            # id. It is its own segment: its history, summaries and context
            # never mix with the main thread's.
            parts.append({"thread": thread})
        if self.protocol == "messages" and headers.get("x-claude-code-agent-id"):
            # Claude agents keep the parent's conversation id. Even agents with
            # identical prompts and tools have independent histories and summaries.
            parts.append({"claude_agent": headers["x-claude-code-agent-id"]})
        return digest(parts)

    async def handle(self, request: web.Request):
        control = request.path.startswith('/'+self.capability+'/_afu/')
        # A WebSocket stays open between turns; it counts as active only
        # while a response is in flight (see bridge_websocket).
        socket = request.headers.get("upgrade", "").lower() == "websocket"
        lifecycle = self.lifecycle
        if lifecycle and not control:
            lifecycle.active += 0 if socket else 1
            lifecycle.last_activity = time.monotonic()
            lifecycle.refresh_clients()
            if lifecycle.client_state != 'active':
                from .native_install import atomic
                # Refreshed on each such request: retirement waits until the
                # sender has been quiet for lifecycle.UNTRACKED_GRACE_SECONDS.
                atomic(lifecycle.root/'untracked-client','unattributed request; retain gateway\n')
        try:
            return await self._handle(request)
        finally:
            if lifecycle and not control:
                lifecycle.active -= 0 if socket else 1
                lifecycle.last_activity = time.monotonic()

    def note_shape(self, key, body, headers, host_id):
        """Record a segment's request shape when it first appears or changes."""
        shape = request_shape(body, headers, host_id)
        fingerprint = digest(shape)
        if self.shapes.get(key) == fingerprint:
            return
        self.shapes[key] = fingerprint
        if len(self.shapes) > 1024:
            self.shapes.pop(next(iter(self.shapes)))
        self.emit("request_shape", session=key[:16],
                  **({"host_session": session_tag(host_id)} if host_id else {}), **shape)

    def note_bypass(self, reason, body, headers):
        """Record the shape of a model request AFU forwards without planning.

        Once per host session, reason and shape: these requests never get a
        segment, so without this they are visible only as disconnects.
        """
        host_id = next((headers.get(k) for k in SESSION_HEADERS if headers.get(k)), "")
        shape = request_shape(body, headers, host_id)
        key = "bypass:" + digest([host_id, reason, shape])
        if key in self.shapes:
            return
        self.shapes[key] = key
        if len(self.shapes) > 1024:
            self.shapes.pop(next(iter(self.shapes)))
        self.emit("request_shape", phase="bypass", reason=reason,
                  **({"host_session": session_tag(host_id)} if host_id else {}), **shape)

    def notice(self, key, reason, detail=None):
        """A skip reason at most once per conversation segment every 5 minutes.

        Summaries can start on every request of a long tool loop now; the log
        records the reason, not each of hundreds of identical attempts.
        """
        now = time.monotonic()
        if self.skip_notices.get((key, reason), 0) > now:
            return
        self.skip_notices[(key, reason)] = now + 300
        if len(self.skip_notices) > 512:
            self.skip_notices.pop(next(iter(self.skip_notices)))
        self.emit("summary_skipped", session=key[:16], reason=reason, **({"phase": detail} if detail else {}))

    def backing_off(self, key, fingerprint):
        """A failed summary of this exact history is retried after 5 minutes, not per request."""
        record = self.failures.get(key)
        return bool(record and record[0] == fingerprint and record[1] > time.monotonic())

    def may_rewrite(self, key, original, artifact=None):
        """Whether this request may carry the summary.

        Responses (Codex) histories can be replaced at any point; Codex itself
        compacts mid-turn. For Anthropic Messages a summary of earlier turns
        is applied from the first request of a turn and then kept for that
        whole turn (one switch per turn, one cache rebuild). A summary that
        reaches into the current turn (a sub-agent, a long tool loop) is the
        only one that turn can use, so it is applied once ready. Signed
        thinking kept after it is still accepted (checked against the API).
        """
        if self.protocol != "messages":
            return artifact is None or codex_user_group_start(original, artifact.length) == artifact.length
        start = _turn_start(original)
        # The turn is identified without what Claude Code changes between the
        # requests of one turn: cache breakpoints, dropped thinking, cleared
        # tool results (see prefix_digest).
        turn = prefix_digest(original[: start + 1], self.protocol)
        # The first request of a turn: nothing after the user's message but
        # host directives (Claude Code adds a <total_tokens> budget line).
        into_turn = artifact is not None and start is not None and artifact.length > start
        if into_turn or all(isinstance(item, dict) and item.get("role") in ("system", "developer") for item in original[start + 1:]):
            self.rewritten_turns[key] = turn
            if len(self.rewritten_turns) > 1024:
                self.rewritten_turns.pop(next(iter(self.rewritten_turns)))
            return True
        return self.rewritten_turns.get(key) == turn

    def mark_strip_thinking(self, key):
        if key in self.strip_thinking:
            return
        self.strip_thinking[key] = None
        if len(self.strip_thinking) > 4096:
            self.strip_thinking.pop(next(iter(self.strip_thinking)))
        if self.rewritten_store is not None:
            try:
                from .native_install import atomic, lock
                # Generations share the file: merge under a lock, never clobber.
                with lock(self.rewritten_store.parent, self.rewritten_store.name + ".lock"):
                    try:
                        stored = self.rewritten_store.read_text(encoding="utf-8").split()
                    except OSError:
                        stored = []
                    merged = dict.fromkeys(k for k in stored if len(k) == 64)
                    merged.update(self.strip_thinking)
                    keys = list(merged)[-4096:]
                    atomic(self.rewritten_store, "\n".join(keys) + "\n")
            except (OSError, ValueError):
                pass

    async def cache_io(self, method, *args):
        # Cache IO never blocks the event loop. A slow/unavailable disk must
        # not hold up the model request; the next request retries the lookup.
        try:
            work = asyncio.to_thread(getattr(self.ready_cache, method), *args)
            return await asyncio.wait_for(work, 0.08) if method == "load" else await work
        except Exception:
            return None

    def cache_scope(self, key):
        # isolate the exact provider route without exposing it on disk.
        return digest([self.cache_route, key])

    def cache_mark(self, original):
        mark = host_compaction_mark(original, self.protocol)
        return digest(mark) if mark else ""

    async def plan(self, body, headers, request_id, request_scope):
        """Observe one model request and apply a ready summary that matches it."""
        field = "messages" if self.protocol == "messages" else "input"
        original = body[field]
        leading = []
        while (
            len(leading) < len(original)
            and isinstance(original[len(leading)], dict)
            and original[len(leading)].get("role") in ("system", "developer")
        ):
            leading.append(original[len(leading)])
        original = original[len(leading):]
        key = self.session_key(body, headers, original, leading)
        host_id = next((headers.get(k) for k in SESSION_HEADERS if headers.get(k)), "")
        window = self.explicit_window or self.windows.known(body.get("model", ""), host_id)
        ratio = self.explicit_ratio if self.explicit_ratio is not None else default_trigger_ratio(window)
        self.emit(
            "request_observed", session=key[:16], threshold=int(window * ratio) if window else self.threshold,
            request_id=request_id, request_scope=request_scope,
            # Rough size of the request; the provider's exact count
            # arrives with the reply and replaces it.
            estimated_input_tokens=visible_tokens_estimate(body),
            **({"context_window": window} if window else {}),
            **request_owner(headers, self.protocol),
        )
        self.note_shape(key, body, headers, host_id)
        if self.protocol == "responses" and derived_thread(headers, host_id):
            self.derived_requests[key] = self.derived_requests.get(key, 0) + 1
            if len(self.derived_requests) > 4096:
                self.derived_requests.pop(next(iter(self.derived_requests)))
        result = Plan(body, key, host_id, original, leading)
        new_mark = self.note_host_compaction(key, original, host_id)
        if self.ready_cache is not None and host_id:
            artifact, result.allow_summary = await self.restore(key, original, host_id, new_mark)
        else:
            artifact = self.matching_artifact(key, original)
        if artifact:
            artifact.last_used = time.monotonic()
        else:
            self.note_mismatch(key, original)
        self.drop_stale_segments(key, session_tag(host_id) if host_id else "")
        if artifact and self.may_rewrite(key, original, artifact):
            artifact.applied += 1
            result.body = {**body, field: [*leading, *artifact.replacement, *original[artifact.length:]]}
            result.artifact = artifact
            # Fallback only: the dashboard calibrates savings against the
            # provider's own counts. Count text the model reads, not raw
            # bytes (encrypted reasoning is megabytes of base64).
            result.removed = max(0, visible_tokens_estimate({field: original})
                                 - visible_tokens_estimate({field: result.body[field][len(leading):]}))
            if self.protocol == "messages":
                self.mark_strip_thinking(key)
        if self.protocol == "messages" and key in self.strip_thinking:
            result.body = {**result.body, field: without_thinking(result.body[field])}
        return result

    def note_host_compaction(self, key, original, host_id=""):
        """Retire AFU's summaries once the host has compacted with its own summarizer.

        The history they cover is never sent again, and a summary still being
        prepared would only cost a model request. A compaction is new when this
        session was seen before without it: after a gateway restart the first
        request is not mistaken for one. Codex's background requests of the
        same session (without the compaction) change nothing.
        """
        mark = host_compaction_mark(original, self.protocol)
        seen = self.host_marks.get(key)
        if seen is None:
            if len(self.host_marks) >= 4096:
                self.host_marks.pop(next(iter(self.host_marks)))
            self.host_marks[key] = {mark} if mark else set()
            if mark and self.protocol == "messages":
                # Claude Code's compacted conversation reaches AFU as a new
                # segment; the dashboard ends the one it replaced by this mark.
                self.emit("host_compaction_continued", session=key[:16], compaction_mark=mark[:16],
                          **({"host_session": session_tag(host_id)} if host_id else {}))
            return
        if not mark or mark in seen:
            return
        seen.add(mark)
        job = self.jobs.pop(key, None)
        if job is not None:
            job.cancel()
        for artifact in self.artifacts_of(key):
            if artifact.artifact_id and not artifact.durable:
                self.emit("summary_discarded", session=key[:16], artifact_id=artifact.artifact_id, reason="host_compacted")
        self.artifacts.pop(key, None)
        self.alternates.pop(key, None)
        self.failures.pop(key, None)
        self.emit("host_native_compaction", session=key[:16],
                  **({"host_session": session_tag(host_id)} if host_id else {}))
        return True

    def note_mismatch(self, key, original):
        """Report, once per summary, a request it should have fitted but did not.

        Diagnostics only: matching stays exact and the summary is kept (a new
        one is prepared for the current history as before). Short requests
        are not counted: Codex's background requests share the session id
        with a different, shorter history.
        """
        for artifact in self.artifacts_of(key):
            if artifact.mismatch_reported or len(original) <= artifact.length:
                continue
            artifact.mismatch_reported = True
            self.emit("summary_skipped", session=key[:16], artifact_id=artifact.artifact_id,
                      reason="request_prefix_mismatch")

    def session_key(self, body, headers, original, leading):
        scope = any(headers.get(k) for k in SESSION_HEADERS)
        root = "" if scope else prefix_digest(original[:1], self.protocol)
        return digest([self.key(body, headers), leading, root])

    async def _handle(self, request: web.Request):
        prefix = "/" + self.capability + "/"
        if not request.path.startswith(prefix):
            return web.Response(status=403)
        path = request.path[len(prefix) :]
        if path == "_afu/health" and request.method == "GET":
            return web.json_response(
                {
                    "service": "afu-native-1",
                    **(self.lifecycle.health() if self.lifecycle else {}),
                    "compression_enabled": self.enabled(),
                    "model_windows": [{k:v for k,v in record.items() if k != "expires"} for record in self.windows.records.values()],
                    **self.identity,
                }
            )
        if path == "_afu/retire" and request.method == "POST":
            retired = await self.lifecycle.retire() if self.lifecycle else False
            return web.json_response({"retiring": retired})
        if ".." in path.split("/") or path.startswith("/") or "\\" in path:
            return web.Response(status=400)
        if not self.refresh_route():
            from .management import NETWORK_HINTS
            self.emit("request_receipt", applied=False, upstream_success=False, reason="pac_unsupported")
            host = "codex" if self.protocol == "responses" else "claude"
            return web.Response(status=502, text=NETWORK_HINTS["pac_unsupported"].replace("repair codex", "repair " + host))
        # One fixed configured upstream; this is not a generic/open forward proxy.
        url = self.upstream + "/" + path
        if request.query_string:
            url += "?" + request.query_string
        if request.headers.get("upgrade", "").lower() == "websocket":
            if self.protocol == "responses" and path.rstrip("/") == "responses":
                return await self.bridge_websocket(request, url)
            # 426 makes a client fall back to HTTPS at once (405/404 make it
            # retry the WebSocket several times first).
            return web.Response(status=426, text="WebSocket not supported; use HTTPS")
        headers = clean_headers(request.headers)
        headers["Accept-Encoding"] = "identity"
        # aiohttp has already decoded gzip/deflate/zstd request bodies. Codex's
        # built-in provider sends zstd; the body is compressed again on the way
        # out (below), since its histories are megabytes of mostly base64.
        recompress = request.headers.get("Content-Encoding", "").strip().lower() == "zstd"
        raw = await request.read()
        headers.popall("Content-Encoding", None)
        body = None
        field = "messages" if self.protocol == "messages" else "input"
        model_request = (
            self.enabled()
            and request.method == "POST"
            and path.rstrip("/")
            == ("v1/messages" if self.protocol == "messages" else "responses")
        )
        applied = False
        request_id = secrets.token_hex(8)
        applied_artifact_id = ""
        request_scope = "host_session" if any(request.headers.get(k) for k in SESSION_HEADERS) else "unattributed"
        removed_tokens_estimate = 0
        key = ""
        host_id = ""
        owner = request_owner(request.headers, self.protocol) if model_request else {}
        unscoped_subagent = "subagent" in owner and owner.get("thread_header") != "different"
        observe_passthrough = False
        original = None
        leading = []
        if model_request:
            try:
                try:
                    body = json.loads(raw)
                except ValueError:
                    self.note_bypass("not_json", {}, request.headers)
                    raise
                parsed = body if isinstance(body, dict) else {}
                bypass = ("not_json_object" if not isinstance(body, dict) else
                          "no_" + field if not isinstance(body.get(field), list) else
                          "previous_response_id" if body.get("previous_response_id") else
                          "conversation" if body.get("conversation") else
                          "subagent_without_thread" if unscoped_subagent else "")
                if self.protocol == "responses" and isinstance(body, dict):
                    observe_passthrough = bool(body.get("previous_response_id") or body.get("conversation") or unscoped_subagent)
                if not isinstance(body, dict) or not isinstance(body.get(field), list):
                    body = None
                # Server-held histories cannot be safely replaced from a partial local input.
                if body and (
                    body.get("previous_response_id") or body.get("conversation") or unscoped_subagent
                ):
                    body = None
                if bypass:
                    self.note_bypass(bypass, parsed, request.headers)
                if body:
                    p = await self.plan(body, request.headers, request_id, request_scope)
                    key, host_id, original, leading = p.key, p.host_id, p.original, p.leading
                    if p.artifact or p.body is not body:
                        body = p.body
                        raw = json.dumps(body, ensure_ascii=False).encode()
                    if p.artifact:
                        applied = True
                        applied_artifact_id = p.artifact.artifact_id
                        removed_tokens_estimate = p.removed
            except (ValueError, TypeError, AttributeError):
                body = None
        elif self.protocol == "messages" and self.strip_thinking and request.method == "POST" and path.rstrip("/") == "v1/messages":
            try:
                passthrough = json.loads(raw)
                history = passthrough["messages"]
                pinned = []
                while len(pinned) < len(history) and isinstance(history[len(pinned)], dict) and history[len(pinned)].get("role") in ("system", "developer"):
                    pinned.append(history[len(pinned)])
                if self.session_key(passthrough, request.headers, history[len(pinned):], pinned) in self.strip_thinking:
                    raw = json.dumps({**passthrough, "messages": without_thinking(history)}, ensure_ascii=False).encode()
            except (ValueError, TypeError, AttributeError, KeyError):
                pass
        outbound = headers
        if recompress and raw:
            raw = zstd_compress(raw)
            outbound = CIMultiDict(headers)
            outbound["Content-Encoding"] = "zstd"
        timing = {"start": time.monotonic()}
        UPSTREAM_TIMING.set(timing)
        try:
            async with self.client.request(
                request.method, url, data=raw, headers=outbound, allow_redirects=False
            ) as response:
                timing["first_byte_ms"] = ms_since(timing["start"])
                # Any answer, also 401/403/429, proves the route works.
                self.route_failures = 0
                self.route_worked = True
                outgoing = web.StreamResponse(
                    status=response.status,
                    headers=clean_headers(response.headers, response=True),
                )
                await outgoing.prepare(request)
                observation = (
                    Observation(
                        self.protocol,
                        "text/event-stream" in response.headers.get("Content-Type", ""),
                    )
                    if (body or observe_passthrough)
                    and response.headers.get("Content-Encoding", "identity")
                    == "identity"
                    else None
                )
                catalog = (
                    bytearray()
                    if self.protocol == "responses" and request.method == "GET"
                    and path.rstrip("/") == "models" and response.status == 200
                    and response.headers.get("Content-Encoding", "identity") == "identity"
                    else None
                )
                async for chunk in response.content.iter_chunked(65536):
                    await outgoing.write(chunk)
                    if observation:
                        observation.feed(chunk)
                    if catalog is not None:
                        catalog.extend(chunk)
                        if len(catalog) > 4 * 1024 * 1024:
                            catalog = None
                if catalog:
                    # The host's own catalog declares the model windows; reuse
                    # it instead of a second, slower catalog request.
                    try:
                        self.windows.observe_catalog(json.loads(catalog), request.query_string)
                    except ValueError:
                        pass
                try:
                    await outgoing.write_eof()
                except ConnectionResetError:
                    # Codex may close after the completed SSE event, before the
                    # final HTTP chunk terminator. Every payload write above
                    # succeeded; only accept this when the full model response
                    # was observed. Earlier payload disconnects still fail.
                    if not observation or not observation.end():
                        raise
                    outgoing.force_close()
                problem = observation.error_text() if observation and (observation.error or response.status >= 400) else ""
                if self.protocol == "messages" and key and "thinking" in problem and "signature" in problem:
                    self.mark_strip_thinking(key)
                if applied and (response.status in (400, 413, 422) or (problem and observation.rejected_request())):
                    if await self.reject_artifact(key, applied_artifact_id):
                        self.emit("summary_discarded", session=key[:16], artifact_id=applied_artifact_id, reason="rejected_by_upstream")
                if observation:
                    success = 200 <= response.status < 300 and observation.end()
                    self.emit(
                        "request_receipt",
                        applied=applied,
                        artifact_id=applied_artifact_id, request_id=request_id, request_scope=request_scope,
                        compression_wait_ms=0,  # This path never awaits a summary task.

                        upstream_success=success,
                        http_status=response.status,
                        **usage_fields(observation.usage, self.protocol),
                        **reply_field(observation.reply_id if success else ""),
                        removed_tokens_estimate=removed_tokens_estimate,
                        **({"session": key[:16]} if key else {}),
                        **owner,
                        **timing_fields(timing, "http"),
                    )
                    if success and body and p.allow_summary:
                        self.consider_summary(key, body, original, headers, leading, observation.tokens, host_id)
                return outgoing
        except (asyncio.CancelledError, ConnectionResetError):
            self.emit(
                "request_receipt",
                applied=applied,
                upstream_success=False,
                reason="client_disconnected",
                session=key[:16],
                **({"request_id": request_id, "request_scope": request_scope} if model_request else {}),
                **owner,
                **timing_fields(timing, "http"),
            )
            raise
        except Exception as error:
            from .network_route import classify
            reason = classify(error)
            self.emit(
                "request_receipt",
                applied=applied,
                upstream_success=False,
                reason=reason,
                session=key[:16],
                **({"request_id": request_id, "request_scope": request_scope} if model_request else {}),
                **owner,
                **timing_fields(timing, "http"),
            )
            self.route_failed(reason, key[:16])
            if "outgoing" in locals() and outgoing.prepared:
                # Headers are already sent. Abort the connection without the
                # final chunk so the client sees a truncated stream as an error
                # rather than a complete (but cut-off) answer.
                transport = request.transport
                if transport is not None:
                    transport.abort()
                outgoing.force_close()
                return outgoing
            return web.Response(status=502, text="Upstream unavailable")

    def consider_summary(self, key, body, original, headers, leading, tokens, host_id=""):
        """Start a summary once the context passes the trigger.

        Also in the middle of a tool loop: a long agentic turn would otherwise
        reach the host's own compaction first. The summarized history ends
        before the current user message, so it is the same for every request
        of one turn. When the current turn itself is most of the context (a
        long Codex tool loop), the summary also covers its completed earlier
        steps (see turn_prefix).
        """
        if not key or tokens < self.threshold or key in self.jobs:
            return
        if self.protocol == "responses" and derived_thread(headers, host_id) and self.derived_requests.get(key, 0) < 2:
            # Codex Desktop sends one-off side requests on their own thread
            # with the conversation's whole history; a summary of it would
            # never be used. A sub-agent continues, and is summarized from
            # its second request.
            self.notice(key, "side_request")
            return
        from afu_protocol_adapters.shared.history import boundary, safe_cut
        history, why = boundary(original, self.protocol)
        cut = codex_user_group_start(original, len(history)) if self.protocol == "responses" else len(history)
        if cut < len(history):
            why = safe_cut(original, cut, self.protocol)
            history = [] if why else original[:cut]
        else:
            # What the model actually saw: a ready summary already replaces
            # the start of the history the host sends.
            applied = self.matching_artifact(key, original)
            sent = (visible_tokens_estimate({"input": [*applied.replacement, *original[applied.length:]]})
                    if applied else None)
            history = turn_prefix(original, history, self.protocol, sent) or history
        if not history:
            self.notice(key, "no_safe_history_prefix", why)
            return
        fingerprint = prefix_digest(history, self.protocol)
        if any(a.fingerprint == fingerprint for a in self.artifacts_of(key)) or self.backing_off(key, fingerprint):
            return
        # Bounded number of active namespaces protects concurrent subagents.
        if len(self.jobs) < 8 and self.artifact_capacity(key):
            task = asyncio.create_task(
                self.prepare_summary(key, body, history, headers, leading, tokens,
                                     session_tag(host_id) if host_id else "",
                                     self.cache_mark(original) if self.ready_cache and host_id else "")
            )
            self.jobs[key] = task
            # Only this task: a cancelled one may finish after a newer one started.
            task.add_done_callback(lambda t, k=key: self.jobs.pop(k) if self.jobs.get(k) is t else None)

    async def bridge_websocket(self, request: web.Request, url: str):
        """Relay a Codex Responses WebSocket and apply summaries to it.

        Over a WebSocket Codex sends only the items added since its previous
        response (previous_response_id); the server holds the rest. Each
        connection keeps the full history the server holds, so summaries are
        prepared and matched exactly as for HTTP requests. A ready summary is
        applied by sending that turn in full (summary plus recent items)
        without previous_response_id; the server then continues from the
        shortened history and later turns go back to sending only new items.
        """
        from aiohttp import WSMsgType, WSServerHandshakeError
        from .network_route import classify
        headers = clean_headers(request.headers)
        for name in list(headers):
            if name.lower().startswith("sec-websocket-"):
                headers.popall(name, None)
        protocols = [p.strip() for p in request.headers.get("Sec-WebSocket-Protocol", "").split(",") if p.strip()]
        timing = {"start": time.monotonic()}
        UPSTREAM_TIMING.set(timing)
        try:
            upstream = await self.client.ws_connect(
                url, headers=headers, protocols=protocols, compress=15, max_msg_size=WS_MESSAGE_LIMIT,
                autoping=True, timeout=ClientWSTimeout(ws_receive=None, ws_close=10),
            )
        except WSServerHandshakeError as error:
            # The model service answered (any status): the route works.
            self.route_failures, self.route_worked = 0, True
            self.emit("request_receipt", applied=False, upstream_success=False, http_status=error.status,
                      reason="websocket_rejected", **timing_fields(timing, "websocket"))
            # The status (e.g. 401) reaches Codex; anything that is not an
            # authentication problem makes it continue over HTTPS.
            status = error.status if error.status in (401, 403, 429) else 426
            return web.Response(status=status, text="Upstream WebSocket unavailable")
        except (ClientError, OSError, asyncio.TimeoutError) as error:
            reason = classify(error)
            self.emit("request_receipt", applied=False, upstream_success=False, reason=reason,
                      **timing_fields(timing, "websocket"))
            self.route_failed(reason)
            return web.Response(status=426, text="Upstream WebSocket unavailable; use HTTPS")
        self.route_failures, self.route_worked = 0, True
        client = web.WebSocketResponse(protocols=protocols, max_msg_size=WS_MESSAGE_LIMIT, autoping=True)
        for name, value in upstream._response.headers.items():
            lower = name.lower()
            if lower not in HOP and not lower.startswith("sec-websocket-") and lower not in (
                    "content-encoding", "content-type", "date", "server"):
                client.headers.add(name, value)
        try:
            await client.prepare(request)
        except (ConnectionResetError, OSError):
            await upstream.close()
            return client
        state = SocketState(headers=summary_headers(headers), scope="host_session" if any(
            request.headers.get(k) for k in SESSION_HEADERS) else "unattributed", raw_headers=request.headers,
            connect_ms=timing.get("connect_ms"))

        async def to_upstream():
            async for message in client:
                if message.type == WSMsgType.TEXT:
                    try:
                        frame = await self.socket_request(state, message.data)
                    except Exception:
                        # Never break the conversation over a summary detail.
                        frame = message.data
                    await upstream.send_str(frame)
                elif message.type == WSMsgType.BINARY:
                    await upstream.send_bytes(message.data)
                elif message.type in (WSMsgType.CLOSE, WSMsgType.ERROR):
                    break

        async def to_client():
            async for message in upstream:
                if message.type == WSMsgType.TEXT:
                    await client.send_str(message.data)
                    try:
                        await self.socket_event(state, message.data)
                    except Exception:
                        pass
                elif message.type == WSMsgType.BINARY:
                    await client.send_bytes(message.data)
                elif message.type in (WSMsgType.CLOSE, WSMsgType.ERROR):
                    break
            return upstream.exception()

        sending = asyncio.create_task(to_upstream())
        receiving = asyncio.create_task(to_client())
        try:
            done, _ = await asyncio.wait({sending, receiving}, return_when=asyncio.FIRST_COMPLETED)
            if receiving in done:
                error = receiving.exception() or receiving.result()
                reason = classify(error) if error is not None else "upstream_disconnected"
            elif sending.exception() is not None:
                reason = classify(sending.exception())
            else:
                reason = "client_disconnected"
            await self.end_socket(state, reason)
        except asyncio.CancelledError:
            await self.end_socket(state, "client_disconnected")
            raise
        finally:
            for task in (sending, receiving):
                task.cancel()
            await asyncio.gather(sending, receiving, return_exceptions=True)
            code = upstream.close_code
            await upstream.close()
            if not client.closed:
                # Mirror the server's close so Codex reconnects as it would directly.
                await client.close(code=code if code and code not in (1005, 1006) else 1000)
        return client

    async def socket_request(self, state, data: str) -> str:
        """The frame sent upstream for one client frame (possibly with a summary)."""
        try:
            frame = json.loads(data)
        except ValueError:
            return data
        if not isinstance(frame, dict) or frame.get("type") != "response.create":
            return data
        nested = isinstance(frame.get("response"), dict)
        body = dict(frame["response"]) if nested else {k: v for k, v in frame.items() if k != "type"}
        turn = SocketTurn(request_id=secrets.token_hex(8), quiet=body.get("generate") is False)
        state.pending.append(turn)
        if self.lifecycle:
            self.lifecycle.active += 1
            self.lifecycle.last_activity = time.monotonic()
        items = body.get("input")
        if not self.enabled() or not isinstance(items, list) or body.get("conversation"):
            return data
        owner = request_owner(state.raw_headers, self.protocol)
        if "subagent" in owner and owner.get("thread_header") != "different":
            # A role label identifies a side request, not an individual agent.
            self.note_bypass("subagent_without_thread", body, state.raw_headers)
            return data
        previous = body.get("previous_response_id")
        if previous:
            known = state.histories.get(previous)
            if known is None:
                # Started before this gateway saw the chain: relay unchanged.
                if not turn.quiet:
                    self.note_bypass("previous_response_id", body, state.raw_headers)
                return data
            full = [*known, *items]
            chain = state.chains.get(previous, "")
        else:
            full, chain = list(items), ""
        complete = {k: v for k, v in body.items() if k not in ("previous_response_id", "generate")}
        complete["input"] = full
        if turn.quiet:
            # Warm-up without output: track the history, nothing to apply or report.
            turn.full, turn.chain = full, chain
            return data
        try:
            p = await self.plan(complete, state.raw_headers, turn.request_id, state.scope)
        except (ValueError, TypeError, AttributeError):
            return data
        turn.full, turn.plan = full, p
        turn.body = complete
        if p.artifact is None:
            turn.chain = chain if previous else ""
            return data
        turn.applied, turn.removed = True, p.removed
        turn.artifact_id = p.artifact.artifact_id
        turn.chain = p.artifact.artifact_id
        if previous and chain == p.artifact.artifact_id:
            # The server already holds this summary; only new items are sent.
            return data
        sent = dict(p.body)
        if nested:
            return json.dumps({**frame, "response": sent}, ensure_ascii=False)
        return json.dumps({"type": frame["type"], **sent}, ensure_ascii=False)

    async def socket_event(self, state, data: str):
        if not state.pending:
            return
        try:
            event = json.loads(data)
        except ValueError:
            return
        if not isinstance(event, dict):
            return
        kind = event.get("type")
        envelope = event.get("response")
        response_id = envelope.get("id") if isinstance(envelope, dict) else event.get("response_id")
        if isinstance(response_id, str) and response_id:
            turn = next((t for t in state.pending if t.response_id == response_id), None)
            if turn is None:
                # Late events for an already finished response must not finish
                # the next prompt. Some servers skip response.created entirely.
                if response_id in state.finished_ids:
                    return
                turn = next((t for t in state.pending if not t.response_id), None)
                if turn is None:
                    return
                turn.response_id = response_id
        else:
            active = [t for t in state.pending if t.response_id] or state.pending
            turn = active[0]
            if len(active) > 1 and kind in ("response.output_item.added", "response.output_item.done",
                                                   "response.output_item.interrupted"):
                # With two live responses and no response id we cannot attach
                # partial items to a trustworthy history. Relay them verbatim.
                for t in active:
                    t.observation.failed = True
                return
        if turn.first_byte_ms is None:
            turn.first_byte_ms = ms_since(turn.started)
        turn.observation.event(event)
        if kind not in SOCKET_FINAL_EVENTS:
            return
        state.pending.remove(turn)
        await self.finish_turn(state, turn, event)

    async def finish_turn(self, state, turn, event=None, reason=""):
        if self.lifecycle:
            self.lifecycle.active -= 1
            self.lifecycle.last_activity = time.monotonic()
        observation = turn.observation
        success = not reason and observation.end()
        key = turn.plan.key if turn.plan else ""
        result = observation.result if isinstance(observation.result, dict) else {}
        response_id = result.get("id") or turn.response_id
        if isinstance(response_id, str) and response_id:
            state.finished_ids.append(response_id)
        output = result.get("output")
        # A reply cut short is stored by the provider and the host continues
        # from it (previous_response_id): keep it as the anchor too, or every
        # later turn of the socket is relayed unobserved.
        kept = success or (not reason and observation.incomplete)
        if (kept and turn.started >= state.anchor_started and turn.full is not None
                and isinstance(response_id, str) and response_id and isinstance(output, list)):
            # Only replace the anchor with reconstructable, completed history.
            # After an interruption the host can continue from the previous good
            # response; an id for the interrupted branch remains opaque.
            state.histories = {response_id: [*turn.full, *output]}
            state.chains = {response_id: turn.chain}
            state.anchor_started = turn.started
        if turn.quiet:
            return
        if turn.applied and turn.artifact_id and observation.error and observation.rejected_request():
            if await self.reject_artifact(key, turn.artifact_id):
                self.emit("summary_discarded", session=key[:16], artifact_id=turn.artifact_id, reason="rejected_by_upstream")
        fields = dict(applied=turn.applied, artifact_id=turn.artifact_id, request_id=turn.request_id,
                      request_scope=state.scope, compression_wait_ms=0, upstream_success=success,
                      removed_tokens_estimate=turn.removed,
                      **({"session": key[:16]} if key else {}),
                      **request_owner(state.raw_headers, self.protocol),
                      **reply_field(response_id if success else ""),
                      **timing_fields({"connect_ms": state.connect_ms, "first_byte_ms": turn.first_byte_ms,
                                       "start": turn.started}, "websocket"))
        state.connect_ms = None
        if reason:
            fields["reason"] = reason
        else:
            if observation.incomplete:
                fields["reason"] = "incomplete"
            terminal = (event or {}).get("response")
            usage = terminal.get("usage") if isinstance(terminal, dict) else None
            fields.update(http_status=200, **usage_fields(usage or observation.usage, self.protocol))
        self.emit("request_receipt", **fields)
        if success and turn.started >= state.anchor_started and turn.plan and turn.plan.allow_summary and turn.body is not None:
            self.consider_summary(key, turn.body, turn.plan.original, state.headers, turn.plan.leading,
                                  observation.tokens, turn.plan.host_id)

    async def end_socket(self, state, reason):
        while state.pending:
            await self.finish_turn(state, state.pending.pop(0), reason=reason)

    async def prepare_summary(self, key, body, history, headers, leading, tokens, conversation="", cache_mark=""):
        window = self.explicit_window
        if window is None:
            host_id = next((headers.get(k) for k in SESSION_HEADERS if headers.get(k)), "")
            window = await self.windows.resolve(key, body.get("model", ""), self.protocol, self.upstream, headers, self.client, host_id)
        if window is None:
            # Report once per window-lookup period, not on every small request.
            now = time.monotonic()
            if self.window_notices.get(key, 0) <= now:
                self.window_notices[key] = now + 300
                if len(self.window_notices) > 256:
                    self.window_notices.pop(next(iter(self.window_notices)))
                self.emit("summary_skipped", session=key[:16], reason="manual_window_required")
            return
        ratio = self.explicit_ratio if self.explicit_ratio is not None else default_trigger_ratio(window)
        threshold = int(window * ratio)
        self.emit("runtime_heartbeat", session=key[:16], context_window=window, threshold=threshold, phase="explicit_window" if self.explicit_window else "provider_window")
        if tokens >= threshold:
            await self.summarize(key, body, history, headers, leading, conversation, cache_mark)

    def artifacts_of(self, key):
        main = self.artifacts.get(key)
        return ([main] if main else []) + self.alternates.get(key, [])

    def matching_artifact(self, key, original, candidates=None):
        """The longest ready summary whose history is a prefix of this request."""
        best = None
        for artifact in self.artifacts_of(key) if candidates is None else candidates:
            if (len(original) > artifact.length and (best is None or artifact.length > best.length)
                    and prefix_digest(original[: artifact.length], self.protocol) == artifact.fingerprint):
                best = artifact
        return best

    async def restore(self, key, original, host_id, new_mark):
        """Match disk recipes by the same exact prefix rule as live summaries."""
        known = [a.artifact_id for a in self.artifacts_of(key) if a.durable]
        snapshot = await self.cache_io("load", self.cache_scope(key), self.cache_mark(original), known)
        memory = self.artifacts_of(key)
        if snapshot is None:
            # Disk authority is unknown. Do not replay a durable artifact another
            # gateway might have rejected while this one was disconnected.
            return self.matching_artifact(key, original, [a for a in memory if not a.durable]), True
        active, rows, retired = snapshot
        if not active:
            return None, False  # Neither apply nor generate on a retired epoch.
        for old_id in retired:
            self.forget_artifact(key, old_id)
            if isinstance(old_id, str) and re.fullmatch(r"[0-9a-f]{24}", old_id):
                self.emit("summary_discarded", session=key[:16], artifact_id=old_id, reason="host_compacted")
        if retired and not new_mark:
            self.emit("host_native_compaction", session=key[:16], host_session=session_tag(host_id))
        live_ids = {row[0] for row in rows}
        for artifact in memory:
            if artifact.durable and artifact.artifact_id not in live_ids:
                self.forget_artifact(key, artifact.artifact_id)
        best = self.matching_artifact(key, original)
        for aid, length, fingerprint, summary, words in rows:
            if (not isinstance(aid, str) or not re.fullmatch(r"[0-9a-f]{24}", aid)
                    or aid in self.rejected_ids or type(length) is not int or not 0 < length < len(original)
                    or (best and (best.length > length or best.artifact_id == aid)) or not isinstance(summary, str)
                    or not summary or words not in (0, 1)):
                continue
            prefix = original[:length]
            if prefix_digest(prefix, self.protocol) != fingerprint:
                continue
            replacement = compact_replacement(prefix, summary, self.protocol, user_words=bool(words))
            recovered = Artifact(length, replacement, fingerprint, artifact_id=aid,
                                 conversation=session_tag(host_id), durable=True)
            if not self.artifact_capacity(key, recovered.size, evict=True):
                continue
            self.store(key, prefix, recovered)
            self.emit("summary_restored", session=key[:16], artifact_id=aid, host_session=session_tag(host_id))
            return recovered, True  # Rows are ordered by descending prefix length.
        return best, True

    async def reject_artifact(self, key, aid):
        found = self.forget_artifact(key, aid)
        if self.ready_cache is not None:
            self.rejected_ids[aid] = None
            if len(self.rejected_ids) > 1024:
                self.rejected_ids.pop(next(iter(self.rejected_ids)))
            removed = await self.cache_io("forget", self.cache_scope(key), aid)
            return found or removed
        return found

    def store(self, key, prefix, artifact):
        """Keep a new summary without breaking the one the conversation uses.

        A summary of a longer history on the same line supersedes the old one.
        A summary of a different line (a background request with the same
        session id) replaces the current one only if that was never used;
        otherwise both are kept and each request uses the one that matches.
        """
        def same_line(old):
            return len(prefix) >= old.length and prefix_digest(prefix[: old.length], self.protocol) == old.fingerprint
        current = self.artifacts.get(key)
        others = [a for a in self.alternates.get(key, []) if not same_line(a)]
        for old in self.alternates.get(key, []):
            if same_line(old) and old.artifact_id and not old.durable:
                self.emit("summary_discarded", session=key[:16], artifact_id=old.artifact_id, reason="superseded")
        if current is None or same_line(current) or not current.applied:
            if current and current.artifact_id and not current.durable:
                self.emit("summary_discarded", session=key[:16], artifact_id=current.artifact_id, reason="superseded")
            self.artifacts[key] = artifact
        else:
            others.append(artifact)
        while len(others) > 2:
            dropped = others.pop(0)
            if dropped.artifact_id and not dropped.durable:
                self.emit("summary_discarded", session=key[:16], artifact_id=dropped.artifact_id, reason="alternate_limit")
        if others:
            self.alternates[key] = others
        else:
            self.alternates.pop(key, None)

    def forget_artifact(self, key, artifact_id):
        current = self.artifacts.get(key)
        if current is not None and current.artifact_id == artifact_id:
            del self.artifacts[key]
            rest = self.alternates.pop(key, [])
            if rest:
                self.artifacts[key] = rest.pop()
                if rest:
                    self.alternates[key] = rest
            return True
        rest = self.alternates.get(key, [])
        kept = [a for a in rest if a.artifact_id != artifact_id]
        if len(kept) != len(rest):
            if kept:
                self.alternates[key] = kept
            else:
                self.alternates.pop(key, None)
            return True
        return False

    def drop_stale_segments(self, key, conversation):
        """Drop summaries of segments this conversation has moved past."""
        if not conversation:
            return
        cutoff = time.monotonic() - STALE_SEGMENT_SECONDS
        for other, artifact in list(self.artifacts.items()):
            if (other != key and artifact.conversation == conversation
                    and artifact.last_used < cutoff and other not in self.jobs):
                del self.artifacts[other]
                self.alternates.pop(other, None)
                if artifact.artifact_id and not artifact.durable:
                    self.emit("summary_discarded", session=other[:16], artifact_id=artifact.artifact_id, reason="stale_segment")

    def artifact_capacity(self, key, size=0, *, evict=False):
        """Bound cache storage without discarding recently used or busy sessions.

        Existing namespaces may refresh at the entry limit. Replacement memory
        excludes the old value; only idle namespaces can be evicted.
        """
        kept = {k: a for k, a in self.artifacts.items() if k != key}
        def fits():
            return len(kept) < ARTIFACT_LIMIT and size + sum(a.size for a in kept.values()) <= ARTIFACT_BYTES
        if fits():
            return True
        cutoff = time.monotonic() - 300
        victims = []
        for k, a in sorted(kept.items(), key=lambda item: item[1].last_used):
            if k in self.jobs or a.last_used > cutoff:
                continue
            del kept[k]
            victims.append(k)
            if fits():
                if evict:
                    for victim in victims:
                        artifact = self.artifacts.pop(victim)
                        self.alternates.pop(victim, None)
                        if artifact.artifact_id and not artifact.durable:
                            self.emit("summary_discarded", session=victim[:16], artifact_id=artifact.artifact_id, reason="idle_capacity_eviction")
                return True
        return False

    def summary_base(self, key, prefix):
        """The ready summary this one can build on, or None.

        A summary that covers the start of ``prefix`` (the one requests are
        using) replaces that start in what is summarized: the model reads the
        earlier summary and only the history after it, exactly what it
        receives in the conversation's own requests. A summary the provider
        rejected is never built on.
        """
        best = None
        for artifact in self.artifacts_of(key):
            if (0 < artifact.length < len(prefix) and artifact.artifact_id not in self.rejected_ids
                    and (best is None or artifact.length > best.length)
                    and prefix_digest(prefix[:artifact.length], self.protocol) == artifact.fingerprint):
                best = artifact
        return best

    async def summarize(self, key, body, prefix, headers, leading=(), conversation="", cache_mark=""):
        artifact_id = secrets.token_hex(12)
        started = time.monotonic()
        fingerprint = prefix_digest(prefix, self.protocol)
        def emit(event, **fields):
            # A failure, or a summary that would not shorten this exact
            # history, is not retried on every request of a long tool loop.
            if (event == "summary_failed" and fields.get("reason") != "summary_cancelled") or (
                    event == "summary_skipped" and fields.get("reason") in ("no_gain", "memory_limit")):
                self.failures[key] = (fingerprint, time.monotonic() + 300)
                if len(self.failures) > 512:
                    self.failures.pop(next(iter(self.failures)))
            elif event == "summary_ready":
                self.failures.pop(key, None)
            self.emit(event, artifact_id=artifact_id,
                      duration_ms=round((time.monotonic()-started)*1000, 3), **fields)
        emit("summary_started", session=key[:16])
        # Keep system/instructions and tools byte-equivalent in the JSON values.
        # Disable tool execution; summary never enters the client's visible response.
        payload = dict(body)
        field = "messages" if self.protocol == "messages" else "input"
        source = without_thinking(prefix) if self.protocol == "messages" and key in self.strip_thinking else prefix
        # Use the host's own transport: Codex subscriptions require streaming,
        # and Claude Code's newer request fields (e.g. per-message
        # output_config) are only accepted on the streaming path. Completion
        # is observed either way.
        payload["stream"] = True if self.protocol == "responses" else bool(body.get("stream"))
        if self.protocol == "messages" and "interleaved-thinking" in headers.get("anthropic-beta", ""):
            # Anthropic rejects tool_choice=none together with interleaved
            # thinking. Tools stay available but a tool_use reply is never
            # accepted as a summary (checked below).
            payload.pop("tool_choice", None)
        else:
            payload["tool_choice"] = (
                {"type": "none"} if self.protocol == "messages" else "none"
            )
        if self.protocol == "responses":
            # "generate": false is a WebSocket warm-up request without output.
            for k in ("previous_response_id", "conversation", "stream_options", "generate"):
                payload.pop(k, None)
            payload["store"] = False
        try:
            # What the model reads: the summary already in use for the start of
            # the prefix (if any) and the history after it, then the prompt. A
            # summary builds on the previous one instead of re-reading the
            # whole history each time.
            base = self.summary_base(key, prefix)
            start = base.length if base else 0
            carried = list(base.replacement) if base else []
            mode = "incremental" if base else "full"
            rounds = 0
            usage = {}
            text = None
            while True:
                tail = source[start:]
                payload[field] = [*leading, *carried, *tail, {"role": "user", "content": PROMPT}]
                outcome = await self._summary_request(payload, headers)
                rounds += 1
                if outcome[0] == "ok":
                    result, text = outcome[1], outcome[2]
                    usage = merge_usage(usage, result.get("usage", {}))
                    break
                if outcome[0] == "http":
                    emit("summary_failed", http_status=outcome[1], session=key[:16])
                    return
                # Too large for one request: summarize the history in rounds.
                # The earliest part that fits is summarized first; each next
                # round reads that summary and the part after it, until the
                # whole prefix is covered. Nothing is dropped unsummarized.
                end = None if rounds > SUMMARY_TRIM_ATTEMPTS else split_point(source, start, self.protocol)
                if end is None:
                    emit("summary_failed", session=key[:16], reason="summary_context_exceeded",
                         http_status=outcome[1])
                    return
                emit("summary_trimmed", session=key[:16], reason="summary_context_exceeded",
                     phase=f"round_{rounds}_to_item_{end}")
                part = await self._summarize_part(payload, field, leading, carried, source[start:end], headers)
                if part is None:
                    emit("summary_failed", session=key[:16], reason="summary_context_exceeded",
                         http_status=outcome[1])
                    return
                part_text, part_usage = part
                usage = merge_usage(usage, part_usage)
                carried = compact_replacement(prefix[:end], format_cc_compact_summary(part_text), self.protocol,
                                              user_words=False)
                start = end
                mode = "rounds"
            summary = format_cc_compact_summary(text)
            serialized = json.dumps(prefix, ensure_ascii=False).encode()
            replacement = compact_replacement(prefix, summary, self.protocol)
            replacement_bytes = len(json.dumps(replacement, ensure_ascii=False).encode())
            words = True
            if replacement_bytes >= len(serialized):
                words = False
                # The user's words verbatim are a bonus; never at the cost of the gain.
                replacement = compact_replacement(prefix, summary, self.protocol, user_words=False)
                replacement_bytes = len(json.dumps(replacement, ensure_ascii=False).encode())
            if replacement_bytes >= len(serialized):
                emit("summary_skipped", session=key[:16], reason="no_gain")
                return
            if not self.artifact_capacity(key, replacement_bytes, evict=True):
                emit("summary_skipped", session=key[:16], reason="memory_limit")
                return
            if not self.enabled():
                emit("summary_failed",session=key[:16],reason="summary_cancelled")
                return
            item = Artifact(len(prefix), replacement, fingerprint, artifact_id=artifact_id, conversation=conversation)
            if self.ready_cache is not None and conversation:
                replaced = [a.artifact_id for a in self.artifacts_of(key) if a.durable
                            and a.length < len(prefix) and prefix_digest(prefix[:a.length], self.protocol) == a.fingerprint]
                saved = await self.cache_io("save", self.cache_scope(key), cache_mark, item, summary, words, replaced)
                if saved is False or not self.enabled():
                    # Identical prefix won by another writer, newer compaction
                    # epoch, or a retired install. Never serve the losing id.
                    emit("summary_skipped", session=key[:16], reason="cache_superseded")
                    return
                if saved is not None:  # Only confirmed durable deletions get discard receipts.
                    item.durable = True
                    for old_id in saved:
                        self.emit("summary_discarded", session=key[:16], artifact_id=old_id, reason="superseded")
            self.store(key, prefix, item)
            emit(
                "summary_ready",
                session=key[:16],
                phase=mode,
                **usage_fields(usage, self.protocol),
            )
        except asyncio.CancelledError:
            emit("summary_failed", session=key[:16], reason="summary_cancelled")
            raise
        except TimeoutError:
            emit("summary_failed", session=key[:16], reason="summary_timeout")
        except ClientError as error:
            from .network_route import classify
            emit("summary_failed", session=key[:16], reason=classify(error))
        except ValueError as exc:
            reasons = {
                "summary_limit": "summary_limit",
                "incomplete_summary": "incomplete_summary",
                "empty_summary": "empty_summary",
                "CC compression returned an incomplete summary": "invalid_summary_envelope",
                "CC compression returned no summary": "empty_summary",
            }
            emit(
                "summary_failed",
                session=key[:16],
                reason=reasons.get(str(exc), "invalid_or_failed_response"),
            )
        except Exception:
            emit(
                "summary_failed", session=key[:16], reason="invalid_or_failed_response"
            )

    async def _summarize_part(self, payload, field, leading, carried, part, headers, depth=0):
        """Summarize ``carried`` + ``part``; split ``part`` in two while still too large.

        Returns (text, usage) or None when no split point fits.
        """
        payload[field] = [*leading, *carried, *part, {"role": "user", "content": PROMPT}]
        outcome = await self._summary_request(payload, headers)
        if outcome[0] == "ok":
            return outcome[2], outcome[1].get("usage", {})
        if outcome[0] != "too_large" or depth >= SUMMARY_TRIM_ATTEMPTS:
            return None
        middle = split_point(part, 0, self.protocol)
        if middle is None:
            return None
        first = await self._summarize_part(payload, field, leading, carried, part[:middle], headers, depth + 1)
        if first is None:
            return None
        text, usage = first
        # The first half's summary stands in for it; the replacement keeps the
        # directives in force as compact_replacement does for any summary.
        bridged = compact_replacement([*carried, *part[:middle]], format_cc_compact_summary(text), self.protocol,
                                      user_words=False)
        second = await self._summarize_part(payload, field, leading, bridged, part[middle:], headers, depth + 1)
        if second is None:
            return None
        return second[0], merge_usage(usage, second[1])

    async def _summary_request(self, payload, headers):
        """One summary request: ("ok", result, text), ("too_large", status) or ("http", status)."""
        endpoint = "/v1/messages" if self.protocol == "messages" else "/responses"
        async with self.client.post(
            self.upstream + endpoint,
            json=payload,
            headers=headers,
            allow_redirects=False,
            # Long histories can take minutes to summarize; this runs in
            # the background and never delays the conversation.
            timeout=ClientTimeout(total=SUMMARY_TIMEOUT_SECONDS, sock_read=SUMMARY_TIMEOUT_SECONDS),
        ) as response:
            if response.status != 200:
                body = (await response.content.read(64 * 1024)).decode("utf-8", "replace")
                return ("too_large", response.status) if too_large(response.status, body) else ("http", response.status)
            observed = Observation(
                self.protocol,
                "text/event-stream" in response.headers.get("Content-Type", ""),
            )
            size = 0
            async for chunk in response.content.iter_chunked(65536):
                size += len(chunk)
                if size > LIMIT:
                    raise ValueError("summary_limit")
                observed.feed(chunk)
            if not observed.end() or not observed.result:
                # A streamed error event that says the input is too large.
                if observed.error and too_large(200, observed.error):
                    return ("too_large", 200)
                raise ValueError("incomplete_summary")
            result = observed.result
            if self.protocol == "messages":
                if result.get("stop_reason") != "end_turn" or any(
                    b.get("type") == "tool_use" for b in result.get("content", [])
                ):
                    raise ValueError("incomplete_summary")
                text = "\n".join(
                    b["text"]
                    for b in result.get("content", [])
                    if b.get("type") == "text"
                )
            else:
                if result.get("status") != "completed" or any(
                    b.get("type") in TOOL_CALLS
                    for b in result.get("output", [])
                ):
                    raise ValueError("incomplete_summary")
                text = "\n".join(
                    b["text"]
                    for item in result.get("output", [])
                    if item.get("type") == "message"
                    for b in item.get("content", [])
                    if b.get("type") == "output_text"
                )
            if not text.strip():
                raise ValueError("empty_summary")
            return ("ok", result, text)


# Provider answers that mean "this request is too large" (context window or
# body size), as opposed to any other refusal.
TOO_LARGE = ("prompt is too long", "request_too_large", "context_length_exceeded", "context window",
             "maximum context length", "too many tokens", "input is too long", "exceeds the context")
# Times the oldest turns are dropped and the summary request sent again.
SUMMARY_TRIM_ATTEMPTS = 5


def too_large(status: int, body: str) -> bool:
    if status == 413:
        return True
    text = (body or "").lower()
    return any(marker in text for marker in TOO_LARGE)


def split_point(items: list, start: int, protocol: str):
    """Where to split items[start:] in two for summarizing in rounds, or None.

    The cut is as close to the middle of the remaining text as a safe cut
    allows: right before a user message that opens a turn, or else after a
    completed tool step (every call before it answered, nothing after it
    answering a call before it). Each side keeps at least one item.
    """
    from afu_protocol_adapters.shared.history import _user_cut, call_ids, answered_ids
    end = len(items)
    if end - start < 2:
        return None
    sizes = [visible_tokens_estimate({"input": [item]}) for item in items[start:]]
    total = sum(sizes)
    candidates = []
    seen = 0
    made, answered = set(), set()
    for offset, item in enumerate(items[start:end - 1]):
        made |= call_ids(item, protocol)
        answered |= answered_ids(item, protocol)
        seen += sizes[offset]
        cut = start + offset + 1
        following = items[cut]
        opens_turn = _user_cut(following, protocol)
        after_step = (made <= answered and isinstance(following, dict)
                      and (following.get("role") == "assistant" or following.get("type") in (*TOOL_CALLS, "reasoning")))
        if not (opens_turn or after_step):
            continue
        if any(answered_ids(later, protocol) & (made - answered) for later in items[cut:]):
            continue
        if isinstance(items[cut - 1], dict) and items[cut - 1].get("role") in ("system", "developer"):
            continue
        candidates.append((abs(seen - total / 2), not opens_turn, cut))
    return min(candidates)[2] if candidates else None


def merge_usage(total, usage):
    """Sum provider usage over the requests of one summary (rounds)."""
    if not isinstance(usage, dict):
        return total
    merged = dict(total)
    for key, value in usage.items():
        if type(value) is int and value >= 0:
            merged[key] = merged.get(key, 0) + value
        elif isinstance(value, dict):
            merged[key] = merge_usage(merged.get(key, {}) if isinstance(merged.get(key), dict) else {}, value)
    return merged


def reply_tag(reply_id: str) -> str:
    """Opaque provider reply id, comparable to an id from the host transcript."""
    return hashlib.sha256(reply_id.encode()).hexdigest()[:16]


def reply_field(reply_id: str) -> dict:
    return {"reply": reply_tag(reply_id)} if isinstance(reply_id, str) and 0 < len(reply_id) <= 200 else {}


def usage_fields(usage, protocol):
    """Normalize total input once; unknown cache use stays unknown."""
    if not isinstance(usage, dict):
        return {}
    result = {}
    for key in (
        "input_tokens",
        "output_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
    ):
        value = usage.get(key)
        if type(value) is int and value >= 0:
            result[key] = value
    if protocol == "messages":
        if "input_tokens" in result:
            result["input_tokens"] += result.get(
                "cache_read_input_tokens", 0
            ) + result.get("cache_creation_input_tokens", 0)
        result["cache_usage_known"] = "cache_read_input_tokens" in result
    else:
        detail = usage.get("input_tokens_details")
        cached = detail.get("cached_tokens") if isinstance(detail, dict) else None
        result["cache_usage_known"] = type(cached) is int and cached >= 0
        if result["cache_usage_known"]:
            result["cache_read_input_tokens"] = cached
    return result
