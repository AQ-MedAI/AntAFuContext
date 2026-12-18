"""Public Pi/DSH worker factory: explicit provider config, no internal identity."""

from afu_context_compact.timeouts import SUMMARY_TIMEOUT_SECONDS
import os
from afu_protocol_adapters.claude.budget import default_trigger_ratio
import secrets
from pathlib import Path
from afu_context.compact import build_default_plugin
from afu_protocol_adapters.providers.model_compressor import model_compressor_from_env


def create_plugin():
    # Host callbacks resolve model and credentials in the host process, never
    # from a separately configured summary provider.
    bridge = os.environ.get("AFU_HOST_SUMMARY_URL")
    if bridge:
        from urllib.parse import urlsplit
        from afu_protocol_adapters.providers.openai_compressor import OpenAICompatibleCompressor
        u = urlsplit(bridge)
        # this callback only accepts an authenticated loopback endpoint.
        if u.scheme != "http" or u.hostname != "127.0.0.1" or u.username or u.password or u.query or u.fragment:
            raise ValueError("invalid host summary bridge")
        # Only the private loopback bridge receives source IDs, never a provider.
        import asyncio
        from afu_context_compact import CompressionOutput
        from afu_context_compact.cc_prompt import format_cc_compact_summary
        from afu_context_compact.prompt import build_prefix_compact_prompt

        class HostPrefixCompressor(OpenAICompatibleCompressor):
            async def compress(self, request):
                # Consolidation has no native source range; retain its explicit prompt.
                # Only native host entries can be located in host history.
                # Retained historical queries are synthetic copies that the
                # previous summary already covers.
                ids = [
                    item.id for item in request.items
                    if item.metadata.get("compact_retained_historical_query") is not True
                    and item.placeholder is None
                ]
                prompt = build_prefix_compact_prompt(request) if ids else self.prompt_builder(request)
                observation_id = secrets.token_hex(12)
                text = await asyncio.to_thread(self._complete, prompt, ids, observation_id)
                return CompressionOutput(content=format_cc_compact_summary(text), metadata={"observation_id": observation_id})

        compressor = HostPrefixCompressor(bridge, os.environ["AFU_HOST_SUMMARY_TOKEN"], "host-selected", SUMMARY_TIMEOUT_SECONDS)
    else:
        compressor = model_compressor_from_env()
    if compressor is None:
        raise ValueError(
            "Set OPENAI_BASE_URL, OPENAI_API_KEY, OPENAI_MODEL or ANTHROPIC_* for the summary model"
        )
    state = Path(
        os.environ.get("AFU_STATE_DIR", Path.home() / ".local/share/afu-context")
    )
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    window = int(os.environ.get("AFU_CONTEXT_WINDOW", "200000"))
    ratio = float(
        os.environ.get("AFU_TRIGGER_RATIO", str(default_trigger_ratio(window)))
    )
    if window < 1 or not 0 < ratio < 1:
        raise ValueError("invalid window or ratio")
    return build_default_plugin(
        compressor=compressor,
        state_path=state / "compact.sqlite",
        trigger_tokens=int(window * ratio),
        tool_result_max_chars=None,
    )
