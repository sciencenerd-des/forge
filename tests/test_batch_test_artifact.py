"""Candidate binding tests, no Docker, model, checkout mutation or execution."""
from __future__ import annotations

import copy
import json
import subprocess
from uuid import uuid4

import pytest

from forge_pge.control_plane import batch_test_artifact as verifier
from forge_pge.control_plane import coding_goal as coding
from forge_pge.control_plane import review_artifact as review
from forge_pge.control_plane import strata_batch as batch


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


@pytest.fixture
def evidence(tmp_path, request):
    repo = tmp_path / "project"
    repo.mkdir()
    git(repo, "init", "-q")
    (repo / "tests").mkdir()
    (repo / "tests/test_contract.py").write_text(getattr(request, "param", "def test_expected():\n    assert True\n"))
    (repo / "calc.py").write_text("def amount():\n    return 1\n")
    (repo / "label.py").write_text("def label():\n    return 'old'\n")
    git(repo, "add", ".")
    git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "-qm", "baseline")
    task_id, sid = str(uuid4()), str(uuid4())
    scope = batch.prepare(str(repo), goal_id=sid, run_id=task_id, goal="Coordinated change",
                          model="fixture", expires_at="2027-01-01T00:00:00Z",
                          targets=["calc.py", "label.py"], endpoint_url="http://127.0.0.1:12345")
    baseline, files = batch._read(str(repo), scope["commit"], scope["coding"]["targets"])
    new, edited = batch.candidate_for(json.dumps({"edits": [
        {"path": "calc.py", "old_string": "return 1", "new_string": "return 2"},
        {"path": "label.py", "old_string": "'old'", "new_string": "'new'"},
    ]}), files, scope["coding"]["targets"], "synthetic-test-credential")
    artifact = coding._tar(new)
    approval = {"task_id": task_id, "session_id": sid, "project_id": "fixture",
                "action": batch.ACTION, "checkout": str(repo), "sandbox": scope}
    receipt = {"id": task_id, "project_id": "fixture", "status": "review_ready",
               "commit": scope["commit"], "sandbox": copy.deepcopy(scope), "checks": [],
               "review": {**batch._patch(baseline, artifact, scope, edited),
                          "approval_digest": review.digest(approval), "syntax": "compiled"}}
    return repo, {"approval": approval, "receipt": receipt, "artifact": artifact}


def test_exact_candidate_and_committed_tests_reconstructed_only_in_memory(evidence):
    repo, inputs = evidence
    (repo / "calc.py").write_text("uncommitted = True\n")
    (repo / "tests/test_contract.py").write_text("uncommitted = True\n")
    before = git(repo, "status", "--porcelain")
    manifest, archive = verifier.prepare(**inputs)
    assert verifier.verify(**inputs, manifest=manifest, approved_digest=review.digest(manifest)) == archive
    files = review._files(archive)
    assert files["calc.py"][0] == b"def amount():\n    return 2\n"
    assert files["label.py"][0] == b"def label():\n    return 'new'\n"
    assert files["tests/test_contract.py"][0] == b"def test_expected():\n    assert True\n"
    assert manifest["candidate_sha256"] == review._sha(archive)
    assert manifest["review_receipt_sha256"] == review.digest(inputs["receipt"])
    assert git(repo, "status", "--porcelain") == before
    assert (repo / "calc.py").read_text() == "uncommitted = True\n"


@pytest.mark.parametrize("field,value", [
    ("status", "blocked"), ("checks", [{"status": "passed"}]), ("commit", "0" * 40),
    ("id", "wrong"), ("project_id", "wrong"),
])
def test_receipt_scope_mismatch(evidence, field, value):
    _, inputs = evidence
    inputs["receipt"][field] = value
    with pytest.raises(review.ReviewBlocked):
        verifier.prepare(**inputs)


@pytest.mark.parametrize("field,value", [
    ("patch", "arbitrary instructions"), ("patch_sha256", "0" * 64),
    ("approval_digest", "0" * 64), ("candidate_sha256", "0" * 64),
    ("applied", True), ("execution", "passed"), ("changes", []),
])
def test_receipt_patch_or_provenance_mismatch(evidence, field, value):
    _, inputs = evidence
    inputs["receipt"]["review"][field] = value
    with pytest.raises(review.ReviewBlocked):
        verifier.prepare(**inputs)


@pytest.mark.parametrize("mutation", ["bytes", "extra", "missing", "mode", "syntax", "trailing", "legacy"])
def test_bad_artifact_rejected(evidence, mutation):
    _, inputs = evidence
    files = review._files(inputs["artifact"])
    if mutation == "bytes":
        files["calc.py"] = (b"def amount():\n    return 3\n", 0o644)
    elif mutation == "extra":
        files["tests/test_contract.py"] = (b"assert True\n", 0o644)
    elif mutation == "missing":
        del files["label.py"]
    elif mutation == "mode":
        files["calc.py"] = (files["calc.py"][0], 0o755)
    elif mutation == "syntax":
        files["calc.py"] = (b"def (", 0o644)
    inputs["artifact"] = coding._tar(files)
    if mutation == "trailing":
        inputs["artifact"] += b"\0" * 512
    elif mutation == "legacy":
        inputs["artifact"] = None
    with pytest.raises(review.ReviewBlocked):
        verifier.prepare(**inputs)


def test_separate_digest_rejects_stale_manifest_even_if_receipt_otherwise_valid(evidence):
    _, inputs = evidence
    manifest, _ = verifier.prepare(**inputs)
    digest = review.digest(manifest)
    with pytest.raises(review.ReviewBlocked):
        verifier.verify(**inputs, manifest=manifest, approved_digest="0" * 64)
    inputs["receipt"]["created_at"] = "changed"
    newer, _ = verifier.prepare(**inputs)
    with pytest.raises(review.ReviewBlocked):
        verifier.verify(**inputs, manifest=newer, approved_digest=digest)
    with pytest.raises(review.ReviewBlocked):
        verifier.verify(**inputs, manifest=manifest, approved_digest=digest)


def test_prior_approval_change_and_editable_tests_fail_closed(evidence):
    _, inputs = evidence
    inputs["approval"]["session_id"] = "different"
    with pytest.raises(review.ReviewBlocked):
        verifier.prepare(**inputs)
    inputs["approval"]["session_id"] = inputs["approval"]["sandbox"]["coding"]["goal_id"]
    inputs["approval"]["sandbox"]["coding"]["targets"] = ["calc.py", "tests/test_contract.py"]
    inputs["receipt"]["sandbox"] = copy.deepcopy(inputs["approval"]["sandbox"])
    inputs["receipt"]["review"]["approval_digest"] = review.digest(inputs["approval"])
    with pytest.raises(review.ReviewBlocked):
        verifier.prepare(**inputs)


@pytest.fixture
def test_scope(evidence, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from forge_pge.control_plane import batch_test_runner as gate

    _, inputs = evidence
    expires = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    deadline = (datetime.now(UTC) + timedelta(seconds=175)).isoformat()
    monkeypatch.setattr(gate.sandbox, "local_image", lambda: "sha256:" + "a" * 64)
    scope = gate.prepare_scope(inputs, run_id=str(uuid4()), expires_at=expires)
    return gate, inputs, scope, deadline


def _observed(phase, payload, status):
    return {"status": status, "reason": None, "cleanup": "removed",
            "isolation_config_verified": True, "archive_sha256": review._sha(payload),
            "container_id": ("a" if phase == "baseline" else "b") * 64,
            "exit_code": 0 if status == "passed" else 1}


@pytest.mark.parametrize("states,comparison", [
    (("failed", "passed"), "failure_to_pass"), (("passed", "failed"), "regression"),
    (("passed", "passed"), "both_passed"), (("failed", "failed"), "both_failed"),
])
def test_distinct_baseline_and_candidate_evidence(test_scope, monkeypatch, states, comparison):
    gate, inputs, scope, deadline = test_scope
    seen = []
    def stage(scope, phase, payload, checkpoint):
        checkpoint()
        seen.append((phase, review._files(payload)))
        return _observed(phase, payload, states[len(seen) - 1])
    monkeypatch.setattr(gate, "_stage", stage)
    result = gate.run(scope, review.digest(scope), inputs, claim_deadline=deadline, checkpoint=lambda: None)
    assert result["status"] == states[-1] and result["comparison"] == comparison
    assert [phase for phase, _ in seen] == ["baseline", "candidate"]
    assert seen[0][1]["tests/test_contract.py"] == seen[1][1]["tests/test_contract.py"]
    assert seen[0][1]["calc.py"] != seen[1][1]["calc.py"]
    assert result["applied"] is False


@pytest.mark.parametrize("status", ["no_tests", "timeout", "test_error", "invalid", "blocked"])
def test_incomplete_baseline_never_launches_candidate(test_scope, monkeypatch, status):
    gate, inputs, scope, deadline = test_scope
    seen = []
    def stage(scope, phase, payload, checkpoint):
        seen.append(phase)
        return _observed(phase, payload, status)
    monkeypatch.setattr(gate, "_stage", stage)
    result = gate.run(scope, review.digest(scope), inputs, claim_deadline=deadline, checkpoint=lambda: None)
    assert result["status"] == "blocked" and "comparison" not in result and seen == ["baseline"]


@pytest.mark.parametrize("field", ["image_id", "runner_sha256", "manifest", "expires_at", "digest", "claim"])
def test_changed_approval_never_creates_container(test_scope, monkeypatch, field):
    from datetime import UTC, datetime, timedelta

    gate, inputs, scope, deadline = test_scope
    scope = copy.deepcopy(scope)
    if field == "image_id":
        scope[field] = "sha256:" + "b" * 64
    elif field == "runner_sha256":
        scope[field] = "0" * 64
    elif field == "manifest":
        scope[field]["tests_sha256"] = "0" * 64
    elif field == "expires_at":
        scope[field] = "2000-01-01T00:00:00+00:00"
    elif field == "claim":
        deadline = (datetime.now(UTC) + timedelta(seconds=181)).isoformat()
    monkeypatch.setattr(gate, "_stage", lambda *args: pytest.fail("unapproved execution"))
    digest = "0" * 64 if field == "digest" else review.digest(scope)
    assert gate.run(scope, digest, inputs, claim_deadline=deadline, checkpoint=lambda: None)["status"] == "blocked"


@pytest.mark.parametrize("code,output,status", [
    (0, b"FORGE_PINNED_PYTEST_EXIT=0\n", "passed"),
    (1, b"FORGE_PINNED_PYTEST_EXIT=1\n", "failed"),
    (2, b"FORGE_PINNED_PYTEST_EXIT=2\n", "test_error"),
    (5, b"FORGE_PINNED_PYTEST_EXIT=5\n", "no_tests"),
    (124, b"", "timeout"), (137, b"", "timeout"), (0, b"", "invalid"),
    (0, b"FORGE_PINNED_PYTEST_EXIT=1\n", "invalid"),
    (0, b"FORGE_PINNED_PYTEST_EXIT=0\nextra", "invalid"),
])
def test_strict_test_process_evidence(code, output, status):
    from forge_pge.control_plane import batch_test_runner as gate

    assert gate._classify(code, output)[0] == status


@pytest.mark.parametrize("failure", ["isolation", "cleanup", "identity", "creation"])
def test_stage_refuses_unverified_container_and_cleanup(test_scope, monkeypatch, failure):
    from types import SimpleNamespace

    gate, inputs, scope, deadline = test_scope
    _, baseline, _ = verifier.prepare_pair(**inputs)
    container = "a" * 64
    launches = []
    cleaned = []
    monkeypatch.setattr(gate.sandbox, "docker_base", lambda: ["docker"])
    def create(args, **kwargs):
        assert "--network=none" in args and "--read-only" in args and "--pull=never" in args
        assert "--user=10001:10001" in args and "--cap-drop=ALL" in args
        assert not any(arg.startswith(("--mount", "-v=")) for arg in args)
        return SimpleNamespace(returncode=1 if failure == "creation" else 0, stdout=container)
    monkeypatch.setattr(gate.subprocess, "run", create)
    monkeypatch.setattr(review, "_observe", lambda *args: None if failure == "identity" else container)
    monkeypatch.setattr(review, "_isolation_verified", lambda *args: failure != "isolation")
    def cleanup(*args):
        cleaned.append(args[-1])
        return failure != "cleanup"
    monkeypatch.setattr(review, "_cleanup", cleanup)
    def bounded(args, payload, **kwargs):
        launches.append(payload)
        return 0, b"FORGE_PINNED_PYTEST_EXIT=0\n"
    monkeypatch.setattr(gate.sandbox, "_bounded_container", bounded)
    result = gate._stage(scope, "baseline", baseline, lambda: None)
    assert result["status"] == "blocked"
    assert bool(launches) == (failure == "cleanup")
    assert bool(cleaned) == (failure != "creation")


def test_second_stage_cannot_reuse_first_container(test_scope, monkeypatch):
    gate, inputs, scope, deadline = test_scope
    monkeypatch.setattr(gate, "_stage", lambda scope, phase, payload, checkpoint:
                        {**_observed(phase, payload, "passed"), "container_id": "a" * 64})
    assert gate.run(scope, review.digest(scope), inputs, claim_deadline=deadline, checkpoint=lambda: None)["status"] == "blocked"


@pytest.mark.parametrize("evidence", [
    "import sys\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n"
    "from calc import amount\nfrom label import label\ndef test_expected():\n    assert (amount(), label()) == (2, 'new')\n",
    "def helper():\n    pass\n",
], indirect=True)
def test_real_docker_batch_verifier(evidence):
    import os
    from datetime import UTC, datetime, timedelta

    from forge_pge.control_plane import batch_test_runner as gate

    if os.getenv("FORGE_REAL_DOCKER_TESTS") != "1":
        pytest.skip("requires explicit local trusted Docker image")
    repo, inputs = evidence
    expected_no_tests = "def helper" in (repo / "tests/test_contract.py").read_text()
    scope = gate.prepare_scope(inputs, run_id=str(uuid4()),
                               expires_at=(datetime.now(UTC) + timedelta(hours=1)).isoformat())
    deadline = (datetime.now(UTC) + timedelta(seconds=175)).isoformat()
    result = gate.run(scope, review.digest(scope), inputs, claim_deadline=deadline, checkpoint=lambda: None)
    if expected_no_tests:
        assert result["status"] == "blocked" and result["runs"][0]["status"] == "no_tests", result
        assert len(result["runs"]) == 1
    else:
        assert result["status"] == "passed" and result["comparison"] == "failure_to_pass", result
        assert len(result["runs"]) == 2
        assert result["runs"][0]["container_id"] != result["runs"][1]["container_id"]
    assert all(run["cleanup"] == "removed" and run["isolation_config_verified"] for run in result["runs"])
    assert git(repo, "status", "--porcelain") == ""


def test_cancellation_during_isolation_always_attempts_owned_cleanup(test_scope, monkeypatch):
    from types import SimpleNamespace

    gate, inputs, scope, deadline = test_scope
    _, baseline, _ = verifier.prepare_pair(**inputs)
    owned = "a" * 64
    events = []
    monkeypatch.setattr(gate.sandbox, "docker_base", lambda: ["docker"])
    monkeypatch.setattr(gate.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout=owned))
    monkeypatch.setattr(review, "_observe", lambda *args: owned)
    monkeypatch.setattr(review, "_isolation_verified", lambda *args: True)
    monkeypatch.setattr(review, "_cleanup", lambda *args: events.append(args[-1]) or True)
    def canceled(*args, **kwargs):
        raise coding.Stopped("fixture cancellation")
    monkeypatch.setattr(gate.sandbox, "_bounded_container", canceled)
    with pytest.raises(coding.Stopped):
        gate._stage(scope, "baseline", baseline, lambda: None)
    assert events == [owned]


def test_inconclusive_candidate_is_not_a_pass(test_scope, monkeypatch):
    gate, inputs, scope, deadline = test_scope
    monkeypatch.setattr(gate, "_stage", lambda scope, phase, payload, checkpoint:
                        _observed(phase, payload, "passed" if phase == "baseline" else "no_tests"))
    result = gate.run(scope, review.digest(scope), inputs, claim_deadline=deadline, checkpoint=lambda: None)
    assert result["status"] == "blocked" and "comparison" not in result
    assert [run["status"] for run in result["runs"]] == ["passed", "no_tests"]
