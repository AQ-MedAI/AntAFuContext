"""afuctx doctor: check host -> AFU gateway -> model, fix what AFU can, say what the user must do.

Each check returns ok, fixed, action_needed, unknown or failed, with one plain
sentence. Nothing outside AFU's own state is changed: system settings, proxy
apps and shell startup files are only reported on.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

from . import native_install as native

LOOPBACK_NAMES = ("127.0.0.1", "localhost")


def system_proxy_loopback(run=subprocess.run, platform=sys.platform):
    """Whether the macOS system proxy sends requests to 127.0.0.1 through the proxy.

    Reads the raw ExceptionsList (network_route adds loopback to it for the
    gateway's own requests; hosts get no such help). Returns (status, detail).
    """
    if platform != "darwin":
        return "ok", "no system proxy settings to check on this platform (environment variables are checked)"
    try:
        out = run(["scutil", "--proxy"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return "unknown", "could not read the system proxy settings"
    return classify_scutil(out)


def classify_scutil(out):
    values, exceptions, in_list = {}, [], False
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("ExceptionsList"):
            in_list = True
            continue
        if in_list:
            if line == "}":
                in_list = False
                continue
            m = re.match(r"\d+\s*:\s*(\S+)", line)
            if m:
                exceptions.append(m.group(1).lower())
            continue
        m = re.match(r"(\w+)\s*:\s*(.+)", line)
        if m:
            values[m.group(1)] = m.group(2).strip()
    advice = ("add 127.0.0.1 and localhost to the bypass/exception list of your proxy app "
              ", so the host reaches AFU directly")
    if values.get("ProxyAutoConfigEnable") == "1":
        return "unknown", "the system uses a proxy auto-config (PAC) file that AFU cannot evaluate; if hosts keep reconnecting, " + advice
    enabled = [name for name, flag in (("HTTP", "HTTPEnable"), ("HTTPS", "HTTPSEnable"), ("SOCKS", "SOCKSEnable"))
               if values.get(flag) == "1"]
    if not enabled:
        return "ok", "no system proxy is enabled"
    missing = [name for name in LOOPBACK_NAMES if not _covered(name, exceptions)]
    if not missing:
        return "ok", "the system proxy exempts 127.0.0.1 and localhost"
    return "action_needed", f"the system {'/'.join(enabled)} proxy does not exempt {' and '.join(missing)}: " + advice


def _covered(name, exceptions):
    for rule in exceptions:
        if rule == name or rule == "*":
            return True
        if rule.startswith("*.") and name.endswith(rule[1:]):
            return True
        if name == "127.0.0.1" and re.fullmatch(r"127\.(?:\d+|\*)\.(?:\d+|\*)\.(?:\d+|\*)(?:/\d+)?|127\.0\.0\.0/8", rule):
            return True
    return False


def gateway_reachable(config, environ):
    """Request the gateway's health the way a host would (with its proxy variables)."""
    import urllib.request
    try:
        url = native.url(config) + "/_afu/health"
    except (KeyError, TypeError):
        return False, "no gateway address recorded"
    proxies = {}
    for key, value in environ.items():
        name = key.lower()
        if not value or name not in ("http_proxy", "https_proxy", "all_proxy"):
            continue
        # urllib speaks HTTP proxies only; a SOCKS proxy variable is covered by
        # the proxy-variable check above, not simulated here.
        if not value.lower().startswith(("http://", "https://")):
            continue
        for scheme in (("http", "https") if name == "all_proxy" else (name.split("_")[0],)):
            proxies.setdefault(scheme, value)
    no_proxy = environ.get("NO_PROXY") or environ.get("no_proxy") or ""
    if any(name in no_proxy for name in LOOPBACK_NAMES) or "*" in no_proxy:
        proxies = {}
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler(proxies))
        with opener.open(url, timeout=5) as response:
            return response.status == 200, f"HTTP {response.status}"
    except Exception as error:  # noqa: BLE001 - any failure is the answer
        return False, type(error).__name__


def check(status, name, detail, **extra):
    return {"check": name, "status": status, "detail": detail, **extra}


def native_checks(root, host, location, directory):
    from .management import NETWORK_HINTS, repair_network, startup_status
    checks = []
    receipt = native.read(location / "install.json")
    config = native.read(location / "service.json")
    environ = dict(os.environ)
    if host == "codex":
        environ = {**native.dotenv(Path(directory) / ".env"), **environ}
    if (location / "paused").exists():
        checks.append(check("action_needed", "paused", "AFU is paused for this host (afuctx off); run afuctx on to use it again"))
        return checks
    # Leftover upgrade.
    if (location / "upgrade-pending.json").exists():
        from .upgrade_transaction import recover_all
        recover_all(root, host=host)
        checks.append(check("fixed", "upgrade", "finished an interrupted upgrade"))
    # 1. host -> gateway
    hint = native.loopback_bypass_hint(environ)
    checks.append(check("action_needed" if hint else "ok", "host_proxy_variables",
                        hint or "proxy variables leave the local gateway direct (or none are set)"))
    status, detail = system_proxy_loopback()
    checks.append(check(status, "system_proxy", detail))
    # 2. gateway itself
    healthy = bool(native.health_info(config))
    if not healthy:
        try:
            native.start(location)
            healthy = bool(native.health_info(config))
        except (OSError, ValueError, subprocess.SubprocessError):
            healthy = False
        checks.append(check("fixed" if healthy else "failed", "gateway",
                            "gateway was not running; started it" if healthy else
                            "gateway could not be started; run the install command again"))
    else:
        checks.append(check("ok", "gateway", "gateway is running"))
    if healthy:
        reachable, why = gateway_reachable(config, environ)
        checks.append(check("ok" if reachable else "action_needed", "host_to_gateway",
                            "the gateway answers requests made the way the host makes them" if reachable else
                            f"the gateway does not answer a request made with the host's proxy settings ({why}); "
                            "exempt 127.0.0.1 and localhost from the proxy"))
    if host == "codex":
        startup = startup_status(location, receipt, host)
        trust = startup.get("hook_trust")
        if trust in ("not_trusted", "needs_review"):
            checks.append(check("action_needed", "hook_trust",
                                "Codex has not trusted AFU's hooks: open `codex` in a terminal once and trust them"))
        elif trust:
            checks.append(check("ok", "hook_trust", "Codex trusts AFU's hooks"))
    if receipt.get("startup") == "hooks":
        checks.append(check("ok", "autostart", "login autostart was refused by system policy; host sessions start the gateway"))
    # 3. gateway -> model
    repaired = repair_network(root, host)
    if repaired.get("status") == "repaired":
        checks.append(check("fixed" if repaired.get("changed") else "ok", "model_route",
                            f"the model service is reachable via {repaired['route']}" +
                            (" (route updated)" if repaired.get("changed") else "")))
    else:
        reason = repaired.get("reason", "unknown")
        checks.append(check("failed", "model_route",
                            f"the model service is not reachable ({reason}). " + (repaired.get("hint") or NETWORK_HINTS.get(reason, "")),
                            reason=reason))
    return checks


def recent_problems(root, host):
    from .diagnostics import snapshot
    sessions = [s for s in snapshot(root)["sessions"] if s["host"] == host]
    if not sessions:
        return []
    latest = sessions[0]
    errors = latest.get("recent_transport_errors", 0)
    last = latest.get("last_request") or {}
    if errors:
        return [check("action_needed", "recent_requests",
                      f"the last {errors} request(s) of the latest session could not reach the model"
                      + (f" ({last.get('reason')})" if last.get("reason") else ""))]
    if last and not last.get("ok"):
        return [check("unknown", "recent_requests", "the latest request failed"
                      + (f" (HTTP {last['http_status']})" if last.get("http_status") else ""))]
    return []


def doctor(root, host=None):
    from .management import foreign_state_files, installed_hosts, native_location, unreadable_detail
    hosts = []
    problems = []
    for name, where in installed_hosts(root, problems=problems):
        if host not in (None, name):
            continue
        try:
            if name in ("claude", "codex"):
                directory, location, _ = native_location(root, name)
                checks = native_checks(root, name, where, directory)
                checks += recent_problems(root, name)
            else:
                record = native.read(where)
                checks = [check("action_needed", "paused", "AFU is paused for this host (afuctx off); run afuctx on to use it again")
                          if record.get("paused") else
                          check("ok", "integration", f"{name} loads AFU inside the host; it talks to the model itself")]
        except PermissionError as error:
            path = Path(error.filename) if getattr(error, "filename", None) else where
            checks = [check("failed", "state_file", unreadable_detail(root, path, "permission_denied"),
                            reason="permission_denied")]
        hosts.append({"host": name, "checks": checks, "status": worst(c["status"] for c in checks)})
    for name, path, reason in problems:
        if host not in (None, name):
            continue
        entry = next((h for h in hosts if h["host"] == name), None)
        if entry is None:
            entry = {"host": name, "checks": []}
            hosts.append(entry)
        entry["checks"].append(check("failed", "state_file", unreadable_detail(root, path, reason), reason=reason))
        entry["status"] = worst(c["status"] for c in entry["checks"])
    # Readable today, but owned by another user (root after a sudo run): the
    # next write fails. Report it once, with the same fix.
    foreign = [f for f in foreign_state_files(root) if f not in {p for _, p, _ in problems}]
    if foreign:
        shown = ", ".join(str(f.relative_to(root)) for f in foreign[:3]) + (" and more" if len(foreign) > 3 else "")
        from .management import state_fix_command
        hosts.append({"host": "state", "status": "failed", "checks": [check(
            "failed", "state_owner",
            f"owned by another user (usually after a sudo run), so AFU cannot update them: {shown}. "
            f"Fix: {state_fix_command(root)}")]})
    status = worst(h["status"] for h in hosts) if hosts else "not_installed"
    return {"status": status, "hosts": hosts,
            "next": NEXT.get(status, "")}


ORDER = ("ok", "fixed", "unknown", "action_needed", "failed")
NEXT = {
    "ok": "Everything AFU can check works.",
    "fixed": "AFU fixed what it could; open a new host session.",
    "unknown": "Some settings could not be checked; see above.",
    "action_needed": "Follow the steps above. If a host cannot work meanwhile, `afuctx off` sends it straight to its model; `afuctx on` resumes.",
    "failed": "AFU cannot reach the model right now. `afuctx off` sends the hosts straight to their models until this is fixed; `afuctx on` resumes.",
    "not_installed": "AFU is not installed.",
}


def worst(statuses):
    found = list(statuses)
    return max(found, key=ORDER.index) if found else "ok"


def doctor_text(report):
    marks = {"ok": "ok  ", "fixed": "FIX ", "unknown": "??  ", "action_needed": "TODO", "failed": "FAIL"}
    lines = []
    for h in report["hosts"]:
        lines.append(f"{h['host']}:")
        for c in h["checks"]:
            lines.append(f"  [{marks[c['status']]}] {c['detail']}")
    lines.append(report["next"])
    return "\n".join(lines)
