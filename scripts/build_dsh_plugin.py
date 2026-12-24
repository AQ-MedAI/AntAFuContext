#!/usr/bin/env python3
"""Build the package installed with `dsh plugin --profile NAME add`."""
import argparse
import json
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FILES = ("cordis.patch.yml", "provider.mjs", "presets.mjs", "commands.mjs")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--name", default="antafucontext-dsh-plugin")
    a = p.parse_args()
    version = json.loads((ROOT / "package.json").read_text())["version"]
    dist_tag = "beta" if version.partition("-")[2].split(".")[0] == "beta" else "latest"
    shutil.rmtree(a.out, ignore_errors=True)
    a.out.mkdir(parents=True)
    for name in FILES:
        shutil.copy2(ROOT / "packaging/dsh-plugin" / name, a.out / name)
    shutil.copy2(ROOT / "LICENSE", a.out / "LICENSE")
    (a.out / "package.json").write_text(json.dumps({
        "name": a.name,
        "version": version,
        "type": "module",
        "license": "Apache-2.0",
        "description": "AntAFuContext compaction for DeepSeek Harness 0.2.2 and 0.3.x",
        # DSH evaluates this with includePrerelease, so exclude the next alpha too.
        "engines": {"dsh": ">=0.2.2-rc.1 <0.2.3-0 || >=0.3.0-rc.1 <0.4.0-0"},
        "files": [*FILES, "LICENSE"],
        "dsh": {"bundle": {"patch": "./cordis.patch.yml"}},
        # A new scoped package is private (paid) unless published as public.
        "publishConfig": {"access": "public", "tag": dist_tag},
    }, indent=2) + "\n")
    print(a.out)


if __name__ == "__main__":
    main()
