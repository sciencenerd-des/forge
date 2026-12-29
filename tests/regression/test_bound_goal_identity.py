"""Exact goal scope and durable launch identity, using only synthetic rows."""
import os
import subprocess
import sys
import threading
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import sessionmaker

from forge_pge import pge_launcher, run_pge
from forge_pge.app.models import ForgeGoal, ForgeProject, ForgeTask
from forge_pge.engine import graph
from forge_pge.engine.nodes import evaluator_node, planner_node
from forge_pge.engine.runtime import GoalBindingError, active_goal_query


@pytest.fixture()
def rows(tmp_path):
    from sqlalchemy import create_engine

    from forge_pge.app.database import Base
    engine = create_engine(f"sqlite:///{tmp_path / 'goal-scope.db'}")
    for table in Base.metadata.tables.values():
        table.indexes = {ix for ix in table.indexes if "tsvector" not in (ix.name or "")}
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    sqlite_db = sessions()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    project = ForgeProject(id="p", name="p", repo_path=str(tmp_path))
    older = ForgeGoal(id="original", project_id="p", title="Original", description="Original",
                      status="active", created_at=now - timedelta(hours=1))
    newer = ForgeGoal(id="newer", project_id="p", title="Other", description="Other", status="active",
                      created_at=now)
    task = ForgeTask(id="t-original", project_id="p", goal_id=older.id, title="Original code",
                     description="Original code", priority=4, status="proposed")
    unrelated = ForgeTask(id="t-other", project_id="p", goal_id=newer.id, title="Other task",
                          description="Other code", priority=1, status="proposed")
    sqlite_db.add_all([project, older, newer, task, unrelated])
    sqlite_db.commit()
    try:
        yield sqlite_db, sessions
    finally:
        sqlite_db.close()
        engine.dispose()


def test_actual_compiled_graph_plans_only_bound_goal(rows, monkeypatch):
    db, sessions = rows
    monkeypatch.setattr(planner_node, "SessionLocal", sessions)
    goal = active_goal_query(db, "p", "original")
    assert active_goal_query(db, "p").id == "newer"
    state = run_pge._initial_state("p", goal)
    state.update(bound_goal_id=goal.id, turn_count=graph.MAX_TURNS)
    # File-backed SQLite lets the compiled graph use a separate worker session.
    monkeypatch.setattr(planner_node.planner_llm, "generate", lambda *a, **k: pytest.fail("unexpected model call"))
    result = graph.app.invoke(state)
    assert result["goal"].id == "original"
    assert result["active_task"].id == "t-original"
    db.expire_all()
    assert db.get(ForgeTask, "t-original").status == "active"
    assert db.get(ForgeTask, "t-other").status == "proposed"


def test_missing_or_other_project_boundary(rows, monkeypatch):
    db, sessions = rows
    monkeypatch.setattr(planner_node, "SessionLocal", sessions)
    monkeypatch.setattr(run_pge, "SessionLocal", sessions)
    with pytest.raises(GoalBindingError):
        run_pge.run_pge("p", goal_id="does-not-exist")
    with pytest.raises(GoalBindingError):
        run_pge.run_pge("other", goal_id="original")
    goal = db.get(ForgeGoal, "original")
    goal.status = "completed"
    db.commit()
    monkeypatch.setattr(run_pge.pge_graph, "invoke", lambda *a, **k: pytest.fail("completed goal routed"))
    assert run_pge.run_pge("p", goal_id="original") is None


def test_evaluator_rejects_other_goal_task_before_model(rows, monkeypatch):
    db, sessions = rows
    monkeypatch.setattr(evaluator_node, "SessionLocal", sessions)
    state = run_pge._initial_state("p", db.get(ForgeGoal, "original"))
    state.update(bound_goal_id="original",
                 active_task=planner_node._runtime_task(db.get(ForgeTask, "t-other")))
    with pytest.raises(GoalBindingError):
        evaluator_node.evaluator_node(state)


def test_bound_runner_keeps_exact_goal_across_batches(rows, monkeypatch):
    db, sessions = rows
    monkeypatch.setattr(run_pge, "SessionLocal", sessions)
    observed = []

    def invoke(state, config=None):
        observed.append((state["bound_goal_id"], state["goal"].id))
        if len(observed) == 2:
            db.get(ForgeGoal, "original").status = "completed"
            db.commit()
        return {"decision": "continue", "turn_count": 1}

    monkeypatch.setattr(run_pge.pge_graph, "invoke", invoke)
    run_pge.run_pge("p", goal_id="original")
    assert observed == [("original", "original")] * 2
    assert db.get(ForgeGoal, "newer").status == "active"


def test_actual_cli_completed_and_wrong_goal(tmp_path):
    # Real subprocess and file-backed database, no providers or model calls.
    from sqlalchemy import create_engine

    from forge_pge.app.database import Base
    url = f"sqlite:///{tmp_path / 'engine.db'}"
    engine = create_engine(url)
    for table in Base.metadata.tables.values():
        table.indexes = {ix for ix in table.indexes if "tsvector" not in (ix.name or "")}
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as db:
        db.add(ForgeProject(id="p", name="p"))
        db.add_all([ForgeGoal(id="old", project_id="p", title="old", status="completed"),
                    ForgeGoal(id="new", project_id="p", title="new", status="active")])
        db.commit()
    env = {**os.environ, "DATABASE_URL": url, "FORGE_HOME": str(tmp_path / "home")}
    cmd = [sys.executable, "-m", "forge_pge.forge_cli", "run", "--project", "p", "--goal-id"]
    done = subprocess.run([*cmd, "old"], env=env, capture_output=True, text=True, timeout=25)
    assert done.returncode == 0, done.stderr
    assert "Persisted goal is verified complete" in done.stdout
    missing = subprocess.run([*cmd, "missing"], env=env, capture_output=True, text=True, timeout=25)
    assert missing.returncode != 0
    assert "Bound goal is missing" in missing.stderr
    with sessionmaker(bind=engine)() as db:
        assert db.get(ForgeGoal, "new").status == "active"


def test_launch_claim_replay_and_uncertain_start(rows, tmp_path, monkeypatch):
    db, sessions = rows
    from forge_pge.app import database
    monkeypatch.setattr(database, "SessionLocal", sessions)
    monkeypatch.setattr(pge_launcher, "RUN_DIR", tmp_path)
    monkeypatch.setattr(pge_launcher, "RUN_STATE", tmp_path / "runs.json")
    monkeypatch.setattr(pge_launcher, "_persist_lifecycle", lambda *a: None)
    monkeypatch.setattr(pge_launcher.time, "sleep", lambda _: None)
    monkeypatch.setattr(pge_launcher, "process_is_alive", lambda _: False)
    calls = []
    def popen(argv, **kwargs):
        calls.append(argv)
        return SimpleNamespace(pid=4242, poll=lambda: None)
    monkeypatch.setattr(pge_launcher.subprocess, "Popen", popen)
    run_id = str(uuid.uuid4())
    first = pge_launcher.launch_pge("p", "test", goal_id="original", run_id=run_id)
    assert first["started"] and calls[0][-2:] == ["--goal-id", "original"]
    assert first["run_id"] == run_id
    replay = pge_launcher.launch_pge("p", "test", goal_id="original", run_id=run_id)
    assert replay["replayed"] and not replay["started"]
    assert pge_launcher.launch_pge("p", "test", goal_id="newer", run_id=run_id)["status"] == "error"
    assert pge_launcher.launch_pge("p", "test", goal_id="newer")["status"] == "error"
    assert len(calls) == 1
    # A recreated launcher process reads the durable claim, never spawns again.
    pge_launcher.update_run("p", run_id, status="unknown")
    again = pge_launcher.launch_pge("p", "test", goal_id="original", run_id=run_id)
    assert again["replayed"] and again["run_status"] == "unknown"
    assert len(calls) == 1
    monkeypatch.setattr(os, "killpg", lambda *a: pytest.fail("unverified signal"))
    assert pge_launcher.terminate_run("p", run_id, "stop")["status"] == "cancel_requested"
    assert pge_launcher.load_run_state()["p"]["cancel_requested_at"]


def test_manifest_transactions_keep_other_project(tmp_path, monkeypatch):
    monkeypatch.setattr(pge_launcher, "RUN_DIR", tmp_path)
    monkeypatch.setattr(pge_launcher, "RUN_STATE", tmp_path / "runs.json")
    monkeypatch.setattr(pge_launcher, "_persist_lifecycle", lambda *a: None)
    pge_launcher.save_run_state({"a": {"run_id": "a"}, "b": {"run_id": "b"}})
    def update(project):
        for _ in range(20):
            pge_launcher.increment_run_metric(project, project, "token_cost", 1)
    threads = [threading.Thread(target=update, args=(p,)) for p in ("a", "b")]
    for worker in threads:
        worker.start()
    for worker in threads:
        worker.join()
    assert [pge_launcher.load_run_state()[p]["token_cost"] for p in ("a", "b")] == [20, 20]


def test_context_and_checkpoint_use_bound_identity(rows, monkeypatch):
    from forge_pge.app.models import ForgeCheckpoint
    from forge_pge.app.services import MemoryService
    from forge_pge.forge_runtime import llm
    db, sessions = rows
    db.get(ForgeTask, "t-original").status = "active"
    db.get(ForgeTask, "t-other").status = "active"
    db.commit()
    monkeypatch.setenv("PGE_HEADROOM_ENABLED", "false")
    pack = MemoryService(db).build_context_pack("p", goal_id="original")
    assert pack["PROJECT"]["goal"] == "Original"
    assert pack["ACTIVE_TASK"]["title"] == "Original code"
    assert MemoryService(db).classify_task_alignment("p", "Original", goal_id="original") == "aligned"
    monkeypatch.setattr(llm, "SessionLocal", sessions)
    state = run_pge._initial_state("p", db.get(ForgeGoal, "original"))
    state.update(bound_goal_id="original", current_run_id="r")
    graph._checkpoint(state, {"decision": "continue"}, "synthetic checkpoint")
    entry = db.query(ForgeCheckpoint).one()
    assert entry.goal_id == "original"
    assert entry.current_state["current_run_id"] == "r"


def test_exact_goal_snapshot_does_not_report_newest(rows, monkeypatch):
    from forge_pge.control_plane import runtime_snapshot
    db, sessions = rows
    monkeypatch.setattr(runtime_snapshot, "SessionLocal", sessions)
    monkeypatch.setattr(runtime_snapshot, "load_run_state", lambda: {
        "p": {"run_id": "run", "goal_id": "original", "status": "starting", "pid": None}
    })
    result = runtime_snapshot.list_runtime_snapshots()[0]
    assert result["goal_id"] == "original"
    assert result["goal_title"] == "Original"
    assert result["task_total"] == 1
    assert result["status"] == "unknown"
    assert result["model"] is None


def test_bound_claim_child_real_subprocess_and_lifecycle(tmp_path, monkeypatch):
    from sqlalchemy import create_engine

    from forge_pge.app import database
    from forge_pge.control_plane import database as control_db
    from forge_pge.control_plane.models import RunRecord
    from forge_pge.control_plane.service import claim_run

    # A real child runs the actual module and validates its claim, but the
    # synthetic goal completes before its first graph batch, so zero LLM calls.
    home = tmp_path / "home"
    run_dir = home / "logs" / "pge_runs"
    url = f"sqlite:///{tmp_path / 'engine.db'}"
    control_url = f"sqlite:///{tmp_path / 'control.db'}"
    engine = create_engine(url)
    control_engine = create_engine(control_url)
    for table in database.Base.metadata.tables.values():
        table.indexes = {ix for ix in table.indexes if "tsvector" not in (ix.name or "")}
    database.Base.metadata.create_all(engine)
    control_db.Base.metadata.create_all(control_engine)
    engine_sessions = sessionmaker(bind=engine)
    control_sessions = sessionmaker(bind=control_engine)
    with engine_sessions() as db:
        db.add(ForgeProject(id="p", name="p"))
        db.add_all([ForgeGoal(id="old", project_id="p", title="old", status="active"),
                    ForgeGoal(id="new", project_id="p", title="new", status="active")])
        db.commit()
    monkeypatch.setattr(database, "SessionLocal", engine_sessions)
    monkeypatch.setattr(control_db, "SessionLocal", control_sessions)
    monkeypatch.setattr(control_db, "create_schema", lambda: None)
    monkeypatch.setattr(pge_launcher, "RUN_DIR", run_dir)
    monkeypatch.setattr(pge_launcher, "RUN_STATE", run_dir / "runs.json")
    monkeypatch.setattr(pge_launcher, "PYTHON", sys.executable)
    subprocesses = []
    real_popen = subprocess.Popen

    def complete_then_spawn(*args, **kwargs):
        with engine_sessions() as db:
            db.get(ForgeGoal, "old").status = "completed"
            db.commit()
        child = real_popen(*args, **kwargs)
        subprocesses.append(child)
        return child

    monkeypatch.setattr(pge_launcher.subprocess, "Popen", complete_then_spawn)
    run_id = str(uuid.uuid4())
    launched = pge_launcher.launch_pge("p", "synthetic", goal_id="old", run_id=run_id,
        env={"FORGE_HOME": str(home), "DATABASE_URL": url, "FORGE_CONTROL_DATABASE_URL": control_url})
    assert launched["started"]
    with control_sessions() as db:
        assert claim_run(db, "worker-test", 10) is None
    try:
        assert subprocesses[0].wait(timeout=25) == 0
    finally:
        if subprocesses[0].poll() is None:
            subprocesses[0].kill()
            subprocesses[0].wait()
    current = pge_launcher.load_run_state()["p"]
    assert current["status"] == "completed"
    assert current["goal_id"] == "old"
    assert current["run_id"] == run_id
    with control_sessions() as db:
        assert db.get(RunRecord, run_id).goal_id == "old"
        assert db.get(RunRecord, run_id).status == "completed"
        assert db.get(RunRecord, run_id).provider_id is None
    assert pge_launcher.launch_pge("p", "synthetic", goal_id="old", run_id=run_id)["replayed"]
    assert len(subprocesses) == 1
    with engine_sessions() as db:
        assert db.get(ForgeGoal, "new").status == "active"


def test_recovery_seals_exact_claim_but_never_restarts(tmp_path, monkeypatch):
    monkeypatch.setattr(pge_launcher, "RUN_DIR", tmp_path)
    monkeypatch.setattr(pge_launcher, "RUN_STATE", tmp_path / "runs.json")
    monkeypatch.setattr(pge_launcher, "_persist_lifecycle", lambda *a: None)
    run_id = str(uuid.uuid4())
    # Interrupted between manifest reservation and claim-file fsync.
    pge_launcher.save_run_state({"p": {"run_id": run_id, "project_id": "p",
                                        "goal_id": "old", "status": "launching"}})
    with pge_launcher.project_runner_lock("p"):
        blocked = pge_launcher.abandon_bound_run("p", run_id)
        assert blocked["status"] == "error"
    assert pge_launcher.abandon_bound_run("wrong", run_id)["status"] == "not_found"
    result = pge_launcher.abandon_bound_run("p", run_id)
    assert result["status"] == "abandoned" and result["effects"] == "unknown"
    assert pge_launcher._claim_path(run_id).exists()
    with pytest.raises(RuntimeError, match="does not match"):
        pge_launcher.verify_bound_runner("p", "old", run_id)
    monkeypatch.setattr(pge_launcher.subprocess, "Popen", lambda *a, **k: pytest.fail("relaunch"))
    assert pge_launcher.launch_pge("p", "test", goal_id="old", run_id=run_id)["replayed"]


def test_cancel_acknowledged_before_next_batch(rows, tmp_path, monkeypatch):
    db, sessions = rows
    monkeypatch.setattr(run_pge, "SessionLocal", sessions)
    monkeypatch.setattr(run_pge, "verify_bound_runner", lambda *a: None)
    monkeypatch.setattr(pge_launcher, "RUN_DIR", tmp_path)
    monkeypatch.setattr(pge_launcher, "RUN_STATE", tmp_path / "runs.json")
    monkeypatch.setattr(pge_launcher, "_persist_lifecycle", lambda *a: None)
    run_id = str(uuid.uuid4())
    pge_launcher.save_run_state({"p": {"run_id": run_id, "project_id": "p",
        "goal_id": "original", "status": "running", "cancel_requested_at": "now"}})
    monkeypatch.setattr(run_pge.pge_graph, "invoke", lambda *a, **k: pytest.fail("model work after cancel"))
    result = run_pge.run_pge("p", run_id=run_id, goal_id="original")
    assert result["cancelled"]
    assert pge_launcher.load_run_state()["p"]["status"] == "stopped"
    assert db.get(ForgeGoal, "original").status == "active"


def test_abandoned_claim_cannot_be_overwritten(tmp_path, monkeypatch):
    monkeypatch.setattr(pge_launcher, "RUN_DIR", tmp_path)
    monkeypatch.setattr(pge_launcher, "RUN_STATE", tmp_path / "runs.json")
    monkeypatch.setattr(pge_launcher, "_persist_lifecycle", lambda *a: pytest.fail("stale update"))
    pge_launcher.save_run_state({"p": {"run_id": "r", "goal_id": "old", "status": "abandoned"}})
    assert not pge_launcher.update_run("p", "r", status="failed")
    assert not pge_launcher.increment_run_metric("p", "r", "token_cost", 1)

def test_actual_runner_rejects_forged_legacy_or_cross_goal_run_args(tmp_path):
    home = tmp_path / "home"
    run_dir = home / "logs" / "pge_runs"
    run_dir.mkdir(parents=True)
    import json

    run_id = str(uuid.uuid4())
    manifest = run_dir / "runs.json"
    original = json.dumps({"p": {"run_id": run_id, "project_id": "p", "goal_id": "bound",
                                  "status": "running"}})
    manifest.write_text(original)
    from sqlalchemy import create_engine

    from forge_pge.app.database import Base
    url = f"sqlite:///{tmp_path / 'sentinel.db'}"
    engine = create_engine(url)
    for table in Base.metadata.tables.values():
        table.indexes = {ix for ix in table.indexes if "tsvector" not in (ix.name or "")}
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    with sessions() as db:
        db.add(ForgeProject(id="p", name="p"))
        db.add_all([ForgeGoal(id="bound", project_id="p", title="bound", status="active"),
                    ForgeGoal(id="different", project_id="p", title="different", status="active")])
        db.commit()
    env = {**os.environ, "FORGE_HOME": str(home), "DATABASE_URL": url}
    cmd = [sys.executable, "-m", "forge_pge.run_pge", "--project", "p"]
    for args in (["--run-id", run_id],
                 ["--run-id", str(uuid.uuid4()), "--goal-id", "bound"],
                 ["--run-id", run_id, "--goal-id", "different"]):
        result = subprocess.run([*cmd, *args], env=env, capture_output=True, text=True, timeout=25)
        assert result.returncode != 0
        assert "Run ID and goal ID must match" in result.stderr
        assert manifest.read_text() == original
    with sessions() as db:
        assert [(g.id, g.status) for g in db.query(ForgeGoal).order_by(ForgeGoal.id)] == [
            ("bound", "active"), ("different", "active")]
        assert db.query(ForgeTask).count() == 0
