"""Opt-in, invocation-local DSH Web compatibility. Never edit native profiles."""
from __future__ import annotations
import json
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path


def profile_name(args):
    name = "web"
    for i, arg in enumerate(args):
        if arg == "--profile" and i + 1 < len(args): name = args[i + 1]
        elif arg.startswith("--profile="): name = arg.split("=", 1)[1]
    return name


@contextmanager
def compatibility_profile(original, args):
    original = Path(original).resolve(strict=True)
    # the path comes from the installed host's resolver, never a remote
    # response. Only a private sibling owned by this invocation is writable.
    with tempfile.TemporaryDirectory(prefix="afu-web-", dir=original.parent) as folder:
        target = Path(folder)
        shutil.copytree(original, target, dirs_exist_ok=True, symlinks=True,
                        ignore=shutil.ignore_patterns("node_modules"))
        modules = original / "node_modules"
        if modules.exists(): (target / "node_modules").symlink_to(modules, target_is_directory=True)
        manifest = target / "package.json"
        data = json.loads(manifest.read_text())
        data.setdefault("dsh", {}).setdefault("profile", {})["patchReload"] = "startup"
        # Detach a copied symlink before writing so its source is never changed.
        manifest.unlink()
        manifest.write_text(json.dumps(data) + "\n")
        extra = []
        skip = False
        for arg in args:
            if skip: skip = False; continue
            if arg == "--profile": skip = True; continue
            if arg.startswith("--profile="): continue
            extra.append(arg)
        yield ["--profile", target.name, *extra]
