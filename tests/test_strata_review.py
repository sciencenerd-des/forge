"""Synthetic wire contract for Strata, using the documented same-chat count dialect."""
from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from uuid import uuid4

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from test_inbox import HEADERS
from test_inbox import setup_inbox as setup_inbox

from forge_pge.control_plane import api, inbox, pinned_sandbox

MODEL = "fixture-qwen4-35b-a3b"
KEY = "ephemeral-strata-fixture-only"
TARGET = "src/accounting_demo.py"
GOAL = "Correct the remaining allowance in the synthetic accounting example."
SOURCE = """# Synthetic fixture. Import or execution would create a marker.
from pathlib import Path
Path("unexpected-execution").touch()
def remaining(requested, used):
    return requested
"""
OTHER = "unrelated fixture file that must not reach the model"
STRATA_HEADERS = {**HEADERS, "X-Forge-Strata": KEY}


@pytest.fixture
def review_project(setup_inbox, monkeypatch):
    _, engine, repo = setup_inbox
    target = repo / TARGET
    target.parent.mkdir()
    target.write_text(SOURCE)
    (repo / "private-fixture.txt").write_text(OTHER)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                    "commit", "-m", "static review fixture"], cwd=repo, check=True, capture_output=True)
    target.write_text("dirty local work must not be read\n")
    monkeypatch.setattr(pinned_sandbox, "docker_base", lambda: pytest.fail("static review touched Docker"))
    return engine, repo


@pytest.fixture
def wire():
    state = {"mode": "", "counts": [], "completions": [], "paths": [],
             "entered": Event(), "release": Event(), "port": 0, "pause_seconds": 8}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, status, value, **headers):
            body = json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            for name, val in headers.items():
                self.send_header(name, val)
            try:
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def authenticated(self):
            if self.headers.get("Authorization") == "Bearer " + KEY:
                return True
            self.reply(401, {"error": {"type": "authentication_error"}})
            return False

        def do_GET(self):
            state["paths"].append(self.path)
            mode = state["mode"]
            if mode == "redirect":
                self.reply(302, {}, Location=f"http://127.0.0.1:{state['port']}/unexpected")
                return
            assert self.path == "/v1/models"
            if mode != "keyless" and not self.authenticated():
                return
            metadata = {"id": "other" if mode == "wrong-model" else MODEL, "owned_by": "strata",
                        "created": 12345 + int(mode == "switch" and bool(state["counts"])),
                        "status": {"value": "unloaded" if mode == "off" else "loaded"},
                        "max_model_len": 262144, "context_length": 262144, "max_context_length": 262144}
            if mode == "alias":
                metadata["alias_of"] = "canonical-fixture"
            self.reply(200, {"object": "list", "data": [metadata]})

        def do_POST(self):
            state["paths"].append(self.path)
            if not self.authenticated():
                return
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            assert KEY.encode() not in raw and OTHER.encode() not in raw and b"dirty local work" not in raw
            req = json.loads(raw)
            mode = state["mode"]
            assert req["model"] == MODEL and req["tool_choice"] == "none" and req["strata_mcp"] is False
            assert req["chat_template_kwargs"] == {"enable_thinking": False, "preserve_thinking": False}
            assert req["max_tokens"] == 4096 and req["stream"] is False and "tools" not in req
            count = 8193 if mode == "budget" else 256
            if self.path == "/tokenize":
                state["counts"].append(req)
                if mode == "redirect-count":
                    self.reply(302, {}, Location=f"http://127.0.0.1:{state['port']}/unexpected")
                elif mode == "count-missing":
                    self.reply(404, {})
                else:
                    self.reply(200, {"count": count, "tokens": [7] * (1 if mode == "bad-count" else count),
                                     "max_model_len": 8192 if mode == "bad-context" else 262144})
                return
            assert self.path == "/v1/chat/completions"
            assert req == state["counts"][-1]
            state["completions"].append(req)
            state["entered"].set()
            if mode == "pause":
                state["release"].wait(state["pause_seconds"])
            user = json.loads(req["messages"][-1]["content"])
            assert user["target"] == TARGET and user["goal"] == GOAL
            assert user["read_file_result"] == SOURCE
            value = {"name": "edit_file", "arguments": {"path": "../outside.py" if mode == "escape" else TARGET,
                     "old_string": "not present" if mode == "bad-match" else "return requested",
                     "new_string": "return (" if mode == "syntax" else "return requested - used"}}
            if mode == "unexpected-read":
                value = {"name": "read_file", "arguments": {"path": TARGET}}
            message = {"role": "assistant", "content": "not an edit" if mode == "bad-json" else json.dumps(value)}
            if mode == "remote-tool":
                message["tool_calls"] = [{"type": "function", "function": {"name": "shell"}}]
            usage = {"prompt_tokens": count + int(mode == "usage-drift"), "completion_tokens": 50}
            if mode == "reported-total":
                usage["total_tokens"] = count + 50
            elif mode in ("bad-total-null", "bad-total-bool", "bad-total-string", "bad-total-mismatch", "bad-total-negative"):
                usage["total_tokens"] = {"bad-total-null": None, "bad-total-bool": True,
                                         "bad-total-string": "306", "bad-total-mismatch": count + 51,
                                         "bad-total-negative": -1}[mode]
            self.reply(200, {"model": "other" if mode == "response-model" else MODEL,
                             "choices": [{"message": message, "finish_reason": "stop"}], "usage": usage})

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        state["port"] = server.server_port
        state["url"] = f"http://127.0.0.1:{server.server_port}"
        thread = Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            yield state
        finally:
            state["release"].set()
            server.shutdown()
            thread.join(2)


def _task(wire, *, approve=True):
    client = TestClient(api.app, base_url="http://127.0.0.1", client=("127.0.0.1", 4200))
    session = str(uuid4())
    response = client.post("/inbox/sessions", headers=HEADERS,
                           json={"id": session, "title": GOAL, "project_id": "fixture"})
    assert response.is_success, response.text
    path = f"/inbox/sessions/{session}/tasks"
    options = {"id": str(uuid4()), "action": inbox.strata.ACTION, "target": TARGET, "model": MODEL,
               "endpoint": wire["url"]}
    for bad in ("http://localhost:8080", "http://127.0.0.1:8080/other",
                "http://127.0.0.1:8080@escape.invalid/v1", "http://2130706433:8080", "http://127.0.0.1:65536"):
        assert client.post(path, headers=HEADERS, json={**options, "endpoint": bad}).status_code == 422
    assert client.post(path, headers=HEADERS, json={**options, "action": "unknown.provider"}).status_code == 422
    result = client.post(path, headers=HEADERS, json=options)
    assert result.is_success, result.text
    row = result.json()
    assert row["sandbox"]["image_id"] is None and row["sandbox"]["coding"]["endpoint"] == wire["url"] + "/v1"
    assert client.post(path, headers=HEADERS, json={**options, "endpoint": wire["url"] + "/v1"}).json() == row
    assert client.post(path, headers=HEADERS, json={**options, "endpoint": "http://127.0.0.1:8099"}).status_code == 409
    endpoint = path + "/" + row["id"]
    body = {"digest": row["digest"]}
    if approve:
        assert client.post(endpoint + "/decision", headers=HEADERS, json={**body, "approved": True}).is_success
    return client, endpoint, body


def _receipt(receipt):
    assert receipt["status"] == "review_ready", receipt
    assert receipt["checks"] == [] and receipt["sandbox"]["image_id"] is None
    review = receipt["review"]
    assert review["execution"] == "not_run" and review["syntax"] == "compiled"
    assert review["applied"] is False and "container_id" not in review
    assert "+    return requested - used" in review["patch"]
    assert KEY not in str(receipt)


def test_strata_static_review_exact_count_and_durable_patch(review_project, wire):
    client, route, body = _task(wire, approve=False)
    assert client.post(route + "/preflight", headers=STRATA_HEADERS, json=body).status_code == 409
    assert not wire["paths"]
    assert client.post(route + "/decision", headers=HEADERS, json={**body, "approved": True}).is_success
    for name, headers in [
        ("unauthorized", {"X-Forge-Strata": KEY}),
        ("wrong provider", {**HEADERS, "X-Forge-Unsloth": KEY}),
        ("mixed keys", {**STRATA_HEADERS, "X-Forge-Unsloth": KEY}),
        ("foreign origin", {**STRATA_HEADERS, "Origin": "https://foreign.invalid"}),
    ]:
        assert client.post(route + "/preflight", headers=headers, json=body).status_code >= 400, name
    assert not wire["paths"]
    assert client.post(route + "/run", headers=HEADERS, json=body).status_code == 409
    ready = client.post(route + "/preflight", headers=STRATA_HEADERS, json=body)
    assert ready.json() == {**body, "input_tokens": 256, "output_reserve": 4096,
                            "model_context": 262144, "request_limit": 12288}
    assert ready.headers["cache-control"] == "no-store" and not wire["completions"]
    assert json.loads(wire["counts"][0]["messages"][-1]["content"])["read_file_result"] == SOURCE
    done = client.post(route + "/code", headers=STRATA_HEADERS, json=body)
    assert done.is_success, done.text
    _receipt(done.json()["receipt"])
    assert done.json()["receipt"]["review"]["token_usage"] == {
        "turns": [{"prompt_tokens": 256, "completion_tokens": 50, "total_tokens": 306, "total_source": "derived"}],
        "total_tokens": 306,
    }
    assert len(wire["completions"]) == 1
    assert wire["counts"] == [wire["completions"][0], *wire["completions"]]
    assert done.json()["receipt"]["review"]["tools"] == ["host_pinned_read", "edit_file"]
    assert client.post(route + "/code", headers=STRATA_HEADERS, json=body).json() == done.json()
    restored = TestClient(api.app).get(route.rsplit("/", 1)[0], headers=HEADERS).json()
    assert restored == [done.json()]
    repo = review_project[1]
    assert (repo / TARGET).read_text() == "dirty local work must not be read\n"
    assert not (repo / "unexpected-execution").exists()


@pytest.mark.parametrize(("mode", "sources", "total"), [
    ("reported-total", ["reported"], 306),
    ("", ["derived"], 306),
    ("bad-total-null", ["unavailable"], None),
    ("bad-total-bool", ["unavailable"], None),
    ("bad-total-string", ["unavailable"], None),
    ("bad-total-mismatch", ["unavailable"], None),
    ("bad-total-negative", ["unavailable"], None),
])
def test_strata_receipt_usage_provenance_and_persistence(review_project, wire, mode, sources, total):
    client, route, body = _task(wire)
    wire["mode"] = mode
    result = client.post(route + "/code", headers=STRATA_HEADERS, json=body)
    assert result.is_success, result.text
    receipt = result.json()["receipt"]
    _receipt(receipt)
    usage = receipt["review"]["token_usage"]
    assert usage == {"turns": [
        {"prompt_tokens": 256, "completion_tokens": 50,
         "total_tokens": 306 if source != "unavailable" else None, "total_source": source}
        for source in sources
    ], "total_tokens": total}
    assert client.get(route.rsplit("/", 1)[0], headers=HEADERS).json() == [result.json()]
    assert client.post(route + "/code", headers=STRATA_HEADERS, json=body).json() == result.json()
    assert len(wire["completions"]) == 1


@pytest.mark.parametrize(("mode", "needle"), [
    ("keyless", "Enable Strata API authentication"), ("redirect", "HTTP 302"),
    ("redirect-count", "HTTP 302"), ("off", "as loaded"),
    ("wrong-model", "canonical Strata model"), ("alias", "canonical Strata model"),
    ("count-missing", "HTTP 404"), ("bad-count", "exact strata token count"),
    ("bad-context", "effective context"), ("switch", "instance or context changed"),
    ("budget", "exceed the request limit"), ("wrong-key", "rejected the local key"),
])
def test_strata_preflight_failure_leaves_approval_unspent(review_project, wire, mode, needle):
    client, route, body = _task(wire)
    headers = {**STRATA_HEADERS, "X-Forge-Strata": "wrong-fixture"} if mode == "wrong-key" else STRATA_HEADERS
    wire["mode"] = mode
    result = client.post(route + "/code", headers=headers, json=body)
    assert result.status_code in (409, 424) and needle.lower() in result.text.lower(), result.text
    assert KEY not in result.text and not wire["completions"] and "/unexpected" not in wire["paths"]
    task = client.get(route.rsplit("/", 1)[0], headers=HEADERS).json()[0]
    assert task["state"] == "approved" and task["receipt"] is None and task["claimed_at"] is None


def test_strata_launch_rechecks_saved_approval_and_readiness(review_project, wire):
    client, route, body = _task(wire)
    assert client.post(route + "/preflight", headers=STRATA_HEADERS, json=body).is_success
    wire["mode"] = "off"
    assert client.post(route + "/code", headers=STRATA_HEADERS, json=body).status_code == 424
    assert not wire["completions"]
    assert client.post(route + "/revoke", headers=HEADERS, json=body).is_success
    calls = wire["paths"].copy()
    wire["mode"] = ""
    assert client.post(route + "/code", headers=STRATA_HEADERS, json=body).status_code == 409
    assert wire["paths"] == calls


@pytest.mark.parametrize("mode", ["usage-drift", "response-model", "remote-tool", "escape", "syntax", "bad-json", "bad-match", "unexpected-read"])
def test_strata_rejects_unverified_generation(review_project, wire, mode):
    client, route, body = _task(wire)
    wire["mode"] = mode
    reply = client.post(route + "/code", headers=STRATA_HEADERS, json=body).json()
    assert reply["receipt"]["status"] == "blocked" and not reply["receipt"].get("review")
    assert reply["receipt"]["checks"] == [] and KEY not in str(reply)
    assert len(wire["completions"]) == 1
    if mode in ("bad-json", "unexpected-read", "escape"):
        assert "not one permitted exact edit" in reply["receipt"]["reason"]
    if mode == "bad-match":
        assert "failed exact match" in reply["receipt"]["reason"]


def test_strata_watchdog_uses_provider_timeout_not_coding_default(monkeypatch):
    # The local Strata timeout must not inherit the independent Docker
    # coding request budget. This is an offline deterministic regression.
    monkeypatch.setitem(inbox.coding.LIMITS, "http_seconds", 1)
    stopped = Event()

    class Socket:
        def shutdown(self, _how):
            stopped.set()

    class Connection:
        sock = Socket()

        def connect(self):
            pass

    provider = inbox.strata.StrataProvider(MODEL, KEY, 3)
    with provider._guard(Connection()):
        assert not stopped.wait(1.3), "The unrelated one-second coding limit interrupted Strata."
    assert not stopped.is_set()


def test_strata_watchdog_reports_its_own_deadline(monkeypatch):
    monkeypatch.setitem(inbox.coding.LIMITS, "http_seconds", 3)
    stopped = Event()

    class Socket:
        def shutdown(self, _how):
            stopped.set()

    class Connection:
        sock = Socket()

        def connect(self):
            pass

    provider = inbox.strata.StrataProvider(MODEL, KEY, 1)
    with pytest.raises(inbox.strata.local.LocalProviderTimeout, match="timed out"):
        with provider._guard(Connection()):
            assert stopped.wait(2), "Provider watchdog did not close the timed-out request."


def test_strata_generation_timeout_is_actionable_and_does_not_repeat(review_project, wire, monkeypatch):
    client, route, body = _task(wire)
    calls = []

    def timeout(provider, request, count, identity):
        calls.append((provider.timeout, count))
        raise inbox.strata.local.LocalProviderTimeout("synthetic private response must not be shown")

    monkeypatch.setattr(inbox.strata.StrataProvider, "complete_checked", timeout)
    result = client.post(route + "/code", headers=STRATA_HEADERS, json=body).json()
    assert result["receipt"]["status"] == "blocked"
    assert "generation timed out" in result["receipt"]["reason"]
    assert "synthetic private response" not in str(result)
    assert calls == [(240, 256)]
    assert client.post(route + "/code", headers=STRATA_HEADERS, json=body).json() == result
    assert calls == [(240, 256)]


def test_strata_review_cancel_prevents_patch_publication(review_project, wire):
    client, route, body = _task(wire)
    wire["mode"] = "pause"
    with ThreadPoolExecutor(max_workers=1) as pool:
        run = pool.submit(client.post, route + "/code", headers=STRATA_HEADERS, json=body)
        assert wire["entered"].wait(5)
        stopped = client.post(route + "/cancel", headers=HEADERS, json=body)
        assert stopped.json()["receipt"]["status"] == "blocked"
        wire["release"].set()
        assert run.result(6).json() == stopped.json()
    assert len(wire["completions"]) == 1


def _until(predicate, timeout=20):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        result = predicate()
        if result:
            return result
        time.sleep(0.05)
    pytest.fail("Timed out waiting for the disposable sidecar")


@pytest.fixture
def restart_workspace(tmp_path):
    repo = tmp_path / "synthetic"
    repo.mkdir()
    target = repo / TARGET
    target.parent.mkdir()
    target.write_text(SOURCE)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                    "commit", "-qm", "restart fixture"], cwd=repo, check=True)
    target.write_text("dirty local work must not be read\n")
    state = tmp_path / "state"
    state.mkdir()
    config = tmp_path / "runtime.json"
    config.write_text(json.dumps({"python": sys.executable, "projects": [
        {"id": "fixture", "name": "Synthetic restart", "checkout": str(repo)},
    ]}))
    return state, config, repo


@contextmanager
def _sidecar(workspace):
    state, config, _ = workspace
    # A different readiness file and bearer for each actual process.
    # The SQLite database remains the same; no user data is involved.
    token = uuid4().hex + uuid4().hex
    marker = state.parent / (token[:12] + ".ready.json")
    env = {**os.environ, "FORGE_HOME": str(state), "FORGE_CONTROL_TOKEN": token,
           "FORGE_DESKTOP_CONFIG": str(config), "FORGE_DESKTOP_READY": str(marker)}
    proc = subprocess.Popen([sys.executable, "-I", "-B", "-m", "forge_pge.control_plane.desktop"],
                            env=env, cwd=state, stdin=subprocess.PIPE)
    try:
        def read_ready():
            assert proc.poll() is None, "Disposable sidecar exited before readiness"
            return json.loads(marker.read_text()) if marker.is_file() else None
        ready = _until(read_ready)
        assert ready["pid"] == proc.pid
        headers = {"Authorization": "Bearer " + token}
        with httpx.Client(base_url=f"http://127.0.0.1:{ready['port']}", headers=headers,
                          trust_env=False, timeout=5) as client:
            assert client.get("/inbox/sessions").status_code == 200
            yield proc, client, ready["port"], headers
    finally:
        if proc.poll() is None:
            proc.stdin.close()
            try:
                assert proc.wait(timeout=8) == 0
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
                raise
        elif proc.stdin and not proc.stdin.closed:
            proc.stdin.close()
        marker.unlink(missing_ok=True)


def _new_restart_task(client, wire):
    session, task = str(uuid4()), str(uuid4())
    sessions = client.post("/inbox/sessions", json={
        "id": session, "project_id": "fixture", "title": GOAL,
    })
    assert sessions.status_code == 201, sessions.text
    route = f"/inbox/sessions/{session}/tasks"
    created = client.post(route, json={"id": task, "action": inbox.strata.ACTION,
                                      "target": TARGET, "model": MODEL, "endpoint": wire["url"]})
    assert created.status_code == 201, created.text
    body = {"digest": created.json()["digest"]}
    endpoint = route + "/" + task
    assert client.post(endpoint + "/decision", json={**body, "approved": True}).is_success
    return route, endpoint, body, task


def _unread_request(port, headers, endpoint, body):
    # A real HTTP client that never consumes the launch response. Its
    # lifetime is independent of the provider's held loopback response.
    raw = json.dumps(body).encode()
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    request = (f"POST {endpoint}/code HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
               f"Authorization: {headers['Authorization']}\r\nX-Forge-Strata: {KEY}\r\n"
               f"Content-Type: application/json\r\nContent-Length: {len(raw)}\r\n"
               "Connection: close\r\n\r\n").encode()
    try:
        sock.sendall(request + raw)
    except BaseException:
        sock.close()
        raise
    return sock


def test_strata_sidecar_crash_during_generation_never_replays(restart_workspace, wire):
    wire.update(mode="pause", pause_seconds=30)
    state, _, repo = restart_workspace
    with _sidecar(restart_workspace) as (proc, client, port, headers):
        route, endpoint, body, task = _new_restart_task(client, wire)
        with _unread_request(port, headers, endpoint, body):
            assert wire["entered"].wait(10), "Fixture never received the generation request"
            claimed = client.get(route).json()[0]
            assert claimed["id"] == task and claimed["state"] == "checking"
            assert claimed["receipt"] is None and claimed["claimed_at"] and claimed["recover_after"]
            assert not claimed["recoverable"]
            # Stop only this disposable process, after the committed claim and
            # before releasing the synthetic provider. No real model is touched.
            proc.kill()
            proc.wait(timeout=5)
    wire["release"].set()
    assert len(wire["completions"]) == 1

    with _sidecar(restart_workspace) as (new, client, _, _):
        assert new.pid != proc.pid
        assert client.get(route).json() == [claimed]
        calls = wire["paths"].copy()
        replay = client.post(endpoint + "/code", headers={"X-Forge-Strata": KEY}, json=body)
        assert replay.is_success and replay.json() == claimed
        assert client.post(endpoint + "/recover", json=body).status_code == 409
        # Expire the exact claim in the disposable database, avoiding a
        # 330-second sleep or shortening any production timeout.
        with closing(sqlite3.connect(state / "control.db")) as db, db:
            changed = db.execute(
                "UPDATE inbox_sandbox_jobs SET recover_after=? WHERE task_id=? AND recover_after=?",
                ("2000-01-01T00:00:00.000000+00:00", task, claimed["recover_after"]),
            )
            assert changed.rowcount == 1
        assert client.get(route).json()[0]["recoverable"]
        resolved = client.post(endpoint + "/recover", json=body)
        assert resolved.is_success, resolved.text
        row = resolved.json()
        assert row["id"] == task and row["state"] == "complete"
        receipt = row["receipt"]
        assert receipt["status"] == "blocked" and "outcome unknown" in receipt["reason"]
        assert receipt["checks"] == [] and not receipt.get("review")
        assert receipt["cleanup"] == "not_attempted"
        assert client.post(endpoint + "/code", headers={"X-Forge-Strata": KEY}, json=body).json() == row
        assert client.post(endpoint + "/recover", json=body).json() == row
        assert wire["paths"] == calls
    assert len(wire["completions"]) == 1
    assert (repo / TARGET).read_text() == "dirty local work must not be read\n"
    assert not (repo / "unexpected-execution").exists()


def test_strata_sidecar_lost_response_preserves_exact_committed_receipt(restart_workspace, wire):
    wire.update(mode="pause", pause_seconds=30)
    _, _, repo = restart_workspace
    with _sidecar(restart_workspace) as (proc, client, port, headers):
        route, endpoint, body, task = _new_restart_task(client, wire)
        with _unread_request(port, headers, endpoint, body):
            assert wire["entered"].wait(10)
            wire["release"].set()
            def completed():
                row = client.get(route).json()[0]
                return row if row["state"] == "complete" else None
            saved = _until(completed)
            assert saved["id"] == task
            _receipt(saved["receipt"])
            # The launch client has not read its response. The
            # independent read proves the receipt transaction has committed.
            proc.kill()
            proc.wait(timeout=5)
    with _sidecar(restart_workspace) as (new, client, _, _):
        assert new.pid != proc.pid
        assert client.get(route).json() == [saved]
        calls = wire["paths"].copy()
        assert client.post(endpoint + "/code", headers={"X-Forge-Strata": KEY}, json=body).json() == saved
        assert client.post(endpoint + "/recover", json=body).json() == saved
        assert wire["paths"] == calls
    assert len(wire["completions"]) == 1
    assert (repo / TARGET).read_text() == "dirty local work must not be read\n"
    assert not (repo / "unexpected-execution").exists()


@pytest.mark.skipif(os.getenv("FORGE_STRATA_BROWSER") != "1", reason="requires npm ci and Chrome")
def test_strata_browser(review_project, wire, monkeypatch):
    engine, repo = review_project
    api.ApprovalRecord.__table__.create(engine, checkfirst=True)
    monkeypatch.setattr(api, "SessionLocal", inbox.SessionLocal)
    monkeypatch.setattr(api, "list_project_snapshots", lambda: [
        dict(id="fixture", name="Static review exercise", repo_path=str(repo))])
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
            subprocess.run(["node", "tests/strata-review.mjs"], cwd=Path(__file__).parents[1] / "web",
                           env={**os.environ, "FORGE_CONTROL_URL": f"http://127.0.0.1:{listener.getsockname()[1]}",
                                "STRATA_FIXTURE_URL": wire["url"]}, check=True, timeout=90)
        finally:
            server.should_exit = True
            worker.join(5)
    with inbox.SessionLocal() as db:
        task = db.query(inbox.InboxTask).one()
        assert task.state == "complete"
        _receipt(task.receipt)
    assert len(wire["completions"]) == 1
