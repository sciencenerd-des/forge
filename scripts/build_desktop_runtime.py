"""Build a private desktop-only wheel from this checkout, not the full PGE distribution."""
from __future__ import annotations

import argparse
import json
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

# Keep the full project's dependency floors, but do not install the legacy
# graph engine, cloud SDKs, tracing exporters or web search stack.
DESKTOP_DEPENDENCIES = (
    "fastapi", "uvicorn", "pydantic", "sqlalchemy", "pgvector",
    "python-dotenv", "httpx", "certifi",
)


def metadata(root: Path) -> str:
    project = tomllib.loads((root / "pyproject.toml").read_text())["project"]
    deps = []
    for name in DESKTOP_DEPENDENCIES:
        matches = [dep for dep in project["dependencies"] if dep.startswith(name + ">=")]
        if len(matches) != 1:
            raise ValueError(f"Expected one explicit dependency floor for {name}")
        deps.append(matches[0])
    return (
        '[build-system]\nrequires = ["setuptools>=77", "wheel"]\n'
        'build-backend = "setuptools.build_meta"\n\n'
        '[project]\nname = "forge-pge-desktop-runtime"\n'
        f'version = {json.dumps(project["version"])}\n'
        'description = "Isolated Forge desktop control plane (local review only)"\n'
        f'requires-python = {json.dumps(project["requires-python"])}\n'
        'license = "Apache-2.0"\nlicense-files = ["LICENSE"]\n'
        f'dependencies = {json.dumps(deps)}\n\n'
        '[tool.setuptools.packages.find]\ninclude = ["forge_pge*"]\nnamespaces = false\n'
        '[tool.setuptools.package-data]\nforge_pge = ["_desktop_build.json"]\n'
    )


def build(root: Path, output: Path) -> None:
    # A revision label is only truthful for a clean tracked source checkout.
    subprocess.run(["git", "-C", str(root), "diff", "--quiet", "HEAD", "--",
                    "forge_pge", "pyproject.toml", "scripts/build_desktop_runtime.py"], check=True)
    revision = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("Desktop wheel requires a Git SHA-1 revision.")
    protocol = runpy.run_path(str(root / "forge_pge/control_plane/desktop_contract.py"))["PROTOCOL"]
    output.mkdir(parents=True, exist_ok=True)
    for stale in output.glob("forge_pge_desktop_runtime-*.whl"):
        stale.unlink()
    tracked = subprocess.check_output(
        ["git", "-C", str(root), "ls-files", "-z", "--", "forge_pge", "LICENSE"]
    ).decode().split("\0")
    with tempfile.TemporaryDirectory(prefix="forge-desktop-wheel-") as directory:
        stage = Path(directory)
        for name in filter(None, tracked):
            source = root / name
            if not source.is_file() or source.is_symlink():
                raise ValueError(f"Expected a tracked regular source file: {name}")
            target = stage / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        (stage / "pyproject.toml").write_text(metadata(root), encoding="utf-8")
        (stage / "forge_pge/_desktop_build.json").write_text(
            json.dumps({"revision": revision, "protocol": protocol}), encoding="utf-8"
        )
        subprocess.run(
            [sys.executable, "-m", "build", "--wheel", "--outdir", str(output), str(stage)],
            check=True,
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--outdir", type=Path, required=True)
    args = parser.parse_args()
    build(Path(__file__).resolve().parents[1], args.outdir.resolve())
