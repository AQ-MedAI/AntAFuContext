"""Exercise the real DSH CLI and AFU service overlay against a local model fixture.

The fixture serves the DeepSeek Messages API (Anthropic-style /v1/messages
plus /models), which DSH headless uses; AFU's own summary request
arrives on the same route through DSH's ctx.llm."""

import asyncio, json, os, tempfile, shutil
from pathlib import Path
from aiohttp import web

SUMMARY_MARKER = "AFU-DSH-fixture-checkpoint"


def json_rows(data):
    for line in data.splitlines():
        try:
            row = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if isinstance(row, dict):
            yield row


def session_id(data):
    return next((row["sessionId"] for row in json_rows(data)
                 if row.get("type") == "session" and isinstance(row.get("sessionId"), str)
                 and row["sessionId"]), None)


def host_version(binary):
    for parent in Path(binary).resolve().parents:
        try:
            package = json.loads((parent / "package.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if package.get("name") == "@deepseek-ai/dsh":
            return package.get("version")
    return "unknown"


async def main():
    root = Path(__file__).resolve().parents[1]
    calls = []
    binary = os.environ.get("AFU_TEST_DSH") or shutil.which("dsh")
    if not binary:
        print(json.dumps({"host": "dsh", "status": "not_installed"}))
        return

    async def model(req):
        """A DeepSeek Messages (Anthropic-style) fixture: DSH headless speaks this API."""
        b = await req.json()
        stream = bool(b.get("stream"))
        last = b.get("messages", [])[-1] if b.get("messages") else {}
        text = "".join(block.get("text", "") for block in last.get("content", []) if isinstance(block, dict)) if isinstance(last.get("content"), list) else str(last.get("content", ""))
        # DSH streams both chat and summary requests. Only the AFU prompt
        # gets this marker, so native fallback cannot pass the resume check.
        summary = "Summarize the supplied conversation" in text
        calls.append({"stream": stream, "model": b.get("model"), "summary": summary,
                      "resumed_with_summary": not summary and "Repeat the answer." in text
                      and SUMMARY_MARKER in json.dumps(b.get("messages", []))})
        reply = f"<summary>{SUMMARY_MARKER}</summary>" if summary else "fixture OK"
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
        with tempfile.TemporaryDirectory(prefix="afu-public-dsh-") as folder:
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
                "TMPDIR": folder,
                "PATH": os.environ["PATH"],
                "PI_CODING_AGENT_DIR": folder,
                "OPENAI_API_KEY": "fixture",
                "OPENAI_BASE_URL": url,
                "OPENAI_MODEL": "deepseek-v4-flash",
                "AFU_STATE_DIR": str(d / "state"),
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
            # A host can disable just the commands row and still compact.
            # Query the active agent's command registry on both launches.
            probe = d / "check-commands.mjs"
            probe.write_text("""
export const inject = ['commands'];
export function apply(ctx) {
  ctx.on('agent/status', ({agent, status}) => {
    if (status !== 'idle') return;
    const names = ctx.commands.list(agent).map(command => command.name);
    if (names.includes('afuctx-status') && names.includes('afuctx-dashboard'))
      process.stderr.write('AFU_COMMANDS_ACTIVE\\n');
  });
}
""")
            pressure = d / "pressure.yml"
            pressure.write_text(
                "- id: compaction-basic\n  config: {thresholdRatio: 0.025, retainTokens: 0}\n"
                f"- insert:\n    - id: check-commands\n      name: {json.dumps(probe.as_uri())}\n"
            )
            argv = [
                os.environ.get("AFU_TEST_LAUNCHER", str(root / ".venv/bin/afu")),
                "dsh",
                "--context-window",
                "200000",
                "--ratio",
                "0.01",
                "--",
                "headless",
                "--patch", str(pressure), "--json",
            ]

            async def turn(*args, task=None):
                p = await asyncio.create_subprocess_exec(
                    *argv, *args, env=env, cwd=folder,
                    stdin=asyncio.subprocess.PIPE if task else asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                )
                try:
                    out, err = await asyncio.wait_for(p.communicate(task), 60)
                except asyncio.TimeoutError:
                    p.kill()
                    out, err = await p.communicate()
                return p, out, err

            # Resume a real session above DSH's pressure threshold. A single
            # successful reply can also come from native fallback.
            p, out, err = await turn("-", task=b"Reply fixture OK. " + b"Retain constraints. " * 12000)
            session = session_id(out) if p.returncode == 0 else None
            commands_active = b"AFU_COMMANDS_ACTIVE" in err
            if session:
                p, out, resume_err = await turn("--session-id", session, "Repeat the answer.")
                commands_active = commands_active and b"AFU_COMMANDS_ACTIVE" in resume_err
                err += resume_err
            elif p.returncode == 0:
                err += b"\nNo sessionId in DSH headless output"
            rows = [row
                    for path in (d / "state/logs").glob("events-dsh-adapter-*.jsonl")
                    for row in json_rows(path.read_bytes()) if "event" in row and "time" in row]
            rows.sort(key=lambda row: row["time"])
            events = [row["event"] for row in rows]
            receipts = [row.get("applied") for row in rows if row["event"] == "request_receipt"]
            passed = (
                session is not None and p.returncode == 0
                and b"fixture OK" in out
                and commands_active
                and any(c["stream"] for c in calls)
                and any(c["summary"] for c in calls)
                and any(c["resumed_with_summary"] for c in calls)
                and "runtime_started" in events
                and "summary_ready" in events and "summary_applied" in events
                and events.index("summary_ready") < events.index("summary_applied")
                and any(row["event"] == "request_receipt" and row.get("applied") is True
                        for row in rows[events.index("summary_applied") + 1:])
                and all(str(c["model"]).startswith("deepseek") for c in calls)
            )
            print(
                json.dumps(
                    {
                        "host": "dsh",
                        "host_version": host_version(binary),
                        "status": "passed"
                        if passed
                        else "failed",
                        "exit_code": p.returncode,
                        "commands_active": commands_active,
                        "request_receipts_applied": receipts,
                        "calls": calls,
                        "adapter_events": events,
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
