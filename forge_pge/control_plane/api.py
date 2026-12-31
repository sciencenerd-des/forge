from __future__ import annotations

import asyncio
import json
import os
import secrets
from contextlib import asynccontextmanager
from uuid import UUID
from zoneinfo import ZoneInfoNotFoundError

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, Security
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import UUID4, BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import select
from sqlalchemy.orm import Session

from forge_pge.forge_runtime.auth import load_or_create_control_token

from .database import SessionLocal, create_schema
from .inbox import local_key, maintain_private_candidates
from .inbox import router as inbox_router
from .models import ApprovalRecord, RunEventRecord, RunRecord
from .repo_watch_local import LocalRequest, LocalResult, inspect_local
from .repo_watch_schedule import (
    ScheduleConflict,
    change_pause,
    project_checkout,
    remove_schedule,
    run_due_once,
    schedules,
    set_schedule,
)
from .repo_watch_store import record_check, watch_receipts
from .runtime_snapshot import (
    get_config_snapshot,
    get_system_snapshot,
    list_project_snapshots,
    list_runtime_snapshots,
)
from .schemas import (
    ApprovalCreate,
    ApprovalDecision,
    ApprovalOut,
    BrowserActionCreate,
    BrowserSessionCreate,
    DurableRunOut,
    EventCreate,
    ExternalActionCreate,
    LeaseClaim,
    LeaseHeartbeat,
    RunCreate,
    RunEventOut,
    RunStartResultOut,
    RuntimeProjectSnapshot,
    RuntimeRunSnapshot,
    RuntimeRunStart,
    StopRunResultOut,
)
from .service import (
    ConflictError,
    NotFoundError,
    append_event,
    claim_run,
    create_browser_session,
    create_run,
    decide_approval,
    heartbeat_run,
    queue_browser_action,
    queue_external_action,
    request_approval,
    serialize_model,
)
from .workers import execute_external_action, run_browser_worker_once


@asynccontextmanager
async def lifespan(app: FastAPI):
    create_schema()
    maintain_private_candidates()
    # Resolve this once per process so every protected route uses the same
    # installation credential, including when no environment override exists.
    load_or_create_control_token()
    worker = asyncio.create_task(repo_watch_worker())
    try:
        yield
    finally:
        worker.cancel()
        try:
            await worker
        except asyncio.CancelledError:
            pass


async def repo_watch_worker() -> None:
    while True:
        try:
            await asyncio.to_thread(run_due_once)
        except Exception:
            # Database outages do not terminate schedule polling.
            pass
        try:
            await asyncio.to_thread(maintain_private_candidates)
        except Exception:
            # Expired payloads are inaccessible even if cleanup is delayed.
            pass
        await asyncio.sleep(15)


app = FastAPI(title="Forge Control Plane", version="0.1.0", lifespan=lifespan)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


_control_bearer = HTTPBearer(auto_error=False)


def require_control_token(
    credentials: HTTPAuthorizationCredentials | None = Security(_control_bearer),
) -> None:
    try:
        expected, _ = load_or_create_control_token()
    except RuntimeError as exc:
        raise HTTPException(503, "control-plane credential is unavailable") from exc
    supplied = credentials.credentials if credentials and credentials.scheme.lower() == "bearer" else ""
    if not secrets.compare_digest(supplied, expected):
        raise HTTPException(401, "invalid control-plane credential", headers={"WWW-Authenticate": "Bearer"})


def translate_errors(error: Exception) -> HTTPException:
    if isinstance(error, NotFoundError):
        return HTTPException(404, str(error))
    if isinstance(error, ConflictError):
        return HTTPException(409, str(error))
    return HTTPException(400, str(error))


class RepoWatchRun(BaseModel):
    # Manual IDs must never occupy the UUIDv5 namespace of scheduled slots.
    occurrence_id: UUID4


@app.post(
    "/repo-watch/local-model",
    dependencies=[Depends(require_control_token)],
    openapi_extra={
        "parameters": [{
            "in": "header", "name": "X-Forge-Unsloth", "required": True,
            "schema": {"type": "string", "format": "password", "maxLength": 512},
        }],
        "requestBody": {"required": True, "content": {
            "application/json": {"schema": LocalRequest.model_json_schema()},
        }},
    },
)
async def repo_watch_local_model(request: Request, response: Response) -> LocalResult:
    """Send the transient local key in X-Forge-Unsloth, never in the body or URL."""
    response.headers["Cache-Control"] = "no-store"
    key = local_key(request)
    # FastAPI validation details normally include rejected input. Do not reflect
    # arbitrary values here, even if someone puts their key in the wrong field.
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 2048:
            raise HTTPException(413, "Local request too large")
        raw.extend(chunk)
    try:
        body = LocalRequest.model_validate_json(raw)
    except ValueError:
        raise HTTPException(422, "Invalid local model options") from None
    return await inspect_local(body, key)


@app.get("/repo-watch/receipts", dependencies=[Depends(require_control_token)])
def repo_watch_receipts() -> list[dict]:
    return watch_receipts()


@app.post("/repo-watch/projects/{project_id}/check", dependencies=[Depends(require_control_token)])
def repo_watch_check(project_id: str, body: RepoWatchRun) -> dict:
    path = project_checkout(project_id)
    if path is None:
        raise HTTPException(404, "No registered checkout for this project")
    try:
        return record_check(project_id, body.occurrence_id, path)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


class RepoWatchPauseInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: UUID
    paused: StrictBool


class RepoWatchScheduleInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: UUID | None = None
    local_time: str = Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    zone: str = Field(min_length=1, max_length=128)


@app.get("/repo-watch/schedules", dependencies=[Depends(require_control_token)])
def repo_watch_schedules() -> list[dict]:
    return schedules()


@app.put("/repo-watch/projects/{project_id}/schedule", dependencies=[Depends(require_control_token)])
def repo_watch_save_schedule(project_id: str, body: RepoWatchScheduleInput) -> dict:
    if project_checkout(project_id) is None:
        raise HTTPException(404, "No registered checkout for this project")
    try:
        return set_schedule(project_id, body.local_time, body.zone,
                            expected_revision=str(body.expected_revision) if body.expected_revision else None)
    except ScheduleConflict as exc:
        raise HTTPException(409, "Schedule changed. Reload and review it before saving.") from exc
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise HTTPException(422, "Enter a valid IANA time zone, such as Asia/Kolkata.") from exc


@app.post("/repo-watch/projects/{project_id}/schedule", dependencies=[Depends(require_control_token)])
def repo_watch_pause_schedule(project_id: str, body: RepoWatchPauseInput) -> dict:
    if not body.paused and project_checkout(project_id) is None:
        raise HTTPException(404, "Register this checkout before resuming.")
    try:
        return change_pause(project_id, str(body.expected_revision), body.paused)
    except ScheduleConflict as exc:
        raise HTTPException(409, "Schedule changed. Review its current state.") from exc
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise HTTPException(422, "Invalid saved schedule. Disable and recreate it.") from exc


@app.delete("/repo-watch/projects/{project_id}/schedule", dependencies=[Depends(require_control_token)])
def repo_watch_delete_schedule(project_id: str, expected_revision: UUID) -> dict:
    try:
        remove_schedule(project_id, str(expected_revision))
    except ScheduleConflict as exc:
        raise HTTPException(409, "Schedule changed. Review its current state.") from exc
    return {"enabled": False}


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.get(
    "/runtime/runs",
    response_model=list[RuntimeRunSnapshot],
    dependencies=[Depends(require_control_token)],
)
def runtime_runs() -> list[dict]:
    """Read-only loopback dashboard feed for live PGE runs."""
    return list_runtime_snapshots()


@app.get("/runtime/system", dependencies=[Depends(require_control_token)])
def runtime_system() -> dict:
    """Read-only health for the local gateway and PGE workers."""
    return get_system_snapshot()


@app.get("/runtime/config", dependencies=[Depends(require_control_token)])
def runtime_config() -> dict:
    """Resolved Forge configuration (provider, paths, db) — no secrets."""
    return get_config_snapshot()


@app.get(
    "/runtime/projects",
    response_model=list[RuntimeProjectSnapshot],
    dependencies=[Depends(require_control_token)],
)
def runtime_projects() -> list[dict]:
    """Projects with goal + task progress for the operator console."""
    return list_project_snapshots()


@app.post(
    "/runtime/runs/{project_id}/stop",
    response_model=StopRunResultOut,
    dependencies=[Depends(require_control_token)],
)
def runtime_stop(project_id: str) -> dict:
    """Stop a detached run: terminate its whole process group and mark the
    manifest stopped. Loopback dashboard control (the console runs on localhost).

    Reuses ``terminate_run`` so operator stops and eval timeouts share one
    bounded TERM -> KILL termination path and identical lifecycle persistence."""
    from forge_pge.pge_launcher import load_run_state, terminate_run

    manifest = load_run_state().get(project_id)
    if not manifest:
        raise HTTPException(404, "no run for that project")
    pid = manifest.get("pid")
    run_id = manifest.get("run_id")
    if not run_id:
        return {"status": "stopped", "project_id": project_id, "pid": pid}
    result = terminate_run(project_id, run_id, "stopped_by_operator")
    return {"status": result.get("status", "stopped"), "project_id": project_id, "pid": pid}


@app.post(
    "/runtime/runs/start",
    status_code=201,
    response_model=RunStartResultOut,
    dependencies=[Depends(require_control_token)],
)
def runtime_start(body: RuntimeRunStart) -> dict:
    """Create a durable goal and launch its detached PGE supervisor."""
    from forge_pge import forge_config
    from forge_pge.app.database import SessionLocal as PgeSession
    from forge_pge.app.services import MemoryService
    from forge_pge.pge_launcher import launch_pge

    with PgeSession() as db:
        project_id = body.project_id or forge_config.ensure_default_project(db)
        MemoryService(db).create_goal(
            project_id=project_id,
            title=body.goal.strip(),
            description=body.description.strip(),
        )
    result = launch_pge(project_id, source="control-plane:web", invocation={"goal": body.goal})
    if result.get("status") != "success":
        raise HTTPException(409, result.get("message", "run failed to start"))
    return result


@app.post(
    "/runs",
    status_code=201,
    response_model=DurableRunOut,
    dependencies=[Depends(require_control_token)],
)
def runs_create(body: RunCreate, db: Session = Depends(get_db)) -> dict:
    return serialize_model(create_run(db, body.project_id, body.goal_id, body.provider_id, body.max_turns))


@app.get(
    "/runs",
    response_model=list[DurableRunOut],
    dependencies=[Depends(require_control_token)],
)
def runs_list(db: Session = Depends(get_db)) -> list[dict]:
    return [serialize_model(run) for run in db.scalars(select(RunRecord).order_by(RunRecord.created_at.desc())).all()]


@app.get(
    "/runs/{run_id}",
    response_model=DurableRunOut,
    dependencies=[Depends(require_control_token)],
)
def runs_get(run_id: str, db: Session = Depends(get_db)) -> dict:
    run = db.get(RunRecord, run_id)
    if not run:
        raise HTTPException(404, "run not found")
    return serialize_model(run)


@app.post("/runs/claim", dependencies=[Depends(require_control_token)])
def runs_claim(body: LeaseClaim, db: Session = Depends(get_db)) -> dict | None:
    run = claim_run(db, body.worker_id, body.lease_seconds)
    return serialize_model(run) if run else None


@app.post("/runs/{run_id}/heartbeat", dependencies=[Depends(require_control_token)])
def runs_heartbeat(run_id: str, body: LeaseHeartbeat, db: Session = Depends(get_db)) -> dict:
    try:
        return serialize_model(heartbeat_run(db, run_id, body.worker_id, body.lease_token, body.lease_seconds))
    except Exception as error:
        raise translate_errors(error) from error


@app.post(
    "/runs/{run_id}/events",
    status_code=201,
    response_model=RunEventOut,
    dependencies=[Depends(require_control_token)],
)
def events_create(run_id: str, body: EventCreate, db: Session = Depends(get_db)) -> dict:
    try:
        event = append_event(db, run_id, body.event_type, body.actor, body.payload)
        db.commit()
        return serialize_model(event)
    except Exception as error:
        raise translate_errors(error) from error


@app.get(
    "/runs/{run_id}/events",
    response_model=list[RunEventOut],
    dependencies=[Depends(require_control_token)],
)
def events_list(run_id: str, after: int = Query(0, ge=0), db: Session = Depends(get_db)) -> list[dict]:
    events = db.scalars(select(RunEventRecord).where(RunEventRecord.run_id == run_id, RunEventRecord.sequence > after).order_by(RunEventRecord.sequence)).all()
    return [serialize_model(event) for event in events]


@app.get("/runs/{run_id}/events/stream", dependencies=[Depends(require_control_token)])
async def events_stream(run_id: str, after: int = Query(0, ge=0)) -> StreamingResponse:
    """SSE event stream for programmatic clients that send a bearer token
    (e.g. via a proxy). The web console polls ``/runs/{id}/events`` instead,
    since native EventSource cannot attach an Authorization header."""
    async def generate():
        cursor = after
        while True:
            with SessionLocal() as db:
                events = db.scalars(select(RunEventRecord).where(RunEventRecord.run_id == run_id, RunEventRecord.sequence > cursor).order_by(RunEventRecord.sequence)).all()
                for event in events:
                    cursor = event.sequence
                    yield f"id: {cursor}\nevent: {event.event_type}\ndata: {json.dumps(serialize_model(event), default=str)}\n\n"
            await asyncio.sleep(1)
    return StreamingResponse(generate(), media_type="text/event-stream")


@app.post(
    "/approvals",
    status_code=201,
    response_model=ApprovalOut,
    dependencies=[Depends(require_control_token)],
)
def approvals_create(body: ApprovalCreate, db: Session = Depends(get_db)) -> dict:
    try:
        return serialize_model(request_approval(db, **body.model_dump()))
    except Exception as error:
        raise translate_errors(error) from error


@app.get(
    "/approvals",
    response_model=list[ApprovalOut],
    dependencies=[Depends(require_control_token)],
)
def approvals_list(status: str | None = None, db: Session = Depends(get_db)) -> list[dict]:
    statement = select(ApprovalRecord).order_by(ApprovalRecord.created_at.desc())
    if status:
        statement = statement.where(ApprovalRecord.status == status)
    return [serialize_model(item) for item in db.scalars(statement).all()]


@app.post(
    "/approvals/{approval_id}/decision",
    response_model=ApprovalOut,
    dependencies=[Depends(require_control_token)],
)
def approvals_decide(approval_id: str, body: ApprovalDecision, db: Session = Depends(get_db)) -> dict:
    try:
        return serialize_model(decide_approval(db, approval_id, body.actor, body.approved, body.reason))
    except Exception as error:
        raise translate_errors(error) from error


@app.post("/external-actions", status_code=201, dependencies=[Depends(require_control_token)])
def external_actions_create(body: ExternalActionCreate, db: Session = Depends(get_db)) -> dict:
    try:
        return serialize_model(queue_external_action(db, **body.model_dump()))
    except Exception as error:
        raise translate_errors(error) from error


@app.post("/external-actions/{action_id}/execute", dependencies=[Depends(require_control_token)])
def external_actions_execute(action_id: str, db: Session = Depends(get_db)) -> dict:
    try:
        return serialize_model(execute_external_action(db, action_id))
    except Exception as error:
        raise translate_errors(error) from error


@app.post("/browser/sessions", status_code=201, dependencies=[Depends(require_control_token)])
def browser_sessions_create(body: BrowserSessionCreate, db: Session = Depends(get_db)) -> dict:
    try:
        return serialize_model(create_browser_session(db, body.run_id, body.allowed_hosts))
    except Exception as error:
        raise translate_errors(error) from error


@app.post("/browser/sessions/{session_id}/actions", status_code=201, dependencies=[Depends(require_control_token)])
def browser_actions_create(session_id: str, body: BrowserActionCreate, db: Session = Depends(get_db)) -> dict:
    try:
        return serialize_model(queue_browser_action(db, session_id, body.action, body.arguments, body.approval_id))
    except Exception as error:
        raise translate_errors(error) from error


@app.post("/browser/sessions/{session_id}/execute-next", dependencies=[Depends(require_control_token)])
def browser_actions_execute(session_id: str, db: Session = Depends(get_db)) -> dict | None:
    try:
        action = run_browser_worker_once(db, session_id)
        return serialize_model(action) if action else None
    except Exception as error:
        raise translate_errors(error) from error


from .providers_api import router as providers_router

app.include_router(providers_router)
# The desktop allowlist excludes A2A. Importing its bridge nevertheless
# bootstraps the legacy graph-engine database (including PostgreSQL-only
# indexes). Do not touch that schema from the isolated SQLite sidecar.
if os.environ.get("FORGE_CONTROL_DESKTOP_ONLY") != "1":
    from forge_pge.forge_a2a.server import router as a2a_router

    app.include_router(a2a_router)

app.include_router(inbox_router, dependencies=[Depends(require_control_token)])

from .personal_memory import router as memory_router

app.include_router(memory_router, dependencies=[Depends(require_control_token)])
