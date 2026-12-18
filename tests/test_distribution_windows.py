"""Exercise Windows fixes while retaining POSIX command and resource contracts."""
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import time

from aiohttp import ClientSession
import pytest

from afu_context.dashboard import start_dashboard


def script(name):
    path = Path(__file__).parents[1] / "scripts" / (name + ".py")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_build_npm_posix_command_unchanged_and_windows_uses_node(tmp_path, monkeypatch):
    build = script("build_distribution")
    node = tmp_path / "Node Space" / "node.exe"
    cli = node.parent / "node_modules/npm/bin/npm-cli.js"
    cli.parent.mkdir(parents=True)
    cli.write_text("fixture", encoding="utf-8")
    monkeypatch.setattr(build.shutil, "which", lambda name: str(node) if name == "node" else None)
    assert build.npm_command("posix") == ["npm"]
    assert build.npm_command("nt") == [str(node), str(cli)]
    cli.unlink()
    with pytest.raises(RuntimeError, match="Node.js with npm"):
        build.npm_command("nt")


async def test_dashboard_resources_under_non_utf8_default(tmp_path, monkeypatch):
    original = Path.open
    assets = Path(__file__).parents[1] / "src/afu_context/web"

    def legacy_open(path, mode="r", buffering=-1, encoding=None, errors=None, newline=None):
        if path.parent == assets and "b" not in mode and encoding is None:
            encoding = "cp936"
        return original(path, mode, buffering, encoding, errors, newline)

    monkeypatch.setattr(Path, "open", legacy_open)
    runner, origin, _ = await start_dashboard(tmp_path)
    try:
        async with ClientSession() as client:
            for route, name in [("/", "index.html"), ("/app.js", "app.js"), ("/style.css", "style.css"), ("/view-model.mjs", "view-model.mjs"), ("/i18n.mjs", "i18n.mjs")]:
                async with client.get(origin + route) as response:
                    assert response.status == 200
                    assert await response.text() == (assets / name).read_text(encoding="utf-8")
    finally:
        await runner.cleanup()


def test_fixture_cleanup_waits_for_open_log_without_killing_other_process(tmp_path):
    smoke = script("smoke_distribution")
    root = tmp_path / "fixture space"
    root.mkdir()
    log = root / "daemon.log"
    child = subprocess.Popen([sys.executable, "-c", "import sys,time; f=open(sys.argv[1],'w'); f.write('ready'); f.flush(); time.sleep(60)", str(log)])
    unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        deadline = time.monotonic() + 10
        while not log.exists() or log.stat().st_size == 0:
            assert time.monotonic() < deadline
            time.sleep(0.05)
        smoke.stop_fixture(child.pid)
        child.wait(timeout=10)
        smoke.remove_fixture(root)
        assert not root.exists()
        assert unrelated.poll() is None
    finally:
        for process in (child, unrelated):
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=10)
