#!/usr/bin/env python3
"""Install this checkout into a versioned isolated local environment."""

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import venv
from pathlib import Path


def windows_launcher_text(generation, python):
    def quoted(value):
        return "'" + str(value).replace("'", "''") + "'"

    ps_text = (
        "$ErrorActionPreference = 'Stop'\n$env:AFU_INSTALL_ROOT = "
        + quoted(generation)
        + "\n& "
        + quoted(python)
        + " -c "
        + quoted("from afu_context.local_cli import main; raise SystemExit(main())")
        + " @args\nexit $LASTEXITCODE\n"
    )
    cmd = '@echo off\r\nrem afu_context.local_cli\r\npowershell.exe -NoProfile -File "%~dp0afu.ps1" %*\r\nexit /b %ERRORLEVEL%\r\n'
    return ps_text, cmd


def main():
    p = argparse.ArgumentParser()
    p.add_argument(
        "--platform", choices=["all", "claude", "codex", "pi", "dsh"], default="all"
    )
    p.add_argument(
        "--prefix", type=Path, default=Path.home() / ".local/share/afu-context"
    )
    p.add_argument("--bin-dir", type=Path, default=Path.home() / ".local/bin")
    p.add_argument(
        "--native",
        action="store_true",
        help="install normal-login CC/Codex routing and a user background service",
    )
    args = p.parse_args()
    if os.name == "nt" and args.native and args.platform != "claude":
        p.error("Windows native integration currently supports --platform claude")
    if args.native and args.platform not in ("claude", "codex"):
        p.error("--native requires --platform claude or --platform codex")
    if sys.version_info < (3, 11):  # noqa: UP036 -- installer runs before package requirements apply
        p.error("Python 3.11+ is required")
    root = Path(__file__).resolve().parents[1]
    if args.platform in ("all", "pi", "dsh"):
        if not shutil.which("npm"):
            p.error("Node.js 22.19+ and npm are required for Pi/DSH")
        version = (
            subprocess.check_output(["node", "--version"], text=True)
            .strip()
            .lstrip("v")
            .split(".")
        )
        if tuple(map(int, version[:2])) < (22, 19):
            p.error("Node.js 22.19+ is required")
    args.bin_dir = args.bin_dir.expanduser().resolve()
    existing = args.bin_dir / ("afu.cmd" if os.name == "nt" else "afu")
    if existing.exists() and "afu_context.local_cli" not in existing.read_text(
        encoding="utf-8-sig"
    ):
        p.error("Refusing to overwrite an unrelated afu launcher; choose --bin-dir")
    prefix = args.prefix.expanduser().resolve()
    prefix.mkdir(parents=True, exist_ok=True)
    # Install into a new generation. A running old session keeps its own files.
    generation = Path(tempfile.mkdtemp(prefix="runtime-", dir=prefix))
    envdir = generation / "venv"
    uv = shutil.which("uv")
    if uv:
        subprocess.run(
            [uv, "venv", "--python", sys.executable, str(envdir)], check=True
        )
        python = envdir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        subprocess.run(
            [
                uv,
                "pip",
                "install",
                "--python",
                str(python),
                "-r",
                str(root / "requirements.lock"),
                str(root),
            ],
            check=True,
        )
    else:
        venv.EnvBuilder(with_pip=True).create(envdir)
        python = envdir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        subprocess.run(
            [
                str(python),
                "-m",
                "pip",
                "install",
                "-r",
                str(root / "requirements.lock"),
                str(root),
            ],
            check=True,
        )
    if args.platform in ("all", "pi", "dsh"):
        subprocess.run(["npm", "ci", "--ignore-scripts"], cwd=root, check=True)
        subprocess.run(["npm", "run", "build"], cwd=root, check=True)
        shutil.copytree(
            root / "src/afu_host_integrations",
            generation / "src/afu_host_integrations",
            ignore=shutil.ignore_patterns("node_modules", "src", "*.map"),
        )
        (generation / "scripts").mkdir()
        for script in ("dsh-overlay.mjs", "dsh-host.mjs", "dsh-presets.mjs", "dsh-web-probe.mjs"):
            shutil.copy2(root / "scripts" / script, generation / "scripts" / script)
        shutil.copy2(root / "package.json", generation / "package.json")
        shutil.copy2(root / "package-lock.json", generation / "package-lock.json")
        subprocess.run(
            ["npm", "ci", "--ignore-scripts", "--omit=dev"], cwd=generation, check=True
        )
    args.bin_dir.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        launcher = args.bin_dir / "afu.cmd"

        ps_launcher = args.bin_dir / "afu.ps1"
        if (
            ps_launcher.exists()
            and "afu_context.local_cli"
            not in ps_launcher.read_text(encoding="utf-8-sig")
        ):
            p.error("Refusing to overwrite an unrelated afu.ps1 launcher")
        ps_text, text = windows_launcher_text(generation, python)
        fd, ps_name = tempfile.mkstemp(prefix=".afu-install-", dir=args.bin_dir)
        with os.fdopen(fd, "w", encoding="utf-8-sig", newline="") as stream:
            stream.write(ps_text)
        Path(ps_name).replace(ps_launcher)
    else:
        import shlex

        launcher = args.bin_dir / "afu"
        text = (
            "#!/bin/sh\nexport AFU_INSTALL_ROOT="
            + shlex.quote(str(generation))
            + "\nexec "
            + shlex.quote(str(python))
            + " -c "
            + shlex.quote(
                "from afu_context.local_cli import main; raise SystemExit(main())"
            )
            + ' "$@"\n'
        )
    fd, name = tempfile.mkstemp(prefix=".afu-install-", dir=args.bin_dir)
    os.close(fd)
    temporary = Path(name)
    temporary.write_text(text, encoding="utf-8", newline="")
    temporary.chmod(0o755)
    temporary.replace(launcher)
    if args.native:
        subprocess.run(
            [str(python), "-m", "afu_context.native_install", "install", args.platform],
            check=True,
        )
    if args.native:
        print(
            f"Native integration installed. Start a new {args.platform} session normally."
        )
    print(
        f"Installed: {launcher}\nRun: {launcher} doctor\nThen: {launcher} <claude|codex|pi|dsh> -- <host arguments>"
    )


if __name__ == "__main__":
    main()
