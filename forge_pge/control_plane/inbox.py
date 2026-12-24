"""Single-installation task inbox. Fixed Repo Watch actions only.

The installation bearer token authenticates the operator at the API boundary.
A session is a durable scope, not a new login or worker. Decisions and checks
are explicit, and the one committed receipt is atomic with task completion.
"""
from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import JSON, ForeignKey, String, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column

from .database import Base, SessionLocal
from .repo_watch import check_checkout
from .repo_watch_schedule import project_checkout

ACTION = "repo_watch.check_head.v1"
router = APIRouter(prefix="/inbox", tags=["task inbox"])


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


class InboxSession(Base):
    __tablename__ = "inbox_sessions"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(128), index=True)
    title: Mapped[str] = mapped_column(String(120))
    created_at: Mapped[str] = mapped_column(String(40))


class InboxTask(Base):
    __tablename__ = "inbox_tasks"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    session_id: Mapped[str] = mapped_column(ForeignKey("inbox_sessions.id"), index=True)
    project_id: Mapped[str] = mapped_column(String(128))
    checkout: Mapped[str] = mapped_column(String(4096))
    action: Mapped[str] = mapped_column(String(80))
    digest: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(24))
    created_at: Mapped[str] = mapped_column(String(40))
    expires_at: Mapped[str] = mapped_column(String(40))
    decided_at: Mapped[str | None] = mapped_column(String(40))
    revoked_at: Mapped[str | None] = mapped_column(String(40))
    completed_at: Mapped[str | None] = mapped_column(String(40))
    receipt: Mapped[dict | None] = mapped_column(JSON)


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SessionInput(Input):
    id: UUID
    project_id: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=120)


class TaskInput(Input):
    id: UUID


class ScopeInput(Input):
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class DecisionInput(ScopeInput):
    approved: bool = Field(strict=True)



class SessionOut(BaseModel):
    id: UUID
    project_id: str
    title: str
    created_at: str


class CheckOut(BaseModel):
    name: str
    exit_code: int


class ReceiptOut(BaseModel):
    id: UUID
    project_id: str
    created_at: str
    status: Literal["passed", "failed", "blocked"]
    reason: str | None
    commit: str | None
    checks: list[CheckOut]


class TaskOut(BaseModel):
    id: UUID
    session_id: UUID
    project_id: str
    action: str
    checkout: str
    digest: str
    state: Literal["pending", "approved", "denied", "revoked", "expired", "complete"]
    created_at: str
    expires_at: str
    decided_at: str | None
    revoked_at: str | None
    completed_at: str | None
    receipt: ReceiptOut | None

def db_session():
    with SessionLocal() as db:
        yield db


def checkout_for(project_id: str) -> str:
    path = project_checkout(project_id)
    if not path:
        raise HTTPException(409, "Registered checkout unavailable")
    try:
        canonical = str(Path(path).expanduser().resolve(strict=True))
    except (OSError, RuntimeError):
        raise HTTPException(409, "Registered checkout unavailable") from None
    if len(canonical) > 4096:
        raise HTTPException(409, "Registered checkout path too long")
    return canonical


def digest_for(task_id: str, session_id: str, project_id: str, checkout: str) -> str:
    payload = {"action": ACTION, "task_id": task_id, "session_id": session_id,
               "project_id": project_id, "checkout": checkout}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def session_public(row: InboxSession) -> dict:
    return {"id": row.id, "project_id": row.project_id, "title": row.title,
            "created_at": row.created_at}


def task_public(row: InboxTask) -> dict:
    expired = row.state in {"pending", "approved"} and row.expires_at <= now()
    return {"id": row.id, "session_id": row.session_id, "project_id": row.project_id,
            "action": row.action, "checkout": row.checkout, "digest": row.digest,
            "state": "expired" if expired else row.state,
            "created_at": row.created_at, "expires_at": row.expires_at,
            "decided_at": row.decided_at, "revoked_at": row.revoked_at, "completed_at": row.completed_at,
            "receipt": row.receipt}


def require_session(db: Session, session_id: UUID) -> InboxSession:
    row = db.get(InboxSession, str(session_id))
    if row is None:
        raise HTTPException(404, "Session not found")
    return row


def require_task(db: Session, session_id: UUID, task_id: UUID) -> InboxTask:
    row = db.get(InboxTask, str(task_id))
    if row is None or row.session_id != str(session_id):
        raise HTTPException(404, "Task not found in session")
    return row


@router.get("/sessions", response_model=list[SessionOut])
def sessions(db: Session = Depends(db_session)) -> list[dict]:
    rows = db.scalars(select(InboxSession).order_by(InboxSession.created_at.desc(), InboxSession.id))
    return [session_public(row) for row in rows]


@router.post("/sessions", status_code=201, response_model=SessionOut)
def create_session(body: SessionInput, db: Session = Depends(db_session)) -> dict:
    title = body.title.strip()
    if not title:
        raise HTTPException(422, "Session title required")
    key = str(body.id)
    existing = db.get(InboxSession, key)
    if existing is None:
        checkout_for(body.project_id)
        row = InboxSession(id=key, project_id=body.project_id, title=title, created_at=now())
        db.add(row)
        try:
            db.commit()
            return session_public(row)
        except IntegrityError:
            db.rollback()
            existing = db.get(InboxSession, key)
    if existing is None or existing.project_id != body.project_id or existing.title != title:
        raise HTTPException(409, "Session request ID already used with different inputs")
    return session_public(existing)


@router.get("/sessions/{session_id}/tasks", response_model=list[TaskOut])
def tasks(session_id: UUID, db: Session = Depends(db_session)) -> list[dict]:
    require_session(db, session_id)
    rows = db.scalars(select(InboxTask).where(InboxTask.session_id == str(session_id))
                      .order_by(InboxTask.created_at.desc(), InboxTask.id))
    return [task_public(row) for row in rows]


@router.post("/sessions/{session_id}/tasks", status_code=201, response_model=TaskOut)
def create_task(session_id: UUID, body: TaskInput, db: Session = Depends(db_session)) -> dict:
    session = require_session(db, session_id)
    key = str(body.id)
    existing = db.get(InboxTask, key)
    if existing is None:
        checkout = checkout_for(session.project_id)
        created = now()
        row = InboxTask(id=key, session_id=session.id, project_id=session.project_id,
                        checkout=checkout, action=ACTION,
                        digest=digest_for(key, session.id, session.project_id, checkout),
                        state="pending", created_at=created,
                        expires_at=(datetime.fromisoformat(created) + timedelta(hours=24)).isoformat(timespec="microseconds"))
        db.add(row)
        try:
            db.commit()
            return task_public(row)
        except IntegrityError:
            db.rollback()
            existing = db.get(InboxTask, key)
    if existing is None or existing.session_id != session.id:
        raise HTTPException(409, "Task request ID already used by another session")
    return task_public(existing)


def check_scope(row: InboxTask, digest: str) -> None:
    if row.action != ACTION or row.digest != digest or row.digest != digest_for(
        row.id, row.session_id, row.project_id, row.checkout
    ):
        raise HTTPException(409, "Action scope does not match")


@router.post("/sessions/{session_id}/tasks/{task_id}/decision", response_model=TaskOut)
def decide(session_id: UUID, task_id: UUID, body: DecisionInput,
           db: Session = Depends(db_session)) -> dict:
    row = require_task(db, session_id, task_id)
    check_scope(row, body.digest)
    target = "approved" if body.approved else "denied"
    stamp = now()
    # Compare-and-set, not a stale read followed by an unconditional write.
    result = db.execute(update(InboxTask).where(
        InboxTask.id == row.id, InboxTask.session_id == str(session_id),
        InboxTask.digest == body.digest, InboxTask.state == "pending",
        InboxTask.expires_at > stamp,
    ).values(state=target, decided_at=stamp).execution_options(synchronize_session=False))
    if result.rowcount == 1:
        db.commit()
        db.refresh(row)
        return task_public(row)
    db.rollback()
    current = require_task(db, session_id, task_id)
    if current.state == target and current.expires_at > now():
        return task_public(current)
    raise HTTPException(409, "Decision is no longer available")


@router.post("/sessions/{session_id}/tasks/{task_id}/revoke", response_model=TaskOut)
def revoke(session_id: UUID, task_id: UUID, body: ScopeInput,
           db: Session = Depends(db_session)) -> dict:
    row = require_task(db, session_id, task_id)
    check_scope(row, body.digest)
    stamp = now()
    result = db.execute(update(InboxTask).where(
        InboxTask.id == row.id, InboxTask.session_id == str(session_id),
        InboxTask.digest == body.digest, InboxTask.state == "approved",
        InboxTask.expires_at > stamp,
    ).values(state="revoked", revoked_at=stamp).execution_options(synchronize_session=False))
    if result.rowcount == 1:
        db.commit()
        db.refresh(row)
        return task_public(row)
    db.rollback()
    current = require_task(db, session_id, task_id)
    if current.state == "revoked":
        return task_public(current)
    raise HTTPException(409, "Approval is no longer revocable")


@router.post("/sessions/{session_id}/tasks/{task_id}/run", response_model=TaskOut)
def run(session_id: UUID, task_id: UUID, body: ScopeInput,
        db: Session = Depends(db_session)) -> dict:
    row = require_task(db, session_id, task_id)
    check_scope(row, body.digest)
    if row.state == "complete":
        return task_public(row)
    if row.state != "approved" or row.expires_at <= now():
        raise HTTPException(409, "A current action-specific approval is required")
    # Revalidate the registered path at execution. The action explicitly pins
    # the HEAD observed at run time, not the commit at approval time.
    if checkout_for(row.project_id) != row.checkout:
        raise HTTPException(409, "Registered checkout changed; create a new task")
    # Hold the write transaction across the bounded read-only check. Competing
    # requests cannot claim the same task concurrently; worker interruption
    # before commit rolls the claim back. A read may repeat after a crash,
    # but at most one completed receipt can ever be committed.
    stamp = now()
    result = db.execute(update(InboxTask).where(
        InboxTask.id == row.id, InboxTask.session_id == str(session_id),
        InboxTask.digest == body.digest, InboxTask.state == "approved",
        InboxTask.expires_at > stamp,
    ).values(state="checking").execution_options(synchronize_session=False))
    if result.rowcount != 1:
        db.rollback()
        current = require_task(db, session_id, task_id)
        if current.state == "complete":
            return task_public(current)
        raise HTTPException(409, "Task is no longer executable")
    receipt = {"id": row.id, "project_id": row.project_id, "created_at": now(),
               **check_checkout(row.checkout)}
    db.execute(update(InboxTask).where(InboxTask.id == row.id).values(
        state="complete", completed_at=now(), receipt=receipt
    ).execution_options(synchronize_session=False))
    db.commit()
    db.refresh(row)
    return task_public(row)
