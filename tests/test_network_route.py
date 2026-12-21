"""Gateway routing through system and recorded proxies, with real TLS and real proxy protocols.

The upstream is an HTTPS server on a .invalid name that only the test
proxies can reach (they map the name to 127.0.0.1); a direct connection
fails DNS. The HTTP proxy speaks CONNECT, the SOCKS5 proxy speaks SOCKS5
(and refuses CONNECT), so each route is tested with its real protocol.
"""
import asyncio
import json
import os
import socket
import ssl
import struct
import subprocess
import sys

import aiohttp
import pytest
from aiohttp import web

from afu_context import network_route as nr
from afu_context.local_proxy import LocalProxy

HOST = "model.afu-test.invalid"
posix = pytest.mark.skipif(os.name == "nt", reason="openssl test CA on POSIX")


@pytest.fixture(scope="module")
def tls(tmp_path_factory):
    d = tmp_path_factory.mktemp("tls")
    run = lambda *a: subprocess.run(["openssl", *a], cwd=d, check=True, capture_output=True)
    run("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=AFU test CA",
        "-keyout", "ca.key", "-out", "ca.pem", "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign")
    (d / "ext.cnf").write_text(f"subjectAltName=DNS:{HOST}\nextendedKeyUsage=serverAuth\n")
    run("req", "-newkey", "rsa:2048", "-nodes", "-subj", f"/CN={HOST}", "-keyout", "server.key", "-out", "server.csr")
    run("x509", "-req", "-in", "server.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial", "-days", "2", "-out", "server.pem", "-extfile", "ext.cnf")
    return d


async def start_upstream(tls):
    async def responses(request):
        await request.read()
        return web.json_response({"id": "r", "status": "completed", "output": [],
                                  "usage": {"input_tokens": 10, "output_tokens": 1}})

    app = web.Application()
    app.router.add_post("/v1/responses", responses)
    app.router.add_post("/v1/messages", responses)
    async def missing(request):
        return web.Response(status=404)

    app.router.add_get("/v1/", missing)
    runner = web.AppRunner(app)
    await runner.setup()
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.load_cert_chain(tls / "server.pem", tls / "server.key")
    site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=ctx)
    await site.start()
    return runner, site._server.sockets[0].getsockname()[1]


async def pipe(reader, writer):
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except (ConnectionError, asyncio.CancelledError):
        pass
    finally:
        writer.close()


async def start_http_proxy(port, counter, require_auth=False):
    async def handle(reader, writer):
        head = (await reader.readuntil(b"\r\n\r\n")).decode()
        if not head.startswith("CONNECT "):
            writer.close()
            return
        if require_auth and "proxy-authorization" not in head.lower():
            writer.write(b"HTTP/1.1 407 Proxy Authentication Required\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
            writer.close()
            return
        counter["connect"] += 1
        target = head.split()[1]
        assert target == f"{HOST}:{port}"
        r2, w2 = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        await writer.drain()
        await asyncio.gather(pipe(reader, w2), pipe(r2, writer))

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


async def start_socks5(port, counter):
    async def handle(reader, writer):
        first = await reader.readexactly(1)
        if first != b"\x05":  # an HTTP CONNECT (b"C") is refused: the test hits real SOCKS
            counter["refused_non_socks"] += 1
            writer.close()
            return
        n = (await reader.readexactly(1))[0]
        await reader.readexactly(n)
        writer.write(b"\x05\x00")
        ver, cmd, _, atyp = await reader.readexactly(4)
        assert atyp == 3, "remote DNS (domain name) expected"
        name = (await reader.readexactly((await reader.readexactly(1))[0])).decode()
        (target_port,) = struct.unpack(">H", await reader.readexactly(2))
        assert name == HOST and target_port == port
        counter["socks"] += 1
        r2, w2 = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"\x05\x00\x00\x01" + bytes(4) + b"\x00\x00")
        await writer.drain()
        await asyncio.gather(pipe(reader, w2), pipe(r2, writer))

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


async def send(proxy):
    async with aiohttp.ClientSession(trust_env=False) as client:
        async with client.post(proxy.url + "/responses", json={"model": "m", "input": [{"role": "user", "content": "hi"}]}) as r:
            await r.read()
            return r.status


@pytest.fixture
def clean_env(monkeypatch, tls):
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SSL_CERT_FILE", str(tls / "ca.pem"))


@posix
@pytest.mark.parametrize("kind", ["http", "socks5"])
async def test_system_proxy_is_used_on_the_first_request(monkeypatch, tls, clean_env, kind):
    """No proxy variables at all, only the macOS system setting: the first request succeeds."""
    runner, port = await start_upstream(tls)
    counter = {"connect": 0, "socks": 0, "refused_non_socks": 0}
    server, pport = await (start_http_proxy(port, counter) if kind == "http" else start_socks5(port, counter))
    monkeypatch.setattr(LocalProxy, "system_proxy", lambda self: nr.Route(f"{kind}://127.0.0.1:{pport}", "system"))
    proxy = await LocalProxy(f"https://{HOST}:{port}/v1", "responses", 200).start()
    try:
        assert await send(proxy) == 200
        assert counter["connect" if kind == "http" else "socks"] == 1
    finally:
        await proxy.close(); server.close(); await runner.cleanup()


@posix
async def test_route_follows_a_proxy_port_change_without_restart(monkeypatch, tls, clean_env):
    runner, port = await start_upstream(tls)
    counter = {"connect": 0}
    first, p1 = await start_http_proxy(port, counter)
    second, p2 = await start_http_proxy(port, counter)
    current = {"route": nr.Route(f"http://127.0.0.1:{p1}", "system")}
    monkeypatch.setattr(LocalProxy, "system_proxy", lambda self: current["route"])
    proxy = await LocalProxy(f"https://{HOST}:{port}/v1", "responses", 200).start()
    try:
        assert await send(proxy) == 200
        first.close()
        current["route"] = nr.Route(f"http://127.0.0.1:{p2}", "system")
        assert await send(proxy) == 200 and counter["connect"] == 2
    finally:
        await proxy.close(); second.close(); await runner.cleanup()


@posix
async def test_failures_are_classified(monkeypatch, tls, clean_env):
    rows = []
    runner, port = await start_upstream(tls)
    counter = {"connect": 0}
    auth, pauth = await start_http_proxy(port, counter, require_auth=True)
    routes = {"route": nr.Route("http://127.0.0.1:9", "system")}  # nothing listens on port 9
    monkeypatch.setattr(LocalProxy, "system_proxy", lambda self: routes["route"])
    proxy = await LocalProxy(f"https://{HOST}:{port}/v1", "responses", 200, log=lambda **r: rows.append(r)).start()
    try:
        assert await send(proxy) == 502
        routes["route"] = nr.Route(f"http://127.0.0.1:{pauth}", "system")
        assert await send(proxy) == 502
        routes["route"] = nr.Route(None, "direct")
        assert await send(proxy) == 502
        reasons = [r["reason"] for r in rows if r.get("event") == "request_receipt"]
        assert reasons == ["proxy_unreachable", "proxy_auth_required", "dns_error"]
    finally:
        await proxy.close(); auth.close(); await runner.cleanup()


@posix
async def test_probe_reports_each_route_without_credentials(tls, clean_env):
    runner, port = await start_upstream(tls)
    counter = {"connect": 0, "socks": 0, "refused_non_socks": 0}
    socks, sport = await start_socks5(port, counter)
    upstream = f"https://{HOST}:{port}/v1"
    try:
        good, attempts = await nr.choose_route(upstream, [
            nr.Route(f"http://127.0.0.1:{sport}", "recorded"),   # SOCKS server spoken to as HTTP: refused
            nr.Route(None, "direct"),                              # .invalid: DNS fails
            nr.Route(f"socks5://127.0.0.1:{sport}", "system"),
        ], timeout=5)
        assert [a.ok for a in attempts] == [False, False, True]
        assert attempts[1].reason == "dns_error"
        assert good.route.kind == "socks" and good.http_status == 404
        assert counter["refused_non_socks"] >= 1
    finally:
        socks.close(); await runner.cleanup()


def test_scutil_parsing_and_bypass():
    out = """<dictionary> {
  ExceptionsList : <array> {
    0 : *.corp.example
    1 : 10.*.*.*
  }
  HTTPSEnable : 0
  SOCKSEnable : 1
  SOCKSPort : 13659
  SOCKSProxy : 127.0.0.1
}"""
    route = nr.parse_scutil(out)
    assert route.proxy == "socks5://127.0.0.1:13659" and route.kind == "socks"
    routes = nr.candidate_routes("https://api.corp.example/v1", {}, {}, system=lambda: route)
    assert routes[0].proxy is None  # bypassed by the system exception list
    routes = nr.candidate_routes("https://api.openai.com/v1", {}, {}, system=lambda: route)
    assert routes[0].proxy == route.proxy and routes[-1].proxy is None
    env = {"HTTPS_PROXY": "http://127.0.0.1:8080"}
    assert nr.candidate_routes("https://api.openai.com/v1", env, {}, system=lambda: route)[0].proxy == "http://127.0.0.1:8080"
    pac = nr.parse_scutil("<dictionary> {\n  ProxyAutoConfigEnable : 1\n}")
    assert pac.proxy == "pac://unsupported" and pac.kind == "pac"
    with pytest.raises(ValueError, match="PAC"):
        nr.connector_for(pac, None)
    assert nr.no_proxy_with_loopback("corp.example") == "corp.example,localhost,127.0.0.1,::1"


@posix
def test_install_check_finds_the_working_route_and_reports_a_broken_one(monkeypatch, tls, clean_env):
    """verify_network picks the system SOCKS route; with no working route it names the reason."""
    from afu_context import native_install as n
    loop = asyncio.new_event_loop()
    runner, port = loop.run_until_complete(start_upstream(tls))
    counter = {"connect": 0, "socks": 0, "refused_non_socks": 0}
    socks, sport = loop.run_until_complete(start_socks5(port, counter))
    import threading
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    try:
        upstream = f"https://{HOST}:{port}/v1"
        monkeypatch.setattr(LocalProxy, "system_proxy_now", staticmethod(lambda: nr.Route(f"socks5://127.0.0.1:{sport}", "system")))
        ok = n.verify_network(upstream, {}, environ={}, timeout=5)
        assert ok["status"] == "reachable" and ok["route"]["route"] == f"socks5://127.0.0.1:{sport}"
        monkeypatch.setattr(LocalProxy, "system_proxy_now", staticmethod(lambda: nr.Route("http://127.0.0.1:9", "system")))
        bad = n.verify_network(upstream, {}, environ={}, timeout=5)
        assert bad["status"] == "unreachable" and bad["reason"] == "proxy_unreachable" and bad["hint"]
        assert "password" not in json.dumps(bad)
    finally:
        loop.call_soon_threadsafe(loop.stop); thread.join(5)
        socks.close(); loop.run_until_complete(runner.cleanup()); loop.close()


@posix
def test_repair_records_only_a_verified_route_and_is_idempotent(monkeypatch, tls, clean_env, tmp_path):
    from afu_context import management as m, native_install as n
    loop = asyncio.new_event_loop()
    runner, port = loop.run_until_complete(start_upstream(tls))
    counter = {"connect": 0}
    server, pport = loop.run_until_complete(start_http_proxy(port, counter))
    import threading
    thread = threading.Thread(target=loop.run_forever, daemon=True); thread.start()
    try:
        root = tmp_path / "state"
        location = root / "native" / "codex"
        n.write(location / "install.json", {"host": "codex", "directory": str(tmp_path / "codex"), "removed": False})
        n.write(location / "service.json", {"upstream": f"https://{HOST}:{port}/v1", "port": 9, "capability": "x"})
        n.write(location / "network-env.json", {"HTTPS_PROXY": "http://127.0.0.1:9"})  # stale port
        n.write(root / "integrations" / "codex.json", {"location": "codex"})
        monkeypatch.setattr(m, "native_location", lambda r, h, c=None: (tmp_path / "codex", location, root / "integrations/codex.json"))
        monkeypatch.setattr(LocalProxy, "system_proxy_now", staticmethod(lambda: nr.Route("http://127.0.0.1:9", "system")))
        failed = m.repair_network(root, "codex")
        assert failed["status"] == "failed" and failed["changed"] is False
        assert n.read(location / "network-env.json") == {"HTTPS_PROXY": "http://127.0.0.1:9"}
        monkeypatch.setattr(LocalProxy, "system_proxy_now", staticmethod(lambda: nr.Route(f"http://127.0.0.1:{pport}", "system")))
        fixed = m.repair_network(root, "codex")
        assert fixed["status"] == "repaired" and fixed["changed"] and fixed["route"] == f"http://127.0.0.1:{pport}"
        record = n.read(location / "network-env.json")
        assert record["HTTPS_PROXY"] == f"http://127.0.0.1:{pport}" and "127.0.0.1" in record["NO_PROXY"] and record["AFU_VERIFIED"] == "1"
        again = m.repair_network(root, "codex")
        assert again["status"] == "repaired" and again["changed"] is False
        # A hook's later view (a terminal with an old proxy) does not undo the verified route.
        assert n.remember_network(location, {"HTTPS_PROXY": "http://127.0.0.1:9"}) is False
        assert "repaired" in m.repair_text(fixed) or "verified" in m.repair_text(fixed)
    finally:
        loop.call_soon_threadsafe(loop.stop); thread.join(5)
        server.close(); loop.run_until_complete(runner.cleanup()); loop.close()


def test_loopback_bypass_hint():
    from afu_context.native_install import loopback_bypass_hint
    assert loopback_bypass_hint({}) is None
    assert loopback_bypass_hint({"HTTPS_PROXY": "http://p:1"}) is None  # https only: http://127.0.0.1 not proxied
    assert "NO_PROXY" in loopback_bypass_hint({"HTTP_PROXY": "http://p:1"})
    assert loopback_bypass_hint({"ALL_PROXY": "socks5://p:1", "NO_PROXY": "corp,127.0.0.1"}) is None
    assert loopback_bypass_hint({"all_proxy": "socks5://p:1", "no_proxy": "*"}) is None


@posix
async def test_lifecycle_gateway_first_request_succeeds_through_system_socks(monkeypatch, tls, clean_env, tmp_path):
    """The report's case with the real lifecycle attached: no proxy variables,
    macOS publishes only SOCKS. Before this fix the first request returned 502."""
    from afu_context.lifecycle import GatewayLifecycle
    runner, port = await start_upstream(tls)
    counter = {"connect": 0, "socks": 0, "refused_non_socks": 0}
    socks, sport = await start_socks5(port, counter)
    monkeypatch.setattr(LocalProxy, "system_proxy", lambda self: nr.Route(f"socks5://127.0.0.1:{sport}", "system"))
    rows = []
    proxy = LocalProxy(f"https://{HOST}:{port}/v1", "responses", 200, log=lambda **r: rows.append(r))
    proxy.lifecycle = GatewayLifecycle(tmp_path, asyncio.Event())
    proxy.lifecycle.proxy = proxy
    await proxy.start()
    try:
        assert await send(proxy) == 200
        receipt = [r for r in rows if r.get("event") == "request_receipt"][-1]
        assert receipt["upstream_success"] is True and counter["socks"] == 1
    finally:
        await proxy.close(); socks.close(); await runner.cleanup()


@posix
async def test_switching_route_never_breaks_an_in_flight_stream(monkeypatch, tls, clean_env):
    runner, port = await start_upstream(tls)
    gate = asyncio.Event()

    async def slow(request):
        await request.read()
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        await response.write(b'data: {"type":"response.created"}\n\n')
        await gate.wait()
        await response.write(b'data: {"type":"response.completed","response":{"status":"completed","output":[],"usage":{"input_tokens":1,"output_tokens":1}}}\n\n')
        return response

    app = web.Application(); app.router.add_post("/v1/responses", slow)
    srunner = web.AppRunner(app); await srunner.setup()
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH); ctx.load_cert_chain(tls / "server.pem", tls / "server.key")
    site = web.TCPSite(srunner, "127.0.0.1", 0, ssl_context=ctx); await site.start()
    sport = site._server.sockets[0].getsockname()[1]
    counter = {"connect": 0}
    first, p1 = await start_http_proxy(sport, counter)
    second, p2 = await start_http_proxy(sport, counter)
    current = {"route": nr.Route(f"http://127.0.0.1:{p1}", "system")}
    monkeypatch.setattr(LocalProxy, "system_proxy", lambda self: current["route"])
    proxy = await LocalProxy(f"https://{HOST}:{sport}/v1", "responses", 200).start()
    try:
        async with aiohttp.ClientSession(trust_env=False) as client:
            stream = await client.post(proxy.url + "/responses", json={"model": "m", "stream": True, "input": [{"role": "user", "content": "a"}]})
            assert stream.status == 200
            current["route"] = nr.Route(f"http://127.0.0.1:{p2}", "system")
            other = asyncio.create_task(client.post(proxy.url + "/responses", json={"model": "m", "stream": True, "input": [{"role": "user", "content": "b"}]}))
            await asyncio.sleep(0.3)
            gate.set()
            body = await stream.read()
            assert b"response.completed" in body
            second_response = await other
            assert second_response.status == 200 and b"response.completed" in await second_response.read()
        assert counter["connect"] == 2  # one request per proxy; nothing replayed
    finally:
        await proxy.close(); first.close(); second.close(); await srunner.cleanup(); await runner.cleanup()


@posix
@pytest.mark.parametrize("protocol", ["responses", "messages"])
async def test_pac_install_and_first_request(monkeypatch, tls, clean_env, tmp_path, protocol):
    from afu_context import native_install as n
    monkeypatch.delenv("AFU_DIRECT", raising=False)
    monkeypatch.setattr(nr, "macos_system_proxy", lambda: nr.parse_scutil("ProxyAutoConfigEnable : 1"))
    resolve = socket.getaddrinfo

    def local(host, *args, **kwargs):
        assert host == HOST
        return resolve("127.0.0.1", *args, **kwargs)

    runner, port = await start_upstream(tls)
    monkeypatch.setattr(socket, "getaddrinfo", local)
    upstream = f"https://{HOST}:{port}/v1"
    try:
        check = await asyncio.to_thread(n.verify_network, upstream)
        assert check["attempts"][0]["reason"] == "pac_unsupported"
        assert check["route"]["route"] == "direct"
        n.write(tmp_path / "network-check.json", check)
        proxy = await LocalProxy(upstream, protocol, 200,
                                 pac_direct_verified=n.verified_pac_fallback(tmp_path)).start()
        try:
            assert proxy.route.kind == "direct"
            async with aiohttp.ClientSession(trust_env=False) as client:
                field = "input" if protocol == "responses" else "messages"
                body = {"model": "m", field: [{"role": "user", "content": "hi"}]}
                async with client.post(proxy.url + "/" + protocol, json=body) as response:
                    assert response.status == 200
            monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:8080")
            assert proxy.current_route().source == "environment"
        finally:
            await proxy.close()
    finally:
        await runner.cleanup()


@posix
async def test_pac_without_verified_fallback_requires_repair(monkeypatch, tls, clean_env, tmp_path):
    from afu_context import native_install as n
    monkeypatch.delenv("AFU_DIRECT", raising=False)
    monkeypatch.setattr(nr, "macos_system_proxy", lambda: nr.parse_scutil("ProxyAutoConfigEnable : 1"))
    upstream = f"https://{HOST}/v1"
    def offline(*args, **kwargs):
        raise socket.gaierror(socket.EAI_NONAME, "unreachable in test")

    monkeypatch.setattr(socket, "getaddrinfo", offline)
    check = await asyncio.to_thread(n.verify_network, upstream, timeout=1)
    assert check["reason"] == "pac_unsupported" and "HTTPS_PROXY" in check["hint"]
    n.write(tmp_path / "network-check.json", check)
    assert not n.verified_pac_fallback(tmp_path)
    # A direct probe made before PAC was enabled is not a PAC fallback.
    direct = {"route": "direct", "ok": True, "source": "direct", "reason": "reachable"}
    n.write(tmp_path / "network-check.json", {"status": "reachable", "route": direct, "attempts": [direct]})
    assert not n.verified_pac_fallback(tmp_path)
    rows = []
    proxy = await LocalProxy(upstream, "responses", 200, log=lambda **row: rows.append(row)).start()
    try:
        assert proxy.client is None
        async with aiohttp.ClientSession(trust_env=False) as client:
            async with client.post(proxy.url + "/responses", json={}) as response:
                assert response.status == 502 and "HTTPS_PROXY" in await response.text()
        assert rows[-1]["reason"] == "pac_unsupported"
        monkeypatch.setenv("AFU_DIRECT", "1")
        assert proxy.refresh_route() and proxy.route.kind == "direct"
    finally:
        await proxy.close()
