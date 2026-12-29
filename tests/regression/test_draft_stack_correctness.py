"""Regression tests for High-severity correctness fixes across draft PRs #23-#34."""
from __future__ import annotations

import hashlib
import io
import json
import subprocess
import tarfile
import threading
import uuid
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from forge_pge import pge_launcher
from forge_pge.control_plane import (
    coding_goal,
    pinned_sandbox,
    repo_watch_store,
    review_artifact,
)
from forge_pge.control_plane.database import Base
from forge_pge.forge_runtime import local_provider


def _tar_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.mode = 0o644
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _review_scope() -> dict:
    return {
        "run_id": str(uuid.uuid4()),
        "checkout": "/tmp/repo",
        "path": "app.py",
        "commit": "a" * 40,
        "archive_sha256": "0" * 64,
        "archive_bytes": 100,
        "image_id": "sha256:" + "b" * 64,
        "attempt": 1,
        "candidate_sha256": "d" * 64,
        "coding": {"target": "app.py"},
    }


def test_run_review_tests_cleans_up_on_observe_mismatch():
    cid = "c" * 64
    cleaned: list[str] = []
    created = subprocess.CompletedProcess([], 0, stdout=cid + "\n", stderr="")
    with (
        patch.object(pinned_sandbox, "docker_base", return_value=["docker"]),
        patch.object(review_artifact.subprocess, "run", return_value=created),
        patch.object(review_artifact, "_observe", return_value="e" * 64),
        patch.object(review_artifact, "_cleanup", side_effect=lambda *a: cleaned.append(a[-1]) or True),
    ):
        with pytest.raises(review_artifact.ReviewBlocked, match="identity unconfirmed"):
            review_artifact.run_review_tests(_review_scope(), b"cand", lambda: None)
    assert cleaned == [cid]


def test_run_review_tests_preserves_stopped_when_cleanup_fails():
    cid = "c" * 64
    created = subprocess.CompletedProcess([], 0, stdout=cid + "\n", stderr="")
    with (
        patch.object(pinned_sandbox, "docker_base", return_value=["docker"]),
        patch.object(review_artifact.subprocess, "run", return_value=created),
        patch.object(review_artifact, "_observe", return_value=cid),
        patch.object(review_artifact, "_isolation_verified", return_value=True),
        patch.object(pinned_sandbox, "_bounded_container", side_effect=coding_goal.Stopped()),
        patch.object(review_artifact, "_cleanup", return_value=False),
    ):
        with pytest.raises(coding_goal.Stopped):
            review_artifact.run_review_tests(_review_scope(), b"cand", lambda: None)


def test_run_text_review_handles_non_ascii_digest_and_preserves_fixed_reason():
    res = review_artifact.run_text_review(_review_scope(), "not-ascii-é", b"x = 1\n")
    assert res["status"] == "blocked"
    assert res["reason"] == "Review approval digest mismatch"

    scope = _review_scope()
    valid_digest = review_artifact.digest(scope)
    with patch.object(review_artifact, "_prepare", side_effect=review_artifact.ReviewBlocked("Exact safe reason")):
        res2 = review_artifact.run_text_review(scope, valid_digest, b"x = 1\n")
    assert res2["status"] == "blocked"
    assert res2["reason"] == "Exact safe reason"


def test_coding_goal_allows_syntax_exit_86_and_rejects_raw_pytest_exit_2_and_3():
    baseline = _tar_bytes({"app.py": b"x = 1\n"})
    files = {"app.py": (b"def broken(:\n", 0o644)}
    scope = {
        "commit": "a" * 40,
        "archive_sha256": hashlib.sha256(baseline).hexdigest(),
        "archive_bytes": len(baseline),
        "image_id": "sha256:" + "b" * 64,
        "coding": {"run_id": str(uuid.uuid4()), "target": "app.py"},
    }
    with patch.object(
        review_artifact, "run_review_tests",
        return_value=(review_artifact.CANDIDATE_SYNTAX_EXIT, b"FORGE_CODING_SYNTAX_ERROR=1:12\n", "c" * 64),
    ):
        evidence = coding_goal._test(scope, baseline, files, "d" * 64, 1, lambda: None)
    assert evidence.exit_code == review_artifact.CANDIDATE_SYNTAX_EXIT
    assert evidence.syntax == {"path": "app.py", "line": 1, "column": 12}
    assert evidence.patch is None

    for bad_exit in (2, 3):
        with patch.object(
            review_artifact, "run_review_tests",
            return_value=(bad_exit, f"FORGE_PINNED_PYTEST_EXIT={bad_exit}\n".encode(), "c" * 64),
        ):
            with pytest.raises(coding_goal.Rejected):
                coding_goal._test(scope, baseline, files, "d" * 64, 1, lambda: None)


def test_abandon_bound_run_seals_corrupt_claim_and_finalize_keeps_terminal(tmp_path, monkeypatch):
    monkeypatch.setattr(pge_launcher, "RUN_DIR", tmp_path)
    monkeypatch.setattr(pge_launcher, "RUN_STATE", tmp_path / "runs.json")
    monkeypatch.setattr(pge_launcher, "_persist_lifecycle", lambda *a: None)
    run_id = str(uuid.uuid4())
    pge_launcher.save_run_state({"p": {"run_id": run_id, "project_id": "p", "goal_id": "g", "status": "unknown"}})
    claim_path = pge_launcher._claim_path(run_id)
    claim_path.write_text("{truncated", encoding="utf-8")

    abandoned = pge_launcher.abandon_bound_run("p", run_id)
    assert abandoned["status"] == "abandoned"
    assert json.loads(claim_path.read_text(encoding="utf-8")) == {
        "run_id": run_id, "project_id": "p", "goal_id": "g",
    }
    assert not pge_launcher.finalize_run(
        "p", run_id, decision="complete", exit_code=0, finished_at="2026-12-24T00:00:00+00:00",
    )
    assert pge_launcher.load_run_state()["p"]["status"] == "abandoned"


def test_launch_pge_replay_rejects_blocked_as_success_and_wrong_run_id(tmp_path, monkeypatch):
    monkeypatch.setattr(pge_launcher, "RUN_DIR", tmp_path)
    monkeypatch.setattr(pge_launcher, "RUN_STATE", tmp_path / "runs.json")
    monkeypatch.setattr(pge_launcher, "_persist_lifecycle", lambda *a: None)
    run_id = str(uuid.uuid4())
    pge_launcher.save_run_state({"p": {"run_id": run_id, "project_id": "p", "goal_id": "g", "status": "blocked"}})
    pge_launcher._write_claim_exclusive(
        pge_launcher._claim_path(run_id),
        {"run_id": run_id, "project_id": "p", "goal_id": "g"},
    )
    replay = pge_launcher.launch_pge("p", "test", goal_id="g", run_id=run_id)
    assert replay["replayed"] and replay["status"] == "error" and replay["run_status"] == "blocked"

    pge_launcher._replace_claim(
        pge_launcher._claim_path(run_id),
        {"run_id": str(uuid.uuid4()), "project_id": "p", "goal_id": "g"},
    )
    bad = pge_launcher.launch_pge("p", "test", goal_id="g", run_id=run_id)
    assert bad["status"] == "error" and "another goal" in bad["message"]


def test_record_check_runs_git_outside_db_write_lock(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'watch.db'}", connect_args={"timeout": 0.5})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    occ = uuid.uuid4()

    def concurrent_check(_repo_path):
        # Writing from a second SQLite connection succeeds only if no write lock is held.
        with Session() as writer:
            writer.add(repo_watch_store.WatchReceipt(
                id=str(uuid.uuid4()), project_id="other", created_at="2026-12-24T00:00:00+00:00",
                result={"status": "passed"},
            ))
            writer.commit()
        return {"status": "passed", "commit": "a" * 40, "checks": []}

    with (
        patch.object(repo_watch_store, "SessionLocal", Session),
        patch.object(repo_watch_store, "check_checkout", side_effect=concurrent_check),
    ):
        receipt = repo_watch_store.record_check("p1", occ, "/tmp/repo")
    assert receipt["status"] == "passed"


def test_bind_local_provider_does_not_hold_lock_across_verify_model():
    entered = threading.Event()
    release = threading.Event()

    class SlowProvider:
        model_id = "slow-model"

        def verify_model(self, *, require_loaded=False):
            entered.set()
            release.wait(timeout=2)
            return True

    errors: list[str] = []

    def first():
        with local_provider.bind_local_provider(SlowProvider()):
            pass

    t = threading.Thread(target=first)
    t.start()
    assert entered.wait(timeout=1)
    try:
        assert local_provider.active_local_provider() is None
        with pytest.raises(local_provider.LocalProviderError, match="already bound"):
            with local_provider.bind_local_provider(SlowProvider()):
                errors.append("should not enter")
    finally:
        release.set()
        t.join(timeout=2)
    assert not errors
    assert local_provider.active_local_provider() is None


def test_close_process_closes_stdout_even_when_stdin_close_fails():
    from forge_pge.control_plane import pinned_sandbox

    closed: list[str] = []

    class Stream:
        def __init__(self, name, fail=False):
            self.name = name
            self.fail = fail

        def close(self):
            closed.append(self.name)
            if self.fail:
                raise OSError("broken pipe")

    class Proc:
        stdin = Stream("stdin", fail=True)
        stdout = Stream("stdout")

        def poll(self):
            return 0

    pinned_sandbox._close_process(Proc())
    assert closed == ["stdin", "stdout"]


def test_budget_provider_guard_preserves_http_error_after_deadline():
    import time as _time

    from forge_pge.control_plane import coding_goal

    class Socket:
        def shutdown(self, _how):
            pass

    class Connection:
        sock = Socket()

        def connect(self):
            pass

    provider = coding_goal.BudgetProvider("m", "k", 1, None, lambda: None)
    with pytest.raises(local_provider.LocalProviderHTTPError) as exc:
        with provider._guard(Connection()):
            _time.sleep(1.2)
            raise local_provider.LocalProviderHTTPError(503)
    assert exc.value.status == 503


def test_desktop_main_refuses_cwd_mismatch(tmp_path, monkeypatch):
    from forge_pge.control_plane import desktop

    home = tmp_path / "home"
    other = tmp_path / "other"
    home.mkdir()
    other.mkdir()
    monkeypatch.setenv("FORGE_CONTROL_TOKEN", "ab" * 32)
    monkeypatch.setenv("FORGE_HOME", str(home))
    monkeypatch.chdir(other)
    with pytest.raises(SystemExit, match="FORGE_HOME"):
        desktop.main()
