"""First local-only memory slice: explicitly authored, structured preferences.

Memory has no execution authority. No model prompts, automatic extraction,
free-form secrets, embedding cache or background re-import in this slice.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import CheckConstraint, Integer, String, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column

from . import inbox
from .database import Base

Key = Literal["export_format", "answer_length", "code_style", "language"]
Value = Literal["csv", "xlsx", "json", "markdown", "concise", "balanced", "detailed",
                "readable", "minimal", "english", "bengali", "hindi"]
VALUES: dict[str, set[str]] = {
    "export_format": {"csv", "xlsx", "json", "markdown"},
    "answer_length": {"concise", "balanced", "detailed"},
    "code_style": {"readable", "minimal"},
    "language": {"english", "bengali", "hindi"},
}

router = APIRouter(prefix="/memory/projects", tags=["private structured memory"])


class ProjectPreference(Base):
    __tablename__ = "desktop_project_preferences"
    project_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    key: Mapped[str] = mapped_column(String(32), primary_key=True)
    # A forgotten record retains only its version/time marker. It can never
    # supply a preference or revive an old selection.
    value: Mapped[str | None] = mapped_column(String(32))
    revision: Mapped[int] = mapped_column(Integer)
    updated_at: Mapped[str] = mapped_column(String(40))
    expires_at: Mapped[str | None] = mapped_column(String(40))
    __table_args__ = (CheckConstraint("revision >= 1", name="ck_preference_revision"),)


class PreferenceWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: Value
    expected_revision: int = Field(ge=0, le=2_147_483_646, strict=True)
    expires_in_days: int | None = Field(default=None, ge=1, le=365, strict=True)


class PreferenceOut(BaseModel):
    key: Key
    value: Value | None
    revision: int
    status: Literal["active", "expired", "forgotten"]
    source: Literal["manual_owner_selection"] = "manual_owner_selection"
    updated_at: str
    expires_at: str | None


class RecallReference(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: Key
    revision: int = Field(ge=1, le=2_147_483_647, strict=True)


def require_local(request: Request) -> None:
    local = r"(?:127[.]0[.]0[.]1|localhost|\[::1\])(?::[0-9]{1,5})?"
    origin = request.headers.get("origin")
    if (not request.client or request.client.host not in {"127.0.0.1", "::1"}
            or not re.fullmatch(local, request.headers.get("host", ""))
            or (origin is not None and not re.fullmatch("https?://" + local, origin))
            or request.headers.get("sec-fetch-site") not in (None, "same-origin")):
        raise HTTPException(403, "Local console required")


def require_project(db: Session, project_id: str) -> None:
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", project_id) or not inbox.project_checkout(project_id):
        raise HTTPException(404, "Registered project required")
    if not inbox.private_candidate_database(db):
        raise HTTPException(409, "Private local SQLite required for memory")


def public(row: ProjectPreference, stamp: str) -> dict:
    status = ("forgotten" if row.value is None else
              "expired" if row.expires_at is not None and row.expires_at <= stamp else "active")
    return {"key": row.key, "value": row.value if status == "active" else None,
            "revision": row.revision, "status": status, "source": "manual_owner_selection",
            "updated_at": row.updated_at, "expires_at": row.expires_at}


def list_preferences(db: Session, project_id: str) -> list[dict]:
    require_project(db, project_id)
    stamp = inbox.now()
    rows = db.scalars(select(ProjectPreference).where(ProjectPreference.project_id == project_id)
                      .order_by(ProjectPreference.key)).all()
    return [public(r, stamp) for r in rows]


def write(db: Session, project_id: str, key: Key, body: PreferenceWrite) -> dict:
    require_project(db, project_id)
    if body.value not in VALUES[key]:
        raise HTTPException(422, "Value is not valid for this preference")
    stamp = inbox.now()
    expiry = ((datetime.fromisoformat(stamp) + timedelta(days=body.expires_in_days))
              .isoformat(timespec="microseconds") if body.expires_in_days else None)
    values = {"value": body.value, "updated_at": stamp, "expires_at": expiry,
              "revision": body.expected_revision + 1}
    try:
        if body.expected_revision == 0:
            db.add(ProjectPreference(project_id=project_id, key=key, **values))
        else:
            changed = db.execute(update(ProjectPreference).where(
                ProjectPreference.project_id == project_id, ProjectPreference.key == key,
                ProjectPreference.revision == body.expected_revision).values(**values))
            if changed.rowcount != 1:
                db.rollback()
                raise HTTPException(409, "Preference revision changed")
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Preference revision changed") from None
    # Return the exact committed revision, not a later concurrent version.
    return {"key": key, **values, "status": "active", "source": "manual_owner_selection"}


def forget(db: Session, project_id: str, key: Key, expected_revision: int) -> dict:
    require_project(db, project_id)
    stamp = inbox.now()
    values = {"value": None, "expires_at": None, "updated_at": stamp, "revision": expected_revision + 1}
    changed = db.execute(update(ProjectPreference).where(
        ProjectPreference.project_id == project_id, ProjectPreference.key == key,
        ProjectPreference.revision == expected_revision, ProjectPreference.value.is_not(None)).values(**values))
    if changed.rowcount != 1:
        db.rollback()
        raise HTTPException(409, "Preference revision changed or already forgotten")
    db.commit()
    return {"key": key, **values, "status": "forgotten", "source": "manual_owner_selection"}


def resolve_selected(db: Session, project_id: str, refs: list[RecallReference]) -> dict[str, str]:
    """Resolve only explicit, fresh selections; never fall back to other memory.

    Internal prerequisite for a future approval-bound prompt integration. Caller
    must re-resolve before dispatch; the returned data is not an approval.
    """
    require_project(db, project_id)
    if len(refs) > len(VALUES) or len({r.key for r in refs}) != len(refs):
        raise HTTPException(422, "Select each preference at most once")
    if not refs:
        return {}
    stamp = inbox.now()
    rows = {r.key: r for r in db.scalars(select(ProjectPreference).where(
        ProjectPreference.project_id == project_id, ProjectPreference.key.in_([r.key for r in refs]))
        .execution_options(populate_existing=True))}
    # All or nothing: a corrected/deleted/expired selection requires new consent.
    result = {}
    for ref in refs:
        row = rows.get(ref.key)
        if (row is None or row.revision != ref.revision or public(row, stamp)["status"] != "active"
                or row.value not in VALUES[ref.key]):
            raise HTTPException(409, "Selected memory changed or expired")
        result[ref.key] = row.value
    return result


@router.get("/{project_id}", response_model=list[PreferenceOut], dependencies=[Depends(require_local)])
def read_endpoint(project_id: str, db: Session = Depends(inbox.db_session)):
    return list_preferences(db, project_id)


@router.put("/{project_id}/{key}", response_model=PreferenceOut, dependencies=[Depends(require_local)])
def write_endpoint(project_id: str, key: Key, body: PreferenceWrite, db: Session = Depends(inbox.db_session)):
    return write(db, project_id, key, body)


@router.delete("/{project_id}/{key}", response_model=PreferenceOut, dependencies=[Depends(require_local)])
def forget_endpoint(project_id: str, key: Key,
                    expected_revision: int = Query(ge=1, le=2_147_483_646),
                    db: Session = Depends(inbox.db_session)):
    return forget(db, project_id, key, expected_revision)
