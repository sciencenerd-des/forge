"""Real API + counted synthetic loopback provider, never a live model."""
from __future__ import annotations

import hashlib
import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from uuid import uuid4

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, update
from sqlalchemy.orm import sessionmaker
from test_inbox import HEADERS
from test_inbox import setup_inbox as setup_inbox

from forge_pge.control_plane import api, batch_test_artifact, inbox, review_artifact
from forge_pge.control_plane import strata_batch as batch

KEY = "synthetic-batch-strata-only"
MODEL = "fixture-batch"
FILES = {"calc.py": "def amount():\n    return 1\n", "format.py": "def label():\n    return 'old'\n"}
EDIT = [
    {"path": "calc.py", "old_string": "return 1", "new_string": "return 2"},
    {"path": "format.py", "old_string": "return 'old'", "new_string": "return 'new'"},
]


@pytest.fixture
def project(setup_inbox):
    _, _, repo = setup_inbox
    client = TestClient(api.app, base_url="http://127.0.0.1", client=("127.0.0.1", 4200))
    for path, text in FILES.items():
        (repo / path).write_text(text)
    (repo / "outside.py").write_text("NEVER_SEND_THIS = 42\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                    "commit", "-qm", "coordinated fixture"], cwd=repo, check=True)
    (repo / "calc.py").write_text("UNCOMMITTED_ONLY = 99\n")
    return client, repo


@pytest.fixture
def provider():
    state = {"requests": [], "counts": [], "generations": [], "reply": {"edits": EDIT}, "files": FILES, "mode": "", "entered": Event(), "release": Event()}
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send(self, status, data):
            raw = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def auth(self):
            state["requests"].append(self.path)
            if self.headers.get("Authorization") != "Bearer " + KEY:
                self.send(401, {})
                return False
            return True

        def gate(self, name):
            if name in state.get("gates", {}):
                entered, release = state["gates"][name]
                entered.set()
                assert release.wait(20), name

        def do_GET(self):
            if self.path.removeprefix("/wait/") in state.get("gates", {}):
                entered, _ = state["gates"][self.path.removeprefix("/wait/")]
                return self.send(200 if entered.wait(15) else 408, {})
            if self.auth():
                assert self.path == "/v1/models"
                self.send(200, {"data": [{"id": MODEL, "owned_by": "strata", "created": 123,
                    "status": {"value": "loaded"}, "max_model_len": 262144,
                    "context_length": 262144, "max_context_length": 262144}]})

        def do_POST(self):
            if self.path.removeprefix("/release/") in state.get("gates", {}):
                _, release = state["gates"][self.path.removeprefix("/release/")]
                release.set()
                return self.send(200, {})
            if not self.auth():
                return
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            for forbidden in [KEY.encode(), b"NEVER_SEND_THIS", b"UNCOMMITTED_ONLY"]:
                assert forbidden not in raw
            body = json.loads(raw)
            assert body["model"] == MODEL and body["tool_choice"] == "none" and not body["strata_mcp"]
            assert "tools" not in body and body["chat_template_kwargs"]["enable_thinking"] is False
            assert json.loads(body["messages"][1]["content"])["approved_files"] == state["files"]
            count = 8193 if state["mode"] == "budget" else 256
            if self.path == "/tokenize":
                state["counts"].append(body)
                self.gate(f"count-{len(state['counts'])}")
                self.send(200, {"count": count, "tokens": [1] * count, "max_model_len": 262144})
                return
            assert self.path == "/v1/chat/completions" and body == state["counts"][-1]
            state["generations"].append(body)
            generation = len(state["generations"])
            self.gate(f"reply-{generation}")
            state["entered"].set()
            if state["mode"] == "pause":
                state["release"].wait(8)
            reply = state["reply"]
            if "gates" in state and generation < 3:
                # Distinguish each discarded patch from the fresh goal's result.
                reply = {"edits": [dict(EDIT[0], new_string="return 99"), EDIT[1]]}
            try:
                self.send(200, {"model": MODEL, "choices": [{"message": {"content": reply if isinstance(reply, str)
                            else json.dumps(reply)}, "finish_reason": "stop"}],
                            "usage": {"prompt_tokens": count, "completion_tokens": 60, "total_tokens": count + 60}})
            except (BrokenPipeError, ConnectionResetError):
                # The cancellation watchdog may already have closed a held reply.
                if "gates" not in state or generation >= 3:
                    raise

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        state["url"] = f"http://127.0.0.1:{server.server_port}"
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield state
        finally:
            state["release"].set()
            server.shutdown()
            thread.join(2)


def create(client, provider, *, targets=None, approve=True, auth=HEADERS):
    sid = str(uuid4())
    assert client.post("/inbox/sessions", headers=auth,
                       json={"id": sid, "project_id": "fixture", "title": "Coordinate two files"}).status_code == 201
    route = f"/inbox/sessions/{sid}/tasks"
    payload = {"id": str(uuid4()), "action": batch.ACTION, "model": MODEL,
               "targets": targets or ["format.py", "calc.py"], "endpoint": provider["url"]}
    result = client.post(route, headers=auth, json=payload)
    assert result.status_code == 201, result.text
    row = result.json()
    assert client.post(route, headers=auth, json={**payload, "targets": list(reversed(payload["targets"]))}).json() == row
    assert client.post(route, headers=auth, json={**payload, "targets": ["outside.py", "calc.py"]}).status_code == 409
    endpoint = route + "/" + row["id"]
    body = {"digest": row["digest"]}
    if approve:
        assert client.post(endpoint + "/decision", headers=auth, json={**body, "approved": True}).is_success
    return route, endpoint, body, row


def test_batch_exact_pinned_files_one_request_and_atomic_durable_patch(project, provider):
    client, repo = project
    route, endpoint, body, row = create(client, provider, approve=False)
    headers = {**HEADERS, "X-Forge-Strata": KEY}
    assert row["sandbox"]["coding"]["targets"] == ["calc.py", "format.py"]
    assert row["sandbox"]["image_id"] is None and row["sandbox"]["limits"]["writes"] == 3
    assert not provider["requests"]
    assert client.post(endpoint + "/code", headers=headers, json=body).status_code == 409
    assert client.post(endpoint + "/decision", headers=HEADERS, json={**body, "approved": True}).is_success
    pre = client.post(endpoint + "/preflight", headers=headers, json=body)
    assert pre.is_success and pre.json()["input_tokens"] == 256
    assert not provider["generations"]
    result = client.post(endpoint + "/code", headers=headers, json=body)
    assert result.is_success, result.text
    saved = result.json()
    receipt = saved["receipt"]
    assert receipt["status"] == "review_ready" and receipt["checks"] == []
    patch = receipt["review"]
    assert [x["path"] for x in patch["changes"]] == sorted(FILES)
    assert "+    return 2" in patch["patch"] and "+    return 'new'" in patch["patch"]
    assert patch["applied"] is False and patch["execution"] == "not_run" and patch["syntax"] == "compiled"
    assert patch["token_usage"]["total_tokens"] == 316 and KEY not in json.dumps(saved)
    assert client.get(route, headers=HEADERS).json() == [saved]
    assert client.post(endpoint + "/code", headers=headers, json=body).json() == saved
    assert len(provider["generations"]) == 1
    assert (repo / "calc.py").read_text() == "UNCOMMITTED_ONLY = 99\n"
    assert (repo / "format.py").read_text() == FILES["format.py"]
    # Independent fixture oracle; apply the hand-authored synthetic result
    # only to a fresh disposable copy, never as part of Forge's review.
    candidate = repo.parent / "independent-oracle"
    candidate.mkdir()
    for path, text in FILES.items():
        (candidate / path).write_text(text)
    subprocess.run(["git", "apply", "--check", "-"], cwd=candidate, input=patch["patch"], text=True, check=True)
    subprocess.run(["git", "apply", "-"], cwd=candidate, input=patch["patch"], text=True, check=True)
    for change in patch["changes"]:
        assert hashlib.sha256((candidate / change["path"]).read_bytes()).hexdigest() == change["after_sha256"]
    subprocess.run([sys.executable, "-I", "-B", "-c",
                    "import runpy; assert runpy.run_path('calc.py')['amount']() == 2; "
                    "assert runpy.run_path('format.py')['label']() == 'new'"], cwd=candidate, check=True)
    assert receipt["checks"] == []
    assert [e["kind"] for e in client.get(route.removesuffix("/tasks") + "/events", headers=HEADERS).json()["events"]] == [
        "completed", "claim_committed", "approved", "requested"]


@pytest.mark.parametrize("reply", [
    {"edits": [EDIT[0], {**EDIT[1], "new_string": "return ("}]},
    {"edits": [EDIT[0], {**EDIT[1], "path": "outside.py"}]},
    {"edits": [EDIT[0], EDIT[0]]},
    {"edits": [EDIT[0], {**EDIT[1], "old_string": "missing"}]},
    {"edits": [EDIT[0], {**EDIT[1], "new_string": KEY}]},
    {"edits": []},
    {"edits": [EDIT[0]], "shell": "must not run"},
    '{"edits":[],"edits":[{}]}',
])
def test_invalid_second_edit_or_batch_blocks_entire_patch(project, provider, reply):
    client, repo = project
    provider["reply"] = reply
    _, endpoint, body, _ = create(client, provider)
    response = client.post(endpoint + "/code", headers={**HEADERS, "X-Forge-Strata": KEY}, json=body)
    assert response.is_success, response.text
    receipt = response.json()["receipt"]
    assert receipt["status"] == "blocked" and not receipt.get("review") and receipt["checks"] == []
    assert KEY not in json.dumps(receipt)
    assert (repo / "calc.py").read_text() == "UNCOMMITTED_ONLY = 99\n"
    assert (repo / "format.py").read_text() == FILES["format.py"]
    assert len(provider["generations"]) == 1
    with inbox.SessionLocal() as db:
        assert not db.scalars(select(inbox.InboxCandidate)).all()


def test_scope_checks_reject_alias_and_budget_leaving_approval_available(project, provider):
    client, _ = project
    route, endpoint, body, _ = create(client, provider)
    for targets in [["calc.py", "CALC.py"], ["calc.py", "../outside.py"], ["calc.py", "missing.py"],
                    ["calc.py", "format.py", "outside.py", "fourth.py"]]:
        result = client.post(route, headers=HEADERS, json={"id": str(uuid4()), "action": batch.ACTION,
                             "model": MODEL, "targets": targets, "endpoint": provider["url"]})
        assert result.status_code in {409, 422}
    assert not provider["generations"]
    provider["mode"] = "budget"
    failure = client.post(endpoint + "/code", headers={**HEADERS, "X-Forge-Strata": KEY}, json=body)
    assert failure.status_code == 409
    assert not provider["generations"]
    assert client.get(route, headers=HEADERS).json()[0]["state"] == "approved"


def test_candidate_does_not_mutate_baseline_after_rejected_edit():
    baseline = {path: (text.encode(), 0o644) for path, text in FILES.items()}
    before = baseline.copy()
    bad = json.dumps({"edits": [EDIT[0], {**EDIT[1], "old_string": "absent"}]})
    with pytest.raises(ValueError):
        batch.candidate_for(bad, baseline, sorted(FILES), KEY)
    assert baseline == before


def test_batch_cancellation_never_publishes_any_partial_result(project, provider):
    client, _, = project
    route, endpoint, body, _ = create(client, provider)
    headers = {**HEADERS, "X-Forge-Strata": KEY}
    provider["mode"] = "pause"
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(client.post, endpoint + "/code", headers=headers, json=body)
        assert provider["entered"].wait(5)
        stopped = client.post(endpoint + "/cancel", headers=HEADERS, json=body)
        assert stopped.is_success and stopped.json()["receipt"]["status"] == "blocked"
        assert stopped.json()["receipt"]["cleanup"] == "not_attempted"
        provider["release"].set()
        assert future.result(10).json() == stopped.json()
    assert client.post(endpoint + "/code", headers=headers, json=body).json() == stopped.json()
    assert len(provider["generations"]) == 1
    events = client.get(route.removesuffix("/tasks") + "/events", headers=HEADERS).json()["events"]
    assert [e["kind"] for e in events] == ["cancel_requested", "claim_committed", "approved", "requested"]
    with inbox.SessionLocal() as db:
        assert not db.scalars(select(inbox.InboxCandidate)).all()


def test_batch_pinned_commit_survives_new_head(project, provider):
    client, repo = project
    _, endpoint, body, row = create(client, provider)
    (repo / "format.py").write_text("NEW_HEAD_ONLY = 88\n")
    subprocess.run(["git", "add", "format.py"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                    "commit", "-qm", "new HEAD fixture"], cwd=repo, check=True)
    result = client.post(endpoint + "/code", headers={**HEADERS, "X-Forge-Strata": KEY}, json=body)
    assert result.is_success and result.json()["receipt"]["status"] == "review_ready"
    assert result.json()["receipt"]["commit"] == row["sandbox"]["commit"]
    assert (repo / "format.py").read_text() == "NEW_HEAD_ONLY = 88\n"
    assert len(provider["generations"]) == 1


@pytest.mark.skipif(os.getenv("FORGE_BATCH_SIDECAR") != "1", reason="requires installed desktop runtime")
def test_batch_actual_installed_sidecar(project, provider):
    _, repo = project
    state = repo.parent / "batch state"
    state.mkdir()
    ready = repo.parent / "batch-ready.json"
    config = repo.parent / "batch-config.json"
    config.write_text(json.dumps({"python": sys.executable, "projects": [
        {"id": "fixture", "name": "Batch review", "checkout": str(repo)}]}))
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
        deadline = time.monotonic() + 20
        while not ready.is_file() and time.monotonic() < deadline:
            assert proc.poll() is None
            time.sleep(0.05)
        marker = json.loads(ready.read_text())
        assert marker["pid"] == proc.pid
        with httpx.Client(base_url=f"http://127.0.0.1:{marker['port']}", timeout=15, trust_env=False) as client:
            assert client.get("/inbox/sessions").status_code == 401
            assert client.get("/runtime/config", headers=headers).json()["runtime_profile"]["kind"] == "desktop-only"
            route, endpoint, body, _ = create(client, provider, auth=headers)
            result = client.post(endpoint + "/code", headers={**headers, "X-Forge-Strata": KEY}, json=body)
            assert result.is_success and result.json()["receipt"]["status"] == "review_ready"
            saved = result.json()
            assert client.get(route, headers=headers).json() == [saved]
            assert client.post(endpoint + "/code", headers={**headers, "X-Forge-Strata": KEY}, json=body).json() == saved
            assert len(saved["receipt"]["review"]["changes"]) == 2
            assert not saved["receipt"]["checks"]
        proc.stdin.close()
        assert proc.wait(timeout=8) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
    assert len(provider["generations"]) == 1
    # Real lean runtime persisted the candidate atomically in its private DB;
    # API above returned only the review patch. Inspect offline after shutdown.
    with closing(sqlite3.connect(state / "control.db")) as db:
        rows = db.execute("SELECT candidate_sha256, artifact FROM inbox_private_candidates").fetchall()
    assert len(rows) == 1
    assert hashlib.sha256(rows[0][1]).hexdigest() == rows[0][0] == saved["receipt"]["review"]["candidate_sha256"]
    assert KEY.encode() not in rows[0][1]


@pytest.mark.skipif(os.getenv("FORGE_BATCH_BROWSER") != "1", reason="requires npm ci and Chrome")
@pytest.mark.parametrize("script", ["strata-batch", "strata-stop"])
def test_batch_browser(project, setup_inbox, provider, monkeypatch, script):
    _, repo = project
    _, engine, _ = setup_inbox
    if script == "strata-stop":
        provider["gates"] = {name: (Event(), Event()) for name in ("count-2", "count-4", "reply-1", "reply-2")}
    api.ApprovalRecord.__table__.create(engine, checkfirst=True)
    monkeypatch.setattr(api, "SessionLocal", inbox.SessionLocal)
    monkeypatch.setattr(api, "list_project_snapshots", lambda: [
        dict(id="fixture", name="Batch review exercise", repo_path=str(repo))])
    monkeypatch.setattr(api, "list_runtime_snapshots", lambda: [])
    monkeypatch.setattr(api, "get_config_snapshot", lambda: {})
    monkeypatch.setattr(api, "get_system_snapshot", lambda: dict(
        control_plane=dict(pid=44, status="running"), gateway=dict(pid=None, status="stopped"), active_pge_runs=0))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        server = uvicorn.Server(uvicorn.Config(api.app, lifespan="off", log_level="error"))
        worker = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        worker.start()
        try:
            subprocess.run(["node", f"tests/{script}.mjs"], cwd=Path(__file__).parents[1] / "web",
                           env={**os.environ, "FORGE_CONTROL_URL": f"http://127.0.0.1:{listener.getsockname()[1]}",
                                "STRATA_FIXTURE_URL": provider["url"]}, check=True, timeout=90)
        finally:
            for _, release in provider.get("gates", {}).values():
                release.set()
            server.should_exit = True
            worker.join(5)
    with inbox.SessionLocal() as db:
        if script == "strata-stop":
            revoked, raced, cancelled, fresh = db.scalars(
                select(inbox.InboxTask).order_by(inbox.InboxTask.created_at)).all()
            assert revoked.state == "revoked" and revoked.receipt is None
            assert revoked.sandbox_job.claimed_at is None
            assert len({t.digest for t in (revoked, raced, cancelled, fresh)}) == 4
            for task in (raced, cancelled):
                assert task.state == "complete" and task.receipt["status"] == "blocked"
                assert "review" not in task.receipt
                events = db.scalars(select(inbox.InboxEvent.kind).where(
                    inbox.InboxEvent.task_id == task.id).order_by(inbox.InboxEvent.sequence)).all()
                assert events == ["requested", "approved", "claim_committed", "cancel_requested"]
            assert fresh.receipt["status"] == "review_ready"
            assert "+    return 2" in fresh.receipt["review"]["patch"]
            assert "return 99" not in fresh.receipt["review"]["patch"]
            assert (repo / "calc.py").read_text() == "UNCOMMITTED_ONLY = 99\n"
            assert db.scalars(select(inbox.InboxCandidate.task_id)).all() == [fresh.id]
            assert len(provider["counts"]) == 8
            assert [json.loads(b["messages"][1]["content"])["goal"] for b in provider["generations"]] == [
                "Race the claim", "Discard this reply", "Coordinate two files"]
            return
        task = db.query(inbox.InboxTask).one()
        assert task.state == "complete" and task.receipt["status"] == "review_ready"
        assert len(task.receipt["review"]["changes"]) == 2
    assert len(provider["generations"]) == 1


def _private_input(row):
    return {key: row[key] for key in ("project_id", "session_id")} | {"task_id": row["id"]}


def test_private_candidate_survives_reopen_and_is_bound_to_owner(project, setup_inbox, provider, monkeypatch):
    client, repo = project
    _, engine, _ = setup_inbox
    # Commit a small eligible project with independent tests without changing
    # the two approved model inputs.
    (repo / "outside.py").unlink()
    (repo / "tests").mkdir()
    (repo / "tests/test_expected.py").write_text("def test_expected():\n    assert True\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    (repo / "calc.py").write_text(FILES["calc.py"])
    subprocess.run(["git", "add", "calc.py"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                    "commit", "-qm", "independent tests"], cwd=repo, check=True)
    route, endpoint, body, row = create(client, provider)
    headers = {**HEADERS, "X-Forge-Strata": KEY}
    result = client.post(endpoint + "/code", headers=headers, json=body)
    assert result.is_success, result.text
    saved = result.json()
    assert "artifact" not in saved and "artifact" not in saved["receipt"]["review"]
    db_url = str(engine.url)
    engine.dispose()
    reopened = create_engine(db_url)
    monkeypatch.setattr(inbox, "SessionLocal", sessionmaker(bind=reopened, expire_on_commit=False))
    try:
        with inbox.SessionLocal() as db:
            evidence = inbox.private_candidate_evidence(db, **_private_input(row))
            manifest, candidate = batch_test_artifact.prepare(**evidence)
            assert manifest["review_candidate_sha256"] == saved["receipt"]["review"]["candidate_sha256"]
            assert KEY.encode() not in evidence["artifact"]
            assert review_artifact._files(candidate)["tests/test_expected.py"][0] == b"def test_expected():\n    assert True\n"
            for field in ("project_id", "session_id", "task_id"):
                with pytest.raises(review_artifact.ReviewBlocked):
                    inbox.private_candidate_evidence(db, **{**_private_input(row), field: str(uuid4())})
        assert client.get(route, headers=HEADERS).json() == [saved]
        assert client.post(endpoint + "/code", headers=headers, json=body).json() == saved
        assert len(provider["generations"]) == 1
        with inbox.SessionLocal() as db:
            assert len(db.scalars(select(inbox.InboxCandidate)).all()) == 1
    finally:
        reopened.dispose()


@pytest.mark.parametrize("mutation", ["artifact", "digest", "receipt", "expiry", "legacy"])
def test_private_evidence_invalid_or_expired_fails_closed(project, provider, mutation):
    client, _ = project
    _, endpoint, body, row = create(client, provider)
    result = client.post(endpoint + "/code", headers={**HEADERS, "X-Forge-Strata": KEY}, json=body)
    assert result.is_success
    with inbox.SessionLocal() as db:
        record = db.get(inbox.InboxCandidate, row["id"])
        assert record is not None
        if mutation == "artifact":
            record.artifact = b"wrong content"
        elif mutation == "digest":
            record.approval_digest = "0" * 64
        elif mutation == "receipt":
            record.receipt_sha256 = "0" * 64
        elif mutation == "expiry":
            record.expires_at = "2000-01-01T00:00:00+00:00"
        else:
            db.delete(record)
        db.commit()
    with inbox.SessionLocal() as db:
        with pytest.raises(review_artifact.ReviewBlocked):
            inbox.private_candidate_evidence(db, **_private_input(row))
    if mutation == "expiry":
        inbox.maintain_private_candidates()
        with inbox.SessionLocal() as db:
            assert db.get(inbox.InboxCandidate, row["id"]) is None


def test_candidate_and_receipt_are_rolled_back_together(project, provider, monkeypatch):
    client, _ = project
    route, endpoint, body, row = create(client, provider)
    original = inbox.journal
    def fail_at_commit(db, owner, kind, stamp, receipt_status=None):
        if kind == "completed":
            db.flush()
            raise RuntimeError("injected failure after private candidate insert")
        return original(db, owner, kind, stamp, receipt_status)
    monkeypatch.setattr(inbox, "journal", fail_at_commit)
    with pytest.raises(RuntimeError, match="injected failure"):
        client.post(endpoint + "/code", headers={**HEADERS, "X-Forge-Strata": KEY}, json=body)
    with inbox.SessionLocal() as db:
        task = db.get(inbox.InboxTask, row["id"])
        assert task.state == "checking" and task.receipt is None
        assert db.get(inbox.InboxCandidate, row["id"]) is None
        db.execute(update(inbox.SandboxJob).where(inbox.SandboxJob.task_id == row["id"]).values(
            recover_after="2000-01-01T00:00:00+00:00"))
        db.commit()
    monkeypatch.setattr(inbox, "journal", original)
    recovered = client.post(endpoint + "/recover", json=body, headers=HEADERS)
    assert recovered.is_success and recovered.json()["receipt"]["status"] == "blocked"
    assert client.get(route, headers=HEADERS).json() == [recovered.json()]
    with inbox.SessionLocal() as db:
        assert db.get(inbox.InboxCandidate, row["id"]) is None
    assert len(provider["generations"]) == 1


def test_insecure_sqlite_file_does_not_retain_extra_source(project, setup_inbox, provider):
    client, _ = project
    _, engine, _ = setup_inbox
    Path(engine.url.database).chmod(0o644)
    _, endpoint, body, row = create(client, provider)
    result = client.post(endpoint + "/code", headers={**HEADERS, "X-Forge-Strata": KEY}, json=body)
    assert result.is_success and result.json()["receipt"]["status"] == "review_ready"
    with inbox.SessionLocal() as db:
        assert db.get(inbox.InboxCandidate, row["id"]) is None
        with pytest.raises(review_artifact.ReviewBlocked):
            inbox.private_candidate_evidence(db, **_private_input(row))


def test_candidate_cap_prevents_extra_retention(project, provider, monkeypatch):
    client, _ = project
    monkeypatch.setattr(inbox, "ARTIFACT_CAP", 0)
    _, endpoint, body, row = create(client, provider)
    result = client.post(endpoint + "/code", headers={**HEADERS, "X-Forge-Strata": KEY}, json=body)
    assert result.is_success and result.json()["receipt"]["status"] == "review_ready"
    with inbox.SessionLocal() as db:
        assert db.get(inbox.InboxCandidate, row["id"]) is None


def test_legacy_approval_does_not_silently_authorize_retention(project, provider):
    client, _ = project
    _, endpoint, _, row = create(client, provider, approve=False)
    with inbox.SessionLocal() as db:
        task = db.get(inbox.InboxTask, row["id"])
        scope = dict(task.sandbox_job.scope)
        scope["coding"] = dict(scope["coding"])
        scope["coding"].pop("candidate_retention")
        # Simulate an old pending task created before retention was added.
        task.sandbox_job.scope = scope
        task.digest = inbox.digest_for(task.id, task.session_id, task.project_id, task.checkout, task.action, scope)
        digest = task.digest
        db.commit()
    body = {"digest": digest}
    assert client.post(endpoint + "/decision", headers=HEADERS, json={**body, "approved": True}).is_success
    result = client.post(endpoint + "/code", headers={**HEADERS, "X-Forge-Strata": KEY}, json=body)
    assert result.is_success and result.json()["receipt"]["status"] == "review_ready"
    with inbox.SessionLocal() as db:
        assert db.get(inbox.InboxCandidate, row["id"]) is None


def test_candidate_schema_added_to_preexisting_control_db(tmp_path, monkeypatch):
    from sqlalchemy import create_engine, inspect
    from sqlalchemy.orm import sessionmaker

    from forge_pge.control_plane import database

    path = tmp_path / "previous-control.db"
    engine = create_engine("sqlite:///" + str(path))
    try:
        inbox.Base.metadata.create_all(engine, tables=[
            inbox.InboxSession.__table__, inbox.InboxTask.__table__,
            inbox.SandboxJob.__table__, inbox.InboxEvent.__table__,
        ])
        path.chmod(0o600)
        monkeypatch.setattr(database, "engine", engine)
        monkeypatch.setattr(inbox, "SessionLocal", sessionmaker(bind=engine, expire_on_commit=False))
        assert "inbox_private_candidates" not in inspect(engine).get_table_names()
        database.create_schema()
        inbox.maintain_private_candidates()
        assert "inbox_private_candidates" in inspect(engine).get_table_names()
        with inbox.SessionLocal() as db:
            assert not db.scalars(select(inbox.InboxCandidate)).all()
    finally:
        engine.dispose()


@pytest.fixture
def remembered(project, setup_inbox, monkeypatch):
    from forge_pge.control_plane import personal_memory as memory
    client, _ = project
    _, engine, repo = setup_inbox
    memory.ProjectPreference.__table__.create(engine)
    monkeypatch.setattr(inbox, "project_checkout", lambda p: str(repo) if p in {"fixture", "other"} else None)
    for p in ("fixture", "other"):
        assert client.put(f"/memory/projects/{p}/export_format", headers=HEADERS, json={
            "value": "xlsx" if p == "fixture" else "json", "expected_revision": 0}).is_success
    assert client.put("/memory/projects/fixture/language", headers=HEADERS, json={
        "value": "bengali", "expected_revision": 0}).is_success
    return client, engine


def memory_request(client, provider, *, selection=True, approve=True):
    sid = str(uuid4())
    assert client.post("/inbox/sessions", headers=HEADERS, json={
        "id": sid, "project_id": "fixture", "title": "Coordinate two files"}).is_success
    route = f"/inbox/sessions/{sid}/tasks"
    payload = {"id": str(uuid4()), "action": batch.ACTION, "model": MODEL,
               "targets": ["format.py", "calc.py"], "endpoint": provider["url"]}
    if selection:
        payload["memory"] = {"project_id": "fixture", "preferences": [{"key": "export_format", "revision": 1}]}
    r = client.post(route, headers=HEADERS, json=payload)
    assert r.status_code == 201, r.text
    row = r.json()
    endpoint = route + "/" + row["id"]
    body = {"digest": row["digest"]}
    if approve:
        assert client.post(endpoint + "/decision", headers=HEADERS, json={**body, "approved": True}).is_success
    return route, endpoint, body, row, payload


def test_memory_is_explicit_project_bound_and_exact_counted(remembered, provider):
    client, _ = remembered
    route, endpoint, body, row, payload = memory_request(client, provider)
    scope = row["sandbox"]["coding"]
    assert scope["memory_refs"] == ["export_format:1"] and scope["memory_project"] == "fixture"
    assert "xlsx" not in json.dumps(row) and "bengali" not in json.dumps(row)
    assert not provider["requests"]
    assert client.post(route, headers=HEADERS, json={**payload, "memory": None}).status_code == 409
    for changed in (
        {"project_id": "other", "preferences": payload["memory"]["preferences"]},
        {"project_id": "fixture", "preferences": [{"key": "export_format", "revision": 2}]},
        {"project_id": "fixture", "preferences": payload["memory"]["preferences"] * 2},
    ):
        assert client.post(route, headers=HEADERS, json={**payload, "id": str(uuid4()),
            "memory": changed}).status_code in {409, 422}

    assert client.post(route, headers={**HEADERS, "Origin": "https://external.invalid"},
                       json={**payload, "id": str(uuid4())}).status_code == 403
    headers = {**HEADERS, "X-Forge-Strata": KEY}
    assert client.post(endpoint + "/preflight", headers=headers, json=body).is_success
    assert not provider["generations"]
    result = client.post(endpoint + "/code", headers=headers, json=body)
    assert result.is_success and result.json()["receipt"]["status"] == "review_ready", result.text
    model = provider["generations"][0]
    assert model == provider["counts"][-1]
    assert model["messages"][0]["content"] == batch.MEMORY_PROMPT
    assert json.loads(model["messages"][1]["content"])["project_preferences"] == {"export_format": "xlsx"}
    assert "bengali" not in json.dumps(model) and "xlsx" not in json.dumps(result.json())
    # No selection, even while preferences exist, uses the exact original wire contract.
    _, default_endpoint, default_body, default_row, _ = memory_request(client, provider, selection=False)
    assert "memory_refs" not in default_row["sandbox"]["coding"]
    assert client.post(default_endpoint + "/code", headers=headers, json=default_body).is_success
    default = provider["generations"][-1]
    assert default["messages"][0]["content"] == batch.PROMPT
    assert set(json.loads(default["messages"][1]["content"])) == {"goal", "approved_files"}


@pytest.mark.parametrize("change", ["correct", "forget", "expire"])
def test_stale_memory_never_submits_prompt_after_restart(remembered, provider, monkeypatch, change):
    from forge_pge.control_plane import personal_memory as memory
    client, engine = remembered
    _, endpoint, body, _, _ = memory_request(client, provider)
    path = "/memory/projects/fixture/export_format"
    if change == "correct":
        assert client.put(path, headers=HEADERS, json={"value": "csv", "expected_revision": 1}).is_success
    elif change == "forget":
        assert client.delete(path, headers=HEADERS, params={"expected_revision": 1}).is_success
    else:
        with inbox.SessionLocal() as db:
            db.execute(update(memory.ProjectPreference).where(memory.ProjectPreference.project_id == "fixture",
                memory.ProjectPreference.key == "export_format").values(expires_at=inbox.now()))
            db.commit()
    engine.dispose()
    reopened = create_engine(str(engine.url))
    monkeypatch.setattr(inbox, "SessionLocal", sessionmaker(bind=reopened, expire_on_commit=False))
    try:
        headers = {**HEADERS, "X-Forge-Strata": KEY}
        for suffix in ("/preflight", "/code"):
            assert client.post(endpoint + suffix, headers=headers, json=body).status_code == 409
        assert not provider["counts"] and not provider["generations"]
        _, clean_endpoint, clean_body, _, _ = memory_request(client, provider, selection=False)
        assert client.post(clean_endpoint + "/code", headers=headers, json=clean_body).is_success
        assert "project_preferences" not in json.loads(provider["generations"][-1]["messages"][1]["content"])
        assert "xlsx" not in json.dumps(provider["generations"])
    finally:
        reopened.dispose()


def test_forget_after_claim_before_generation_blocks(remembered, provider, monkeypatch):
    client, _ = remembered
    _, endpoint, body, _, _ = memory_request(client, provider)
    original = batch.execute

    def forget_before_dispatch(*args, **kwargs):
        response = client.delete("/memory/projects/fixture/export_format",
                                 headers=HEADERS, params={"expected_revision": 1})
        assert response.is_success
        return original(*args, **kwargs)

    monkeypatch.setattr(batch, "execute", forget_before_dispatch)
    headers = {**HEADERS, "X-Forge-Strata": KEY}
    response = client.post(endpoint + "/code", headers=headers, json=body)
    assert response.is_success and response.json()["receipt"]["status"] == "blocked", response.text
    assert "Selected project memory changed" in response.json()["receipt"]["reason"]
    assert provider["counts"] and not provider["generations"]
    assert client.post(endpoint + "/code", headers=headers, json=body).json() == response.json()


def test_correction_during_count_invalidates_preflight(remembered, provider, monkeypatch):
    from forge_pge.control_plane import strata_review
    client, _ = remembered
    _, endpoint, body, _, _ = memory_request(client, provider)
    original = strata_review.StrataProvider.counted

    def correct_after_count(self, *args, **kwargs):
        counted = original(self, *args, **kwargs)
        assert client.put("/memory/projects/fixture/export_format", headers=HEADERS,
                          json={"value": "csv", "expected_revision": 1}).is_success
        return counted

    monkeypatch.setattr(strata_review.StrataProvider, "counted", correct_after_count)
    response = client.post(endpoint + "/code", headers={**HEADERS, "X-Forge-Strata": KEY}, json=body)
    assert response.status_code == 409
    assert len(provider["counts"]) == 1 and not provider["generations"]


def test_stale_selection_cannot_be_approved_or_rebound(remembered, provider):
    client, _ = remembered
    route, endpoint, body, _, payload = memory_request(client, provider, approve=False)
    assert client.put("/memory/projects/fixture/export_format", headers=HEADERS,
                      json={"value": "csv", "expected_revision": 1}).is_success
    assert client.post(endpoint + "/decision", headers=HEADERS,
                       json={**body, "approved": True}).status_code == 409
    corrected = {**payload, "memory": {"project_id": "fixture",
                                      "preferences": [{"key": "export_format", "revision": 2}]}}
    assert client.post(route, headers=HEADERS, json=corrected).status_code == 409
    new = client.post(route, headers=HEADERS, json={**corrected, "id": str(uuid4())})
    assert new.status_code == 201 and new.json()["digest"] != body["digest"]
    assert not provider["requests"]


@pytest.mark.skipif(os.getenv("FORGE_BATCH_BROWSER") != "1", reason="requires npm ci and Chrome")
def test_memory_recall_browser_restart(remembered, project, provider, monkeypatch, tmp_path):
    from forge_pge.control_plane import personal_memory as memory
    client, engine = remembered
    _, repo = project
    api.ApprovalRecord.__table__.create(engine, checkfirst=True)
    monkeypatch.setattr(api, "SessionLocal", inbox.SessionLocal)
    monkeypatch.setattr(api, "list_project_snapshots", lambda: [
        dict(id="fixture", name="Batch review exercise", repo_path=str(repo)),
        dict(id="other", name="Other exercise", repo_path=str(repo))])
    monkeypatch.setattr(api, "list_runtime_snapshots", lambda: [])
    monkeypatch.setattr(api, "get_config_snapshot", lambda: {})
    monkeypatch.setattr(api, "get_system_snapshot", lambda: dict(
        control_plane=dict(pid=44, status="running"), gateway=dict(pid=None, status="stopped"), active_pge_runs=0))

    def browser_phase(phase):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(32)
            server = uvicorn.Server(uvicorn.Config(api.app, lifespan="off", log_level="error"))
            worker = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
            worker.start()
            try:
                subprocess.run(["node", "tests/memory-recall.mjs"], cwd=Path(__file__).parents[1] / "web",
                               env={**os.environ, "FORGE_CONTROL_URL": f"http://127.0.0.1:{listener.getsockname()[1]}",
                                    "STRATA_FIXTURE_URL": provider["url"], "FORGE_RECALL_PHASE": phase,
                                    "FORGE_RECALL_HASH": str(tmp_path / "goal-hash")}, check=True, timeout=100)
            finally:
                server.should_exit = True
                worker.join(5)

    browser_phase("prepare")
    assert not provider["counts"] and not provider["generations"]
    with inbox.SessionLocal() as db:
        row = db.get(memory.ProjectPreference, ("fixture", "export_format"))
        assert row.value is None and row.revision == 2
        assert db.query(inbox.InboxTask).one().state == "pending"
    engine.dispose()
    reopened = create_engine(str(engine.url))
    factory = sessionmaker(bind=reopened, expire_on_commit=False)
    monkeypatch.setattr(api, "SessionLocal", factory)
    monkeypatch.setattr(inbox, "SessionLocal", factory)
    try:
        assert client.put("/memory/projects/fixture/export_format", headers=HEADERS,
                          json={"value": "csv", "expected_revision": 2}).is_success
        browser_phase("reopen")
        assert len(provider["generations"]) == 2
        default, selected = (json.loads(body["messages"][1]["content"]) for body in provider["generations"])
        assert set(default) == {"goal", "approved_files"}
        assert selected["project_preferences"] == {"export_format": "csv"}
        assert "xlsx" not in json.dumps(provider["generations"]) and "bengali" not in json.dumps(provider["generations"])
        with inbox.SessionLocal() as db:
            tasks = db.scalars(select(inbox.InboxTask).order_by(inbox.InboxTask.created_at)).all()
            assert [task.state for task in tasks] == ["pending", "complete", "complete"]
            assert all(task.receipt["status"] == "review_ready" for task in tasks[1:])
            assert all(value not in json.dumps(task.receipt) for task in tasks[1:] for value in ("xlsx", "csv", "bengali"))
    finally:
        reopened.dispose()


def test_batch_preflight_reports_auth_probe_http_403_accurately(project, provider, monkeypatch):
    client, _ = project
    _, endpoint, body, _ = create(client, provider)

    def forbidden(self):
        raise inbox.strata.local.LocalProviderHTTPError(403)

    monkeypatch.setattr(inbox.strata.StrataProvider, "require_auth", forbidden)
    resp = client.post(endpoint + "/preflight", headers={**HEADERS, "X-Forge-Strata": KEY}, json=body)
    assert resp.status_code == 424
    assert "authentication probe returned HTTP 403" in resp.json()["detail"]
    assert "rejected the local key" not in resp.json()["detail"]
