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
