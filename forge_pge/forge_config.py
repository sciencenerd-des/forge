"""Forge runtime configuration — the single source of truth for every
machine-specific value: paths, the database URL, the default project, and model
provider profiles.

Everything resolves from environment variables with sane defaults rooted at
``FORGE_HOME`` (default ``~/.forge``). This is what makes Forge plug-and-play:
there are no hardcoded home paths, project ids, database names, or model
backends anywhere in the engine — they all funnel through here.

Override anything via a ``.env`` file or real environment variables; see
``.env.example`` for the full list.
"""
from __future__ import annotations

import os
from pathlib import Path

from forge_pge.forge_runtime.credentials import resolve

# ---------------------------------------------------------------------------
# Home + filesystem layout
# ---------------------------------------------------------------------------

def home() -> Path:
    """Forge's writable home directory (created on demand)."""
    p = Path(os.getenv("FORGE_HOME", str(Path.home() / ".forge"))).expanduser()
    p.mkdir(parents=True, exist_ok=True)
    return p


def repo_root() -> Path:
    """Return the checkout root, or the package root for an installed wheel."""
    package = Path(__file__).resolve().parent
    if (package.parent / "pyproject.toml").is_file() and (package.parent / "run_pge.py").is_file():
        return package.parent
    return package


def workspaces_root() -> Path:
    """Root under which the loop creates each project's own working directory.
    Never the framework tree itself — see :func:`forbidden_workspaces`."""
    p = Path(os.getenv("FORGE_WORKSPACES", str(home() / "workspaces"))).expanduser()
    p.mkdir(parents=True, exist_ok=True)
    return p


def state_db_path() -> str:
    """SQLite gateway/state mirror path (read by the engine + tools_db)."""
    return os.getenv("FORGE_STATE_DB", str(home() / "state.db"))


def tooldocs_db_path() -> str:
    """Tool-documentation SQLite DB. Ships in the repo under ``tools_db/`` and
    is overridable for a writable copy."""
    default = str(repo_root() / "tools_db" / "tool_docs.db")
    return os.getenv("FORGE_TOOLDOCS_DB", default)


def forbidden_workspaces() -> set[str]:
    """Directories the loop must NEVER treat as a project workspace — operating
    here would let the executor mutate Forge's own source or home."""
    extra = {p for p in os.getenv("FORGE_FORBIDDEN_WORKSPACES", "").split(os.pathsep) if p}
    return {str(repo_root()), str(home())} | extra


# ---------------------------------------------------------------------------
# Databases
# ---------------------------------------------------------------------------

def database_url() -> str:
    """Engine database (Postgres — the engine relies on ARRAY columns).

    Default matches the bundled ``docker-compose.yml`` Postgres service so
    ``docker compose up`` is plug-and-play. Override with ``DATABASE_URL``.
    """
    return os.getenv(
        "DATABASE_URL",
        "postgresql://forge:forge@localhost:5432/forge",
    )


def control_database_url() -> str:
    """Control-plane (GUI) database. Lightweight; defaults to local SQLite."""
    return os.getenv(
        "FORGE_CONTROL_DATABASE_URL",
        os.getenv("DATABASE_URL", f"sqlite:///{home() / 'forge-control.db'}"),
    )


# ---------------------------------------------------------------------------
# Default project (resolve-or-create — never a hardcoded UUID)
# ---------------------------------------------------------------------------

def default_project_id() -> str | None:
    """Env-pinned default project id, if any. When unset, callers should
    resolve-or-create via :func:`ensure_default_project`."""
    return os.getenv("FORGE_DEFAULT_PROJECT") or None


def ensure_default_project(db, name: str = "default") -> str:
    """Return the default project's id, creating one on first run so the loop
    never depends on a specific user's UUID. Honors ``FORGE_DEFAULT_PROJECT``."""
    from forge_pge.app.models import ForgeProject
    pinned = default_project_id()
    if pinned:
        row = db.query(ForgeProject).filter(ForgeProject.id == pinned).first()
        if row:
            return row.id
    row = (db.query(ForgeProject)
           .filter(ForgeProject.name == name)
           .order_by(ForgeProject.created_at.asc()).first())
    if row:
        return row.id
    repo = str(workspaces_root() / name)
    Path(repo).mkdir(parents=True, exist_ok=True)
    proj = ForgeProject(id=pinned, name=name, repo_path=repo,
                         description="Default Forge project (auto-created).")
    db.add(proj)
    db.commit()
    return proj.id


# ---------------------------------------------------------------------------
# Model providers (generic OpenAI-compatible — LM Studio / Ollama / vLLM / cloud)
# ---------------------------------------------------------------------------

DEFAULT_BASE_URL = "http://localhost:1234/v1"
DEFAULT_MODEL = "google/gemma-4-12b-qat"
DEFAULT_API_KEY = "not-needed"
DEFAULT_TIMEOUT = 300.0

# Roles whose model can be routed independently (a coding-specialist on the
# executor/planner, a general model on the rest, for example).
ROLES = ("planner", "executor", "auditor", "evaluator", "steward", "general")


def provider_for(role: str = "general") -> dict:
    """Resolve the OpenAI-compatible provider profile for a loop role.

    Precedence (per field): role-specific env -> global env -> default. e.g.
    ``PGE_EXECUTOR_MODEL`` > ``LLM_MODEL`` > built-in default; and
    ``FORGE_EXECUTOR_BASE_URL`` > ``FORGE_LLM_BASE_URL`` > built-in default.
    """
    from forge_pge.forge_runtime.local_provider import BASE_URL, active_local_provider
    binding = active_local_provider()
    if binding is not None:
        # Credential is held exclusively by strict transport; legacy helpers
        # cannot inherit a cloud API key through this profile.
        return {"model": binding.model_id, "base_url": BASE_URL, "api_key": "not-needed",
                "timeout": binding.timeout, "max_retries": 0}
    profile = resolve(role, {
        "model": os.getenv("LLM_MODEL", DEFAULT_MODEL),
        "base_url": os.getenv("FORGE_LLM_BASE_URL", os.getenv("LLM_BASE_URL", DEFAULT_BASE_URL)),
        "api_key": os.getenv("FORGE_LLM_API_KEY", DEFAULT_API_KEY),
        "timeout": os.getenv("FORGE_LLM_TIMEOUT", str(DEFAULT_TIMEOUT)),
        "max_retries": os.getenv("FORGE_LLM_MAX_RETRIES", "0"),
    })
    return {
        **profile,
        "timeout": float(profile["timeout"]),
        "max_retries": max(0, int(profile["max_retries"])),
    }


def llm_dialect(role: str = "general") -> str:
    """Return the wire dialect for a role's resolved provider."""
    from forge_pge.forge_runtime.local_provider import active_local_provider
    if active_local_provider() is not None:
        return "openai"
    upper = role.upper()
    forced = os.getenv(f"FORGE_{upper}_DIALECT") or os.getenv("FORGE_LLM_DIALECT")
    if forced:
        value = forced.strip().lower()
        if value not in {"ollama", "openai"}:
            raise ValueError(f"unsupported LLM dialect: {forced}")
        return value
    return "ollama" if ":11434" in provider_for(role)["base_url"] else "openai"


def embedding_provider() -> dict:
    """Resolve optional embedding configuration without blocking core memory."""
    from forge_pge.forge_runtime.local_provider import BASE_URL, active_local_provider
    if active_local_provider() is not None:
        return {"enabled": False, "base_url": BASE_URL, "model": "", "api_key": "not-needed", "timeout": 1}
    return {
        "enabled": os.getenv("FORGE_EMBED_ENABLED", "true").lower() in {"1", "true", "yes", "on"},
        "base_url": os.getenv("FORGE_EMBED_BASE_URL", provider_for("general")["base_url"]).rstrip("/"),
        "model": os.getenv("FORGE_EMBED_MODEL", "text-embedding-nomic-embed-text-v1.5"),
        "api_key": os.getenv("FORGE_EMBED_API_KEY", DEFAULT_API_KEY),
        "timeout": float(os.getenv("FORGE_EMBED_TIMEOUT", "10")),
    }
