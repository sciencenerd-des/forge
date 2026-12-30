"""Single-installation task inbox. Explicitly scoped actions.

The installation bearer token authenticates the operator at the API boundary.
A session is a durable scope, not a new login or worker. Decisions and checks
are explicit, and the one committed receipt is atomic with task completion.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import (
    JSON,
    CheckConstraint,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    UniqueConstraint,
    delete,
    func,
    select,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column, relationship, selectinload

from . import batch_test_artifact as verifier
from . import batch_test_runner as test_runner
from . import coding_goal as coding
from . import review_artifact as review
from . import strata_batch as batch
from . import strata_review as strata
from .database import Base, SessionLocal
from .memory_contract import MemorySelection
from .pinned_sandbox import (
    TEST_ACTION,
    ScopeUnavailable,
    blocked,
    cleanup_owned_container,
    prepare_scope,
    run_pinned,
)
from .repo_watch import check_checkout
from .repo_watch_schedule import project_checkout

ACTION = "repo_watch.check_head.v1"
STRATA_ACTIONS = {strata.ACTION, batch.ACTION}
CODING_ACTIONS = {coding.ACTION, *STRATA_ACTIONS}
VERIFY_ACTION = test_runner.ACTION
router = APIRouter(prefix="/inbox", tags=["task inbox"])


def local_key(request: Request, *, provider: str = "Unsloth") -> str:
    local = r"(?:127[.]0[.]0[.]1|localhost|\[::1\])(?::[0-9]{1,5})?"
    origin = request.headers.get("origin")
    if (
        not request.client or request.client.host not in {"127.0.0.1", "::1"}
        or not re.fullmatch(local, request.headers.get("host", ""))
        or (origin is not None and not re.fullmatch("https?://" + local, origin))
        or request.headers.get("sec-fetch-site") not in (None, "same-origin")
    ):
        raise HTTPException(403, "Local console required")
    header = "x-forge-" + provider.lower()
    other = "x-forge-strata" if provider == "Unsloth" else "x-forge-unsloth"
    if request.headers.getlist(other):
        raise HTTPException(400, "Use only the key header for the approved local provider.")
    keys = request.headers.getlist(header)
    if len(keys) != 1 or not re.fullmatch(r"[!-~]{1,512}", keys[0]):
        raise HTTPException(400, f"A local {provider} key is required")
    return keys[0]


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
    sandbox_job: Mapped["SandboxJob | None"] = relationship(uselist=False)


class SandboxJob(Base):
    # Separate additive table: existing #26 inbox task rows remain valid.
    __tablename__ = "inbox_sandbox_jobs"
    task_id: Mapped[str] = mapped_column(ForeignKey("inbox_tasks.id"), primary_key=True)
    scope: Mapped[dict] = mapped_column(JSON)
    claimed_at: Mapped[str | None] = mapped_column(String(40))
    recover_after: Mapped[str | None] = mapped_column(String(40))


# Private, disposable candidate bytes. A review receipt remains a review even
# when retention is unavailable or expires. Never serialize this table.
ARTIFACT_HOURS = 24
ARTIFACT_CAP = 128


class InboxCandidate(Base):
    __tablename__ = "inbox_private_candidates"
    task_id: Mapped[str] = mapped_column(ForeignKey("inbox_tasks.id", ondelete="CASCADE"), primary_key=True)
    approval_digest: Mapped[str] = mapped_column(String(64))
    receipt_sha256: Mapped[str] = mapped_column(String(64))
    candidate_sha256: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[str] = mapped_column(String(40), index=True)
    artifact: Mapped[bytes] = mapped_column(LargeBinary)
    __table_args__ = (
        CheckConstraint("length(artifact) BETWEEN 1 AND 131072", name="ck_private_candidate_size"),
    )


def private_candidate_database(db: Session) -> bool:
    # Never replicate additional source bytes into a remote/shared SQL store.
    # Desktop creates its local SQLite file with umask 077. No permission
    # changes, in-memory SQLite, or implicit retention on an insecure file.
    try:
        bind = db.get_bind()
        db_name = bind.url.database
        if bind.dialect.name != "sqlite" or not db_name or db_name == ":memory:":
            return False
        info = os.lstat(db_name)
        if not stat.S_ISREG(info.st_mode) or (info.st_mode & 0o077):
            return False
        if hasattr(os, "getuid") and info.st_uid != os.getuid():
            return False
        for suffix in ("-wal", "-shm", "-journal"):
            try:
                side = os.lstat(db_name + suffix)
            except FileNotFoundError:
                continue
            if (not stat.S_ISREG(side.st_mode) or (side.st_mode & 0o077)
                    or (hasattr(os, "getuid") and side.st_uid != os.getuid())):
                return False
        return True
    except (AttributeError, OSError):
        return False


def purge_private_candidates(db: Session, stamp: str) -> bool:
    valid = select(InboxTask.id).join(InboxSession, InboxTask.session_id == InboxSession.id).where(
        InboxTask.project_id == InboxSession.project_id, InboxTask.state == "complete",
        InboxTask.action == batch.ACTION)
    expired_or_orphan = (InboxCandidate.expires_at <= stamp) | ~InboxCandidate.task_id.in_(valid)
    # A quiet maintenance tick should not compete for a SQLite write lock.
    if db.scalar(select(InboxCandidate.task_id).where(expired_or_orphan).limit(1)) is not None:
        db.execute(delete(InboxCandidate).where(expired_or_orphan))
        return True
    return False


def maintain_private_candidates() -> None:
    """Remove expired/orphan payloads on startup and maintenance ticks."""
    with SessionLocal() as db:
        bind = db.get_bind()
        db_name = bind.url.database
        if (bind.dialect.name == "sqlite" and db_name and db_name != ":memory:"
                and Path(db_name).is_file() and not Path(db_name).is_symlink()):
            if purge_private_candidates(db, now()):
                db.commit()


def _approval_envelope(row: InboxTask, scope: dict) -> dict:
    return {"action": row.action, "task_id": row.id, "session_id": row.session_id,
            "project_id": row.project_id, "checkout": row.checkout, "sandbox": scope}


def _candidate_identity(scope: dict, receipt: dict, digest: str, artifact: bytes) -> str:
    """Check the private payload against exact review evidence, never execute it."""
    if (not isinstance(artifact, bytes) or not 1 <= len(artifact) <= batch.LIMITS["archive_bytes"]
            or receipt.get("status") != "review_ready" or receipt.get("checks") != []
            or receipt.get("sandbox") != scope or receipt.get("commit") != scope["commit"]):
        raise review.ReviewBlocked("Private candidate receipt mismatch")
    result = receipt["review"]
    files = review._files(artifact)
    identity = review._sha(artifact)
    if (set(files) != set(scope["coding"]["targets"]) or coding._tar(files) != artifact
            or result.get("approval_digest") != digest or result.get("candidate_sha256") != identity
            or result.get("execution") != "not_run" or result.get("applied") is not False
            or result.get("syntax") != "compiled"):
        raise review.ReviewBlocked("Private candidate identity mismatch")
    return identity


def save_private_candidate(db: Session, row: InboxTask, scope: dict, receipt: dict,
                           artifact: bytes, stamp: str) -> None:
    """Call only after the completion CAS wins, in the same transaction."""
    digest = row.digest
    if (receipt["id"] != row.id or receipt["project_id"] != row.project_id
            or review.digest(_approval_envelope(row, scope)) != digest):
        raise review.ReviewBlocked("Private candidate owner mismatch")
    if scope["coding"].get("candidate_retention") != batch.RETENTION or not private_candidate_database(db):
        return
    if not all(coding.MODULE.fullmatch(path) and path not in verifier.PROTECTED
               for path in scope["coding"]["targets"]):
        return
    identity = _candidate_identity(scope, receipt, digest, artifact)
    purge_private_candidates(db, stamp)
    if db.scalar(select(func.count()).select_from(InboxCandidate)) >= ARTIFACT_CAP:
        return
    db.add(InboxCandidate(task_id=row.id, approval_digest=digest,
                          receipt_sha256=review.digest(receipt), candidate_sha256=identity,
                          expires_at=(datetime.fromisoformat(stamp) + timedelta(hours=ARTIFACT_HOURS)).isoformat(timespec="microseconds"),
                          artifact=artifact))


def private_candidate_evidence(db: Session, *, task_id: str, session_id: str, project_id: str) -> dict:
    """Internal lookup only, for a future separate test approval. No HTTP route."""
    row = db.get(InboxTask, task_id)
    owner = db.get(InboxSession, session_id)
    if (row is None or owner is None or row.session_id != session_id
            or row.project_id != project_id or owner.project_id != project_id
            or row.action != batch.ACTION or row.state != "complete" or not row.receipt
            or row.sandbox_job is None
            or row.sandbox_job.scope.get("coding", {}).get("candidate_retention") != batch.RETENTION
            or not private_candidate_database(db)):
        raise review.ReviewBlocked("Private candidate unavailable")
    record = db.get(InboxCandidate, task_id)
    if record is None or record.expires_at <= now():
        raise review.ReviewBlocked("Private candidate unavailable or expired")
    approval = _approval_envelope(row, row.sandbox_job.scope)
    if (row.digest != record.approval_digest or review.digest(approval) != row.digest
            or record.receipt_sha256 != review.digest(row.receipt)
            or record.candidate_sha256 != _candidate_identity(
                row.sandbox_job.scope, row.receipt, row.digest, record.artifact)):
        raise review.ReviewBlocked("Private candidate binding mismatch")
    return {"approval": approval, "receipt": row.receipt, "artifact": record.artifact}


class InboxEvent(Base):
    """Additive journal; no historical transitions are inferred from old rows."""
    __tablename__ = "inbox_events"
    session_id: Mapped[str] = mapped_column(ForeignKey("inbox_sessions.id"), primary_key=True)
    sequence: Mapped[int] = mapped_column(Integer, primary_key=True)
    task_id: Mapped[str] = mapped_column(ForeignKey("inbox_tasks.id"))
    kind: Mapped[str] = mapped_column(String(32))
    occurred_at: Mapped[str] = mapped_column(String(40))
    scope_digest: Mapped[str] = mapped_column(String(64))
    receipt_status: Mapped[str | None] = mapped_column(String(24))
    __table_args__ = (UniqueConstraint("task_id", "kind", name="uq_inbox_event_task_kind"),)


def append_inbox_event(db: Session, *, session_id: str, task_id: str, scope_digest: str,
                       kind: str, stamp: str, receipt_status: str | None = None) -> None:
    # Called only after a successful state mutation, in the same transaction.
    # Flush new tasks (SQLite's one writer), then serialize sequence allocation
    # with the parent session row lock on PostgreSQL. No model I/O under lock.
    db.flush()
    if db.scalar(select(InboxSession.id).where(InboxSession.id == session_id).with_for_update()) is None:
        raise RuntimeError("Inbox event session is unavailable.")
    sequence = db.scalar(select(func.max(InboxEvent.sequence)).where(InboxEvent.session_id == session_id))
    db.add(InboxEvent(session_id=session_id, sequence=(sequence or 0) + 1, task_id=task_id,
                      kind=kind, occurred_at=stamp, scope_digest=scope_digest,
                      receipt_status=receipt_status))
    db.flush()


def journal(db: Session, row: InboxTask, kind: str, stamp: str,
            receipt_status: str | None = None) -> None:
    append_inbox_event(db, session_id=row.session_id, task_id=row.id, scope_digest=row.digest,
                       kind=kind, stamp=stamp, receipt_status=receipt_status)


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SessionInput(Input):
    id: UUID
    project_id: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=120)


class TaskInput(Input):
    id: UUID
    action: Literal["repo_watch.check_head.v1", "sandbox.pytest_tests.v1", "sandbox.coding_goal.v1", "review.strata_python.v1", "review.strata_python_batch.v1", "sandbox.verify_strata_batch.v1"] = ACTION
    model: str | None = Field(default=None, min_length=1, max_length=512)
    target: str | None = Field(default=None, min_length=1, max_length=150)
    targets: list[str] | None = Field(default=None, min_length=2, max_length=3)
    endpoint: str | None = Field(default=None, min_length=1, max_length=64)
    reasoning: Literal["low", "medium", "high", "xhigh"] | None = None
    source_review_id: UUID | None = None
    memory: MemorySelection | None = None


class ScopeInput(Input):
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class PreflightOut(BaseModel):
    digest: str
    input_tokens: int
    output_reserve: int
    model_context: int
    request_limit: int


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


class VerificationManifestOut(BaseModel):
    action: str
    contract_sha256: str
    review_task_id: UUID
    session_id: UUID
    project_id: str
    commit: str
    review_approval_digest: str
    review_receipt_sha256: str
    review_candidate_sha256: str
    review_patch_sha256: str
    baseline_sha256: str
    candidate_sha256: str
    candidate_bytes: int
    targets: list[str]
    tests_sha256: str
    limits: dict[str, int]


class VerificationScopeOut(BaseModel):
    action: str
    run_id: UUID
    expires_at: str
    manifest: VerificationManifestOut
    baseline_bytes: int
    image_id: str
    command: str
    runner_sha256: str
    limits: dict[str, int]


class SandboxScopeOut(BaseModel):
    commit: str
    archive_sha256: str
    archive_bytes: int
    image_id: str | None
    command: str
    runner_sha256: str
    limits: dict[str, int]
    coding: dict[str, str | list[str] | None] | None = None
    verification: VerificationScopeOut | None = None


class SyntaxFailureOut(BaseModel):
    attempt: int
    path: str
    line: int
    column: int


class VerificationRunOut(BaseModel):
    phase: Literal["baseline", "candidate"]
    status: Literal["passed", "failed", "blocked", "timeout", "no_tests", "test_error", "invalid"]
    reason: str | None
    exit_code: int | None
    container_id: str | None
    cleanup: Literal["removed", "unconfirmed", "not_attempted"]
    archive_sha256: str | None = None
    isolation_config_verified: bool | None = None


class VerificationResultOut(BaseModel):
    scope_digest: str
    runs: list[VerificationRunOut]
    applied: Literal[False]
    comparison: Literal["failure_to_pass", "regression", "both_passed", "both_failed"] | None = None


class ReceiptOut(BaseModel):
    id: UUID
    project_id: str
    created_at: str
    status: Literal["passed", "failed", "blocked", "review_ready"]
    reason: str | None
    commit: str | None
    checks: list[CheckOut]
    sandbox: SandboxScopeOut | None = None
    review: dict | None = None
    syntax_errors: list[SyntaxFailureOut] | None = None
    cleanup: Literal["removed", "unconfirmed", "not_attempted"] | None = None
    verification_result: VerificationResultOut | None = None


class TaskOut(BaseModel):
    id: UUID
    session_id: UUID
    project_id: str
    action: str
    checkout: str
    digest: str
    state: Literal["pending", "approved", "denied", "revoked", "expired", "checking", "complete"]
    created_at: str
    expires_at: str
    decided_at: str | None
    revoked_at: str | None
    completed_at: str | None
    receipt: ReceiptOut | None
    sandbox: SandboxScopeOut | None
    claimed_at: str | None
    recover_after: str | None
    recoverable: bool


class InboxEventOut(BaseModel):
    sequence: int
    task_id: UUID
    kind: Literal["requested", "approved", "denied", "revoked", "claim_committed",
                  "completed", "cancel_requested", "interrupted_resolved"]
    occurred_at: str
    scope_digest: str
    receipt_status: Literal["passed", "failed", "blocked", "review_ready"] | None


class InboxEventPage(BaseModel):
    schema_version: Literal[1] = 1
    events: list[InboxEventOut]
    older_before: int | None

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


def digest_for(task_id: str, session_id: str, project_id: str, checkout: str,
               action: str = ACTION, scope: dict | None = None) -> str:
    payload = {"action": action, "task_id": task_id, "session_id": session_id,
               "project_id": project_id, "checkout": checkout}
    if scope is not None:
        payload["sandbox"] = scope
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
            "receipt": row.receipt,
            "sandbox": row.sandbox_job.scope if row.sandbox_job else None,
            "claimed_at": row.sandbox_job.claimed_at if row.sandbox_job else None,
            "recover_after": row.sandbox_job.recover_after if row.sandbox_job else None,
            "recoverable": bool(row.state == "checking" and row.sandbox_job
                                and row.sandbox_job.recover_after and row.sandbox_job.recover_after <= now())}


def require_session(db: Session, session_id: UUID) -> InboxSession:
    row = db.get(InboxSession, str(session_id))
    if row is None:
        raise HTTPException(404, "Session not found")
    return row


def require_task(db: Session, session_id: UUID, task_id: UUID) -> InboxTask:
    row = db.scalar(
        select(InboxTask)
        .options(selectinload(InboxTask.sandbox_job))
        .where(InboxTask.id == str(task_id))
    )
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


@router.get("/sessions/{session_id}/tasks", response_model=list[TaskOut], response_model_exclude_unset=True)
def tasks(session_id: UUID, db: Session = Depends(db_session)) -> list[dict]:
    require_session(db, session_id)
    rows = db.scalars(
        select(InboxTask)
        .options(selectinload(InboxTask.sandbox_job))
        .where(InboxTask.session_id == str(session_id))
        .order_by(InboxTask.created_at.desc(), InboxTask.id)
    )
    return [task_public(row) for row in rows]


@router.get("/sessions/{session_id}/events", response_model=InboxEventPage)
def events(session_id: UUID, before: int | None = Query(default=None, ge=1),
           limit: int = Query(default=100, ge=1, le=100),
           db: Session = Depends(db_session)) -> dict:
    require_session(db, session_id)
    query = select(InboxEvent).where(InboxEvent.session_id == str(session_id))
    if before is not None:
        query = query.where(InboxEvent.sequence < before)
    rows = db.scalars(query.order_by(InboxEvent.sequence.desc()).limit(limit + 1)).all()
    visible = rows[:limit]
    return {"events": [{
        "sequence": row.sequence, "task_id": row.task_id, "kind": row.kind,
        "occurred_at": row.occurred_at, "scope_digest": row.scope_digest,
        "receipt_status": row.receipt_status,
    } for row in visible], "older_before": visible[-1].sequence if len(rows) > limit else None}


@router.post("/sessions/{session_id}/tasks", status_code=201, response_model=TaskOut, response_model_exclude_unset=True)
def create_task(session_id: UUID, body: TaskInput, request: Request, db: Session = Depends(db_session)) -> dict:
    session = require_session(db, session_id)
    key = str(body.id)
    targets = None
    if body.memory is not None:
        from . import personal_memory as memory
        memory.require_local(request)
        if body.action != batch.ACTION or body.memory.project_id != session.project_id:
            raise HTTPException(422, "Memory selection requires this project's Strata batch review")
        try:
            body.memory.references()
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        memory.resolve_selected(db, session.project_id, body.memory.preferences)
    if (body.action == VERIFY_ACTION) != (body.source_review_id is not None):
        raise HTTPException(422, "Verification requires one retained source review ID")
    if body.action in CODING_ACTIONS:
        if not body.model:
            raise HTTPException(422, "The model ID is required")
        if body.action == batch.ACTION:
            if body.target is not None:
                raise HTTPException(422, "Batch review requires an explicit file list, not a single target")
            try:
                targets = batch.canonical_targets(body.targets)
            except ValueError:
                raise HTTPException(422, "Choose two or three distinct committed Python files") from None
        elif not body.target or body.targets is not None:
            raise HTTPException(422, "One editable module is required")
        if body.action in STRATA_ACTIONS:
            if body.reasoning is not None or body.endpoint is None:
                raise HTTPException(422, "Strata static review requires an endpoint and uses disabled reasoning.")
            try:
                address = strata.endpoint(body.endpoint)
            except ScopeUnavailable as exc:
                raise HTTPException(422, str(exc)) from None
        elif body.endpoint is not None:
            raise HTTPException(422, "Unsloth coding uses its fixed local endpoint.")
    elif any(value is not None for value in (body.model, body.target, body.targets, body.reasoning, body.endpoint)):
        raise HTTPException(422, "Model options require a coding task")
    existing = db.get(InboxTask, key)
    if existing is None:
        sid, project_id, title = session.id, session.project_id, session.title
        # Close the read transaction before running git/docker scope preparation.
        db.rollback()
        checkout = checkout_for(project_id)
        scope = None
        created = now()
        expires = (datetime.fromisoformat(created) + timedelta(hours=24)).isoformat(timespec="microseconds")
        try:
            if body.action in CODING_ACTIONS:
                options = dict(goal_id=sid, run_id=key, goal=title, model=body.model, expires_at=expires)
                if body.action == batch.ACTION:
                    scope = batch.prepare(checkout, endpoint_url=address, targets=targets, memory=body.memory, **options)
                elif body.action == strata.ACTION:
                    scope = strata.prepare(checkout, endpoint_url=address, target=body.target, **options)
                else:
                    scope = coding.prepare(checkout, reasoning=body.reasoning, target=body.target, **options)
            elif body.action == TEST_ACTION:
                scope = prepare_scope(checkout)
            elif body.action == VERIFY_ACTION:
                evidence, source_expires = _verification_evidence(
                    db, str(body.source_review_id), sid, project_id, checkout)
                db.rollback()
                expires = min(expires, source_expires)
                _require_verification_time(expires)
                scope = _verification_wrapper(test_runner.prepare_scope(
                    evidence, run_id=key, expires_at=expires))
        except review.ReviewBlocked:
            raise HTTPException(409, "Retained review or verification scope unavailable") from None
        except ScopeUnavailable as exc:
            raise HTTPException(409, str(exc)) from None
        row = InboxTask(id=key, session_id=sid, project_id=project_id,
                        checkout=checkout, action=body.action,
                        digest=digest_for(key, sid, project_id, checkout, body.action, scope),
                        state="pending", created_at=created,
                        expires_at=expires)
        if scope is not None:
            row.sandbox_job = SandboxJob(task_id=key, scope=scope)
        db.add(row)
        try:
            journal(db, row, "requested", created)
            db.commit()
            return task_public(row)
        except IntegrityError:
            db.rollback()
            existing = db.get(InboxTask, key)
    if existing is None or existing.session_id != session.id or existing.action != body.action:
        raise HTTPException(409, "Task request ID already used with different scope")
    if body.action == VERIFY_ACTION and (
            existing.sandbox_job.scope["verification"]["manifest"]["review_task_id"] != str(body.source_review_id)):
        raise HTTPException(409, "Task request ID already used with different source review")
    if body.action in CODING_ACTIONS:
        options = existing.sandbox_job.scope["coding"]
        stored_memory = _safe_memory_selection(options)
        if ((stored_memory is None) != (body.memory is None) or
                (stored_memory is not None and (stored_memory.project_id != body.memory.project_id
                 or stored_memory.references() != body.memory.references()))):
            raise HTTPException(409, "Task request ID already used with different memory selection")
        if (options["model"] != body.model
                or (options.get("targets") != targets if body.action == batch.ACTION
                    else options.get("target") != body.target)
                or (options["endpoint"] != address if body.action in STRATA_ACTIONS
                    else options["reasoning"] != body.reasoning)):
            raise HTTPException(409, "Task request ID already used with different model options")
    return task_public(existing)


def _verification_wrapper(scope: dict) -> dict:
    return {"commit": scope["manifest"]["commit"], "archive_sha256": scope["manifest"]["baseline_sha256"],
            "archive_bytes": scope["baseline_bytes"], "image_id": scope["image_id"],
            "command": scope["command"], "runner_sha256": scope["runner_sha256"],
            "limits": dict(scope["limits"]), "verification": scope}


def _verification_evidence(db, source_id, sid, project, checkout):
    evidence = private_candidate_evidence(db, task_id=source_id, session_id=sid, project_id=project)
    if evidence["approval"]["checkout"] != checkout:
        raise review.ReviewBlocked("Source review checkout changed")
    return evidence, db.get(InboxCandidate, source_id).expires_at


def _require_verification_time(expires):
    if datetime.fromisoformat(expires) <= datetime.now(UTC) + timedelta(seconds=test_runner.MAX_CLAIM_SECONDS):
        raise review.ReviewBlocked("Insufficient time on retained review")


def _verification_scope_matches(row, scope):
    try:
        value = scope["verification"]
        manifest = value["manifest"]
        return (value["action"] == VERIFY_ACTION and value["run_id"] == row.id
                and value["expires_at"] == row.expires_at and manifest["session_id"] == row.session_id
                and manifest["project_id"] == row.project_id and manifest["review_task_id"] != row.id
                and manifest["contract_sha256"] == verifier.CONTRACT
                and value["runner_sha256"] == test_runner.RUNNER_SHA
                and value["limits"] == test_runner.LIMITS
                and _verification_wrapper(value) == scope)
    except (KeyError, TypeError):
        return False


def check_scope(row: InboxTask, digest: str) -> None:
    scope = row.sandbox_job.scope if row.sandbox_job else None
    meta = scope.get("coding") if isinstance(scope, dict) else None
    is_coding = row.action in CODING_ACTIONS
    is_strata = row.action in STRATA_ACTIONS
    is_batch = row.action == batch.ACTION
    if (row.action not in {ACTION, TEST_ACTION, VERIFY_ACTION, *CODING_ACTIONS} or (row.action != ACTION) != (scope is not None)
            or (row.action == VERIFY_ACTION) != (isinstance(scope, dict) and "verification" in scope)
            or (row.action == VERIFY_ACTION and not _verification_scope_matches(row, scope))
            or is_coding != isinstance(meta, dict)
            or (is_coding and (
                meta.get("run_id") != row.id or meta.get("goal_id") != row.session_id
                or meta.get("expires_at") != row.expires_at
                or is_batch != ("targets" in meta and meta.get("execution") == "static_batch_review_only")
                or is_strata != (meta.get("provider") == "strata" and scope.get("image_id") is None)))
            or row.digest != digest or row.digest != digest_for(
                row.id, row.session_id, row.project_id, row.checkout, row.action, scope)):
        raise HTTPException(409, "Action scope does not match")


@router.post("/sessions/{session_id}/tasks/{task_id}/decision", response_model=TaskOut, response_model_exclude_unset=True)
def decide(session_id: UUID, task_id: UUID, body: DecisionInput, request: Request,
           db: Session = Depends(db_session)) -> dict:
    row = require_task(db, session_id, task_id)
    check_scope(row, body.digest)
    if body.approved and row.action == batch.ACTION and _safe_memory_selection(row.sandbox_job.scope["coding"]):
        from . import personal_memory as memory
        memory.require_local(request)
        _resolve_batch_memory(row.project_id, row.sandbox_job.scope)
    target = "approved" if body.approved else "denied"
    stamp = now()
    # Compare-and-set, not a stale read followed by an unconditional write.
    result = db.execute(update(InboxTask).where(
        InboxTask.id == row.id, InboxTask.session_id == str(session_id),
        InboxTask.digest == body.digest, InboxTask.state == "pending",
        InboxTask.expires_at > stamp,
    ).values(state=target, decided_at=stamp).execution_options(synchronize_session=False))
    if result.rowcount == 1:
        journal(db, row, target, stamp)
        db.commit()
        db.refresh(row)
        return task_public(row)
    db.rollback()
    current = require_task(db, session_id, task_id)
    if current.state == target and current.expires_at > now():
        return task_public(current)
    raise HTTPException(409, "Decision is no longer available")


@router.post("/sessions/{session_id}/tasks/{task_id}/revoke", response_model=TaskOut, response_model_exclude_unset=True)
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
        journal(db, row, "revoked", stamp)
        db.commit()
        db.refresh(row)
        return task_public(row)
    db.rollback()
    current = require_task(db, session_id, task_id)
    if current.state == "revoked":
        return task_public(current)
    raise HTTPException(409, "Approval is no longer revocable")


@router.post("/sessions/{session_id}/tasks/{task_id}/run", response_model=TaskOut, response_model_exclude_unset=True)
def run(session_id: UUID, task_id: UUID, body: ScopeInput,
        db: Session = Depends(db_session)) -> dict:
    return _launch(session_id, task_id, body, db, None)


def _coding_console(request, action):
    try:
        return local_key(request, provider="Strata" if action in STRATA_ACTIONS else "Unsloth")
    except HTTPException as exc:
        raise HTTPException(exc.status_code, exc.detail, headers={"Cache-Control": "no-store"}) from None


@router.post("/sessions/{session_id}/tasks/{task_id}/preflight", response_model=PreflightOut)
def preflight(session_id: UUID, task_id: UUID, body: ScopeInput, request: Request, response: Response,
              db: Session = Depends(db_session)) -> dict:
    response.headers["Cache-Control"] = "no-store"
    row = require_task(db, session_id, task_id)
    key = _coding_console(request, row.action)
    check_scope(row, body.digest)
    if row.action not in CODING_ACTIONS:
        raise HTTPException(409, "Readiness checks require an approved Python coding task.")
    prepared = _prepare_coding(db, row, session_id, task_id, body.digest, key)
    current = require_task(db, session_id, task_id)
    check_scope(current, body.digest)
    _check_coding_approval(db, current, session_id)
    _check_preflight_deadline(prepared)
    return {"digest": body.digest, "input_tokens": prepared.input_tokens,
            "output_reserve": prepared.first_body["max_tokens"], "model_context": prepared.context,
            "request_limit": strata.request_limit(prepared.context) if row.action in STRATA_ACTIONS
            else min(prepared.context, coding.LIMITS["request_tokens"])}


@router.post("/sessions/{session_id}/tasks/{task_id}/code", response_model=TaskOut, response_model_exclude_unset=True)
def code(session_id: UUID, task_id: UUID, body: ScopeInput, request: Request, response: Response,
         db: Session = Depends(db_session)) -> dict:
    response.headers["Cache-Control"] = "no-store"
    row = require_task(db, session_id, task_id)
    return _launch(session_id, task_id, body, db, _coding_console(request, row.action))


def _preflight_http_error(exc):
    return HTTPException(exc.status, str(exc), headers={"Cache-Control": "no-store"})


def _check_preflight_deadline(prepared):
    try:
        prepared.check_deadline()
    except coding.PreflightError as exc:
        raise _preflight_http_error(exc) from None


def _safe_memory_selection(options):
    try:
        return batch.memory_selection(options)
    except (ValueError, TypeError, AttributeError, KeyError):
        raise HTTPException(409, "Invalid selected memory scope") from None


def _resolve_batch_memory(project, scope):
    from . import personal_memory as memory
    selection = _safe_memory_selection(scope["coding"])
    if selection is None:
        return None
    if project != selection.project_id:
        raise HTTPException(409, "Memory selection belongs to another project")
    # New snapshot for every check, never reuse a read transaction across I/O.
    with SessionLocal() as reader:
        return memory.resolve_selected(reader, project, selection.preferences)


def _recall(project, scope):
    try:
        return _resolve_batch_memory(project, scope)
    except HTTPException:
        raise coding.PreflightError(409, "Selected project memory changed or expired; approve a fresh scope.") from None


def _check_coding_approval(db, row, session_id):
    if row.state in {"pending", "approved"} and row.expires_at <= now():
        raise HTTPException(409, "Approval expired. Review and approve a new scope.")
    if row.state == "revoked":
        raise HTTPException(409, "Approval was revoked. Review and approve a new scope.")
    if row.state != "approved":
        raise HTTPException(409, "A current action-specific approval is required.")
    goal = require_session(db, session_id)
    if goal.project_id != row.project_id or goal.title != row.sandbox_job.scope["coding"]["goal"]:
        raise HTTPException(409, "Approved goal or project changed.")
    if checkout_for(row.project_id) != row.checkout:
        raise HTTPException(409, "Registered checkout changed. Review and approve a new scope.")
    if row.action == batch.ACTION:
        _resolve_batch_memory(row.project_id, row.sandbox_job.scope)


def _prepare_coding(db, row, session_id, task_id, digest, key):
    _check_coding_approval(db, row, session_id)
    checkout, scope, project = row.checkout, dict(row.sandbox_job.scope), row.project_id
    check = batch.preflight if row.action == batch.ACTION else (strata.preflight if row.action == strata.ACTION else coding.preflight)
    # Release the read transaction before contacting Docker and the model.
    # A revoke, expiry or competing claim can win while that I/O is in flight.
    db.rollback()
    try:
        if check is batch.preflight and batch.memory_selection(scope["coding"]):
            return check(checkout, scope, key, recall=lambda: _recall(project, scope))
        return check(checkout, scope, key)
    except coding.PreflightError as exc:
        current = require_task(db, session_id, task_id)
        check_scope(current, digest)
        _check_coding_approval(db, current, session_id)
        raise _preflight_http_error(exc) from None


def _launch(session_id, task_id, body, db, key):
    row = require_task(db, session_id, task_id)
    check_scope(row, body.digest)
    if (row.action in CODING_ACTIONS) != (key is not None):
        raise HTTPException(409, "Wrong launch route for this action")
    if row.state == "complete" or row.state == "checking" and row.action != ACTION:
        return task_public(row)

    prepared = None
    if key is not None:
        # No preview ticket can authorize launch. Repeat checks on each
        # attempt and pass only the request-local counted body into the claim.
        prepared = _prepare_coding(db, row, session_id, task_id, body.digest, key)
        row = require_task(db, session_id, task_id)
        check_scope(row, body.digest)
        if row.state in {"checking", "complete"}:
            return task_public(row)
        _check_coding_approval(db, row, session_id)
        _check_preflight_deadline(prepared)
    else:
        if row.state != "approved" or row.expires_at <= now():
            raise HTTPException(409, "A current action-specific approval is required")
        if checkout_for(row.project_id) != row.checkout:
            raise HTTPException(409, "Registered checkout changed; create a new task")
        if row.action == VERIFY_ACTION:
            try:
                _require_verification_time(row.expires_at)
                _, source_expires = _verification_evidence(
                    db, row.sandbox_job.scope["verification"]["manifest"]["review_task_id"],
                    row.session_id, row.project_id, row.checkout)
                if source_expires < row.expires_at:
                    raise review.ReviewBlocked("Retained review expiry changed")
            except review.ReviewBlocked:
                raise HTTPException(409, "Retained review unavailable or expired") from None
    # Hold the write transaction across the bounded read-only check. Competing
    # requests cannot claim the same task concurrently; worker interruption
    # before commit rolls the claim back. A read may repeat after a crash,
    # but at most one completed receipt can ever be committed.
    stamp = now()
    conditions = [
        InboxTask.id == row.id, InboxTask.session_id == str(session_id),
        InboxTask.digest == body.digest, InboxTask.state == "approved",
        InboxTask.expires_at > stamp,
    ]
    if prepared is not None:
        conditions.append(select(InboxSession.id).where(
            InboxSession.id == str(session_id), InboxSession.project_id == row.project_id,
            InboxSession.title == row.sandbox_job.scope["coding"]["goal"],
        ).exists())
    result = db.execute(update(InboxTask).where(*conditions).values(
        state="checking").execution_options(synchronize_session=False))
    if result.rowcount != 1:
        db.rollback()
        current = require_task(db, session_id, task_id)
        if current.state == "complete" or current.state == "checking" and current.action != ACTION:
            return task_public(current)
        if key is not None:
            _check_coding_approval(db, current, session_id)
        raise HTTPException(409, "Task is no longer executable")
    if prepared is not None:
        # If waiting for the database delayed this CAS, roll it back before
        # persisting the claim. No generation has been submitted yet.
        try:
            _check_preflight_deadline(prepared)
        except Exception:
            db.rollback()
            raise
        if row.expires_at <= now():
            db.rollback()
            raise HTTPException(409, "Approval expired. Review and approve a new scope.")
    if row.action == VERIFY_ACTION:
        try:
            _require_verification_time(row.expires_at)
        except review.ReviewBlocked:
            db.rollback()
            raise HTTPException(409, "Insufficient time on verification approval") from None
    if row.action != ACTION:
        return execute_sandbox_claim(db, row, stamp, key, prepared)
    receipt = {"id": row.id, "project_id": row.project_id, "created_at": now(),
               **check_checkout(row.checkout)}
    completed = now()
    db.execute(update(InboxTask).where(InboxTask.id == row.id).values(
        state="complete", completed_at=completed, receipt=receipt
    ).execution_options(synchronize_session=False))
    journal(db, row, "completed", completed, receipt["status"])
    db.commit()
    db.refresh(row)
    return task_public(row)


def execute_sandbox_claim(db: Session, row: InboxTask, stamp: str, key: str | None = None,
                          prepared: coding.PreparedRun | None = None) -> dict:
    """Commit the one-shot launch claim before any generation or sandbox execution."""
    job = row.sandbox_job
    job.claimed_at = stamp
    review_only = row.action in STRATA_ACTIONS
    batch_review = row.action == batch.ACTION
    verification = row.action == VERIFY_ACTION
    seconds = job.scope["limits"]["claim_seconds"] if key is not None or verification else 120
    stop = time.monotonic() + seconds
    job.recover_after = (datetime.fromisoformat(stamp) + timedelta(seconds=seconds)).isoformat(timespec="microseconds")
    scope, task_id, checkout, deadline = dict(job.scope), row.id, row.checkout, job.recover_after
    digest, project, sid = row.digest, row.project_id, row.session_id
    journal(db, row, "claim_committed", stamp)
    db.commit()

    def checkpoint():
        if time.monotonic() >= stop or now() >= deadline:
            raise coding.Stopped
        with SessionLocal() as reader:
            if not reader.scalar(select(InboxTask.id).where(
                    InboxTask.id == task_id, InboxTask.digest == digest, InboxTask.state == "checking")):
                raise coding.Stopped

    # No retry after claim. If a worker vanishes, the expired claim becomes
    # an explicitly blocked receipt. It cannot prove whether a test started.
    artifact = None
    try:
        if key is not None:
            if prepared is None:
                raise RuntimeError("Coding claim is missing fresh readiness evidence")
            if batch_review:
                if batch.memory_selection(scope["coding"]):
                    result, artifact = batch.execute(scope, digest, key, checkpoint, prepared,
                                                     recall=lambda: _recall(project, scope))
                else:
                    result, artifact = batch.execute(scope, digest, key, checkpoint, prepared)
            else:
                execute = strata.execute if review_only else coding.execute
                result = execute(scope, digest, key, checkpoint, prepared)
            checkpoint()
        elif verification:
            checkpoint()
            try:
                if checkout_for(project) != checkout:
                    raise review.ReviewBlocked("Registered checkout changed")
                inner = scope["verification"]
                with SessionLocal() as reader:
                    evidence, source_expires = _verification_evidence(
                        reader, inner["manifest"]["review_task_id"], sid, project, checkout)
                    if source_expires < inner["expires_at"]:
                        raise review.ReviewBlocked("Retained review expiry changed")
            except review.ReviewBlocked as exc:
                result = blocked(scope, str(exc), "not_attempted")
            else:
                report = test_runner.run(inner, review.digest(inner), evidence,
                                         claim_deadline=deadline, checkpoint=checkpoint)
                checkpoint()
                details = VerificationResultOut.model_validate(report).model_dump(exclude_unset=True)
                # Tests never publish source bytes; project code's output is suppressed.
                result = {"status": report["status"], "reason": report["reason"], "commit": scope["commit"],
                          "sandbox": scope, "checks": [
                              {"name": item["phase"], "exit_code": item["exit_code"]}
                              for item in details["runs"] if item["exit_code"] is not None
                          ], "verification_result": details}
                ReceiptOut.model_validate({"id": task_id, "project_id": project, "created_at": now(), **result})
        else:
            result = run_pinned(checkout, scope, task_id, deadline)
    except coding.Stopped:
        result = blocked(scope, "Verification claim cancelled or timed out. Outcome unknown." if verification
                         else "Coding claim cancelled or timed out. Outcome unknown.",
                         "not_attempted" if review_only else "unconfirmed")
    except Exception:
        if review_only:
            result = blocked(scope, "Static review stopped without a verified patch.")
        else:
            result = blocked(scope, "Sandbox runner failed without verified evidence",
                             "unconfirmed" if key is not None or verification else cleanup_owned_container(scope, task_id))
    receipt = {"id": task_id, "project_id": project, "created_at": now(), **result}
    completed = now()
    saved = db.execute(update(InboxTask).where(
        InboxTask.id == task_id, InboxTask.state == "checking", InboxTask.digest == digest,
    ).values(state="complete", completed_at=completed, receipt=receipt).execution_options(synchronize_session=False))
    if saved.rowcount == 1:
        if batch_review and receipt["status"] == "review_ready":
            save_private_candidate(db, row, scope, receipt, artifact, completed)
        journal(db, row, "completed", completed, receipt["status"])
        db.commit()
    else:
        db.rollback()
    db.refresh(row)
    return task_public(row)


@router.post("/sessions/{session_id}/tasks/{task_id}/recover", response_model=TaskOut, response_model_exclude_unset=True)
def recover(session_id: UUID, task_id: UUID, body: ScopeInput,
            db: Session = Depends(db_session)) -> dict:
    row = require_task(db, session_id, task_id)
    check_scope(row, body.digest)
    if row.action not in {TEST_ACTION, VERIFY_ACTION, *CODING_ACTIONS}:
        raise HTTPException(409, "Only interrupted sandbox claims can be recovered")
    if row.state == "complete":
        return task_public(row)
    if (row.state != "checking" or not row.sandbox_job.recover_after
            or row.sandbox_job.recover_after > now()):
        raise HTTPException(409, "No expired sandbox claim to recover")
    return _interrupt(db, row, body, "Interrupted claim: execution outcome unknown. Never automatically rerun.", "interrupted_resolved")


@router.post("/sessions/{session_id}/tasks/{task_id}/cancel", response_model=TaskOut, response_model_exclude_unset=True)
def cancel(session_id: UUID, task_id: UUID, body: ScopeInput, db: Session = Depends(db_session)) -> dict:
    row = require_task(db, session_id, task_id)
    check_scope(row, body.digest)
    if row.action not in {*CODING_ACTIONS, VERIFY_ACTION} or row.state != "checking":
        raise HTTPException(409, "No active coding or verification claim")
    reason = ("Cancellation requested. No patch will be published for this claim."
              if row.action in STRATA_ACTIONS else "Cancellation requested. In-flight work and cleanup unconfirmed.")
    return _interrupt(db, row, body, reason, "cancel_requested")


def _interrupt(db, row, body, reason, event_kind):
    if row.action in STRATA_ACTIONS:
        cleanup = "not_attempted"
    elif row.action in {coding.ACTION, VERIFY_ACTION}:
        cleanup = "unconfirmed"
    else:
        cleanup = cleanup_owned_container(row.sandbox_job.scope, row.id)
    receipt = {"id": row.id, "project_id": row.project_id, "created_at": now(),
               **blocked(row.sandbox_job.scope, reason, cleanup)}
    completed = now()
    saved = db.execute(update(InboxTask).where(
        InboxTask.id == row.id, InboxTask.state == "checking", InboxTask.digest == body.digest,
    ).values(state="complete", receipt=receipt, completed_at=completed).execution_options(synchronize_session=False))
    if saved.rowcount == 1:
        journal(db, row, event_kind, completed, receipt["status"])
        db.commit()
    else:
        db.rollback()
    db.refresh(row)
    return task_public(row)
