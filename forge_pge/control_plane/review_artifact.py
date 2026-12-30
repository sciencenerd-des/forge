"""Bounded review-only artifact prerequisite, not a PGE workspace exporter.

Only the fixed trusted one-file replacement harness can obtain candidate
provenance here. It does not execute repository code or apply changes to a
checkout. The comparator is pure and never extracts an archive on the host.
"""
from __future__ import annotations

import difflib
import hashlib
import hmac
import io
import json
import re
import subprocess
import tarfile
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import UUID

from . import pinned_sandbox as sandbox

ACTION = "sandbox.review_text_replacement.v1"
MAX_ARCHIVE = 4 * 1024 * 1024
MAX_FILE = 128 * 1024
MAX_TEXT_LINES = 2000
MAX_ENTRIES = 512
MAX_CHANGED = 16
MAX_PATCH_BYTES = 256 * 1024
MAX_PATCH_LINES = 4000
LIMITS = {"archive_bytes": MAX_ARCHIVE, "file_bytes": MAX_FILE,
          "entries": MAX_ENTRIES, "changed_files": MAX_CHANGED,
          "patch_bytes": MAX_PATCH_BYTES, "patch_lines": MAX_PATCH_LINES}
SAFE_PART = re.compile(r"[A-Za-z0-9._-]{1,128}")
CONTAINER_ID = re.compile(r"[0-9a-f]{64}")
RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)),
            *(f"lpt{i}" for i in range(1, 10))}

# Trusted in-container code. It never imports or executes repository code.
# The replacement arrives via stdin before the archive, not in argv/env.
RUNNER = r"""
import hashlib, pathlib, stat, sys, tarfile
root = pathlib.Path("/workspace")
path, old_sha, new_sha = sys.argv[1:]
try:
    n = int.from_bytes(sys.stdin.buffer.read(4), "big")
    if n > 131072:
        raise ValueError("replacement limit")
    replacement = sys.stdin.buffer.read(n)
    if len(replacement) != n or hashlib.sha256(replacement).hexdigest() != new_sha:
        raise ValueError("replacement identity")
    count = total = 0
    with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as archive:
        for item in archive:
            count += 1
            name = pathlib.PurePosixPath(item.name)
            if count > 512 or name.is_absolute() or ".." in name.parts or not name.parts:
                raise ValueError("archive path")
            target = root.joinpath(*name.parts)
            if item.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif item.type in (tarfile.REGTYPE, tarfile.AREGTYPE):
                total += item.size
                if item.size > 131072 or total > 4194304:
                    raise ValueError("archive limit")
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("xb") as out:
                    source = archive.extractfile(item)
                    if source is None:
                        raise ValueError("archive entry")
                    out.write(source.read(131073))
                target.chmod(0o755 if item.mode & 0o111 else 0o644)
            else:
                raise ValueError("unsupported archive entry")
    relative = pathlib.PurePosixPath(path)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("edit path")
    target = root.joinpath(*relative.parts)
    if not target.is_file() or target.is_symlink():
        raise ValueError("edit target")
    if hashlib.sha256(target.read_bytes()).hexdigest() != old_sha:
        raise ValueError("baseline mismatch")
    target.write_bytes(replacement)
    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|", format=tarfile.PAX_FORMAT) as out:
        for f in sorted(root.rglob("*")):
            st = f.lstat()
            if stat.S_ISDIR(st.st_mode):
                continue
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > 131072:
                raise ValueError("candidate entry")
            info = tarfile.TarInfo(f.relative_to(root).as_posix())
            info.size = st.st_size
            info.mode = 0o755 if st.st_mode & 0o111 else 0o644
            with f.open("rb") as data:
                out.addfile(info, data)
except (OSError, ValueError, tarfile.TarError):
    raise SystemExit(90)
"""
RUNNER_SHA256 = hashlib.sha256(RUNNER.encode()).hexdigest()


class ReviewBlocked(ValueError):
    """Safe fixed reason: never contains repository content."""


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def digest(scope: dict) -> str:
    return _sha(json.dumps(scope, sort_keys=True, separators=(",", ":")).encode())


def _path(value: str) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 240:
        raise ReviewBlocked("Unsupported review path")
    parts = value.split("/")
    if any(not SAFE_PART.fullmatch(part) or part in (".", "..")
           or part.endswith(".") or part.casefold() == ".git"
           or part.split(".")[0].casefold() in RESERVED for part in parts):
        raise ReviewBlocked("Unsupported review path")
    return value


def _files(archive: bytes) -> dict[str, tuple[bytes, int]]:
    if not isinstance(archive, bytes) or len(archive) > MAX_ARCHIVE:
        raise ReviewBlocked("Review archive exceeds limit")
    paths: dict[str, str] = {}
    files: dict[str, tuple[bytes, int]] = {}
    kinds: dict[str, bool] = {}
    count = total = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tar:
            for entry in tar:
                count += 1
                if count > MAX_ENTRIES:
                    raise ReviewBlocked("Review archive has too many entries")
                name = _path(entry.name)
                folded = name.casefold()
                if folded in paths:
                    raise ReviewBlocked("Duplicate or case-colliding archive path")
                paths[folded] = name
                kinds[name] = entry.isdir()
                if entry.isdir():
                    if entry.size:
                        raise ReviewBlocked("Invalid archive directory")
                    continue
                if entry.type not in (tarfile.REGTYPE, tarfile.AREGTYPE) or entry.sparse:
                    raise ReviewBlocked("Links or non-regular files are not reviewable")
                total += entry.size
                if entry.size > MAX_FILE or entry.size < 0 or total > MAX_ARCHIVE:
                    raise ReviewBlocked("Review file exceeds limit")
                if entry.mode & 0o7000:
                    raise ReviewBlocked("Special permission bits are not reviewable")
                data = tar.extractfile(entry)
                if data is None:
                    raise ReviewBlocked("Missing archive file")
                content = data.read(MAX_FILE + 1)
                if len(content) != entry.size:
                    raise ReviewBlocked("Truncated archive file")
                files[name] = (content, 0o755 if entry.mode & 0o111 else 0o644)
            tail = archive[tar.offset:]
            if len(tail) < 1024 or tail.lstrip(b"\x00") or len(archive) % 512:
                raise ReviewBlocked("Archive has invalid end padding or trailing data")
        # Reject file/directory aliases even where directories are implicit.
        all_dirs: dict[str, str] = {}
        for name in kinds:
            for parent in PurePosixPath(name).parents:
                if parent == PurePosixPath("."):
                    continue
                path = parent.as_posix()
                folded = path.casefold()
                if (folded in paths and (paths[folded] != path or not kinds[path])
                        or folded in all_dirs and all_dirs[folded] != path):
                    raise ReviewBlocked("Archive directory collision")
                all_dirs[folded] = path
    except (tarfile.TarError, OSError, ValueError) as exc:
        if isinstance(exc, ReviewBlocked):
            raise
        raise ReviewBlocked("Unreadable review archive") from None
    return files


_NON_PRINTABLE_ASCII = re.compile(r"[^\x20-\x7e\n\t]")


def _text(content: bytes) -> list[str]:
    try:
        text = content.decode("utf-8", errors="strict")
    except UnicodeError:
        raise ReviewBlocked("Changed binary or non-UTF-8 file") from None
    bad = (
        _NON_PRINTABLE_ASCII.search(text) is not None
        if text.isascii()
        else any(not c.isprintable() and c not in ("\n", "\t") for c in text)
    )
    if bad:
        raise ReviewBlocked("Changed file contains unsupported control characters")
    lines = text.splitlines(keepends=True)
    if len(lines) > MAX_TEXT_LINES:
        raise ReviewBlocked("Changed file exceeds line limit")
    return lines


def compare_archives(baseline: bytes, candidate: bytes, scope: dict, container_id: str) -> dict[str, Any]:
    """Pure bounded comparison. Identity fields are caller-observed, not attestation.

    Future callers must obtain candidate bytes from their exact fresh sandbox
    and independently bind approval/claims. Never pass this output to patch/apply.
    """
    if not isinstance(baseline, bytes) or not isinstance(candidate, bytes):
        raise ReviewBlocked("Baseline or candidate identity mismatch")
    if len(baseline) > MAX_ARCHIVE or len(candidate) > MAX_ARCHIVE:
        raise ReviewBlocked("Baseline or candidate identity mismatch")
    baseline_sha = _sha(baseline)
    if (baseline_sha != scope.get("archive_sha256") or len(baseline) != scope.get("archive_bytes")
            or not sandbox.IMAGE_ID.fullmatch(str(scope.get("image_id", "")))
            or not CONTAINER_ID.fullmatch(container_id)):
        raise ReviewBlocked("Baseline or candidate identity mismatch")
    return {**_compare_text(baseline, candidate, scope), "image_id": scope["image_id"],
            "container_id": container_id, "provenance": "caller_observed_candidate"}


def compare_static_archives(baseline: bytes, candidate: bytes, scope: dict) -> dict[str, Any]:
    """Review one in-memory edit without asserting any container or test evidence."""
    baseline_sha = _sha(baseline)
    if (baseline_sha != scope["archive_sha256"] or len(baseline) != scope["archive_bytes"]
            or scope["image_id"] is not None):
        raise ReviewBlocked("Baseline identity mismatch")
    result = _compare_text(baseline, candidate, scope, baseline_sha=baseline_sha)
    if ([change["path"] for change in result["changes"]] != [scope["coding"]["target"]]
            or result["patch_bytes"] > scope["limits"]["patch_bytes"]):
        raise ReviewBlocked("The candidate exceeds the approved edit scope")
    return {**result, "provenance": "static_in_memory_review", "execution": "not_run"}


def _compare_text(baseline: bytes, candidate: bytes, scope: dict,
                  *, baseline_sha: str | None = None,
                  old_files: dict[str, tuple[bytes, int]] | None = None,
                  new_files: dict[str, tuple[bytes, int]] | None = None) -> dict[str, Any]:
    if baseline_sha is None:
        baseline_sha = _sha(baseline)
    old = _files(baseline) if old_files is None else old_files
    new = _files(candidate) if new_files is None else new_files
    paths = sorted(set(old) | set(new))
    changed = [name for name in paths if old.get(name) != new.get(name)]
    if len(changed) > MAX_CHANGED:
        raise ReviewBlocked("Too many changed files")
    folded = {}
    for name in paths:
        for path in [name, *(p.as_posix() for p in PurePosixPath(name).parents if p.as_posix() != ".")]:
            if path.casefold() in folded and folded[path.casefold()] != path:
                raise ReviewBlocked("Case-only rename is not reviewable")
            folded[path.casefold()] = path

    patch_bytes = patch_lines = 0
    patch = []
    patch_hasher = hashlib.sha256()
    changes = []
    for name in changed:
        before, old_mode = old.get(name, (b"", None))
        after, new_mode = new.get(name, (b"", None))
        if (old_mode and new_mode and old_mode != new_mode) or (old_mode is None and new_mode == 0o755):
            raise ReviewBlocked("Executable mode change is not reviewable")
        a = _text(before)
        b = _text(after)
        for line in difflib.unified_diff(a, b,
            fromfile="a/" + name if name in old else "/dev/null",
            tofile="b/" + name if name in new else "/dev/null", lineterm="\n"):
            if not line.endswith("\n"):
                line += "\n\\ No newline at end of file\n"
            encoded = line.encode("utf-8")
            patch_bytes += len(encoded)
            patch_lines += line.count("\n")
            if patch_bytes > MAX_PATCH_BYTES or patch_lines > MAX_PATCH_LINES:
                raise ReviewBlocked("Review patch exceeds output limit")
            patch_hasher.update(encoded)
            patch.append(line)
        changes.append({"path": name, "status": "added" if name not in old else "deleted" if name not in new else "modified",
                        "before_sha256": _sha(before) if name in old else None,
                        "after_sha256": _sha(after) if name in new else None,
                        "before_mode": old_mode, "after_mode": new_mode})
    text = "".join(patch)
    return {"status": "review_only", "scope_digest": digest(scope),
            "run_id": scope.get("run_id"), "commit": scope.get("commit"),
            "baseline_sha256": baseline_sha, "candidate_sha256": _sha(candidate),
            "patch_sha256": patch_hasher.hexdigest(), "patch_bytes": patch_bytes,
            "patch_lines": patch_lines, "changes": changes, "patch": text,
            "applied": False}


def _prepare(checkout: str, commit: str, path: str, replacement: bytes, run_id: str) -> tuple[dict, bytes]:
    root = str(Path(checkout).resolve(strict=True))
    path = _path(path)
    if not isinstance(replacement, bytes) or len(replacement) > MAX_FILE:
        raise ReviewBlocked("Replacement exceeds file limit")
    _text(replacement)
    baseline = sandbox.archive_commit(root, commit)
    files = _files(baseline)
    if path not in files:
        raise ReviewBlocked("Review target must be a committed regular file")
    before, _ = files[path]
    _text(before)
    if before == replacement:
        raise ReviewBlocked("Replacement would not change the file")
    scope = {"action": ACTION, "checkout": root, "commit": commit, "path": path,
             "run_id": str(UUID(run_id)), "archive_sha256": _sha(baseline), "archive_bytes": len(baseline),
             "before_sha256": _sha(before), "replacement_sha256": _sha(replacement),
             "replacement_bytes": len(replacement), "image_id": sandbox.local_image(),
             "runner_sha256": RUNNER_SHA256, "limits": dict(LIMITS)}
    return scope, baseline


def prepare_text_review(checkout: str, commit: str, path: str, replacement: bytes, run_id: str) -> dict:
    """Exact immutable scope for a trusted caller's separate approval."""
    return _prepare(checkout, commit, path, replacement, run_id)[0]


def _observe(base: list[str], name: str, scope: dict, fingerprint: str) -> str | None:
    fmt = '{{.Id}} {{.Image}} {{index .Config.Labels "org.forge.review.run"}} {{index .Config.Labels "org.forge.review.scope"}}'
    try:
        info = subprocess.run([*base, "container", "inspect", "--format=" + fmt, name],
            env=sandbox._docker_env(), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5)
        parts = info.stdout.strip().split()
        if (info.returncode == 0 and len(parts) == 4 and CONTAINER_ID.fullmatch(parts[0])
                and parts[1:] == [scope["image_id"], scope["run_id"], fingerprint]):
            return parts[0]
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def _isolation_verified(base: list[str], container_id: str) -> bool:
    """Check observed daemon configuration, not merely intended CLI flags."""
    try:
        observed = subprocess.run([*base, "container", "inspect", container_id],
            env=sandbox._docker_env(), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5)
        if observed.returncode or len(observed.stdout) > 65536:
            return False
        rows = json.loads(observed.stdout)
        if not isinstance(rows, list) or len(rows) != 1 or rows[0].get("Id") != container_id:
            return False
        record = rows[0]
        host = record["HostConfig"]
        tmpfs = host["Tmpfs"]
        security = set(host.get("SecurityOpt") or [])
        return bool(
            record["Config"]["User"] == "10001:10001"
            and host["NetworkMode"] == "none" and host["ReadonlyRootfs"] is True
            and host["Privileged"] is False and not host.get("CapAdd") and "ALL" in (host.get("CapDrop") or [])
            and security.intersection({"no-new-privileges", "no-new-privileges:true"})
            and not any("unconfined" in option for option in security)
            and host["PidsLimit"] == 64 and host["Memory"] == host["MemorySwap"] == 512 * 1024 * 1024
            and host["NanoCpus"] == 1_000_000_000
            and not any(host.get(key) for key in ("Binds", "Mounts", "Devices", "DeviceRequests", "VolumesFrom"))
            and host.get("PidMode") != "host" and host.get("IpcMode") != "host"
            and set(tmpfs) == {"/workspace", "/tmp"}
            and all({"nosuid", "nodev", "noexec"}.issubset(set(value.split(","))) for value in tmpfs.values())
            and all(mount.get("Type") == "tmpfs" and mount.get("Destination") in tmpfs
                    for mount in (record.get("Mounts") or []))
        )
    except (OSError, subprocess.TimeoutExpired, KeyError, TypeError, ValueError, AttributeError):
        return False


def _cleanup(base: list[str], name: str, scope: dict, fingerprint: str, expected_id: str | None) -> bool:
    observed = _observe(base, name, scope, fingerprint)
    if observed is None or (expected_id is not None and expected_id != observed):
        return False
    try:
        result = subprocess.run([*base, "container", "rm", "-f", observed],
            env=sandbox._docker_env(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=5)
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def run_text_review(scope: dict, approved_digest: str, replacement: bytes) -> dict:
    """Fixed replacement in fresh local Docker after caller-provided exact digest.

    No durable approval issuance or worker claim is created here. A caller
    integrating this into an agent MUST own those separately. The digest is
    scope integrity, not an authentication token; there is no public route.
    """
    def blocked(reason: str, cleanup: str = "not_attempted"):
        return {"status": "blocked", "reason": reason, "cleanup": cleanup, "applied": False}

    try:
        if (not isinstance(approved_digest, str) or not approved_digest.isascii()
                or not hmac.compare_digest(approved_digest, digest(scope))):
            return blocked("Review approval digest mismatch")
        expected, baseline = _prepare(scope["checkout"], scope["commit"], scope["path"],
                                      replacement, scope["run_id"])
        if expected != scope:
            return blocked("Approved review scope changed")
    except (ReviewBlocked, sandbox.ScopeUnavailable) as exc:
        return blocked(str(exc))
    except (OSError, KeyError, TypeError, ValueError):
        return blocked("Approved review inputs are unavailable")
    base = sandbox.docker_base()
    if not base:
        return blocked("Local Docker unavailable")
    name = "forge-review-" + UUID(scope["run_id"]).hex
    # Never adopt or clean up a pre-existing name. Only this newly created
    # immutable container ID is eligible for cleanup or candidate receipt.
    create = _fresh_command(base, name, scope, approved_digest, [
        RUNNER, scope["path"], scope["before_sha256"], scope["replacement_sha256"]])
    container_id = None
    try:
        created = subprocess.run(create, env=sandbox._docker_env(), stdin=subprocess.DEVNULL,
                                 capture_output=True, text=True, timeout=10)
        identity = created.stdout.strip()
        if created.returncode or not CONTAINER_ID.fullmatch(identity):
            return blocked("Fresh review container creation unconfirmed", "unconfirmed")
        container_id = identity
        if _observe(base, name, scope, approved_digest) != container_id:
            return blocked("Fresh review container identity unconfirmed", "unconfirmed")
        if not _isolation_verified(base, container_id):
            result = blocked("Fresh container isolation configuration did not match")
        else:
            payload = len(replacement).to_bytes(4, "big") + replacement + baseline
            code, candidate = sandbox._bounded_container([*base, "start", "-a", "-i", container_id],
                                                          payload, output_limit=MAX_ARCHIVE)
            if code != 0:
                result = blocked("Container did not produce a complete candidate")
            else:
                result = compare_archives(baseline, candidate, scope, container_id)
                if ([c["path"] for c in result["changes"]] != [scope["path"]]
                        or result["changes"][0]["after_sha256"] != scope["replacement_sha256"]):
                    raise ReviewBlocked("Candidate contains unapproved changes")
                result["provenance"] = "fresh_local_container_observed"
                result["isolation_config_verified"] = True
    except (ReviewBlocked, sandbox.ScopeUnavailable) as exc:
        result = blocked(str(exc))
    except (OSError, subprocess.TimeoutExpired):
        result = blocked("Bounded candidate review did not complete")
    if container_id is None or not _cleanup(base, name, scope, approved_digest, container_id):
        return blocked("Review container cleanup unconfirmed", "unconfirmed")
    result["cleanup"] = "removed"
    return result


def _fresh_command(base, name, scope, approved_digest, runner):
    return [*base, "create", "--name", name, "--pull=never", "--network=none",
              "--label=org.forge.review.run=" + scope["run_id"],
              "--label=org.forge.review.scope=" + approved_digest,
              "--log-driver=none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges:true",
              "--pids-limit=64", "--ulimit=nofile=256:256", "--memory=512m", "--memory-swap=512m", "--cpus=1",
              "--user=10001:10001", "--tmpfs=/workspace:rw,nosuid,nodev,noexec,size=16m,mode=1777",
              "--tmpfs=/tmp:rw,nosuid,nodev,noexec,size=8m,mode=1777", "--workdir=/workspace",
              "--env=HOME=/tmp", "--entrypoint=/usr/bin/timeout", "-i", scope["image_id"],
              "--kill-after=3s", "30s", "/usr/bin/python3", "-I", "-B", "-c", *runner]

# The fixed prelude checks the exact candidate before any test code executes.
# The pinned runner gets only that archive and suppresses test output.
CANDIDATE_SYNTAX_EXIT = 86
_CANDIDATE_PRELUDE = f"""
import hashlib, io, sys, tarfile
_archive_size = int.from_bytes(sys.stdin.buffer.read(4), "big")
if not 1 <= _archive_size <= 131072:
    raise SystemExit(90)
_archive = sys.stdin.buffer.read(_archive_size)
if len(_archive) != _archive_size or hashlib.sha256(_archive).hexdigest() != sys.argv[1]:
    raise SystemExit(90)
# Compile only the exact approved module, before extracting or importing any
# code. pytest never emits this reserved exit code through the pinned runner.
_target = sys.argv[2]
try:
    with tarfile.open(fileobj=io.BytesIO(_archive), mode="r:") as _tar:
        _entry = _tar.getmember(_target)
        if not _entry.isfile() or not 1 <= _entry.size <= 16384:
            raise ValueError("unsupported candidate module")
        with _tar.extractfile(_entry) as _stream:
            compile(_stream.read(16385), _target, "exec", dont_inherit=True)
except SyntaxError as _syntax:
    print("FORGE_CODING_SYNTAX_ERROR=" + str(_syntax.lineno or 0) + ":" + str(_syntax.offset or 0),
          flush=True)
    raise SystemExit({CANDIDATE_SYNTAX_EXIT})
except (OSError, ValueError, KeyError, tarfile.TarError, RecursionError, MemoryError):
    raise SystemExit(90)
sys.stdin = io.TextIOWrapper(io.BytesIO(_archive))
"""
CANDIDATE_RUNNER = _CANDIDATE_PRELUDE + sandbox.RUNNER
CANDIDATE_RUNNER_SHA256 = _sha(CANDIDATE_RUNNER.encode())


def run_review_tests(scope, candidate, checkpoint):
    """Verify a fresh test container and its exact candidate, then remove it."""
    base = sandbox.docker_base()
    if not base:
        raise ReviewBlocked("Local Docker unavailable")
    name = f"forge-coding-{UUID(scope['run_id']).hex}-{scope['attempt']}"
    fingerprint = digest(scope)
    payload = len(candidate).to_bytes(4, "big") + candidate
    args = _fresh_command(base, name, scope, fingerprint, [
        CANDIDATE_RUNNER, scope["candidate_sha256"], scope["coding"]["target"]])
    checkpoint()
    created = subprocess.run(args, env=sandbox._docker_env(), stdin=subprocess.DEVNULL,
                             capture_output=True, text=True, timeout=10)
    identity = created.stdout.strip()
    if created.returncode or not CONTAINER_ID.fullmatch(identity):
        raise ReviewBlocked("Fresh candidate test container identity unconfirmed")
    active_error: BaseException | None = None
    try:
        if _observe(base, name, scope, fingerprint) != identity:
            raise ReviewBlocked("Fresh candidate test container identity unconfirmed")
        if not _isolation_verified(base, identity):
            raise ReviewBlocked("Candidate test container isolation unconfirmed")
        checkpoint()
        exit_code, output = sandbox._bounded_container(
            [*base, "start", "-a", "-i", identity], payload, checkpoint=checkpoint)
        return exit_code, output, identity
    except BaseException as exc:
        active_error = exc
        raise
    finally:
        cleaned = _cleanup(base, name, scope, fingerprint, identity)
        if not cleaned and active_error is None:
            raise ReviewBlocked("Candidate test container cleanup unconfirmed")
