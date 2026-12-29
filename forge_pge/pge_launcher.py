"""Canonical detached launcher and lifecycle manifest for PGE runs."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from typing import Any, Mapping

from forge_pge import forge_config

ROOT = forge_config.repo_root()
RUN_DIR = forge_config.home() / "logs" / "pge_runs"
RUN_STATE = RUN_DIR / "runs.json"
# Use the interpreter Forge is running under (the project's venv), overridable.
PYTHON = Path(os.getenv("FORGE_PYTHON", sys.executable))


_manifest_lock = threading.RLock()
_lock_depth = threading.local()


def _serialized(fn):
    """Serialize manifest transactions across threads and local POSIX processes."""
    @wraps(fn)
    def wrapped(*args, **kwargs):
        with _manifest_lock:
            if getattr(_lock_depth, "held", False):
                return fn(*args, **kwargs)
            RUN_DIR.mkdir(parents=True, exist_ok=True)
            with (RUN_DIR / "runs.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                _lock_depth.held = True
                try:
                    return fn(*args, **kwargs)
                finally:
                    _lock_depth.held = False
                    fcntl.flock(lock, fcntl.LOCK_UN)
    return wrapped


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def process_is_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def load_run_state() -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(RUN_STATE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Invalid run manifest")
        return data
    except FileNotFoundError:
        return {}


def save_run_state(state: dict[str, dict[str, Any]]) -> None:
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    tmp = RUN_STATE.with_suffix(f".{os.getpid()}.tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        json.dump(state, handle, indent=2, sort_keys=True)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, RUN_STATE)
    _sync_run_dir()


def _sync_run_dir():
    fd = os.open(RUN_DIR, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _claim_path(run_id: str) -> Path:
    return RUN_DIR / f"claim-{uuid.UUID(run_id)}.json"


@contextmanager
def project_runner_lock(project_id: str):
    """The actual runner holds this project lock for its entire invocation.

    It is independent from the short manifest lock and releases on process
    death. This protects concurrent attached/detached runners on one host.
    """
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(project_id.encode("utf-8")).hexdigest()
    with (RUN_DIR / f"project-{key}.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("Project runner lock is already held") from exc
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def exclusive_project_runner(fn):
    @wraps(fn)
    def wrapped(project_id, *args, **kwargs):
        with project_runner_lock(project_id):
            return fn(project_id, *args, **kwargs)
    return wrapped


def _write_claim_exclusive(claim_path: Path, payload: dict[str, Any]) -> None:
    """Create a claim file atomically and exclusively so crashes never leave torn JSON."""
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    tmp = claim_path.with_suffix(f".{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("x", encoding="utf-8") as handle:
            json.dump(payload, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(tmp, claim_path)
        _sync_run_dir()
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def _replace_claim(claim_path: Path, payload: dict[str, Any]) -> None:
    """Atomically replace a corrupt/partial claim file under project_runner_lock."""
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    tmp = claim_path.with_suffix(f".{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("x", encoding="utf-8") as handle:
            json.dump(payload, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, claim_path)
        _sync_run_dir()
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


@_serialized
def abandon_bound_run(project_id: str, run_id: str) -> dict[str, Any]:
    """Operator-only recovery: seal an uncertain exact claim without signaling.

    A delayed child cannot pass identity verification after abandonment.
    This is not a retry, and says nothing about effects already performed.
    """
    record = load_run_state().get(project_id, {})
    if record.get("run_id") != run_id or not record.get("goal_id"):
        return {"status": "not_found"}
    if record.get("status") in ("completed", "blocked", "failed", "stopped", "abandoned"):
        return {"status": record["status"], "run_id": run_id}
    try:
        with project_runner_lock(project_id):
            claim_path = _claim_path(run_id)
            expected = {"run_id": run_id, "project_id": project_id, "goal_id": record["goal_id"]}
            if claim_path.exists():
                try:
                    existing = json.loads(claim_path.read_text(encoding="utf-8"))
                except json.JSONDecodeError:
                    # Seal a truncated/corrupt claim so operator recovery is never wedged.
                    _replace_claim(claim_path, expected)
                else:
                    if existing != expected:
                        return {"status": "error", "message": "Claim identity mismatch"}
            else:
                _write_claim_exclusive(claim_path, expected)
            update_run(project_id, run_id, status="abandoned", terminal_reason="operator_abandoned_uncertain_run",
                       previous_pid=record.get("pid"), pid=None, process_group=None, finished_at=_now())
            return {"status": "abandoned", "run_id": run_id, "effects": "unknown", "retry": False}
    except (RuntimeError, OSError, ValueError) as exc:
        return {"status": "error", "message": str(exc)}


def _persist_lifecycle(record: dict[str, Any], event_type: str) -> None:
    """Mirror detached lifecycle into canonical PostgreSQL control-plane tables."""
    from sqlalchemy import func, select

    from forge_pge.app.database import SessionLocal as PgeSession
    from forge_pge.app.models import ForgeGoal
    from forge_pge.control_plane.database import SessionLocal as ControlSession
    from forge_pge.control_plane.database import create_schema
    from forge_pge.control_plane.models import RunEventRecord, RunRecord

    project_id = record["project_id"]
    goal_id = record.get("goal_id")
    if not goal_id:
        with PgeSession() as pge_db:
            goal = (pge_db.query(ForgeGoal)
                    .filter(ForgeGoal.project_id == project_id,
                            ForgeGoal.status.in_(("active", "proposed")))
                    .order_by(ForgeGoal.created_at.desc()).first())
            goal_id = goal.id if goal else None
    if not goal_id:
        return

    create_schema()
    with ControlSession() as db:
        run = db.get(RunRecord, record["run_id"])
        if run is None:
            run = RunRecord(
                id=record["run_id"], project_id=project_id, goal_id=goal_id,
                provider_id=None if record.get("goal_id") else "lmstudio", max_turns=int(os.getenv("PGE_MAX_TURNS", "24")),
            )
            db.add(run)
            db.flush()
        if record.get("goal_id") and (run.goal_id != record["goal_id"] or run.project_id != project_id):
            raise RuntimeError("Run lifecycle identity mismatch")
        status = record.get("status", run.status)
        # Explicit detached runs are not lease-worker jobs. A worker must not
        # claim an active Popen supervisor just because its lease fields are NULL.
        run.status = f"detached_{status}" if record.get("goal_id") and status in (
            "launching", "starting", "running", "recovering", "unknown", "cancel_requested"
        ) else status
        run.turn = int(record.get("batch", run.turn or 0))
        run.heartbeat_at = datetime.now(timezone.utc)
        run.terminal_reason = record.get("terminal_reason") or record.get("failure")
        sequence = db.scalar(select(
            func.coalesce(func.max(RunEventRecord.sequence), 0) + 1
        ).where(RunEventRecord.run_id == run.id))
        db.add(RunEventRecord(
            run_id=run.id, sequence=sequence, event_type=event_type,
            actor="pge-supervisor", payload={
                key: value for key, value in record.items()
                if key not in {"traceback"} and isinstance(value, (str, int, float, bool, dict, list, type(None)))
            },
        ))
        db.commit()


@_serialized
def verify_bound_runner(project_id: str, goal_id: str, run_id: str) -> None:
    """Validate the child identity after parent commits the spawned PID."""
    claim = json.loads(_claim_path(run_id).read_text(encoding="utf-8"))
    record = load_run_state().get(project_id, {})
    if (claim != {"run_id": run_id, "project_id": project_id, "goal_id": goal_id}
            or record.get("run_id") != run_id or record.get("goal_id") != goal_id
            or record.get("pid") != os.getpid()
            or record.get("status") not in ("starting", "running")):
        raise RuntimeError("Detached runner does not match its durable claim")


@_serialized
def update_run(project_id: str, run_id: str, **changes: Any) -> bool:
    """Update only the matching run, preventing an old child overwriting a new run."""
    state = load_run_state()
    current = state.get(project_id)
    if not current or current.get("run_id") != run_id or current.get("status") == "abandoned":
        return False
    current.update(changes)
    current["updated_at"] = _now()
    state[project_id] = current
    save_run_state(state)
    _persist_lifecycle(current, f"run.{current.get('status', 'updated')}")
    return True


_TERMINAL_STATUSES = frozenset({"completed", "blocked", "stopped", "unknown", "failed", "abandoned"})


@_serialized
def finalize_run(project_id: str, run_id: str, *, decision: str, exit_code: int, finished_at: str) -> bool:
    """Atomically finalize a run without overwriting an already-terminal state."""
    state = load_run_state()
    current = state.get(project_id)
    if not current or current.get("run_id") != run_id or current.get("status") in _TERMINAL_STATUSES:
        return False
    current.update(
        status="blocked" if decision == "blocked" else "completed",
        final_decision=decision,
        cycles_to_done=current.get("batches_used"),
        finished_at=finished_at,
        exit_code=exit_code,
        updated_at=_now(),
    )
    state[project_id] = current
    save_run_state(state)
    _persist_lifecycle(current, f"run.{current['status']}")
    return True


@_serialized
def increment_run_metric(project_id: str, run_id: str, metric: str, amount: int) -> bool:
    """Increment one numeric manifest metric without emitting a DB event per LLM call."""
    if metric not in {"token_cost"} or not isinstance(amount, int) or amount < 0:
        raise ValueError("unsupported run metric increment")
    state = load_run_state()
    current = state.get(project_id)
    if not current or current.get("run_id") != run_id or current.get("status") == "abandoned":
        return False
    current[metric] = int(current.get(metric) or 0) + amount
    current["updated_at"] = _now()
    state[project_id] = current
    save_run_state(state)
    return True


def _signal_group(pgid: int, sig: int) -> bool:
    """Signal a whole process group; return False if it no longer exists."""
    try:
        os.killpg(pgid, sig)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def terminate_process_group(pgid: int | None, leader_pid: int | None,
                            grace_seconds: float = 10.0) -> str:
    """Stop a detached run's whole process group and report how it ended.

    SIGTERM the group, poll the leader for ``grace_seconds``, then escalate to
    SIGKILL. Returns one of ``already_dead`` / ``terminated`` / ``killed``. This
    is the single place that knows how to actually stop a run, so a suite
    timeout can never leave orphaned work behind.
    """
    if not isinstance(pgid, int) or pgid <= 0:
        return "already_dead"
    liveness_pid = leader_pid if isinstance(leader_pid, int) and leader_pid > 0 else pgid
    if not process_is_alive(liveness_pid):
        return "already_dead"
    if not _signal_group(pgid, signal.SIGTERM):
        return "already_dead"
    deadline = time.monotonic() + max(0.0, grace_seconds)
    while time.monotonic() < deadline:
        _reap(liveness_pid)  # a terminated-but-unreaped child looks alive to os.kill(pid, 0)
        if not process_is_alive(liveness_pid):
            return "terminated"
        time.sleep(0.1)
    _reap(liveness_pid)
    if not process_is_alive(liveness_pid):
        return "terminated"
    _signal_group(pgid, signal.SIGKILL)
    # Block-reap the leader if it is our direct child so it does not linger.
    try:
        os.waitpid(liveness_pid, 0)
    except (ChildProcessError, OSError):
        pass
    return "killed"


def _reap(pid: int) -> None:
    """Non-blocking reap of ``pid`` if it is our child; harmless otherwise."""
    try:
        os.waitpid(pid, os.WNOHANG)
    except (ChildProcessError, OSError):
        pass


@_serialized
def terminate_run(project_id: str, run_id: str, reason: str, *,
                  grace_seconds: float = 10.0, status: str = "stopped") -> dict[str, Any]:
    """Terminate a run's process group and atomically finalize its manifest.

    Reused by the control-plane stop endpoint and every eval timeout/error path,
    so termination and lifecycle persistence never drift between call sites.
    """
    state = load_run_state()
    current = state.get(project_id)
    if not current or current.get("run_id") != run_id:
        return {"status": "not_found", "project_id": project_id, "run_id": run_id}
    if current.get("goal_id"):
        if current.get("status") in ("completed", "failed", "blocked", "stopped", "abandoned"):
            return {"status": current["status"], "project_id": project_id, "run_id": run_id}
        # Never signal an unverified PID. Cooperatively request cancellation
        # for this exact claim; only the runner may acknowledge it as stopped.
        update_run(project_id, run_id, cancel_requested_at=_now(), cancel_reason=reason)
        return {"status": "cancel_requested", "project_id": project_id, "run_id": run_id,
                "reason": "Waiting for runner acknowledgement; no OS signal sent"}
    pgid = current.get("process_group") or current.get("pid")
    disposition = terminate_process_group(pgid, current.get("pid"), grace_seconds)
    update_run(project_id, run_id, status=status, terminal_reason=reason,
               finished_at=_now(), termination=disposition)
    return {"status": status, "project_id": project_id, "run_id": run_id,
            "termination": disposition, "reason": reason}


@_serialized
def launch_pge(
    project_id: str,
    source: str,
    invocation: dict[str, Any] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    goal_id: str | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Launch PGE independently of the gateway and verify that startup succeeded."""
    if not project_id:
        return {"status": "error", "message": "project_id is required"}

    if run_id and not goal_id:
        return {"status": "error", "message": "Explicit run identity requires a goal ID"}
    if goal_id:
        try:
            # IDs are immutable; reject an invalid idempotency key.
            run_id = str(uuid.UUID(run_id)) if run_id else str(uuid.uuid4())
            path = _claim_path(run_id)
            if path.exists():
                claim = json.loads(path.read_text(encoding="utf-8"))
                if (claim.get("run_id"), claim.get("project_id"), claim.get("goal_id")) != (run_id, project_id, goal_id):
                    return {"status": "error", "message": "Run identity already bound to another goal"}
                current = load_run_state().get(project_id, {})
                return {"status": "success" if current.get("run_id") == run_id and current.get("status") in ("starting", "running", "recovering", "completed") else "error", "started": False, "replayed": True,
                        "run_id": run_id, "goal_id": goal_id,
                        "run_status": current.get("status") if current.get("run_id") == run_id else "unknown"}
            from forge_pge.app.database import SessionLocal
            from forge_pge.engine.runtime import active_goal_query
            with SessionLocal() as db:
                goal = active_goal_query(db, project_id, goal_id)
                if goal.status not in ("active", "proposed"):
                    return {"status": "error", "message": "Explicit goal is not actionable"}
        except Exception as exc:
            return {"status": "error", "message": f"Goal claim rejected: {type(exc).__name__}"}

    state = load_run_state()
    existing = state.get(project_id, {})
    if existing.get("goal_id") and existing.get("status") not in ("completed", "failed", "blocked", "stopped", "abandoned"):
        return {"status": "error", "message": "Existing explicit run has unresolved lifecycle; no replacement launched",
                "run_id": existing.get("run_id")}
    if goal_id and process_is_alive(existing.get("pid")):
        return {"status": "error", "message": "Project already has a live runner"}
    if process_is_alive(existing.get("pid")):
        # Spread the manifest first: its stale lifecycle status ("running",
        # "stopped") must not clobber the launch verdict, which callers gate on.
        return {**existing, "status": "success", "started": False, "already_running": True}

    try:
        with project_runner_lock(project_id):
            pass
    except RuntimeError:
        return {"status": "error", "message": "Project runner lock is already held"}
    run_id = run_id or str(uuid.uuid4())
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    log_path = RUN_DIR / f"{stamp}_{project_id[:8]}_{run_id[:8]}.log"
    record = {
        "run_id": run_id,
        "project_id": project_id,
        "source": source,
        "status": "launching",
        "started_at": _now(),
        "updated_at": _now(),
        "log": str(log_path),
        "launcher_pid": os.getpid(),
        "invocation": invocation or {},
    }
    if goal_id:
        record["goal_id"] = goal_id
        # Reserve the project in the manifest before writing the immutable claim.
        # If interrupted at either step, no replacement for this project is started.
    state[project_id] = record
    save_run_state(state)
    if goal_id:
        _write_claim_exclusive(_claim_path(run_id), {"run_id": run_id, "project_id": project_id, "goal_id": goal_id})
    _persist_lifecycle(record, "run.launching")

    try:
        with log_path.open("w", encoding="utf-8") as log_file:
            proc = subprocess.Popen(
                [str(PYTHON), "-u", "-m", "forge_pge.run_pge", "--project", project_id,
                 "--run-id", run_id, *(["--goal-id", goal_id] if goal_id else [])],
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                cwd=ROOT,
                env={
                    **os.environ,
                    **(env or {}),
                    "LLM_MODEL": (env or {}).get(
                        "LLM_MODEL", os.getenv("LLM_MODEL", "google/gemma-4-12b-qat")
                    ),
                    "PGE_PLANNER_MODEL": (env or {}).get(
                        "PGE_PLANNER_MODEL", os.getenv("PGE_PLANNER_MODEL", "omnicoder-9b-q8")
                    ),
                    "PGE_EXECUTOR_MODEL": (env or {}).get(
                        "PGE_EXECUTOR_MODEL", os.getenv("PGE_EXECUTOR_MODEL", "omnicoder-9b-q8")
                    ),
                    "FORGE_PROJECT_ID": project_id,
                    "FORGE_RUN_ID": run_id,
                },
                start_new_session=True,
                close_fds=True,
            )
        update_run(project_id, run_id, pid=proc.pid, process_group=proc.pid, status="starting")
        time.sleep(0.35)
        exit_code = proc.poll()
        if exit_code is not None:
            update_run(project_id, run_id, status="failed", exit_code=exit_code,
                       finished_at=_now(), failure="runner exited during startup")
            return {"status": "error", "message": "PGE runner exited during startup",
                    "exit_code": exit_code, "run_id": run_id, "log": str(log_path)}
    except Exception as exc:
        update_run(project_id, run_id, status="unknown" if goal_id else "failed", finished_at=_now(), failure=str(exc))
        return {"status": "error", "message": str(exc), "run_id": run_id, "log": str(log_path)}

    return {"status": "success", "started": True, "run_id": run_id, "pid": proc.pid,
            "log": str(log_path), "source": source, **({"goal_id": goal_id} if goal_id else {}),
            "note": "Detached PGE supervisor started; lifecycle is durable in PostgreSQL."}
