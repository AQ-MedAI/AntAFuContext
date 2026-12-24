"""Install npm-hosted AFU extensions in Pi and DSH's normal discovery paths."""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from afu_context import native_install as fs
from afu_context.diagnostics import state_root
from afu_context.management import report, validate_policy
from afu_context.host_command import host_command
from afu_context.platform_runtime import redirected


def node_binary():
    """The Node.js running this launcher (npx), so Windows needs no PATH lookup."""
    return os.environ.get("AFU_NODE") or shutil.which("node") or "node"


def dsh_command():
    """argv that starts DSH, plus the path of its real entry script.

    npm installs a POSIX symlink to lib/bin.js, but on Windows a dsh.cmd shim
    that subprocess cannot run without a shell. Running node on the package's
    own entry script works on both and needs no shell.
    """
    found = shutil.which("dsh")
    if not found:
        raise ValueError("dsh is not installed")
    if not WINDOWS():
        return [found], os.path.realpath(found)
    command = host_command(found, "dsh", platform="nt")
    return command, command[-1]


def run(*args, stdin=None):
    args = [str(a) for a in args]
    if args and args[0] == "node":
        args[0] = node_binary()
    result = subprocess.run(
        args, input=stdin, capture_output=True, text=True, encoding="utf-8" if WINDOWS() else None, timeout=30
    )
    if result.returncode:
        raise ValueError("Host configuration could not be loaded")
    return result.stdout


def WINDOWS():
    return os.name == "nt"


def is_link(path):
    """A symlink, or on Windows a directory junction (both point elsewhere)."""
    if WINDOWS():
        return redirected(path)
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    return bool(is_junction and is_junction())


def create_junction(target, link):
    import _winapi
    # native junction API preserves literal paths without cmd expansion.
    _winapi.CreateJunction(target, link)


def link_directory(link, target):
    """Point link at target. Windows uses a junction: no admin rights needed."""
    if WINDOWS():
        create_junction(str(target), str(link))
        return
    link.symlink_to(target, target_is_directory=True)


def unlink_directory(link):
    if WINDOWS() and not link.is_symlink():
        os.rmdir(link)  # Removes the junction itself, never the target files.
    else:
        link.unlink()


def write_owned(file, content, marker):
    if file.is_symlink():
        raise ValueError("Refusing to replace an extension symlink")
    if file.exists() and file.read_text(encoding="utf-8" if WINDOWS() else None) == content:
        return
    if file.exists() and not file.read_text(encoding="utf-8" if WINDOWS() else None).startswith(marker):
        raise ValueError("Existing extension belongs to another installation")
    fs.atomic(file, content)


# Host releases AFU is built and tested against. Older releases lack hooks the
# adapters need (Pi below 0.84.3: agent_settled / session_compact_failed /
# buildContextEntries; DSH 0.1.x: a different session format).
SUPPORTED = {
    "pi": {"package": "@earendil-works/pi-coding-agent", "ranges": [((0, 84, 3), (2, 0, 0))],
           "range": ">=0.84.3 <2", "upgrade": "npm install -g @earendil-works/pi-coding-agent"},
    "dsh": {"package": "@deepseek-ai/dsh",
            "range": ">=0.2.2-rc.1 <0.2.3-0 || >=0.3.0-rc.1 <0.4.0-0",
            "upgrade": "npm install -g @deepseek-ai/dsh@0.3.0-rc.5"},
}
LEGACY_PI_PACKAGE = "@mariozechner/pi-coding-agent"


def semver_key(version):
    """SemVer 2.0 precedence. Build metadata is validated but ignored."""
    if not isinstance(version, str):
        return None
    match = re.fullmatch(
        r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
        r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
        r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?", version)
    if not match:
        return None
    major, minor, patch, pre = match.groups()
    identifiers = []
    for part in pre.split(".") if pre else ():
        if part.isdigit():
            if len(part) > 1 and part.startswith("0"):
                return None
            identifiers.append((0, len(part), part))
        else:
            identifiers.append((1, part))
    return tuple((len(n), n) for n in (major, minor, patch)), pre is None, identifiers


def supported_dsh(version):
    current = semver_key(version)
    if current is None:
        return False
    for interval in SUPPORTED["dsh"]["range"].split(" || "):
        lower, upper = interval.split()
        if semver_key(lower.removeprefix(">=")) <= current < semver_key(upper.removeprefix("<")):
            return True
    return False


def _version_tuple(text):
    m = re.match(r"(\d+)\.(\d+)\.(\d+)", text or "")
    return tuple(int(x) for x in m.groups()) if m else None


def host_package(host):
    """(package name, version) of the host on PATH, read from its own package.json."""
    found = shutil.which(host)
    if not found:
        return None, None
    path = Path(os.path.realpath(found))
    for parent in path.parents:
        manifest = parent / "package.json"
        if manifest.is_file():
            try:
                data = json.loads(manifest.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return None, None
            if data.get("name") in (SUPPORTED[host]["package"], LEGACY_PI_PACKAGE):
                return data["name"], data.get("version")
        if parent.name == "node_modules":
            break
    return None, None


def check_host_version(host):
    """Refuse an unsupported host before anything is written. Returns the version."""
    if os.environ.get("AFU_SKIP_HOST_VERSION_CHECK") == "1":
        return None
    spec = SUPPORTED[host]
    name, version = host_package(host)
    if name is None:
        # Not an npm install AFU can read (a custom build or wrapper): no claim.
        return None
    if name == LEGACY_PI_PACKAGE:
        raise ValueError(
            f"Pi {version} ({name}) is not supported; AFU needs {spec['package']} {spec['range']}. "
            f"Upgrade with: npm uninstall -g {LEGACY_PI_PACKAGE} && {spec['upgrade']}")
    if host == "dsh":
        supported = supported_dsh(version)
    else:
        current = _version_tuple(version)
        supported = current is not None and any(low <= current < high for low, high in spec["ranges"])
    if not supported:
        raise ValueError(
            f"{host} {version} is not supported; AFU needs {spec['package']} {spec['range']}. "
            f"Upgrade with: {spec['upgrade']}")
    return version


def pi_loads_from_directory(extensions_dir, entry):
    """Whether Pi's directory discovery loads entry (Pi loads only index.ts/index.js,
    or a package.json manifest, when the extensions directory has one)."""
    if (extensions_dir / "package.json").is_file():
        try:
            manifest = json.loads((extensions_dir / "package.json").read_text(encoding="utf-8"))
            listed = (manifest.get("pi") or {}).get("extensions") or []
            if any((extensions_dir / item).resolve() == entry.resolve() for item in listed):
                return True
            if listed:
                return False
        except (OSError, ValueError, AttributeError):
            pass
    return not ((extensions_dir / "index.ts").exists() or (extensions_dir / "index.js").exists())


def register_pi_setting(agent, entry):
    """List entry in <agent>/settings.json "extensions" when discovery would skip it.

    Only AFU's own path is appended; other entries stay as they are. Returns
    True when AFU added it (removal then takes it out again), False when it was
    already listed by someone else or not needed.
    """
    if pi_loads_from_directory(entry.parent, entry):
        return False
    path = agent / "settings.json"
    config = fs.read(path) if path.exists() else {}
    if not isinstance(config, dict):
        raise ValueError("Pi settings.json is not a JSON object; user file preserved")
    listed = config.get("extensions", [])
    if not isinstance(listed, list):
        raise ValueError("Pi settings.json extensions is not a list; user file preserved")
    if any(isinstance(item, str) and Path(item).expanduser() == entry for item in listed):
        return False
    config["extensions"] = [*listed, str(entry)]
    fs.write(path, config)
    return True


def unregister_pi_setting(agent, entry):
    path = agent / "settings.json"
    config = fs.read(path) if path.exists() else {}
    listed = config.get("extensions") if isinstance(config, dict) else None
    if not isinstance(listed, list) or str(entry) not in listed:
        return
    config["extensions"] = [item for item in listed if item != str(entry)]
    if not config["extensions"]:
        config.pop("extensions")
    fs.write(path, config)


def install_pi(root, adapter, settings, previous):
    agent = (
        Path(os.environ.get("PI_CODING_AGENT_DIR", "~/.pi/agent"))
        .expanduser()
        .resolve()
    )
    entry = agent / "extensions" / "afu-context.ts"
    if previous and str(entry) != previous["entry"]:
        raise ValueError(
            "Remove the previous Pi agent registration before switching directories"
        )
    if (
        entry.exists()
        and previous
        and hashlib.sha256(entry.read_bytes()).hexdigest() != previous["digest"]
    ):
        raise ValueError("Pi extension changed since installation; user file preserved")
    marker = "// Managed by AFU " + root.as_uri() + "\n"
    # The explicit launcher supplies its own extension; avoid installing hooks twice.
    # A file: URL imports on every OS (a bare "C:\\..." path is not a valid specifier).
    body = marker + "import register from " + json.dumps(Path(adapter).resolve().as_uri()) + ";\n"
    body += "export default function(pi) {\n if (process.env.AFU_EXPLICIT_EXTENSION === 'pi' || (process.env.AFU_CONTEXT_COMPACT_WORKER_COMMAND && process.argv.some(a => a.replace(/\\\\/g, '/').endsWith('/afu_host_integrations/pi/dist/index.js')))) return;\n"
    body += (
        " Object.assign(process.env, "
        + json.dumps(settings)
        + ");\n register(pi);\n}\n"
    )
    write_owned(entry, body, marker)
    added = register_pi_setting(agent, entry) or bool(previous and previous.get("settings_entry"))
    return {"entry": str(entry), "digest": hashlib.sha256(body.encode()).hexdigest(),
            **({"settings_entry": True} if added else {})}


def profile_manifest(command, entry, platform, profile):
    tree = run(*command, "--profile", profile, "--dump-config")
    info = json.loads(
        run("node", platform / "scripts/dsh-web-probe.mjs", entry, profile)
    )
    return Path(info["profileDir"]) / "package.json", tree


def install_dsh(root, platform, adapter, settings, profile, previous):
    command, binary = dsh_command()
    manifest, tree = profile_manifest(command, binary, platform, profile)
    if previous and previous["manifest"] != str(manifest):
        raise ValueError(
            "DSH profile directory changed; existing registration preserved"
        )
    profile_dir = manifest.parent
    key = hashlib.sha256(str(profile_dir).encode()).hexdigest()[:20]
    bundle_name = "afu-context-profile-" + key
    bundle = root / "autoload" / key
    entry = bundle / "provider.mjs"
    link = profile_dir / "node_modules" / bundle_name
    marker = "// Managed by AFU " + root.as_uri() + "\n"
    original = manifest.read_text(encoding="utf-8" if WINDOWS() else None)
    config = json.loads(original)
    bundles = config["dsh"]["profile"]["bundles"]
    deps = config.setdefault("dependencies", {})
    if any(name.split("/")[-1] in {"afu-dsh-plugin", "antafucontext-dsh-plugin"}
           for name in (*deps, *bundles) if isinstance(name, str)):
        raise ValueError("AFU is already installed in this profile with dsh plugin add; remove the plugin first")
    owned_dep = "file:" + str(bundle)
    if is_link(link.parent):
        raise ValueError("Cannot register a bundle in a shared node_modules symlink")
    if (is_link(link) and link.resolve() != bundle.resolve()) or (
        link.exists() and not is_link(link)
    ):
        raise ValueError("Existing DSH bundle directory conflicts with AFU")
    if bundle_name in deps and deps[bundle_name] != owned_dep:
        raise ValueError("DSH bundle dependency has been edited")
    if bundle_name in bundles and deps.get(bundle_name) != owned_dep:
        raise ValueError("DSH bundle is not owned by this installation")
    bundle.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Bundle membership is read on host startup. Never edit watched cordis.patch.yml.
    # A registered bundle whose files are gone (state directory cleared) is
    # rebuilt the same way as a new one.
    if bundle_name not in bundles or not (bundle / "package.json").exists() or not (bundle / "cordis.patch.yml").exists():
        if bundle_name in bundles:
            bundles.remove(bundle_name)
            deps.pop(bundle_name, None)
            fs.write(manifest, config)
            original = manifest.read_text(encoding="utf-8" if WINDOWS() else None)
            tree = run(*command, "--profile", profile, "--dump-config")
        patches = run(
            "node",
            platform / "scripts/dsh-overlay.mjs",
            entry,
            bundle,
            binary,
            stdin=tree,
        )
        preset = bundle / "presets.mjs"
        if preset.exists():
            old_arg = ", " + json.dumps(str(bundle), ensure_ascii=not WINDOWS()) + ");"
            source = preset.read_text(encoding="utf-8" if WINDOWS() else None)
            if old_arg not in source:
                raise ValueError("Unsupported preset loader format")
            cleanup = (
                "import {mkdtempSync,rmSync} from 'node:fs';\n"
                "import {tmpdir} from 'node:os';\nimport {join} from 'node:path';\n"
                "const scratch=mkdtempSync(join(tmpdir(),'afu-dsh-presets-'));\n"
                "process.once('exit',()=>rmSync(scratch,{recursive:true,force:true}));\n"
            )
            fs.atomic(preset, cleanup + source.replace(old_arg, ", scratch);"))
        fs.atomic(bundle / "cordis.patch.yml", patches)
        fs.write(
            bundle / "package.json",
            {
                "name": bundle_name,
                "version": "1.0.0",
                "dsh": {"bundle": {"patch": "./cordis.patch.yml"}},
            },
        )
    content = marker + "Object.assign(process.env," + json.dumps(settings) + ");\n"
    # Extend the engine the running DSH ships (its session format changes
    # between releases); fall back to AFU's bundled copy if it cannot be found.
    content += (
        "import {loadDshHost} from " + json.dumps((platform / "scripts/dsh-host.mjs").as_uri()) + ";\n"
        "globalThis.__afuDshHost = await loadDshHost(process.argv[1], " + json.dumps(str(binary)) + ");\n"
        "export default (await import(" + json.dumps(adapter.as_uri()) + ")).default;\n"
    )
    write_owned(entry, content, marker)
    # /afuctx-status and /afuctx-dashboard (overlay inserts commands.mjs beside the provider).
    write_owned(bundle / "commands.mjs",
                marker + "Object.assign(process.env," + json.dumps(settings) + ");\n"
                + "export * from " + json.dumps((Path(adapter).parent / "commands.js").as_uri()) + ";\n"
                + "export { default } from " + json.dumps((Path(adapter).parent / "commands.js").as_uri()) + ";\n",
                marker)
    created_link = not link.exists()
    if created_link:
        link.parent.mkdir(parents=True, exist_ok=True)
        link_directory(link, bundle)
    if bundle_name not in bundles:
        bundles.append(bundle_name)
        deps[bundle_name] = owned_dep
        written = False
        try:
            if manifest.read_text(encoding="utf-8" if WINDOWS() else None) != original:
                raise ValueError("Concurrent DSH configuration change")
            fs.write(manifest, config)
            written = True
            composed = run(*command, "--profile", profile, "--dump-config")
            # The composed tree may print paths with either separator.
            flat = composed.replace("\\\\", "/").replace("\\", "/")
            if not any(
                (str(p).replace("\\", "/") in flat or (WINDOWS() and p.as_uri() in composed))
                for p in (entry, bundle / "presets.mjs")
            ):
                raise ValueError("DSH did not resolve the AFU provider")
        except Exception:
            try:
                if written and fs.read(manifest) == config:
                    fs.atomic(manifest, original)
            finally:
                if created_link and is_link(link) and link.resolve() == bundle.resolve():
                    unlink_directory(link)
            raise
    return {"manifest": str(manifest), "bundle": str(bundle), "name": bundle_name}


def remove_record(host, record):
    if host == "pi":
        entry = Path(record["entry"])
        if entry.exists():
            if (
                entry.is_symlink()
                or hashlib.sha256(entry.read_bytes()).hexdigest() != record["digest"]
            ):
                raise ValueError(
                    "Pi extension changed since installation; user file preserved"
                )
            entry.unlink()
        if record.get("settings_entry"):
            unregister_pi_setting(entry.parent.parent, entry)
        return
    manifest, name = Path(record["manifest"]), record["name"]
    config = fs.read(manifest)
    if not config:
        return
    bundles = config["dsh"]["profile"]["bundles"]
    deps = config.get("dependencies", {})
    if name in deps and deps[name] != "file:" + record["bundle"]:
        raise ValueError(
            "DSH dependency changed since installation; user file preserved"
        )
    if name in bundles and name not in deps:
        raise ValueError("DSH bundle ownership changed; user configuration preserved")
    if name in bundles:
        bundles.remove(name)
    deps.pop(name, None)
    fs.write(manifest, config)
    # Keep bundle files for running sessions (some presets resolve lazily).
    link = manifest.parent / "node_modules" / name
    if is_link(link) and link.resolve() == Path(record["bundle"]).resolve():
        unlink_directory(link)


def main():
    from afu_context.local_cli import SUDO_REFUSAL, under_sudo
    if under_sudo():
        print(SUDO_REFUSAL, file=sys.stderr)
        raise SystemExit(2)
    p = argparse.ArgumentParser()
    p.add_argument("action", choices=["install", "upgrade", "remove", "status"])
    p.add_argument("host", choices=["pi", "dsh"], nargs="?")
    p.add_argument("--profile")
    p.add_argument("--state", type=Path)
    p.add_argument("--ratio")
    p.add_argument("--context-window")
    p.add_argument("--json", action="store_true")
    p.add_argument("--runtime-only", action="store_true", help="prepare the runtime used by `dsh plugin add`; no profile is changed")
    args = p.parse_args()
    root = (args.state or state_root()).expanduser().resolve()
    host = args.host
    if args.runtime_only and (host != "dsh" or args.profile):
        p.error("--runtime-only applies to dsh without --profile")
    if args.profile and (
        host != "dsh"
        or not re.fullmatch(r"[\w-]+", args.profile)
        or args.profile == "node_modules"
    ):
        p.error("invalid DSH profile")
    key = args.profile or ("web" if host == "dsh" else "user")
    if args.action == "status":
        data = report(host, root=root)
        for install in data["installations"]:
            name = install["host"]
            receipt = fs.read(root / "integrations" / (name + ".json"))
            if receipt.get("autoload"):
                install.update(
                    mode="host",
                    launch=name if name == "pi" else "dsh --profile PROFILE",
                    registrations=sorted(receipt["autoload"]),
                )
        print(json.dumps(data))
        return
    path = root / "integrations" / (host + ".json")
    with fs.lock(path.parent):
        old = fs.read(path)
        registrations = dict(old.get("autoload", {}))
        previous = registrations.get(key, {})
        if args.action == "remove":
            for item in [key] if args.profile or host == "pi" else list(registrations):
                if item in registrations and not args.runtime_only:
                    remove_record(host, registrations.pop(item))
            plugin_runtime = bool(old.get("plugin_runtime"))
            if host == "dsh" and not args.profile:
                (root / "dsh-runtime.json").unlink(missing_ok=True)
                plugin_runtime = False
            fs.write(
                path,
                {
                    **old,
                    "host": host,
                    "autoload": registrations,
                    "plugin_runtime": plugin_runtime,
                    "removed": not registrations and not plugin_runtime,
                    # A removed integration is not paused: a later install starts active.
                    "paused": bool(old.get("paused")) and bool(registrations or plugin_runtime),
                },
            )
        else:
            platform = Path(os.environ["AFU_INSTALL_ROOT"]).resolve()
            adapter = platform / "src/afu_host_integrations" / host / "dist/index.js"
            if not adapter.is_file():
                raise ValueError("Adapter not installed")

            def policy(raw, field, cast):
                if raw is None:
                    return previous.get(
                        field, old.get(field) if not registrations else None
                    )
                return None if raw == "auto" else cast(raw)

            ratio = policy(args.ratio, "ratio", float)
            window = policy(args.context_window, "window", int)
            validate_policy(window, ratio)
            if window and ratio and int(window * ratio) < 1:
                raise ValueError("The configured threshold must be at least one token")
            settings = {
                "AFU_CONTEXT_COMPACT_WORKER_COMMAND": sys.executable,
                "AFU_CONTEXT_COMPACT_WORKER_ARGS": json.dumps(
                    [
                        "-m",
                        "afu_context",
                        "compact",
                        "worker",
                        "--factory",
                        "afu_context.local_worker:create_plugin",
                    ]
                ),
                "AFU_CONTEXT_COMPACT_WORKER_CWD": str(platform),
                "AFU_INSTALL_ROOT": str(platform),
                "AFU_STATE_DIR": str(root),
                "AFU_HOST_CONTEXT_WINDOW_OVERRIDE": str(window or "auto"),
            }
            if ratio is not None:
                settings["AFU_TRIGGER_RATIO"] = str(ratio)
            host_version = check_host_version(host)
            settings["AFU_STATE_CLI"] = json.dumps([sys.executable, "-m", "afu_context.local_cli"])
            if args.runtime_only:
                fs.write(root / "dsh-runtime.json", {"adapter": adapter.as_uri(), "settings": settings})
            elif host == "pi":
                record = install_pi(root, adapter, settings, previous)
                registrations[key] = {**record, "window": window, "ratio": ratio}
            else:
                record = install_dsh(root, platform, adapter, settings, key, previous)
                registrations[key] = {**record, "window": window, "ratio": ratio}
            fs.write(
                path,
                {
                    **old,
                    "host": host,
                    "mode": "host",
                    "removed": False,
                    "paused": bool(old.get("paused")) and not old.get("removed"),
                    "plugin_runtime": args.runtime_only or bool(old.get("plugin_runtime")),
                    **({"host_version": host_version} if host_version else {}),
                    "window": window,
                    "ratio": ratio,
                    "build": fs.read(platform / "release.json")["build"],
                    "version": fs.read(platform / "release.json").get("version"),
                    "autoload": registrations,
                },
            )
    from afu_context.management import active_integrations, install_shortcut, remove_shortcut, shortcut_notes
    if args.action == "remove":
        shortcut, removed = None, (remove_shortcut() if not active_integrations(root) else False)
    else:
        shortcut, removed = install_shortcut(root), None
    print(
        json.dumps(
            {
                "host": host,
                "installed": bool(registrations) or args.runtime_only,
                "upgraded": args.action == "upgrade",
                "mode": "host",
                "registrations": sorted(registrations),
                "launch": "pi" if host == "pi" else "dsh --profile " + key,
                **({"shortcut": shortcut} if shortcut is not None else {}),
                **({"shortcut_removed": removed} if removed is not None else {}),
            }
        )
    )
    if not args.json:
        for line in shortcut_notes(shortcut):
            print("AFU: " + line, file=sys.stderr)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as error:
        sys.exit(
            "AFU registration failed: " + str(error)
            if type(error) is ValueError
            else "AFU registration failed: " + type(error).__name__
        )
