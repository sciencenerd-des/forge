import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from forge_pge.control_plane import inbox
from forge_pge.control_plane.api import app

HEADERS = {"Authorization": "Bearer fixture-inbox-token"}


@pytest.fixture
def setup_inbox(tmp_path, monkeypatch):
    repo = tmp_path / "fixture"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                    "commit", "--allow-empty", "-m", "fixture"], cwd=repo, check=True, capture_output=True)
    url = "sqlite:///" + str(tmp_path / "inbox.db")
    engine = create_engine(url)
    inbox.Base.metadata.create_all(engine, tables=[inbox.InboxSession.__table__, inbox.InboxTask.__table__])
    monkeypatch.setattr(inbox, "SessionLocal", sessionmaker(bind=engine, expire_on_commit=False))
    monkeypatch.setattr(inbox, "project_checkout", lambda project: str(repo) if project == "fixture" else None)
    monkeypatch.setenv("FORGE_CONTROL_TOKEN", "fixture-inbox-token")
    yield TestClient(app), engine, repo
    engine.dispose()


def create_task(client):
    session_id = str(uuid4())
    body = {"id": session_id, "project_id": "fixture", "title": "Fixture session"}
    assert client.post("/inbox/sessions", headers=HEADERS, json=body).status_code == 201
    assert client.post("/inbox/sessions", headers=HEADERS, json=body).status_code == 201
    task_url = f"/inbox/sessions/{session_id}/tasks"
    task_body = {"id": str(uuid4())}
    first = client.post(task_url, headers=HEADERS, json=task_body)
    assert first.status_code == 201
    assert client.post(task_url, headers=HEADERS, json=task_body).json() == first.json()
    return task_url, first.json()


def test_session_approval_and_receipt_survive_restart(setup_inbox, monkeypatch):
    client, engine, repo = setup_inbox
    url, task = create_task(client)
    action = url + "/" + task["id"]
    assert client.get("/inbox/sessions").status_code == 401
    payload = {"digest": task["digest"]}
    assert client.post(action + "/run", headers=HEADERS, json=payload).status_code == 409
    assert client.post(action + "/decision", headers=HEADERS,
                       json={"digest": "0" * 64, "approved": True}).status_code == 409
    decision = {**payload, "approved": True}
    approved = client.post(action + "/decision", headers=HEADERS, json=decision)
    assert approved.status_code == 200 and approved.json()["state"] == "approved"
    assert client.post(action + "/decision", headers=HEADERS, json=decision).json() == approved.json()
    assert client.post(action + "/decision", headers=HEADERS,
                       json={**payload, "approved": False}).status_code == 409
    # Dispose connections, create a new database engine and fresh client.
    database = str(engine.url)
    engine.dispose()
    reopened = create_engine(database)
    monkeypatch.setattr(inbox, "SessionLocal", sessionmaker(bind=reopened, expire_on_commit=False))
    client = TestClient(app)
    assert client.get(url, headers=HEADERS).json()[0]["state"] == "approved"
    done = client.post(action + "/run", headers=HEADERS, json=payload)
    assert done.status_code == 200 and done.json()["state"] == "complete"
    receipt = done.json()["receipt"]
    assert receipt["status"] == "passed"
    assert receipt["commit"] == subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    assert [row["exit_code"] for row in receipt["checks"]] == [0, 0]
    assert client.post(action + "/run", headers=HEADERS, json=payload).json() == done.json()
    assert len(client.get(url, headers=HEADERS).json()) == 1
    assert subprocess.check_output(["git", "status", "--porcelain"], cwd=repo, text=True) == ""
    reopened.dispose()


def test_concurrent_runs_share_one_receipt(setup_inbox, monkeypatch):
    client, _, _ = setup_inbox
    url, task = create_task(client)
    action = url + "/" + task["id"]
    payload = {"digest": task["digest"]}
    assert client.post(action + "/decision", headers=HEADERS, json={**payload, "approved": True}).status_code == 200
    entered, release = Event(), Event()
    original = inbox.check_checkout
    calls = []
    def check(path):
        calls.append(path)
        entered.set()
        assert release.wait(5)
        return original(path)
    monkeypatch.setattr(inbox, "check_checkout", check)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(client.post, action + "/run", headers=HEADERS, json=payload)
        assert entered.wait(5)
        second = pool.submit(client.post, action + "/run", headers=HEADERS, json=payload)
        release.set()
        a, b = first.result(10), second.result(10)
    assert a.status_code == b.status_code == 200
    assert a.json() == b.json()
    assert len(calls) == 1


def test_interruption_rolls_back_claim_and_can_resume(setup_inbox, monkeypatch):
    client, _, _ = setup_inbox
    url, task = create_task(client)
    action = url + "/" + task["id"]
    payload = {"digest": task["digest"]}
    assert client.post(action + "/decision", headers=HEADERS, json={**payload, "approved": True}).status_code == 200
    original = inbox.check_checkout
    def interrupt(_path):
        raise RuntimeError("synthetic interruption")
    monkeypatch.setattr(inbox, "check_checkout", interrupt)
    with pytest.raises(RuntimeError, match="synthetic interruption"):
        client.post(action + "/run", headers=HEADERS, json=payload)
    assert client.get(url, headers=HEADERS).json()[0]["state"] == "approved"
    monkeypatch.setattr(inbox, "check_checkout", original)
    assert client.post(action + "/run", headers=HEADERS, json=payload).json()["receipt"]["status"] == "passed"


def test_denied_expired_wrong_session_and_changed_checkout_fail_closed(setup_inbox, monkeypatch):
    client, _, repo = setup_inbox
    url, task = create_task(client)
    action = url + "/" + task["id"]
    payload = {"digest": task["digest"]}
    assert client.post(action + "/decision", headers=HEADERS, json={**payload, "approved": False}).status_code == 200
    assert client.post(action + "/run", headers=HEADERS, json=payload).status_code == 409
    assert client.post(f"/inbox/sessions/{uuid4()}/tasks/{task['id']}/run", headers=HEADERS, json=payload).status_code == 404
    url, task = create_task(client)
    action = url + "/" + task["id"]
    payload = {"digest": task["digest"]}
    with inbox.SessionLocal() as db:
        row = db.get(inbox.InboxTask, task["id"])
        row.expires_at = "2000-01-01T00:00:00.000000+00:00"
        db.commit()
    assert client.post(action + "/decision", headers=HEADERS, json={**payload, "approved": True}).status_code == 409
    assert client.get(url, headers=HEADERS).json()[0]["state"] == "expired"
    url, task = create_task(client)
    action = url + "/" + task["id"]
    payload = {"digest": task["digest"]}
    assert client.post(action + "/decision", headers=HEADERS, json={**payload, "approved": True}).status_code == 200
    monkeypatch.setattr(inbox, "project_checkout", lambda _: str(Path(repo).parent))
    assert client.post(action + "/run", headers=HEADERS, json=payload).status_code == 409
    assert client.get(url, headers=HEADERS).json()[0]["receipt"] is None


def test_competing_decisions_and_task_creation_scope(setup_inbox):
    client, _, _ = setup_inbox
    url, task = create_task(client)
    action = url + "/" + task["id"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(client.post, action + "/decision", headers=HEADERS,
                        json={"digest": task["digest"], "approved": True})
        b = pool.submit(client.post, action + "/decision", headers=HEADERS,
                        json={"digest": task["digest"], "approved": False})
        responses = [a.result(10), b.result(10)]
    assert sorted(response.status_code for response in responses) == [200, 409]
    other = str(uuid4())
    assert client.post("/inbox/sessions", headers=HEADERS,
                       json={"id": other, "project_id": "fixture", "title": "Other session"}).status_code == 201
    assert client.post(f"/inbox/sessions/{other}/tasks", headers=HEADERS,
                       json={"id": task["id"]}).status_code == 409
    assert len(client.get(url, headers=HEADERS).json()) == 1


def test_revoke_is_terminal_and_competes_atomically_with_run(setup_inbox):
    client, _, _ = setup_inbox
    url, task = create_task(client)
    action = url + "/" + task["id"]
    scope = {"digest": task["digest"]}
    assert client.post(action + "/decision", headers=HEADERS, json={**scope, "approved": True}).status_code == 200
    revoked = client.post(action + "/revoke", headers=HEADERS, json=scope)
    assert revoked.status_code == 200 and revoked.json()["state"] == "revoked"
    assert revoked.json()["revoked_at"] and not revoked.json()["receipt"]
    assert client.post(action + "/revoke", headers=HEADERS, json=scope).json() == revoked.json()
    assert client.post(action + "/run", headers=HEADERS, json=scope).status_code == 409

    url, task = create_task(client)
    action = url + "/" + task["id"]
    scope = {"digest": task["digest"]}
    assert client.post(action + "/decision", headers=HEADERS, json={**scope, "approved": True}).status_code == 200
    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(client.post, action + "/run", headers=HEADERS, json=scope)
        b = pool.submit(client.post, action + "/revoke", headers=HEADERS, json=scope)
        responses = [a.result(10), b.result(10)]
    assert sorted(response.status_code for response in responses) == [200, 409]
    final = client.get(url, headers=HEADERS).json()[0]
    assert final["state"] in {"complete", "revoked"}
    assert bool(final["receipt"]) == (final["state"] == "complete")
