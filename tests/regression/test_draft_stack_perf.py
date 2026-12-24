"""Regression tests for performance optimizations across the draft PR stack."""
from __future__ import annotations

import hashlib
import io
import json
import tarfile
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from forge_pge.control_plane import (
    pinned_sandbox,
    repo_watch_local,
    repo_watch_schedule,
    repo_watch_store,
    review_artifact,
    runtime_snapshot,
)
from forge_pge.control_plane.database import Base
from forge_pge.control_plane.inbox import InboxSession, InboxTask, SandboxJob, tasks
from forge_pge.forge_runtime import tool_catalog


def _tar_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.mode = 0o644
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def test_tool_catalog_caches_validator_schemas_without_aliasing_public_schema():
    first = tool_catalog._TOOL_SPECS["edit_file"].schema()
    first["properties"]["path"]["minLength"] = 999
    second = tool_catalog._TOOL_SPECS["edit_file"].schema()
    assert second["properties"]["path"]["minLength"] == 1
    assert tool_catalog.validate_tool_call("edit_file", {
        "path": "a.py", "old_string": "x", "new_string": "y",
    }) == {"path": "a.py", "old_string": "x", "new_string": "y"}


def test_prepare_scope_fails_fast_when_local_image_missing():
    with (
        patch.object(pinned_sandbox, "local_image", side_effect=pinned_sandbox.ScopeUnavailable("no image")),
        patch.object(pinned_sandbox, "check_checkout", side_effect=AssertionError("should not run git")),
        patch.object(pinned_sandbox, "archive_commit", side_effect=AssertionError("should not archive")),
    ):
        try:
            pinned_sandbox.prepare_scope("/nonexistent")
        except pinned_sandbox.ScopeUnavailable as exc:
            assert "no image" in str(exc)
        else:
            raise AssertionError("expected ScopeUnavailable")


def test_run_due_once_batches_existing_receipt_checks(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'watch.db'}")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    now = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    enabled = (now - timedelta(days=2)).isoformat()
    with Session() as db:
        for i in range(10):
            rev = str(uuid.uuid4())
            due = repo_watch_schedule.latest_due("09:00", "UTC", datetime.fromisoformat(enabled), now)
            assert due is not None
            occ = uuid.uuid5(uuid.NAMESPACE_URL, f"forge.repo-watch/{rev}/{due.isoformat()}")
            db.add(repo_watch_schedule.WatchSchedule(
                project_id=f"proj-{i}", revision=rev, local_time="09:00", zone="UTC", enabled_since=enabled,
            ))
            db.add(repo_watch_store.WatchReceipt(
                id=str(occ), project_id=f"proj-{i}", created_at=now.isoformat(), result={"status": "passed"},
            ))
        db.commit()

    queries: list[str] = []
    event.listen(engine, "before_cursor_execute", lambda *args: queries.append(args[2]))
    with (
        patch.object(repo_watch_schedule, "SessionLocal", Session),
        patch.object(repo_watch_schedule, "record_check", side_effect=AssertionError("should not run")),
    ):
        repo_watch_schedule.run_due_once(now=now)
    # 1 query to load schedules + 1 batched IN (...) query to check receipts.
    assert len(queries) == 2


def test_receipt_facts_uses_reverse_label_map(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'facts.db'}")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    rid = uuid.uuid4()
    with Session() as db:
        db.add(repo_watch_store.WatchReceipt(
            id=str(rid), project_id="p1", created_at="2026-12-24T12:00:00+00:00",
            result={"status": "passed", "checks": [
                {"name": "Resolve HEAD commit", "exit_code": 0},
                {"name": "Read pinned root tree", "exit_code": 0},
                {"name": "Ignored check", "exit_code": 1},
            ]},
        ))
        db.commit()
    with patch.object(repo_watch_local, "SessionLocal", Session):
        assert repo_watch_local.receipt_facts(rid) == {
            "status": "passed", "checks": {"head": 0, "tree": 0},
        }


def test_inbox_tasks_eager_loads_sandbox_jobs_without_n_plus_one(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'inbox.db'}")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    sid = uuid.uuid4()
    with Session() as db:
        db.add(InboxSession(id=str(sid), project_id="p1", title="Goal", created_at="2026-12-24T12:00:00+00:00"))
        for i in range(6):
            tid = str(uuid.uuid4())
            db.add(InboxTask(
                id=tid, session_id=str(sid), project_id="p1", checkout="/tmp/repo",
                action="sandbox.pytest_tests.v1", state="pending", digest="a" * 64,
                created_at=f"2026-12-24T12:00:0{i}+00:00", expires_at="2026-12-25T12:00:00+00:00",
            ))
            db.add(SandboxJob(task_id=tid, scope={"commit": "a" * 40}))
        db.commit()

    queries: list[str] = []
    event.listen(engine, "before_cursor_execute", lambda *args: queries.append(args[2]))
    with Session() as db:
        result = tasks(sid, db=db)
    assert len(result) == 6
    assert all(row["sandbox"] == {"commit": "a" * 40} for row in result)
    # 1 session lookup + 1 task select + 1 selectinload for sandbox_jobs = 3 queries total.
    assert len(queries) == 3


def test_compare_archives_incremental_patch_hash_matches_utf8_sha256():
    baseline = _tar_bytes({"app.py": b"x = 1\n"})
    candidate = _tar_bytes({"app.py": b"x = 2\ny = 3\n"})
    scope = {
        "run_id": str(uuid.uuid4()),
        "commit": "a" * 40,
        "archive_sha256": hashlib.sha256(baseline).hexdigest(),
        "archive_bytes": len(baseline),
        "image_id": "sha256:" + "b" * 64,
    }
    res = review_artifact.compare_archives(baseline, candidate, scope, "c" * 64)
    assert res["baseline_sha256"] == scope["archive_sha256"]
    assert res["patch_sha256"] == hashlib.sha256(res["patch"].encode("utf-8")).hexdigest()


def test_save_run_state_writes_valid_sorted_json(tmp_path):
    from forge_pge import pge_launcher

    run_dir = tmp_path / "runs"
    run_state = run_dir / "runs.json"
    payload = {"p1": {"status": "running", "b": 2, "a": 1}}
    with patch.object(pge_launcher, "RUN_DIR", run_dir), patch.object(pge_launcher, "RUN_STATE", run_state):
        pge_launcher.save_run_state(payload)
    assert json.loads(run_state.read_text(encoding="utf-8")) == payload


def test_list_projects_batched_matches_expected_summary(tmp_path):
    from forge_pge.app.database import Base as AppBase
    from forge_pge.app.models import ForgeGoal, ForgeProject, ForgeTask

    engine = create_engine(f"sqlite:///{tmp_path / 'app.db'}")
    AppBase.metadata.create_all(
        engine,
        tables=[ForgeProject.__table__, ForgeGoal.__table__, ForgeTask.__table__],
    )
    Session = sessionmaker(bind=engine)
    with Session() as db:
        for i in range(4):
            pid = f"p{i}"
            db.add(ForgeProject(id=pid, name=f"Project {i}", repo_path=f"/tmp/p{i}"))
            db.add(ForgeGoal(id=f"g{i}", project_id=pid, title=f"Goal {i}", status="active"))
            db.add(ForgeTask(id=f"t{i}a", project_id=pid, goal_id=f"g{i}", title="T1", status="completed"))
            db.add(ForgeTask(id=f"t{i}b", project_id=pid, goal_id=f"g{i}", title="T2", status="pending"))
        db.commit()

    queries: list[str] = []
    event.listen(engine, "before_cursor_execute", lambda *args: queries.append(args[2]))
    with patch.object(runtime_snapshot, "SessionLocal", Session):
        rows = runtime_snapshot.list_project_snapshots()
    assert len(rows) == 4
    assert all(r["goal_count"] == 1 and r["task_total"] == 2 and r["task_completed"] == 1 for r in rows)
    # 1 projects + 1 goals + 1 grouped task counts = 3 queries (no N+1).
    assert len(queries) == 3
