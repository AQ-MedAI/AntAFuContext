#!/usr/bin/env python3
"""Build a publish-ready npm package; never publish or modify user integrations."""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def npm_command(platform=None):
    if (platform or os.name) != "nt":
        return ["npm"]
    node = shutil.which("node")
    npm = shutil.which("npm.cmd")
    if node:
        candidates = [Path(node).parent / "node_modules/npm/bin/npm-cli.js"]
        if npm:
            candidates.append(Path(npm).parent / "node_modules/npm/bin/npm-cli.js")
        for cli in candidates:
            if cli.is_file():
                # invoke npm via argv, without shell parsing of output paths.
                return [node, str(cli)]
    raise RuntimeError("Node.js with npm is required to build the distribution")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--name", default="antafucontext")
    p.add_argument("--prebuilt", action="store_true", help="use platform packs; build packs before publishing")
    a = p.parse_args()
    out = a.out.resolve()
    if out.exists():
        p.error("output must be a new directory")
    subprocess.run([*npm_command(), "run", "build"], cwd=ROOT, check=True)
    with tempfile.TemporaryDirectory(prefix="afu-wheel-") as folder:
        subprocess.run(
            ["uv", "build", "--wheel", "--out-dir", folder, str(ROOT)]
            if shutil.which("uv")
            else [
                sys.executable,
                "-m",
                "pip",
                "wheel",
                "--no-deps",
                "--wheel-dir",
                folder,
                str(ROOT),
            ],
            check=True,
        )
        wheels = list(Path(folder).glob("afu_context_local-*.whl"))
        if len(wheels) != 1:
            raise RuntimeError("expected one wheel")
        out.mkdir(parents=True)
        (out / "python").mkdir()
        shutil.copy2(wheels[0], out / "python" / wheels[0].name)
    subprocess.run(
        [
            "uv",
            "export",
            "--frozen",
            "--no-dev",
            "--no-emit-project",
            "--no-hashes",
            "--format",
            "requirements-txt",
            "--output-file",
            str(out / "python/constraints.txt"),
        ],
        cwd=ROOT,
        check=True,
        stdout=subprocess.DEVNULL,
    )
    constraints = out / "python/constraints.txt"
    constraints.write_text("\n".join(line for line in constraints.read_text(encoding="utf-8").splitlines() if line.strip() and not line.lstrip().startswith("#")) + "\n", encoding="utf-8")
    (out / "bin").mkdir()
    shutil.copy2(ROOT / "packaging/afu.mjs", out / "bin/afu.mjs")
    shutil.copy2(ROOT / "packaging/runtime.mjs", out / "bin/runtime.mjs")
    shutil.copy2(ROOT / "packaging/platform.mjs", out / "bin/platform.mjs")
    for helper in ("install-process.mjs", "cache-lease.mjs", "prebuilt.mjs", "install-guide.mjs", "host-autoload.py"):
        shutil.copy2(ROOT / "packaging" / helper, out / "bin" / helper)
    for host in ("pi", "dsh"):
        target=out / "platform-locks" / host
        target.mkdir(parents=True)
        for name in ("package.json", "package-lock.json"):
            shutil.copy2(ROOT / "packaging/locks" / host / name, target / name)
    (out / "bin/afu.mjs").chmod(0o755)
    (out / "scripts").mkdir()
    shutil.copy2(ROOT / "scripts/dsh-host.mjs", out / "scripts/dsh-host.mjs")
    shutil.copy2(ROOT / "scripts/dsh-overlay.mjs", out / "scripts/dsh-overlay.mjs")
    shutil.copy2(ROOT / "scripts/dsh-presets.mjs", out / "scripts/dsh-presets.mjs")
    shutil.copy2(ROOT / "scripts/dsh-web-probe.mjs", out / "scripts/dsh-web-probe.mjs")
    for adapter in ("shared/runtime-client", "pi", "dsh"):
        dest = out / "src/afu_host_integrations" / adapter / "dist"
        dest.mkdir(parents=True)
        for source in (ROOT / "src/afu_host_integrations" / adapter / "dist").glob("*.js"):
            if ".test." in source.name:
                continue
            text = source.read_text(encoding="utf-8").replace(
                '"afu-context-compact-runtime-client"',
                '"../../shared/runtime-client/dist/index.js"',
            )
            (dest / source.name).write_text(text, encoding="utf-8")
    shutil.copy2(ROOT / "LICENSE", out / "LICENSE")
    shutil.copy2(ROOT / "CHANGELOG.md", out / "CHANGELOG.md")
    shutil.copy2(ROOT / "packaging/README.md", out / "README.md")
    shutil.copy2(ROOT / "packaging/README.zh-CN.md", out / "README.zh-CN.md")
    release_docs = ("install-notes.md", "install-notes.zh-CN.md", "local-dashboard.md",
                    "local-dashboard.zh-CN.md", "assets/dashboard-overview.jpg", "assets/dashboard-overview.en.jpg")
    benchmark_charts = sorted((ROOT / "docs/assets").glob("longmemeval-native-afu-*.svg"))
    for name in (*release_docs, *(chart.relative_to(ROOT / "docs") for chart in benchmark_charts)):
        target = out / "docs" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / "docs" / name, target)
    project = json.loads((ROOT / "package.json").read_text())
    deps = project["dependencies"]
    deps["@earendil-works/pi-coding-agent"] = "0.84.4"
    platform_deps = {
        "pi": {"@earendil-works/pi-coding-agent": "0.84.4"},
        "dsh": {k:v for k,v in deps.items() if k != "@earendil-works/pi-coding-agent"},
    }
    for host, expected in platform_deps.items():
        actual=json.loads((out / "platform-locks" / host / "package.json").read_text())
        if actual["dependencies"] != expected:
            raise ValueError("platform lock manifest differs from declared dependencies")
    (out / "platform-dependencies.json").write_text(json.dumps(platform_deps, indent=2)+"\n")
    dist_tag = "beta" if project["version"].partition("-")[2].split(".")[0] == "beta" else "latest"
    package = {
        "name": a.name,
        "version": project["version"],
        "type": "module",
        "license": "Apache-2.0",
        "description": "Local asynchronous context compression and diagnostics",
        # npx PACKAGE runs the bin named like the package; afuctx is the command name.
        "bin": {"antafucontext": "bin/afu.mjs", "afuctx": "bin/afu.mjs", "afu": "bin/afu.mjs"},
        "engines": {"node": "^22.19.0 || >=24.0.0"},
        # A new scoped package is private (paid) unless published as public.
        "publishConfig": {"access": "public", "tag": dist_tag},
        "dependencies": {},
        "files": [
            "platform-dependencies.json",
            "platform-locks",
            "docs",
            "bin",
            "python",
            "src/afu_host_integrations",
            "scripts",
            "release.json",
            "README.md",
            "README.zh-CN.md",
            "CHANGELOG.md",
            "LICENSE",
        ],
    }
    if a.prebuilt:
        package["optionalDependencies"] = {f"afu-context-runtime-{platform}": package["version"] for platform in ("darwin-arm64", "linux-x64")}
    (out / "package.json").write_text(json.dumps(package, indent=2) + "\n")
    h = hashlib.sha256()
    for file in sorted(out.rglob("*")):
        if file.is_file():
            h.update(str(file.relative_to(out)).encode())
            h.update(file.read_bytes())
    (out / "release.json").write_text(
        json.dumps(
            {
                "version": package["version"],
                "name": package["name"],
                "dist_tag": dist_tag,
                "build": h.hexdigest(),
                "wheel": wheels[0].name,
                "prebuilt": a.prebuilt,
            },
            indent=2,
        )
        + "\n"
    )
    print(out)


if __name__ == "__main__":
    main()
