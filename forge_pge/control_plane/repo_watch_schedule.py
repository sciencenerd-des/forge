"""Durable local daily Repo Watch schedules; no external scheduler required."""

from __future__ import annotations

import logging
from contextlib import contextmanager
from datetime import UTC, datetime, time, timedelta
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import String, literal, select, text, union_all
from sqlalchemy.orm import Mapped, mapped_column

from .database import Base, SessionLocal
from .repo_watch_store import WatchReceipt, record_check

LOGGER = logging.getLogger(__name__)


class ScheduleFields:
    project_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    revision: Mapped[str] = mapped_column(String(36))
    local_time: Mapped[str] = mapped_column(String(5))
    zone: Mapped[str] = mapped_column(String(128))
    enabled_since: Mapped[str] = mapped_column(String(40))

    def public(self) -> dict:
        return {
            "project_id": self.project_id, "revision": self.revision, "local_time": self.local_time,
            "zone": self.zone, "enabled_since": self.enabled_since,
        }


class WatchSchedule(ScheduleFields, Base):
    __tablename__ = "repo_watch_schedules"


class PausedSchedule(ScheduleFields, Base):
    # Keep paused rows out of the runnable set, including for older readers.
    __tablename__ = "repo_watch_paused"
    paused_at: Mapped[str] = mapped_column(String(40))


class ScheduleConflict(Exception):
    pass


@contextmanager
def _writer(project_id: str):
    """Serialize transitions even when the active row doesn't exist. No Git I/O."""
    with SessionLocal.begin() as db:
        dialect = db.get_bind().dialect.name
        if dialect == "sqlite":
            db.execute(text("BEGIN IMMEDIATE"))
        elif dialect == "postgresql":
            db.execute(text("SELECT pg_advisory_xact_lock(72361, hashtext(:project))"),
                       {"project": project_id})
        else:
            raise RuntimeError("Unsupported schedule database")
        active = db.get(WatchSchedule, project_id)
        paused = db.get(PausedSchedule, project_id)
        if active and paused:
            raise ScheduleConflict
        yield db, active, paused


def set_schedule(project_id: str, local_time: str, zone: str, now: datetime | None = None,
                 *, expected_revision: str | None = None) -> dict:
    ZoneInfo(zone)
    time.fromisoformat(local_time)
    with _writer(project_id) as (db, row, paused):
        if paused or (expected_revision is not None and (not row or row.revision != expected_revision)):
            raise ScheduleConflict
        if row is not None and row.local_time == local_time and row.zone == zone:
            return row.public()
        if row is None:
            row = WatchSchedule(project_id=project_id)
            db.add(row)
        elif expected_revision is None:
            raise ScheduleConflict
        row.revision = str(uuid4())
        row.local_time = local_time
        row.zone = zone
        row.enabled_since = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
        return row.public()


def change_pause(project_id: str, expected_revision: str, pause: bool,
                 now: datetime | None = None) -> dict:
    with _writer(project_id) as (db, active, paused):
        source = active if pause else paused
        if source is None or source.revision != expected_revision:
            raise ScheduleConflict
        stamp = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
        values = dict(source.public(), revision=str(uuid4()))
        if pause:
            target = PausedSchedule(**values, paused_at=stamp)
        else:
            ZoneInfo(source.zone)
            time.fromisoformat(source.local_time)
            target = WatchSchedule(**dict(values, enabled_since=stamp))
        db.delete(source)
        db.add(target)
        return {**target.public(), "paused_at": stamp if pause else None}


def remove_schedule(project_id: str, expected_revision: str) -> None:
    with _writer(project_id) as (db, active, paused):
        row = active or paused
        if not row or row.revision != expected_revision:
            raise ScheduleConflict
        db.delete(row)


def _occurrence(row: WatchSchedule, due: datetime) -> UUID:
    return uuid5(NAMESPACE_URL, f"forge.repo-watch/{row.revision}/{due.isoformat()}")


def _next_slot(row: WatchSchedule, now: datetime) -> datetime:
    # Construct in wall time, not by adding 24 hours to a UTC instant.
    tz = ZoneInfo(row.zone)
    wall = time.fromisoformat(row.local_time)
    day = now.astimezone(tz).date()
    candidate = datetime.combine(day, wall, tzinfo=tz).astimezone(UTC)
    if candidate <= now:
        candidate = datetime.combine(day + timedelta(days=1), wall, tzinfo=tz).astimezone(UTC)
    return candidate


def schedules(now: datetime | None = None) -> list[dict]:
    """Project the latest eligible slot without running Git or inferring a dispatch."""
    now = now or datetime.now(UTC)
    with SessionLocal() as db:
        plans = []
        due_slots = {}
        # One statement so a move cannot temporarily hide or duplicate a project.
        def fields(cls):
            return cls.project_id, cls.revision, cls.local_time, cls.zone, cls.enabled_since

        listing = union_all(
            select(*fields(WatchSchedule), literal(None).label("paused_at")),
            select(*fields(PausedSchedule), PausedSchedule.paused_at),
        )
        for row in db.execute(listing):
            plan = dict(row._mapping)
            plans.append(plan)
            if row.paused_at is not None:
                plan["activity"] = {"state": "paused"}
                continue
            try:
                enabled = datetime.fromisoformat(row.enabled_since)
                due = latest_due(row.local_time, row.zone, enabled, now)
                next_at = _next_slot(row, max(now, enabled - timedelta(microseconds=1)))
            except (ValueError, TypeError, ZoneInfoNotFoundError, OverflowError):
                plan["activity"] = {"state": "unavailable"}
                continue
            activity = {"state": "scheduled", "next_at": next_at.isoformat()}
            plan["activity"] = activity
            if due is not None:
                activity.update(state="pending", scheduled_for=due.isoformat(),
                                deferred=now - due > timedelta(seconds=60))
                due_slots[str(_occurrence(row, due))] = (row.project_id, activity)
        if due_slots:
            # Not the global last-100 history: unrelated manual runs cannot hide this slot.
            for receipt in db.scalars(select(WatchReceipt).where(WatchReceipt.id.in_(list(due_slots)))):
                project, activity = due_slots[receipt.id]
                result = receipt.result
                if (receipt.project_id != project
                        or result.get("scheduled_for") != activity["scheduled_for"]
                        or result.get("status") not in ("passed", "failed", "blocked")):
                    activity.update(state="unavailable")
                    continue
                activity.update(state=result["status"], receipt_id=receipt.id,
                                recorded_at=receipt.created_at, observed_at=result.get("observed_at"),
                                deferred=result.get("deferred"), reason=result.get("reason"))
        return plans


def latest_due(local_time: str, zone: str, enabled_since: datetime, now: datetime) -> datetime | None:
    """Use first fold for repeats, shift forward across gaps, and never backfill a backlog."""
    tz = ZoneInfo(zone)
    wall_clock = time.fromisoformat(local_time)
    today = now.astimezone(tz).date()
    candidate = datetime.combine(today, wall_clock, tzinfo=tz).astimezone(UTC)
    if candidate > now:
        candidate = datetime.combine(today - timedelta(days=1), wall_clock, tzinfo=tz).astimezone(UTC)
    if candidate < enabled_since or candidate > now:
        return None
    return candidate


def project_checkout(project_id: str) -> str | None:
    from forge_pge.app.database import SessionLocal as ProjectSession
    from forge_pge.app.models import ForgeProject

    with ProjectSession() as db:
        row = db.get(ForgeProject, project_id)
        return row.repo_path if row is not None and row.repo_path else None


def run_due_once(now: datetime | None = None) -> None:
    now = now or datetime.now(UTC)
    with SessionLocal() as db:
        plan = db.scalars(select(WatchSchedule)).all()
    candidates = []
    for row in plan:
        try:
            due = latest_due(row.local_time, row.zone, datetime.fromisoformat(row.enabled_since), now)
            if due is None:
                continue
            occurrence = _occurrence(row, due)
            candidates.append((row, due, occurrence))
        except Exception:
            LOGGER.warning("Repo Watch skipped an unverified schedule occurrence")
    if not candidates:
        return
    # Batch-check already-recorded occurrences to keep idle polls O(1) queries.
    occurrence_ids = [str(occ) for _, _, occ in candidates]
    with SessionLocal() as db:
        existing_ids = set(db.scalars(select(WatchReceipt.id).where(WatchReceipt.id.in_(occurrence_ids))))
    for row, due, occurrence in candidates:
        if str(occurrence) in existing_ids:
            continue
        try:
            # A pause/edit can commit while we resolve the project in the other DB.
            checkout = project_checkout(row.project_id)
            # This is the read-only handoff, not an exactly-once execution claim.
            with SessionLocal() as db:
                current = db.get(WatchSchedule, row.project_id)
                if current is None or current.revision != row.revision:
                    continue
                exists = db.get(WatchReceipt, str(occurrence)) is not None
            if not exists:
                record_check(
                    row.project_id, occurrence, checkout,
                    scheduled_for=due,
                    observed_at=now,
                )
        except Exception:
            # The loop is best effort and must not die on a single row or DB blip.
            LOGGER.warning("Repo Watch skipped an unverified schedule occurrence")
