import os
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
    inbox.Base.metadata.create_all(engine, tables=[inbox.InboxSession.__table__, inbox.InboxTask.__table__, inbox.SandboxJob.__table__])
    monkeypatch.setattr(inbox, "SessionLocal", sessionmaker(bind=engine, expire_on_commit=False))
    monkeypatch.setattr(inbox, "project_checkout", lambda project: str(repo) if project == "fixture" else None)
    monkeypatch.setenv("FORGE_CONTROL_TOKEN", "fixture-inbox-token")
    monkeypatch.setattr(inbox, "cleanup_owned_container", lambda *_: "unconfirmed")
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


def pinned_task(client, monkeypatch, repo):
    from forge_pge.control_plane import pinned_sandbox
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests" / "test_fixture.py").write_text("def test_fixture(): assert 2+2==4\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                    "commit", "-m", "test fixture"], cwd=repo, check=True, capture_output=True)
    monkeypatch.setattr(pinned_sandbox, "local_image", lambda: "sha256:" + "a" * 64)
    session_id = str(uuid4())
    assert client.post("/inbox/sessions", headers=HEADERS,
                       json={"id": session_id, "project_id": "fixture", "title": "Pinned tests"}).status_code == 201
    url = f"/inbox/sessions/{session_id}/tasks"
    body = {"id": str(uuid4()), "action": inbox.TEST_ACTION}
    response = client.post(url, headers=HEADERS, json=body)
    assert response.status_code == 201, response.text
    task = response.json()
    assert client.post(url, headers=HEADERS, json=body).json() == task
    return url, task


def test_sandbox_claim_is_durable_one_shot_and_replay_safe(setup_inbox, monkeypatch):
    client, engine, repo = setup_inbox
    url, task = pinned_task(client, monkeypatch, repo)
    action = url + "/" + task["id"]
    scope = {"digest": task["digest"]}
    called = []
    entered, release = Event(), Event()
    def runner(checkout, pinned, task_id, deadline):
        called.append(task_id)
        with inbox.SessionLocal() as other:
            saved = other.get(inbox.InboxTask, task_id)
            assert saved.state == "checking" and saved.sandbox_job.claimed_at
            assert deadline == saved.sandbox_job.recover_after
        assert pinned == task["sandbox"]
        entered.set()
        assert release.wait(5)
        return {"status": "passed", "reason": None, "commit": pinned["commit"],
                "checks": [{"name": pinned["command"], "exit_code": 0}], "sandbox": pinned}
    monkeypatch.setattr(inbox, "run_pinned", runner)
    assert client.post(action + "/run", headers=HEADERS, json=scope).status_code == 409
    assert not called
    assert client.post(action + "/decision", headers=HEADERS, json={**scope, "approved": True}).status_code == 200
    assert not called
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(client.post, action + "/run", headers=HEADERS, json=scope)
        assert entered.wait(5)
        repeated = client.post(action + "/run", headers=HEADERS, json=scope)
        assert repeated.json()["state"] == "checking"
        assert client.post(action + "/revoke", headers=HEADERS, json=scope).status_code == 409
        assert client.post(action + "/recover", headers=HEADERS, json=scope).status_code == 409
        release.set()
        completed = first.result(10).json()
    assert completed["receipt"]["status"] == "passed" and len(called) == 1
    database = str(engine.url)
    engine.dispose()
    reopened = create_engine(database)
    monkeypatch.setattr(inbox, "SessionLocal", sessionmaker(bind=reopened, expire_on_commit=False))
    assert TestClient(app).post(action + "/run", headers=HEADERS, json=scope).json() == completed
    assert len(called) == 1
    reopened.dispose()


def test_expired_claim_recovery_never_executes_again(setup_inbox, monkeypatch):
    client, engine, repo = setup_inbox
    url, task = pinned_task(client, monkeypatch, repo)
    action = url + "/" + task["id"]
    scope = {"digest": task["digest"]}
    assert client.post(action + "/decision", headers=HEADERS, json={**scope, "approved": True}).status_code == 200
    # Simulate a process dying after its committed launch claim, before receipt.
    with inbox.SessionLocal() as db:
        row = db.get(inbox.InboxTask, task["id"])
        row.state = "checking"
        row.sandbox_job.claimed_at = "2000-01-01T00:00:00.000000+00:00"
        row.sandbox_job.recover_after = "2000-01-01T00:02:00.000000+00:00"
        db.commit()
    database = str(engine.url)
    engine.dispose()
    reopened = create_engine(database)
    monkeypatch.setattr(inbox, "SessionLocal", sessionmaker(bind=reopened, expire_on_commit=False))
    client = TestClient(app)
    monkeypatch.setattr(inbox, "run_pinned", lambda *_: pytest.fail("claim must never relaunch"))
    assert client.post(action + "/run", headers=HEADERS, json=scope).json()["state"] == "checking"
    recovered = client.post(action + "/recover", headers=HEADERS, json=scope).json()
    assert recovered["receipt"]["status"] == "blocked" and recovered["receipt"]["checks"] == []
    assert recovered["receipt"]["cleanup"] == "unconfirmed"
    assert client.post(action + "/run", headers=HEADERS, json=scope).json() == recovered
    assert client.post(action + "/recover", headers=HEADERS, json=scope).json() == recovered
    reopened.dispose()


def test_sandbox_launch_error_persists_blocked_receipt(setup_inbox, monkeypatch):
    client, _, repo = setup_inbox
    url, task = pinned_task(client, monkeypatch, repo)
    action = url + "/" + task["id"]
    scope = {"digest": task["digest"]}
    assert client.post(action + "/decision", headers=HEADERS, json={**scope, "approved": True}).status_code == 200
    def failure(*_args):
        raise RuntimeError("synthetic failed launch")
    monkeypatch.setattr(inbox, "run_pinned", failure)
    result = client.post(action + "/run", headers=HEADERS, json=scope).json()
    assert result["state"] == "complete" and result["receipt"]["status"] == "blocked"
    assert result["receipt"]["checks"] == []
    assert client.post(action + "/run", headers=HEADERS, json=scope).json() == result


def test_sandbox_scope_and_revocation_fail_closed(setup_inbox, monkeypatch):
    client, _, repo = setup_inbox
    url, task = pinned_task(client, monkeypatch, repo)
    action = url + "/" + task["id"]
    scope = {"digest": task["digest"]}
    monkeypatch.setattr(inbox, "run_pinned", lambda *_: pytest.fail("unapproved/revoked task must not launch"))
    assert client.post(action + "/decision", headers=HEADERS,
                       json={"digest": "0" * 64, "approved": True}).status_code == 409
    assert client.post(url, headers=HEADERS, json={"id": task["id"]}).status_code == 409
    assert client.post(action + "/decision", headers=HEADERS, json={**scope, "approved": True}).status_code == 200
    assert client.post(action + "/revoke", headers=HEADERS, json=scope).json()["state"] == "revoked"
    assert client.post(action + "/run", headers=HEADERS, json=scope).status_code == 409


def test_missing_image_cannot_make_an_unbound_approval(setup_inbox, monkeypatch):
    client, _, _ = setup_inbox
    session = str(uuid4())
    assert client.post("/inbox/sessions", headers=HEADERS,
                       json={"id": session, "project_id": "fixture", "title": "No image"}).status_code == 201
    def unavailable(_checkout):
        raise inbox.ScopeUnavailable("Local Forge sandbox image unavailable")
    monkeypatch.setattr(inbox, "prepare_scope", unavailable)
    url = f"/inbox/sessions/{session}/tasks"
    response = client.post(url, headers=HEADERS, json={"id": str(uuid4()), "action": inbox.TEST_ACTION})
    assert response.status_code == 409
    assert client.get(url, headers=HEADERS).json() == []


@pytest.mark.skipif(os.getenv("FORGE_REAL_DOCKER_TESTS") != "1",
                    reason="requires the explicitly provisioned local Forge sandbox")
@pytest.mark.parametrize(("source", "exit_code", "status"), [
    ("""def test_isolation():
    import os
    from pathlib import Path
    assert os.getuid() == 10001
    assert not Path("/var/run/docker.sock").exists()
    assert len(Path("/proc/net/route").read_text().splitlines()) == 1
    Path("/workspace/ephemeral.txt").write_text("sandbox-only")
    assert not os.access("/etc", os.W_OK)
    root = next(row.split() for row in Path("/proc/mounts").read_text().splitlines() if row.split()[1] == "/")
    assert "ro" in root[3].split(",")
""", 0, "passed"),
    ("def test_fixture(): assert 1 == 2\n", 1, "failed"),
    ("# no tests in this committed fixture\n", 5, "blocked"),
])
def test_real_docker_inbox(setup_inbox, monkeypatch, source, exit_code, status):
    """Real Docker transport + actual API, trusted synthetic Git repositories only."""
    from forge_pge.control_plane import pinned_sandbox
    client, _, repo = setup_inbox
    base = pinned_sandbox.docker_base()
    assert base is not None, "Explicit Docker job must not silently skip"
    image = pinned_sandbox.local_image()
    (repo / "tests").mkdir()
    test = repo / "tests" / "test_fixture.py"
    compile(source, str(test), "exec")
    test.write_text(source)

    def commit():
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                        "commit", "-m", "trusted synthetic fixture"], cwd=repo, check=True, capture_output=True)
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

    approved_commit = commit()
    session_id = str(uuid4())
    assert client.post("/inbox/sessions", headers=HEADERS, json={
        "id": session_id, "project_id": "fixture", "title": "Real Docker test"
    }).status_code == 201
    url = f"/inbox/sessions/{session_id}/tasks"
    created = client.post(url, headers=HEADERS, json={"id": str(uuid4()), "action": inbox.TEST_ACTION})
    assert created.status_code == 201, created.text
    task = created.json()
    scope = task["sandbox"]
    assert scope["commit"] == approved_commit and scope["image_id"] == image
    action = url + "/" + task["id"]
    payload = {"digest": task["digest"]}
    assert client.post(action + "/run", headers=HEADERS, json=payload).status_code == 409
    assert client.post(action + "/decision", headers=HEADERS,
                       json={**payload, "approved": True}).status_code == 200
    # Move HEAD after approval. The actual sandbox must run the old archive.
    test.write_text("def test_new_head(): assert %s\n" % ("False" if status == "passed" else "True"))
    latest = commit()
    assert latest != approved_commit
    transport = pinned_sandbox._bounded_container
    observed = []

    def trace_actual_transport(args, archive):
        code, evidence = transport(args, archive)
        observed.append((code, evidence))
        return code, evidence

    monkeypatch.setattr(pinned_sandbox, "_bounded_container", trace_actual_transport)
    result = client.post(action + "/run", headers=HEADERS, json=payload)
    assert result.status_code == 200, result.text
    receipt = result.json()["receipt"]
    assert receipt["status"] == status, (receipt, observed)
    assert receipt["commit"] == approved_commit and receipt["sandbox"]["image_id"] == image
    assert observed == [(exit_code, f"FORGE_PINNED_PYTEST_EXIT={exit_code}\n".encode())]
    assert client.post(action + "/run", headers=HEADERS, json=payload).json() == result.json()
    assert len(observed) == 1
    assert subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip() == latest
    assert subprocess.check_output(["git", "status", "--porcelain"], cwd=repo, text=True) == ""
    assert not (repo / "ephemeral.txt").exists()
    print(f"Verified real Docker {status}: commit={approved_commit}, image={image}, exit={exit_code}")
