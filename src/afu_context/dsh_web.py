"""Opt-in, invocation-local DSH Web compatibility. Never edit native profiles."""
from __future__ import annotations
import json
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path


def launcher_args(args):
    """Split DSH's leading launcher options from the opaque application argv."""
    options = []
    i = 0
    if args and not args[0].startswith("-") and args[0] != "plugin":
        options.append(("--profile", args[0]))
        i += 1
    while i < len(args):
        key, equals, value = args[i].partition("=")
        if key not in ("--profile", "--patch", "--from-default-profile"):
            break
        if not equals:
            if i + 1 == len(args):
                break
            i += 1
            value = args[i]
        options.append((key, value))
        i += 1
    return options, args[i:]


def profile_name(args):
    return dict(launcher_args(args)[0]).get("--profile", "web")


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
        options, app = launcher_args(args)
        patches = [arg for pair in options if pair[0] == "--patch" for arg in pair]
        yield ["--profile", target.name, *patches, *app]
