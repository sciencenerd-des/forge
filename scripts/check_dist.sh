#!/bin/sh
# Test a built wheel from outside the checkout. Does not upload anything.
set -eu
dist=${1:-dist}
dist=$(cd "$dist" && pwd)
set -- "$dist"/forge_pge-*.whl
if [ "$#" -ne 1 ] || [ ! -f "$1" ]; then
    echo 'Expected exactly one forge_pge wheel in the distribution directory.' >&2
    exit 1
fi
wheel=$1
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT HUP INT TERM
cd "$scratch"
unset PYTHONPATH
export FORGE_HOME="$scratch/home"
"${PYTHON:-python3}" -m venv env
env/bin/python -m pip install "$wheel"
env/bin/python -m pip check
env/bin/forge --help
env -i PATH="$PATH" HOME="$scratch" FORGE_HOME="$FORGE_HOME" env/bin/forge config >/dev/null
env/bin/forge verify-demo
env -i PATH="$PATH" HOME="$scratch" FORGE_HOME="$FORGE_HOME" DATABASE_URL=sqlite:// \
    env/bin/python -I - <<'PY'
from importlib.metadata import metadata
from pathlib import Path
from sys import prefix

import run_pge
import src.auditor

dist = metadata("forge-pge")
assert dist["Name"] == "forge-pge"
assert "Homepage, https://github.com/sciencenerd-des/forge" in dist.get_all("Project-URL")
for module in (run_pge, src.auditor):
    assert Path(module.__file__).is_relative_to(Path(prefix)), module.__file__
print(f"Verified installed forge-pge {dist['Version']} engine imports.")
PY
