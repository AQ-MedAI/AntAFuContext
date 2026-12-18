"""Anthropic-protocol model client for the shared Compact compression prompt."""

from __future__ import annotations

import asyncio
import json
import os
import time
import urllib.error
import urllib.request
from .tls import client_ssl_context
from afu_context_compact.cc_prompt import format_cc_compact_summary
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from afu_context_compact import (
    CompressionInput,
    CompressionOutput,
    build_compact_prompt,
)

from afu_protocol_adapters.claude.usage import usage_numbers
from afu_protocol_adapters.providers.openai_compressor import (
    DEFAULT_COMPRESSION_TIMEOUT_SECONDS,
    compression_timeout_from_env,
)

ANTHROPIC_VERSION = "2023-06-01"


@dataclass(frozen=True)
class AnthropicMessagesCompressor:
    """SummaryCompressor backed by an Anthropic ``/v1/messages`` endpoint.

    Matches the host main flow: with the Claude Code gateway variables
    (``ANTHROPIC_BASE_URL``, an API key or auth token, and ``ANTHROPIC_MODEL``)
    compression uses the same model and credentials that answer the
    conversation. Reasoning-style ``thinking`` blocks are ignored; only
    assistant text blocks become the summary.
    """

    base_url: str
    auth_token: str | None
    model: str
    api_key: str | None = None
    max_tokens: int | None = None
    compression_time_seconds: float = DEFAULT_COMPRESSION_TIMEOUT_SECONDS
    thinking: Literal["disabled"] | None = None
    prompt_builder: Callable[[CompressionInput], str] = build_compact_prompt
    response_formatter: Callable[[str], str] = format_cc_compact_summary
    response_observer: Callable[[Mapping[str, object]], None] | None = None
    prefix_body: Mapping[str, Any] | None = None
    prefix_headers: Mapping[str, str] | None = None

    def __post_init__(self) -> None:
        if self.max_tokens is not None and self.max_tokens <= 0:
            raise ValueError("max_tokens must be positive")
        if self.compression_time_seconds <= 0:
            raise ValueError("compression_time_seconds must be positive")

    async def compress(self, request: CompressionInput) -> CompressionOutput:
        prompt = self.prompt_builder(request)
        method = "context_only_model"
        if self.prefix_body is not None:
            try:
                response = await asyncio.to_thread(self._complete, prompt, True)
                formatted = self.response_formatter(response)
                method = "cache_prefix_model"
            except (ValueError, OSError, TimeoutError):
                # No tool loop exists here. Unsupported/unfinished prefix output
                # falls back to the existing independent transcript request.
                response = await asyncio.to_thread(self._complete, prompt)
                formatted = self.response_formatter(response)
        else:
            response = await asyncio.to_thread(self._complete, prompt)
            formatted = self.response_formatter(response)
        # The shared Compact prompt returns a plain-text summary.
        return CompressionOutput(
            content=formatted,
            metadata={
                "provider": "anthropic",
                "model": self.model,
                "method": method,
                "query_aware": False,
            },
        )

    def _complete(self, prompt: str, prefix: bool = False) -> str:
        request_body: dict[str, Any] = {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
        }
        if self.max_tokens is not None:
            request_body["max_tokens"] = self.max_tokens
        if self.thinking is not None:
            request_body["thinking"] = {"type": self.thinking}
        if prefix:
            from afu_context_compact.cc_prompt import CC_NATIVE_COMPACT_PROMPT

            # Preserve the effective cache-sensitive prefix, including thinking
            # and tool_choice. New instructions get no new cache breakpoint.
            request_body = dict(self.prefix_body or {})
            request_body["messages"] = [
                *request_body["messages"],
                {"role": "user", "content": CC_NATIVE_COMPACT_PROMPT},
            ]
            request_body["stream"] = False
        payload = json.dumps(request_body).encode()
        headers = {
            "Content-Type": "application/json",
            "anthropic-version": ANTHROPIC_VERSION,
        }
        if prefix:
            headers.update(
                {
                    k: v
                    for k, v in (self.prefix_headers or {}).items()
                    if k in {"anthropic-version", "anthropic-beta"}
                }
            )
        if self.api_key:
            headers["X-Api-Key"] = self.api_key
        elif self.auth_token:
            headers["Authorization"] = f"Bearer {self.auth_token}"
        else:
            raise ValueError("Anthropic compression credential is missing")
        request = urllib.request.Request(
            f"{self.base_url.rstrip('/').removesuffix('/v1')}/v1/messages",
            data=payload,
            headers=headers,
        )
        started = time.monotonic()
        kind = (
            "summary_prefix"
            if prefix
            else "summary_fallback"
            if self.prefix_body is not None
            else "summary"
        )
        try:
            with urllib.request.urlopen(request, timeout=self.compression_time_seconds, context=client_ssl_context()) as response:
                body: dict[str, Any] = json.load(response)
        except Exception:
            if self.response_observer is not None:
                self.response_observer(
                    {
                        "request_scope": kind,
                        "response_completed": False,
                        "elapsed_ms": int((time.monotonic() - started) * 1000),
                    }
                )
            raise
        if not isinstance(body, dict):
            raise ValueError("model response must be an object")
        if self.response_observer is not None:
            blocks = body.get("content")
            text_chars = (
                sum(
                    len(block["text"])
                    for block in blocks
                    if isinstance(block, dict)
                    and block.get("type") == "text"
                    and isinstance(block.get("text"), str)
                )
                if isinstance(blocks, list)
                else 0
            )
            reason = body.get("stop_reason")
            # expose only protocol categories and sizes, never response text.
            self.response_observer(
                {
                    "request_scope": kind,
                    "response_completed": True,
                    "elapsed_ms": int((time.monotonic() - started) * 1000),
                    "usage": usage_numbers(body.get("usage")),
                    "stop_reason": reason
                    if reason in ("end_turn", "max_tokens", "stop_sequence", "tool_use", None)
                    else "other",
                    "text_chars": text_chars,
                }
            )
        if body.get("stop_reason") == "max_tokens":
            # report only code-owned categories, never provider content.
            blocks = body.get("content")
            has_text = isinstance(blocks, list) and any(
                isinstance(block, dict)
                and block.get("type") == "text"
                and isinstance(block.get("text"), str)
                and block["text"].strip()
                for block in blocks
            )
            raise ValueError(
                "model summary exhausted output budget"
                if has_text
                else "model summary exhausted output budget without text"
            )
        # Some compatible providers omit stop_reason. When present, only a
        # finished turn is safe to activate as a replacement summary.
        if body.get("stop_reason") not in (None, "end_turn"):
            raise ValueError("model summary did not finish normally")
        content = body.get("content")
        if not isinstance(content, list):
            raise ValueError("model response has no content blocks")
        if any(
            isinstance(block, dict) and block.get("type") in {"tool_use", "server_tool_use"}
            for block in content
        ):
            raise ValueError("model summary did not finish normally")
        summary = "\n".join(
            block["text"]
            for block in content
            if isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        ).strip()
        if not summary:
            raise ValueError("model summary must be nonempty text")
        return summary


def anthropic_compressor_from_env(
    environ: Mapping[str, str] = os.environ,
) -> AnthropicMessagesCompressor | None:
    """Build the main-flow compressor when the host gateway is configured.

    Home of the Claude Code deployment: the hook process inherits the main
    flow's ANTHROPIC_* variables, so compression reuses the same model and
    credentials with no extra configuration.
    """

    base_url = environ.get("AFU_CONTEXT_UPSTREAM_URL") or environ.get("ANTHROPIC_BASE_URL")
    auth_token = environ.get("ANTHROPIC_AUTH_TOKEN")
    api_key = environ.get("ANTHROPIC_API_KEY")
    if not base_url and api_key:
        base_url = "https://api.anthropic.com"
    model = environ.get("ANTHROPIC_MODEL")
    if not (base_url and (api_key or auth_token) and model):
        return None
    thinking = environ.get("AFU_CONTEXT_COMPRESSION_THINKING", "inherit")
    if thinking not in {"inherit", "disabled"}:
        raise ValueError("AFU_CONTEXT_COMPRESSION_THINKING must be inherit or disabled")
    return AnthropicMessagesCompressor(
        base_url=base_url,
        auth_token=auth_token,
        model=model,
        api_key=api_key,
        max_tokens=int(environ.get("AFU_CONTEXT_COMPRESSION_MAX_OUTPUT_TOKENS", "4096")),
        thinking="disabled" if thinking == "disabled" else None,
        compression_time_seconds=compression_timeout_from_env(environ),
    )
