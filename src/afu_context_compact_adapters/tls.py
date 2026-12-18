"""Compatibility alias for afu_protocol_adapters.providers.tls."""
import importlib
import sys
sys.modules[__name__] = importlib.import_module("afu_protocol_adapters.providers.tls")
