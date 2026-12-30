"""Internal two-container verification; no public task or approval issued here.

A future durable claim owner must supply trusted retained review evidence,
prepare only when the operator requests testing, and consume a separate
one-shot approval before calling run. The digest is not an auth token.
"""
from __future__ import annotations

import subprocess
from datetime import UTC, datetime, timedelta
from uuid import UUID

from . import batch_test_artifact as artifact
from . import pinned_sandbox as sandbox
from . import review_artifact as review

ACTION = artifact.ACTION
COMMAND = "Compare pinned baseline and reviewed candidate with independent pytest"
MAX_CLAIM_SECONDS = 180
LIMITS = {**artifact.LIMITS, "containers": 2, "seconds_per_container": 30,
          "memory_mb": 512, "cpus": 1, "pids": 64, "claim_seconds": MAX_CLAIM_SECONDS}
PRELUDE = """
import hashlib, io, sys
_size = int.from_bytes(sys.stdin.buffer.read(4), "big")
if not 1 <= _size <= 131072:
    raise SystemExit(90)
_bytes = sys.stdin.buffer.read(_size)
if len(_bytes) != _size or hashlib.sha256(_bytes).hexdigest() != sys.argv[1]:
    raise SystemExit(90)
sys.stdin = io.TextIOWrapper(io.BytesIO(_bytes))
"""
RUNNER = PRELUDE + sandbox.RUNNER
RUNNER_SHA = review._sha(RUNNER.encode())


def _time(value):
    result = datetime.fromisoformat(value)
    if result.tzinfo is None or result.utcoffset() != timedelta(0):
        raise review.ReviewBlocked("Invalid verification deadline")
    return result


def _require(condition):
    if not condition:
        raise review.ReviewBlocked("Batch test approval or input changed")


def _prepare(evidence, run_id, expires_at):
    _require(str(UUID(run_id)) == run_id)
    expiry = _time(expires_at)
    now = datetime.now(UTC)
    _require(now < expiry <= now + timedelta(hours=24))
    manifest, baseline, candidate = artifact.prepare_pair(**evidence)
    _require(run_id != manifest["review_task_id"])
    image_id = sandbox.local_image()
    _require(sandbox.IMAGE_ID.fullmatch(image_id))
    scope = {"action": ACTION, "run_id": run_id, "expires_at": expires_at,
             "manifest": manifest, "baseline_bytes": len(baseline),
             "image_id": image_id, "command": COMMAND, "runner_sha256": RUNNER_SHA,
             "limits": dict(LIMITS)}
    return scope, baseline, candidate


def prepare_scope(evidence, *, run_id, expires_at):
    """Read pinned independent tests and bind the exact local runner and image."""
    return _prepare(evidence, run_id, expires_at)[0]


def _blocked(reason, *, cleanup="not_attempted", container_id=None):
    return {"status": "blocked", "reason": reason, "exit_code": None,
            "container_id": container_id, "cleanup": cleanup}


def _classify(code, output):
    if code in (124, 137):
        return "timeout", "Test container timed out or was killed"
    if code not in range(6) or output != f"FORGE_PINNED_PYTEST_EXIT={code}\n".encode():
        return "invalid", "No matching bounded pytest exit evidence"
    if code == 0:
        return "passed", None
    if code == 1:
        return "failed", None
    if code == 5:
        return "no_tests", "No tests collected"
    return "test_error", "Pytest did not complete normally"


def _stage(scope, phase, payload, checkpoint, *, expected_sha=None):
    base = sandbox.docker_base()
    if not base:
        return _blocked("Local Docker unavailable")
    name = "forge-batch-test-" + UUID(scope["run_id"]).hex + "-" + phase
    sha = review._sha(payload) if expected_sha is None else expected_sha
    # Bind each fresh container to one phase and exact bytes, not an arbitrary
    # name or another container with the same review task ID.
    fingerprint = review.digest({"verification": scope, "phase": phase, "archive_sha256": sha})
    command = review._fresh_command(base, name, scope, fingerprint, [RUNNER, sha])
    checkpoint()
    try:
        created = subprocess.run(command, env=sandbox._docker_env(), stdin=subprocess.DEVNULL,
                                 capture_output=True, text=True, timeout=10)
        identity = created.stdout.strip()
        if created.returncode or not review.CONTAINER_ID.fullmatch(identity):
            return _blocked("Fresh test container creation unconfirmed", cleanup="unconfirmed")
    except (OSError, subprocess.TimeoutExpired):
        return _blocked("Fresh test container creation unconfirmed", cleanup="unconfirmed")
    result = _blocked("Test container did not produce evidence", container_id=identity)
    try:
        if review._observe(base, name, scope, fingerprint) != identity:
            result = _blocked("Fresh test container identity unconfirmed", container_id=identity)
        elif not review._isolation_verified(base, identity):
            result = _blocked("Fresh test container isolation unconfirmed", container_id=identity)
        else:
            checkpoint()
            code, output = sandbox._bounded_container(
                [*base, "start", "-a", "-i", identity],
                len(payload).to_bytes(4, "big") + payload, checkpoint=checkpoint)
            status, reason = _classify(code, output)
            result = {"status": status, "reason": reason,
                      "exit_code": code if status in {"passed", "failed", "no_tests", "test_error"} else None,
                      "container_id": identity, "archive_sha256": sha, "isolation_config_verified": True}
    except subprocess.TimeoutExpired:
        result = _blocked("Bounded test container timed out", container_id=identity)
        result["status"] = "timeout"
    except (OSError, sandbox.ScopeUnavailable):
        result = _blocked("Bounded test container did not complete", container_id=identity)
    finally:
        # If cancellation propagates the claim owner must record a blocked
        # result. No retries and never remove an unverified/reused name.
        cleaned = review._cleanup(base, name, scope, fingerprint, identity)
    if not cleaned:
        return _blocked("Test container cleanup unconfirmed", cleanup="unconfirmed", container_id=identity)
    result["cleanup"] = "removed"
    return result


def run(scope, approved_digest, evidence, *, claim_deadline, checkpoint):
    """Repeat preparation, then test baseline and candidate in fresh isolation.

    checkpoint must verify the live one-shot claim and cancellation in durable
    state. No API is wired. This function does not issue or consume approvals.
    """
    reports = []
    def result(status, reason=None):
        return {"status": status, "reason": reason, "scope_digest": approved_digest,
                "runs": reports, "applied": False}

    try:
        now = datetime.now(UTC)
        deadline = _time(claim_deadline)
        _require(callable(checkpoint) and now < deadline <= now + timedelta(seconds=MAX_CLAIM_SECONDS)
                 and deadline <= _time(scope["expires_at"])
                 and artifact._matches(approved_digest, review.digest(scope)))

        def check():
            checkpoint()
            if datetime.now(UTC) >= deadline:
                raise review.ReviewBlocked("Verification claim timed out")

        check()
        expected, baseline, candidate = _prepare(evidence, scope["run_id"], scope["expires_at"])
        _require(expected == scope)
        # Each stage gets its exact archive; reject if image/budget changes.
        for phase, payload in (("baseline", baseline), ("candidate", candidate)):
            check()
            if deadline - datetime.now(UTC) <= timedelta(seconds=80):
                return result("blocked", "Insufficient time remaining for an isolated test")
            if phase != "baseline":
                try:
                    current_image = sandbox.local_image()
                except (sandbox.ScopeUnavailable, sandbox.ScopeTimeout):
                    return result("blocked", "Approved local image check failed")
                if current_image != scope["image_id"]:
                    return result("blocked", "Approved local image changed")
            expected_sha = scope["manifest"][phase + "_sha256"]
            _require(review._sha(payload) == expected_sha)
            observed = _stage(scope, phase, payload, check, expected_sha=expected_sha)
            reports.append({"phase": phase, **observed})
            check()
            if observed["status"] not in {"passed", "failed"}:
                return result("blocked", "No complete passing/failing evidence for " + phase)
            _require(observed.get("archive_sha256") == expected_sha
                     and observed.get("isolation_config_verified") is True
                     and observed.get("cleanup") == "removed"
                     and review.CONTAINER_ID.fullmatch(str(observed.get("container_id")))
                     and observed.get("exit_code") == (0 if observed["status"] == "passed" else 1))
            if len(reports) == 2:
                _require(reports[0]["container_id"] != reports[1]["container_id"])
        states = tuple(row["status"] for row in reports)
        comparison = {("failed", "passed"): "failure_to_pass", ("passed", "failed"): "regression",
                      ("passed", "passed"): "both_passed", ("failed", "failed"): "both_failed"}[states]
        return {**result(states[-1]), "comparison": comparison}
    except (ValueError, TypeError, KeyError, OSError, RecursionError):
        return result("blocked", "Verification approval or evidence unavailable")
