"""One local launch command per host. Never rewrite a user's persistent config."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path

from .local_proxy import LocalProxy

PLATFORMS = ("claude", "codex", "pi", "dsh")


def install_root():
    value = os.environ.get("AFU_INSTALL_ROOT")
    return Path(value).resolve() if value else Path(__file__).resolve().parents[2]


def worker_env(env, root):
    result = dict(env)
    result.update(
        AFU_CONTEXT_COMPACT_WORKER_COMMAND=sys.executable,
        AFU_CONTEXT_COMPACT_WORKER_ARGS=json.dumps(
            [
                "-m",
                "afu_context",
                "compact",
                "worker",
                "--factory",
                "afu_context.local_worker:create_plugin",
            ]
        ),
        AFU_CONTEXT_COMPACT_WORKER_CWD=str(root),
    )
    return result


def launch_command(
    platform, executable, extra, env, *, url=None, root=None, patch=None
):
    if platform in ("claude", "codex"):
        from afu_host_integrations import claude, codex
        integration = claude if platform == "claude" else codex
        return integration.launch_command(executable, extra, env, url=url)
    result = worker_env(env, root)
    if platform == "pi":
        return [executable, "--extension",
                str(root / "src/afu_host_integrations/pi/dist/index.js"), *extra], result
    return [executable, "--patch", str(patch), *extra], result


class JsonLog:
    def __init__(self, root, *, quiet=False, host="unknown", generation=None):
        from .diagnostics import Journal

        self.quiet = quiet
        self.journal = Journal(host, root, generation=generation)
        self.path = self.journal.path

    def __call__(self, **row):
        self.journal(**row)
        if not self.quiet and row.get("event") in (
            "summary_started",
            "summary_ready",
            "summary_failed",
        ):
            print("[AFU] " + row["event"].replace("_", " "), file=sys.stderr)


def require_model(platform, env):
    if platform == "codex" and env.get("AFU_CODEX_AUTH_MODE") != "chatgpt" and not env.get("OPENAI_API_KEY"):
        raise ValueError(
            "Codex API-key mode requires OPENAI_API_KEY; use --auth chatgpt to reuse the Codex login."
        )
    if platform == "claude" and not (
        env.get("ANTHROPIC_API_KEY") or env.get("ANTHROPIC_AUTH_TOKEN")
    ):
        raise ValueError(
            "Claude launcher requires ANTHROPIC_API_KEY or ANTHROPIC_AUTH_TOKEN. Subscription login is not validated."
        )


def resolve_host_policy(args):
    from .diagnostics import state_root
    from .native_install import read
    from .management import validate_policy
    receipt = read(state_root() / "integrations" / (args.platform + ".json"))
    for attribute, key, variable, cast in (("context_window", "window", "AFU_CONTEXT_WINDOW", int), ("ratio", "ratio", "AFU_TRIGGER_RATIO", float)):
        if not hasattr(args, attribute):
            value = os.environ.get(variable)
            setattr(args, attribute, receipt.get(key) if value is None else (None if value == "auto" else cast(value)))
    validate_policy(args.context_window, args.ratio)


async def launch(args):
    env = dict(os.environ)
    if args.platform == "codex":
        mode = getattr(args, "auth", "auto")
        if mode == "auto":
            mode = "chatgpt" if os.name == "nt" and not env.get("OPENAI_API_KEY") else "api-key"
        env["AFU_CODEX_AUTH_MODE"] = mode
        if mode == "chatgpt" and args.upstream and args.upstream.rstrip('/') != "https://chatgpt.com/backend-api/codex":
            raise ValueError("ChatGPT login uses the official Codex upstream; use --auth api-key for custom upstreams")
    binary = shutil.which(args.platform)
    if not binary:
        raise ValueError(f"{args.platform} is not installed or is not on PATH")
    from .host_command import host_command
    executable = host_command(binary, args.platform, env)
    binary = executable[-1]
    if args.platform in ("pi", "dsh"):
        from .diagnostics import state_root
        from .native_install import read

        if read(state_root() / "integrations" / (args.platform + ".json")).get(
            "removed"
        ):
            extra = (
                args.host_args[1:] if args.host_args[:1] == ["--"] else args.host_args
            )
            child = await asyncio.create_subprocess_exec(*executable, *extra, env=env)
            return await child.wait()
    require_model(args.platform, env)
    root = install_root()
    if (
        args.platform in ("pi", "dsh")
        and not (root / f"src/afu_host_integrations/{args.platform}/dist/index.js").exists()
    ):
        raise ValueError("JS adapters are missing; run ./install.sh --platform all")
    if args.platform in ("pi", "dsh"):
        env["AFU_HOST_CONTEXT_WINDOW_OVERRIDE"] = "auto" if args.context_window is None else str(args.context_window)
        if args.ratio is not None:
            env["AFU_TRIGGER_RATIO"] = str(args.ratio)
        else:
            env.pop("AFU_TRIGGER_RATIO", None)
    state = Path(env.get("AFU_STATE_DIR", Path.home() / ".local/share/afu-context"))
    logger = JsonLog(state / "logs", host=args.platform)
    proxy = None
    child = None
    # The overlay is disposable and never written over the host's own settings.
    with ExitStack() as cleanup, tempfile.TemporaryDirectory(prefix="afu-launch-") as folder:
        try:
            patch = Path(folder) / "dsh.patch.yml"
            extra = (
                args.host_args[1:] if args.host_args[:1] == ["--"] else args.host_args
            )
            dsh_ready = True
            if args.platform == "dsh":
                # Dump composes settings without starting services. Preserve the
                # user's selected profile/overlays; never print its contents.
                options = []
                for i, arg in enumerate(extra):
                    if arg in ("--profile", "--patch") and i + 1 < len(extra):
                        options.extend([arg, extra[i + 1]])
                    elif arg.startswith(("--profile=", "--patch=")):
                        options.append(arg)
                dump = await asyncio.create_subprocess_exec(
                    *executable,
                    *options,
                    "--dump-config",
                    env=env,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                try:
                    tree, _ = await asyncio.wait_for(dump.communicate(), 20)
                except asyncio.TimeoutError:
                    dump.kill()
                    await dump.wait()
                    tree = b""
                if getattr(args, "web_compat", False) and dump.returncode == 0 and b"@deepseek-ai/dsh-web-app" not in tree:
                    print("[AFU] --web-compat only applies to DSH Web profiles; ignored for this profile.", file=sys.stderr)
                if dump.returncode == 0 and b"@deepseek-ai/dsh-web-app" in tree:
                    from .dsh_web import compatibility_profile, profile_name
                    probe = await asyncio.create_subprocess_exec(
                        "node", str(root / "scripts/dsh-web-probe.mjs"),
                        binary, profile_name(extra), env=env,
                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                    )
                    try:
                        details, _ = await asyncio.wait_for(probe.communicate(), 10)
                        info = json.loads(details) if probe.returncode == 0 else {}
                    except (asyncio.TimeoutError, ValueError):
                        if probe.returncode is None: probe.kill(); await probe.wait()
                        info = {}
                    if getattr(args, "web_compat", False):
                        if not info.get("profileDir"):
                            raise ValueError("Cannot resolve DSH Web profile safely; native profile was not changed")
                        extra = cleanup.enter_context(compatibility_profile(info["profileDir"], extra))
                        print("[AFU] DSH Web compatibility: temporary startup-only profile and browser directory picker; original settings unchanged.", file=sys.stderr)
                    elif info.get("patchReload") == "live" and not info.get("hmrCompatible"):
                        raise ValueError("DSH Web HMR API is incompatible. Retry with: afuctx dsh --web-compat -- <your existing DSH arguments>. This uses a temporary profile; native settings stay unchanged.")
                if dump.returncode == 0 and len(tree) <= 4 * 1024 * 1024:
                    prepare = await asyncio.create_subprocess_exec(
                        "node",
                        str(root / "scripts/dsh-overlay.mjs"),
                        str(root / "src/afu_host_integrations/dsh/dist/index.js"),
                        folder,
                        binary,
                        "web-compat" if getattr(args, "web_compat", False) else "default",
                        stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                    content, _ = await prepare.communicate(tree)
                    dsh_ready = prepare.returncode == 0
                    if dsh_ready:
                        patch.write_bytes(content)
                else:
                    dsh_ready = False
                if not dsh_ready:
                    print(
                        "[AFU] DSH profile could not be safely overlaid; starting with native compaction.",
                        file=sys.stderr,
                    )
            if args.platform in ("claude", "codex"):
                protocol = "messages" if args.platform == "claude" else "responses"
                upstream = "https://chatgpt.com/backend-api/codex" if args.platform == "codex" and env.get("AFU_CODEX_AUTH_MODE") == "chatgpt" else (
                    args.upstream
                    or env.get(
                        "ANTHROPIC_BASE_URL"
                        if args.platform == "claude"
                        else "OPENAI_BASE_URL"
                    )
                    or (
                        "https://api.anthropic.com"
                        if args.platform == "claude"
                        else "https://api.openai.com/v1"
                    )
                )
                proxy = await LocalProxy(
                    upstream, protocol, args.context_window, args.ratio, logger
                ).start()
            command, child_env = launch_command(
                args.platform,
                binary,
                extra,
                env,
                url=proxy.url if proxy else None,
                root=root,
                patch=patch,
            )
            if args.platform == "dsh" and not dsh_ready:
                command = [binary, *extra]
            else:
                print(
                    f"[AFU] {args.platform}: local session enabled; logs: {logger.path}",
                    file=sys.stderr,
                )
            child = await asyncio.create_subprocess_exec(*executable[:-1], *command, env=child_env)
            return exit_status(await wait_for_host(child))
        finally:
            if child and child.returncode is None:
                child.terminate()
                try:
                    await asyncio.wait_for(child.wait(), 5)
                except asyncio.TimeoutError:
                    child.kill()
                    await child.wait()
            if proxy:
                await proxy.close()


async def wait_for_host(child):
    """Wait for the host while it owns the terminal.

    Ctrl-C reaches the whole foreground process group; it belongs to the host
    (interrupt a turn), so the launcher ignores it. SIGTERM/SIGHUP sent to the
    launcher are forwarded so the host never outlives its local gateway.
    """
    import signal

    loop = asyncio.get_running_loop()
    installed = []

    def forward(sig):
        if child.returncode is None:
            try:
                child.send_signal(sig)
            except ProcessLookupError:
                pass

    if os.name != "nt":
        for sig, handler in ((signal.SIGINT, lambda: None),
                             (signal.SIGTERM, lambda: forward(signal.SIGTERM)),
                             (signal.SIGHUP, lambda: forward(signal.SIGHUP))):
            try:
                loop.add_signal_handler(sig, handler)
                installed.append(sig)
            except (NotImplementedError, RuntimeError, ValueError):
                pass
    try:
        return await child.wait()
    finally:
        for sig in installed:
            loop.remove_signal_handler(sig)


def exit_status(code):
    """Shell convention for a host killed by a signal: 128 + signal number."""
    return 128 - code if code < 0 else code


HELP = """afuctx {version}: AntAFuContext, local context compression for coding agents

  afuctx                  status of recent sessions
  afuctx status [HOST]    detailed status (--json for machine output)
  afuctx dashboard        open the local dashboard (also: afuctx-admin)
  afuctx doctor [HOST]    check host -> AFU -> model and fix what AFU can
  afuctx off [HOST]       pause: hosts talk to their models directly, nothing is removed
  afuctx on [HOST]        resume after afuctx off
  afuctx --version        print the version
  afuctx --help           this help

  afuctx install HOST     add a host: claude, codex, pi or dsh (dsh: --profile NAME)
  afuctx update           upgrade every installed host on its npm release channel
  afuctx remove HOST      remove AFU from a host; its settings return to before install

Without afuctx on PATH, use: npx {package} install|update|remove ...
"""


SUDO_REFUSAL = ("afuctx: do not run AFU under sudo. AFU keeps its state in your home directory, and files "
                "written as root become unreadable for you. Run the same command again without sudo.")


def under_sudo():
    """Running as root through sudo for a regular user (root's own login is fine)."""
    return os.name == "posix" and os.geteuid() == 0 and bool(os.environ.get("SUDO_USER"))


def main(argv=None):
    values = list(sys.argv[1:] if argv is None else argv)
    if under_sudo() and values[:1] not in (["version"], ["--version"], ["-v"], ["help"], ["--help"], ["-h"]):
        print(SUDO_REFUSAL, file=sys.stderr)
        return 2
    if values[:1] in (["version"], ["--version"], ["-v"]):
        from .diagnostics import build_info
        print(build_info()["version"])
        return 0
    if values[:1] in (["help"], ["--help"], ["-h"]):
        from .diagnostics import build_info, npm_package_spec
        print(HELP.format(version=build_info()["version"], package=npm_package_spec()), end="")
        return 0
    if values[:1] in (["dashboard"], ["admin"]):
        values = ["ui", *values[1:]]
    if values and values[0] in ("install", "upgrade", "status", "remove", "gc", "repair", "off", "on", "doctor"):
        from .management import main as manage

        return manage(values)
    if values[:1] == ["ui"]:
        from .dashboard import main as ui

        return ui(values[1:])
    if values[:1] == ["native"]:
        if len(values) > 1 and values[1] in ("install", "upgrade", "status", "remove"):
            from .management import main as manage
            return manage(values[1:])
        from .native_install import main as native_main
        return native_main(values[1:])
    parser = argparse.ArgumentParser(
        prog="afuctx", description="Local asynchronous context compression"
    )
    sub = parser.add_subparsers(dest="platform", required=True)
    sub.add_parser(
        "doctor", help="check host and adapter availability without calling a model"
    )
    sub.add_parser(
        "native", help="install, inspect or remove normal-login CC/Codex integration"
    )
    for name in ("install", "upgrade", "status", "remove", "ui"):
        sub.add_parser(name, help="unified local management")
    for name in PLATFORMS:
        p = sub.add_parser(name)
        if name == "codex":
            p.add_argument("--auth", choices=("auto", "chatgpt", "api-key"), default="auto")
        p.add_argument(
            "--context-window",
            type=lambda x: None if x == "auto" else int(x),
            default=argparse.SUPPRESS,
        )
        p.add_argument(
            "--ratio",
            type=lambda x: None if x == "auto" else float(x),
            default=argparse.SUPPRESS,
        )
        if name == "dsh":
            p.add_argument("--web-compat", action="store_true", help="use a temporary startup-only Web profile and browser directory picker")
        p.add_argument("--upstream", help="explicit model API base URL")
        p.add_argument("host_args", nargs=argparse.REMAINDER)
    args, unknown = parser.parse_known_args(argv)
    if unknown:
        if args.platform not in PLATFORMS:
            parser.error("unrecognized arguments: " + " ".join(unknown))
        # Host options (e.g. "afu claude -p hi --resume x") belong to the host;
        # AFU's own options are parsed first, everything else is passed through.
        args.host_args = [*unknown, *args.host_args]
    if args.platform in ("claude", "codex"):
        try:
            if not hasattr(args, "context_window"): args.context_window = int(os.environ["AFU_CONTEXT_WINDOW"]) if os.environ.get("AFU_CONTEXT_WINDOW", "auto") != "auto" else None
            if not hasattr(args, "ratio"): args.ratio = float(os.environ["AFU_TRIGGER_RATIO"]) if os.environ.get("AFU_TRIGGER_RATIO", "auto") != "auto" else None
        except ValueError:
            print("AFU: AFU_CONTEXT_WINDOW must be a positive integer or auto, and AFU_TRIGGER_RATIO a number between 0 and 1 or auto", file=sys.stderr)
            return 2
    if args.platform == "doctor":
        print(
            json.dumps(
                {
                    "python": sys.version.split()[0],
                    "hosts": {n: bool(shutil.which(n)) for n in PLATFORMS},
                    "adapters": {
                        n: (
                            install_root() / f"src/afu_host_integrations/{n}/dist/index.js"
                        ).exists()
                        for n in ("pi", "dsh")
                    },
                    "compression_window_default": "auto",
                    "credentials_logged": False,
                },
                indent=2,
            )
        )
        return 0
    try:
        if args.platform in ("pi", "dsh"):
            resolve_host_policy(args)
        return asyncio.run(launch(args))
    except KeyboardInterrupt:
        return 130
    except ValueError as e:
        print(f"AFU: {e}", file=sys.stderr)
        return 2
    except Exception:
        print(
            "AFU: launch failed; check host installation and local permissions",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
