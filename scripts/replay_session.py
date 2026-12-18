#!/usr/bin/env python3
"""Replay a local transcript over loopback. Prints only counts and checker findings."""
import argparse
import asyncio
import json
import sys
from collections import defaultdict
from pathlib import Path

from aiohttp import ClientSession, web

from afu_check import audit
from afu_context.local_proxy import LocalProxy, PROMPT, session_tag, visible_tokens_estimate
from verification_history import claude_steps, inherited, records, stamp, transcript_index

SUMMARY = "<summary>Local replay summary.</summary>"


def codex_steps(path, index):
    pending, output = [], []
    abort_marker = None
    rows = list(records(path))
    modern = any(r["type"] == "token_usage_record" for r in rows)
    for pos, row in enumerate(rows):
        kind, value = row["type"], row["payload"]
        if kind == "session_meta":
            pending = inherited(value, index)
        elif kind == "compacted":
            yield {"reset": True, "time": row["timestamp"]}
            pending = value["replacement_history"][:]
            output = []
        elif kind == "response_item":
            item_type = value.get("type", "")
            content = value.get("content")
            if value.get("role") == "user" and isinstance(content, list) and any(
                isinstance(block, dict) and str(block.get("text", "")).lstrip().startswith("<turn_aborted>")
                for block in content
            ):
                abort_marker = value
            elif value.get("role") == "assistant" or item_type in ("reasoning", "compaction") or item_type.endswith("_call"):
                output.append(value)
            else:
                pending.append(value)
        elif kind == "event_msg" and value.get("type") == "turn_aborted":
            if pending or output:
                yield dict(input=pending, output=output, usage={}, cut=True, time=row["timestamp"])
            pending, output = ([abort_marker] if abort_marker else []), []
            abort_marker = None
        elif kind == "token_usage_record" or (not modern and kind == "event_msg" and value.get("type") == "token_count"):
            usage = value.get("usage") if modern else (value.get("info") or {}).get("last_token_usage")
            if not usage:
                continue
            cut = False
            if not output and 0 < usage.get("output_tokens", 0) <= 32:
                next_item = next((rows[i]["payload"] for i in range(pos + 1, len(rows))
                                  if rows[i]["type"] == "response_item"), {})
                cut = next_item.get("role") == "user"
            yield dict(input=pending, output=output, usage=usage, cut=cut, time=row["timestamp"])
            pending, output = [], []


async def replay(steps, host, uid, threshold):
    rows, counts = [], defaultdict(int)
    current = {}
    known_ids = set()

    async def upstream(req):
        if req.headers.get("Upgrade", "").lower() == "websocket":
            ws = web.WebSocketResponse(max_msg_size=64 << 20)
            await ws.prepare(req)
            async for frame in ws:
                previous = frame.json().get("previous_response_id")
                if previous and previous not in known_ids:
                    await ws.send_json({"type": "error", "error": {"code": "previous_response_not_found"}})
                    continue
                rid = f"resp_{len(known_ids) + 1}"
                known_ids.add(rid)
                await ws.send_json({"type": "response.created", "response": {"id": rid}})
                for i, item in enumerate(current["output"]):
                    await ws.send_json({"type": "response.output_item.added", "output_index": i, "item": {"type": item.get("type", "message")}})
                    await ws.send_json({"type": "response.output_item.done", "output_index": i, "item": item})
                cut = current.get("cut")
                if cut:
                    await ws.send_json({"type": "response.output_item.added", "output_index": len(current["output"]), "item": {"type": "message"}})
                status = "incomplete" if cut else "completed"
                body = {"id": rid, "status": status, "usage": current["usage"], "output": []}
                if cut:
                    body.update(previous_response_id=previous, incomplete_details={"reason": "interrupted"})
                await ws.send_json({"type": "response." + status, "response": body})
            return ws
        body = await req.json()
        items = body.get("input", body.get("messages"))
        summary = items[-1].get("content") == PROMPT
        if summary:
            usage = {"input_tokens": visible_tokens_estimate(body), "output_tokens": 8}
            content = [{"type": "text", "text": SUMMARY}]
        else:
            usage, content = current["usage"], current["output"]
        if host == "claude":
            return web.json_response(dict(type="message", stop_reason="end_turn", usage=usage, content=content))
        return web.json_response(dict(status="completed", usage=usage, output=[{"type": "message", "role": "assistant",
            "content": [{"type": "output_text", "text": SUMMARY}]}]))

    app = web.Application(client_max_size=64 << 20)
    app.router.add_route("*", "/{tail:.*}", upstream)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    def log(**r):
        rows.append(dict(r, host=host, time=current.get("time", "1970-01-01T00:00:00Z"),
                         evidence=f"replay:{len(rows) + 1}"))
    proxy = LocalProxy(f"http://127.0.0.1:{port}", "responses" if host == "codex" else "messages",
                       threshold * 2, ratio=.5, log=log)
    try:
        await proxy.start()
        async with ClientSession(trust_env=False) as client:
            ws = previous = None
            for step in steps:
                current = step
                if step.get("reset"):
                    previous = None
                    continue
                if host == "codex":
                    side = step.get("side")
                    headers = {"session-id": uid, "thread-id": side or uid}
                    if side or ws is None:
                        socket = await client.ws_connect(proxy.url + "/responses", headers=headers, max_msg_size=64 << 20)
                        if not side:
                            ws = socket
                    else:
                        socket = ws
                    frame = dict(type="response.create", model="replay", stream=True, input=step["input"])
                    if previous and not side:
                        frame["previous_response_id"] = previous
                    await socket.send_json(frame)
                    while True:
                        event = await socket.receive_json(timeout=30)
                        if event["type"] == "error":
                            raise ValueError("upstream replay error")
                        if event["type"] in ("response.completed", "response.incomplete"):
                            if not side:
                                previous = event["response"]["id"]
                            break
                    if side:
                        await socket.close()
                    counts["interruptions"] += bool(step.get("cut"))
                else:
                    async with client.post(proxy.url + "/v1/messages", json={"model": "replay", "max_tokens": 2048,
                        "messages": step["input"]}, headers={"x-claude-code-session-id": uid + step.get("side", "")}) as res:
                        res.raise_for_status()
                        await res.read()
                counts["requests"] += 1
                counts["side_requests"] += bool(step.get("side"))
                await asyncio.sleep(0)
                if proxy.jobs:
                    await asyncio.gather(*list(proxy.jobs.values()))
    finally:
        await proxy.close()
        await runner.cleanup()
    return dict(counts=dict(counts), summaries=[dict(time=r["time"], phase=r.get("phase")) for r in rows
                if r["event"] == "summary_ready"], conversations=audit(rows))


def side_steps(logs, uid):
    for path in logs:
        for row in records(path):
            if (row["event"] == "request_shape" and row.get("thread_header") == "different"
                    and row.get("host_session") == session_tag(uid)):
                yield dict(time=row["time"], side=row.get("session", "side"),
                           input=[{"role": "user", "content": "x"}] * row["input_items"],
                           output=[], usage={}, cut=False)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("transcript", type=Path)
    p.add_argument("--threshold", type=int, default=163200)
    p.add_argument("--events", type=Path, action="append", default=[])
    args = p.parse_args()
    if args.threshold <= 0:
        p.error("positive threshold required")
    path = args.transcript
    host = "codex" if path.name.startswith("rollout-") else "claude"
    uid = path.stem[-36:]
    if host == "codex":
        steps = [*codex_steps(path, transcript_index(Path.home())), *side_steps(args.events, uid)]
        steps.sort(key=lambda s: stamp(s["time"]))
    else:
        steps = list(claude_steps(path))
    print(json.dumps(asyncio.run(replay(steps, host, uid, args.threshold)), ensure_ascii=False))


if __name__ == "__main__":
    main()
