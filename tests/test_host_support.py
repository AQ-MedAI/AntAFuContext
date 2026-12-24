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
    ("dsh", "@deepseek-ai/dsh", "0.2.2-rc.1", True),
    ("dsh", "@deepseek-ai/dsh", "0.1.2-rc.1", False),
    ("dsh", "@deepseek-ai/dsh", "0.2.3-alpha.1", False),
    ("dsh", "@deepseek-ai/dsh", "0.3.0-alpha.1", False),
    ("dsh", "@deepseek-ai/dsh", "0.3.0-rc.1", True),
    ("dsh", "@deepseek-ai/dsh", "0.3.0-rc.5", True),
    ("dsh", "@deepseek-ai/dsh", "0.3.0", True),
    ("dsh", "@deepseek-ai/dsh", "0.3.9", True),
    ("dsh", "@deepseek-ai/dsh", "0.4.0-alpha.1", False),
    *[("dsh", "@deepseek-ai/dsh", version, False) for version in (
        "0.3.0foo", "0.3.0.1", "0.3.1-", "0.2.1", "0.2.2-alpha.1", "0.2.2-rc.0",
        "0.2.3-rc.1", "0.4.0-rc.1", "0.4.0", "0.3.0-rc.01", "0.3.01", "0.3.1+",
        "0.3.0-rc.0.9", "0.3.1-alpha..1", "0.3.0-rc", "0.3.1\n",
    )],
    *[("dsh", "@deepseek-ai/dsh", version, True) for version in (
        "0.3.0-rc.1.1", "0.3.10", "0.3.1-alpha.0", "0.2.2", "0.3.0-rc.1+build.01",
        "0.3.0-rc.beta", "0.3.0-z", "0.3.0-rc.10",
    )],
])
def test_host_version_gate(tmp_path, monkeypatch, host, package, version, ok):
    fake_host(tmp_path, monkeypatch, host, package, version)
    if ok:
        assert ha.check_host_version(host) == version
    else:
        with pytest.raises(ValueError, match="not supported") as error:
            ha.check_host_version(host)
        assert "npm install -g" in str(error.value)


def test_dsh_ranges_match_plugin_and_lock(tmp_path):
    import subprocess
    import sys
    root = Path(__file__).resolve().parents[1]
    plugin = tmp_path / "plugin"
    subprocess.run([sys.executable, root / "scripts/build_dsh_plugin.py", "--out", plugin], check=True)
    expected = ">=0.2.2-rc.1 <0.2.3-0 || >=0.3.0-rc.1 <0.4.0-0"
    assert json.loads((plugin / "package.json").read_text())["engines"]["dsh"] == expected
    assert ha.SUPPORTED["dsh"]["range"] == expected
    workspace = "src/afu_host_integrations/dsh"
    peers = json.loads((root / workspace / "package.json").read_text())["peerDependencies"]
    assert json.loads((root / "package-lock.json").read_text())["packages"][workspace]["peerDependencies"] == peers
    for package in ("agent", "compaction", "compaction-basic", "llm"):
        assert peers["@deepseek-ai/dsh-" + package] == expected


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
