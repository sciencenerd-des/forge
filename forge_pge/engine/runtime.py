import os

from forge_pge import forge_config
from forge_pge.app.models import ForgeGoal, ForgeProject, ForgeTask


# A per-project workspaces ROOT, resolved from config. We NEVER fall back to the
# framework's own source tree — doing so made the executor "work" in the wrong
# directory, record nothing, then hunt for files that were never created there
# (the hallucinated-search loop). See forge_config.workspaces_root().
WORKSPACES_ROOT = str(forge_config.workspaces_root())
DEFAULT_WORKSPACE = WORKSPACES_ROOT  # retained name; no longer the framework dir


class GoalBindingError(RuntimeError):
    """The explicitly selected goal cannot safely continue."""


def active_goal_query(db, project_id: str, goal_id: str | None = None):
    """Return the newest unfinished goal, falling back to the newest goal."""
    query = db.query(ForgeGoal).filter(ForgeGoal.project_id == project_id)
    if goal_id is not None:
        goal = query.filter(ForgeGoal.id == goal_id).first()
        if goal is None:
            raise GoalBindingError("Bound goal is missing or belongs to another project")
        return goal
    goal = (query.filter(ForgeGoal.status != "completed")
            .order_by(ForgeGoal.created_at.desc()).first())
    return goal or query.order_by(ForgeGoal.created_at.desc()).first()


def state_goal(db, state):
    goal = active_goal_query(db, state["project_id"], state.get("bound_goal_id"))
    if state.get("bound_goal_id") and goal.status not in ("active", "proposed"):
        raise GoalBindingError("Bound goal is not actionable")
    return goal


def assert_bound_task(db, state):
    if not state.get("bound_goal_id"):
        return
    goal = state_goal(db, state)
    task = state.get("active_task")
    if task and not db.query(ForgeTask).filter(
        ForgeTask.project_id == state["project_id"], ForgeTask.goal_id == goal.id,
        ForgeTask.id == task.id, ForgeTask.status == "active",
    ).first():
        raise GoalBindingError("Active task is not within the bound goal")


# Directories the loop must NEVER treat as a project workspace — operating
# here would let the executor mutate the framework / agent source itself.
_FORBIDDEN_WORKSPACES = forge_config.forbidden_workspaces()


def project_workspace(db, project_id: str) -> str:
    """Resolve (and CREATE if needed) the project's own directory.

    A declared repo_path that does not yet exist is CREATED — never silently
    redirected to a fallback. If no repo_path is set, a dedicated per-project
    directory under WORKSPACES_ROOT is used. The framework's own source trees
    are forbidden as workspaces.
    """
    project = db.query(ForgeProject).filter(ForgeProject.id == project_id).first()
    candidate = project.repo_path if project else None
    if candidate:
        candidate = os.path.abspath(os.path.expanduser(candidate))
        if candidate.rstrip("/") in {f.rstrip("/") for f in _FORBIDDEN_WORKSPACES}:
            candidate = None  # never operate in framework source
    if not candidate:
        candidate = os.path.join(WORKSPACES_ROOT, f"project_{project_id[:12]}")
    try:
        os.makedirs(candidate, exist_ok=True)
        # Persist the resolved path so searches/tests/evidence all agree.
        if project is not None and project.repo_path != candidate:
            project.repo_path = candidate
            db.commit()
    except Exception as e:
        print(f"project_workspace: could not create {candidate}: {e}")
    return candidate
