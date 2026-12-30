"""Review-only diff generation on trusted synthetic archives and Git fixtures."""
import io
import json
import os
import subprocess
import tarfile
from types import SimpleNamespace
from uuid import uuid4

import pytest

from forge_pge.control_plane import pinned_sandbox as sandbox
from forge_pge.control_plane import review_artifact as review

IMAGE = "sha256:" + "a" * 64
CONTAINER = "b" * 64


def archive(entries):
    payload = io.BytesIO()
    with tarfile.open(fileobj=payload, mode="w", format=tarfile.PAX_FORMAT) as file:
        for name, content, mode in entries:
            info = tarfile.TarInfo(name)
            info.mode = mode
            if isinstance(content, tarfile.TarInfo):
                info = content
            else:
                info.size = len(content)
            file.addfile(info, io.BytesIO(content) if isinstance(content, bytes) else None)
    return payload.getvalue()


def scope_for(baseline):
    return {"archive_sha256": review._sha(baseline), "archive_bytes": len(baseline),
            "image_id": IMAGE, "run_id": str(uuid4()), "commit": "c" * 40}


def test_deterministic_text_patch_and_explicit_identity():
    baseline = archive([("src/a.txt", b"old\n", 0o644), ("binary.dat", b"\x00", 0o644),
                        ("remove.txt", b"gone", 0o644)])
    candidate = archive([("src/a.txt", b"new\n", 0o644), ("binary.dat", b"\x00", 0o644),
                         ("add.txt", b"created\n", 0o644)])
    scope = scope_for(baseline)
    one = review.compare_archives(baseline, candidate, scope, CONTAINER)
    two = review.compare_archives(baseline, candidate, scope, CONTAINER)
    assert one == two
    assert one["status"] == "review_only" and one["applied"] is False
    assert one["provenance"] == "caller_observed_candidate"
    assert one["scope_digest"] == review.digest(scope)
    assert one["candidate_sha256"] == review._sha(candidate)
    assert one["baseline_sha256"] == scope["archive_sha256"]
    assert one["patch_sha256"] == review._sha(one["patch"].encode())
    assert [c["path"] for c in one["changes"]] == ["add.txt", "remove.txt", "src/a.txt"]
    assert "--- a/src/a.txt\n+++ b/src/a.txt" in one["patch"]
    assert "-old\n+new\n" in one["patch"]
    assert "\\ No newline at end of file" in one["patch"]
    assert "binary.dat" not in one["patch"]


@pytest.mark.parametrize("path", ["../escape", "/absolute", "a/../b", "bad\nname", "bad\x1bname",
    "bad\\name", "CON.txt", "nested/.git/config", "trailing.", "a//b", "x:stream"])
def test_unsafe_names_fail_closed(path):
    baseline = archive([("a.txt", b"old", 0o644)])
    candidate = archive([(path, b"new", 0o644)])
    with pytest.raises(review.ReviewBlocked):
        review.compare_archives(baseline, candidate, scope_for(baseline), CONTAINER)


@pytest.mark.parametrize("kind", [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.CHRTYPE, tarfile.FIFOTYPE])
def test_links_devices_and_fifo_are_never_extracted(kind):
    baseline = archive([("a.txt", b"old", 0o644)])
    entry = tarfile.TarInfo("evil")
    entry.type = kind
    entry.linkname = "a.txt"
    candidate = archive([("evil", entry, 0o644)])
    with pytest.raises(review.ReviewBlocked):
        review.compare_archives(baseline, candidate, scope_for(baseline), CONTAINER)


@pytest.mark.parametrize("entries", [
    [("a.txt", b"new", 0o644), ("A.txt", b"also", 0o644)],
    [("a.txt", b"new", 0o644), ("a.txt", b"duplicate", 0o644)],
    [("a.txt", b"new", 0o644), ("a.txt/child", b"child", 0o644)],
    [("Dir/a", b"x", 0o644), ("dir/b", b"x", 0o644)],
    [("a.txt", b"new", 0o755)],
    [("a.txt", b"new", 0o4644)],
    [("a.txt", b"\x00binary", 0o644)],
    [("a.txt", b"\x1b[31mtext", 0o644)],
    [("a.txt", b"x\r\n", 0o644)],
    [("a.txt", b"x" * (review.MAX_FILE + 1), 0o644)],
    [("a.txt", b"x\n" * (review.MAX_TEXT_LINES + 1), 0o644)],
    [(f"file{i}.txt", b"x", 0o644) for i in range(review.MAX_CHANGED + 1)],
])
def test_unsafe_or_oversized_change_is_not_returned(entries):
    baseline = archive([("a.txt", b"old\n", 0o644)])
    with pytest.raises(review.ReviewBlocked):
        review.compare_archives(baseline, archive(entries), scope_for(baseline), CONTAINER)


def test_wrong_baseline_or_container_identity_blocks():
    baseline = archive([("a.txt", b"a", 0o644)])
    candidate = archive([("a.txt", b"b", 0o644)])
    scope = scope_for(baseline)
    with pytest.raises(review.ReviewBlocked):
        review.compare_archives(baseline, candidate, scope, "unverified")
    with pytest.raises(review.ReviewBlocked):
        review.compare_archives(candidate, baseline, scope, CONTAINER)


@pytest.fixture
def repository(tmp_path):
    repo = tmp_path / "fixture"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    (repo / "notes").mkdir()
    (repo / "notes" / "fixture.txt").write_text("old\n")
    (repo / "unchanged.dat").write_bytes(b"\x00")
    def commit():
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                        "commit", "-m", "synthetic"], cwd=repo, check=True, capture_output=True)
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    return repo, commit(), commit


def test_scope_rejects_wrong_digest_and_replacement_without_docker(repository, monkeypatch):
    repo, commit, _ = repository
    monkeypatch.setattr(sandbox, "local_image", lambda: IMAGE)
    scope = review.prepare_text_review(str(repo), commit, "notes/fixture.txt", b"new\n", str(uuid4()))
    assert scope["commit"] == commit
    assert scope["replacement_sha256"] == review._sha(b"new\n")
    monkeypatch.setattr(sandbox, "docker_base", lambda: pytest.fail("unexpected Docker call"))
    assert review.run_text_review(scope, "0" * 64, b"new\n")["status"] == "blocked"
    assert review.run_text_review(scope, review.digest(scope), b"other\n")["status"] == "blocked"
    assert (repo / "notes" / "fixture.txt").read_text() == "old\n"


@pytest.mark.skipif(os.getenv("FORGE_REAL_DOCKER_TESTS") != "1",
                    reason="requires explicitly provisioned local Forge sandbox")
def test_real_docker_review(repository):
    """Exact approved snapshot + fresh actual container + review-only patch."""
    repo, approved_commit, commit = repository
    replacement = b"approved candidate\n"
    scope = review.prepare_text_review(str(repo), approved_commit, "notes/fixture.txt", replacement, str(uuid4()))
    # HEAD and source checkout move after approval; the fixed candidate must
    # derive from the old committed archive and never change this worktree.
    (repo / "notes" / "fixture.txt").write_text("current host HEAD\n")
    latest = commit()
    result = review.run_text_review(scope, review.digest(scope), replacement)
    assert result["status"] == "review_only", result
    assert result["applied"] is False and result["cleanup"] == "removed"
    assert result["provenance"] == "fresh_local_container_observed"
    assert result["isolation_config_verified"] is True
    assert result["commit"] == approved_commit and result["image_id"] == sandbox.local_image()
    assert review.CONTAINER_ID.fullmatch(result["container_id"])
    assert result["changes"] == [{"path": "notes/fixture.txt", "status": "modified",
        "before_sha256": review._sha(b"old\n"), "after_sha256": review._sha(replacement),
        "before_mode": 0o644, "after_mode": 0o644}]
    assert "-old\n+approved candidate\n" in result["patch"]
    assert "current host HEAD" not in result["patch"]
    assert result["patch_sha256"] == review._sha(result["patch"].encode())
    assert (repo / "notes" / "fixture.txt").read_text() == "current host HEAD\n"
    assert subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip() == latest
    assert subprocess.check_output(["git", "status", "--porcelain"], cwd=repo, text=True) == ""
    assert result["candidate_sha256"] != result["baseline_sha256"]
    base = sandbox.docker_base()
    assert base
    assert subprocess.run([*base, "inspect", result["container_id"]], capture_output=True, timeout=5).returncode != 0
    print(f"Verified fresh review-only candidate: commit={approved_commit}, image={result['image_id']}, "
          f"container={result['container_id']}, patch_sha256={result['patch_sha256']}")

def test_trailing_archive_data_and_case_directory_rename_rejected():
    baseline = archive([("Dir/a.txt", b"a", 0o644)])
    candidate = archive([("dir/b.txt", b"b", 0o644)])
    with pytest.raises(review.ReviewBlocked):
        review.compare_archives(baseline, candidate, scope_for(baseline), CONTAINER)
    with pytest.raises(review.ReviewBlocked):
        review.compare_archives(baseline, baseline + b"x" * 512, scope_for(baseline), CONTAINER)

def test_patch_byte_budget_fail_closed(monkeypatch):
    baseline = archive([("a.txt", b"old\n", 0o644)])
    candidate = archive([("a.txt", b"long replacement\n", 0o644)])
    monkeypatch.setattr(review, "MAX_PATCH_BYTES", 12)
    with pytest.raises(review.ReviewBlocked, match="output limit"):
        review.compare_archives(baseline, candidate, scope_for(baseline), CONTAINER)


def test_unverified_container_id_never_started_or_removed(repository, monkeypatch):
    repo, commit, _ = repository
    monkeypatch.setattr(sandbox, "local_image", lambda: IMAGE)
    scope = review.prepare_text_review(str(repo), commit, "notes/fixture.txt", b"candidate", str(uuid4()))
    monkeypatch.setattr(sandbox, "docker_base", lambda: ["docker"])
    calls = []
    def docker(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout=CONTAINER)
    monkeypatch.setattr(review.subprocess, "run", docker)
    # The Git archive uses Popen, not subprocess.run, so only Docker create is observed.
    monkeypatch.setattr(review, "_observe", lambda *_: "c" * 64)
    monkeypatch.setattr(sandbox, "_bounded_container", lambda *_args, **_kw: pytest.fail("start"))
    monkeypatch.setattr(review, "_cleanup", lambda *_: pytest.fail("remove unverified ID"))
    result = review.run_text_review(scope, review.digest(scope), b"candidate")
    assert result["status"] == "blocked" and result["cleanup"] == "unconfirmed"
    assert len(calls) == 1 and calls[0][1] == "create"


@pytest.mark.parametrize("mutation", [None, "network", "bind", "privileged", "root"])
def test_inspection_rejects_unisolated_daemon_configuration(monkeypatch, mutation):
    host = {"Tmpfs": {"/workspace": "rw,nosuid,nodev,noexec", "/tmp": "rw,nosuid,nodev,noexec"},
            "NetworkMode": "none", "ReadonlyRootfs": True, "Privileged": False,
            "CapDrop": ["ALL"], "SecurityOpt": ["no-new-privileges:true"],
            "PidsLimit": 64, "Memory": 512 * 1024 * 1024, "MemorySwap": 512 * 1024 * 1024,
            "NanoCpus": 1_000_000_000}
    record = {"Id": CONTAINER, "Config": {"User": "10001:10001"}, "HostConfig": host, "Mounts": []}
    if mutation == "network":
        host["NetworkMode"] = "bridge"
    elif mutation == "bind":
        host["Binds"] = ["/host:/workspace"]
    elif mutation == "privileged":
        host["Privileged"] = True
    elif mutation == "root":
        record["Config"]["User"] = "0:0"
    monkeypatch.setattr(review.subprocess, "run",
        lambda *_a, **_k: SimpleNamespace(returncode=0, stdout=json.dumps([record])))
    assert review._isolation_verified(["docker"], CONTAINER) is (mutation is None)


@pytest.mark.parametrize("sample", [
    b"def f():\n\treturn 1\n",
    "print('café → ok')\n".encode("utf-8"),
])
def test_text_accepts_printable_ascii_and_unicode(sample):
    assert review._text(sample)


@pytest.mark.parametrize("sample", [
    b"a\x00b",
    b"a\x07b",
    b"a\x0cb",
    b"a\rb",
    b"a\x7fb",
    "a\x85b".encode("utf-8"),
    "a\u200bb".encode("utf-8"),
])
def test_text_rejects_ascii_and_unicode_control_characters(sample):
    with pytest.raises(review.ReviewBlocked, match="control characters"):
        review._text(sample)
