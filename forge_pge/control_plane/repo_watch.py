"""Repo Watch's intentionally small, read-only verification engine."""

from __future__ import annotations

import os
import re
import stat
import subprocess
from pathlib import Path

GITFILE_REASON = (
    "This checkout uses a .git file. Register a standalone Git clone instead of a linked worktree or submodule."
)
OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    # The only operations here read Git objects. Ignore inherited Git config,
    # disable replacement objects and prevent partial-clone network fetches.
    env = {
        "PATH": os.defpath,
        "LC_ALL": "C",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_ALLOW_PROTOCOL": "",
    }
    return subprocess.run(
        ["git", "--no-pager", "--git-dir=.git", *args],
        cwd=repo, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, text=True, encoding="ascii", errors="replace",
        timeout=8, check=False,
    )


def check_checkout(path: str | None) -> dict:
    """Resolve HEAD once and verify that its commit and root tree are readable."""
    rows = []
    commit = None

    def receipt(status: str, reason: str | None = None) -> dict:
        return {"status": status, "reason": reason, "commit": commit, "checks": rows}

    if not path or not path.strip():
        return receipt("blocked", "The registered checkout is no longer available.")
    try:
        p = Path(path).expanduser().resolve(strict=True)
        git = p / ".git"
        try:
            mode = os.lstat(git).st_mode
        except (FileNotFoundError, NotADirectoryError):
            return receipt("blocked", "Select a registered standalone Git checkout.")
        if stat.S_ISREG(mode):
            return receipt("blocked", GITFILE_REASON)
        if not stat.S_ISDIR(mode):
            return receipt("blocked", "Select a registered standalone Git checkout.")
        result = _git(p, "rev-parse", "--verify", "HEAD^{commit}")
        candidate = result.stdout.strip()
        rows.append({"name": "Resolve HEAD commit", "exit_code": result.returncode})
        if result.returncode or not OID.fullmatch(candidate):
            return receipt("blocked", "The checkout has no readable HEAD commit.")
        commit = candidate
        result = _git(p, "cat-file", "-e", commit + "^{tree}")
        rows.append({"name": "Read pinned root tree", "exit_code": result.returncode})
        return receipt("passed" if result.returncode == 0 else "failed")
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        return receipt("blocked", "The registered checkout or local Git is unavailable.")
