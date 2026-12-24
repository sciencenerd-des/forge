from datetime import UTC, datetime

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from forge_pge.control_plane import repo_watch_schedule as schedule
from forge_pge.control_plane import repo_watch_store as store


def utc(day, hour, minute=0):
    return datetime(2027, 1, day, hour, minute, tzinfo=UTC)


def test_latest_due_never_backfills_before_enable():
    assert schedule.latest_due("09:00", "Asia/Kolkata", utc(1, 4), utc(1, 5)) is None
    assert schedule.latest_due("09:00", "Asia/Kolkata", utc(1, 4), utc(3, 7)) == utc(3, 3, 30)


def test_dst_gap_and_fold():
    assert schedule.latest_due(
        "02:30", "America/New_York",
        datetime(2027, 3, 1, tzinfo=UTC), datetime(2027, 3, 14, 9, tzinfo=UTC),
    ) == datetime(2027, 3, 14, 7, 30, tzinfo=UTC)
    assert schedule.latest_due(
        "01:30", "America/New_York",
        datetime(2027, 11, 1, tzinfo=UTC), datetime(2027, 11, 7, 8, tzinfo=UTC),
    ) == datetime(2027, 11, 7, 5, 30, tzinfo=UTC)


def test_deferred_check_is_written_once_across_worker_restart(tmp_path, monkeypatch):
    database = "sqlite:///" + str(tmp_path / "schedule.db")
    engine = create_engine(database)
    schedule.Base.metadata.create_all(engine, tables=[
        schedule.WatchSchedule.__table__, store.WatchReceipt.__table__,
    ])

    def bind(engine):
        factory = sessionmaker(bind=engine, expire_on_commit=False)
        monkeypatch.setattr(schedule, "SessionLocal", factory)
        monkeypatch.setattr(store, "SessionLocal", factory)

    bind(engine)
    monkeypatch.setattr(schedule, "project_checkout", lambda project_id: None)
    schedule.set_schedule("project", "09:00", "Asia/Kolkata", now=utc(1, 4))
    assert schedule.set_schedule("project", "09:00", "Asia/Kolkata", now=utc(3, 4))[
        "enabled_since"
    ] == utc(1, 4).isoformat()
    schedule.run_due_once(utc(3, 5))
    engine.dispose()
    restarted = create_engine(database)
    bind(restarted)
    schedule.run_due_once(utc(3, 6))
    rows = store.watch_receipts()
    assert len(rows) == 1
    assert rows[0]["scheduled_for"] == utc(3, 3, 30).isoformat()
    assert rows[0]["status"] == "blocked"
    assert rows[0]["commit"] is None
    assert rows[0]["checks"] == []
    assert rows[0]["deferred"] is True
    schedule.remove_schedule("project")
    schedule.run_due_once(utc(4, 5))
    assert store.watch_receipts() == rows
    restarted.dispose()
