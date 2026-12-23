"""Operator diagnostic using real Forge role adapters with synthetic input."""
from __future__ import annotations

import json
from typing import Any

from .local_provider import BASE_URL, LocalProvider, LocalProviderError, bind_local_provider


def _probe_roles(provider: LocalProvider, output_tokens: int) -> dict[str, str]:
    from forge_pge.engine import auditor, steward
    from forge_pge.forge_runtime.llm import (
        EVALUATOR_SCHEMA,
        EXECUTOR_SCHEMA,
        LLM,
        PLANNER_SCHEMA,
    )

    sentinel = "FORGE_LOCAL_OK"
    prompt = f"Reply exactly {sentinel}, with no other text."
    def executor_probe():
        answer = LLM("executor").generate_json(
            'Return JSON {"type":"heartbeat","progress_summary":"FORGE_LOCAL_OK"}. No tools.',
            EXECUTOR_SCHEMA, max_tokens=output_tokens)
        return answer.get("type") == "heartbeat" and answer.get("progress_summary") == sentinel

    probes = {
        "general": lambda: LLM("general")._create(
            [{"role": "user", "content": prompt}], max_tokens=output_tokens).choices[0].message.content.strip() == sentinel,
        "planner": lambda: LLM("planner").generate_json(
            'Return the JSON object {"new_tasks":[]}. This is a synthetic diagnostic only.',
            PLANNER_SCHEMA, max_tokens=output_tokens) == {"new_tasks": []},
        "executor": executor_probe,
        "evaluator": lambda: LLM("evaluator").generate_json(
            'Return JSON {"decision":"blocked","task_completed":false,"reason":"FORGE_LOCAL_OK","missing_items":[]}.',
            EVALUATOR_SCHEMA, max_tokens=output_tokens) == {"decision": "blocked", "task_completed": False, "reason": sentinel, "missing_items": []},
        "auditor": lambda: json.loads(auditor._post_chat(
            provider.model_id, 'Return JSON {"checklist":[],"tests":[]}. Diagnostic only.',
            schema=auditor.CONTRACT_SCHEMA, max_tokens=output_tokens)) == {"checklist": [], "tests": []},
        "steward": lambda: steward._chat(prompt, max_tokens=output_tokens).strip() == sentinel,
        "escalation": lambda: auditor.cloud_chat(
            [{"role": "user", "content": prompt}], max_tokens=output_tokens).strip() == sentinel,
    }
    results: dict[str, str] = {}
    for role, probe in probes.items():
        try:
            if probe():
                results[role] = "passed"
            else:
                results[role] = "unexpected_response"
                break
        except Exception:
            # Never print arbitrary model response content, provider body,
            # environment variables, or credential-bearing exceptions.
            results[role] = "failed"
            break
    for role in probes:
        results.setdefault(role, "not_attempted")
    return results


def check(provider: LocalProvider, *, probe_roles: bool = False, output_tokens: int = 256) -> dict[str, Any]:
    """Exact model advertisement, optional synthetic role adapter inference.

    No project read, PGE start, tool dispatch, or persistent credential write.
    """
    result: dict[str, Any] = {"endpoint": BASE_URL, "model_id": provider.model_id,
                              "model_advertised": False, "model_loaded": None,
                              "probe_roles": probe_roles, "check_kind": "role_probes" if probe_roles else "advertisement_only",
                              "inference_verified": False,
                              "probe_output_tokens": output_tokens if probe_roles else None, "roles": {}}
    try:
        if type(output_tokens) is not int or not 32 <= output_tokens <= 1024:
            raise LocalProviderError("Diagnostic output limit must be 32–1024 tokens per role")
        loaded = provider.verify_model()
        result["model_advertised"] = True
        result["model_loaded"] = loaded
        if probe_roles:
            if loaded is not True:
                raise LocalProviderError("Requested model is not explicitly reported loaded; no inference attempted")
            with bind_local_provider(provider):
                result["roles"] = _probe_roles(provider, output_tokens)
    except LocalProviderError as exc:
        result.update(status="blocked", reason=str(exc))
        return result
    except Exception:
        result.update(status="blocked", reason="Local diagnostic adapter failed; no fallback")
        return result
    result["inference_verified"] = bool(probe_roles and result["roles"] and
                                        all(value == "passed" for value in result["roles"].values()))
    result["status"] = "passed" if not probe_roles or result["inference_verified"] else "blocked"
    if not probe_roles:
        result["message"] = ("Advertisement checked; generation was not tested" if result["model_loaded"] is True
                             else "Advertisement checked, but model residency is not proven; no generation tested")
    return result


def print_check(provider: LocalProvider, *, probe_roles: bool = False, output_tokens: int = 256) -> int:
    result = check(provider, probe_roles=probe_roles, output_tokens=output_tokens)
    print(json.dumps(result, indent=2))
    return 0 if result["status"] == "passed" else 1
