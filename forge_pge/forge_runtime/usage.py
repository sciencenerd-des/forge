"""Durable token accounting for one detached PGE run."""

from __future__ import annotations

import os
from typing import Any


def _exact_int(value: Any) -> bool:
    return type(value) is int and value >= 0


def response_total_tokens(response: Any) -> int | None:
    """Extract provider-reported total tokens without estimating missing usage."""
    usage = response.get("usage") if isinstance(response, dict) else getattr(response, "usage", None)
    if usage is not None:
        is_mapping = isinstance(usage, dict)
        value = usage.get("total_tokens") if is_mapping else getattr(usage, "total_tokens", None)
        if _exact_int(value):
            return value
        pt = usage.get("prompt_tokens") if is_mapping else getattr(usage, "prompt_tokens", None)
        ct = usage.get("completion_tokens") if is_mapping else getattr(usage, "completion_tokens", None)
        if _exact_int(pt) and _exact_int(ct):
            return pt + ct
        if (pt is not None and not _exact_int(pt)) or (ct is not None and not _exact_int(ct)):
            return None
    # Ollama native fields (dict-only)
    if isinstance(response, dict):
        prompt = response.get("prompt_eval_count")
        completion = response.get("eval_count")
        if _exact_int(prompt) and _exact_int(completion):
            return prompt + completion
    return None


def record_response_usage(response: Any) -> int | None:
    """Persist exact provider usage in the current run manifest when available."""
    total = response_total_tokens(response)
    project_id = os.getenv("FORGE_PROJECT_ID")
    run_id = os.getenv("FORGE_RUN_ID")
    if total is None or not project_id or not run_id:
        return total
    from forge_pge.pge_launcher import increment_run_metric

    increment_run_metric(project_id, run_id, "token_cost", total)
    return total
