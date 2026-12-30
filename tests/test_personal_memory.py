"""Private, explicit preference lifecycle and revision checks."""
from __future__ import annotations

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, update
from sqlalchemy.orm import sessionmaker
from test_inbox import HEADERS
from test_inbox import setup_inbox as setup_inbox

from forge_pge.control_plane import api, inbox
from forge_pge.control_plane import personal_memory as memory

ROUTE = "/memory/projects/fixture"
FORMAT = ROUTE + "/export_format"


@pytest.fixture
def private(setup_inbox, monkeypatch):
    _, engine, repo = setup_inbox
    memory.ProjectPreference.__table__.create(engine)
    monkeypatch.setattr(inbox, "project_checkout", lambda p: str(repo) if p in {"fixture", "other"} else None)
    return TestClient(api.app, base_url="http://127.0.0.1", client=("127.0.0.1", 4200)), engine


def save(client, value="csv", revision=0, days=None):
    res = client.put(FORMAT, headers=HEADERS, json={"value": value, "expected_revision": revision,
                                                   "expires_in_days": days})
    assert res.status_code == 200, res.text
    return res.json()


def ref(revision):
    return memory.RecallReference(key="export_format", revision=revision)


def test_explicit_recall_correction_forget_restart(private, monkeypatch):
    client, engine = private
    assert client.get(ROUTE, headers=HEADERS).json() == []
    first = save(client)
    assert first["source"] == "manual_owner_selection" and first["revision"] == 1
    with inbox.SessionLocal() as db:
        assert memory.resolve_selected(db, "fixture", []) == {}
        assert memory.resolve_selected(db, "fixture", [ref(1)]) == {"export_format": "csv"}
        with pytest.raises(HTTPException, match="changed"):
            memory.resolve_selected(db, "other", [ref(1)])
    second = save(client, "xlsx", 1)
    with inbox.SessionLocal() as db:
        with pytest.raises(HTTPException, match="changed"):
            memory.resolve_selected(db, "fixture", [ref(1)])
        assert memory.resolve_selected(db, "fixture", [ref(2)]) == {"export_format": "xlsx"}
    deleted = client.delete(FORMAT, params={"expected_revision": second["revision"]}, headers=HEADERS)
    assert deleted.status_code == 200 and deleted.json()["value"] is None
    assert deleted.json()["status"] == "forgotten" and deleted.json()["revision"] == 3
    engine.dispose()
    reopened = create_engine(str(engine.url))
    monkeypatch.setattr(inbox, "SessionLocal", sessionmaker(bind=reopened, expire_on_commit=False))
    try:
        assert client.get(ROUTE, headers=HEADERS).json() == [deleted.json()]
        with inbox.SessionLocal() as db:
            assert memory.resolve_selected(db, "fixture", []) == {}
            for revision in (1, 2, 3):
                with pytest.raises(HTTPException, match="changed"):
                    memory.resolve_selected(db, "fixture", [ref(revision)])
            row = db.scalar(select(memory.ProjectPreference))
            assert row.value is None and row.expires_at is None
        # Recreating needs a fresh explicit edit; stale create/update cannot revive.
        assert client.put(FORMAT, headers=HEADERS, json=dict(value="csv", expected_revision=0)).status_code == 409
        fourth = save(client, "json", 3)
        assert fourth["revision"] == 4
    finally:
        reopened.dispose()


def test_expiry_and_atomic_revision(private, monkeypatch):
    client, _ = private
    row = save(client, days=1)
    monkeypatch.setattr(inbox, "now", lambda: row["expires_at"])
    result = client.get(ROUTE, headers=HEADERS).json()
    assert result[0]["status"] == "expired" and result[0]["value"] is None
    with inbox.SessionLocal() as db, pytest.raises(HTTPException, match="changed"):
        memory.resolve_selected(db, "fixture", [ref(1)])
    assert save(client, "json", 1)["revision"] == 2
    assert client.delete(FORMAT, params={"expected_revision": 1}, headers=HEADERS).status_code == 409
    assert client.put(FORMAT, headers=HEADERS, json=dict(value="csv", expected_revision=1)).status_code == 409


@pytest.mark.parametrize("payload", [
    {"value": "sk-fake-credential", "expected_revision": 0},
    {"value": "hindi", "expected_revision": 0},  # valid enum, wrong category
    {"value": "csv", "expected_revision": True},
    {"value": "csv", "expected_revision": 0, "source": "model"},
    {"value": "csv", "expected_revision": 0, "expires_in_days": 0},
    {"value": "csv", "expected_revision": 0, "expires_in_days": 366},
])
def test_no_arbitrary_memory_payload(private, payload):
    client, _ = private
    assert client.put(FORMAT, headers=HEADERS, json=payload).status_code == 422
    assert client.get(ROUTE, headers=HEADERS).json() == []


def test_authenticated_local_private_project_only(private):
    client, engine = private
    assert client.get(ROUTE).status_code == 401
    assert client.get(ROUTE, headers={**HEADERS, "Origin": "https://external.invalid"}).status_code == 403
    assert client.get(ROUTE, headers={**HEADERS, "Host": "external.invalid"}).status_code == 403
    assert client.get(ROUTE, headers={**HEADERS, "Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert TestClient(api.app).get(ROUTE, headers=HEADERS).status_code == 403
    assert client.get("/memory/projects/missing", headers=HEADERS).status_code == 404
    from pathlib import Path
    Path(engine.url.database).chmod(0o644)
    assert client.get(ROUTE, headers=HEADERS).status_code == 409
    assert client.put(FORMAT, headers=HEADERS, json=dict(value="csv", expected_revision=0)).status_code == 409
    with inbox.SessionLocal() as db, pytest.raises(HTTPException, match="Private"):
        memory.resolve_selected(db, "fixture", [ref(1)])


def test_duplicate_selection_and_corrupt_value_block(private):
    client, _ = private
    save(client)
    with inbox.SessionLocal() as db:
        with pytest.raises(HTTPException, match="at most once"):
            memory.resolve_selected(db, "fixture", [ref(1), ref(1)])
        db.execute(update(memory.ProjectPreference).values(value="hindi"))
        db.commit()
        with pytest.raises(HTTPException, match="changed"):
            memory.resolve_selected(db, "fixture", [ref(1)])
