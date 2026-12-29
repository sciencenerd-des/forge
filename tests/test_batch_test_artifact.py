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
def evidence(tmp_path):
    repo = tmp_path / "project"
    repo.mkdir()
    git(repo, "init", "-q")
    (repo / "tests").mkdir()
    (repo / "tests/test_contract.py").write_text("def test_expected():\n    assert True\n")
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
