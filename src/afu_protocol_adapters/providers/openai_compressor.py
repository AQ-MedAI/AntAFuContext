"""OpenAI-compatible model client for the shared Compact compression prompt."""

from __future__ import annotations

import asyncio
import json
import os
import urllib.request
from .tls import client_ssl_context
from afu_context_compact.cc_prompt import format_cc_compact_summary
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from afu_context_compact import (
    CompressionInput,
    CompressionOutput,
    build_compact_prompt,
)

DEFAULT_COMPRESSION_TIMEOUT_SECONDS = 25.0
TIMEOUT_ENV = "AFU_CONTEXT_COMPRESSION_TIMEOUT_SECONDS"


@dataclass(frozen=True)
class OpenAICompatibleCompressor:
    """SummaryCompressor backed by any OpenAI chat/completions endpoint."""

    base_url: str
    api_key: str
    model: str
    compression_time_seconds: float = DEFAULT_COMPRESSION_TIMEOUT_SECONDS
    prompt_builder: Callable[[CompressionInput], str] = build_compact_prompt
    response_formatter: Callable[[str], str] = format_cc_compact_summary

    def __post_init__(self) -> None:
        if self.compression_time_seconds <= 0:
            raise ValueError("compression_time_seconds must be positive")

    async def compress(self, request: CompressionInput) -> CompressionOutput:
        prompt = self.prompt_builder(request)
        response = await asyncio.to_thread(self._complete, prompt)
        # The shared Compact prompt returns a text summary, not checkpoint JSON.
        return CompressionOutput(
            content=self.response_formatter(response),
            metadata={
                "provider": "openai-compatible",
                "model": self.model,
                "method": "context_only_model",
                "query_aware": False,
            },
        )

    def _complete(self, prompt: str, source_item_ids: list[str] | None = None, observation_id: str | None = None) -> str:
        payload = json.dumps(
            {
                **({"afu_source_item_ids": source_item_ids} if source_item_ids is not None else {}),
                **({"afu_summary_id": observation_id} if observation_id is not None else {}),
                "model": self.model,
                "messages": [{"role": "user", "content": prompt}],
            }
        ).encode()
        request = urllib.request.Request(
            f"{self.base_url.rstrip('/')}/chat/completions",
            data=payload,
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(request, timeout=self.compression_time_seconds, context=client_ssl_context()) as response:
            body: dict[str, Any] = json.load(response)
        if not isinstance(body, dict):
            raise ValueError("model response must be an object")
        choices = body.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ValueError("model response has no valid choice")
        choice = choices[0]
        # Some compatible providers omit finish_reason. When present, only a
        # normal text completion is safe to activate as a replacement summary.
        if choice.get("finish_reason") not in (None, "stop"):
            raise ValueError("model summary did not finish normally")
        message = choice.get("message")
        if not isinstance(message, dict) or message.get("refusal") or message.get("tool_calls"):
            raise ValueError("model response is not a completed text summary")
        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("model summary must be nonempty text")
        return content.strip()


def compression_timeout_from_env(
    environ: Mapping[str, str] = os.environ,
    default: float = DEFAULT_COMPRESSION_TIMEOUT_SECONDS,
) -> float:
    """Resolve the model-call timeout, kept below the host hook timeout."""

    raw = environ.get(TIMEOUT_ENV)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{TIMEOUT_ENV} must be a number of seconds") from exc
    if value <= 0:
        raise ValueError(f"{TIMEOUT_ENV} must be positive")
    return value


def model_compressor_from_env(
    environ: Mapping[str, str] = os.environ,
) -> OpenAICompatibleCompressor | None:
    """Build the model compressor only when the endpoint is fully configured.

    Returns None so callers keep the local extractive baseline when any of
    OPENAI_BASE_URL, OPENAI_API_KEY or OPENAI_MODEL is unset.
    """

    base_url = environ.get("OPENAI_BASE_URL")
    api_key = environ.get("OPENAI_API_KEY")
    model = environ.get("OPENAI_MODEL")
    if not (base_url and api_key and model):
        return None
    return OpenAICompatibleCompressor(
        base_url=base_url,
        api_key=api_key,
        model=model,
        compression_time_seconds=compression_timeout_from_env(environ),
    )
