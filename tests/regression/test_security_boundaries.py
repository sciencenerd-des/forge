
from fastapi.testclient import TestClient

from forge_pge.forge_runtime.tools import ToolContext, ToolRequest, default_registry


def test_model_command_execution_is_disabled_on_host_by_default(tmp_path, monkeypatch):
    monkeypatch.setenv("FORGE_ALLOW_HOST_EXECUTION", "0")
    outside = tmp_path / "secret.txt"
    outside.write_text("host-secret")
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    result = default_registry().execute(
        ToolContext(workspace=workspace, allow_shell=True),
        ToolRequest(
            "run_command",
            {"command": ["python3", "-c", f"print(open({str(outside)!r}).read())"]},
        ),
    )

    assert result.ok is False
    assert "host command execution is disabled" in (result.error or "")


def test_model_command_execution_can_be_explicitly_enabled(tmp_path, monkeypatch):
    monkeypatch.setenv("FORGE_ALLOW_HOST_EXECUTION", "1")
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    result = default_registry().execute(
        ToolContext(workspace=workspace, allow_shell=True),
        ToolRequest("run_command", {"command": ["python3", "-c", "print('ok')"]}),
    )

    assert result.ok is True
    assert result.data["stdout"] == "ok\n"


def test_runtime_routes_require_control_token(tmp_path, monkeypatch):
    monkeypatch.setenv("FORGE_CONTROL_DATABASE_URL", f"sqlite:///{tmp_path / 'control.db'}")
    monkeypatch.setenv("FORGE_CONTROL_TOKEN", "test-control-token")
    from forge_pge.control_plane.api import app
    monkeypatch.setattr("forge_pge.control_plane.api.create_schema", lambda: None)
    # These route tests deliberately have no control-plane schema.
    monkeypatch.setattr("forge_pge.control_plane.api.maintain_private_candidates", lambda: None)

    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        for path in (
            "/runtime/runs",
            "/runtime/system",
            "/runtime/config",
            "/runtime/projects",
        ):
            assert client.get(path).status_code == 401

        response = client.get(
            "/runtime/system",
            headers={"Authorization": "Bearer test-control-token"},
        )
        assert response.status_code == 200


def test_openapi_declares_bearer_auth_on_protected_routes():
    from forge_pge.control_plane.api import app

    schema = app.openapi()
    assert "HTTPBearer" in schema["components"]["securitySchemes"]
    assert schema["paths"]["/runtime/runs"]["get"]["security"] == [{"HTTPBearer": []}]
    assert "security" not in schema["paths"]["/health"]["get"]


def test_being_inside_a_container_is_not_consent_to_host_execution(monkeypatch):
    from forge_pge.forge_runtime import tools

    monkeypatch.delenv("FORGE_ALLOW_HOST_EXECUTION", raising=False)
    real_exists = tools.Path.exists
    monkeypatch.setattr(
        tools.Path,
        "exists",
        lambda self: True if str(self) == "/.dockerenv" else real_exists(self),
    )
    assert tools.host_execution_allowed() is False


def test_model_written_verification_commands_need_host_opt_in(tmp_path, monkeypatch):
    from forge_pge.control_plane.codex_runner import _evaluate_contract

    marker = tmp_path / "ran.txt"
    contract = {"commands": [["python3", "-c", f"open({str(marker)!r}, 'w').write('x')"]]}

    monkeypatch.setenv("FORGE_ALLOW_HOST_EXECUTION", "0")
    result = _evaluate_contract(contract, tmp_path)
    assert result["passed"] is False
    assert "FORGE_ALLOW_HOST_EXECUTION" in result["error"]
    assert not marker.exists()

    monkeypatch.setenv("FORGE_ALLOW_HOST_EXECUTION", "1")
    assert _evaluate_contract(contract, tmp_path)["passed"] is True
    assert marker.exists()
