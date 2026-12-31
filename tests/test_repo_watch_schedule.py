from datetime import UTC, datetime

import pytest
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
        schedule.WatchSchedule.__table__, schedule.PausedSchedule.__table__, store.WatchReceipt.__table__,
    ])

    def bind(engine):
        factory = sessionmaker(bind=engine, expire_on_commit=False)
        monkeypatch.setattr(schedule, "SessionLocal", factory)
        monkeypatch.setattr(store, "SessionLocal", factory)

    bind(engine)
    monkeypatch.setattr(schedule, "project_checkout", lambda project_id: None)
    plan = schedule.set_schedule("project", "09:00", "Asia/Kolkata", now=utc(1, 4))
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
    schedule.remove_schedule("project", plan["revision"])
    schedule.run_due_once(utc(4, 5))
    assert store.watch_receipts() == rows
    restarted.dispose()


def _database(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///" + str(tmp_path / "routine.db"))
    schedule.Base.metadata.create_all(engine, tables=[
        schedule.WatchSchedule.__table__, schedule.PausedSchedule.__table__, store.WatchReceipt.__table__,
    ])
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(schedule, "SessionLocal", factory)
    monkeypatch.setattr(store, "SessionLocal", factory)
    return engine


def test_visible_routine_recovery_and_disable(tmp_path, monkeypatch):
    import subprocess

    engine = _database(tmp_path, monkeypatch)
    repo = tmp_path / "checkout"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
                    "commit", "-qm", "test", "--allow-empty"], cwd=repo, check=True)
    monkeypatch.setattr(schedule, "project_checkout", lambda _: str(repo))

    def activity(clock):
        return schedule.schedules(clock)[0]["activity"]

    schedule.set_schedule("p", "09:00", "Asia/Kolkata", now=utc(1, 4))
    assert activity(utc(1, 4)) == {"state": "scheduled", "next_at": utc(2, 3, 30).isoformat()}
    assert activity(utc(4, 3, 31))["deferred"] is False
    assert activity(utc(4, 5)) == {
        "state": "pending", "scheduled_for": utc(4, 3, 30).isoformat(),
        "next_at": utc(5, 3, 30).isoformat(), "deferred": True,
    }
    assert not store.watch_receipts()
    schedule.run_due_once(utc(4, 5))
    result = activity(utc(4, 5))
    assert result["state"] == "passed" and result["deferred"]
    assert result["observed_at"] == utc(4, 5).isoformat()
    assert result["scheduled_for"] == utc(4, 3, 30).isoformat()
    for _ in range(2):
        engine.dispose()
        engine = _database(tmp_path, monkeypatch)
        schedule.run_due_once(utc(4, 6))
        assert activity(utc(4, 6)) == result
        assert [r["id"] for r in store.watch_receipts()] == [result["receipt_id"]]
    schedule.remove_schedule("p", schedule.schedules(utc(4, 6))[0]["revision"])
    schedule.run_due_once(utc(5, 6))
    assert schedule.schedules(utc(5, 6)) == []
    assert len(store.watch_receipts()) == 1
    schedule.set_schedule("p", "09:00", "Asia/Kolkata", now=utc(5, 6))
    assert activity(utc(5, 6))["state"] == "scheduled"
    monkeypatch.setattr(schedule, "project_checkout", lambda _: None)
    schedule.run_due_once(utc(6, 3, 30))
    blocked = activity(utc(6, 7))
    assert blocked["state"] == "blocked" and blocked["reason"]
    assert blocked["deferred"] is False and blocked["receipt_id"] != result["receipt_id"]
    engine.dispose()


def test_schedule_changed_while_resolving_checkout(tmp_path, monkeypatch):
    engine = _database(tmp_path, monkeypatch)
    for edit in (True, False):
        plan = schedule.set_schedule("p", "09:00", "UTC", now=utc(1, 0))
        revision = plan["revision"]

        def resolve(project):
            if edit:
                schedule.set_schedule(project, "12:00", "UTC", now=utc(1, 10), expected_revision=revision)
            else:
                schedule.remove_schedule(project, revision)
            return None

        monkeypatch.setattr(schedule, "project_checkout", resolve)
        schedule.run_due_once(utc(1, 10))
        assert not store.watch_receipts()
        plans = schedule.schedules(utc(1, 10))
        if edit:
            assert plans[0]["activity"] == {"state": "scheduled", "next_at": utc(1, 12).isoformat()}
            schedule.remove_schedule("p", plans[0]["revision"])
        else:
            assert not plans
    engine.dispose()


def test_racing_read_only_polls_commit_one_receipt(tmp_path, monkeypatch, caplog):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    engine = _database(tmp_path, monkeypatch)
    gate = Barrier(2)
    monkeypatch.setattr(schedule, "project_checkout", lambda _: None)
    original = store.check_checkout

    def check(path):
        gate.wait(timeout=5)
        return original(path)

    monkeypatch.setattr(store, "check_checkout", check)
    schedule.set_schedule("p", "09:00", "UTC", now=utc(1, 0))
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(schedule.run_due_once, [utc(4, 10), utc(4, 10)]))
    assert not caplog.records
    rows = store.watch_receipts()
    assert len(rows) == 1
    a = schedule.schedules(utc(4, 10))[0]["activity"]
    assert a["receipt_id"] == rows[0]["id"] and a["state"] == "blocked" and a["deferred"]
    engine.dispose()


def test_next_slot_uses_schedule_timezone_and_dst(tmp_path, monkeypatch):
    engine = _database(tmp_path, monkeypatch)
    for now, local, expected in [
        (datetime(2027, 3, 14, 6, tzinfo=UTC), "02:30", datetime(2027, 3, 14, 7, 30, tzinfo=UTC)),
        (datetime(2027, 11, 7, 6, tzinfo=UTC), "01:30", datetime(2027, 11, 8, 6, 30, tzinfo=UTC)),
    ]:
        prior = schedule.schedules(now)
        schedule.set_schedule("p", local, "America/New_York", now=now,
                              expected_revision=prior[0]["revision"] if prior else None)
        assert schedule.schedules(now)[0]["activity"]["next_at"] == expected.isoformat()
    engine.dispose()


def test_activity_binds_to_exact_slot_even_beyond_history_window(tmp_path, monkeypatch):
    from uuid import uuid4

    engine = _database(tmp_path, monkeypatch)
    monkeypatch.setattr(schedule, "project_checkout", lambda _: None)
    schedule.set_schedule("p", "09:00", "UTC", now=utc(1, 0))
    schedule.run_due_once(utc(1, 9))
    receipt = store.watch_receipts()[0]
    with store.SessionLocal() as db:
        # Old receipts have no poll timestamp. Do not invent one.
        saved = db.get(store.WatchReceipt, receipt["id"])
        saved.result = {k: v for k, v in saved.result.items() if k != "observed_at"}
        for _ in range(101):
            db.add(store.WatchReceipt(id=str(uuid4()), project_id="p",
                                      created_at="2099-01-01T00:00:00+00:00",
                                      result={"status": "passed"}))
        db.commit()
    assert receipt["id"] not in [r["id"] for r in store.watch_receipts()]
    activity = schedule.schedules(utc(1, 10))[0]["activity"]
    assert activity["observed_at"] is None and activity["state"] == "blocked"
    assert activity["receipt_id"] == receipt["id"]
    with store.SessionLocal() as db:
        saved = db.get(store.WatchReceipt, receipt["id"])
        saved.project_id = "other"
        db.commit()
    assert schedule.schedules(utc(1, 10))[0]["activity"]["state"] == "unavailable"
    engine.dispose()


def test_pause_survives_restart_and_resume_skips_missed_slots(tmp_path, monkeypatch):
    engine = _database(tmp_path, monkeypatch)
    lookups = []
    monkeypatch.setattr(schedule, "project_checkout", lambda project: lookups.append(project))
    plan = schedule.set_schedule("p", "09:00", "Asia/Kolkata", utc(1, 1))
    schedule.run_due_once(utc(1, 4))
    receipt = store.watch_receipts()
    assert len(receipt) == 1
    paused = schedule.change_pause("p", plan["revision"], True, utc(1, 5))
    engine.dispose()
    engine = _database(tmp_path, monkeypatch)
    schedule.run_due_once(utc(8, 5))
    assert schedule.schedules(utc(8, 5)) == [{**paused, "activity": {"state": "paused"}}]
    assert lookups == ["p"]
    with schedule.SessionLocal() as db:
        assert db.get(schedule.WatchSchedule, "p") is None
    resumed = schedule.change_pause("p", paused["revision"], False, utc(8, 6))
    assert resumed["local_time"] == "09:00" and resumed["zone"] == "Asia/Kolkata"
    assert resumed["enabled_since"] == utc(8, 6).isoformat()
    assert len({row["revision"] for row in [plan, paused, resumed]}) == 3
    schedule.run_due_once(utc(8, 7))
    assert store.watch_receipts() == receipt
    assert schedule.schedules(utc(8, 7))[0]["activity"]["next_at"] == utc(9, 3, 30).isoformat()
    schedule.run_due_once(utc(9, 3, 30))
    schedule.run_due_once(utc(9, 4))
    assert lookups == ["p", "p"]
    assert len(store.watch_receipts()) == 2
    engine.dispose()


def test_pause_during_checkout_and_stale_requests_fail_closed(tmp_path, monkeypatch):
    engine = _database(tmp_path, monkeypatch)
    plan = schedule.set_schedule("p", "09:00", "UTC", utc(1, 0))

    def interrupt(project):
        schedule.change_pause(project, plan["revision"], True, utc(1, 10))

    monkeypatch.setattr(schedule, "project_checkout", interrupt)
    schedule.run_due_once(utc(1, 10))
    assert not store.watch_receipts()
    paused = schedule.schedules(utc(1, 11))[0]
    for revision in (None, paused["revision"], plan["revision"]):
        with pytest.raises(schedule.ScheduleConflict):
            schedule.set_schedule("p", "12:00", "UTC", utc(1, 11), expected_revision=revision)
    with pytest.raises(schedule.ScheduleConflict):
        schedule.remove_schedule("p", plan["revision"])
    schedule.remove_schedule("p", paused["revision"])
    with pytest.raises(schedule.ScheduleConflict):
        schedule.change_pause("p", paused["revision"], False)
    with pytest.raises(schedule.ScheduleConflict):
        schedule.set_schedule("p", "09:00", "UTC", expected_revision=plan["revision"])
    assert schedule.schedules() == []
    engine.dispose()


def test_concurrent_edit_and_pause_have_one_winner(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    engine = _database(tmp_path, monkeypatch)
    revision = schedule.set_schedule("p", "09:00", "UTC", utc(1, 0))["revision"]
    barrier = Barrier(2)

    def submit(edit):
        barrier.wait(timeout=5)
        try:
            if edit:
                return schedule.set_schedule("p", "11:00", "UTC", utc(1, 1),
                                             expected_revision=revision)["revision"]
            return schedule.change_pause("p", revision, True, utc(1, 1))["revision"]
        except schedule.ScheduleConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, [True, False]))
    plans = schedule.schedules(utc(1, 2))
    assert len(plans) == 1
    assert [r for r in results if r] == [plans[0]["revision"]]
    assert bool(plans[0]["paused_at"]) == bool(results[1])
    engine.dispose()
