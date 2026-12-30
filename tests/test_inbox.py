import json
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
    inbox.Base.metadata.create_all(engine, tables=[inbox.InboxSession.__table__, inbox.InboxTask.__table__, inbox.SandboxJob.__table__, inbox.InboxEvent.__table__, inbox.InboxCandidate.__table__])
    (tmp_path / "inbox.db").chmod(0o600)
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
    assert [e["kind"] for e in activity(client, url)["events"]] == ["approved", "requested"]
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
    assert [e["kind"] for e in activity(client, url)["events"]] == ["interrupted_resolved", "approved", "requested"]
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


# Deterministic local HTTP provider. The edit fixture is handwritten for tests.
SNAKE = Path(__file__).parent / "fixtures" / "snake"
GOAL = "Build a Python Snake game with movement, food, growth, collisions, restart and score."
MODEL = "fixture/Snake"
KEY = "synthetic-coding-fixture-key"
CHECK_DAEMON = inbox.coding._check_daemon
CODING_HEADERS = {**HEADERS, "X-Forge-Unsloth": KEY}


def snake_checkout(repo, *, collection_error=False):
    (repo / "tests").mkdir()
    (repo / "SPEC.md").write_text("Create snake.py with tkinter only in main(). "
        "Expose Game(), body, food, score, over, step(direction=None), restart(). "
        "Grid 20x20, head at (10,10) moving right. Eating adds one point.")
    test_source = (SNAKE / "game_tests.txt").read_bytes()
    if collection_error:
        test_source += b'\nraise SyntaxError("fixture collection failure must stay private")\n'
    (repo / "tests/test_game.py").write_bytes(test_source)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                    "commit", "-m", "synthetic Snake exercise"], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def model_wire(monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    from forge_pge.forge_runtime import local_provider

    state = dict(mode="", used=[], requests=[], counted=[], generated=[], model=MODEL,
                 entered=Event(), release=Event(), second_count=Event())
    fixture = (SNAKE / "first_candidate.txt").read_text()
    broken_suffix = "\ndef unfinished(\n"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send_json(self, data):
            raw = json.dumps(data).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            try:
                self.wfile.write(raw)
            except BrokenPipeError:
                pass

        def do_GET(self):
            assert self.path == "/v1/models"
            state["requests"].append(self.path)
            if self.headers["Authorization"] != "Bearer " + KEY:
                self.send_response(401)
                self.end_headers()
                return
            model = "wrong-loaded-id" if state["mode"] == "wrong-id" else state["model"]
            self.send_json({"data": [{"id": model, "loaded": state["mode"] != "unloaded"}]})

        def do_POST(self):
            assert self.headers["Authorization"] == "Bearer " + KEY
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            assert KEY.encode() not in raw
            req = json.loads(raw)
            assert req["model"] == state["model"] and req["enable_tools"] is False
            state["requests"].append(self.path)
            mode = state["mode"]
            if self.path == "/v1/chat/count_tokens":
                assert req.pop("reserve_output_tokens") == req["max_tokens"] == 4096
                state["counted"].append(req)
                if mode in {"hold-count", "race", "timeout"}:
                    state["entered"].set()
                    if len(state["counted"]) == 2:
                        state["second_count"].set()
                    state["release"].wait(8)
                self.send_json({"model": "other" if mode == "wrong-count-id" else state["model"],
                                "input_tokens": {"bad-count": "256", "request-limit": 8193}.get(mode, 256),
                                "context_length": 1024 if mode == "budget" else 16384})
                return
            assert self.path == "/v1/chat/completions"
            assert req == state["counted"][-1]
            state["generated"].append(req)
            messages = req["messages"]
            assert json.loads(messages[1]["content"]) == {"goal": GOAL, "target": "snake.py"}
            step = len(state["used"])
            initial = fixture
            edit = {"path": "snake.py", "old_string": "self.score += 2", "new_string": "self.score += 1"}
            if mode == "syntax":
                initial = fixture.replace("self.score += 2", "self.score += 1") + broken_suffix
                edit = {"path": "snake.py", "old_string": broken_suffix, "new_string": ""}
            actions = [
                ("plan", {"summary": "Inspect specification, create Snake, run tests and repair."}),
                ("list_files", {}),
                ("grep", {"pattern": "step("}),
                ("read_file", {"path": "SPEC.md"}),
                ("write_file", {"path": "snake.py", "content": initial}),
                ("run_tests", {}),
                ("read_file", {"path": "snake.py"}),
                ("edit_file", edit),
                ("run_tests", {}),
            ]
            if step == 0 and mode == "wait":
                state["entered"].set()
                state["release"].wait(8)
            if step == 6:
                feedback = json.loads(messages[-1]["content"])["result"]
                if mode == "syntax":
                    syntax = feedback["syntax_error"]
                    assert set(syntax) == {"path", "line", "column"}
                    assert syntax["path"] == "snake.py" and syntax["line"] > 0 and syntax["column"] > 0
                    assert "pytest_exit" not in feedback and "unfinished" not in str(feedback)
                    state["syntax_feedback"] = syntax
                else:
                    assert feedback["pytest_exit"] == 1
            if step == 7:
                assert json.loads(messages[-1]["content"])["result"] == initial
            name, args = actions[step]
            if step == 3 and mode == "traversal":
                args["path"] = "../SPEC.md"
            if step == 1 and mode == "shell":
                name, args = "run_command", {"command": "disallowed"}
            if step == 4 and mode == "test-write":
                args["path"] = "tests/test_game.py"
            if step == 4 and mode == "echo":
                args["content"] += KEY
            state["used"].append(name)
            self.send_json({"model": "wrong" if mode in {"wrong", "race"} else state["model"], "choices": [
                {"finish_reason": "stop", "message": {"content": json.dumps({"name": name, "arguments": args})}}]})

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        monkeypatch.setattr(local_provider, "PORT", server.server_port)
        monkeypatch.setattr(local_provider, "BASE_URL", f"http://127.0.0.1:{server.server_port}/v1")
        thread = Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            yield state
        finally:
            state["release"].set()
            server.shutdown()
            thread.join(2)


def snake_task(repo, *, approve=True, model=MODEL, reasoning=None, collection_error=False):
    snake_checkout(repo, collection_error=collection_error)
    client = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 42000))
    sid = str(uuid4())
    assert client.post("/inbox/sessions", headers=HEADERS, json={
        "id": sid, "title": GOAL, "project_id": "fixture"}).is_success
    tasks = f"/inbox/sessions/{sid}/tasks"
    options = {"id": str(uuid4()), "action": inbox.coding.ACTION, "model": model,
               "reasoning": reasoning, "target": "snake.py"}
    response = client.post(tasks, headers=HEADERS, json=options)
    assert response.is_success, response.text
    task = response.json()
    assert task["sandbox"]["coding"]["goal"] == GOAL
    assert client.post(tasks, headers=HEADERS, json={**options, "model": "changed"}).status_code == 409
    endpoint = tasks + "/" + task["id"]
    body = {"digest": task["digest"]}
    if approve:
        assert client.post(endpoint + "/decision", headers=HEADERS, json={**body, "approved": True}).is_success
    return client, endpoint, body


@pytest.fixture
def offline_coding(setup_inbox, monkeypatch, model_wire):
    monkeypatch.setattr(inbox.coding.sandbox, "docker_base", lambda: ["fixture-docker"])
    monkeypatch.setattr(inbox.coding, "_check_daemon", lambda *_a, **_kw: None)
    monkeypatch.setattr(inbox.coding.sandbox, "local_image", lambda *_a, **_kw: "sha256:" + "c" * 64)
    monkeypatch.setattr(inbox.coding.review, "run_review_tests", lambda *_: pytest.fail("unexpected Docker"))
    return setup_inbox[2]


@pytest.mark.parametrize("mode", ["wrong", "traversal", "shell", "test-write", "echo"])
def test_coding_rejects_unapproved_model_behavior(offline_coding, model_wire, mode):
    client, endpoint, body = snake_task(offline_coding)
    model_wire["mode"] = mode
    result = client.post(endpoint + "/code", headers=CODING_HEADERS, json=body)
    assert result.is_success, result.text
    receipt = result.json()["receipt"]
    assert receipt["status"] == "blocked" and not receipt.get("review")
    assert KEY not in result.text
    calls = model_wire["requests"].copy()
    assert client.post(endpoint + "/code", headers=CODING_HEADERS, json=body).json() == result.json()
    assert model_wire["requests"] == calls


def _saved_coding_task(client, endpoint):
    return client.get(endpoint.rsplit("/", 1)[0], headers=HEADERS).json()[0]


def _assert_unused_approval(client, endpoint):
    task = _saved_coding_task(client, endpoint)
    assert task["state"] == "approved" and task["claimed_at"] is None and task["receipt"] is None


@pytest.mark.parametrize(("mode", "status", "message"), [
    ("bad-key", 424, "rejected the local key"),
    ("budget", 409, "exceed the available budget"),
    ("request-limit", 409, "limit 12288"),
    ("unloaded", 424, "not explicitly reported loaded"),
    ("wrong-id", 424, "missing or ambiguous"),
    ("wrong-count-id", 424, "did not identify the exact approved model"),
    ("bad-count", 424, "exact prompt count and effective context"),
    ("daemon", 424, "Local Docker is unavailable"),
    ("missing-image", 424, "approved local sandbox image is unavailable"),
    ("changed-image", 409, "local sandbox image changed"),
    ("timeout", 504, "timed out"),
])
def test_preflight_failures_leave_approval_unused(offline_coding, model_wire, monkeypatch, mode, status, message):
    client, endpoint, body = snake_task(offline_coding)
    model_wire["mode"] = mode
    if mode == "daemon":
        monkeypatch.setattr(inbox.coding, "_check_daemon", CHECK_DAEMON)
        monkeypatch.setattr(inbox.coding.sandbox, "docker_base", lambda: None)
    if mode == "changed-image":
        monkeypatch.setattr(inbox.coding.sandbox, "local_image", lambda *_a, **_kw: "sha256:" + "d" * 64)
    if mode == "missing-image":
        def unavailable(*_a, **_kw):
            raise inbox.coding.sandbox.ScopeUnavailable("Fixture removed image")
        monkeypatch.setattr(inbox.coding.sandbox, "local_image", unavailable)
    if mode == "timeout":
        monkeypatch.setattr(inbox.coding, "PREFLIGHT_SECONDS", 1)
    headers = ({**CODING_HEADERS, "X-Forge-Unsloth": "wrong-fixture-key"}
               if mode == "bad-key" else CODING_HEADERS)
    for route in ("preflight", "code"):
        reply = client.post(endpoint + "/" + route, headers=headers, json=body)
        assert reply.status_code == status, reply.text
        assert message in reply.json()["detail"] and KEY not in reply.text
        assert reply.headers["Cache-Control"] == "no-store"
        _assert_unused_approval(client, endpoint)
    assert not model_wire["generated"]
    if mode.endswith("image"):
        assert not model_wire["requests"]


def test_preflight_counts_exact_muse_body_and_launch_rechecks(offline_coding, model_wire):
    model = inbox.coding.local.MUSE_MODEL_ID + ":fixture"
    model_wire["model"] = model
    client, endpoint, body = snake_task(offline_coding, model=model, reasoning="high")
    assert client.post(endpoint + "/preflight", headers=HEADERS, json=body).status_code == 400
    assert client.post(endpoint + "/preflight", headers=CODING_HEADERS,
                       json={"digest": "0" * 64}).status_code == 409
    checked = client.post(endpoint + "/preflight", headers=CODING_HEADERS, json=body)
    assert checked.json() == {**body, "input_tokens": 256, "output_reserve": 4096,
                              "model_context": 16384, "request_limit": 12288}
    first, = model_wire["counted"]
    assert first["reasoning_effort"] == "high" and first["temperature"] == 1.0
    assert not model_wire["generated"]
    _assert_unused_approval(client, endpoint)

    model_wire["mode"] = "unloaded"
    assert client.post(endpoint + "/code", headers=CODING_HEADERS, json=body).status_code == 424
    _assert_unused_approval(client, endpoint)
    model_wire["mode"] = "wrong"
    result = client.post(endpoint + "/code", headers=CODING_HEADERS, json=body)
    assert result.json()["receipt"]["status"] == "blocked"
    assert model_wire["generated"] == [first] and model_wire["counted"] == [first, first]
    assert client.post(endpoint + "/preflight", headers=CODING_HEADERS, json=body).status_code == 409
    assert client.post(endpoint + "/code", headers=CODING_HEADERS, json=body).json() == result.json()
    assert len(model_wire["generated"]) == 1


@pytest.mark.parametrize(("route", "interrupt"), [("preflight", "revoke"), ("code", "revoke"), ("code", "expire")])
def test_preflight_race_leaves_no_claim(offline_coding, model_wire, monkeypatch, route, interrupt):
    client, endpoint, body = snake_task(offline_coding)
    model_wire["mode"] = "hold-count"
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(client.post, endpoint + "/" + route, headers=CODING_HEADERS, json=body)
        assert model_wire["entered"].wait(5)
        _assert_unused_approval(client, endpoint)
        if interrupt == "revoke":
            assert client.post(endpoint + "/revoke", headers=HEADERS, json=body).is_success
        else:
            monkeypatch.setattr(inbox, "now", lambda: "2999-01-01T00:00:00.000000+00:00")
        model_wire["release"].set()
        reply = pending.result(7)
    assert reply.status_code == 409 and interrupt in reply.json()["detail"].lower()
    assert _saved_coding_task(client, endpoint)["claimed_at"] is None
    assert not model_wire["generated"]


def test_competing_launches_count_but_only_one_generates(offline_coding, model_wire):
    client, endpoint, body = snake_task(offline_coding)
    model_wire["mode"] = "race"
    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = [pool.submit(client.post, endpoint + "/code", headers=CODING_HEADERS, json=body)
                    for _ in range(2)]
        assert model_wire["second_count"].wait(5)
        _assert_unused_approval(client, endpoint)
        crowded = client.post(endpoint + "/preflight", headers=CODING_HEADERS, json=body)
        assert crowded.status_code == 429
        model_wire["release"].set()
        assert all(attempt.result(7).is_success for attempt in attempts)
    assert len(model_wire["generated"]) == 1
    assert _saved_coding_task(client, endpoint)["state"] == "complete"


def test_coding_approval_route_and_project_binding(offline_coding, model_wire):
    client, endpoint, body = snake_task(offline_coding, approve=False)
    assert client.post(endpoint + "/code", headers=CODING_HEADERS, json=body).status_code == 409
    assert client.post(endpoint + "/code", headers=HEADERS, json=body).status_code == 400
    assert client.post(endpoint + "/code", headers={**CODING_HEADERS, "Origin": "https://foreign.invalid"},
                       json=body).status_code == 403
    assert client.post(endpoint + "/decision", headers=HEADERS, json={**body, "approved": True}).is_success
    assert client.post(endpoint + "/run", headers=HEADERS, json=body).status_code == 409
    other = "/inbox/sessions/" + str(uuid4()) + "/tasks/" + endpoint.split("/")[-1]
    assert client.post(other + "/code", headers=CODING_HEADERS, json=body).status_code == 404
    with inbox.SessionLocal() as db:
        goal = db.get(inbox.InboxSession, endpoint.split("/")[3])
        goal.project_id = "foreign"
        db.commit()
    assert client.post(endpoint + "/code", headers=CODING_HEADERS, json=body).status_code == 409
    assert not model_wire["requests"]


@pytest.mark.parametrize("operation", ["cancel", "recover"])
def test_coding_interrupt_never_replays(offline_coding, model_wire, operation):
    client, endpoint, body = snake_task(offline_coding)
    model_wire["mode"] = "wait"
    with ThreadPoolExecutor(max_workers=1) as executor:
        running = executor.submit(client.post, endpoint + "/code", headers=CODING_HEADERS, json=body)
        assert model_wire["entered"].wait(5)
        assert client.post(endpoint + "/code", headers=CODING_HEADERS, json=body).json()["state"] == "checking"
        assert client.post(endpoint + "/recover", headers=HEADERS, json=body).status_code == 409
        if operation == "recover":
            with inbox.SessionLocal() as db:
                db.get(inbox.SandboxJob, endpoint.split("/")[-1]).recover_after = inbox.now()
                db.commit()
        done = client.post(endpoint + "/" + operation, headers=HEADERS, json=body).json()
        model_wire["release"].set()
        assert running.result(7).json() == done
    assert done["receipt"]["status"] == "blocked" and model_wire["used"] == ["plan"]
    url = endpoint.rsplit("/", 1)[0]
    assert TestClient(app).get(url, headers=HEADERS).json()[0] == done


def assert_snake_receipt(repo, record, model_wire):
    receipt = record["receipt"]
    assert receipt["status"] == "passed", receipt
    patch = receipt["review"]
    if model_wire["mode"] == "syntax":
        assert receipt["checks"] == [
            {"name": "Python syntax attempt 1", "exit_code": 86},
            {"name": "Pinned pytest attempt 2", "exit_code": 0},
        ]
        assert receipt["syntax_errors"] == [{**model_wire["syntax_feedback"], "attempt": 1}]
        assert "unfinished" not in str(receipt)
    else:
        assert [row["exit_code"] for row in receipt["checks"]] == [1, 0]
        assert not receipt.get("syntax_errors")
    assert patch["applied"] is False and patch["isolation_config_verified"]
    assert patch["tools"] == model_wire["used"]
    assert patch["tools"].count("run_tests") == 2
    assert "+            self.score += 1" in patch["patch"]
    assert patch["patch_sha256"] == inbox.coding.review._sha(patch["patch"].encode())
    assert patch["baseline_sha256"] == receipt["sandbox"]["archive_sha256"]
    assert KEY not in str(record)
    assert not (repo / "snake.py").exists()
    assert subprocess.check_output(["git", "status", "--porcelain"], cwd=repo) == b""
    base = inbox.coding.sandbox.docker_base()
    assert subprocess.run([*base, "container", "inspect", patch["container_id"]],
                          capture_output=True, timeout=5).returncode != 0
    print(f"Scripted Snake repaired in Docker (mode={model_wire['mode'] or 'pytest'}), "
          f"checks={receipt['checks']}, patch={patch['patch_sha256']}")


@pytest.mark.skipif(os.getenv("FORGE_REAL_DOCKER_TESTS") != "1", reason="requires explicit Docker")
@pytest.mark.parametrize("mode", ["pytest", "syntax"])
def test_real_docker_inbox_snake(setup_inbox, model_wire, mode):
    model_wire["mode"] = mode
    repo = setup_inbox[2]
    client, endpoint, body = snake_task(repo)
    checked = client.post(endpoint + "/preflight", headers=CODING_HEADERS, json=body)
    assert checked.is_success and not model_wire["generated"], checked.text
    response = client.post(endpoint + "/code", headers=CODING_HEADERS, json=body)
    assert response.is_success, response.text
    assert model_wire["counted"][:2] == [model_wire["generated"][0]] * 2
    assert_snake_receipt(repo, response.json(), model_wire)
    assert client.post(endpoint + "/code", headers=CODING_HEADERS, json=body).json() == response.json()



@pytest.mark.parametrize(("exit_code", "output"), [
    (2, b"FORGE_PINNED_PYTEST_EXIT=2\n"),
    (2, b"FORGE_CODING_SYNTAX_ERROR=4:8\n"),
    (5, b"FORGE_PINNED_PYTEST_EXIT=5\n"),
    (124, b""),
    (86, b"FORGE_CODING_SYNTAX_ERROR=5000:88\n"),
    (86, b"FORGE_CODING_SYNTAX_ERROR=2:7\nuntrusted output\n"),
])
def test_unconfirmed_failure_never_gets_syntax_repair(offline_coding, model_wire, monkeypatch, exit_code, output):
    client, endpoint, body = snake_task(offline_coding)
    monkeypatch.setattr(inbox.coding.review, "run_review_tests", lambda *_: (exit_code, output, "a" * 64))
    response = client.post(endpoint + "/code", headers=CODING_HEADERS, json=body)
    receipt = response.json()["receipt"]
    assert receipt["status"] == "blocked"
    assert not receipt.get("review") and not receipt.get("syntax_errors")
    assert "untrusted output" not in response.text
    assert model_wire["used"] == ["plan", "list_files", "grep", "read_file", "write_file", "run_tests"]


@pytest.mark.skipif(os.getenv("FORGE_REAL_DOCKER_TESTS") != "1", reason="requires explicit Docker")
def test_real_docker_inbox_collection_error_is_not_syntax_repair(setup_inbox, model_wire, monkeypatch):
    repo = setup_inbox[2]
    run = inbox.coding.review.run_review_tests
    observed = []

    def observe(*args):
        code, output, identity = run(*args)
        observed.append((code, output))
        return code, output, identity

    monkeypatch.setattr(inbox.coding.review, "run_review_tests", observe)
    client, endpoint, body = snake_task(repo, collection_error=True)
    response = client.post(endpoint + "/code", headers=CODING_HEADERS, json=body)
    receipt = response.json()["receipt"]
    assert receipt["status"] == "blocked", receipt
    assert not receipt.get("review") and not receipt.get("syntax_errors")
    assert "fixture collection failure must stay private" not in response.text
    assert model_wire["used"] == ["plan", "list_files", "grep", "read_file", "write_file", "run_tests"]
    assert observed == [(2, b"FORGE_PINNED_PYTEST_EXIT=2\n")]
    print("Real isolated pytest exit 2 blocked without syntax repair or raw output")


@pytest.mark.skipif(os.getenv("FORGE_CODING_BROWSER") != "1", reason="requires npm ci and Chrome")
def test_coding_browser(setup_inbox, monkeypatch, model_wire):
    """Actual browser, Vite, FastAPI, SQLite and local model HTTP transport."""
    import socket
    from threading import Thread

    import uvicorn

    from forge_pge.control_plane import api

    _, engine, repo = setup_inbox
    snake_checkout(repo)
    api.ApprovalRecord.__table__.create(engine, checkfirst=True)
    monkeypatch.setattr(api, "SessionLocal", inbox.SessionLocal)
    monkeypatch.setattr(api, "list_project_snapshots", lambda: [
        dict(id="fixture", name="Snake exercise", repo_path=str(repo))])
    monkeypatch.setattr(api, "list_runtime_snapshots", lambda: [])
    monkeypatch.setattr(api, "get_config_snapshot", lambda: {})
    monkeypatch.setattr(api, "get_system_snapshot", lambda: dict(
        control_plane=dict(pid=44, status="running"), gateway=dict(pid=None, status="stopped"), active_pge_runs=0))
    docker = os.getenv("FORGE_REAL_DOCKER_TESTS") == "1"
    if docker:
        model_wire["mode"] = "syntax"
    if not docker:
        monkeypatch.setattr(inbox.coding, "_check_daemon", lambda *_a, **_kw: None)
        monkeypatch.setattr(inbox.coding.sandbox, "local_image", lambda *_a, **_kw: "sha256:" + "c" * 64)
        monkeypatch.setattr(inbox.coding.sandbox, "docker_base", lambda: None)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="error"))
        worker = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        worker.start()
        try:
            subprocess.run(["node", "tests/coding.mjs"], cwd=Path(__file__).parents[1] / "web",
                           env={**os.environ, "FORGE_CONTROL_URL": url, "SNAKE_GOAL": GOAL,
                                "FORGE_EXPECT_SYNTAX_REPAIR": str(int(docker))},
                           check=True, timeout=90)
        finally:
            server.should_exit = True
            worker.join(5)
    with inbox.SessionLocal() as db:
        row = db.query(inbox.InboxTask).one()
        assert row.state == "complete" and KEY not in str(row.receipt)
        if docker:
            assert_snake_receipt(repo, {"receipt": row.receipt}, model_wire)
        else:
            assert row.receipt["status"] == "blocked" and model_wire["used"][-1] == "run_tests"


def activity(client, url, query=""):
    result = client.get(url.removesuffix("/tasks") + "/events" + query, headers=HEADERS)
    assert result.is_success, result.text
    return result.json()


def test_activity_is_transactional_scoped_and_paginated(setup_inbox, monkeypatch):
    client, engine, _ = setup_inbox
    url, task = create_task(client)
    action = url + "/" + task["id"]
    payload = {"digest": task["digest"]}
    path = url.removesuffix("/tasks") + "/events"
    assert client.get(path).status_code == 401
    assert client.get(f"/inbox/sessions/{uuid4()}/events", headers=HEADERS).status_code == 404
    assert client.get(path + "?limit=101", headers=HEADERS).status_code == 422
    assert client.get(path + "?before=0", headers=HEADERS).status_code == 422
    assert client.post(action + "/decision", headers=HEADERS, json={**payload, "approved": True}).is_success
    assert client.post(action + "/decision", headers=HEADERS, json={**payload, "approved": True}).is_success
    assert client.post(action + "/run", headers=HEADERS, json=payload).is_success
    assert client.post(action + "/run", headers=HEADERS, json=payload).is_success
    page = activity(client, url, "?limit=2")
    assert page["schema_version"] == 1 and page["older_before"] == 2
    assert [(e["sequence"], e["kind"], e["receipt_status"]) for e in page["events"]] == [
        (3, "completed", "passed"), (2, "approved", None),
    ]
    old = activity(client, url, "?before=2")
    assert old["older_before"] is None and [e["kind"] for e in old["events"]] == ["requested"]
    for e in page["events"] + old["events"]:
        assert e["task_id"] == task["id"] and e["scope_digest"] == task["digest"]
        assert set(e) == {"sequence", "task_id", "kind", "occurred_at", "scope_digest", "receipt_status"}
    other_url, _ = create_task(client)
    assert len(activity(client, other_url)["events"]) == 1
    engine.dispose()
    reopened = create_engine(str(engine.url))
    monkeypatch.setattr(inbox, "SessionLocal", sessionmaker(bind=reopened, expire_on_commit=False))
    assert activity(TestClient(app), url)["events"] == page["events"] + old["events"]
    reopened.dispose()


def test_failed_event_write_rolls_back_decision(setup_inbox, monkeypatch):
    client, _, _ = setup_inbox
    url, task = create_task(client)
    action = url + "/" + task["id"]
    payload = {"digest": task["digest"], "approved": True}
    original = inbox.append_inbox_event

    def fail(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("synthetic event failure")

    monkeypatch.setattr(inbox, "append_inbox_event", fail)
    with pytest.raises(RuntimeError, match="synthetic event failure"):
        client.post(action + "/decision", headers=HEADERS, json=payload)
    assert client.get(url, headers=HEADERS).json()[0]["state"] == "pending"
    assert [e["kind"] for e in activity(client, url)["events"]] == ["requested"]
    monkeypatch.setattr(inbox, "append_inbox_event", original)
    assert client.post(action + "/decision", headers=HEADERS, json=payload).is_success
    assert [e["kind"] for e in activity(client, url)["events"]] == ["approved", "requested"]


def test_activity_sequence_serializes_concurrent_tasks_in_one_session(setup_inbox):
    client, _, _ = setup_inbox
    url, task = create_task(client)
    # Two concurrent task creations must each have a distinct sequence.
    other = [{"id": str(uuid4())} for _ in range(2)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(client.post, url, headers=HEADERS, json=body) for body in other]
        assert [f.result(10).status_code for f in results] == [201, 201]
    events = activity(client, url)["events"]
    assert [e["sequence"] for e in events] == [3, 2, 1]
    assert {e["task_id"] for e in events} == {task["id"], *(i["id"] for i in other)}


def test_legacy_tasks_have_no_fabricated_events(setup_inbox):
    client, _, _ = setup_inbox
    url, task = create_task(client)
    with inbox.SessionLocal() as db:
        # Reproduce a task saved before the additive journal existed.
        db.query(inbox.InboxEvent).filter_by(task_id=task["id"]).delete()
        db.commit()
    assert activity(client, url)["events"] == []
    action = url + "/" + task["id"]
    assert client.post(action + "/decision", headers=HEADERS,
                       json={"digest": task["digest"], "approved": False}).is_success
    assert [e["kind"] for e in activity(client, url)["events"]] == ["denied"]


def test_sandbox_journal_claim_and_completion_are_atomic(setup_inbox, monkeypatch):
    client, _, repo = setup_inbox
    url, task = pinned_task(client, monkeypatch, repo)
    action = url + "/" + task["id"]
    payload = {"digest": task["digest"]}
    assert client.post(action + "/decision", headers=HEADERS, json={**payload, "approved": True}).is_success

    def runner(*_args):
        assert [e["kind"] for e in activity(client, url)["events"]] == [
            "claim_committed", "approved", "requested",
        ]
        return {"status": "passed", "reason": None, "commit": task["sandbox"]["commit"], "checks": []}

    monkeypatch.setattr(inbox, "run_pinned", runner)
    first = client.post(action + "/run", headers=HEADERS, json=payload)
    assert first.is_success and first.json()["receipt"]["status"] == "passed"
    assert client.post(action + "/run", headers=HEADERS, json=payload).json() == first.json()
    assert [e["kind"] for e in activity(client, url)["events"]] == [
        "completed", "claim_committed", "approved", "requested",
    ]
