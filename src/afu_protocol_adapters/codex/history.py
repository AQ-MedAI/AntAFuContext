"""responses completed-history boundary."""
from afu_protocol_adapters.shared.history import safe_prefix as _safe_prefix


def safe_prefix(items: list[dict]) -> list[dict]:
    return _safe_prefix(items, "responses")
