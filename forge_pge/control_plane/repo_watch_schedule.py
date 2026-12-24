"""Durable local daily Repo Watch schedules; no external scheduler required."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, time, timedelta
from uuid import NAMESPACE_URL, uuid4, uuid5
from zoneinfo import ZoneInfo

from sqlalchemy import String, select
from sqlalchemy.orm import Mapped, mapped_column

from .database import Base, SessionLocal
from .repo_watch_store import WatchReceipt, record_check

LOGGER = logging.getLogger(__name__)


class WatchSchedule(Base):
    __tablename__ = "repo_watch_schedules"
    project_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    revision: Mapped[str] = mapped_column(String(36))
    local_time: Mapped[str] = mapped_column(String(5))
    zone: Mapped[str] = mapped_column(String(128))
    enabled_since: Mapped[str] = mapped_column(String(40))

    def public(self) -> dict:
        return {
            "project_id": self.project_id, "local_time": self.local_time,
            "zone": self.zone, "enabled_since": self.enabled_since,
        }


def set_schedule(project_id: str, local_time: str, zone: str, now: datetime | None = None) -> dict:
    ZoneInfo(zone)
    time.fromisoformat(local_time)
    with SessionLocal() as db:
        row = db.get(WatchSchedule, project_id)
        if row is not None and row.local_time == local_time and row.zone == zone:
            return row.public()
        if row is None:
            row = WatchSchedule(project_id=project_id)
            db.add(row)
        row.revision = str(uuid4())
        row.local_time = local_time
        row.zone = zone
        row.enabled_since = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
        db.commit()
        return row.public()


def schedules() -> list[dict]:
    with SessionLocal() as db:
        return [row.public() for row in db.scalars(select(WatchSchedule))]


def remove_schedule(project_id: str) -> None:
    with SessionLocal() as db:
        row = db.get(WatchSchedule, project_id)
        if row is not None:
            db.delete(row)
            db.commit()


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
            occurrence = uuid5(NAMESPACE_URL, f"forge.repo-watch/{row.revision}/{due.isoformat()}")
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
            # Re-verify the schedule revision right before recording in case it changed mid-poll.
            with SessionLocal() as db:
                current = db.get(WatchSchedule, row.project_id)
                if current is None or current.revision != row.revision:
                    continue
                exists = db.get(WatchReceipt, str(occurrence)) is not None
            if not exists:
                record_check(
                    row.project_id, occurrence, project_checkout(row.project_id),
                    scheduled_for=due,
                    observed_at=now,
                )
        except Exception:
            # The loop is best effort and must not die on a single row or DB blip.
            LOGGER.warning("Repo Watch skipped an unverified schedule occurrence")
