"""Fixed local sidecar entry point for the Rust desktop host."""
from __future__ import annotations

import importlib.util
import json
import os
import re
import socket
import sys
from contextlib import asynccontextmanager
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from threading import Thread

import uvicorn
from fastapi import Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.routing import compile_path

from .desktop_contract import PROTOCOL, build_identity, matches_pair


def runtime_profile() -> dict:
    """Identify the installed desktop profile without importing orjson."""
    def installed(name):
        try:
            return version(name)
        except PackageNotFoundError:
            return None

    lean = installed("forge-pge-desktop-runtime")
    full = installed("forge-pge")
    if sys.modules.get("orjson") is not None:
        available = True
    else:
        try:
            available = importlib.util.find_spec("orjson") is not None
        except ValueError:
            available = False
    if lean and (full or available):
        raise RuntimeError("Desktop-only runtime requires a clean environment without the full Forge package or orjson.")
    return {
        "kind": "desktop-only" if lean else "full-or-source",
        "version": lean or full,
        "orjson_available": available,
        **build_identity(),
    }


def require_pair(revision: str, protocol: int) -> None:
    """Fail before application imports or database creation."""
    if not matches_pair(runtime_profile(), revision, protocol):
        raise RuntimeError("Install the matching desktop-only runtime wheel in a clean environment.")


class Project(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    name: str = Field(min_length=1, max_length=120)
    checkout: str = Field(min_length=1, max_length=4096)


class DesktopConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    python: str
    projects: list[Project] = Field(default_factory=list, max_length=100)


# The sidecar itself also omits legacy runtime start/stop, provider writes,
# workers, browser automation, and external actions.
ROUTES = {
    "/health": {"GET"},
    "/runtime/system": {"GET"},
    "/runtime/config": {"GET"},
    "/runtime/projects": {"GET"},
    "/runtime/runs": {"GET"},
    "/approvals": {"GET"},
    "/repo-watch/receipts": {"GET"},
    "/repo-watch/schedules": {"GET"},
    "/repo-watch/projects/{project_id}/schedule": {"PUT", "POST", "DELETE"},
    "/repo-watch/projects/{project_id}/check": {"POST"},
    "/repo-watch/local-model": {"POST"},
    "/memory/projects/{project_id}": {"GET"},
    "/memory/projects/{project_id}/{key}": {"PUT", "DELETE"},
    "/inbox/sessions": {"GET", "POST"},
    "/inbox/sessions/{session_id}/tasks": {"GET", "POST"},
    "/inbox/sessions/{session_id}/events": {"GET"},
    **{"/inbox/sessions/{session_id}/tasks/{task_id}/" + name: {"POST"}
       for name in ("decision", "revoke", "recover", "run", "preflight", "code", "cancel")},
}


def configured_projects(config: DesktopConfig) -> dict[str, dict]:
    projects = {}
    for project in config.projects:
        if project.id in projects:
            raise ValueError("Duplicate registered project ID.")
        checkout = Path(project.checkout)
        if not checkout.is_absolute():
            raise ValueError("Registered checkouts require absolute paths.")
        # An unavailable removable volume can still be displayed. Existing
        # exact checkout/commit checks gate every operation that needs it.
        projects[project.id] = {"id": project.id, "name": project.name, "repo_path": str(checkout)}
    return projects


def application(config, listener, ready_path):
    profile = runtime_profile()
    from . import api, inbox, repo_watch_schedule

    projects = configured_projects(config)

    def registered(project_id):
        row = projects.get(project_id)
        return row["repo_path"] if row else None

    api.list_project_snapshots = lambda: list(projects.values())
    api.project_checkout = inbox.project_checkout = repo_watch_schedule.project_checkout = registered
    api.list_runtime_snapshots = lambda: []
    api.get_system_snapshot = lambda: {
        "control_plane": {"pid": os.getpid(), "status": "running"},
        "gateway": {"pid": None, "status": "stopped"},
        "active_pge_runs": 0,
    }
    api.get_config_snapshot = lambda: {
        "home": os.environ["FORGE_HOME"],
        "workspaces": "Registered in runtime.json",
        "database": "Desktop SQLite",
        "default_project": "",
        "provider": {"kind": "Per approved task", "base_url": "", "model": ""},
        "roles": {},
        "runtime_profile": profile,
    }
    app = api.app
    exact_routes = {path: methods for path, methods in ROUTES.items() if "{" not in path}
    pattern_routes = [(compile_path(path)[0], methods) for path, methods in ROUTES.items() if "{" in path]

    @app.middleware("http")
    async def desktop_routes(request: Request, call_next):
        path, method = request.url.path, request.method
        allowed = exact_routes.get(path)
        if allowed is not None:
            ok = method in allowed
        else:
            ok = any(method in methods and pattern.fullmatch(path) for pattern, methods in pattern_routes)
        if not ok:
            return JSONResponse({"detail": "Route unavailable in desktop mode."}, status_code=404)
        return await call_next(request)

    original = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(instance):
        async with original(instance):
            info = {"pid": os.getpid(), "port": listener.getsockname()[1]}
            staged = ready_path.with_suffix(".tmp")
            staged.write_text(json.dumps(info), encoding="utf-8")
            staged.replace(ready_path)
            try:
                yield
            finally:
                ready_path.unlink(missing_ok=True)

    app.router.lifespan_context = lifespan
    return app


def _read_config_bytes(path: str) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        import stat
        if not stat.S_ISREG(info.st_mode) or info.st_size > 65536:
            raise SystemExit("Use an ordinary runtime.json within the size limit.")
        with os.fdopen(fd, "rb", closefd=False) as file:
            raw = file.read(65537)
        if len(raw) > 65536:
            raise SystemExit("Desktop runtime configuration is too large.")
        return raw
    finally:
        os.close(fd)


def main():
    os.umask(0o077)
    if not re.fullmatch(r"[a-f0-9]{64}", os.environ.get("FORGE_CONTROL_TOKEN", "")):
        raise SystemExit("Desktop runtime requires a fresh host credential.")
    expected = os.environ.get("FORGE_DESKTOP_EXPECTED_REVISION")
    if expected is not None:
        require_pair(expected, PROTOCOL)
    # The trusted host launches this process in its private state directory.
    # A fixed relative URL keeps filesystem characters out of URL parsing.
    home = os.environ.get("FORGE_HOME", "")
    if not home or Path.cwd().resolve() != Path(home).resolve():
        raise SystemExit("Desktop runtime must start with cwd set to FORGE_HOME.")
    os.environ["FORGE_CONTROL_DATABASE_URL"] = "sqlite:///./control.db"
    os.environ["DATABASE_URL"] = "sqlite:///./control.db"
    os.environ["FORGE_CONTROL_DESKTOP_ONLY"] = "1"
    raw = _read_config_bytes(os.environ["FORGE_DESKTOP_CONFIG"])
    config = DesktopConfig.model_validate_json(raw)
    ready = Path(os.environ["FORGE_DESKTOP_READY"])
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(32)
        app = application(config, listener, ready)
        server = uvicorn.Server(uvicorn.Config(
            app, access_log=False, log_level="warning", proxy_headers=False,
            timeout_graceful_shutdown=3, ws="none",
        ))

        def watch_parent():
            # The Rust host closes its owned pipe during stop or process exit.
            sys.stdin.buffer.read(1)
            server.should_exit = True

        Thread(target=watch_parent, name="forge-desktop-parent", daemon=True).start()
        server.run(sockets=[listener])


if __name__ == "__main__":
    main()
