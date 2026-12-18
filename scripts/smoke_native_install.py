"""Probe normal CLI entry points using isolated configuration and synthetic OAuth credentials.
This proves transport wiring, not official subscription authorization."""

import asyncio
import base64
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from aiohttp import ClientSession, web

from afu_context.local_proxy import PROMPT
from afu_context.native_install import healthy, install, read, remove_locked, url


async def check(host):
    binary = shutil.which(host)
    if not binary:
        return {"host": host, "status": "not_installed"}
    if os.name == "nt" and (host != "claude" or not binary.lower().endswith(".exe")):
        return {
            "host": host,
            "status": "unsupported",
            "reason": "Windows requires native claude.exe",
        }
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
                "bearer_received": req.headers.get("Authorization", "").startswith(
                    "Bearer "
                ),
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
    state = None
    job_target = None
    try:
        with tempfile.TemporaryDirectory(prefix="afu-native-中文 空格' -") as folder:
            (Path(folder) / "codex").mkdir()
            env = {
                "PATH": os.environ["PATH"],
                "HOME": folder,
                "TMPDIR": folder,
                "TERM": "dumb",
                "HTTPS_PROXY": "http://127.0.0.1:9",
                "HTTP_PROXY": "http://127.0.0.1:9",
                "NO_PROXY": "127.0.0.1,localhost",
                "CLAUDE_CONFIG_DIR": folder + "/claude",
                "CODEX_HOME": folder + "/codex",
                "DISABLE_TELEMETRY": "1",
                "DISABLE_ERROR_REPORTING": "1",
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            }
            if os.name == "nt":
                for key in ("SystemRoot", "WINDIR", "COMSPEC", "PATHEXT"):
                    if key in os.environ:
                        env[key] = os.environ[key]
                env.update(
                    USERPROFILE=folder,
                    TEMP=folder,
                    TMP=folder,
                    APPDATA=str(Path(folder) / "Roaming"),
                    LOCALAPPDATA=str(Path(folder) / "Local"),
                )
                Path(env["APPDATA"]).mkdir()
                Path(env["LOCALAPPDATA"]).mkdir()
            if host == "claude":
                config_dir = Path(env["CLAUDE_CONFIG_DIR"])
                config_dir.mkdir()

                env["CLAUDE_CODE_OAUTH_TOKEN"] = "fixture-not-a-real-oauth-token"
            else:
                config_dir = Path(env["CODEX_HOME"])

                def enc(value):
                    return (
                        base64.urlsafe_b64encode(json.dumps(value).encode())
                        .decode()
                        .rstrip("=")
                    )

                claims = {
                    "sub": "fixture-user",
                    "email": "fixture@example.invalid",
                    "exp": 4102444800,
                    "https://api.openai.com/auth": {
                        "chatgpt_account_id": "fixture-account",
                        "chatgpt_plan_type": "plus",
                        "user_id": "fixture-user",
                    },
                }
                token = enc({"alg": "none"}) + "." + enc(claims) + ".fixture"
                (config_dir / "auth.json").write_text(
                    json.dumps(
                        {
                            "auth_mode": "chatgpt",
                            "OPENAI_API_KEY": None,
                            "tokens": {
                                "id_token": token,
                                "access_token": token,
                                "refresh_token": "fixture",
                                "account_id": "fixture-account",
                            },
                            "last_refresh": datetime.now(UTC).isoformat(),
                        }
                    )
                )
            state = Path(folder) / "afu-native"
            await asyncio.to_thread(
                install,
                host,
                config_dir,
                state,
                upstream=f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}",
                window=200,
                autostart=True,
                service_home=Path(folder),
            )
            record = read(state / "autostart.json")
            job_target = record["task"] if os.name == "nt" else record["disable"][-1]
            # Force a cold start through the user service/host Hook, not a launcher wrapper.
            first_pid = int((state / "pid").read_text())
            os.kill(first_pid, signal.SIGTERM)
            for _ in range(100):
                if not await asyncio.to_thread(healthy, read(state / "service.json")):
                    break
                await asyncio.sleep(0.05)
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
                cmd, child_env = [binary, *extra], env
                process = await asyncio.create_subprocess_exec(
                    *cmd,
                    env=child_env,
                    cwd=folder,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    stdin=asyncio.subprocess.DEVNULL,
                    start_new_session=os.name != "nt",
                    creationflags=subprocess.CREATE_NEW_PROCESS_GROUP
                    if os.name == "nt"
                    else 0,
                )
                try:
                    out, err = await asyncio.wait_for(process.communicate(), 45)
                except TimeoutError:
                    if os.name == "nt":
                        from afu_context.windows_native import executable

                        await asyncio.to_thread(
                            subprocess.run,
                            [
                                executable("taskkill.exe"),
                                "/PID",
                                str(process.pid),
                                "/T",
                                "/F",
                            ],
                            capture_output=True,
                            check=False,
                            timeout=10,
                        )
                    else:
                        os.killpg(process.pid, signal.SIGKILL)
                    out, err = await process.communicate()
                outputs.append(out)
                errors.append(err)
                await asyncio.sleep(0.25)
                rows = [
                    json.loads(line)
                    for file in (state / "logs").glob("*.jsonl")
                    for line in file.read_text(encoding="utf-8").splitlines()
                ]
                if process.returncode:
                    break
            out = b"".join(outputs)
            err = b"".join(errors)
            ok = (
                process.returncode == 0
                and b"fixture OK" in out
                and any(r.get("upstream_success") and r.get("applied") for r in rows)
            )
            if os.name == "nt":
                removed = await asyncio.to_thread(remove_locked, state)
                assert removed["service_autostart_removed"]
                assert "ANTHROPIC_BASE_URL" not in read(
                    config_dir / "settings.json"
                ).get("env", {})
                async with (
                    ClientSession() as c,
                    c.get(url(read(state / "service.json")) + "/fixture-ping") as r,
                ):
                    assert r.status == 200 and await r.json() == {}
            else:
                # Unload only this uniquely labelled fixture job before deleting its files.
                await asyncio.to_thread(
                    subprocess.run,
                    ["launchctl", "bootout", job_target],
                    capture_output=True,
                    check=True,
                    timeout=10,
                )
            job_target = None
            # Stop only this fixture's daemon while the temporary root still exists.
            if (state / "pid").exists():
                try:
                    os.kill(int((state / "pid").read_text()), signal.SIGTERM)
                except ProcessLookupError:
                    pass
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
        if job_target:
            if os.name == "nt":
                from afu_context.windows_native import unregister

                await asyncio.to_thread(unregister, state)
            else:
                await asyncio.to_thread(
                    subprocess.run,
                    ["launchctl", "bootout", job_target],
                    capture_output=True,
                    check=True,
                    timeout=10,
                )
        if state and (state / "pid").exists():
            try:
                os.kill(int((state / "pid").read_text()), signal.SIGTERM)
            except ProcessLookupError:
                pass
        await runner.cleanup()


async def main():
    if sys.platform not in ("darwin", "win32"):
        print("This native service smoke currently targets macOS/Windows.")
        return 1
    failed = False
    for host in sys.argv[1:] or (
        ["claude"] if os.name == "nt" else ["claude", "codex"]
    ):
        result = await check(host)
        print(json.dumps(result, ensure_ascii=True), flush=True)
        failed |= result["status"] != "passed"
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
