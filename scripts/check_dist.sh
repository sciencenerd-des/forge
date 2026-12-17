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

# Ensure the installed wheel never declares generic top-level packages. Add
# stand-ins to the very same environment before exercising the real CLI.
env/bin/python -I - <<'SMOKE'
from importlib.metadata import files
from pathlib import Path
import sysconfig

wheel_files = files("forge-pge")
assert wheel_files is not None
code = [p for p in wheel_files if p.suffix == ".py"]
assert code and all(p.parts[0] == "forge_pge" for p in code), code

site = Path(sysconfig.get_path("purelib"))
for name in ("src", "models", "repository", "app"):
    marker = site / f"{name}.py"
    assert not marker.exists(), marker
    marker.write_text(f"MARKER = {name!r}\n", encoding="utf-8")
SMOKE

env/bin/forge --help
env -i PATH="$PATH" HOME="$scratch" FORGE_HOME="$FORGE_HOME" env/bin/forge config >/dev/null
env/bin/forge verify-demo
env -i PATH="$PATH" HOME="$scratch" FORGE_HOME="$FORGE_HOME" DATABASE_URL=sqlite:// \
    env/bin/python -I - <<'SMOKE'
from importlib.metadata import metadata
from pathlib import Path
from sys import prefix

import app
import models
import repository
import src

from forge_pge import run_pge
from forge_pge.control_plane import api
from forge_pge.engine import auditor

dist = metadata("forge-pge")
assert dist["Name"] == "forge-pge"
assert "Homepage, https://github.com/sciencenerd-des/forge" in dist.get_all("Project-URL")
for module in (run_pge, api, auditor):
    assert Path(module.__file__).is_relative_to(Path(prefix)), module.__file__
for generic in (app, models, repository, src):
    assert generic.MARKER == generic.__name__
print(f"Verified installed forge-pge {dist['Version']} beside generic third-party modules.")
SMOKE
env -i PATH="$PATH" HOME="$scratch" FORGE_HOME="$FORGE_HOME" DATABASE_URL=sqlite:// \
    env/bin/python -I -m forge_pge.run_pge --help >/dev/null
