"""The configured desktop sidecar is a real local process and owns no caller service."""
import json
import os
import subprocess
import sys
import time

import httpx


def test_desktop_sidecar_protected_ready_and_parent_pipe_shutdown(tmp_path):
    config = tmp_path / "runtime.json"
    config.write_text(json.dumps({"python": sys.executable, "projects": [
        {"id": "fixture", "name": "Fixture", "checkout": str(tmp_path)},
    ]}))
    marker = tmp_path / "ready.json"
    token = "ab" * 32
    database = "sqlite:///" + str(tmp_path / "control.db")
    env = {**os.environ, "FORGE_HOME": str(tmp_path), "FORGE_CONTROL_DATABASE_URL": database,
           "DATABASE_URL": database, "FORGE_CONTROL_TOKEN": token,
           "FORGE_DESKTOP_CONFIG": str(config), "FORGE_DESKTOP_READY": str(marker)}
    proc = subprocess.Popen([sys.executable, "-I", "-B", "-m", "forge_pge.control_plane.desktop"],
                            env=env, cwd=tmp_path, stdin=subprocess.PIPE)
    assert proc.stdin is not None
    try:
        end = time.monotonic() + 15
        while not marker.exists() and proc.poll() is None and time.monotonic() < end:
            time.sleep(0.05)
        assert marker.is_file(), "Desktop sidecar did not publish readiness"
        ready = json.loads(marker.read_text())
        assert ready["pid"] == proc.pid and token not in marker.read_text()
        headers = {"Authorization": "Bearer " + token}
        with httpx.Client(base_url=f"http://127.0.0.1:{ready['port']}", trust_env=False) as client:
            assert client.get("/health").status_code == 200
            assert client.get("/inbox/sessions").status_code == 401
            assert client.get("/inbox/sessions", headers=headers).json() == []
            projects = client.get("/runtime/projects", headers=headers).json()
            assert projects[0]["id"] == "fixture"
            assert client.post("/runtime/runs/start", headers=headers, json={}).status_code == 404
            assert client.post("/external-actions", headers=headers, json={}).status_code == 404
            assert client.get("/providers", headers=headers).status_code == 404
        proc.stdin.close()
        assert proc.wait(timeout=8) == 0
        assert not marker.exists()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(5)
