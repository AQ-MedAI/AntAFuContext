"""How the gateway reaches its upstream: proxy discovery, routing and probing.

Sources, in order: proxy variables the gateway was started with, a view a
host hook or installer recorded (network-env.json), then the operating
system's own settings (macOS System Settings; on other systems the standard
environment only). A missing environment variable never means "direct": a
host started from the Dock has no proxy variables but still uses the system
proxy.
"""
from __future__ import annotations

import asyncio
import ipaddress
import os
import re
import ssl
import subprocess
import sys
import time
from dataclasses import dataclass, field
from fnmatch import fnmatch
from urllib.parse import urlsplit

LOOPBACK_BYPASS = ("localhost", "127.0.0.1", "::1")


@dataclass(frozen=True)
class Route:
    """One way to reach the upstream. proxy is None for a direct connection."""

    proxy: str | None
    source: str  # environment | recorded | system | direct
    bypass: tuple[str, ...] = field(default=())

    @property
    def kind(self) -> str:
        if self.proxy is None:
            return "direct"
        scheme = urlsplit(self.proxy).scheme
        if scheme == "pac":
            return "pac"
        return "socks" if scheme.startswith("socks") else "http"

    def redacted(self) -> str:
        if self.proxy is None:
            return "direct"
        parts = urlsplit(self.proxy)
        host = parts.hostname or ""
        return f"{parts.scheme}://{host}{':' + str(parts.port) if parts.port else ''}"


def _bypassed(host: str, rules: tuple[str, ...]) -> bool:
    host = (host or "").lower().rstrip(".")
    for rule in rules:
        rule = rule.strip().lower()
        if not rule:
            continue
        if rule == "*":
            return True
        if rule.startswith("."):
            rule = "*" + rule
        if fnmatch(host, rule) or host == rule.lstrip("*.") or host.endswith("." + rule.lstrip("*.")):
            return True
        try:
            if ipaddress.ip_address(host) in ipaddress.ip_network(rule, strict=False):
                return True
        except ValueError:
            pass
    return False


def _env_route(environ, source: str, scheme: str) -> Route | None:
    order = ("https_proxy", "all_proxy") if scheme == "https" else ("http_proxy", "all_proxy")
    for name in order:
        value = environ.get(name) or environ.get(name.upper())
        if value:
            bypass = tuple(filter(None, (environ.get("no_proxy") or environ.get("NO_PROXY") or "").split(",")))
            if "://" not in value:
                value = "http://" + value
            return Route(value.strip(), source, bypass)
    return None


def macos_system_proxy(run=subprocess.run) -> Route | None:
    """The proxy macOS System Settings applies to HTTPS, or None (direct or unknown)."""
    if sys.platform != "darwin":
        return None
    try:
        out = run(["scutil", "--proxy"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_scutil(out)


def parse_scutil(out: str) -> Route | None:
    values, exceptions = {}, []
    in_list = False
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
                exceptions.append(m.group(1))
            continue
        m = re.match(r"(\w+)\s*:\s*(.+)", line)
        if m:
            values[m.group(1)] = m.group(2).strip()
    bypass = tuple(exceptions) + LOOPBACK_BYPASS
    if values.get("ProxyAutoConfigEnable") == "1":
        # PAC needs a JavaScript engine; never guess "direct" for it.
        return Route("pac://unsupported", "system", bypass)
    for enable, host, port, scheme in (
        ("HTTPSEnable", "HTTPSProxy", "HTTPSPort", "http"),
        ("HTTPEnable", "HTTPProxy", "HTTPPort", "http"),
        ("SOCKSEnable", "SOCKSProxy", "SOCKSPort", "socks5"),
    ):
        if values.get(enable) == "1" and values.get(host) and values.get(port):
            return Route(f"{scheme}://{values[host]}:{values[port]}", "system", bypass)
    return None


def candidate_routes(upstream: str, environ=None, recorded=None, system=macos_system_proxy) -> list[Route]:
    """Routes worth trying for upstream, best first; always ends with direct."""
    environ = os.environ if environ is None else environ
    scheme = urlsplit(upstream).scheme or "https"
    routes: list[Route] = []
    for source, values in (("environment", environ), ("recorded", recorded or {})):
        route = _env_route(values, source, scheme)
        if route and route not in routes:
            routes.append(route)
    found = system()
    if found and found.proxy not in {r.proxy for r in routes}:
        routes.append(found)
    routes.append(Route(None, "direct"))
    host = urlsplit(upstream).hostname or ""
    # A route whose bypass rules cover the upstream is a direct connection.
    return [r if r.proxy is None or not _bypassed(host, r.bypass) else Route(None, r.source) for r in routes]


def connector_for(route: Route, ssl_context):
    """aiohttp connector and per-request proxy argument for one route."""
    from aiohttp import TCPConnector
    if route.kind == "pac":
        raise ValueError("PAC is not a proxy endpoint")
    if route.kind == "socks":
        from aiohttp_socks import ProxyConnector
        # rdns: the proxy resolves the name, as a browser does through SOCKS5h.
        return ProxyConnector.from_url(route.proxy.replace("socks5h://", "socks5://"), rdns=True, ssl=ssl_context, force_close=True), None
    return TCPConnector(ssl=ssl_context, force_close=True), route.proxy if route.kind == "http" else None


def classify(error: BaseException) -> str:
    """A short, fixed reason for a failed upstream connection (no message text)."""
    import aiohttp
    try:
        from python_socks import ProxyError as SocksProxyError, ProxyTimeoutError as SocksTimeout
    except ImportError:  # pragma: no cover
        SocksProxyError = SocksTimeout = ()
    if isinstance(error, aiohttp.ClientHttpProxyError):
        return "proxy_auth_required" if error.status == 407 else "proxy_refused"
    if isinstance(error, aiohttp.ClientProxyConnectionError) or isinstance(error, SocksProxyError):
        return "proxy_unreachable"
    if isinstance(error, SocksTimeout):
        return "proxy_timeout"
    if isinstance(error, aiohttp.ClientConnectorCertificateError) or isinstance(error, ssl.SSLCertVerificationError):
        return "tls_certificate"
    if isinstance(error, (aiohttp.ClientConnectorSSLError, aiohttp.ClientSSLError, ssl.SSLError)):
        return "tls_error"
    if isinstance(error, aiohttp.ClientConnectorDNSError):
        return "dns_error"
    if isinstance(error, (asyncio.TimeoutError, TimeoutError, aiohttp.ServerTimeoutError)):
        return "connect_timeout"
    if isinstance(error, aiohttp.ClientConnectorError):
        return "connection_refused" if isinstance(getattr(error, "os_error", None), ConnectionRefusedError) else "connection_failed"
    if isinstance(error, (aiohttp.ServerDisconnectedError, aiohttp.ClientPayloadError, aiohttp.ClientConnectionResetError)):
        return "upstream_disconnected"
    return "transport_error"


@dataclass
class ProbeResult:
    route: Route
    ok: bool
    reason: str
    http_status: int | None = None
    seconds: float = 0.0

    def summary(self) -> dict:
        return {"route": self.route.redacted(), "source": self.route.source, "ok": self.ok,
                "reason": self.reason, "http_status": self.http_status, "seconds": round(self.seconds, 2)}


async def probe(upstream: str, route: Route, ssl_context=None, timeout: float = 10) -> ProbeResult:
    """Open the upstream through route with a bare GET: no credentials, no body.

    Any HTTP answer from the upstream (401, 404, 405 ...) proves the network
    path works. A 407 comes from the proxy and means it needs credentials.
    """
    import aiohttp
    if route.kind == "pac":
        return ProbeResult(route, False, "pac_unsupported")
    if ssl_context is None:
        from .local_proxy import client_ssl_context
        ssl_context = client_ssl_context()
    started = time.monotonic()
    connector, proxy = connector_for(route, ssl_context)
    try:
        async with aiohttp.ClientSession(connector=connector, trust_env=False,
                                         timeout=aiohttp.ClientTimeout(total=timeout)) as session:
            async with session.get(upstream.rstrip("/") + "/", proxy=proxy, allow_redirects=False) as response:
                status = response.status
                if status == 407:
                    return ProbeResult(route, False, "proxy_auth_required", status, time.monotonic() - started)
                return ProbeResult(route, True, "reachable", status, time.monotonic() - started)
    except Exception as error:  # noqa: BLE001 - every failure becomes a reason code
        return ProbeResult(route, False, classify(error), None, time.monotonic() - started)


async def choose_route(upstream: str, routes: list[Route], ssl_context=None, timeout: float = 10) -> tuple[ProbeResult | None, list[ProbeResult]]:
    """First working route, and every attempt (for diagnostics)."""
    attempts = []
    for route in routes:
        result = await probe(upstream, route, ssl_context, timeout)
        attempts.append(result)
        if result.ok:
            return result, attempts
    return None, attempts


def no_proxy_with_loopback(value: str | None) -> str:
    """NO_PROXY that always keeps loopback traffic (the local gateway) off the proxy."""
    entries = [e.strip() for e in (value or "").split(",") if e.strip()]
    for host in LOOPBACK_BYPASS:
        if host not in entries:
            entries.append(host)
    return ",".join(entries)
