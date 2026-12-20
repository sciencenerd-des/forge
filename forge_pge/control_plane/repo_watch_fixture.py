"""Fixed local Repo Watch alpha fixture; never runs a selected repository."""
from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
from pathlib import Path
from uuid import uuid4

_IMAGE = "forge-sandbox:latest"
_FIXTURE = """
import sys
import unittest

class InventoryTest(unittest.TestCase):
    def test_inventory_total(self):
        expected = 5 if sys.argv[1] == 'pass' else 6
        self.assertEqual(sum([2, 3]), expected)

result = unittest.TextTestRunner().run(
    unittest.defaultTestLoader.loadTestsFromTestCase(InventoryTest)
)
print('FORGE_FIXTURE_PASS' if result.wasSuccessful() else 'FORGE_FIXTURE_FAIL')
raise SystemExit(0 if result.wasSuccessful() else 1)
"""


def _docker_socket() -> Path | None:
    for candidate in (Path("/var/run/docker.sock"), Path.home() / ".docker/run/docker.sock"):
        try:
            endpoint = candidate.resolve(strict=True)
            if stat.S_ISSOCK(endpoint.stat().st_mode):
                return endpoint
        except (OSError, RuntimeError):
            continue
    return None


def run_alpha_fixture(case: str) -> dict:
    """Return evidence only for the built-in ordinary unittest, or blocked."""
    if case not in ("pass", "fail"):
        raise ValueError("Unknown built-in fixture case")
    docker = shutil.which("docker")
    socket = _docker_socket()
    name = "forge-repo-watch-alpha-" + uuid4().hex
    title = "Built-in inventory unittest (" + case + ")"

    def receipt(status: str, exit_code: int | None = None) -> dict:
        return {
            "fixture": "inventory-v1",
            "case": case,
            "status": status,
            "reason": "Local Docker fixture did not produce test evidence." if status == "blocked" else None,
            "checks": [] if exit_code is None else [{"name": title, "exit_code": exit_code}],
        }

    if docker is None or socket is None:
        return receipt("blocked")
    base = [docker, "--host", "unix://" + str(socket)]
    env = {"PATH": os.defpath, "LC_ALL": "C", "HOME": "/nonexistent"}
    try:
        image = subprocess.run(
            [*base, "image", "inspect", "--format={{.Id}}", _IMAGE], env=env,
            capture_output=True, text=True, stdin=subprocess.DEVNULL,
            check=False, timeout=5,
        )
        image_id = image.stdout.strip()
        if image.returncode or not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
            return receipt("blocked")
    except (OSError, subprocess.TimeoutExpired):
        return receipt("blocked")
    try:
        result = subprocess.run(
            [*base, "run", "--name", name, "--rm", "--pull=never",
             "--network=none", "--read-only", "--cap-drop=ALL",
             "--security-opt=no-new-privileges:true", "--pids-limit=32",
             "--memory=128m", "--user=10001:10001", "--entrypoint=python3",
             image_id, "-I", "-B", "-c", _FIXTURE, case],
            env=env, capture_output=True, text=True, errors="replace",
            stdin=subprocess.DEVNULL, check=False, timeout=20,
        )
    except subprocess.TimeoutExpired:
        try:
            subprocess.run(
                [*base, "rm", "-f", name], env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=5, check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
        return receipt("blocked")
    except OSError:
        return receipt("blocked")
    marker = result.stdout.strip()
    if (result.returncode, marker) == (0, "FORGE_FIXTURE_PASS"):
        return receipt("passed", 0)
    if (result.returncode, marker) == (1, "FORGE_FIXTURE_FAIL"):
        return receipt("failed", 1)
    return receipt("blocked")


def main() -> int:
    import argparse
    import json

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=("pass", "fail"))
    result = run_alpha_fixture(parser.parse_args().case)
    print(json.dumps(result, indent=2))
    return {"passed": 0, "failed": 1, "blocked": 3}[result["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
