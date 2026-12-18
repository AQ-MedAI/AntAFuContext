"""Run installed native CLIs against a local model fixture, never real credentials."""

import asyncio, json, os, shutil, tempfile
from pathlib import Path
from aiohttp import web
from afu_context.local_proxy import LocalProxy, PROMPT
from afu_context.local_cli import launch_command


async def check(host):
    binary = shutil.which(host)
    if not binary:
        return {"host": host, "status": "not_installed"}
    captured = []

    async def model(req):
        if req.path.endswith("/count_tokens"):
            return web.json_response({"input_tokens": 120})
        if req.method != "POST":
            return web.json_response({})
        b = await req.json()
        h = b.get("messages", b.get("input", []))
        summary = bool(h and isinstance(h[-1], dict) and h[-1].get("content") == PROMPT)
        text = (
            "<summary>Retain fixture constraints.</summary>"
            if summary
            else "fixture OK"
        )
        captured.append(
            {
                "model": b.get("model"),
                "path": req.path,
                "summary": summary,
                "items": len(h),
            }
        )
        msg = {
            "id": "msg_fixture",
            "type": "message",
            "role": "assistant",
            "model": b.get("model"),
            "content": [{"type": "text", "text": text}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 120, "output_tokens": 3},
        }
        if host == "claude":
            events = [
                {
                    "type": "message_start",
                    "message": {**msg, "content": [], "stop_reason": None},
                },
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                },
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": text},
                },
                {"type": "content_block_stop", "index": 0},
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                    "usage": {"output_tokens": 3},
                },
                {"type": "message_stop"},
            ]
            result = msg
        else:
            item = {
                "id": "msg_fixture",
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": text, "annotations": []}],
            }
            result = {
                "id": "resp_fixture",
                "object": "response",
                "created_at": 1,
                "model": b.get("model"),
                "status": "completed",
                "output": [item],
                "usage": {
                    "input_tokens": 120,
                    "output_tokens": 3,
                    "total_tokens": 123,
                    "input_tokens_details": {"cached_tokens": 0},
                    "output_tokens_details": {"reasoning_tokens": 0},
                },
            }
            events = [
                {
                    "type": "response.created",
                    "response": {**result, "status": "in_progress", "output": []},
                },
                {
                    "type": "response.output_item.added",
                    "output_index": 0,
                    "item": {**item, "status": "in_progress", "content": []},
                },
                {
                    "type": "response.content_part.added",
                    "item_id": item["id"],
                    "output_index": 0,
                    "content_index": 0,
                    "part": {"type": "output_text", "text": "", "annotations": []},
                },
                {
                    "type": "response.output_text.delta",
                    "item_id": item["id"],
                    "output_index": 0,
                    "content_index": 0,
                    "delta": text,
                },
                {"type": "response.output_item.done", "output_index": 0, "item": item},
                {"type": "response.completed", "response": result},
            ]
        if not b.get("stream"):
            return web.json_response(result)
        return web.Response(
            text="".join(
                "event: " + e["type"] + "\ndata: " + json.dumps(e) + "\n\n"
                for e in events
            ),
            content_type="text/event-stream",
        )

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", model)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    rows = []
    proxy = await LocalProxy(
        f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}",
        "messages" if host == "claude" else "responses",
        200,
        log=lambda **r: rows.append(r),
    ).start()
    try:
        with tempfile.TemporaryDirectory(prefix="afu-public-client-") as folder:
            (Path(folder) / "codex").mkdir()
            env = {
                "PATH": os.environ["PATH"],
                "HOME": folder,
                "TMPDIR": folder,
                "TERM": "dumb",
                "OPENAI_API_KEY": "fixture",
                "ANTHROPIC_API_KEY": "fixture",
                "CLAUDE_CONFIG_DIR": folder + "/claude",
                "CODEX_HOME": folder + "/codex",
                "DISABLE_TELEMETRY": "1",
                "DISABLE_ERROR_REPORTING": "1",
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            }
            outputs = []
            errors = []
            for turn in range(3):
                prompt = "Reply fixture OK. " + (
                    "Preserve the fixture requirement. " * 30
                    if turn == 0
                    else "Continue."
                )
                extra = (
                    ["-p", prompt, "--model", "claude-sonnet-4-5", "--tools", ""]
                    if host == "claude"
                    else ["exec", "--skip-git-repo-check", "--model", "gpt-4.1", prompt]
                )
                if turn and host == "claude":
                    extra.append("--continue")
                if turn and host == "codex":
                    extra = [
                        "exec",
                        "resume",
                        "--last",
                        "--skip-git-repo-check",
                        "--model",
                        "gpt-4.1",
                        prompt,
                    ]
                cmd, child_env = launch_command(host, binary, extra, env, url=proxy.url)
                process = await asyncio.create_subprocess_exec(
                    *cmd,
                    env=child_env,
                    cwd=folder,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    stdin=asyncio.subprocess.DEVNULL,
                )
                try:
                    out, err = await asyncio.wait_for(process.communicate(), 45)
                except asyncio.TimeoutError:
                    process.kill()
                    out, err = await process.communicate()
                outputs.append(out)
                errors.append(err)
                await asyncio.gather(*proxy.jobs.values())
                if process.returncode:
                    break
            out = b"".join(outputs)
            err = b"".join(errors)
            ok = (
                process.returncode == 0
                and b"fixture OK" in out
                and any(r.get("upstream_success") and r.get("applied") for r in rows)
            )
            return {
                "host": host,
                "status": "passed" if ok else "failed",
                "exit_code": process.returncode,
                "requests": captured,
                "receipts": rows,
                "output_tail": out.decode(errors="replace")[-1000:],
                "error_tail": err.decode(errors="replace")[-1500:],
            }
    finally:
        await proxy.close()
        await runner.cleanup()


async def main():
    for host in __import__("sys").argv[1:] or ["claude", "codex"]:
        print(json.dumps(await check(host), ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
