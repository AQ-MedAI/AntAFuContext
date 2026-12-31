import json
import subprocess
from pathlib import Path

import pytest

from test_windows_support import load_autoload


ROOT = Path(__file__).resolve().parents[1]


def fake_cli(folder, label):
    folder.mkdir()
    binary = folder / "bin.mjs"
    binary.write_text("console.log((await import(process.argv[2])).default)")
    for package, names in (("compaction-basic", ["BasicCompactionEngine"]),
                           ("llm", ["BlockAssembler", "createUserMessage"])):
        module = folder / "node_modules/@deepseek-ai" / ("dsh-" + package)
        module.mkdir(parents=True)
        # Only the JS entry point is public. Requiring package.json throws.
        (module / "package.json").write_text('{"exports":"./main.mjs"}')
        (module / "main.mjs").write_text("\n".join(
            f'export function {name}() {{ return "{label}" }}' for name in names))
    return binary


@pytest.fixture
def profile(tmp_path, monkeypatch):
    ha = load_autoload()
    binary = fake_cli(tmp_path / "installed", "installed")
    manifest = tmp_path / "package.json"
    manifest.write_text('{"dsh":{"profile":{"bundles":[]}},"user":42}')
    adapter = tmp_path / "adapter.mjs"
    adapter.write_text("""
        const {BasicCompactionEngine, BlockAssembler, createUserMessage, version} = globalThis.__afuDshHost;
        if (version !== undefined) throw Error('manifest should be private');
        export default [BasicCompactionEngine(),BlockAssembler(),createUserMessage()].join(',');
    """)
    monkeypatch.setattr(ha, "dsh_command", lambda: ([str(binary)], str(binary)))
    monkeypatch.setattr(ha, "profile_manifest", lambda *args: (manifest, "[]"))

    def run(*args, stdin=None):
        if args[0] == "node":
            return "[]"
        return str(next(tmp_path.glob("autoload/*/provider.mjs")))

    monkeypatch.setattr(ha, "run", run)
    return ha, manifest, lambda: ha.install_dsh(tmp_path, ROOT, adapter, {}, "web", {})


@pytest.mark.parametrize("name", ["afu-dsh-plugin", "antafucontext-dsh-plugin"])
@pytest.mark.parametrize("field", ["dependencies", "bundles"])
def test_reject_duplicate_plugin(profile, field, name):
    ha, manifest, install = profile
    config = json.loads(manifest.read_text())
    if field == "dependencies":
        config[field] = {name: "beta"}
    else:
        config["dsh"]["profile"][field].append("@scope/" + name)
    manifest.write_text(json.dumps(config))
    with pytest.raises(ValueError, match="already installed"):
        install()
    assert not (manifest.parent / "autoload").exists()


@pytest.mark.parametrize("conflict", [False, True])
def test_rollback_new_link(profile, monkeypatch, conflict):
    ha, manifest, install = profile
    original = manifest.read_text()
    link_directory = ha.link_directory

    def link_then_change(link, bundle):
        link_directory(link, bundle)
        if conflict:
            manifest.write_text('{"concurrent":true}')

    def run(*args, stdin=None):
        if args[0] == "node":
            return "[]"
        raise ValueError("dump failed")

    monkeypatch.setattr(ha, "link_directory", link_then_change)
    monkeypatch.setattr(ha, "run", run)
    with pytest.raises(ValueError, match="Concurrent" if conflict else "dump failed"):
        install()
    assert manifest.read_text() == ('{"concurrent":true}' if conflict else original)
    assert not list((manifest.parent / "node_modules").iterdir())


@pytest.mark.parametrize("moved", [True, False])
def test_direct_provider_uses_current_cli_then_install_path(profile, moved):
    ha, manifest, install = profile
    record = install()
    provider = Path(record["bundle"]) / "provider.mjs"
    binary = fake_cli(manifest.parent / "current", "current")
    if not moved:
        # A wrapper without a resolvable engine still needs the install path.
        (binary.parent / "node_modules/@deepseek-ai/dsh-compaction-basic/main.mjs").write_text("throw Error('unavailable')")
    result = subprocess.check_output(["node", binary, provider.as_uri()], text=True)
    expected = "current" if moved else "installed"
    assert result.strip() == ",".join([expected] * 3)


def test_direct_provider_keeps_running_engine_when_llm_is_missing(profile):
    _, manifest, install = profile
    provider = Path(install()["bundle"]) / "provider.mjs"
    binary = fake_cli(manifest.parent / "current", "current")
    (binary.parent / "node_modules/@deepseek-ai/dsh-llm/main.mjs").unlink()
    (manifest.parent / "adapter.mjs").write_text(
        "const host = globalThis.__afuDshHost;"
        "export default [host.BasicCompactionEngine(), typeof host.BlockAssembler].join(',');")
    result = subprocess.check_output(["node", binary, provider.as_uri()], text=True)
    assert result.strip() == "current,undefined"
