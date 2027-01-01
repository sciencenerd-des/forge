import subprocess
from uuid import uuid4

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from forge_pge.control_plane import repo_watch_store
from forge_pge.control_plane.repo_watch import check_checkout


def test_real_checkout_and_receipt_survive_session_restart(tmp_path, monkeypatch):
    repo = tmp_path / "local"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()

    git("init")
    assert check_checkout(str(repo))["status"] == "blocked"
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "--allow-empty", "-m", "fixture")
    first_pin = git("rev-parse", "HEAD")
    monkeypatch.chdir(repo)
    for missing_path in (None, "", " "):
        missing = check_checkout(missing_path)
        assert missing["status"] == "blocked"
        assert missing["commit"] is None
        assert missing["checks"] == []
    database = "sqlite:///" + str(tmp_path / "watch.db")
    engine = create_engine(database)
    repo_watch_store.Base.metadata.create_all(engine, tables=[repo_watch_store.WatchReceipt.__table__])
    monkeypatch.setattr(repo_watch_store, "SessionLocal", sessionmaker(bind=engine, expire_on_commit=False))
    occurrence = uuid4()
    first_receipt = repo_watch_store.record_check("test-project", occurrence, str(repo))
    assert first_receipt["status"] == "passed"
    assert first_receipt["commit"] == first_pin
    assert [item["exit_code"] for item in first_receipt["checks"]] == [0, 0]
    assert git("status", "--porcelain") == ""
    engine.dispose()
    restored_engine = create_engine(database)
    monkeypatch.setattr(
        repo_watch_store, "SessionLocal", sessionmaker(bind=restored_engine, expire_on_commit=False)
    )
    assert repo_watch_store.watch_receipts() == [first_receipt]
    assert repo_watch_store.record_check("test-project", occurrence, str(repo)) == first_receipt
    restored_engine.dispose()


def test_gitfile_checkout_is_not_followed(tmp_path):
    (tmp_path / ".git").write_text("gitdir: /does-not-exist\n")
    result = check_checkout(str(tmp_path))
    assert result["status"] == "blocked"
    assert result["commit"] is None
    assert result["checks"] == []


def test_gitfile_has_actionable_feedback_in_both_reviews(tmp_path, monkeypatch):
    import pytest

    from forge_pge.control_plane import pinned_sandbox, repo_watch, strata_batch, strata_review

    (tmp_path / ".git").write_text("gitdir: /private/never-follow\n")
    monkeypatch.setattr(repo_watch, "_git", lambda *_: pytest.fail("must not follow gitfiles"))
    result = check_checkout(str(tmp_path))
    assert result["status"] == "blocked"
    assert "worktree" in result["reason"] and "standalone" in result["reason"]
    assert "never-follow" not in result["reason"]
    options = dict(goal_id=str(uuid4()), run_id=str(uuid4()), goal="Review this file",
                   model="fixture-qwen", expires_at="2030-01-01T00:00:00+00:00",
                   endpoint_url="http://127.0.0.1:18500/v1")
    for review, paths in [(strata_review, {"target": "a.py"}), (strata_batch, {"targets": ["a.py", "b.py"]})]:
        with pytest.raises(pinned_sandbox.ScopeUnavailable) as error:
            review.prepare(str(tmp_path), **options, **paths)
        assert str(error.value) == result["reason"]


def test_symlink_not_misreported_as_worktree(tmp_path):
    target = tmp_path / "gitfile"
    target.write_text("gitdir: /private/never-follow\n")
    (tmp_path / ".git").symlink_to(target)
    result = check_checkout(str(tmp_path))
    assert result["status"] == "blocked" and result["checks"] == []
    assert "worktree" not in result["reason"]


def test_checkout_uses_single_lstat_and_handles_missing_or_file_path(tmp_path, monkeypatch):
    import os

    from forge_pge.control_plane import repo_watch

    regular = tmp_path / "file.txt"
    regular.write_text("not a directory\n")
    for candidate in (tmp_path, regular):
        result = check_checkout(str(candidate))
        assert result == {
            "status": "blocked",
            "reason": "Select a registered standalone Git checkout.",
            "commit": None,
            "checks": [],
        }

    git_path = tmp_path.resolve() / ".git"
    git_path.write_text("gitdir: /private/never-follow\n")
    lstat_calls = []
    stat_calls = []
    real_lstat = os.lstat
    real_stat = os.stat

    def counting_lstat(path, *args, **kwargs):
        if os.fspath(path) == os.fspath(git_path):
            lstat_calls.append(path)
        return real_lstat(path, *args, **kwargs)

    def counting_stat(path, *args, **kwargs):
        if os.fspath(path) == os.fspath(git_path):
            stat_calls.append(path)
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(repo_watch.os, "lstat", counting_lstat)
    monkeypatch.setattr(repo_watch.os, "stat", counting_stat)
    result = check_checkout(str(tmp_path))
    assert result["status"] == "blocked"
    assert result["reason"] == repo_watch.GITFILE_REASON
    assert len(lstat_calls) == 1
    assert stat_calls == []
