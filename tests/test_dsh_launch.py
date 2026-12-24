import json
import runpy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from afu_context import local_cli
from afu_context.dsh_web import launcher_args, profile_name


@pytest.mark.parametrize("args,options,app", [
    (["headless", "--json"], ["--profile", "headless"], ["--json"]),
    (["headless", "--", "--profile", "other"], ["--profile", "headless"], ["--", "--profile", "other"]),
    (["headless", "--json", "--profile=other"], ["--profile", "headless"], ["--json", "--profile=other"]),
    (["rescue", "--from-default-profile", "web"], ["--profile", "rescue", "--from-default-profile", "web"], []),
    (["--profile=web", "--patch=one", "--patch", "--profile=two"],
     ["--profile", "web", "--patch", "one", "--patch", "--profile=two"], []),
])
async def test_launcher_boundaries(args, options, app, launch):
    calls = await launch(args)
    assert calls[0][1:] == [*options, "--dump-config"]
    assert calls[-1][1] == "--patch"
    expected = options[:2] if "--from-default-profile" in options else options
    assert calls[-1][3:] == [*expected, *app]
    assert profile_name(args) == options[1]
    assert launcher_args(args)[1] == app


async def test_plugin_passthrough(launch):
    args = ["plugin", "--profile", "web", "add", "pkg"]
    assert await launch(args, web=True) == [["dsh", *args]]


async def test_web_compat_preserves_application_options(launch):
    args = ["--profile", "web", "--", "--profile=other"]
    calls = await launch(args, web=True)
    assert calls[0] == ["dsh", "--profile", "web", "--dump-config"]
    assert calls[1][-1] == "web"
    assert calls[-1][3] == "--profile" and calls[-1][4].startswith("afu-web-")
    assert calls[-1][5:] == args[2:]


@pytest.fixture
def launch(tmp_path, monkeypatch):
    profile = tmp_path / "web"
    profile.mkdir()
    (profile / "package.json").write_text("{}")
    adapter = tmp_path / "src/afu_host_integrations/dsh/dist/index.js"
    adapter.parent.mkdir(parents=True)
    adapter.touch()
    monkeypatch.setenv("AFU_INSTALL_ROOT", str(tmp_path))
    monkeypatch.setenv("AFU_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(local_cli.shutil, "which", lambda name: name)
    monkeypatch.setattr(local_cli, "wait_for_host", AsyncMock(return_value=0))

    async def invoke(args, web=False):
        calls = []

        async def spawn(*argv, **kwargs):
            calls.append(list(argv))
            data = b"[]"
            if web and argv[-1] == "--dump-config":
                data = b"@deepseek-ai/dsh-web-app"
            if str(argv[1]).endswith("dsh-web-probe.mjs"):
                data = json.dumps({"profileDir": str(profile)}).encode()
            return SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(data, b"")))

        monkeypatch.setattr(local_cli.asyncio, "create_subprocess_exec", spawn)
        assert await local_cli.launch(SimpleNamespace(platform="dsh", host_args=["--", *args],
                                                      web_compat=web, context_window=None, ratio=None)) == 0
        return calls
    return invoke


def test_smoke_ignores_noise_and_missing_session():
    smoke = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/smoke_dsh.py"))
    data = b'noise\nnull\n{"type":"session"}\n{"type":"session","sessionId":null}\n'
    assert smoke["session_id"](data) is None
    assert smoke["session_id"](data + b'{"type":"session","sessionId":"ok"}') == "ok"
