"""Persistent JSON-lines worker for non-Python Agent Runtime adapters."""

from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any, TextIO, cast

from afu_context.compact import CompactPlugin, build_default_plugin


async def serve_worker(
    plugin: CompactPlugin,
    *,
    input_stream: TextIO = sys.stdin,
    output_stream: TextIO = sys.stdout,
) -> None:
    """Serve one JSON object per line until EOF or a shutdown request.

    Requests are handled concurrently and answered by id, so a long compaction
    never blocks ``ping`` or another session's request behind it.
    """

    _utf8(input_stream)
    _utf8(output_stream)
    pending: set[asyncio.Task[None]] = set()
    stop = asyncio.Event()
    # Requests for different sessions run concurrently; requests for the same
    # session keep arrival order, so a second one reuses the first's snapshot
    # instead of paying for another model call.
    session_locks: dict[str, asyncio.Lock] = {}

    def lock_for(payload: object) -> asyncio.Lock | None:
        if not isinstance(payload, Mapping) or payload.get("method") != "compact":
            return None
        params = payload.get("params")
        request = params.get("request") if isinstance(params, Mapping) else None
        session = request.get("session_id") if isinstance(request, Mapping) else None
        if not isinstance(session, str):
            return None
        return session_locks.setdefault(session, asyncio.Lock())

    async def handle(line: str) -> None:
        request_id: object = None
        try:
            payload = json.loads(line)
            if isinstance(payload, Mapping):
                request_id = payload.get("id")
            if isinstance(payload, Mapping) and payload.get("method") == "shutdown":
                # Answer only after earlier requests finished.
                others = [t for t in pending if t is not asyncio.current_task()]
                if others:
                    await asyncio.gather(*others, return_exceptions=True)
            session_lock = lock_for(payload)
            if session_lock is None:
                response, should_stop = await dispatch_worker_request(plugin, payload)
            else:
                async with session_lock:
                    response, should_stop = await dispatch_worker_request(plugin, payload)
        except Exception as exc:
            response = {
                "id": request_id,
                "ok": False,
                "error": {"type": type(exc).__name__, "message": "Worker request failed; check request schema and model configuration"},
            }
            should_stop = False
        output_stream.write(json.dumps(response, ensure_ascii=False, separators=(",", ":")) + "\n")
        output_stream.flush()
        if should_stop:
            stop.set()

    loop = asyncio.get_running_loop()
    lines: asyncio.Queue[str] = asyncio.Queue()

    def read_lines() -> None:
        # Daemon reader: a blocked readline must never keep the process alive
        # after shutdown has been answered.
        while True:
            line = input_stream.readline()
            loop.call_soon_threadsafe(lines.put_nowait, line)
            if line == "":
                return

    import threading

    threading.Thread(target=read_lines, name="afu-worker-stdin", daemon=True).start()
    while not stop.is_set():
        getter = asyncio.ensure_future(lines.get())
        stopper = asyncio.ensure_future(stop.wait())
        done, _ = await asyncio.wait({getter, stopper}, return_when=asyncio.FIRST_COMPLETED)
        stopper.cancel()
        if getter not in done:
            getter.cancel()
            break
        line = getter.result()
        if line == "":
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            await plugin.drain()
            return
        if not line.strip():
            continue
        if len(session_locks) > 1024:
            for name, held in list(session_locks.items()):
                if not held.locked():
                    del session_locks[name]
        task = asyncio.create_task(handle(line))
        pending.add(task)
        task.add_done_callback(pending.discard)
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


def _utf8(stream: TextIO) -> None:
    """The Node client always speaks UTF-8, whatever the OS locale is."""
    reconfigure = getattr(stream, "reconfigure", None)
    if reconfigure is not None and (getattr(stream, "encoding", "") or "").lower().replace("-", "") != "utf8":
        try:
            reconfigure(encoding="utf-8")
        except (ValueError, OSError):
            pass


async def dispatch_worker_request(
    plugin: CompactPlugin,
    payload: object,
) -> tuple[dict[str, object], bool]:
    """Validate and dispatch one transport envelope."""

    if not isinstance(payload, Mapping):
        raise ValueError("worker request must be a JSON object")
    request_id = payload.get("id")
    method = payload.get("method")
    if not isinstance(method, str):
        raise ValueError("worker request requires a string method")
    params = payload.get("params", {})
    if not isinstance(params, Mapping):
        raise ValueError("worker request params must be a JSON object")

    if method == "ping":
        result: object = {"protocol": "afu_context.compact.worker.v1", "status": "ok"}
    elif method == "compact":
        request = params.get("request")
        if not isinstance(request, Mapping):
            raise ValueError("compact requires params.request")
        result = await plugin.compact_json(cast(Mapping[str, Any], request))
    elif method == "drain":
        await plugin.drain()
        result = {"status": "drained"}
    elif method == "shutdown":
        if params.get("drain", True) is not False:
            await plugin.drain()
        return {"id": request_id, "ok": True, "result": {"status": "stopped"}}, True
    else:
        raise ValueError(f"unsupported worker method: {method!r}")
    return {"id": request_id, "ok": True, "result": result}, False


async def load_plugin_factory(spec: str) -> CompactPlugin:
    """Load a no-argument ``module:attribute`` plugin factory."""

    module_name, separator, attribute_name = spec.partition(":")
    if not separator or not module_name or not attribute_name:
        raise ValueError("worker factory must use module:attribute syntax")
    module = importlib.import_module(module_name)
    factory = getattr(module, attribute_name)
    if not callable(factory):
        raise TypeError(f"worker factory is not callable: {spec!r}")
    built = factory()
    if inspect.isawaitable(built):
        built = await built
    if not isinstance(built, CompactPlugin):
        raise TypeError(f"worker factory must return CompactPlugin: {spec!r}")
    return built


async def run_worker(
    *,
    factory: str | None = None,
    state_path: Path | None = None,
    trigger_tokens: int | None = 20_000,
    retain_recent_tokens: int = 0,
    input_stream: TextIO = sys.stdin,
    output_stream: TextIO = sys.stdout,
) -> None:
    """Build the configured plugin and run its persistent worker loop."""

    plugin = (
        await load_plugin_factory(factory)
        if factory is not None
        else build_default_plugin(
            state_path=state_path,
            trigger_tokens=trigger_tokens,
            retain_recent_tokens=retain_recent_tokens,
        )
    )
    await serve_worker(plugin, input_stream=input_stream, output_stream=output_stream)
