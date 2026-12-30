"""Actual inbox/provider with synthetic source and observed test evidence."""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event, Thread
from uuid import uuid4

import httpx
import pytest
import uvicorn
from sqlalchemy import update
from test_inbox import HEADERS
from test_inbox import setup_inbox as setup_inbox
from test_strata_batch import FILES, KEY, create
from test_strata_batch import project as project
from test_strata_batch import provider as provider

from forge_pge.control_plane import api, inbox
from forge_pge.control_plane import batch_test_runner as gate
from forge_pge.control_plane import review_artifact as review


@pytest.fixture
def eligible_project(project):
    client, repo = project
    (repo / "outside.py").unlink()
    (repo / "calc.py").write_text(FILES["calc.py"])
    (repo / "tests").mkdir()
    (repo / "tests/test_contract.py").write_text(
        "import sys\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n"
        "from calc import amount\nfrom format import label\ndef test_expected():\n    assert (amount(), label()) == (2, 'new')\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                    "commit", "-qm", "eligible independent tests"], cwd=repo, check=True)
    return client, repo


@pytest.fixture
def source_review(eligible_project, provider):
    client, repo = eligible_project
    route, endpoint, body, row = create(client, provider)
    result = client.post(endpoint + "/code", headers={**HEADERS, "X-Forge-Strata": KEY}, json=body)
    assert result.is_success, result.text
    saved = result.json()
    assert saved["receipt"]["status"] == "review_ready"
    return client, repo, route, saved


def request_test(source_review, *, approve=False):
    client, _, route, source = source_review
    payload = {"id": str(uuid4()), "action": gate.ACTION, "source_review_id": source["id"]}
    response = client.post(route, headers=HEADERS, json=payload)
    assert response.is_success, response.text
    task = response.json()
    endpoint = route + "/" + task["id"]
    body = {"digest": task["digest"]}
    if approve:
        assert client.post(endpoint + "/decision", headers=HEADERS, json={**body, "approved": True}).is_success
    return payload, task, endpoint, body


@pytest.fixture
def scripted(monkeypatch):
    monkeypatch.setattr(gate.sandbox, "local_image", lambda: "sha256:" + "a" * 64)
    calls = []
    def stage(scope, phase, payload, checkpoint):
        checkpoint()
        calls.append(phase)
        return {"status": "failed" if phase == "baseline" else "passed", "reason": None,
                "exit_code": 1 if phase == "baseline" else 0, "cleanup": "removed",
                "container_id": ("a" if phase == "baseline" else "b") * 64,
                "archive_sha256": review._sha(payload), "isolation_config_verified": True}
    monkeypatch.setattr(gate, "_stage", stage)
    return calls


def test_separate_approval_durable_evidence_and_replay(source_review, scripted, provider):
    client, repo, route, source = source_review
    payload, task, endpoint, body = request_test(source_review)
    manifest = task["sandbox"]["verification"]["manifest"]
    assert manifest["review_task_id"] == source["id"]
    assert manifest["review_candidate_sha256"] == source["receipt"]["review"]["candidate_sha256"]
    assert task["state"] == "pending" and not scripted
    assert client.post(route, headers=HEADERS, json=payload).json() == task
    assert client.post(endpoint + "/run", headers=HEADERS, json=body).status_code == 409
    assert client.post(endpoint + "/decision", headers=HEADERS,
                       json={"digest": "0" * 64, "approved": True}).status_code == 409
    assert client.post(endpoint + "/decision", headers=HEADERS, json={**body, "approved": True}).is_success
    assert not scripted
    result = client.post(endpoint + "/run", headers=HEADERS, json=body)
    assert result.is_success, result.text
    saved = result.json()
    receipt = saved["receipt"]
    assert receipt["status"] == "passed"
    details = receipt["verification_result"]
    assert details["comparison"] == "failure_to_pass" and details["applied"] is False
    assert [r["phase"] for r in details["runs"]] == ["baseline", "candidate"]
    assert receipt["checks"] == [{"name": "baseline", "exit_code": 1}, {"name": "candidate", "exit_code": 0}]
    assert "review" not in receipt and "artifact" not in json.dumps(details)
    assert KEY not in json.dumps(saved) and "def amount" not in json.dumps(saved)
    assert client.post(endpoint + "/run", headers=HEADERS, json=body).json() == saved
    assert client.get(route, headers=HEADERS).json() == [saved, source]
    events = client.get(route.removesuffix("/tasks") + "/events", headers=HEADERS).json()["events"]
    assert [event["kind"] for event in events if event["task_id"] == task["id"]] == [
        "completed", "claim_committed", "approved", "requested"]
    assert scripted == ["baseline", "candidate"] and len(provider["generations"]) == 1
    assert subprocess.check_output(["git", "status", "--porcelain"], cwd=repo, text=True) == ""


def test_cross_goal_wrong_fields_and_expired_source_rejected(source_review, scripted):
    client, _, route, source = source_review
    sid = str(uuid4())
    assert client.post("/inbox/sessions", headers=HEADERS,
                       json={"id": sid, "project_id": "fixture", "title": "Other goal"}).is_success
    payload = {"id": str(uuid4()), "action": gate.ACTION, "source_review_id": source["id"]}
    assert client.post(f"/inbox/sessions/{sid}/tasks", headers=HEADERS, json=payload).status_code == 409
    assert client.post(route, headers=HEADERS, json={**payload, "model": "fixture"}).status_code == 422
    assert client.post(route, headers=HEADERS, json={**payload, "source_review_id": None}).status_code == 422
    _, task, endpoint, body = request_test(source_review, approve=True)
    with inbox.SessionLocal() as db:
        db.execute(update(inbox.InboxCandidate).where(inbox.InboxCandidate.task_id == source["id"]).values(
            expires_at="2000-01-01T00:00:00+00:00"))
        db.commit()
    assert client.post(endpoint + "/run", headers=HEADERS, json=body).status_code == 409
    assert not scripted
    assert client.get(route, headers=HEADERS).json()[0]["state"] == "approved"
    assert client.post(route, headers=HEADERS, json=payload).status_code == 409
    assert task["id"] != source["id"]


def test_cancel_seals_claim_before_candidate_and_replay(source_review, scripted, monkeypatch):
    client, _, route, _ = source_review
    _, task, endpoint, body = request_test(source_review, approve=True)
    entered, release = Event(), Event()
    original = gate._stage
    def paused(scope, phase, payload, checkpoint):
        entered.set()
        assert release.wait(8)
        checkpoint()
        return original(scope, phase, payload, checkpoint)
    monkeypatch.setattr(gate, "_stage", paused)
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            future = pool.submit(client.post, endpoint + "/run", headers=HEADERS, json=body)
            assert entered.wait(8)
            observed = client.post(endpoint + "/run", headers=HEADERS, json=body)
            assert observed.json()["state"] == "checking"
            canceled = client.post(endpoint + "/cancel", headers=HEADERS, json=body)
            assert canceled.is_success and canceled.json()["receipt"]["status"] == "blocked"
            assert canceled.json()["receipt"]["cleanup"] == "unconfirmed"
        finally:
            release.set()
        assert future.result(10).json() == canceled.json()
    assert client.post(endpoint + "/run", headers=HEADERS, json=body).json() == canceled.json()
    assert scripted == []
    events = client.get(route.removesuffix("/tasks") + "/events", headers=HEADERS).json()["events"]
    assert [e["kind"] for e in events if e["task_id"] == task["id"]] == [
        "cancel_requested", "claim_committed", "approved", "requested"]


def test_expired_claim_recovery_does_not_repeat_runner(source_review, scripted, monkeypatch):
    client, _, _, _ = source_review
    _, task, endpoint, body = request_test(source_review, approve=True)
    # Simulate loss after durable claim commit, before producing a receipt.
    class LostWorker(BaseException):
        pass
    def lost(*args, **kwargs):
        raise LostWorker("synthetic worker interruption")
    monkeypatch.setattr(gate, "run", lost)
    # Invoke the real synchronous launch/claim seam without propagating a
    # process-level exception through the ASGI event loop.
    from uuid import UUID
    with inbox.SessionLocal() as db, pytest.raises(LostWorker):
        inbox._launch(UUID(task["session_id"]), UUID(task["id"]), inbox.ScopeInput(**body), db, None)
    with inbox.SessionLocal() as db:
        assert db.get(inbox.InboxTask, task["id"]).state == "checking"
        db.execute(update(inbox.SandboxJob).where(inbox.SandboxJob.task_id == task["id"]).values(
            recover_after="2000-01-01T00:00:00+00:00"))
        db.commit()
    recovered = client.post(endpoint + "/recover", headers=HEADERS, json=body)
    assert recovered.is_success and recovered.json()["receipt"]["status"] == "blocked"
    assert recovered.json()["receipt"]["cleanup"] == "unconfirmed"
    assert client.post(endpoint + "/run", headers=HEADERS, json=body).json() == recovered.json()
    assert not scripted


@pytest.mark.skipif(os.getenv("FORGE_REAL_DOCKER_TESTS") != "1", reason="requires explicit trusted Docker")
def test_real_docker_batch_inbox(source_review, provider):
    client, repo, _, _ = source_review
    _, _, endpoint, body = request_test(source_review, approve=True)
    result = client.post(endpoint + "/run", headers=HEADERS, json=body)
    assert result.is_success, result.text
    receipt = result.json()["receipt"]
    assert receipt["status"] == "passed" and receipt["verification_result"]["comparison"] == "failure_to_pass", receipt
    assert all(r["cleanup"] == "removed" and r["isolation_config_verified"] for r in receipt["verification_result"]["runs"])
    assert len(provider["generations"]) == 1
    assert subprocess.check_output(["git", "status", "--porcelain"], cwd=repo, text=True) == ""


def test_review_payload_tampering_prevents_claim(source_review, scripted):
    client, _, route, source = source_review
    _, task, endpoint, body = request_test(source_review, approve=True)
    with inbox.SessionLocal() as db:
        db.execute(update(inbox.InboxCandidate).where(inbox.InboxCandidate.task_id == source["id"]).values(
            candidate_sha256="0" * 64))
        db.commit()
    assert client.post(endpoint + "/run", headers=HEADERS, json=body).status_code == 409
    assert not scripted
    assert client.get(route, headers=HEADERS).json()[0]["state"] == "approved"
    assert client.get(route).status_code == 401
    events = client.get(route.removesuffix("/tasks") + "/events", headers=HEADERS).json()["events"]
    assert [e["kind"] for e in events if e["task_id"] == task["id"]] == ["approved", "requested"]


@pytest.mark.skipif(os.getenv("FORGE_VERIFY_BROWSER") != "1", reason="requires trusted Docker and Chrome")
def test_batch_verification_browser(source_review, setup_inbox, provider, monkeypatch):
    _, repo, _, source = source_review
    _, engine, _ = setup_inbox
    api.ApprovalRecord.__table__.create(engine, checkfirst=True)
    monkeypatch.setattr(api, "SessionLocal", inbox.SessionLocal)
    monkeypatch.setattr(api, "list_project_snapshots", lambda: [
        dict(id="fixture", name="Verification exercise", repo_path=str(repo))])
    monkeypatch.setattr(api, "list_runtime_snapshots", lambda: [])
    monkeypatch.setattr(api, "get_config_snapshot", lambda: {})
    monkeypatch.setattr(api, "get_system_snapshot", lambda: dict(
        control_plane=dict(pid=44, status="running"), gateway=dict(pid=None, status="stopped"), active_pge_runs=0))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(32)
        server = uvicorn.Server(uvicorn.Config(api.app, lifespan="off", log_level="error"))
        worker = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        worker.start()
        try:
            subprocess.run(["node", "tests/batch-verification.mjs"], cwd=Path(__file__).parents[1] / "web",
                           env={**os.environ, "FORGE_CONTROL_URL": f"http://127.0.0.1:{listener.getsockname()[1]}",
                                "FORGE_TEST_SESSION": source["session_id"], "FORGE_SOURCE_REVIEW": source["id"]},
                           check=True, timeout=260)
        finally:
            server.should_exit = True
            worker.join(5)
    assert len(provider["generations"]) == 1


@pytest.mark.skipif(os.getenv("FORGE_VERIFY_SIDECAR") != "1", reason="requires installed wheel and trusted Docker")
def test_batch_verification_installed_sidecar(eligible_project, provider):
    _, repo = eligible_project
    state = repo.parent / "verify-state"
    state.mkdir(mode=0o700)
    ready = repo.parent / "verify-ready.json"
    config = repo.parent / "verify-config.json"
    config.write_text(json.dumps({"python": sys.executable, "projects": [
        {"id": "fixture", "name": "Verification exercise", "checkout": str(repo)}]}))
    token = uuid4().hex + uuid4().hex
    headers = {"Authorization": "Bearer " + token}
    env = {**os.environ, "FORGE_HOME": str(state), "FORGE_CONTROL_TOKEN": token,
           "FORGE_DESKTOP_CONFIG": str(config), "FORGE_DESKTOP_READY": str(ready)}
    revision = os.getenv("FORGE_DESKTOP_BUILD_REVISION")
    if revision:
        env["FORGE_DESKTOP_EXPECTED_REVISION"] = revision
    proc = subprocess.Popen([sys.executable, "-I", "-B", "-m", "forge_pge.control_plane.desktop"],
                            env=env, cwd=state, stdin=subprocess.PIPE)
    try:
        end = time.monotonic() + 20
        while not ready.is_file() and time.monotonic() < end:
            assert proc.poll() is None
            time.sleep(0.05)
        assert ready.is_file(), "Disposable desktop sidecar did not publish readiness"
        marker = json.loads(ready.read_text())
        assert marker["pid"] == proc.pid
        with httpx.Client(base_url=f"http://127.0.0.1:{marker['port']}", timeout=200, trust_env=False) as client:
            assert client.get("/inbox/sessions").status_code == 401
            assert client.get("/runtime/config", headers=headers).json()["runtime_profile"]["kind"] == "desktop-only"
            route, endpoint, body, source = create(client, provider, auth=headers)
            review_result = client.post(endpoint + "/code", headers={**headers, "X-Forge-Strata": KEY}, json=body)
            assert review_result.is_success and review_result.json()["receipt"]["status"] == "review_ready"
            payload = {"id": str(uuid4()), "action": gate.ACTION, "source_review_id": source["id"]}
            task = client.post(route, headers=headers, json=payload)
            assert task.is_success, task.text
            task = task.json()
            url = route + "/" + task["id"]
            decision = {"digest": task["digest"]}
            assert client.post(url + "/run", headers=headers, json=decision).status_code == 409
            assert client.post(url + "/decision", headers=headers, json={**decision, "approved": True}).is_success
            result = client.post(url + "/run", headers=headers, json=decision)
            assert result.is_success, result.text
            saved = result.json()
            assert saved["receipt"]["verification_result"]["comparison"] == "failure_to_pass"
            assert client.post(url + "/run", headers=headers, json=decision).json() == saved
            assert client.get(route, headers=headers).json()[0] == saved
        proc.stdin.close()
        assert proc.wait(timeout=8) == 0
    finally:
        if proc.stdin and not proc.stdin.closed:
            proc.stdin.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
    assert len(provider["generations"]) == 1
