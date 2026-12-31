"""Host version gate and Pi extension discovery compatibility (packaging/host-autoload.py)."""
import importlib.util
import json
import os
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("host_autoload", Path(__file__).parents[1] / "packaging/host-autoload.py")
ha = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ha)


def fake_host(tmp_path, monkeypatch, host, package, version):
    root = tmp_path / "lib/node_modules" / package / "dist"
    root.mkdir(parents=True)
    (root.parent / "package.json").write_text(json.dumps({"name": package, "version": version}))
    cli = root / "cli.js"
    cli.write_text("")
    cli.chmod(0o755)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / host).unlink(missing_ok=True)
    (bin_dir / host).symlink_to(cli)
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.delenv("AFU_SKIP_HOST_VERSION_CHECK", raising=False)


@pytest.mark.skipif(os.name == "nt", reason="symlinked npm bin")
@pytest.mark.parametrize("host,package,version,ok", [
    ("pi", "@earendil-works/pi-coding-agent", "0.84.4", True),
    ("pi", "@earendil-works/pi-coding-agent", "0.84.3", True),
    ("pi", "@earendil-works/pi-coding-agent", "1.5.0", True),
    ("pi", "@earendil-works/pi-coding-agent", "0.84.2", False),
    ("pi", "@earendil-works/pi-coding-agent", "2.0.0", False),
    ("pi", "@mariozechner/pi-coding-agent", "0.64.0", False),
])
def test_host_version_gate(tmp_path, monkeypatch, host, package, version, ok):
    fake_host(tmp_path, monkeypatch, host, package, version)
    if ok:
        assert ha.check_host_version(host) == version
    else:
        with pytest.raises(ValueError, match="not supported") as error:
            ha.check_host_version(host)
        assert "npm install -g" in str(error.value)


@pytest.mark.skipif(os.name == "nt", reason="symlinked npm bin")
@pytest.mark.parametrize("version", [
    "0.1.2-rc.1", "0.2.2-rc.1", "0.3.0-rc.5", "0.4.0-alpha.1", "0.4.0-rc.1",
    "0.4.0", "0.5.0-rc.1", "1.0.0", "custom-build", None,
])
def test_dsh_version_is_diagnostic_only(tmp_path, monkeypatch, version):
    fake_host(tmp_path, monkeypatch, "dsh", "@deepseek-ai/dsh", version)
    assert ha.check_host_version("dsh") == version


@pytest.fixture
def dsh_plugin_package(tmp_path):
    import subprocess
    import sys
    root = Path(__file__).resolve().parents[1]
    plugin = tmp_path / "plugin"
    subprocess.run([sys.executable, root / "scripts/build_dsh_plugin.py", "--out", plugin], check=True)
    return plugin


def test_dsh_plugin_includes_installation_guides(dsh_plugin_package):
    plugin = dsh_plugin_package
    manifest = json.loads((plugin / "package.json").read_text())
    for name in ("README.md", "README.zh-CN.md"):
        assert name in manifest["files"]
        guide = (plugin / name).read_text(encoding="utf-8")
        assert "install dsh --runtime-only" in guide
        assert "add antafucontext-dsh-plugin@beta" in guide


def test_dsh_manifests_do_not_gate_the_host_version(dsh_plugin_package):
    root = Path(__file__).resolve().parents[1]
    plugin = dsh_plugin_package
    manifest = json.loads((plugin / "package.json").read_text())
    assert "dsh" not in manifest.get("engines", {})
    assert not any(name.startswith("@deepseek-ai/dsh") for name in manifest.get("peerDependencies", {}))
    workspace = "src/afu_host_integrations/dsh"
    adapter = json.loads((root / workspace / "package.json").read_text())
    assert "dsh" not in adapter.get("engines", {})
    peers = adapter["peerDependencies"]
    assert json.loads((root / "package-lock.json").read_text())["packages"][workspace]["peerDependencies"] == peers
    for package in ("agent", "compaction", "compaction-basic", "llm"):
        assert peers["@deepseek-ai/dsh-" + package] == "*"


def test_pi_settings_entry_only_when_discovery_skips_it(tmp_path):
    agent = tmp_path / "agent"
    (agent / "extensions").mkdir(parents=True)
    entry = agent / "extensions/afu-context.ts"
    entry.write_text("")
    assert ha.register_pi_setting(agent, entry) is False          # no index.ts: Pi finds it
    assert not (agent / "settings.json").exists()
    (agent / "extensions/index.ts").write_text("")                 # another extension's index.ts
    (agent / "settings.json").write_text(json.dumps({"theme": "light", "extensions": ["/other/ext.ts"]}))
    assert ha.register_pi_setting(agent, entry) is True
    data = json.loads((agent / "settings.json").read_text())
    assert data == {"theme": "light", "extensions": ["/other/ext.ts", str(entry)]}
    assert ha.register_pi_setting(agent, entry) is False          # already listed: not twice
    ha.unregister_pi_setting(agent, entry)
    assert json.loads((agent / "settings.json").read_text()) == {"theme": "light", "extensions": ["/other/ext.ts"]}


def test_pi_settings_listed_by_the_user_is_left_alone(tmp_path):
    agent = tmp_path / "agent"
    (agent / "extensions").mkdir(parents=True)
    entry = agent / "extensions/afu-context.ts"
    entry.write_text("")
    (agent / "extensions/index.ts").write_text("")
    (agent / "settings.json").write_text(json.dumps({"extensions": [str(entry)]}))
    assert ha.register_pi_setting(agent, entry) is False          # not AFU's to remove later
