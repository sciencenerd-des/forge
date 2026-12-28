import hashlib
import io
import subprocess
import tarfile
from unittest.mock import Mock
from uuid import uuid4

import pytest

from forge_pge.control_plane import pinned_sandbox as sandbox

IMAGE = "sha256:" + "a" * 64


def git(repo, *args):
    return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init")
    (root / "tests").mkdir()
    (root / "tests" / "test_example.py").write_text("def test_example(): assert 1 + 1 == 2\n")
    git(root, "add", ".")
    git(root, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "fixture")
    return root


def test_pinned_archive_and_fixed_runner_after_head_changes(repo, monkeypatch):
    monkeypatch.setattr(sandbox, "local_image", lambda: IMAGE)
    monkeypatch.setattr(sandbox, "docker_base", lambda: ["docker", "--host", "unix:///fixture"])
    scope = sandbox.prepare_scope(str(repo))
    original = sandbox.archive_commit(str(repo), scope["commit"])
    assert hashlib.sha256(original).hexdigest() == scope["archive_sha256"]
    (repo / "tests" / "test_example.py").write_text("def test_example(): assert False\n")
    git(repo, "add", ".")
    git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "change HEAD")
    assert git(repo, "rev-parse", "HEAD") != scope["commit"]
    captured = []
    def runner(args, archive):
        captured.append(args)
        assert archive == original
        return 0, b"FORGE_PINNED_PYTEST_EXIT=0\n"
    monkeypatch.setattr(sandbox, "_bounded_container", runner)
    receipt = sandbox.run_pinned(str(repo), scope, str(uuid4()))
    assert receipt["status"] == "passed" and receipt["commit"] == scope["commit"]
    args = captured[0]
    assert IMAGE in args and "--network=none" in args and "--pull=never" in args
    assert "--read-only" in args and "--cap-drop=ALL" in args and "--user=10001:10001" in args
    assert "--memory=512m" in args and "--cpus=1" in args and "--pids-limit=64" in args
    assert "--log-driver=none" in args and "--entrypoint=/usr/bin/timeout" in args
    assert any(a.startswith("--label=org.forge.inbox.task=") for a in args)
    assert "--label=org.forge.inbox.scope=" + sandbox._scope_label(scope) in args
    assert not any(arg in {"-v", "--volume", "--mount", "--privileged"} for arg in args)
    assert sandbox.RUNNER in args and git(repo, "status", "--porcelain") == ""


@pytest.mark.parametrize("kill_error", [None, ProcessLookupError()])
def test_child_cleanup_closes_pipes_even_when_reaping_cannot_finish(kill_error):
    child = Mock()
    child.poll.return_value = None
    child.kill.side_effect = kill_error
    child.wait.side_effect = subprocess.TimeoutExpired("fixture", 5)

    sandbox._close_process(child)

    child.kill.assert_called_once_with()
    if kill_error is None:
        child.wait.assert_called_once_with(timeout=5)
    child.stdin.close.assert_called_once_with()
    child.stdout.close.assert_called_once_with()


@pytest.mark.parametrize("code,marker,expected", [
    (1, b"FORGE_PINNED_PYTEST_EXIT=1", "failed"),
    (5, b"FORGE_PINNED_PYTEST_EXIT=5", "blocked"),
    (0, b"spoofed output", "blocked"),
    (125, b"", "blocked"),
])
def test_failed_empty_and_unverified_runner_results(repo, monkeypatch, code, marker, expected):
    monkeypatch.setattr(sandbox, "local_image", lambda: IMAGE)
    monkeypatch.setattr(sandbox, "docker_base", lambda: ["docker"])
    monkeypatch.setattr(sandbox, "cleanup_owned_container", lambda *_: "unconfirmed")
    scope = sandbox.prepare_scope(str(repo))
    monkeypatch.setattr(sandbox, "_bounded_container", lambda *_: (code, marker))
    result = sandbox.run_pinned(str(repo), scope, str(uuid4()))
    assert result["status"] == expected
    assert bool(result["checks"]) == (expected == "failed")


def test_image_and_archive_mismatch_fail_before_launch(repo, monkeypatch):
    monkeypatch.setattr(sandbox, "local_image", lambda: IMAGE)
    scope = sandbox.prepare_scope(str(repo))
    monkeypatch.setattr(sandbox, "local_image", lambda: "sha256:" + "b" * 64)
    monkeypatch.setattr(sandbox, "_bounded_container", lambda *_: pytest.fail("must not launch"))
    assert sandbox.run_pinned(str(repo), scope, str(uuid4()))["status"] == "blocked"
    monkeypatch.setattr(sandbox, "local_image", lambda: IMAGE)
    monkeypatch.setattr(sandbox, "archive_commit", lambda *_: b"different archive")
    assert sandbox.run_pinned(str(repo), scope, str(uuid4()))["status"] == "blocked"


@pytest.mark.parametrize("name,kind", [("../outside", tarfile.REGTYPE), ("/absolute", tarfile.REGTYPE),
    ("link", tarfile.SYMTYPE), ("hard", tarfile.LNKTYPE), ("device", tarfile.CHRTYPE)])
def test_archive_entry_policy_rejects_unsafe_entries(name, kind):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        entry = tarfile.TarInfo(name)
        entry.type = kind
        entry.linkname = "/etc/passwd"
        archive.addfile(entry)
    with pytest.raises(sandbox.ScopeUnavailable):
        sandbox._validate_archive(buffer.getvalue())


def test_missing_local_docker_is_not_test_evidence(repo, monkeypatch):
    monkeypatch.setattr(sandbox, "docker_base", lambda: None)
    with pytest.raises(sandbox.ScopeUnavailable, match="Local Docker"):
        sandbox.prepare_scope(str(repo))


def test_bounded_output_transport_rejects_oversized_child_output():
    import sys
    with pytest.raises(sandbox.ScopeUnavailable, match="unexpected output"):
        sandbox._bounded_container([sys.executable, "-c", "print('x' * 1000)"], b"")


@pytest.mark.parametrize("test_source,code", [
    ("def test_fixture(): assert 2 + 2 == 4\n", 0),
    ("def test_fixture(): assert False\n", 1),
    ("# no tests\n", 5),
])
def test_inner_harness_with_trusted_synthetic_files(tmp_path, test_source, code):
    # This is a controlled test of the fixed extraction/pytest script, not a
    # production fallback or proof of container isolation. Only these tiny
    # inline synthetic files may execute in the local fixture.
    import sys
    root = tmp_path / "fixture"
    root.mkdir()
    content = test_source.encode()
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        entry = tarfile.TarInfo("tests/test_fixture.py")
        entry.size = len(content)
        archive.addfile(entry, io.BytesIO(content))
    script = sandbox.RUNNER.replace('pathlib.Path("/workspace")', f"pathlib.Path({str(root)!r})")
    script = script.replace('"/usr/bin/python3"', repr(sys.executable))
    out = subprocess.run([sys.executable, "-I", "-B", "-c", script], input=buffer.getvalue(),
                         cwd=root, capture_output=True, timeout=15, check=False)
    assert out.returncode == code
    assert out.stdout == f"FORGE_PINNED_PYTEST_EXIT={code}\n".encode()


def test_expiring_claim_blocks_before_container_start(repo, monkeypatch):
    monkeypatch.setattr(sandbox, "local_image", lambda: IMAGE)
    monkeypatch.setattr(sandbox, "docker_base", lambda: ["docker"])
    monkeypatch.setattr(sandbox, "cleanup_owned_container", lambda *_: "unconfirmed")
    scope = sandbox.prepare_scope(str(repo))
    monkeypatch.setattr(sandbox, "_bounded_container", lambda *_: pytest.fail("expired claim must not start"))
    result = sandbox.run_pinned(str(repo), scope, str(uuid4()), "2000-01-01T00:00:00+00:00")
    assert result["status"] == "blocked"


def test_runner_revision_is_bound_to_approval(repo, monkeypatch):
    monkeypatch.setattr(sandbox, "local_image", lambda: IMAGE)
    scope = sandbox.prepare_scope(str(repo))
    scope["runner_sha256"] = "0" * 64
    monkeypatch.setattr(sandbox, "_bounded_container", lambda *_: pytest.fail("changed runner must not launch"))
    assert sandbox.run_pinned(str(repo), scope, str(uuid4()))["status"] == "blocked"


@pytest.mark.parametrize("matches", [True, False])
def test_cleanup_only_removes_exact_task_scope_image(matches, monkeypatch):
    from types import SimpleNamespace
    scope = {"image_id": IMAGE, "commit": "a" * 40}
    task_id = str(uuid4())
    key = task_id.replace("-", "")
    observed = ("b" * 64) + " " + IMAGE + " " + key + " " + sandbox._scope_label(scope)
    if not matches:
        observed = observed.replace(IMAGE, "sha256:" + "c" * 64)
    calls = []
    def docker(args, **kwargs):
        calls.append((args, kwargs))
        assert kwargs["timeout"] == 5
        return SimpleNamespace(returncode=0, stdout=observed)
    monkeypatch.setattr(sandbox, "docker_base", lambda: ["docker", "--host", "unix:///fixture"])
    monkeypatch.setattr(sandbox.subprocess, "run", docker)
    result = sandbox.cleanup_owned_container(scope, task_id)
    if matches:
        assert result == "removed" and calls[1][0][-3:] == ["rm", "-f", "b" * 64]
    else:
        assert result == "unconfirmed" and len(calls) == 1


def test_isolated_runner_documents_repo_root_import_limitation(tmp_path):
    import sys
    root = tmp_path / "fixture"
    root.mkdir()
    files = {"fixture_pkg/__init__.py": b"VALUE=3\n",
             "tests/test_fixture.py": b"from fixture_pkg import VALUE\ndef test_fixture(): assert VALUE == 3\n"}
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, content in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(content)
            archive.addfile(entry, io.BytesIO(content))
    script = sandbox.RUNNER.replace('pathlib.Path("/workspace")', f"pathlib.Path({str(root)!r})")
    script = script.replace('"/usr/bin/python3"', repr(sys.executable))
    out = subprocess.run([sys.executable, "-I", "-B", "-c", script], input=buffer.getvalue(),
                         cwd=root, capture_output=True, timeout=15, check=False)
    assert out.returncode == 2
    assert out.stdout == b"FORGE_PINNED_PYTEST_EXIT=2\n"
