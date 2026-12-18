"""Assemble the host-only 0.1.1 update from the audited public 0.1.0 CLI archive."""

import argparse
import base64
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tarfile

p = argparse.ArgumentParser()
p.add_argument("previous", type=Path)
p.add_argument("out", type=Path)
args = p.parse_args()
source = Path(__file__).resolve().parents[1]
data = args.previous.read_bytes()
digest = "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode()
expected = json.loads(
    subprocess.check_output(
        [
            "npm",
            "view",
            "@liwu1995/afu-context@0.1.0",
            "dist.integrity",
            "--json",
            "--registry=https://registry.npmjs.org",
        ],
        text=True,
    )
)
if digest != expected:
    raise SystemExit("Base tarball does not match the published release")
args.out.mkdir(parents=True, exist_ok=False)
with tarfile.open(args.previous) as archive:
    archive.extractall(args.out, filter="data")
package = args.out / "package"
metadata = json.loads((package / "package.json").read_text())
assert metadata["name"] == "@liwu1995/afu-context" and metadata["version"] == "0.1.0"
metadata["version"] = "0.1.1"
(package / "package.json").write_text(json.dumps(metadata, indent=2) + "\n")
# The six companion packs and release.json describe the unchanged 0.1.0 engine.
for name in ("afu.mjs", "host-autoload.py"):
    shutil.copy2(source / "packaging" / name, package / "bin" / name)
for name in ("README.md", "README.zh-CN.md"):
    shutil.copy2(source / "packaging" / name, package / name)
subprocess.run(
    [
        "npm",
        "pack",
        "--silent",
        "--ignore-scripts",
        "--pack-destination",
        str(args.out.resolve()),
        str(package.resolve()),
    ],
    check=True,
)
