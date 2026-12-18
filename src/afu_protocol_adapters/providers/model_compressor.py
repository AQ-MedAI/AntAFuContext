"""Resolve the SummaryCompressor for runtime integration from the environment."""

from __future__ import annotations

import os
from collections.abc import Mapping

from afu_protocol_adapters.providers.anthropic_compressor import (
    AnthropicMessagesCompressor,
    anthropic_compressor_from_env,
)
from afu_protocol_adapters.providers.openai_compressor import (
    OpenAICompatibleCompressor,
)
from afu_protocol_adapters.providers.openai_compressor import (
    model_compressor_from_env as openai_model_compressor_from_env,
)


def model_compressor_from_env(
    environ: Mapping[str, str] = os.environ,
) -> OpenAICompatibleCompressor | AnthropicMessagesCompressor | None:
    """Pick the model compressor: explicit OPENAI_* first, main flow second.

    ``OPENAI_BASE_URL``/``OPENAI_API_KEY``/``OPENAI_MODEL`` configure an
    explicit OpenAI-protocol compression endpoint. Otherwise the host main
    flow's ``ANTHROPIC_*`` gateway variables are reused, so compression runs
    on the same model that answers the conversation. With neither configured
    the caller keeps the local extractive baseline.
    """

    return openai_model_compressor_from_env(environ) or anthropic_compressor_from_env(environ)
