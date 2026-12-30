"""Pure preparation/verification contract for a future separate batch test claim.

No API, database persistence, Docker launch, or project execution here. Callers
must obtain the receipt and original approval envelope from trusted durable
state, and candidate bytes from the winning review claim, not from clients.
A digest binds bytes to a decision; it is not authentication or authorization.
"""
from __future__ import annotations

import hmac

from . import coding_goal as coding
from . import pinned_sandbox as sandbox
from . import review_artifact as review
from . import strata_batch as batch

ACTION = "sandbox.verify_strata_batch.v1"
PROTECTED = {"conftest.py", "pytest.py", "sitecustomize.py", "usercustomize.py"}
LIMITS = {k: coding.LIMITS[k] for k in ("archive_bytes", "entries", "file_bytes")}
CONTRACT = review.digest({"action": ACTION, "limits": LIMITS,
                          "scope": "committed_root_modules_and_committed_tests",
                          "artifact": "canonical_tar_v1", "apply": "none"})


def _require(condition):
    if not condition:
        raise review.ReviewBlocked("Candidate test artifact identity or scope mismatch")


def _matches(actual, expected):
    return (isinstance(actual, str) and actual.isascii()
            and hmac.compare_digest(actual, expected))


def prepare_pair(*, approval, receipt, artifact):
    """Return immutable manifest, pinned baseline and reconstructed archive in memory.

    Restrict the first verifier to small standalone projects. No test modules
    or startup hooks may be model-editable, even if a prior review allowed it.
    Read the exact pinned commit, never the working tree. The receipt patch is
    regenerated for comparison only; it is never interpreted as instructions.
    """
    try:
        scope = approval["sandbox"]
        options = scope["coding"]
        task_id = approval["task_id"]
        _require(set(approval) == {"action", "task_id", "session_id", "project_id", "checkout", "sandbox"})
        _require(approval["action"] == batch.ACTION
                 and options["run_id"] == task_id
                 and options["goal_id"] == approval["session_id"]
                 and scope["runner_sha256"] == batch.CONTRACT_SHA
                 and scope["limits"] == batch.LIMITS
                 and scope["command"] == batch.COMMAND
                 and options.get("candidate_retention") == batch.RETENTION
                 and scope["image_id"] is None)
        approval_digest = review.digest(approval)
        result = receipt["review"]
        _require(receipt["id"] == task_id and receipt["project_id"] == approval["project_id"]
                 and receipt["status"] == "review_ready" and receipt.get("reason") is None
                 and receipt["sandbox"] == scope
                 and receipt["commit"] == scope["commit"] and receipt["checks"] == []
                 and _matches(result["approval_digest"], approval_digest)
                 and result["syntax"] == "compiled")
        targets = batch.canonical_targets(options["targets"])
        _require(targets == options["targets"]
                 and all(coding.MODULE.fullmatch(path) and path not in PROTECTED for path in targets))
        # This read is bounded independently of model output.
        raw = sandbox.archive_commit(approval["checkout"], scope["commit"], max_bytes=LIMITS["archive_bytes"])
        all_files = review._files(raw)
        tests = {p: v for p, v in all_files.items() if coding.TEST.fullmatch(p)}
        _require(all(p in all_files for p in targets) and bool(tests)
                 and len(all_files) <= LIMITS["entries"]
                 and set(all_files) <= set(targets) | set(tests) | {"SPEC.md"})
        for content, _ in all_files.values():
            _require(len(content) <= LIMITS["file_bytes"])
            review._text(content)
        old = {p: all_files[p] for p in targets}
        baseline = coding._tar(old)
        _require(isinstance(artifact, bytes) and len(artifact) <= LIMITS["archive_bytes"])
        new = review._files(artifact)
        _require(set(new) == set(old) and coding._tar(new) == artifact)
        for p in targets:
            content, mode = new[p]
            _require(0 < len(content) <= LIMITS["file_bytes"] and mode == old[p][1])
            compile(content.decode("utf-8"), p, "exec", dont_inherit=True)
        edited = {p for p in targets if old[p] != new[p]}
        comparison = batch._patch(baseline, artifact, scope, edited, old_files=old, new_files=new)
        _require(all(result.get(k) == v for k, v in comparison.items()))
        candidate = coding._tar({**all_files, **new})
        # Verify candidate reconstruction leaves the tests and every other
        # non-target byte/mode untouched, before any execution is considered.
        reconstructed = review._files(candidate)
        _require(set(reconstructed) == set(all_files)
                 and all(reconstructed[p] == all_files[p] for p in all_files if p not in targets))
        manifest = {
            "action": ACTION, "contract_sha256": CONTRACT,
            "review_task_id": task_id, "session_id": approval["session_id"],
            "project_id": approval["project_id"], "commit": scope["commit"],
            "review_approval_digest": approval_digest, "review_receipt_sha256": review.digest(receipt),
            "review_candidate_sha256": review._sha(artifact), "review_patch_sha256": comparison["patch_sha256"],
            "baseline_sha256": review._sha(raw), "candidate_sha256": review._sha(candidate),
            "candidate_bytes": len(candidate), "targets": targets,
            "tests_sha256": review._sha(coding._tar(tests)), "limits": dict(LIMITS),
        }
        return manifest, raw, candidate
    except (ValueError, TypeError, KeyError, OSError, SyntaxError, RecursionError) as exc:
        if isinstance(exc, review.ReviewBlocked):
            raise
        raise review.ReviewBlocked("Candidate test artifact could not be verified") from None


def prepare(*, approval, receipt, artifact):
    manifest, _, candidate = prepare_pair(approval=approval, receipt=receipt, artifact=artifact)
    return manifest, candidate


def verify(*, approval, receipt, artifact, manifest, approved_digest):
    """Reconstruct again after a separate approval; fail closed on stale bytes.

    The eventual claim owner must authorize the actual image, runner, test
    action, expiry and scope in durable state as well; this helper never runs it.
    """
    expected, candidate = prepare(approval=approval, receipt=receipt, artifact=artifact)
    _require(manifest == expected and _matches(approved_digest, review.digest(expected)))
    return candidate
