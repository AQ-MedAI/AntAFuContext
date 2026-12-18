"""Resolve known npm hosts on Windows without cmd.exe argument expansion."""
import json
import os
import shutil
from pathlib import Path

PACKAGES = {"pi": "@earendil-works/pi-coding-agent", "dsh": "@deepseek-ai/dsh"}


def host_command(binary, host, env=None, *, platform=None):
    if (platform or os.name) != "nt" or Path(binary).suffix.lower() not in (".cmd", ".bat") or host not in PACKAGES:
        return [str(binary)]
    folder = Path(binary).resolve().parent
    package = PACKAGES[host]
    for root in (folder / "node_modules" / package, folder.parent / package):
        manifest = root / "package.json"
        if not manifest.is_file():
            continue
        data = json.loads(manifest.read_text(encoding="utf-8"))
        entry = data.get("bin", {})
        entry = entry.get(host) if isinstance(entry, dict) else entry
        if data.get("name") != package or not isinstance(entry, str):
            continue
        target = (root / entry).resolve()
        # only the declared entry inside the fixed host package; never
        # execute shim text, interpolate arguments, or invoke a command shell.
        if not target.is_relative_to(root.resolve()) or not target.is_file():
            raise ValueError("Invalid npm host entry")
        node = (env or os.environ).get("AFU_NODE") or shutil.which("node", path=(env or os.environ).get("PATH"))
        if not node:
            raise ValueError("Node.js is required for the npm host")
        return [node, str(target)]
    raise ValueError(f"Cannot resolve {host} npm entry; reinstall the host with npm")
