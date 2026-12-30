from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError

from forge_pge import forge_config
from forge_pge.pge_launcher import load_run_state, process_is_alive

GATEWAY_PROCESS_MARKER = os.getenv("FORGE_GATEWAY_PROCESS_MARKER", "forge gateway run")

# Monkeypatch hook for unit tests; lazily resolved from forge_pge.app.database otherwise.
SessionLocal: Any = None


def _session_local() -> Any:
    if SessionLocal is not None:
        return SessionLocal
    from forge_pge.app.database import SessionLocal as AppSessionLocal

    return AppSessionLocal


def get_config_snapshot() -> dict[str, Any]:
    """Resolved Forge configuration for the operator console — the real,
    env-driven provider + paths, so the GUI reflects exactly what a run will use.
    No secrets are returned (only the env var name backing the API key)."""
    prov = forge_config.provider_for("executor")
    db_url = forge_config.database_url()
    return {
        "home": str(forge_config.home()),
        "workspaces": str(forge_config.workspaces_root()),
        "database": db_url.split("@")[-1] if "@" in db_url else db_url,
        "default_project": forge_config.default_project_id() or "auto (resolve-or-create)",
        "provider": {
            "base_url": prov["base_url"],
            "model": prov["model"],
            "kind": _provider_kind(prov["base_url"]),
        },
        "roles": {
            role: forge_config.provider_for(role)["model"]
            for role in ("planner", "executor", "auditor", "evaluator", "steward")
        },
    }


def _provider_kind(base_url: str) -> str:
    u = base_url.lower()
    if ":1234" in u or "lmstudio" in u:
        return "LM Studio"
    if ":11434" in u or "ollama" in u:
        return "Ollama"
    if "openai.com" in u:
        return "OpenAI"
    if "anthropic" in u:
        return "Anthropic"
    if "localhost" in u or "127.0.0.1" in u:
        return "Local (OpenAI-compatible)"
    return "OpenAI-compatible"


def list_project_snapshots() -> list[dict[str, Any]]:
    return _list_project_snapshots()


def _list_project_snapshots() -> list[dict[str, Any]]:
    """Projects with their newest goal and task progress — for the Projects view."""
    from forge_pge.app.models import ForgeGoal, ForgeProject, ForgeTask

    out: list[dict[str, Any]] = []
    with _session_local()() as db:
        project_rows = db.query(ForgeProject).order_by(ForgeProject.created_at.desc()).all()
        if not project_rows:
            return out
        project_ids = [p.id for p in project_rows]
        goals_by_project: dict[str, list[Any]] = {pid: [] for pid in project_ids}
        for g in (db.query(ForgeGoal)
                  .filter(ForgeGoal.project_id.in_(project_ids))
                  .order_by(ForgeGoal.created_at.desc()).all()):
            goals_by_project[g.project_id].append(g)
        task_counts: dict[str, tuple[int, int]] = {}
        for pid, status, cnt in (db.query(ForgeTask.project_id, ForgeTask.status, func.count(ForgeTask.id))
                                 .filter(ForgeTask.project_id.in_(project_ids))
                                 .group_by(ForgeTask.project_id, ForgeTask.status).all()):
            total, completed = task_counts.get(pid, (0, 0))
            task_counts[pid] = (total + cnt, completed + (cnt if status == "completed" else 0))
        for project in project_rows:
            goals = goals_by_project.get(project.id, [])
            task_total, task_completed = task_counts.get(project.id, (0, 0))
            active_goal = next((g for g in goals if g.status == "active"), goals[0] if goals else None)
            out.append({
                "id": project.id,
                "name": project.name,
                "repo_path": project.repo_path,
                "goal_count": len(goals),
                "active_goal": active_goal.title if active_goal else None,
                "active_goal_status": active_goal.status if active_goal else None,
                "task_total": task_total,
                "task_completed": task_completed,
            })
    return out


def get_system_snapshot() -> dict[str, Any]:
    """Return read-only local process health for the operator console."""
    gateway_pid = _find_process(GATEWAY_PROCESS_MARKER)
    manifests = load_run_state()
    active_runs = sum(
        process_is_alive(manifest.get("pid"))
        for manifest in manifests.values()
    )
    return {
        "control_plane": {"status": "running", "pid": os.getpid()},
        "gateway": {
            "status": "running" if gateway_pid else "stopped",
            "pid": gateway_pid,
        },
        "active_pge_runs": active_runs,
    }


def list_runtime_snapshots() -> list[dict[str, Any]]:
    return _list_runtime_snapshots()


def _list_runtime_snapshots() -> list[dict[str, Any]]:
    manifests = load_run_state()
    snapshots: list[dict[str, Any]] = []
    if not manifests:
        return snapshots
    try:
        from forge_pge.app.models import (
            ForgeFileChange,
            ForgeGoal,
            ForgeProject,
            ForgeTask,
            ForgeTestRun,
        )

        with _session_local()() as db:
            project_ids = list(manifests.keys())
            projects = {row.id: row for row in db.query(ForgeProject).filter(ForgeProject.id.in_(project_ids)).all()}
            pinned_goal_ids = [m["goal_id"] for m in manifests.values() if m.get("goal_id")]
            fallback_project_ids = [pid for pid, m in manifests.items() if not m.get("goal_id")]
            goals_by_id: dict[str, Any] = {}
            if pinned_goal_ids:
                for g in db.query(ForgeGoal).filter(ForgeGoal.id.in_(pinned_goal_ids)).all():
                    goals_by_id[g.id] = g
            latest_goal_by_project: dict[str, Any] = {}
            if fallback_project_ids:
                for g in (db.query(ForgeGoal)
                          .filter(ForgeGoal.project_id.in_(fallback_project_ids))
                          .order_by(ForgeGoal.created_at.desc()).all()):
                    latest_goal_by_project.setdefault(g.project_id, g)
            resolved_goals: dict[str, Any] = {}
            goal_ids: list[str] = []
            for project_id, manifest in manifests.items():
                if manifest.get("goal_id"):
                    g = goals_by_id.get(manifest["goal_id"])
                    goal = g if g is not None and g.project_id == project_id else None
                else:
                    goal = latest_goal_by_project.get(project_id)
                resolved_goals[project_id] = goal
                if goal is not None:
                    goal_ids.append(goal.id)
            tasks_by_key: dict[tuple[str, str], list[Any]] = {}
            all_task_ids: list[str] = []
            if goal_ids:
                for task in (db.query(ForgeTask)
                             .filter(ForgeTask.project_id.in_(project_ids), ForgeTask.goal_id.in_(goal_ids))
                             .order_by(ForgeTask.created_at.asc()).all()):
                    tasks_by_key.setdefault((task.project_id, task.goal_id), []).append(task)
                    all_task_ids.append(task.id)
            file_counts: dict[str, int] = {}
            test_counts: dict[str, int] = {}
            if all_task_ids:
                file_counts = dict(
                    db.query(ForgeFileChange.task_id, func.count(ForgeFileChange.id))
                    .filter(ForgeFileChange.task_id.in_(all_task_ids))
                    .group_by(ForgeFileChange.task_id).all()
                )
                test_counts = dict(
                    db.query(ForgeTestRun.task_id, func.count(ForgeTestRun.id))
                    .filter(ForgeTestRun.task_id.in_(all_task_ids))
                    .group_by(ForgeTestRun.task_id).all()
                )
            for project_id, manifest in manifests.items():
                project = projects.get(project_id)
                goal = resolved_goals[project_id]
                tasks = tasks_by_key.get((project_id, goal.id), []) if goal else []
                file_count = sum(file_counts.get(t.id, 0) for t in tasks)
                test_count = sum(test_counts.get(t.id, 0) for t in tasks)
                snapshots.append(_runtime_snapshot(
                    project_id, manifest, project, goal, tasks, file_count, test_count
                ))
    except SQLAlchemyError:
        # The manifest is the durable source for run identity, status, logs,
        # and heartbeats. A control-plane database outage must not turn an
        # observable run into an HTTP 500 or force the operator UI offline.
        snapshots = [_runtime_snapshot(project_id, manifest)
                     for project_id, manifest in manifests.items()]
    return sorted(snapshots, key=lambda item: item.get("updated_at") or "", reverse=True)


def _runtime_snapshot(
    project_id: str,
    manifest: dict[str, Any],
    project: Any = None,
    goal: Any = None,
    tasks: list[Any] | None = None,
    file_count: int = 0,
    test_count: int = 0,
) -> dict[str, Any]:
    tasks = tasks or []
    active = next((task for task in tasks if task.status == "active"), None)
    status = manifest.get("status", "unknown")
    if manifest.get("goal_id"):
        if status in {"starting", "running", "launching", "recovering"}:
            if not process_is_alive(manifest.get("pid")):
                status = "unknown"
            elif manifest.get("cancel_requested_at"):
                status = "cancel_requested"
    elif status in {"starting", "running", "launching"} and not process_is_alive(manifest.get("pid")):
        status = "stopped"
    log_tail = _tail(manifest.get("log"))
    return {
        "id": manifest.get("run_id"),
        "project_id": project_id,
        "project_name": project.name if project else project_id,
        "goal_id": goal.id if goal else manifest.get("goal_id"),
        "goal_title": goal.title if goal else ("Bound goal unavailable" if manifest.get("goal_id") else manifest.get("invocation", {}).get("goal", "No goal")),
        "status": status,
        "current_node": _current_node(log_tail),
        "batch": manifest.get("batch", 0),
        "pid": manifest.get("pid"),
        "updated_at": manifest.get("updated_at"),
        "active_task": active.title if active else None,
        "attempt_count": active.attempt_count if active else 0,
        "no_progress_count": active.no_progress_count if active else 0,
        "task_total": len(tasks),
        "task_completed": sum(task.status == "completed" for task in tasks),
        "file_count": file_count,
        "test_count": test_count,
        "log_tail": log_tail,
        "model": None if manifest.get("goal_id") else forge_config.provider_for("executor")["model"],
    }


def _tail(path: str | None, lines: int = 12) -> list[str]:
    if not path:
        return []
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace").splitlines()[-lines:]
    except OSError:
        return []


def _current_node(lines: list[str]) -> str:
    text = "\n".join(lines).lower()
    for node in ("evaluator", "executor", "auditor", "planner"):
        if node in text:
            return node
    return "waiting"


def _find_process(marker: str) -> int | None:
    try:
        result = subprocess.run(
            ["pgrep", "-f", marker],
            capture_output=True,
            text=True,
            timeout=1,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    for value in result.stdout.splitlines():
        try:
            pid = int(value)
        except ValueError:
            continue
        if pid != os.getpid() and process_is_alive(pid):
            return pid
    return None
