"""Bounded, source-pinned Python test task. No host runner or model fallback."""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import selectors
import shutil
import subprocess
import tarfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import UUID

from .repo_watch import GITFILE_REASON, OID, check_checkout
from .repo_watch_fixture import _docker_socket

TEST_ACTION = "sandbox.pytest_tests.v1"
IMAGE_TAG = "forge-sandbox:latest"
MAX_ARCHIVE = 16 * 1024 * 1024
MAX_FILES = 3000
IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")
COMMAND = "/usr/bin/python3 -I -B -m pytest -q -c /dev/null -p no:cacheprovider tests"
LIMITS = {"archive_bytes": MAX_ARCHIVE, "archive_entries": MAX_FILES, "seconds": 30,
          "memory_mb": 512, "cpus": 1, "pids": 64, "workspace_mb": 64}
# The script is fixed trusted code; it extracts only regular files/directories
# and suppresses arbitrary test output. The user's code runs only inside Docker.
RUNNER = r"""
import pathlib, subprocess, sys, tarfile
root = pathlib.Path("/workspace")
try:
    with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as source:
        count = total = 0
        for item in source:
            count += 1
            name = pathlib.PurePosixPath(item.name)
            if count > 3000 or name.is_absolute() or not name.parts or ".." in name.parts:
                raise ValueError("unsafe archive")
            target = root.joinpath(*name.parts)
            if item.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif item.type in (tarfile.REGTYPE, tarfile.AREGTYPE):
                total += item.size
                if total > 16 * 1024 * 1024:
                    raise ValueError("archive too large")
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("xb") as stream:
                    shutil_source = source.extractfile(item)
                    if shutil_source is None:
                        raise ValueError("missing archive content")
                    while True:
                        chunk = shutil_source.read(65536)
                        if not chunk:
                            break
                        stream.write(chunk)
            else:
                raise ValueError("unsupported archive entry")
    if not (root / "tests").is_dir():
        raise ValueError("tests directory missing")
    result = subprocess.run(
        ["/usr/bin/python3", "-I", "-B", "-m", "pytest", "-q", "-c", "/dev/null", "-p", "no:cacheprovider", "tests"],
        cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env={"PATH": "/usr/bin:/bin", "HOME": "/tmp", "LC_ALL": "C",
             "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTEST_ADDOPTS": ""}, check=False,
    )
    print("FORGE_PINNED_PYTEST_EXIT=" + str(result.returncode), flush=True)
    raise SystemExit(result.returncode if 0 <= result.returncode <= 5 else 90)
except (OSError, ValueError, tarfile.TarError):
    raise SystemExit(90)
"""


RUNNER_SHA256 = hashlib.sha256(RUNNER.encode()).hexdigest()


class ScopeUnavailable(ValueError):
    pass


class ScopeTimeout(ScopeUnavailable):
    """A required read-only sandbox check exceeded its deadline."""


def _clean_git_env() -> dict[str, str]:
    return {"PATH": os.defpath, "LC_ALL": "C", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull, "GIT_TERMINAL_PROMPT": "0",
            "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_OPTIONAL_LOCKS": "0", "GIT_ALLOW_PROTOCOL": ""}


def _validate_archive(content: bytes) -> None:
    """Inspect but never extract repository contents on the host."""
    try:
        with tarfile.open(fileobj=io.BytesIO(content), mode="r:") as archive:
            count = total = 0
            seen = set()
            for item in archive:
                count += 1
                name = PurePosixPath(item.name)
                if (count > MAX_FILES or name.is_absolute() or not name.parts or ".." in name.parts
                        or name in seen or name.parts[0] == ".git" or "\\" in item.name
                        or not (item.type in (tarfile.REGTYPE, tarfile.AREGTYPE) or item.isdir())):
                    raise ScopeUnavailable("Pinned archive has unsupported entries")
                seen.add(name)
                total += item.size
                if total > MAX_ARCHIVE:
                    raise ScopeUnavailable("Pinned archive exceeds the size limit")
    except tarfile.TarError:
        raise ScopeUnavailable("Pinned archive is unreadable") from None


def _close_process(process: subprocess.Popen) -> None:
    try:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        # The caller has already rejected the result. Keep its original
        # failure and let it make the separate, identity-checked Docker cleanup.
        pass
    finally:
        for stream in (process.stdin, process.stdout):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass


def archive_commit(checkout: str, commit: str, *, target: str | None = None,
                   max_bytes: int = MAX_ARCHIVE) -> bytes:
    if target is not None and (not re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", target)
                               or any(part in {".", "..", ".git"} for part in target.lower().split("/"))):
        raise ScopeUnavailable("Unsupported pinned archive path")
    if not OID.fullmatch(commit):
        raise ScopeUnavailable("Invalid pinned Git commit")
    root = Path(checkout)
    if not (root / ".git").is_dir() or (root / ".git").is_symlink():
        raise ScopeUnavailable("Registered standalone Git checkout required")
    chunks = bytearray()
    process = None
    try:
        process = subprocess.Popen(
            ["git", "--no-pager", "--git-dir=.git", "archive", "--format=tar", commit,
             *(["--", target] if target is not None else [])],
            cwd=root, env=_clean_git_env(), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        end = time.monotonic() + 8
        assert process.stdout is not None
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            while True:
                remaining = end - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise ScopeUnavailable("Pinned archive timed out")
                chunk = os.read(process.stdout.fileno(), 65536)
                if not chunk:
                    break
                chunks.extend(chunk)
                if len(chunks) > max_bytes:
                    raise ScopeUnavailable("Pinned archive exceeds the size limit")
        if process.wait(timeout=max(0.1, end - time.monotonic())) != 0:
            raise ScopeUnavailable("Pinned commit archive unavailable")
    except (OSError, subprocess.TimeoutExpired):
        raise ScopeUnavailable("Pinned commit archive unavailable") from None
    finally:
        if process is not None:
            _close_process(process)
    content = bytes(chunks)
    _validate_archive(content)
    return content


def docker_base() -> list[str] | None:
    docker, socket = shutil.which("docker"), _docker_socket()
    return [docker, "--host", "unix://" + str(socket)] if docker and socket else None


def _docker_env() -> dict[str, str]:
    return {"PATH": os.defpath, "LC_ALL": "C", "HOME": "/nonexistent"}


def local_image(timeout: float = 5) -> str:
    base = docker_base()
    if base is None:
        raise ScopeUnavailable("Local Docker and the prebuilt Forge sandbox image are required")
    try:
        response = subprocess.run([*base, "image", "inspect", "--format={{.Id}}", IMAGE_TAG],
                                  env=_docker_env(), stdin=subprocess.DEVNULL, capture_output=True,
                                  text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        raise ScopeTimeout("Local Docker sandbox image check timed out") from None
    except OSError:
        raise ScopeUnavailable("Local Docker sandbox image unavailable") from None
    identity = response.stdout.strip()
    if response.returncode or not IMAGE_ID.fullmatch(identity):
        raise ScopeUnavailable("Local Forge sandbox image unavailable")
    return identity


def review_commit(checkout: str) -> str:
    found = check_checkout(checkout)
    if found["status"] != "passed" or not found.get("commit"):
        if found.get("reason") == GITFILE_REASON:
            raise ScopeUnavailable(GITFILE_REASON)
        raise ScopeUnavailable("Registered checkout has no readable pinned commit.")
    return found["commit"]


def prepare_scope(checkout: str) -> dict[str, Any]:
    image_id = local_image()
    git = check_checkout(checkout)
    commit = git.get("commit")
    if git["status"] != "passed" or not isinstance(commit, str):
        raise ScopeUnavailable("Registered checkout has no readable pinned commit")
    archive = archive_commit(checkout, commit)
    return {"commit": commit, "archive_sha256": hashlib.sha256(archive).hexdigest(),
            "archive_bytes": len(archive), "image_id": image_id, "command": COMMAND, "runner_sha256": RUNNER_SHA256,
            "limits": dict(LIMITS)}


def blocked(scope: dict, reason: str, cleanup: str = "not_attempted") -> dict:
    return {"status": "blocked", "reason": reason, "commit": scope["commit"], "checks": [],
            "sandbox": scope, "cleanup": cleanup}


def _scope_label(scope: dict) -> str:
    return hashlib.sha256(json.dumps(scope, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def cleanup_owned_container(scope: dict, task_id: str) -> str:
    """Best effort only: never remove a reused name or unverified container."""
    base = docker_base()
    if base is None or not IMAGE_ID.fullmatch(str(scope.get("image_id", ""))):
        return "unconfirmed"
    try:
        key = UUID(task_id).hex
        name = "forge-pinned-test-" + key
        label = _scope_label(scope)
        fmt = '{{.Id}} {{.Image}} {{index .Config.Labels "org.forge.inbox.task"}} {{index .Config.Labels "org.forge.inbox.scope"}}'
        observed = subprocess.run([*base, "container", "inspect", "--format=" + fmt, name],
                                  env=_docker_env(), stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  text=True, timeout=5, check=False)
        values = observed.stdout.strip().split()
        if (observed.returncode or len(values) != 4 or not re.fullmatch(r"[0-9a-f]{64}", values[0])
                or values[1:] != [scope["image_id"], key, label]):
            return "unconfirmed"
        removed = subprocess.run([*base, "container", "rm", "-f", values[0]],
                                 env=_docker_env(), stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 timeout=5, check=False)
        return "removed" if removed.returncode == 0 else "unconfirmed"
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return "unconfirmed"



def _bounded_container(args: list[str], archive: bytes, *, output_limit: int = 128, checkpoint=None) -> tuple[int, bytes]:
    """Bound both stdin and untrusted stdout; never buffer test logs."""
    if not 1 <= output_limit <= 4 * 1024 * 1024:
        raise ScopeUnavailable("Unsupported container output limit")
    process = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, env=_docker_env())
    assert process.stdin is not None and process.stdout is not None
    result = bytearray()
    view = memoryview(archive)
    sent = 0
    end = time.monotonic() + 42
    try:
        os.set_blocking(process.stdin.fileno(), False)
        os.set_blocking(process.stdout.fileno(), False)
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdin, selectors.EVENT_WRITE)
            selector.register(process.stdout, selectors.EVENT_READ)
            while selector.get_map():
                left = end - time.monotonic()
                if checkpoint:
                    checkpoint()
                if left <= 0:
                    raise subprocess.TimeoutExpired(args, 42)
                for key, mask in selector.select(min(left, 0.25) if checkpoint else left):
                    if mask & selectors.EVENT_WRITE:
                        try:
                            sent += os.write(key.fd, view[sent:sent + 65536])
                        except BrokenPipeError:
                            sent = len(view)
                        except BlockingIOError:
                            continue
                        if sent == len(view):
                            selector.unregister(key.fileobj)
                            key.fileobj.close()
                    else:
                        try:
                            chunk = os.read(key.fd, min(65536, output_limit + 1))
                        except BlockingIOError:
                            continue
                        if not chunk:
                            selector.unregister(key.fileobj)
                            key.fileobj.close()
                        else:
                            result.extend(chunk)
                            if len(result) > output_limit:
                                raise ScopeUnavailable("Container emitted unexpected output")
        while checkpoint and process.poll() is None:
            checkpoint()
            try:
                process.wait(timeout=min(0.25, max(0.01, end - time.monotonic())))
            except subprocess.TimeoutExpired:
                if time.monotonic() >= end:
                    raise
        return process.wait(timeout=max(0.1, end - time.monotonic())), bytes(result)
    finally:
        _close_process(process)


def run_pinned(checkout: str, scope: dict, task_id: str, claim_deadline: str | None = None) -> dict:
    """One approved attempt; no image pulls, host mounts, or provider calls."""
    if (scope.get("command") != COMMAND or scope.get("limits") != LIMITS
            or scope.get("runner_sha256") != RUNNER_SHA256):
        return blocked(scope, "Sandbox action contract changed")
    if not IMAGE_ID.fullmatch(str(scope.get("image_id", ""))):
        return blocked(scope, "Invalid approved image ID")
    try:
        archive = archive_commit(checkout, scope["commit"])
        if len(archive) != scope["archive_bytes"] or hashlib.sha256(archive).hexdigest() != scope["archive_sha256"]:
            return blocked(scope, "Pinned archive no longer matches approval")
        if local_image() != scope["image_id"]:
            return blocked(scope, "Approved local image changed or is unavailable")
    except ScopeUnavailable as exc:
        return blocked(scope, str(exc))
    base = docker_base()
    if not base:
        return blocked(scope, "Local Docker unavailable")
    key = UUID(task_id).hex
    name = "forge-pinned-test-" + key
    args = [*base, "run", "--name", name,
            "--label=org.forge.inbox.task=" + key, "--label=org.forge.inbox.scope=" + _scope_label(scope), "--rm", "--pull=never", "--network=none",
            "--log-driver=none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges:true",
            "--pids-limit=64", "--ulimit=nofile=256:256", "--memory=512m", "--memory-swap=512m", "--cpus=1",
            "--user=10001:10001", "--tmpfs=/workspace:rw,nosuid,nodev,noexec,size=64m,mode=1777",
            "--tmpfs=/tmp:rw,nosuid,nodev,noexec,size=16m,mode=1777", "--workdir=/workspace",
            "--env=HOME=/tmp", "--env=PYTEST_DISABLE_PLUGIN_AUTOLOAD=1", "--env=PYTEST_ADDOPTS=",
            "--entrypoint=/usr/bin/timeout", "-i", scope["image_id"],
            "--kill-after=3s", "30s", "/usr/bin/python3", "-I", "-B", "-c", RUNNER]
    if claim_deadline and datetime.now(UTC) + timedelta(seconds=45) >= datetime.fromisoformat(claim_deadline):
        return blocked(scope, "Insufficient time remaining on the one-shot claim")
    try:
        code, output = _bounded_container(args, archive)
    except (OSError, subprocess.TimeoutExpired, ScopeUnavailable):
        # A trusted in-container watchdog also enforces the run deadline if
        # this client is interrupted. Never relaunch a claimed task.
        return blocked(scope, "Local container did not produce bounded test evidence",
                       cleanup_owned_container(scope, task_id))
    expected = ("FORGE_PINNED_PYTEST_EXIT=" + str(code)).encode()
    if code not in (0, 1) or output.strip() != expected:
        return blocked(scope, "Pytest did not complete with passing/failing test evidence",
                       cleanup_owned_container(scope, task_id))
    return {"status": "passed" if code == 0 else "failed", "reason": None,
            "commit": scope["commit"], "checks": [{"name": COMMAND, "exit_code": code}],
            "sandbox": scope}
