"""Exercise the real pinned Pi CLI and AFU extension against a local model fixture."""

import asyncio, json, os, tempfile
from pathlib import Path
from aiohttp import web
from afu_context.local_cli import launch_command


async def main():
    root = Path(__file__).resolve().parents[1]
    calls = []

    async def model(req):
        b = await req.json()
        calls.append({"stream": bool(b.get("stream")), "model": b.get("model")})
        text = (
            "Fixture summary: retain the constraints."
            if not b.get("stream")
            else "fixture OK"
        )
        base = {
            "id": "chat_fixture",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": b.get("model"),
        }
        events = [
            {
                **base,
                "choices": [
                    {
                        "index": 0,
                        "delta": {"role": "assistant", "content": text},
                        "finish_reason": None,
                    }
                ],
            },
            {
                **base,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "usage": {
                    "prompt_tokens": 120,
                    "completion_tokens": 3,
                    "total_tokens": 123,
                },
            },
        ]
        if b.get("stream"):
            return web.Response(
                text="".join("data: " + json.dumps(e) + "\n\n" for e in events)
                + "data: [DONE]\n\n",
                content_type="text/event-stream",
            )
        return web.json_response(
            {
                **base,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": text},
                        "finish_reason": "stop",
                    }
                ],
            }
        )

    app = web.Application()
    app.router.add_post("/v1/chat/completions", model)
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
                "OPENAI_MODEL": "test",
                "AFU_STATE_DIR": str(d / "state"),
                "AFU_CONTEXT_WINDOW": "200",
                "AFU_TRIGGER_RATIO": "0.1",
                "TERM": "dumb",
            }
            argv, env = launch_command(
                "pi",
                str(root / "node_modules/.bin/pi"),
                [
                    "--print",
                    "--no-extensions",
                    "--no-tools",
                    "--no-skills",
                    "--no-context-files",
                    "--provider",
                    "fixture",
                    "--model",
                    "test",
                    "Reply fixture OK. " + ("Retain constraints. " * 50),
                ],
                env,
                root=root,
            )
            if os.environ.get("AFU_TEST_LAUNCHER"):
                env["PATH"] = str(root / "node_modules/.bin") + os.pathsep + env["PATH"]
                argv = [
                    os.environ["AFU_TEST_LAUNCHER"],
                    "pi",
                    "--context-window",
                    "200",
                    "--ratio",
                    "0.1",
                    "--",
                    *argv[3:],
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
            print(
                json.dumps(
                    {
                        "host": "pi",
                        "status": "passed"
                        if p.returncode == 0 and b"fixture OK" in out
                        else "failed",
                        "exit_code": p.returncode,
                        "calls": calls,
                        "output_tail": out.decode(errors="replace")[-600:],
                        "error_tail": err.decode(errors="replace")[-1400:],
                    }
                )
            )
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
