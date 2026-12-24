"""Exercise the authenticated Forge route against a disposable HTTP peer."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from forge_pge.control_plane import api
from forge_pge.control_plane import repo_watch_local as local

PATH = "/repo-watch/local-model"
HEADERS = {"Authorization": "Bearer fixture-control", "X-Forge-Unsloth": "fixture-local"}
ID = str(uuid4())
BODY = {
    "model": local.MUSE,
    "receipt_id": ID,
    "effort": "medium",
    "budget": 1024,
    "generation": 768,
}


@pytest.fixture
def peer(monkeypatch):
    replies = {
        "models": {
            "data": [
                {"id": "cached", "loaded": False},
                {"id": local.MUSE, "loaded": True, "native_context_length": 1000000},
            ]
        },
        "props": {"model_path": local.MUSE, "default_generation_settings": {"n_ctx": 8192}},
        "chat/count_tokens": {
            "model": local.MUSE,
            "input_tokens": 256,
            "context_length": 8192,
            "fits_context": True,
        },
        "chat/completions": {
            "usage": {"prompt_tokens": 256, "completion_tokens": 90},
            "choices": [{"finish_reason": "stop", "message": {"content": '{"focus":"tree"}'}}],
        },
    }
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            path = self.path.removeprefix("/v1/")
            body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))) or b"{}")
            calls.append((path, body))
            assert self.headers.get("Authorization") == "Bearer fixture-local"
            data = replies[path]
            self.send_response(data if isinstance(data, int) else 200)
            if data == 302:
                self.send_header("Location", "/v1/unexpected")
            self.end_headers()
            self.wfile.write(
                json.dumps(data if not isinstance(data, int) else "fixture-local").encode()
            )

        do_POST = do_GET

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        monkeypatch.setattr(local, "BASE", f"http://127.0.0.1:{server.server_port}/v1/")
        Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        try:
            yield replies, calls
        finally:
            server.shutdown()


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("FORGE_CONTROL_TOKEN", "fixture-control")
    engine = create_engine("sqlite:///" + str(tmp_path / "receipts.db"))
    local.WatchReceipt.__table__.create(engine)
    sessions = sessionmaker(bind=engine)
    monkeypatch.setattr(local, "SessionLocal", sessions)
    with sessions.begin() as db:
        db.add(
            local.WatchReceipt(
                id=ID,
                project_id="private",
                created_at="today",
                result={
                    "status": "failed",
                    "commit": "private",
                    "checks": [
                        {"name": "Read pinned root tree", "exit_code": 1},
                        {"name": "private", "exit_code": 42},
                    ],
                },
            )
        )
    # No lifespan worker is needed for a read-only receipt.
    return TestClient(
        api.app, base_url="http://127.0.0.1", client=("127.0.0.1", 1234), headers=HEADERS
    )


def test_ticket_and_budget(client, peer):
    replies, calls = peer
    first = local.receipt_facts(ID)
    ready = client.post(PATH, json={})
    assert ready.headers["cache-control"] == "no-store"
    assert ready.json()["context"] == 8192 and ready.json()["reasoning"]
    assert [p for p, _ in calls] == ["models", "props"]
    result = client.post(PATH, json=BODY).json()
    assert result["status"] == "complete" and result["message"] == "Read pinned root tree exited 1."
    assert (
        result["input_tokens"] == 256
        and result["completion_tokens"] == 90
        and result["finish"] == "stop"
    )
    assert local.receipt_facts(ID) == first
    count = calls[-3][1]
    assert count.pop("reserve_output_tokens") == 768
    assert calls[-1] == ("chat/completions", count)
    assert count["reasoning_effort"] == "medium" and count["max_tokens"] == 768
    assert count["enable_tools"] is False and "tools" not in count
    assert json.loads(count["messages"][1]["content"]) == {
        "status": "failed",
        "checks": {"tree": 1},
    }
    assert "private" not in json.dumps(calls)


def test_loopback_and_validation(client, peer):
    _, calls = peer
    for name, value, code in [
        ("Authorization", "Bearer other", 401),
        ("Origin", "https://example.invalid", 403),
        ("Host", "example.invalid", 403),
        ("X-Forge-Unsloth", "", 400),
    ]:
        response = client.post(PATH, headers={name: value}, json={})
        assert response.status_code == code and "fixture-local" not in response.text
    for invalid in [
        {"effort": "none"},
        {"budget": 131073},
        {"generation": True},
        {"generation": 2049},
        {"url": "https://example.invalid"},
    ]:
        response = client.post(PATH, json=invalid)
        assert response.status_code == 422 and "fixture-local" not in response.text
    assert "fixture-local" not in client.post(PATH, json={"api_key": "fixture-local"}).text
    assert client.post(PATH, content=b"x" * 2049).status_code == 413
    assert not calls


@pytest.mark.parametrize(
    "mode",
    [
        "missing",
        "size",
        "unknown",
        "mismatch",
        "redirect",
        "key",
        "switched",
        "cached",
        "receipt",
        "ambiguous",
        "context",
    ],
)
def test_fail_closed(client, peer, mode):
    replies, calls = peer
    body = BODY.copy()
    if mode == "missing":
        replies["chat/count_tokens"] = 404
    if mode == "size":
        body["budget"] = 1023
    if mode == "unknown":
        replies["props"] = {"native_context_length": 1000000, "vram_fit_context_length": 8192}
        replies["chat/count_tokens"].pop("context_length")
        assert client.post(PATH, json={}).json()["context"] is None
    if mode == "mismatch":
        replies["chat/count_tokens"]["model"] = "different"
    if mode == "redirect":
        replies["models"] = 302
    if mode == "key":
        replies["models"] = 401
    if mode == "switched":
        body["model"] = "another"
    if mode == "cached":
        replies["models"]["data"][1]["loaded"] = False
    if mode == "receipt":
        body["receipt_id"] = str(uuid4())
    if mode == "ambiguous":
        replies["models"]["data"][0]["loaded"] = True
    if mode == "context":
        replies["chat/count_tokens"]["context_length"] = 512
    response = client.post(PATH, json=body)
    assert response.json()["status"] == "blocked" and "fixture-local" not in response.text
    assert all(path not in ("chat/completions", "unexpected") for path, _ in calls)


def test_unknown_model_omits_effort(client, peer):
    replies, calls = peer
    replies["models"]["data"][1]["id"] = "other"
    replies["props"]["model_path"] = "other"
    replies["chat/count_tokens"]["model"] = "other"
    assert not client.post(PATH, json={}).json()["reasoning"]
    assert client.post(PATH, json={**BODY, "model": "other"}).json()["status"] == "blocked"
    assert (
        client.post(PATH, json={**BODY, "model": "other", "effort": None}).json()["status"]
        == "complete"
    )
    assert "reasoning_effort" not in calls[-1][1]


@pytest.mark.parametrize(
    "finish,content,tools",
    [
        ("length", '{"focus":"tree"}', None),
        ("stop", '{"focus":"head"}', None),
        ("stop", '{"focus":"tree","focus":"tree"}', None),
        ("stop", '{"focus":"tree"}', [{}]),
        ("stop", '{"focus":"tree","verdict":"passed"}', None),
        ("private", "private", None),
    ],
)
def test_reject_untrusted_output(client, peer, finish, content, tools):
    replies, _ = peer
    replies["chat/completions"]["choices"] = [
        {"finish_reason": finish, "message": {"content": content, "tool_calls": tools}}
    ]
    response = client.post(PATH, json=BODY)
    assert response.json()["status"] == "blocked" and "private" not in response.text


def test_props_absent_only_count_can_confirm_context(client, peer):
    replies, calls = peer
    replies["props"] = 404
    assert client.post(PATH, json={}).json()["context"] is None
    result = client.post(PATH, json={**BODY, "effort": None}).json()
    assert result["context"] == 8192 and result["status"] == "complete"
    assert calls[-1][1]["reasoning_effort"] == "low"
