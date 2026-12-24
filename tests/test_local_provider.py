"""Real loopback HTTP fixture; no provider, paid account or project data."""
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from forge_pge.forge_runtime.local_provider import (
    BASE_URL,
    MUSE_MODEL_ID,
    LocalProvider,
    LocalProviderError,
    active_local_provider,
    bind_local_provider,
)
from forge_pge.forge_runtime.local_provider_check import check

MODEL = "fixture/muse-local"
LOCAL_KEY = "synthetic-local-key"
CLOUD_KEY = "synthetic-cloud-key"


@pytest.fixture
def server(tmp_path):
    state = {"calls": [], "trap": [], "mode": "ok", "model": MODEL}

    class Trap(BaseHTTPRequestHandler):
        def do_GET(self):
            state["trap"].append(self.path)
            self.send_error(500)

        do_POST = do_GET

        def log_message(self, *_):
            pass

    trap = ThreadingHTTPServer(("127.0.0.1", 0), Trap)
    trap_port = trap.server_address[1]
    state["trap_url"] = f"http://127.0.0.1:{trap_port}"

    class Handler(BaseHTTPRequestHandler):
        def _json(self, value):
            payload = json.dumps(value).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def _redirect(self):
            self.send_response(307)
            self.send_header("Location", state["trap_url"] + "/cloud")
            self.end_headers()

        def do_GET(self):
            state["calls"].append(("GET", self.path, None, self.headers.get("Authorization")))
            if state["mode"] == "redirect_models":
                self._redirect()
                return
            item = {"id": "wrong/model" if state["mode"] == "unknown" else state["model"]}
            if state["mode"] != "missing_loaded":
                item["loaded"] = state["mode"] != "unloaded"
            if state["mode"] == "embedding":
                item["type"] = "embedding"
            self._json({"data": [item, item] if state["mode"] == "duplicate" else [item]})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state["calls"].append(("POST", self.path, body, self.headers.get("Authorization")))
            if state["mode"] == "redirect_chat":
                self._redirect()
                return
            if state["mode"] == "error":
                self.send_error(403, "response contains " + LOCAL_KEY)
                return
            name = body.get("response_format", {}).get("json_schema", {}).get("name")
            replies = {
                "planner_output": {"new_tasks": []},
                "executor_action": {"type": "heartbeat", "progress_summary": "FORGE_LOCAL_OK"},
                "evaluator_output": {"decision": "blocked", "task_completed": False,
                                     "reason": "FORGE_LOCAL_OK", "missing_items": []},
                "audit_contract": {"checklist": [], "tests": []},
            }
            content = json.dumps(replies[name]) if name in replies else "FORGE_LOCAL_OK"
            if state["mode"] == "malicious_text":
                content = LOCAL_KEY
            message = {"content": content}
            if state["mode"] == "tool_response":
                message["tool_calls"] = [{"id": "fixture", "type": "function"}]
            self._json({"model": "wrong/model" if state["mode"] == "mismatch" else state["model"],
                        "choices": [{"message": message, "finish_reason": "length" if state["mode"] == "truncated" else "stop"}]})
            if state["mode"] == "unload_after_first":
                state["mode"] = "unloaded"

        def log_message(self, *_):
            pass

    # Real literal endpoint, not a monkeypatch or configurable alternative.
    local = ThreadingHTTPServer(("127.0.0.1", 8888), Handler)
    threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in (local, trap)]
    for thread in threads:
        thread.start()
    try:
        yield state
    finally:
        for svc in (local, trap):
            svc.shutdown()
            svc.server_close()
        for thread in threads:
            thread.join(timeout=2)


def test_actual_cli_all_roles_use_exact_local_model_and_key(server, tmp_path):
    trap = server["trap_url"]
    env = {
        **os.environ, "FORGE_HOME": str(tmp_path / "home"),
        "DATABASE_URL": f"sqlite:///{tmp_path / 'fixture.db'}",
        "FORGE_UNSLOTH_API_KEY": LOCAL_KEY,
        "OPENAI_API_KEY": CLOUD_KEY, "FORGE_LLM_API_KEY": CLOUD_KEY,
        "FORGE_EXECUTOR_API_KEY": CLOUD_KEY, "LLM_MODEL": "cloud/model",
        "PGE_EXECUTOR_MODEL": "cloud/model", "FORGE_LLM_BASE_URL": trap,
        "PGE_STEWARD_BASE_URL": trap, "PGE_STEWARD_MODEL": "cloud/model",
        "FORGE_LLM_DIALECT": "ollama", "FORGE_EMBED_BASE_URL": trap,
        "HTTP_PROXY": trap, "HTTPS_PROXY": trap, "ALL_PROXY": trap,
        "NO_PROXY": "", "no_proxy": "", "http_proxy": trap, "https_proxy": trap,
    }
    cmd = [sys.executable, "-m", "forge_pge.forge_cli", "local-provider-check",
           "--model-id", MODEL, "--probe-roles", "--reasoning", "low", "--timeout", "5", "--probe-output-tokens", "128"]
    completed = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=40)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    # Some existing modules emit initialization notices; only the final JSON is diagnostic.
    report = json.loads(completed.stdout[completed.stdout.index('{"endpoint"'):] if '{"endpoint"' in completed.stdout
                        else completed.stdout[completed.stdout.index('{\n  "endpoint"'):])
    assert report["endpoint"] == BASE_URL and report["model_id"] == MODEL
    assert set(report["roles"]) == {"general", "planner", "executor", "evaluator", "auditor", "steward", "escalation"}
    assert set(report["roles"].values()) == {"passed"}
    assert LOCAL_KEY not in completed.stdout + completed.stderr
    assert CLOUD_KEY not in completed.stdout + completed.stderr
    assert server["trap"] == []
    assert len(server["calls"]) == 16
    gets = [c for c in server["calls"] if c[0] == "GET"]
    posts = [c for c in server["calls"] if c[0] == "POST"]
    assert gets == [("GET", "/v1/models", None, "Bearer " + LOCAL_KEY)] * 9
    assert report["model_loaded"] is True and report["inference_verified"] is True
    assert all(method == "POST" and path == "/v1/chat/completions" and auth == "Bearer " + LOCAL_KEY
               and body["model"] == MODEL and body["reasoning_effort"] == "low"
               and body["stream"] is False and body["enable_tools"] is False
               and body["context_overflow"] == "error" and body["max_tokens"] == 128
               for method, path, body, auth in posts)
    assert all("temperature" not in p[2] and "top_p" not in p[2] for p in posts)
    assert [p[2].get("response_format", {}).get("json_schema", {}).get("name") for p in posts] == [
        None, "planner_output", "executor_action", "evaluator_output", "audit_contract", None, None]


@pytest.mark.parametrize(("mode", "expected_count"), [
    ("unknown", 1), ("redirect_models", 1), ("redirect_chat", 4),
    ("mismatch", 4), ("error", 4), ("unloaded", 1), ("missing_loaded", 1),
    ("unload_after_first", 5), ("embedding", 1), ("tool_response", 4), ("truncated", 4),
    ("duplicate", 1), ("malicious_text", 4),
])
def test_fails_closed_without_retries_or_redirects(server, monkeypatch, mode, expected_count):
    server["mode"] = mode
    monkeypatch.setenv("HTTP_PROXY", server["trap_url"])
    monkeypatch.setenv("NO_PROXY", "")
    result = check(LocalProvider(MODEL, bearer=LOCAL_KEY, timeout=3), probe_roles=True)
    assert result["status"] == "blocked"
    assert len(server["calls"]) == expected_count
    assert server["trap"] == []
    assert LOCAL_KEY not in json.dumps(result)
    assert active_local_provider() is None


def test_advertisement_only_no_inference_and_no_ambient_auth(server, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", CLOUD_KEY)
    assert check(LocalProvider(MODEL))["status"] == "passed"
    assert server["calls"] == [("GET", "/v1/models", None, None)]


def test_strict_binding_rejects_alternate_paths_and_disables_optional_services(server, monkeypatch):
    from forge_pge import forge_config
    from forge_pge.app import services
    from forge_pge.app.context_compression import compress_context_pack
    from forge_pge.engine import auditor
    from forge_pge.engine.nodes.evaluator_node import _review_call_with_fallback
    from forge_pge.forge_runtime import context_compactor, llm
    monkeypatch.setenv("FORGE_LLM_BASE_URL", server["trap_url"])
    monkeypatch.setenv("FORGE_LLM_DIALECT", "ollama")
    monkeypatch.setenv("FORGE_EMBED_ENABLED", "true")
    monkeypatch.setenv("FORGE_MEMORY_RERANK", "true")
    monkeypatch.setenv("PGE_HEADROOM_ENABLED", "true")
    monkeypatch.setattr(services, "_cached_reranker", lambda: pytest.fail("reranker invoked"))

    class BrokenReviewer:
        def generate_json(self, *a, **k):
            raise LocalProviderError("synthetic primary failure")

    class NeverCalled:
        def generate_json(self, *a, **k):
            pytest.fail("fallback reviewer invoked")

    with bind_local_provider(LocalProvider(MODEL, bearer=LOCAL_KEY)):
        with pytest.raises(LocalProviderError):
            llm.client_for("executor")
        with pytest.raises(LocalProviderError):
            llm.detect_model(server["trap_url"], "fallback")
        with pytest.raises(LocalProviderError):
            auditor.cloud_chat([], model="cloud/model")
        with pytest.raises(LocalProviderError):
            auditor._codex_chat("synthetic")
        with pytest.raises(LocalProviderError):
            _review_call_with_fallback("test", {}, 32, BrokenReviewer(), NeverCalled())
        with pytest.raises(LocalProviderError):
            with bind_local_provider(LocalProvider(MODEL)):
                pytest.fail("second binding")
        assert all(forge_config.provider_for(role)["model"] == MODEL for role in forge_config.ROLES)
        assert all(forge_config.provider_for(role)["base_url"] == BASE_URL for role in forge_config.ROLES)
        assert forge_config.llm_dialect("executor") == "openai"
        assert forge_config.embedding_provider()["enabled"] is False
        assert services.MemoryService(None)._generate_embedding("synthetic") is None
        assert services.MemoryService(None)._rerank_results("synthetic", [1, 2], 1) == [1]
        assert compress_context_pack(None, project_id="p", goal_id="g", task_id="t", pack={"a": 1}) == {"a": 1}
        assert context_compactor.prune_ollama_kv() is False
        assert auditor.web_search_cached("synthetic") == ""
        assert auditor.research_and_cache("synthetic") == ""
        monkeypatch.setattr(auditor, "template_contract", lambda *a: {})
        with pytest.raises(LocalProviderError, match="did not produce"):
            auditor.generate_contract("synthetic goal")
    assert server["trap"] == []
    assert [c[0] for c in server["calls"]] == ["GET", "GET", "POST"]
    assert active_local_provider() is None


@pytest.mark.parametrize("model", ["", "auto", " AUTO ", "x\nInjected"])
def test_rejects_invalid_model_ids(model):
    with pytest.raises(LocalProviderError):
        LocalProvider(model)


def test_invalid_probe_budget_does_not_contact_local_service(server):
    result = check(LocalProvider(MODEL), probe_roles=True, output_tokens=1025)
    assert result["status"] == "blocked"
    assert not server["calls"]


@pytest.mark.parametrize("mode,loaded", [("unloaded", False), ("missing_loaded", None)])
def test_get_only_never_claims_inference_readiness(server, mode, loaded):
    server["mode"] = mode
    result = check(LocalProvider(MODEL))
    assert result["status"] == "passed" and result["model_advertised"]
    assert result["check_kind"] == "advertisement_only"
    assert result["model_loaded"] is loaded and not result["inference_verified"]
    assert len(server["calls"]) == 1 and server["calls"][0][0] == "GET"


def test_muse_uses_known_sampling_and_default_low_reasoning(server):
    server["model"] = MUSE_MODEL_ID
    provider = LocalProvider(MUSE_MODEL_ID)
    with bind_local_provider(provider):
        assert provider.chat([{"role": "user", "content": "synthetic"}], max_tokens=128) == "FORGE_LOCAL_OK"
    body = server["calls"][-1][2]
    assert body["temperature"] == 1.0 and body["top_p"] == 0.95
    assert body["reasoning_effort"] == "low"
    with pytest.raises(LocalProviderError, match="requires"):
        LocalProvider(MUSE_MODEL_ID, reasoning_effort="none")

def test_key_accidentally_used_as_model_id_is_rejected_without_echo():
    for model, key in [(LOCAL_KEY, LOCAL_KEY), ("sk-unsloth-synthetic", None)]:
        with pytest.raises(LocalProviderError) as error:
            LocalProvider(model, bearer=key)
        assert model not in str(error.value)
