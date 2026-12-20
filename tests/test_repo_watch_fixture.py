import subprocess
import sys
from pathlib import Path
from subprocess import CompletedProcess

from forge_pge.control_plane import repo_watch_fixture as fixture


def test_fixture_logic_has_real_pass_and_fail():
    # Unit-test the built-in bytes separately. Production never runs host Python.
    for case, code in (("pass", 0), ("fail", 1)):
        run = subprocess.run(
            [sys.executable, "-I", "-B", "-c", fixture._FIXTURE, case],
            capture_output=True, text=True, timeout=5, check=False,
        )
        assert (run.returncode, run.stdout.strip()) == (code, "FORGE_FIXTURE_" + case.upper())
        assert "Ran 1 test" in run.stderr


def test_blocks_without_docker(monkeypatch):
    monkeypatch.setattr(fixture.shutil, "which", lambda _: None)
    monkeypatch.setattr(fixture, "_docker_socket", lambda: None)
    result = fixture.run_alpha_fixture("pass")
    assert result["status"] == "blocked"
    assert result["checks"] == []


def test_fixed_container_boundary_and_attestation(monkeypatch):
    monkeypatch.setattr(fixture.shutil, "which", lambda _: "/bin/docker")
    monkeypatch.setattr(fixture, "_docker_socket", lambda: Path("/var/run/docker.sock"))
    image = "sha256:" + "a" * 64
    runs = []
    outcome = iter(((0, "FORGE_FIXTURE_PASS"), (1, "FORGE_FIXTURE_FAIL"), (1, "")))

    def fake(command, **kwargs):
        assert command[:3] == ["/bin/docker", "--host", "unix:///var/run/docker.sock"]
        assert "DOCKER_HOST" not in kwargs["env"] and "DOCKER_CONFIG" not in kwargs["env"]
        if command[3:5] == ["image", "inspect"]:
            return CompletedProcess(command, 0, image, "")
        runs.append(command)
        code, marker = next(outcome)
        return CompletedProcess(command, code, marker, "")

    monkeypatch.setattr(fixture.subprocess, "run", fake)
    assert fixture.run_alpha_fixture("pass")["status"] == "passed"
    assert fixture.run_alpha_fixture("fail")["status"] == "failed"
    assert fixture.run_alpha_fixture("pass")["status"] == "blocked"
    for command in runs:
        assert {"--network=none", "--pull=never", "--read-only", "--cap-drop=ALL"} <= set(command)
        assert not {"--volume", "--mount", "-v"} & set(command)
        assert image in command
