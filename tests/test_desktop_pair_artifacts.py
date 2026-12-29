"""Distribution checksum and identity verification uses no real app or secrets."""
import json
import subprocess
import sys
from pathlib import Path
from zipfile import ZipFile

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/desktop_pair.py"
REVISION = "a" * 40


def invoke(root, *args):
    return subprocess.run(
        [sys.executable, str(SCRIPT), str(root), "--revision", REVISION, *args],
        capture_output=True, text=True,
    )


def test_pair_verification_checks_both_files_and_revision(tmp_path):
    app = tmp_path / "Forge-macOS-ARM64.app.zip"
    wheel = tmp_path / "forge_pge_desktop_runtime-0.1.0-py3-none-any.whl"
    app.write_bytes(b"synthetic application")
    with ZipFile(wheel, "w") as archive:
        archive.writestr("forge_pge/_desktop_build.json",
                         json.dumps({"revision": REVISION, "protocol": 1}))
    assert invoke(tmp_path).returncode == 0
    data = json.loads((tmp_path / "Forge-desktop-pair.json").read_text())
    assert data["revision"] == REVISION and data["protocol"] == 1
    assert invoke(tmp_path, "--verify").returncode == 0
    app.write_bytes(b"tampered app")
    assert invoke(tmp_path, "--verify").returncode != 0
    app.write_bytes(b"synthetic application")
    with ZipFile(wheel, "w") as archive:
        archive.writestr("forge_pge/_desktop_build.json",
                         json.dumps({"revision": "b" * 40, "protocol": 1}))
    assert invoke(tmp_path, "--verify").returncode != 0
