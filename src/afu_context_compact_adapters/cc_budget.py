"""Compatibility alias for afu_protocol_adapters.claude.budget."""
import importlib
import sys
sys.modules[__name__] = importlib.import_module("afu_protocol_adapters.claude.budget")
