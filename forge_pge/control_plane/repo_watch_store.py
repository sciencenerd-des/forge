"""Internal, single-operator Repo Watch receipt persistence."""

from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import JSON, String, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column

from .database import Base, SessionLocal
from .repo_watch import check_checkout


class WatchReceipt(Base):
    __tablename__ = "repo_watch_receipts"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), index=True)
    created_at: Mapped[str] = mapped_column(String(40))
    result: Mapped[dict] = mapped_column(JSON)

    def public(self) -> dict:
        return {
            "id": self.id, "project_id": self.project_id,
            "created_at": self.created_at, **self.result,
        }


def watch_receipts() -> list[dict]:
    with SessionLocal() as db:
        q = select(WatchReceipt).order_by(WatchReceipt.created_at.desc()).limit(100)
        return [item.public() for item in db.scalars(q)]


def record_check(
    project_id: str, occurrence: UUID, repo_path: str, *,
    scheduled_for: datetime | None = None, observed_at: datetime | None = None,
) -> dict:
    """Deduplicate one occurrence and commit its receipt atomically."""
    key = str(occurrence)
    with SessionLocal() as db:
        existing = db.get(WatchReceipt, key)
        if existing is not None:
            if existing.project_id != project_id:
                raise ValueError("Occurrence ID already belongs to a different project")
            return existing.public()
        row = WatchReceipt(
            id=key, project_id=project_id, created_at=datetime.now(UTC).isoformat(),
            result={},
        )
        db.add(row)
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            existing = db.get(WatchReceipt, key)
            if existing is None:
                raise
            if existing.project_id != project_id:
                raise ValueError("Occurrence ID already belongs to a different project") from None
            return existing.public()
        row.result = check_checkout(repo_path) if repo_path else {
            "status": "blocked", "reason": "The registered checkout is no longer available.",
            "commit": None, "checks": [],
        }
        if scheduled_for is not None:
            now = observed_at or datetime.now(UTC)
            row.result = {
                **row.result, "scheduled_for": scheduled_for.isoformat(),
                "deferred": now - scheduled_for > timedelta(seconds=60),
            }
        db.commit()
        return row.public()
