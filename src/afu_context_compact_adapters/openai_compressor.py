"""Compatibility alias for afu_protocol_adapters.providers.openai_compressor."""
import importlib
import sys
sys.modules[__name__] = importlib.import_module("afu_protocol_adapters.providers.openai_compressor")
