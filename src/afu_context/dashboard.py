"""Read-only local dashboard; startup writes only a private UI descriptor."""

from __future__ import annotations

import argparse
import sys
import asyncio
import secrets
import json
import hashlib
import re
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

from aiohttp import web

from .management import report
from .diagnostics import read_events, state_root
from .observability import observe
from .economics import analyze, validate_prices
from .garbage_collect import LOG_MAX_AGE


def source_identity(root):
    return hashlib.sha256(str(Path(root or state_root()).resolve()).encode()).hexdigest()[:16]


def existing_dashboard(root, prices=None):
    """Only probe the exact loopback descriptor owned by this state directory."""
    path=Path(root)/'dashboard.json'
    try:
        if path.is_symlink(): return None
        value=json.loads(path.read_text(encoding="utf-8"))
        origin=value['origin']; token=value['token']
        if not re.fullmatch(r'http://127\.0\.0\.1:[0-9]{1,5}',origin) or not re.fullmatch(r'[A-Za-z0-9_-]{32,100}',token): return None
        if value.get('prices_digest') != hashlib.sha256(json.dumps(prices,sort_keys=True).encode()).hexdigest(): return None
        # never send local capability via an environment proxy or redirect.
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self,*args,**kwargs): return None
        client=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect())
        req=urllib.request.Request(origin+'/api/info',headers={'Authorization':'Bearer '+token})
        with client.open(req,timeout=2) as response: data=json.load(response)
        if data.get('dashboard_schema')!=2 or data.get('source',{}).get('id')!=source_identity(root): return None
        # A dashboard left running by an older install keeps serving its own
        # (old) web page; only reuse one started from this very build.
        from .diagnostics import build_info
        if data.get('build')!=build_info()['build']: return None
        return origin+'/#'+token
    except (OSError,ValueError,KeyError,TypeError): return None


async def start_dashboard(root=None, port=0, prices=None, label=None, activity=None):
    if prices is not None:
        validate_prices(prices)
    token = secrets.token_urlsafe(32)
    origin = {"value": ""}

    @web.middleware
    async def guard(request, handler):
        # Host/origin checks prevent DNS rebinding; capability protects data.
        if request.host != origin["value"].removeprefix("http://"):
            return web.Response(status=403)
        if request.headers.get("Origin") not in (None, origin["value"]):
            return web.Response(status=403)
        if request.method != "GET":
            return web.Response(status=405)
        if request.path.startswith("/api/") and not secrets.compare_digest(
            request.headers.get("Authorization", ""), "Bearer " + token
        ):
            return web.Response(status=403)
        if activity is not None:
            activity["last"] = asyncio.get_running_loop().time()
        response = await handler(request)
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'",
            }
        )
        return response

    app = web.Application(middlewares=[guard])
    assets = Path(__file__).with_name("web")

    async def index(_):
        return web.Response(
            text=(assets / "index.html").read_text(encoding="utf-8"), content_type="text/html"
        )

    async def js(_):
        return web.Response(
            text=(assets / "app.js").read_text(encoding="utf-8"), content_type="application/javascript"
        )

    async def view_model(_):
        return web.Response(text=(assets / "view-model.mjs").read_text(encoding="utf-8"), content_type="application/javascript")

    async def i18n(_):
        return web.Response(text=(assets / "i18n.mjs").read_text(encoding="utf-8"), content_type="application/javascript")

    async def css(_):
        return web.Response(
            text=(assets / "style.css").read_text(encoding="utf-8"), content_type="text/css"
        )

    async def logo(_):
        return web.Response(body=(assets / "logo.png").read_bytes(), content_type="image/png")

    async def favicon(_):
        # Browsers that ignore <link rel=icon> still ask for /favicon.ico.
        return web.Response(body=(assets / "logo.png").read_bytes(), content_type="image/png")

    from .diagnostics import build_info
    served = build_info()

    def identity():
        return {"dashboard_schema": 2, "build": served["build"], "version": served["version"],
                "source": {"id": source_identity(root), "label": label or Path(root or state_root()).resolve().name, "labeled": bool(label), "scope": "local_retained_logs"}}

    async def info(_):
        return web.json_response(identity())

    async def data(request):
        def build():
            scope = request.query.get('range', 'all')
            now = datetime.now().astimezone()
            cutoff = now.replace(hour=0, minute=0, second=0, microsecond=0) if scope == 'today' else now-timedelta(days=7) if scope == '7' else None
            # The range is applied while reading, before the protective event
            # limit, so "7 days" always covers 7 days. Logs are read once.
            read = {}
            rows, truncated = read_events(root, since=cutoff.timestamp() if cutoff else None, stats=read)
            result = report(root=root, events=rows, truncated=truncated)
            result.update(identity())
            result['data_range'] = {'retention_days': LOG_MAX_AGE // 86400, 'earliest': read.get('earliest'),
                                    'truncated': truncated,
                                    **{k: read.get(k, 0) for k in ('damaged_lines', 'overlong_lines', 'unreadable_files')}}
            costs = analyze(rows, prices, truncated=truncated)
            # One pass over the events: per-session work below is linear.
            by_session = {}
            for r in rows:
                if r.get('session'):
                    by_session.setdefault((r.get('host'), r['session']), []).append(r)
            for session in result['sessions']:
                events = by_session.get((session['host'], session['id']), [])
                session['attribution'] = 'host_session' if session['host'] in ('pi','dsh') or any(r.get('request_scope')=='host_session' for r in events) else 'unattributed'
                if session['host'] == 'codex':
                    # Shapes are emitted on change and may predate the bounded
                    # timeline. A segment can carry more than one request kind.
                    memory_shapes = {r.get('subagent') == 'memory_consolidation' for r in events
                                     if r.get('event') == 'request_shape' and r.get('phase') != 'bypass'}
                    if True in memory_shapes:
                        session['activity'] = 'mixed' if False in memory_shapes else 'memory_consolidation'
                session['observation'] = observe(events)
                session['economics'] = costs.get(session['host']+':'+session['id'], {})
            from .diagnostics import host_conversations
            roots, unsegmented = host_conversations(result['sessions'], rows)
            root_labels = [{**group, 'id': group['host_session']} for group in roots.values()]
            try:
                from .session_titles import titles
                names = titles(root or state_root(), [*result['sessions'], *root_labels])
            except Exception:
                names = {}  # Titles are a convenience; never break the panel.
            for key, group in roots.items():
                if key[:2] in names:
                    group['title'] = names[key[:2]]
            for session in result['sessions']:
                if (session['host'], session['id']) in names:
                    session['title'] = names[(session['host'], session['id'])]
            try:
                from .session_titles import recorded
                seen = recorded(root or state_root(), result['sessions'], by_session,
                                {key: group for key, group in roots.items() if len(key) == 2}, unsegmented,
                                since=cutoff.timestamp() if cutoff else None)
            except Exception:
                seen = {}  # A convenience for picking the main line; never break the panel.
            for session in result['sessions']:
                if (session['host'], session['id']) in seen:
                    session['host_recorded'] = seen[(session['host'], session['id'])]
            result['host_conversations'] = list(roots.values())
            result['cost_analysis'] = 'usage_pricing_and_hypothetical_baseline'
            return result
        return web.json_response(await asyncio.to_thread(build))

    app.router.add_get("/", index)
    app.router.add_get("/app.js", js)
    app.router.add_get("/view-model.mjs", view_model)
    app.router.add_get("/i18n.mjs", i18n)
    app.router.add_get("/style.css", css)
    app.router.add_get("/logo.png", logo)
    app.router.add_get("/favicon.ico", favicon)
    app.router.add_get("/api/snapshot", data)
    app.router.add_get("/api/info", info)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    try:
        site = web.TCPSite(runner, "127.0.0.1", port)
        await site.start()
        origin["value"] = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
        return runner, origin["value"], token
    except BaseException:
        await runner.cleanup()
        raise


async def idle_until_quiet(activity, minutes):
    """Run until stopped; with minutes > 0, exit after that long without views.

    The open page refreshes every few seconds, so "no requests" means no
    browser tab is showing the dashboard.
    """
    if minutes <= 0:
        await asyncio.Event().wait()
        return
    loop = asyncio.get_running_loop()
    while loop.time() - activity["last"] < minutes * 60:
        await asyncio.sleep(30)


def _is_dashboard(pid, root):
    import os
    import subprocess
    if os.name == "nt":
        return False  # No reliable argv lookup without extra tooling; leave it to its idle exit.
    try:
        # fixed argv, numeric pid; no shell.
        command = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return "afu_context.local_cli ui" in command and str(Path(root).resolve()) in command


def stop_dashboard(root):
    """Stop the detached dashboard of this state directory (it holds no chat state)."""
    import os
    import signal
    try:
        pid = int((Path(root) / "dashboard.pid").read_text())
        # A stale pid file may name an unrelated process by now: only signal
        # one that is an AFU dashboard for this state directory.
        if pid > 0 and pid != os.getpid() and _is_dashboard(pid, root):
            os.kill(pid, signal.SIGTERM)
    except (OSError, ValueError):
        return
    import time
    deadline = time.monotonic() + 5
    while existing_dashboard(root) and time.monotonic() < deadline:
        time.sleep(0.1)


def background(a, prices=None):
    """Open the shared dashboard, starting a detached one if none is running."""
    import os
    import subprocess
    import time
    import webbrowser

    root = Path(a.state or state_root()).resolve()
    # A running dashboard is reused only if it serves the same prices.
    link = existing_dashboard(root, prices)
    if not link:
        # Stop whatever dashboard this state directory still runs: one with
        # other prices, or one an older install started.
        stop_dashboard(root)
        log = root / "dashboard.log"
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(log, "ab") as out:
            subprocess.Popen(
                [sys.executable, "-m", "afu_context.local_cli", "ui", "--no-open",
                 "--state", str(root), "--idle-minutes", "30",
                 *(["--prices", str(Path(a.prices).resolve())] if a.prices else [])],
                stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                start_new_session=os.name != "nt", close_fds=True,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        deadline = time.monotonic() + 15
        while not link and time.monotonic() < deadline:
            time.sleep(0.2)
            link = existing_dashboard(root, prices)
        if not link:
            print(f"AFU: dashboard did not start; see {log}", file=sys.stderr)
            return 1
    print("afuctx dashboard: " + link, flush=True)
    if not a.no_open and not webbrowser.open(link):
        print("Open the link above in a browser.", flush=True)
    return 0


def main(argv):
    p = argparse.ArgumentParser(prog="afuctx dashboard")
    p.add_argument("--state", type=Path)
    p.add_argument("--port", type=int, default=0)
    p.add_argument("--open", action="store_true", help="open the browser (default)")
    p.add_argument("--no-open", action="store_true", help="print the link without opening a browser")
    p.add_argument("--label", help="human-readable data source label")
    p.add_argument("--prices", type=Path, help="local per-session prices JSON; never uploaded")
    p.add_argument("--link-only", action="store_true",
                   help="read and verify an existing dashboard link without writes, startup or browser launch")
    p.add_argument("--foreground", action="store_true",
                   help="serve in this terminal until Ctrl+C instead of in the background")
    p.add_argument("--idle-minutes", type=int, default=0, help=argparse.SUPPRESS)
    a = p.parse_args(argv)
    try:
        prices = validate_prices(json.loads(a.prices.read_text(encoding="utf-8"))) if a.prices else None
    except OSError:
        print(f"AFU: cannot read price file {a.prices}", file=sys.stderr)
        return 2
    except (ValueError, TypeError) as error:
        print(f"AFU: invalid price file {a.prices}: {error}", file=sys.stderr)
        return 2
    if a.link_only:
        if a.foreground or a.port or a.label or a.open or a.idle_minutes:
            p.error("--link-only cannot be combined with server or browser options")
        # reuse the authenticated loopback probe; do not expose an unverified
        # descriptor or grant sandbox access to the private state directory.
        link = existing_dashboard(Path(a.state or state_root()).resolve(), prices)
        if not link:
            print("AFU: dashboard link unavailable (not running or state is not readable). "
                  "Run the dashboard start command in your own terminal, then retry.", file=sys.stderr)
            return 1
        print("afuctx dashboard: " + link, flush=True)
        return 0
    # Default: a shared background dashboard that closes itself after 30
    # minutes without an open page. Custom ports and labels keep the
    # foreground behaviour.
    if not (a.foreground or a.idle_minutes or a.port or a.label):
        try:
            return background(a, prices)
        except PermissionError:
            print("AFU: dashboard startup needs write access to its private state directory. "
                  "Run this command in your own terminal, or use --link-only for an existing dashboard. "
                  "No permissions were changed.", file=sys.stderr)
            return 1

    activity = {"last": 0.0}

    async def run():
        activity["last"] = asyncio.get_running_loop().time()
        root=Path(a.state or state_root()).resolve()
        from .native_install import lock, write
        # Serialize only dashboard startup; never lock or restart chat services.
        with lock(root, 'dashboard.lock'):
            link=await asyncio.to_thread(existing_dashboard,root,prices) if not a.port and not a.label else None
            runner=None
            if not link:
                runner, origin, token = await start_dashboard(root, a.port, prices, a.label, activity)
                link=origin+'/#'+token
                write(root/'dashboard.json', {'origin':origin,'token':token,'prices_digest':hashlib.sha256(json.dumps(prices,sort_keys=True).encode()).hexdigest()})
                write(root/'dashboard.pid', str(__import__('os').getpid()))
        print("AFU local dashboard (read-only): " + link, flush=True)
        print("Data source: " + str(root), flush=True)
        if not a.no_open:
            import webbrowser
            if not webbrowser.open(link): print("Browser did not open; copy the complete link above.", flush=True)
        if not runner: return
        try:
            await idle_until_quiet(activity, a.idle_minutes)
        finally:
            await runner.cleanup()

    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        return 0
    return 0
