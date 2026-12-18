"""Operator-configured model windows; estimates are not provider token counts."""

from __future__ import annotations

import hashlib
import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path


def default_trigger_ratio(window: int | None, *, platform: str | None = None) -> float:
    """50% for windows of 1M tokens or more, 60% below, on every platform."""
    return 0.5 if window is not None and window >= 1_000_000 else 0.6


def trigger_ratio(
    environ: Mapping[str, str] = os.environ, *, window: int | None = None
) -> float:
    """Use platform defaults unless a valid explicit override is present."""
    default = default_trigger_ratio(window)
    try:
        ratio = float(environ.get("AFU_CONTEXT_CC_TRIGGER_RATIO", str(default)))
    except (ValueError, TypeError, OverflowError):
        return default
    # Also rejects NaN and infinities without allowing a broken Stop hook.
    return ratio if 0 < ratio < 1 else default


def model_window(
    model: str, environ: Mapping[str, str] = os.environ, *, session_id: str | None = None
) -> int | None:
    observed = observed_window(model, session_id, environ)
    if observed is not None:
        return observed
    windows = json.loads(environ.get("AFU_CONTEXT_MODEL_WINDOWS", "{}"))
    if not isinstance(windows, dict):
        raise ValueError("AFU_CONTEXT_MODEL_WINDOWS must be a JSON object")
    value = windows.get(model)
    if value is None:
        # CC strips [1m] on the wire. Resolve the explicitly configured alias;
        # never infer capacity merely from the suffix. Exact entries win.
        alias = model[:-4] if model.endswith("[1m]") else model + "[1m]"
        value = windows.get(alias)
    if value is None:
        # A global value is an explicit operator-supplied minimum across models.
        value = environ.get("AFU_CONTEXT_CC_TOKEN_BUDGET")
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError("model window must be a positive integer")
    window = int(value)
    if window <= 0:
        raise ValueError("model window must be positive")
    return window


def observed_window(model: str, session: str | None, environ: Mapping[str, str]) -> int | None:
    if not session or not environ.get("AFU_CONTEXT_PROXY_STATE_PATH"):
        return None
    state = Path(environ["AFU_CONTEXT_PROXY_STATE_PATH"])
    digest = hashlib.sha256(session.encode()).hexdigest()
    try:
        data = json.loads(state.with_name(f"{state.name}.window-{digest}.json").read_text())
        observed_path = state.with_name(f"{state.name}.model-{digest}.json")
        observed = json.loads(observed_path.read_text()) if observed_path.exists() else {}
        # CC may strip [1m] from the wire ID. The capacity comes from CC's
        # latest actual window, never from guessing the meaning of that suffix.
        if (
            data.get("session_id") != session
            or str(data.get("model", "")).removesuffix("[1m]") != model.removesuffix("[1m]")
            or (
                observed.get("model")
                and str(observed["model"]).removesuffix("[1m]") != model.removesuffix("[1m]")
            )
        ):
            return None
        window = data.get("window")
        return window if type(window) is int and window > 0 else None
    except (OSError, ValueError, TypeError, AttributeError):
        return None
