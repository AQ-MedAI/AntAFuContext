#!/bin/sh
set -eu
root=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
python=${AFU_INSTALL_PYTHON:-python3}
exec "$python" "$root/scripts/install.py" "$@"
