"""Synthetic wire contract for Strata, using the documented same-chat count dialect."""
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
            if state["completions"] and mode == "identity-stall":
                state["release"].wait(6)
                return
            metadata = {"id": "other" if mode == "wrong-model" else MODEL, "owned_by": "strata",
                        "created": 12345 + int(mode == "switch" and bool(state["counts"])),
                        "status": {"value": "unloaded" if mode == "off" else "loaded"},
                        "max_model_len": 262144, "context_length": 262144, "max_context_length": 262144}
            if state["completions"] and mode == "identity-change":
                metadata["created"] += 1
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
            if mode == "body-stall":
                self.send_response(200)
                self.send_header("Content-Length", "128")
                self.end_headers()
                self.wfile.write(b'{"private-fragment":')
                self.wfile.flush()
                state["release"].wait(6)
                return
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
    events = client.get(route.rsplit("/tasks/", 1)[0] + "/events", headers=HEADERS).json()["events"]
    assert [e["kind"] for e in events] == [
        "cancel_requested", "claim_committed", "approved", "requested",
    ]
    assert events[0]["receipt_status"] == "blocked"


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


# This child code runs against the installed wheel, not the source tree.
# It verifies the matching revision before importing the control plane.
_CLOCKED_DESKTOP = """
import os, sys
from datetime import datetime
from pathlib import Path
from forge_pge.control_plane import desktop
desktop.require_pair(os.environ["FORGE_DESKTOP_EXPECTED_REVISION"], 1)
os.environ["FORGE_CONTROL_DESKTOP_ONLY"] = "1"
from forge_pge.control_plane import api, inbox
clock = datetime.fromisoformat(sys.argv[1])
poll = Path(sys.argv[2])
original_due, original_set = api.run_due_once, api.set_schedule
inbox.now = lambda: clock.isoformat(timespec="microseconds")
api.set_schedule = lambda project, local, zone: original_set(project, local, zone, now=clock)
def run_due():
    original_due(clock)
    poll.touch()
api.run_due_once = run_due
desktop.main()
"""


@contextmanager
def _sidecar(workspace, *, python=sys.executable, revision=None, clock=None, poll_marker=None):
    state, config, _ = workspace
    # A different readiness file and bearer for each actual process.
    # The SQLite database remains the same; no user data is involved.
    token = uuid4().hex + uuid4().hex
    marker = state.parent / (token[:12] + ".ready.json")
    env = {**os.environ, "FORGE_HOME": str(state), "FORGE_CONTROL_TOKEN": token,
           "FORGE_DESKTOP_CONFIG": str(config), "FORGE_DESKTOP_READY": str(marker)}
    command = [python, "-I", "-B", "-m", "forge_pge.control_plane.desktop"]
    if revision is not None:
        env["FORGE_DESKTOP_EXPECTED_REVISION"] = revision
    if clock is not None:
        # Test-only time injection into the actual installed runtime. Never
        # ship a clock override or alter the scheduler/claim deadlines.
        assert revision and poll_marker is not None
        env.update(FORGE_CONTROL_DATABASE_URL="sqlite:///./control.db",
                   DATABASE_URL="sqlite:///./control.db")
        command = [python, "-I", "-B", "-c", _CLOCKED_DESKTOP, clock, str(poll_marker)]
    proc = subprocess.Popen(command, env=env, cwd=state, stdin=subprocess.PIPE)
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


PREVIOUS_REVISION = "635843dd9b5a4515718f1644765dd55109773241"


@pytest.mark.skipif(not os.getenv("FORGE_UPGRADE_PREVIOUS_PYTHON"),
                    reason="requires a separately installed pinned previous desktop wheel")
def test_previous_wheel_upgrade_week_offline_and_rollback(restart_workspace, wire):
    """Rehearse additive schema upgrade and rollback with the previous wheel."""
    state, _, repo = restart_workspace
    previous = os.environ["FORGE_UPGRADE_PREVIOUS_PYTHON"]
    candidate = os.environ["FORGE_DESKTOP_BUILD_REVISION"]
    assert candidate != PREVIOUS_REVISION
    first = "2026-12-29T03:30:00+00:00"  # 09:00 Asia/Kolkata
    reopened = "2027-01-05T04:05:00+00:00"  # 09:35, seven days later
    db_path = state / "control.db"
    schedule_path = "/repo-watch/projects/fixture/schedule"
    watch_path = "/repo-watch/receipts"
    old_commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    old_poll = state.parent / "old.poll"
    with _sidecar(restart_workspace, python=previous, revision=PREVIOUS_REVISION,
                  clock=first, poll_marker=old_poll) as (proc, client, port, headers):
        profile = client.get("/runtime/config").json()["runtime_profile"]
        assert profile["revision"] == PREVIOUS_REVISION and profile["kind"] == "desktop-only"
        plan = client.put(schedule_path, json={"local_time": "09:00", "zone": "Asia/Kolkata"})
        assert plan.is_success, plan.text
        old_schedule = plan.json()
        old_watch = _until(lambda: client.get(watch_path).json(), timeout=25)
        assert len(old_watch) == 1
        assert old_watch[0]["scheduled_for"] == first and old_watch[0]["commit"] == old_commit
        assert old_watch[0]["status"] == "passed" and not old_watch[0]["deferred"]

        done_route, done_endpoint, done_body, _ = _new_restart_task(client, wire)
        done = client.post(done_endpoint + "/code", headers={"X-Forge-Strata": KEY}, json=done_body)
        assert done.is_success, done.text
        saved = done.json()
        _receipt(saved["receipt"])

        wire["entered"].clear()
        wire.update(mode="pause", pause_seconds=30)
        claim_route, claim_endpoint, claim_body, _ = _new_restart_task(client, wire)
        with _unread_request(port, headers, claim_endpoint, claim_body):
            assert wire["entered"].wait(10)
            claimed = client.get(claim_route).json()[0]
            assert claimed["state"] == "checking" and claimed["receipt"] is None
            assert claimed["claimed_at"] and claimed["recover_after"] and not claimed["recoverable"]
            proc.kill()
            proc.wait(timeout=5)
    wire["release"].set()
    assert len(wire["completions"]) == 2
    calls = wire["paths"].copy()

    # Snapshot only after stopping the old sidecar; SQLite backup handles
    # transaction journals safely. Never point a candidate at the original.
    original = hashlib.sha256(db_path.read_bytes()).hexdigest()
    copied = state.parent / "candidate state"
    copied.mkdir()
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as source, \
            closing(sqlite3.connect(copied / "control.db")) as target:
        source.backup(target)
        assert target.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        old_schema = target.execute("SELECT type,name,sql FROM sqlite_master ORDER BY type,name").fetchall()
    candidate_workspace = (copied, restart_workspace[1], repo)

    # A new local commit during the offline interval; the pinned review
    # target and its dirty working copy must remain untouched.
    (repo / "offline.txt").write_text("synthetic change while Forge was closed\n")
    subprocess.run(["git", "add", "offline.txt"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                    "commit", "-qm", "offline fixture"], cwd=repo, check=True)
    new_commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    assert new_commit != old_commit

    expected_claim = {**claimed, "recoverable": True}
    def assert_history(client):
        assert client.get(done_route).json() == [saved]
        assert client.get(claim_route).json() == [expected_claim]
        assert client.get("/repo-watch/schedules").json() == [old_schedule]

    poll = state.parent / "candidate.poll"
    with _sidecar(candidate_workspace, revision=candidate, clock=reopened,
                  poll_marker=poll) as (current, client, _, _):
        assert client.get("/runtime/config").json()["runtime_profile"]["revision"] == candidate
        assert_history(client)
        _until(poll.is_file)
        receipts = client.get(watch_path).json()
        assert len(receipts) == 2
        latest = next(row for row in receipts if row["id"] != old_watch[0]["id"])
        assert old_watch[0] in receipts
        assert latest["scheduled_for"] == "2027-01-05T03:30:00+00:00"
        assert latest["deferred"] and latest["commit"] == new_commit and latest["status"] == "passed"
        assert client.post(done_endpoint + "/code", headers={"X-Forge-Strata": KEY},
                           json=done_body).json() == saved
        assert client.post(claim_endpoint + "/code", headers={"X-Forge-Strata": KEY},
                           json=claim_body).json() == expected_claim
        assert wire["paths"] == calls

    second_poll = state.parent / "candidate-restart.poll"
    with _sidecar(candidate_workspace, revision=candidate, clock=reopened,
                  poll_marker=second_poll) as (new, client, _, _):
        assert new.pid != current.pid
        _until(second_poll.is_file)
        assert_history(client)
        assert client.get(watch_path).json() == receipts
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == original
    with closing(sqlite3.connect(copied / "control.db")) as check:
        assert check.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        new_schema = set(check.execute("SELECT type,name,sql FROM sqlite_master").fetchall())
        old_entries = set(old_schema)
        # The integrated journal, candidate retention and preferences are
        # intentionally additive. Existing SQL definitions and rows must
        # remain intact; no historical events/preferences are fabricated.
        assert old_entries <= new_schema
        assert {(kind, name) for kind, name, _ in new_schema - old_entries} == {
            ("table", "desktop_project_preferences"),
            ("table", "inbox_events"),
            ("table", "inbox_private_candidates"),
            ("index", "ix_inbox_private_candidates_expires_at"),
            ("index", "sqlite_autoindex_desktop_project_preferences_1"),
            ("index", "sqlite_autoindex_inbox_events_1"),
            ("index", "sqlite_autoindex_inbox_events_2"),
            ("index", "sqlite_autoindex_inbox_private_candidates_1"),
        }
        assert check.execute("SELECT count(*) FROM inbox_events").fetchone() == (0,)
        assert check.execute("SELECT count(*) FROM inbox_private_candidates").fetchone() == (0,)
        assert check.execute("SELECT count(*) FROM desktop_project_preferences").fetchone() == (0,)

    # Rollback opens the untouched original with the previous wheel, not
    # the candidate's copy. At the original clock no extra slot is due.
    rollback_poll = state.parent / "rollback.poll"
    with _sidecar(restart_workspace, python=previous, revision=PREVIOUS_REVISION,
                  clock=first, poll_marker=rollback_poll) as (_, client, _, _):
        _until(rollback_poll.is_file)
        assert client.get(done_route).json() == [saved]
        assert client.get(claim_route).json() == [claimed]
        assert client.get(watch_path).json() == old_watch
        assert client.get("/repo-watch/schedules").json() == [old_schedule]
    assert wire["paths"] == calls
    # Previous builds bootstrap legacy tables on import; rollback concerns
    # reopening the pristine original and preserving its operational rows,
    # not promising the old runtime will never write its own database.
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


@pytest.mark.parametrize("mode,expected", [
    ("pause", "response headers"),
    ("body-stall", "response body"),
    ("identity-stall", "post-response model check"),
    ("identity-change", "model instance changed after completion"),
])
def test_strata_distinguishes_completion_stages(review_project, wire, monkeypatch, mode, expected):
    client, route, body = _task(wire)
    wire.update(mode=mode, pause_seconds=6)
    original = inbox.strata._provider

    def shorter(options, key, checkpoint, timeout):
        # Shorten only the fixture's execution transport, not approval or readiness.
        return original(options, key, checkpoint, 1 if timeout == 240 else timeout)

    monkeypatch.setattr(inbox.strata, "_provider", shorter)
    try:
        result = client.post(route + "/code", headers=STRATA_HEADERS, json=body).json()
    finally:
        wire["release"].set()
    receipt = result["receipt"]
    assert receipt["status"] == "blocked" and not receipt.get("review")
    assert receipt["checks"] == [] and expected in receipt["reason"]
    assert ("timed out" in receipt["reason"]) == (mode != "identity-change")
    assert "private-fragment" not in str(result) and KEY not in str(result)
    assert wire["paths"][-1] == ("/v1/models" if mode.startswith("identity") else "/v1/chat/completions")
    calls = wire["paths"].copy()
    assert client.post(route + "/code", headers=STRATA_HEADERS, json=body).json() == result
    assert wire["paths"] == calls and len(wire["completions"]) == 1


def test_strata_connection_timeout_stage_hides_exception(monkeypatch):
    class Connection:
        def connect(self):
            raise TimeoutError(KEY)

        def close(self):
            pass

    monkeypatch.setattr(inbox.strata.StrataProvider, "_connection", lambda self: Connection())
    provider = inbox.strata.StrataProvider(MODEL, KEY)
    with pytest.raises(inbox.strata.local.LocalProviderTimeout) as exc:
        provider._request("POST", "/v1/chat/completions", {})
    reason = inbox.strata.completion_failure(exc.value)
    assert "connecting or sending" in reason and KEY not in reason and KEY not in str(exc.value)
