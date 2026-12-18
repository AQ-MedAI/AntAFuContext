"""Exercise UTF-8 wrappers and actual junction ownership on Windows."""
import json
import os
from pathlib import Path

import pytest
from test_windows_support import load_autoload


@pytest.mark.skipif(os.name != "nt", reason="real Windows junction lifecycle")
def test_dsh_unicode_profile_install_upgrade_remove(tmp_path, monkeypatch):
    module = load_autoload()
    root = tmp_path / "中文 状态 %value% & literal"
    profile = tmp_path / "中文配置"
    profile.mkdir()
    manifest = profile / "package.json"
    initial = {"dsh": {"profile": {"bundles": []}}, "dependencies": {}, "user_setting": "保留"}
    manifest.write_text(json.dumps(initial, ensure_ascii=False), encoding="utf-8")
    adapter = tmp_path / "adapter.js"
    adapter.write_text("export default {};", encoding="utf-8")
    monkeypatch.setattr(module, "dsh_command", lambda: (["node", "fixture.js"], "fixture.js"))
    monkeypatch.setattr(module, "profile_manifest", lambda *args: (manifest, "[]"))
    generated = []

    def run(*args, stdin=None):
        if Path(args[1]).name == "dsh-overlay.mjs":
            entry, bundle = Path(args[2]), Path(args[3])
            generated.append(entry)
            (bundle / "presets.mjs").write_text(
                'export default presetAdapter(Native, "file:///adapter.js", '
                + json.dumps(str(bundle), ensure_ascii=False) + ");\n",
                encoding="utf-8",
            )
            return "[]"
        return generated[-1].as_uri()

    monkeypatch.setattr(module, "run", run)
    record = module.install_dsh(root, tmp_path, adapter, {"A": "中文"}, "headless", {})
    link = profile / "node_modules" / record["name"]
    bundle = Path(record["bundle"])
    assert module.is_link(link) and link.resolve() == bundle.resolve()
    assert ", scratch);" in (bundle / "presets.mjs").read_text(encoding="utf-8")
    assert module.install_dsh(root, tmp_path, adapter, {"A": "中文"}, "headless", record) == record
    module.remove_record("dsh", record)
    assert not link.exists() and bundle.is_dir()
    assert json.loads(manifest.read_text(encoding="utf-8")) == initial
