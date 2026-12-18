"""Remove only the AFU launcher; retain runtime generations used by active sessions."""

import argparse
from pathlib import Path

p = argparse.ArgumentParser()
p.add_argument("--bin-dir", type=Path, default=Path.home() / ".local/bin")
args = p.parse_args()
state = Path.home() / ".local/share/afu-context/native"
import json

if state.exists():
    active = [
        p
        for p in state.glob("*/install.json")
        if not json.loads(p.read_text()).get("removed")
    ]
    if active:
        p.error(
            "Native integrations are active. Run afu native remove claude/codex first."
        )
for name in ("afu", "afu.cmd", "afu.ps1"):
    f = args.bin_dir / name
    if f.is_file() and "afu_context.local_cli" in f.read_text(encoding="utf-8-sig"):
        f.unlink()
        print("Removed", f)
print(
    "If native integration was enabled, run afu native remove claude/codex BEFORE removing this launcher. Runtime files remain for active sessions."
)
