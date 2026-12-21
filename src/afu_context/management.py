"""Unified lifecycle facade; native gateways retain their ownership semantics."""

from __future__ import annotations

import argparse
import os
import json
import uuid
import sys
import hashlib
from pathlib import Path

from . import native_install as native
from .diagnostics import HOSTS, build_info, npm_package_spec, snapshot, state_root


def linux_startup_status(location, configured, host):
    if not sys.platform.startswith("linux"):
        return {}
    record = native.read(location / "autostart.json") if configured else {}
    state = "not_installed" if not configured else "manual"
    if record:
        try:
            matches = Path(record["path"]).read_text() == record["content"]
        except (OSError, KeyError, TypeError, ValueError):
            matches = False
        state = "registration_recorded" if matches else "registration_file_changed_or_missing"
    help_text = (
        "A matching systemd service file and registration receipt exist; current enablement and login/reboot recovery are not verified by status."
        if state == "registration_recorded" else
        "Autostart registration needs reconciliation; do not assume login/reboot recovery."
        if record else
        f"No login/reboot recovery is registered. Before using the host after reboot, rerun your install command with --no-autostart (example: afuctx install {host} --no-autostart), preserving its --config-dir/--state and other options."
        if configured else "Not installed."
    )
    return {"startup": {"mode": state, "manager": "systemd" if record else None,
                        "manager_state": "not_probed", "help": help_text}}


def codex_hook_trust(receipt):
    """Whether Codex will run AFU's hooks: 'trusted', 'needs_review', 'not_trusted' or 'unknown'.

    Codex silently skips untrusted hooks (and the desktop app never asks), so
    after a reboot without a login service nothing would restart the gateway.
    The entry is compared with the hash Codex computes for the current hook.
    """
    from . import codex_trust
    try:
        hooks_file = Path(receipt["hooks_file"])
        hooks = native.read(hooks_file)
        config = native.read(Path(receipt["directory"]) / "config.toml")
    except (OSError, ValueError, KeyError, TypeError):
        return "unknown"
    results = [
        codex_trust.status(str(hooks_file), hooks, config, native.owned_hook(receipt, event), (event,))
        for event in ("SessionStart", "UserPromptSubmit")
    ]
    for value in ("unknown", "not_trusted", "needs_review"):
        if value in results:
            return value
    return "trusted"


def startup_status(location, receipt, host):
    """How the gateway comes back after login/reboot."""
    record = native.read(location / "autostart.json")
    mode = receipt.get("startup") or ("service" if record else "hooks")
    trust = codex_hook_trust(receipt) if host == "codex" else "not_required"
    if mode == "service":
        help_text = "Login service registered; host session hooks also restart the gateway."
    elif host == "codex" and trust != "trusted":
        help_text = ("AFU hooks are not trusted in Codex, so Codex (including the desktop app) skips them and "
                     "the gateway would not restart after a reboot. Open `codex` in a terminal once and choose "
                     "to trust the hooks (or run /hooks).")
    else:
        help_text = "No login service; the gateway starts with each new host session."
    return {"startup_mode": mode, "hook_trust": trust, "startup_help": help_text}


def gateway_process(location):
    """Whether the gateway process exists when its health probe is unavailable.

    Host sandboxes (Codex runs shell commands in one) may block loopback
    connections, so a failed probe alone does not mean the gateway stopped.
    """
    import os
    try:
        pid = int((location / "pid").read_text())
    except (OSError, ValueError):
        return "not_running"
    if pid <= 0:
        return "not_running"
    try:
        if os.name == "nt":
            from .platform_runtime import process_alive
            return "running" if process_alive(pid) else "not_running"
        os.kill(pid, 0)
    except ProcessLookupError:
        return "not_running"
    except PermissionError:
        return "running"  # Exists; the sandbox only forbids signalling it.
    except OSError:
        return "unknown"
    return "running"


def native_location(root, host, config_dir=None):
    directory, default = native.default_paths(host, config_dir)
    pointer = root / "integrations" / (default.name + ".json")
    name = native.read(pointer).get("location", default.name)
    if not isinstance(name, str) or "/" in name or "\\" in name or name in (".", ".."):
        raise ValueError("invalid_state")
    return directory, root / "native" / name, pointer


def install_status(host, *, root=None, config_dir=None):
    root = Path(root) if root else state_root()
    if host in ("pi", "dsh"):
        receipt = native.read(root / "integrations" / f"{host}.json")
        autoload = receipt.get("autoload") if not receipt.get("removed") else None
        return {
            "host": host,
            "installed": bool(receipt) and not receipt.get("removed", False),
            # Autoload installs run inside the normal host command; launcher
            # installs are started through afu. Report the one actually used.
            **({"mode": "host", "launch": host if host == "pi" else "dsh --profile PROFILE",
                "registrations": sorted(autoload)} if autoload else
               {"mode": "host", "launch": "dsh --profile PROFILE", "registrations": []} if receipt.get("plugin_runtime") else
               {"mode": "launcher", "launch": f"afuctx {host} -- <host arguments>"}),
            "installed_build": receipt.get("build"),
            "installed_version": receipt.get("version"),
            **({"host_version": receipt["host_version"]} if receipt.get("host_version") else {}),
            "service_health": "host_owned",
            "configured_window": receipt.get("window"),
            "configured_ratio": receipt.get("ratio"),
            "paused": bool(receipt.get("paused")) and not receipt.get("removed", False),
        }
    directory, location, _ = native_location(root, host, config_dir)
    receipt = native.read(location / "install.json")
    configured = bool(receipt) and not receipt.get("removed", False)
    health = {}
    if configured:
        try:
            health = native.health_info(native.read(location / "service.json"))
        except (OSError, ValueError):
            pass
    return {
        "host": host,
        "installed": configured,
        "paused": configured and (location / "paused").exists(),
        "mode": "native",
        "healthy": health.get("service") == "afu-native-1",
        **({"gateway_process": gateway_process(location)} if configured and not health else {}),
        **linux_startup_status(location, configured, host),
        **(startup_status(location, receipt, host) if configured else {}),
        "network_proxy_recorded": bool(native.read(location / "network-env.json")) if configured else False,
        "running": {
            k: health[k]
            for k in ("version", "build", "pid", "compression_enabled")
            if k in health
        },
        "installed_build": receipt.get("build"),
        "installed_version": receipt.get("version"),
        "model_windows": health.get("model_windows", []),
        "window_mode": "explicit" if native.read(location / "service.json").get("window") else "provider_auto",
        "configured_window": native.read(location / "service.json").get("window"),
        "ratio_mode": "auto" if native.read(location / "service.json").get("ratio") is None else "explicit",
        "configured_ratio": native.read(location / "service.json").get("ratio"),
        "window_help": "If provider metadata is unavailable, run afuctx install HOST --context-window TOKENS",
    }


def report(host=None, *, root=None, config_dir=None, events=None, truncated=False):
    """Installations and sessions. events: already-read events (the dashboard reads them once)."""
    result = snapshot(root) if events is None else snapshot(root, events=events, truncated=truncated)
    result["pending_upgrades"] = len(list(((Path(root) if root else state_root()) / "native").glob("*/upgrade-pending.json")))
    result["installations"] = []
    for name in [host] if host else HOSTS:
        try:
            result["installations"].append(
                install_status(name, root=root, config_dir=config_dir)
            )
        except (OSError, ValueError, TypeError, KeyError):
            result["installations"].append(
                {
                    "host": name,
                    "installed": False,
                    "diagnostic_error": "invalid_installation_record",
                }
            )
    if host:
        result["sessions"] = [s for s in result["sessions"] if s["host"] == host]
        result["runtimes"] = [r for r in result["runtimes"] if r.get("host") == host]
    for r in result["runtimes"]:
        r["matches_disk"] = r.get("build") == result["disk"]["build"]
        # Last event is historical evidence, never a process health assertion.
        r["health"] = "historical_observation"
    return result


SHORTCUT_MARKER = "# Managed by AntAFuContext; removed by `afuctx remove`."
LEGACY_SHORTCUT_MARKERS = ("# Managed by AFU Context;",)


def _is_owned_shortcut_text(text):
    return SHORTCUT_MARKER.split(";")[0] in text or any(m in text for m in LEGACY_SHORTCUT_MARKERS)


SHORTCUT_NAMES = ("afuctx", "afuctx-admin")
# Names used before 0.1.12; removed on upgrade when AFU wrote them.
LEGACY_SHORTCUT_NAMES = ("afu", "afu-ctx-admin")


def _shortcut_folder():
    import os
    if os.name == "nt":
        return None  # The shortcuts are sh scripts; Windows uses the in-session commands.
    return Path.home() / ".local" / "bin"


def _on_path(folder):
    import os
    return any(Path(p).expanduser() == folder for p in os.environ.get("PATH", "").split(os.pathsep) if p)


def install_shortcut(state):
    """Put short commands in ~/.local/bin: `afuctx-admin` (dashboard) and `afuctx` (status, dashboard, help).

    The folder is created when missing (new Linux machines, servers and
    containers have none). Shell startup files are never edited: when the
    folder is not on PATH the result says so and the installer prints how to
    add it. A command the user owns (not written by AFU) is never replaced.
    They run this runtime's management CLI with the same state directory.
    install/upgrade/remove are not offered: they must run from the npm
    package so the runtime itself can be replaced.

    Returns None on Windows, otherwise {"folder", "on_path", "written",
    "kept_existing"}.
    """
    import shlex
    folder = _shortcut_folder()
    if folder is None:
        return None
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError:
        return {"folder": str(folder), "on_path": False, "written": [], "kept_existing": [], "error": "folder_unavailable"}
    py = shlex.join([sys.executable, "-m", "afu_context.local_cli"])
    st = shlex.quote(str(state))
    texts = {
        "afuctx-admin": ("#!/bin/sh\n" + SHORTCUT_MARKER + "\n"
                         + f'exec {py} ui --state {st} "$@"\n'),
        "afuctx": ("#!/bin/sh\n" + SHORTCUT_MARKER + "\n"
                   + 'case "$1" in\n'
                   + f'  status) shift; exec {py} status "$@" --state {st} ;;\n'
                   + f'  repair) shift; exec {py} repair "$@" --state {st} ;;\n'
                   + f'  gc) shift; exec {py} gc "$@" --state {st} ;;\n'
                   + f'  off|on|doctor) a="$1"; shift; exec {py} "$a" "$@" --state {st} ;;\n'
                   + f'  dashboard|ui|admin) shift; exec {py} ui --state {st} "$@" ;;\n'
                   + f'  -v|--version|version) exec {py} version ;;\n'
                   + f'  -h|--help|help) exec {py} help ;;\n'
                   # These replace the runtime itself, so they run from the npm package.
                   # The public registry: a mirror may still serve an older release.
                   + '  install|upgrade|update|remove)\n'
                   + '     exec npx --yes --registry=https://registry.npmjs.org ' + npm_package_spec() + ' "$@" ;;\n'
                   + "esac\n"
                   + f'exec {py} status --brief --state {st} "$@"\n'),
    }
    written, kept = [], []
    for name, text in texts.items():
        path = folder / name
        try:
            if path.is_symlink() or (path.exists() and not _is_owned_shortcut_text(path.read_text(encoding="utf-8", errors="replace"))):
                kept.append(name)
                continue
            native.atomic(path, text)
            path.chmod(0o755)
            written.append(name)
        except OSError:
            continue
    for name in LEGACY_SHORTCUT_NAMES:
        _remove_owned_shortcut(folder / name)
    return {"folder": str(folder), "on_path": _on_path(folder), "written": written, "kept_existing": kept}


def _remove_owned_shortcut(path):
    try:
        if path.is_file() and not path.is_symlink() and _is_owned_shortcut_text(path.read_text(encoding="utf-8", errors="replace")):
            path.unlink()
            return True
    except OSError:
        pass
    return False


def active_native_integrations(root):
    """Claude/Codex integrations in this state directory, whatever their config dir."""
    active = []
    for pointer in sorted((Path(root) / "integrations").glob("*.json")):
        name = native.read(pointer).get("location")
        if not isinstance(name, str) or "/" in name or "\\" in name:
            continue
        receipt = native.read(Path(root) / "native" / name / "install.json")
        if receipt and not receipt.get("removed") and receipt.get("host") in ("claude", "codex"):
            active.append(receipt["host"])
    return active


def active_integrations(root):
    """Every host still installed in this state directory (Claude, Codex, Pi, DSH)."""
    active = active_native_integrations(root)
    for host in ("pi", "dsh"):
        try:
            record = native.read(Path(root) / "integrations" / f"{host}.json")
        except (OSError, ValueError):
            continue
        if record and not record.get("removed"):
            active.append(host)
    return active


def shortcut_notes(shortcut):
    """What the installer says about the afuctx command (nothing on Windows)."""
    if not isinstance(shortcut, dict):
        return []
    notes = []
    folder = shortcut.get("folder", "~/.local/bin")
    if shortcut.get("kept_existing"):
        notes.append(f"{', '.join(shortcut['kept_existing'])} in {folder} belongs to another program and was left "
                     f"unchanged; use npx {npm_package_spec()} instead")
    if "afuctx" not in shortcut.get("written", []):
        return notes
    if shortcut.get("on_path"):
        notes.append("open the dashboard any time with: afuctx dashboard   (status: afuctx status, help: afuctx --help)")
    else:
        notes.append(f"afuctx was placed in {folder}, which is not on PATH. Add "
                     'export PATH="$HOME/.local/bin:$PATH" to ~/.bashrc or ~/.zshrc and open a new terminal; '
                     f"until then use npx {npm_package_spec()}")
    return notes


def remove_shortcut():
    removed = False
    for name in (*SHORTCUT_NAMES, *LEGACY_SHORTCUT_NAMES):
        removed = _remove_owned_shortcut(Path.home() / ".local" / "bin" / name) or removed
    return removed


def install_notices(host, result):
    notes = []
    if result.get("startup") == "hooks":
        notes.append("login autostart was refused by system policy; the gateway now starts with each new "
                     f"{host} session instead. No reinstall is needed after reboot.")
    if host == "codex" and result.get("hook_trust") in ("recorded", "recorded_unverified"):
        notes.append("trusted AFU's two Codex hooks (SessionStart, UserPromptSubmit) for you, so the desktop app "
                     "and the CLI run them without a prompt; afuctx remove codex withdraws that trust.")
    if host == "codex" and result.get("hook_trust_required"):
        notes.append("ACTION NEEDED: AFU could not trust its Codex hooks automatically. Open `codex` in a "
                     "terminal once and choose \"Trust all and continue\" (or run /hooks). Until then Codex, "
                     "including the desktop app, skips them and the gateway is not restarted after a reboot.")
    if result.get("network_route"):
        notes.append(f"model server reachable via {result['network_route']}")
    if result.get("network_hint"):
        notes.append(result["network_hint"])
    if result.get("system_proxy_hint"):
        notes.append(result["system_proxy_hint"] + "; `afuctx doctor` checks this again")
    notes.extend(shortcut_notes(result.get("shortcut")))
    if result.get("status_command"):
        notes.append(f"check compaction inside {host} with {result['status_command']}"
                     + (f"; open the dashboard with {result['ui_command']}" if result.get("ui_command") else ""))
    rebound = result.get("rebound_sessions")
    if isinstance(rebound, dict) and rebound.get("rebound"):
        notes.append(f"{rebound['rebound']} codex conversation(s) created by AFU 0.1.2 can be resumed again")
    if isinstance(rebound, dict) and rebound.get("deferred"):
        notes.append(f"{rebound['deferred']} codex conversation(s) in use were left as is; rerun this command after closing them")
    return notes


def validate_policy(window, ratio):
    if window is not None and (type(window) is not int or window < 1):
        raise ValueError("invalid_context_window")
    if ratio is not None and not 0 < ratio < 1:
        raise ValueError("invalid_trigger_ratio")


def _tokens(value):
    if not value:
        return "?"
    return f"{value / 1000:.1f}K" if value < 1_000_000 else f"{value / 1_000_000:.2f}M"


STAGE_TEXT = {
    "summary_applied": "compaction applied",
    "summary_ready": "summary ready, not applied yet",
    "request_observed": "connected, below threshold",
    "no_request_evidence": "no requests seen",
}


MATCH_SKIP_TEXT = {
    "anchor_not_found": "this history no longer contains what it covers (branch or rewind)",
    "anchor_in_current_turn": "it reaches into the current turn",
    "low_overlap": "too few messages match it",
    "content_changed": "messages it covers were rewritten",
    "request_prefix_mismatch": "this history does not match it",
    "host_prepared_unused": "it did not fit; summarized on the spot",
}


def session_line(s):
    """One short, model-friendly line for a session (used by slash commands)."""
    context, threshold = s.get("latest_input_tokens"), s.get("threshold")
    estimated = False
    if s.get("estimated_input_tokens") and not context:
        # No provider count yet (first turn still in flight). Byte-based
        # estimates are far too high for histories with encrypted reasoning
        # or tool definitions, so a provider count always wins once known.
        context, estimated = s["estimated_input_tokens"], True
    stage = STAGE_TEXT.get(s["stage"], s["stage"])
    if s["stage"] == "request_observed" and context and threshold and context >= threshold:
        last = s.get("last_summary") or {}
        if last.get("event") == "summary_started":
            stage = "threshold reached, summarizing"
        elif last.get("event") == "summary_skipped" and last.get("reason") == "no_safe_history_prefix":
            stage = "threshold reached, but this history cannot be compacted safely"
        elif last.get("event") == "summary_skipped" and last.get("reason") == "manual_window_required":
            stage = "model window not known yet (learned from the host status bar); or set --context-window"
        elif last.get("event") == "summary_skipped" and last.get("reason") in MATCH_SKIP_TEXT:
            stage = "summary ready, but " + MATCH_SKIP_TEXT[last["reason"]]
        elif last.get("event") == "summary_discarded" and last.get("reason") == "unmatched":
            stage = "summary did not fit several requests and was dropped; preparing a new one"
        elif last.get("event") == "summary_failed" and last.get("reason") != "summary_cancelled":
            stage = "threshold reached, last summary failed" + (f" (HTTP {last['http_status']})" if last.get("http_status") else "")
        else:
            stage = "threshold reached, summary pending"
    shown = ("~" if estimated else "") + _tokens(context)
    parts = [f"{s['host']} {s['id'][:8]}: {stage}",
             f"context {shown} / threshold {_tokens(threshold)}" if threshold else
             f"context {shown}; threshold not known yet (model window not reported yet)"]
    if context and threshold:
        parts[-1] += f" ({context / threshold:.0%})" if context < threshold * 10 else " (>1000%)"
    parts.append(f"compactions applied {s['applications']}")
    last = s.get("last_request") or {}
    reason = last.get("reason") if last and not last.get("ok") else None
    if reason in NETWORK_HINTS and s.get("recent_transport_errors", 0) >= 1:
        parts.append(NETWORK_HINTS[reason].replace("repair codex", "repair " + s["host"]))
    elif s.get("recent_transport_errors", 0) >= 2:
        parts.append("upstream unreachable: " + NETWORK_HINTS["transport_error"].replace("codex", s["host"]))
    elif last and not last.get("ok"):
        parts.append("last request failed" + (f" (HTTP {last['http_status']})" if last.get("http_status") else ""))
    return "; ".join(parts)


REPAIR_HINT = "run: afuctx doctor (or afuctx repair codex --network); afuctx off sends the host straight to the model meanwhile"
NETWORK_HINTS = {
    "pac_unsupported": "AFU cannot evaluate macOS PAC; set HTTPS_PROXY to an approved HTTP or SOCKS proxy and " + REPAIR_HINT,
    "proxy_unreachable": "proxy not reachable; check that your proxy app is running, then " + REPAIR_HINT,
    "proxy_timeout": "proxy did not answer in time; " + REPAIR_HINT,
    "proxy_auth_required": "the proxy asks for a login (HTTP 407); put user:password in HTTPS_PROXY or allow this app in the proxy",
    "proxy_refused": "the proxy refused the connection; " + REPAIR_HINT,
    "dns_error": "the model server name could not be resolved (DNS); " + REPAIR_HINT,
    "tls_certificate": "the model server certificate was not trusted; set SSL_CERT_FILE to your company CA if you use one",
    "tls_error": "TLS handshake with the model server failed; " + REPAIR_HINT,
    "connect_timeout": "connecting to the model server timed out; " + REPAIR_HINT,
    "connection_refused": "the model server refused the connection; " + REPAIR_HINT,
    "connection_failed": "could not connect to the model server; " + REPAIR_HINT,
    "upstream_disconnected": "the model server closed the connection mid-reply; retry, or " + REPAIR_HINT,
    "transport_error": REPAIR_HINT,
}


def _age_seconds(stamp, reference):
    from datetime import datetime
    try:
        return (datetime.fromisoformat(reference) - datetime.fromisoformat(stamp)).total_seconds()
    except (TypeError, ValueError):
        return 0 if stamp == reference else 1e9


def brief(result, *, session=None, limit=3):
    lines = []
    for install in result["installations"]:
        if not install.get("installed"):
            lines.append(f"{install['host']}: not installed")
            continue
        # Inside a host sandbox the loopback health probe can be blocked, so a
        # failed probe is reported as "not reachable", not as "stopped".
        state = ("PAUSED (direct to the model; afuctx on resumes)" if install.get("paused")
                 else "running" if install.get("healthy") or install.get("gateway_process") == "running"
                 else "host-owned" if install.get("mode") == "host" else "gateway not running")
        version = (install.get("running") or {}).get("version") or install.get("installed_version")
        line = f"{install['host']}: installed{' ' + version if version else ''}, {state}"
        if install.get("host_version"):
            line += f" ({install['host']} {install['host_version']})"
        if install.get("startup_mode") == "hooks":
            line += ", starts with host sessions"
        if install.get("hook_trust") in ("not_trusted", "needs_review"):
            line += "; ACTION NEEDED: open `codex` in a terminal and trust the AFU hooks"
        lines.append(line)
    sessions = result["sessions"]
    if session is not None and not session.strip():
        session = None  # Host did not provide its id: fall back to recent sessions.
    if session:
        from .local_proxy import session_tag

        wanted = session_tag(session)
        # One host conversation can map to several records: side requests
        # with another system prompt or tool set, and one record per gateway
        # generation (an upgrade starts a new one). Pick the main chat of the
        # newest generation: among records seen in the last few minutes the
        # one with the most requests, otherwise the most recent.
        # Gateway hosts tag records with host_session; Pi and DSH log the same
        # tag as the session itself.
        matching = [s for s in sessions if s.get("host_session") == wanted
                    or (s.get("host") in ("pi", "dsh") and s.get("id") == wanted)]
        if matching:
            newest = max(s["last_seen"] for s in matching)
            recent = [s for s in matching if _age_seconds(s["last_seen"], newest) <= 300]
            sessions = [max(recent, key=lambda s: (s["requests"], s["last_seen"]))]
        else:
            sessions = []
        if not sessions:
            lines.append("this session: no AFU requests recorded yet")
    for s in sessions[:limit]:
        lines.append(("this session: " if session else "") + session_line(s))
    if not result["sessions"] and not session:
        lines.append("no sessions recorded yet")
    return "\n".join(lines)


def repair_network(root, host, config_dir=None, *, location=None):
    """Re-discover the route to the model for an installed gateway and verify it.

    Only a route that answered is recorded; the running gateway picks it up on
    its next request (no restart, no other session touched). Running it again
    with the same network leaves the same record.
    """
    directory, found, _ = native_location(root, host, config_dir)
    location = location or found
    receipt = native.read(location / "install.json")
    if not receipt or receipt.get("removed"):
        return {"status": "not_installed", "host": host}
    config = native.read(location / "service.json")
    upstream = config["upstream"]
    recorded = native.read(location / "network-env.json")
    current = dict(os.environ)
    if host == "codex":
        current = {**native.dotenv(Path(directory) / ".env"), **current}
    check = native.verify_network(upstream, recorded, environ=current)
    result = {"host": host, "upstream": native.upstream_label(upstream), "attempts": check["attempts"]}
    if check["status"] != "reachable":
        return {**result, "status": "failed", "reason": check["reason"], "hint": check["hint"],
                "changed": False}
    route = check["route"]
    from .network_route import no_proxy_with_loopback
    record = {k: v for k, v in (recorded or {}).items() if not k.lower().endswith("_proxy")}
    if route["route"] != "direct":
        # Store the verified route exactly as probed (with credentials when the
        # environment supplied them): the gateway reads this file.
        source = current if route["source"] == "environment" else recorded if route["source"] == "recorded" else {}
        proxy = next((source.get(k) for k in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy") if source.get(k)), None)
        if proxy is None:
            proxy = route["route"]
        record["HTTPS_PROXY"] = proxy
        record["NO_PROXY"] = no_proxy_with_loopback(record.get("NO_PROXY") or current.get("NO_PROXY") or current.get("no_proxy"))
        record["AFU_VERIFIED"] = "1"
        record.pop("AFU_DIRECT", None)
    else:
        record["AFU_DIRECT"] = "1"
        record.pop("AFU_VERIFIED", None)
    changed = record != recorded
    if changed:
        native.write(location / "network-env.json", record)
    health = native.health_info(config)
    return {**result, "status": "repaired", "route": route["route"], "source": route["source"],
            "changed": changed, "gateway_running": bool(health),
            "next": "send a message in " + host + "; the gateway uses this route from its next request"}


def repair_text(result):
    if result["status"] == "not_installed":
        return f"AFU is not installed for {result['host']}."
    lines = [f"{result['host']}: checking {result['upstream']}"]
    for a in result["attempts"]:
        lines.append(f"  {a['route']} ({a['source']}): " + ("ok" if a["ok"] else a["reason"]))
    if result["status"] == "repaired":
        lines.append(f"route verified: {result['route']}" + ("" if result["changed"] else " (already in use)"))
        lines.append("gateway " + ("running; " if result["gateway_running"] else "not running yet; it starts with your next host session; ") + result["next"])
    else:
        lines.append(f"not repaired: {result['reason']}. {result['hint']}")
        lines.append("Nothing was changed.")
    return "\n".join(lines)


def installed_hosts(root, *, problems=None):
    """Hosts installed in this state directory with where they live.

    A record that cannot be read (owned by another user after a `sudo` run,
    or damaged) is skipped and, when `problems` is a list, reported there as
    (host, path, reason) so callers can say so instead of crashing or
    treating the host as not installed.
    """
    found = []

    def read(host, path):
        try:
            return native.read(path)
        except PermissionError:
            reason = "permission_denied"
        except (OSError, ValueError):
            reason = "unreadable"
        if problems is not None:
            problems.append((host, path, reason))
        return None

    for host in ("claude", "codex"):
        for pointer in sorted((root / "integrations").glob(f"{host}-*.json")) or []:
            name = (read(host, pointer) or {}).get("location")
            if isinstance(name, str) and "/" not in name and "\\" not in name:
                receipt = read(host, root / "native" / name / "install.json")
                if receipt and not receipt.get("removed") and receipt.get("host") == host:
                    found.append((host, root / "native" / name))
    for host in ("pi", "dsh"):
        record = read(host, root / "integrations" / f"{host}.json")
        if record and not record.get("removed"):
            found.append((host, root / "integrations" / f"{host}.json"))
    return found


def foreign_state_files(root):
    """AFU's own records in this state directory owned by another user."""
    if not hasattr(os, "getuid"):
        return []  # Windows: ownership is checked through ACLs elsewhere.
    mine, found = os.getuid(), []
    for pattern in ("integrations/*.json", "native/*/install.json", "native/*/service.json"):
        for path in sorted(Path(root).glob(pattern)):
            try:
                if not path.is_symlink() and path.stat().st_uid != mine:
                    found.append(path)
            except OSError:
                continue
    return found


def state_fix_command(root):
    """The command that gives this state directory back to the current user."""
    root = Path(root)
    try:
        shown = "~/" + str(root.relative_to(Path.home()))
    except ValueError:
        shown = str(root)
    return f'sudo chown -R "$(id -u):$(id -g)" {shown}'


def unreadable_detail(root, path, reason):
    """Why a state file cannot be read and how to fix it (relative path, no file content)."""
    try:
        where = str(Path(path).relative_to(root))
    except ValueError:
        where = Path(path).name
    if reason != "permission_denied":
        return f"{where} is damaged and cannot be read; run the install command for this host again"
    try:
        owner = Path(path).stat().st_uid
    except OSError:
        owner = None
    mine = os.getuid() if hasattr(os, "getuid") else None
    whose = (f": owned by uid {owner}, you are uid {mine}" if owner is not None and mine is not None and owner != mine
             else "")
    return (f"{where} is not readable{whose}. This usually follows running afuctx, npx or a host under sudo. "
            f"Fix: {state_fix_command(root)}")


def pause(root, host=None, *, resume=False):
    """afuctx off / on: route hosts straight to their models, or through AFU again.

    Nothing is uninstalled while paused: receipts, hooks, runtime, logs and
    summaries stay. Claude Code / Codex get their routing keys from before
    install back (pause_locked); Pi and DSH adapters pass every request
    through unchanged while their record says paused.
    """
    from .upgrade_transaction import recover_all
    results = []
    problems = []
    targets = [(h, where) for h, where in installed_hosts(root, problems=problems) if host in (None, h)]
    for name, where in targets:
        if name in ("claude", "codex"):
            recover_all(root, host=name)
            with native.lock(root / "integrations"), native.lock(where):
                outcome = native.resume_locked(where) if resume else native.pause_locked(where)
        else:
            with native.lock(root / "integrations"):
                record = native.read(where)
                was = bool(record.get("paused"))
                record["paused"] = not resume
                if resume:
                    record.pop("paused_at", None)
                else:
                    record.setdefault("paused_at", __import__("time").time())
                native.write(where, record)
            outcome = ({"resumed": was} if resume else {"paused": True, **({"already_paused": True} if was else {})})
            outcome.setdefault("settings_conflicts_preserved", [])
        results.append({"host": name, **outcome})
    # A host whose record cannot be read is neither paused nor resumed; say so
    # rather than leaving it out as if it were not installed.
    for name, path, reason in problems:
        if host in (None, name) and not any(r["host"] == name for r in results):
            results.append({"host": name, "error": reason, "detail": unreadable_detail(root, path, reason)})
    return results


def pause_text(results, resume):
    if not results:
        return "AFU is not installed" + ("" if resume else "; nothing to pause.")
    lines = []
    for r in results:
        if r.get("error"):
            lines.append(f"{r['host']}: not changed: {r['detail']}")
            continue
        if resume:
            state = "routed through AFU again" if r.get("resumed") else "was not paused"
        else:
            state = "already paused" if r.get("already_paused") else "paused: the host now talks to its model directly"
        lines.append(f"{r['host']}: {state}")
        if r.get("settings_conflicts_preserved"):
            lines.append("  left unchanged (you edited them): " + ", ".join(r["settings_conflicts_preserved"]))
    lines.append("Open a new host session to use it." if resume else
                 "Sessions already running keep working. Resume with: afuctx on")
    return "\n".join(lines)


def main(argv):
    p = argparse.ArgumentParser(prog="afuctx")
    p.add_argument("action", choices=["install", "upgrade", "status", "remove", "gc", "repair", "off", "on", "doctor"])
    p.add_argument("host", nargs="?", choices=HOSTS)
    p.add_argument("--json", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--state", type=Path, help="AFU management state root")
    p.add_argument("--config-dir")
    p.add_argument("--upstream")
    p.add_argument("--context-window", type=lambda x: None if x == "auto" else int(x), default=argparse.SUPPRESS)
    p.add_argument("--ratio", type=lambda x: None if x == "auto" else float(x), default=argparse.SUPPRESS)
    p.add_argument("--auth", choices=["chatgpt", "api-key"], default=None)
    p.add_argument(
        "--no-autostart", action="store_true", help="start without registering an OS user service; rerun after reboot"
    )
    p.add_argument("--brief", action="store_true", help="short per-session status (used by /afuctx:status)")
    p.add_argument("--session", help="host session id to report (with --brief)")
    p.add_argument("--network", action="store_true", help="repair: find and verify the proxy route to the model again")
    args = p.parse_args(argv)
    if args.action in ("off", "on"):
        root = (args.state or state_root()).expanduser().resolve()
        try:
            results = pause(root, args.host, resume=args.action == "on")
        except (OSError, ValueError) as error:
            print(f"AFU {args.action} failed: {error}", file=sys.stderr)
            return 1
        print(json.dumps(results, indent=2) if args.json else pause_text(results, args.action == "on"))
        return 1 if any(r.get("error") for r in results) else 0
    if args.action == "doctor":
        from .doctor import doctor, doctor_text
        root = (args.state or state_root()).expanduser().resolve()
        report_ = doctor(root, args.host)
        print(json.dumps(report_, indent=2) if args.json else doctor_text(report_))
        return 0 if report_["status"] in ("ok", "fixed") else 1
    if args.action == "repair":
        if args.host not in ("claude", "codex") or not args.network:
            p.error("usage: afuctx repair codex|claude --network")
        root = (args.state or state_root()).expanduser().resolve()
        result = repair_network(root, args.host, args.config_dir)
        print(json.dumps(result, indent=2) if args.json else repair_text(result))
        return 0 if result["status"] == "repaired" else 1
    if args.action not in ("status", "gc") and not args.host:
        p.error("install/remove requires a host")
    root = (args.state or state_root()).expanduser().resolve()
    phase = "recovery"
    try:
        prefix=Path(sys.prefix)
        if args.action in ("install", "upgrade") and native.read(prefix/"afu-ready.json").get("cache_protocol")==1:
            native.write(prefix.parent/".owners"/(hashlib.sha256(str(root).encode()).hexdigest()+".json"), {"state":str(root)})
        from .upgrade_transaction import recover_all
        if args.action in ("install", "upgrade", "remove"):
            recover_all(root, host=args.host, directory=Path(args.config_dir).expanduser().resolve() if args.config_dir else (native.default_paths(args.host, None)[0] if args.host in ("claude", "codex") else None))
        phase = args.action
        if args.action == "status":
            result = report(args.host, root=root, config_dir=args.config_dir)
        elif args.action == "gc":
            from .garbage_collect import collect
            result={"dry_run":args.dry_run,"entries":collect(root,dry_run=args.dry_run)}
        elif args.host in ("pi", "dsh"):
            from .local_cli import install_root

            file = root / "integrations" / f"{args.host}.json"
            with native.lock(root / "integrations"):
                if args.action in ("install", "upgrade"):
                    if not (
                        install_root() / f"src/afu_host_integrations/{args.host}/dist/index.js"
                    ).is_file():
                        raise ValueError("missing_adapter")
                    previous = native.read(file)
                    window = getattr(args, "context_window", previous.get("window"))
                    ratio = getattr(args, "ratio", previous.get("ratio"))
                    validate_policy(window, ratio)
                    native.write(
                        file,
                        {
                            "host": args.host,
                            "mode": "launcher",
                            "removed": False,
                            "window": window, "ratio": ratio,
                            # A paused integration stays paused across an update.
                            **({"paused": True} if previous.get("paused") and not previous.get("removed") else {}),
                            **build_info(),
                        },
                    )
                else:
                    previous = native.read(file)
                    native.write(file, {**previous, "host": args.host, "removed": True, "paused": False})
            result = install_status(args.host, root=root)
            result["existing_sessions"] = "unchanged"
            if args.action in ("install", "upgrade"):
                result["shortcut"] = install_shortcut(root)
            elif not active_integrations(root):
                result["shortcut_removed"] = remove_shortcut()
        else:
            directory, location, pointer = native_location(
                root, args.host, args.config_dir
            )
            if args.action in ("install", "upgrade"):
                with native.lock(root / "integrations"):
                    directory, location, pointer = native_location(
                        root, args.host, args.config_dir
                    )
                    receipt = native.read(location / "install.json")
                    old_config = native.read(location / "service.json") if receipt else {}
                    window = getattr(args, "context_window", old_config.get("window"))
                    ratio = getattr(args, "ratio", old_config.get("ratio"))
                    validate_policy(window, ratio)
                    previous = None
                    changed = receipt and not receipt.get("removed") and (
                        receipt.get("build") != build_info()["build"] or args.action == "upgrade"
                        or (args.auth is not None and args.auth != old_config.get("auth"))
                        or window != old_config.get("window") or ratio != old_config.get("ratio")
                        or (args.upstream is not None and args.upstream != old_config.get("upstream"))
                    )
                    if changed:
                        previous = location
                    # A paused integration stays paused across an update: route
                    # through AFU only for the upgrade transaction, then pause
                    # the new generation again.
                    was_paused = bool(receipt) and not receipt.get("removed") and (location / "paused").exists()
                    if was_paused:
                        with native.lock(location):
                            native.resume_locked(location, start_gateway=False)
                    if changed or receipt.get("removed"):
                        location = location.with_name(
                            location.name.split("-generation-")[0] + "-generation-" + uuid.uuid4().hex[:12]
                        )
                    result = native.install(
                        args.host, directory, location,
                        upstream=args.upstream or (old_config.get("upstream") if previous else None),
                        window=window, ratio=ratio, auth=args.auth or old_config.get("auth") or (
                            "api-key" if any(isinstance(c.get("installed"), dict) and c["installed"].get("env_key") for c in receipt.get("changes", []) if c.get("keys") == ["model_providers", "afu_native"]) else "chatgpt"
                        ),
                        autostart=not args.no_autostart, previous_root=previous, management_pointer=pointer,
                    )
                    if was_paused:
                        with native.lock(location):
                            native.pause_locked(location, reason="kept_after_update")
                        result["paused"] = True
                    result.update(upgraded=bool(previous), existing_sessions="unchanged", new_sessions="new_generation" if previous else "current_generation")
                    result["shortcut"] = install_shortcut(root)
                    if args.host == "codex":
                        from .codex_sessions import rebind
                        try:
                            result["rebound_sessions"] = rebind(directory)
                        except (OSError, ValueError):
                            result["rebound_sessions"] = "deferred"

            else:
                # The ready-summary cache belongs to the profile across upgrades.
                # Select and remove the current generation under the install lock.
                with native.lock(root / "integrations"):
                    _, location, _ = native_location(root, args.host, args.config_dir)
                    if (location / "install.json").exists():
                        with native.lock(location):
                            result = native.remove_locked(location)
                        if not active_integrations(root):
                            result["shortcut_removed"] = remove_shortcut()
                    else:
                        result = {"removed": True, "already_absent": True}
        if args.action in ("install", "upgrade"):
            try:
                from .garbage_collect import collect
                result["cleanup"] = collect(root, dry_run=False)
            except (OSError, ValueError):
                result["cleanup"] = "deferred"
        if args.action == "status" and args.brief and not args.json:
            print(brief(result, session=args.session))
        elif args.json or args.action != "status":
            print(json.dumps(result, indent=2))
            if args.action in ("install", "upgrade") and not args.json:
                for line in install_notices(args.host, result):
                    print("AFU: " + line, file=sys.stderr)
        else:
            print(f"AFU {result['disk']['version']}  build {result['disk']['build']}")
            for install in result["installations"]:
                version = (install.get("running") or {}).get("version") or install.get("installed_version")
                print(
                    f"{install['host']}: installed={install.get('installed')}"
                    + (" PAUSED (afuctx on resumes)" if install.get("paused") else "")
                    + (f" version={version}" if install.get("installed") and version else "")
                    + f" mode={install.get('mode', 'unknown')} healthy={install.get('healthy', 'host-owned')}"
                )
                if install.get("startup"):
                    print("  Startup: " + install["startup"]["mode"])
                    print("  " + install["startup"]["help"])
                elif install.get("startup_mode"):
                    trust = "" if install.get("hook_trust") in (None, "not_required") else f" (hooks {install['hook_trust']})"
                    print("  Startup: " + install["startup_mode"] + trust)
                    print("  " + install["startup_help"])
                if install.get("window_mode"):
                    print("  Window: " + install["window_mode"] + " " + str(install.get("configured_window") or "provider metadata"))
                    for item in install.get("model_windows", []):
                        print("  Model window: " + json.dumps(item))
                    if any(item.get("status") == "manual_window_required" for item in install.get("model_windows", [])):
                        print("  " + install["window_help"].replace("HOST", install["host"]))
                if install.get("launch"):
                    print("  Launch: " + install["launch"])
                if install.get("running"):
                    print("  Running: " + json.dumps(install["running"]))
            for s in result["sessions"]:
                print("  " + session_line(s) + f"; requests {s['requests']}, summaries {s['summaries']}")
            print(
                "Evidence covers retained logs only; healthy does not prove summary application. Dashboard: afuctx dashboard"
            )
        return 0
    except Exception as error:
        from .management_errors import diagnostic
        result = diagnostic(error, phase)
        log = root / "logs" / "management-error.json"
        try:
            native.write(log, result)
            result["log_path"] = str(log)
        except OSError:
            result["log_unavailable"] = True
        print(json.dumps(result))
        return 1
