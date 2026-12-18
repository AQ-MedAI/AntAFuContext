"""Codex hook trust records (``[hooks.state]`` in Codex's config.toml).

Codex runs a user hook only after the user trusts it. The CLI asks once; the
desktop app never asks, so an untrusted AFU hook silently never runs there.
The installer the user runs records trust for AFU's own hooks, computed the
way Codex computes it (codex-rs/hooks/src/engine/discovery.rs ``hook_hash``
and codex-rs/config/src/fingerprint.rs ``version_for_toml``):

    sha256 over the key-sorted compact JSON of
    {"event_name": <snake event>, "matcher": <only for matcher events>,
     "hooks": [<the normalized command handler>]}

Before writing, the recipe is checked against trust entries Codex itself
wrote in the same file. If any exist and none match, Codex has changed its
format: nothing is written and the user is asked to trust the hooks in Codex.
"""

from __future__ import annotations

import hashlib
import json

# HookEventName -> key label (codex-rs/hooks/src/lib.rs hook_event_key_label).
EVENTS = {
    "PreToolUse": "pre_tool_use",
    "PermissionRequest": "permission_request",
    "PostToolUse": "post_tool_use",
    "PreCompact": "pre_compact",
    "PostCompact": "post_compact",
    "SessionStart": "session_start",
    "SessionEnd": "session_end",
    "UserPromptSubmit": "user_prompt_submit",
    "SubagentStart": "subagent_start",
    "SubagentStop": "subagent_stop",
    "Stop": "stop",
}
# Events whose matcher Codex keeps (matcher_pattern_for_event); others drop it.
MATCHER_EVENTS = {
    "PreToolUse", "PermissionRequest", "PostToolUse", "SessionStart", "SessionEnd",
    "SubagentStart", "SubagentStop", "PreCompact", "PostCompact",
}
# Interrupt/SessionEnd clamp timeouts differently; AFU never uses them.
SKIP_EVENTS = {"SessionEnd", "Interrupt"}


def _sorted(value):
    if isinstance(value, dict):
        return {k: _sorted(value[k]) for k in sorted(value)}
    if isinstance(value, list):
        return [_sorted(v) for v in value]
    return value


def hook_hash(event, group, handler):
    """Codex's trusted_hash for one command handler, or None if not applicable."""
    if event not in EVENTS or event in SKIP_EVENTS or not isinstance(handler, dict):
        return None
    if handler.get("type") != "command" or not isinstance(handler.get("command"), str):
        return None
    timeout = handler.get("timeout")
    normalized = {
        "type": "command",
        "command": handler["command"],
        "timeout": max(1, timeout) if isinstance(timeout, int) and not isinstance(timeout, bool) else 600,
        "async": bool(handler.get("async", False)),
    }
    if handler.get("statusMessage") is not None:
        normalized["statusMessage"] = handler["statusMessage"]
    limit = handler.get("additionalContextLimit")
    if isinstance(limit, int) and limit != 2500 and event in ("SessionStart", "UserPromptSubmit", "SubagentStart"):
        normalized["additionalContextLimit"] = limit
    identity = {"event_name": EVENTS[event], "hooks": [normalized]}
    matcher = group.get("matcher") if isinstance(group, dict) else None
    if event in MATCHER_EVENTS and matcher is not None:
        identity["matcher"] = matcher
    payload = json.dumps(_sorted(identity), separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(payload.encode()).hexdigest()


def state_key(hooks_file, event, group_index, handler_index):
    return f"{hooks_file}:{EVENTS[event]}:{group_index}:{handler_index}"


def recipe_check(hooks_file, hooks_doc, state):
    """'verified', 'unverified' (no Codex-written entry to compare) or 'mismatch'."""
    hooks = hooks_doc.get("hooks", {}) if isinstance(hooks_doc, dict) else {}
    compared = matched = 0
    for event, groups in hooks.items():
        if event not in EVENTS or event in SKIP_EVENTS or not isinstance(groups, list):
            continue
        for gi, group in enumerate(groups):
            for hi, handler in enumerate(group.get("hooks", []) if isinstance(group, dict) else []):
                entry = state.get(state_key(hooks_file, event, gi, hi))
                trusted = entry.get("trusted_hash") if isinstance(entry, dict) else None
                expected = hook_hash(event, group, handler)
                if not isinstance(trusted, str) or expected is None:
                    continue
                compared += 1
                matched += trusted == expected
    if not compared:
        return "unverified"
    return "verified" if matched else "mismatch"


def owned_entries(hooks_file, hooks_doc, owned_group, events):
    """{state key: hash} for AFU's own group in each event."""
    entries = {}
    hooks = hooks_doc.get("hooks", {})
    for event in events:
        for gi, group in enumerate(hooks.get(event, [])):
            if group != owned_group:
                continue
            for hi, handler in enumerate(group.get("hooks", [])):
                value = hook_hash(event, group, handler)
                if value:
                    entries[state_key(hooks_file, event, gi, hi)] = value
    return entries


def state_table(config):
    hooks = config.get("hooks")
    state = hooks.get("state") if isinstance(hooks, dict) else None
    return state if isinstance(state, dict) else {}


def _placed(config, key, value):
    """Codex (TOML 1.0) reads the entry, and AFU can read the file again."""
    import tomllib
    import tomlkit
    try:
        text = tomlkit.dumps(config)
        tomlkit.parse(text)
        return tomllib.loads(text)["hooks"]["state"][key]["trusted_hash"] == value
    except Exception:
        return False


def _try(config, key, value, how):
    """Apply one way of writing the entry to config; True when the file stays valid."""
    import tomlkit
    try:
        state = config["hooks"]["state"]
        if how == "existing":
            state[key]["trusted_hash"] = value
        else:
            entry = tomlkit.table()
            entry["trusted_hash"] = value
            state[key] = entry
    except Exception:
        return False
    return _placed(config, key, value)


def add(config, entries):
    """Record trust; other fields of an existing entry (e.g. enabled) are kept.

    Returns the entries actually recorded. A new entry is its own
    ``[hooks.state."key"]`` table. Codex's config may spell hook state with
    dotted keys or split ``[hooks.state.*]`` tables around other tables;
    tomlkit can then place a new table where Codex reads a duplicate key.
    Each entry is first written to a copy and kept only if the file still
    parses with the entry where Codex looks for it; otherwise it is not
    written and the user trusts the hook in Codex.
    """
    import tomlkit

    if not isinstance(config, tomlkit.TOMLDocument):
        # A plain mapping (the user layer Codex's app-server returns): Codex
        # itself lays the table out, so every entry can be recorded.
        state = config.setdefault("hooks", {}).setdefault("state", {})
        for key, value in entries.items():
            entry = state.get(key)
            if not isinstance(entry, dict):
                entry = state[key] = {}
            entry["trusted_hash"] = value
        return dict(entries)
    recorded = {}
    for key, value in entries.items():
        trial = tomlkit.parse(tomlkit.dumps(config))
        _ensure_state(trial)
        how = "existing" if key in trial["hooks"]["state"] else "table"
        if _try(trial, key, value, how):
            _ensure_state(config)
            if _try(config, key, value, how):
                recorded[key] = value
    return recorded


def _ensure_state(config):
    import tomlkit
    if "hooks" not in config:
        config["hooks"] = tomlkit.table()
    if "state" not in config["hooks"]:
        config["hooks"]["state"] = tomlkit.table()


def drop(config, entries):
    """Remove only trust AFU wrote that is still unchanged; tidy empty tables.

    Works on a tomlkit document and on a plain mapping alike.
    """
    state = state_table(config)
    for key, value in entries.items():
        entry = state.get(key)
        if isinstance(entry, dict) and entry.get("trusted_hash") == value:
            del entry["trusted_hash"]
            if not entry:
                del state[key]
    hooks = config.get("hooks")
    if isinstance(hooks, dict) and "state" in hooks and not hooks["state"]:
        del hooks["state"]
    if "hooks" in config and isinstance(config["hooks"], dict) and not config["hooks"]:
        del config["hooks"]


def status(hooks_file, hooks_doc, config, owned_group, events):
    """'trusted', 'needs_review' (trusted for an older hook) or 'not_trusted'."""
    entries = owned_entries(hooks_file, hooks_doc, owned_group, events)
    if not entries:
        return "unknown"
    state = state_table(config)
    result = "trusted"
    for key, value in entries.items():
        entry = state.get(key)
        trusted = entry.get("trusted_hash") if isinstance(entry, dict) else None
        if trusted is None:
            return "not_trusted"
        if trusted != value:
            result = "needs_review"
    return result
