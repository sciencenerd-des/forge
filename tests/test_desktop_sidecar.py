"""The configured desktop sidecar is a real local process and owns no caller service."""
import json
import os
import sqlite3
import subprocess
import sys
import time

import httpx
import pytest


@pytest.mark.parametrize("state_dir", ["state", "state ?révision#% & @"])
def test_desktop_sidecar_protected_ready_and_parent_pipe_shutdown(tmp_path, state_dir):
    state = tmp_path / state_dir
    state.mkdir()
    config = tmp_path / "runtime.json"
    config.write_text(json.dumps({"python": sys.executable, "projects": [
        {"id": "fixture", "name": "Fixture", "checkout": str(tmp_path)},
    ]}))
    marker = tmp_path / "ready.json"
    token = "ab" * 32
    other_database = "sqlite:///" + str(tmp_path / "other.db")
    env = {**os.environ, "FORGE_HOME": str(state), "FORGE_CONTROL_DATABASE_URL": other_database,
           "DATABASE_URL": other_database, "FORGE_CONTROL_TOKEN": token,
           "FORGE_DESKTOP_CONFIG": str(config), "FORGE_DESKTOP_READY": str(marker)}
    proc = subprocess.Popen([sys.executable, "-I", "-B", "-m", "forge_pge.control_plane.desktop"],
                            env=env, cwd=state, stdin=subprocess.PIPE)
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
            profile = client.get("/runtime/config", headers=headers).json()["runtime_profile"]
            assert profile["kind"] in {"desktop-only", "full-or-source"}
            if os.environ.get("FORGE_EXPECT_DESKTOP_ONLY") == "1":
                assert profile["kind"] == "desktop-only"
                assert profile["orjson_available"] is False
                assert profile["version"]
            created = client.post("/inbox/sessions", headers=headers, json={
                "id": "80936c0e-0b28-4600-9000-000000000081",
                "title": "Synthetic sidecar goal", "project_id": "fixture",
            })
            assert created.status_code == 201
            event_path = "/inbox/sessions/" + created.json()["id"] + "/events"
            assert client.get(event_path).status_code == 401
            assert client.get(event_path, headers=headers).json() == {
                "schema_version": 1, "events": [], "older_before": None,
            }
            action = client.post(event_path.removesuffix("/events") + "/tasks", headers=headers,
                                 json={"id": "80936c0e-0b28-4600-9000-000000000082"})
            assert action.status_code == 201
            events = client.get(event_path, headers=headers).json()["events"]
            assert [event["kind"] for event in events] == ["requested"]
            assert events[0]["scope_digest"] == action.json()["digest"]
            schedule = "/repo-watch/projects/fixture/schedule"
            saved = client.put(schedule, headers=headers, json={
                "local_time": "09:00", "zone": "Asia/Kolkata",
            }).json()
            # A manual check cannot take a scheduled occurrence ID.
            assert client.post("/repo-watch/projects/fixture/check", headers=headers, json={
                "occurrence_id": "80936c0e-0b28-5600-9000-000000000082",
            }).status_code == 422
            pause = {"paused": True, "expected_revision": saved["revision"]}
            assert client.post(schedule, json=pause).status_code == 401
            for bad in [{**pause, "paused": "yes"}, {**pause, "checkout": "/tmp"}, {"paused": True}]:
                assert client.post(schedule, headers=headers, json=bad).status_code == 422
            paused = client.post(schedule, headers=headers, json=pause).json()
            assert paused["paused_at"] and paused["revision"] != saved["revision"]
            assert client.post(schedule, headers=headers, json=pause).status_code == 409
            assert client.delete(schedule, headers=headers).status_code == 422
            memory_path = "/memory/projects/fixture"
            assert client.get(memory_path).status_code == 401
            preference = memory_path + "/export_format"
            assert client.put(preference, headers=headers, json={"value": "csv", "expected_revision": 0}).status_code == 200
            assert client.put(preference, headers=headers, json={"value": "xlsx", "expected_revision": 1}).status_code == 200
            forgotten = client.delete(preference, headers=headers, params={"expected_revision": 2})
            assert forgotten.status_code == 200 and forgotten.json()["value"] is None
            projects = client.get("/runtime/projects", headers=headers).json()
            assert projects[0]["id"] == "fixture"
            assert client.post("/runtime/runs/start", headers=headers, json={}).status_code == 404
            assert client.post("/external-actions", headers=headers, json={}).status_code == 404
            assert client.get("/providers", headers=headers).status_code == 404
            assert client.post("/a2a", headers=headers, json={}).status_code == 404
        proc.stdin.close()
        assert proc.wait(timeout=8) == 0
        assert not marker.exists()
        assert not (tmp_path / "other.db").exists()
        db_path = state / "control.db"
        assert db_path.is_file()
        with sqlite3.connect(db_path) as db:
            assert db.execute("SELECT title FROM inbox_sessions").fetchone() == ("Synthetic sidecar goal",)
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            assert not tables.intersection({"messages", "forge_projects", "forge_events", "forge_memory_items"})
        # Actual sidecar restart must not resurrect a forgotten preference.
        proc = subprocess.Popen([sys.executable, "-I", "-B", "-m", "forge_pge.control_plane.desktop"],
                                env=env, cwd=state, stdin=subprocess.PIPE)
        end = time.monotonic() + 15
        while not marker.exists() and proc.poll() is None and time.monotonic() < end:
            time.sleep(0.05)
        assert marker.is_file()
        ready = json.loads(marker.read_text())
        with httpx.Client(base_url=f"http://127.0.0.1:{ready['port']}", trust_env=False) as client:
            assert client.get("/repo-watch/schedules", headers=headers).json() == [
                {**paused, "activity": {"state": "paused"}},
            ]
            resumed = client.post(schedule, headers=headers, json={
                "paused": False, "expected_revision": paused["revision"],
            }).json()
            assert resumed["paused_at"] is None and resumed["zone"] == saved["zone"]
            assert client.delete(schedule, headers=headers,
                                 params={"expected_revision": paused["revision"]}).status_code == 409
            assert client.delete(schedule, headers=headers,
                                 params={"expected_revision": resumed["revision"]}).status_code == 200
            assert client.get("/repo-watch/schedules", headers=headers).json() == []
            assert client.get(memory_path, headers=headers).json() == [forgotten.json()]
            assert client.put(preference, headers=headers, json={"value": "csv", "expected_revision": 1}).status_code == 409
        proc.stdin.close()
        assert proc.wait(timeout=8) == 0
        assert not marker.exists()
        with sqlite3.connect(db_path) as db:
            assert db.execute("SELECT value, revision FROM desktop_project_preferences").fetchone() == (None, 3)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(5)


@pytest.mark.parametrize(("desktop_only", "expect_a2a"), [("1", False), (None, True)])
def test_api_import_respects_desktop_only_a2a_isolation(tmp_path, desktop_only, expect_a2a):
    db_url = f"sqlite:///{tmp_path / 'probe.db'}"
    env = {
        **os.environ,
        "FORGE_HOME": str(tmp_path),
        "DATABASE_URL": db_url,
        "FORGE_CONTROL_DATABASE_URL": db_url,
    }
    if desktop_only is None:
        env.pop("FORGE_CONTROL_DESKTOP_ONLY", None)
    else:
        env["FORGE_CONTROL_DESKTOP_ONLY"] = desktop_only
    probe = (
        "import json, sys; "
        "from forge_pge.control_plane import api; "
        "print(json.dumps({"
        "'a2a_attr': hasattr(api, 'a2a_router'), "
        "'a2a_mod': 'forge_pge.forge_a2a.server' in sys.modules, "
        "'mem_mod': 'forge_pge.app.services' in sys.modules, "
        "'app_db_mod': 'forge_pge.app.database' in sys.modules, "
        "'app_models_mod': 'forge_pge.app.models' in sys.modules, "
        "'httpx_mod': 'httpx' in sys.modules}))"
    )
    out = subprocess.check_output([sys.executable, "-I", "-B", "-c", probe], env=env, text=True)
    result = json.loads(out)
    assert result == {
        "a2a_attr": expect_a2a,
        "a2a_mod": expect_a2a,
        "mem_mod": expect_a2a,
        "app_db_mod": expect_a2a,
        "app_models_mod": expect_a2a,
        "httpx_mod": False,
    }
