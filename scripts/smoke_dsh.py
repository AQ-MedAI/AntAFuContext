"""Exercise the real DSH CLI and AFU service overlay against a local model fixture.

The fixture serves the DeepSeek Messages API (Anthropic-style /v1/messages
plus /models), which DSH 0.2.x headless uses; AFU's own summary request
arrives on the same route through DSH's ctx.llm."""

import asyncio, json, os, tempfile, shutil
from pathlib import Path
from aiohttp import web


async def main():
    root = Path(__file__).resolve().parents[1]
    calls = []
    binary = os.environ.get("AFU_TEST_DSH") or shutil.which("dsh")
    if not binary:
        print(json.dumps({"host": "dsh", "status": "not_installed"}))
        return

    async def model(req):
        """A DeepSeek Messages (Anthropic-style) fixture: DSH 0.2.2 headless speaks this API."""
        b = await req.json()
        stream = bool(b.get("stream"))
        calls.append({"stream": stream, "model": b.get("model")})
        last = b.get("messages", [])[-1] if b.get("messages") else {}
        text = "".join(block.get("text", "") for block in last.get("content", []) if isinstance(block, dict)) if isinstance(last.get("content"), list) else str(last.get("content", ""))
        reply = "Fixture summary: retain the constraints." if "summary" in text.lower() and not stream else "fixture OK"
        usage = {"input_tokens": 120, "output_tokens": 3}
        if stream:
            events = [
                ("message_start", {"type": "message_start", "message": {"id": "msg_fixture", "type": "message", "role": "assistant", "model": b.get("model"), "content": [], "stop_reason": None, "usage": usage}}),
                ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
                ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": reply}}),
                ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 3}}),
                ("message_stop", {"type": "message_stop"}),
            ]
            return web.Response(
                text="".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events),
                content_type="text/event-stream",
            )
        return web.json_response({"id": "msg_fixture", "type": "message", "role": "assistant", "model": b.get("model"),
                                  "content": [{"type": "text", "text": reply}], "stop_reason": "end_turn", "usage": usage})

    async def models(req):
        return web.json_response({"object": "list", "data": [{"id": "deepseek-v4-flash", "object": "model", "owned_by": "fixture"}]})

    app = web.Application()
    app.router.add_post("/v1/messages", model)
    app.router.add_get("/models", models)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/v1"
    try:
        with tempfile.TemporaryDirectory(prefix="afu-public-pi-") as folder:
            d = Path(folder)
            (d / "models.json").write_text(
                json.dumps(
                    {
                        "providers": {
                            "fixture": {
                                "baseUrl": url,
                                "api": "openai-completions",
                                "apiKey": "fixture",
                                "models": [
                                    {
                                        "id": "test",
                                        "contextWindow": 200000,
                                        "maxTokens": 1000,
                                    }
                                ],
                            }
                        }
                    }
                )
            )
            env = {
                "HOME": folder,
                "PATH": os.environ["PATH"],
                "PI_CODING_AGENT_DIR": folder,
                "OPENAI_API_KEY": "fixture",
                "OPENAI_BASE_URL": url,
                "OPENAI_MODEL": "deepseek-v4-flash",
                "AFU_STATE_DIR": str(d / "state"),
                "AFU_CONTEXT_WINDOW": "200",
                "AFU_TRIGGER_RATIO": "0.1",
                "TERM": "dumb",
            }
            env.update(
                DSH_HOME=str(d / "dsh"),
                DSH_TELEMETRY_DISABLED="1",
                DEEPSEEK_BASE_URL=url,
                DEEPSEEK_API_KEY="fixture",
                AFU_INSTALL_ROOT=str(root),
            )
            if os.environ.get("AFU_TEST_LAUNCHER"):
                env.pop("AFU_INSTALL_ROOT")
            env["PATH"] = str(Path(binary).absolute().parent) + os.pathsep + env["PATH"]
            argv = [
                os.environ.get("AFU_TEST_LAUNCHER", str(root / ".venv/bin/afu")),
                "dsh",
                "--context-window",
                "200",
                "--ratio",
                "0.1",
                "--",
                "--profile",
                "headless",
                "Reply fixture OK. " + ("Retain constraints. " * 50),
            ]
            p = await asyncio.create_subprocess_exec(
                *argv,
                env=env,
                cwd=folder,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                out, err = await asyncio.wait_for(p.communicate(), 45)
            except asyncio.TimeoutError:
                p.kill()
                out, err = await p.communicate()
            passed = (
                p.returncode == 0
                and b"fixture OK" in out
                and any(c["stream"] for c in calls)
                # DSH 0.2.x routes to its own DeepSeek catalog entry.
                and all(str(c["model"]).startswith("deepseek") for c in calls)
            )
            print(
                json.dumps(
                    {
                        "host": "dsh",
                        "status": "passed"
                        if passed
                        else "failed",
                        "exit_code": p.returncode,
                        "calls": calls,
                        "output_tail": out.decode(errors="replace")[-600:],
                        "error_tail": err.decode(errors="replace")[-3500:],
                    }
                )
            )
            if not passed:
                raise RuntimeError("DSH startup/chat acceptance failed")
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
