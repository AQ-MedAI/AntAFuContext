"""Compatibility alias for afu_protocol_adapters.shared.common."""
import importlib
import sys
sys.modules[__name__] = importlib.import_module("afu_protocol_adapters.shared.common")
