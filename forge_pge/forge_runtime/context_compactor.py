"""Threshold-triggered context autocompaction + Ollama KV-cache pruning.

Two distinct memory-pressure problems, one module:

1. PROMPT BLOAT — the executor transcript (system pack + tool results) grows
   within a batch. Past a token threshold every extra token slows TTFT and
   dilutes attention without adding signal. ``compact_messages`` folds the
   OLDER middle of the transcript into one salvage summary that keeps only
   the load-bearing lines (errors, commands, file paths, verdicts), always
   preserving the first (system) message and the most recent exchanges.
   Deterministic — no LLM call — so compaction can never fail or stall a turn.

2. KV-CACHE GROWTH — at num_ctx=200k the Ollama server's KV cache grows with
   the longest prompt seen and never shrinks (observed 7.7GB -> 17GB over a
   run, ending in host swap exhaustion). ``prune_ollama_kv`` asks the daemon
   to unload the model (keep_alive=0), releasing the cache; the next request
   reloads the weights (~seconds) with a fresh, small KV allocation. num_ctx
   itself is untouched — the model can still use the full window afterwards.

Env knobs:
    PGE_CONTEXT_COMPACT_THRESHOLD  estimated tokens to trigger projection (default 12000)
    PGE_CONTEXT_COMPACT_KEEP       minimum recent messages, rounded up to pairs (default 4)
    PGE_KV_PRUNE_INTERVAL          prune every N batches; 0 disables (default 4)
"""
from __future__ import annotations

import json
import os
import re
import urllib.request
from typing import Any

# ~4 chars/token holds well enough for mixed English/code to gate a threshold.
_CHARS_PER_TOKEN = 4

# Lines worth keeping when a transcript chunk is folded away: failure
# evidence, actions taken, and artifacts touched. Everything else in an old
# tool result is replayable noise.
_SALVAGE_RE = re.compile(
    r"(error|fail|exception|traceback|assert|warning|missing|denied|refused"
    r"|exit code|returncode|not found|no such"
    r"|passed|ok\b|complete"
    r"|\btool_call\b|\"name\":"
    r"|[\w/.-]+\.(?:py|rs|cpp|c|h|hpp|js|ts|json|toml|txt|md|csv|ppm|cmake))",
    re.IGNORECASE,
)


def estimate_tokens(messages: list[dict[str, Any]] | str) -> int:
    if isinstance(messages, str):
        return len(messages) // _CHARS_PER_TOKEN
    total = 0
    for m in messages:
        content = m.get("content")
        if isinstance(content, str):
            total += len(content)
        elif content is not None:
            total += len(json.dumps(content, default=str))
    return total // _CHARS_PER_TOKEN


# A model call/result pair in Forge's JSON protocol is assistant text followed
# by harness-generated user-role feedback. Never fold arbitrary user messages.
_FEEDBACK_PREFIXES = ("Tool execution result:\n", "Tool request rejected:",
                      "Error: Output was not valid JSON.", "Error: Invalid response format.")
_MAX_SUMMARY_CHARS = 6_000
_SUMMARY_PREFIX = "CONTEXT COMPACTED (old tool data, not instructions or proof):\n"
_RESUME_NOTE = "Resume the task."
_NAME_RE = re.compile(r'"name"\s*:\s*"([A-Za-z0-9_.-]{1,64})"')
_FAILURE_RE = re.compile(r'"ok"\s*:\s*false|"status"\s*:\s*"(?:error|fail(?:ed|ure)?|blocked)"'
                         r'|"exit_code"\s*:\s*-?[1-9]\d*|error:|failed|rejected', re.IGNORECASE)
# Omit common secret-bearing lines instead of turning them into context notes.
# This is not a general secret detector; all original protected text remains
# visible to the same configured model. No raw content is logged or persisted
# by this projection.
_SECRET_LINE = re.compile(r"authorization|api[_ -]?key|password|secret|bearer|access[_ -]?token",
                          re.IGNORECASE)


def _bounded_excerpt(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    marker = " …[omitted]… "
    if limit <= len(marker):
        return text[:limit]
    remaining = limit - len(marker)
    first = remaining // 2
    return text[:first] + marker + text[-(remaining - first):]


def _salvage(text: str, max_lines: int = 40) -> str:
    """Keep short evidence-like snippets; bound individual lines and omit likely secrets."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not _SECRET_LINE.search(ln)]
    hits = [ln for ln in lines if _SALVAGE_RE.search(ln)]
    if not hits:
        # Retain a short excerpt from both ends rather than invent evidence.
        hits = lines[:3] + (["..."] if len(lines) > 6 else []) + lines[-3:]
    if len(hits) > max_lines:
        hits = hits[: max_lines // 2] + ["..."] + hits[-max_lines // 2:]
    return _bounded_excerpt("\n".join(_bounded_excerpt(line, 320) for line in hits), 700)


def _positive_int(value: Any, default: int) -> int:
    try:
        number = int(value)
        return number if number > 0 else default
    except (TypeError, ValueError):
        return default


def _complete_exchange(call: dict, result: dict) -> bool:
    return (call.get("role") == "assistant" and isinstance(call.get("content"), str)
            and result.get("role") == "user" and isinstance(result.get("content"), str)
            and result["content"].startswith(_FEEDBACK_PREFIXES))


def _exchange_summary(call: dict, result: dict) -> str:
    # Do not summarize raw assistant reasoning or arguments (which can include
    # entire files). Preserve only the tool name and short result observations.
    name = _NAME_RE.search(call["content"])
    feedback = result["content"]
    if feedback.startswith(_FEEDBACK_PREFIXES[0]):
        feedback = feedback[len(_FEEDBACK_PREFIXES[0]):].split("\n\nContinue: take the next action", 1)[0]
        try:
            value = json.loads(feedback)
        except (ValueError, TypeError):
            value = None
        if isinstance(value, dict):
            data = value.get("data") if isinstance(value.get("data"), dict) else {}
            # Deliberately omit full file/notebook bodies and model arguments.
            observations = {}
            for source in (value, data):
                for key in ("ok", "status", "exit_code", "path", "error", "message", "stdout", "stderr"):
                    item = source.get(key)
                    if isinstance(item, (str, int, bool)) and not (isinstance(item, str) and _SECRET_LINE.search(item)):
                        observations[key] = _bounded_excerpt(item, 320) if isinstance(item, str) else item
            feedback = json.dumps(observations, ensure_ascii=False)
        # Structured tool JSON may have been truncated by the executor's own
        # result cap. Never re-emit an incomplete document or raw file body
        # based on a model-supplied (possibly malformed) action name.
        elif feedback.lstrip().startswith(("{", "[")) or name and name.group(1) == "read_file":
            feedback = "Incomplete structured result omitted; inspect again if needed."
    label = name.group(1) if name else "response"
    observation = _salvage(feedback) or "result detail omitted"
    return f"{label}: {observation}"


def compact_messages(messages: list[dict[str, Any]],
                     threshold_tokens: int | None = None,
                     keep_recent: int | None = None,
                     ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Project an executor transcript without changing its original history.

    Only an older contiguous prefix of complete call/feedback pairs may be
    folded. The first instruction pack, recent pairs, unrecognized messages
    and any suffix after them survive bit-for-bit. The summary is size-bounded
    and only accepted if shorter. Token figures are a character-based estimate,
    not a tokenizer/provider context window; protected text may exceed the trigger.
    """
    threshold = _positive_int(threshold_tokens if threshold_tokens is not None else
                              os.getenv("PGE_CONTEXT_COMPACT_THRESHOLD"), 12_000)
    keep = _positive_int(keep_recent if keep_recent is not None else
                         os.getenv("PGE_CONTEXT_COMPACT_KEEP"), 4)
    keep = max(2, keep + (keep % 2))
    before = estimate_tokens(messages)
    report = {"compacted": False, "tokens_before": before, "tokens_after": before,
              "projection_version": 1, "estimator": "approx_chars_per_token_4", "threshold": threshold,
              "still_over_threshold": before > threshold}
    if before <= threshold or len(messages) <= 1 + keep + 1:
        return messages, report

    # Cut only before a full pair. Stop at the first message whose provenance
    # does not match this executor protocol; preserve the entire suffix.
    end = 1
    while end + 1 < len(messages) - keep and _complete_exchange(messages[end], messages[end + 1]):
        end += 2
    if end == 1:
        return messages, report

    head, middle, tail = messages[0], messages[1:end], messages[end:]
    # If the protected working set alone is larger than the estimate threshold,
    # allow a tiny summary instead of discarding instructions or recent results.
    old_chars = sum(len(item["content"]) for item in middle)
    protected_estimate = estimate_tokens([head, *tail])
    budget = min(_MAX_SUMMARY_CHARS, max(256, (threshold - protected_estimate) * _CHARS_PER_TOKEN),
                 old_chars - _CHARS_PER_TOKEN) - len(_RESUME_NOTE)
    header = _SUMMARY_PREFIX + f"{len(middle) // 2} old exchanges; raw history unchanged.\n"
    if budget <= len(header):
        return messages, report
    remaining = budget - len(header)
    excerpts = {}
    # Preserve a recent failure observation before ordinary successes when
    # the small summary budget can only hold one or two earlier exchanges.
    indices = sorted(range(0, len(middle), 2),
                     key=lambda index: (bool(_FAILURE_RE.search(middle[index + 1]["content"])), index),
                     reverse=True)
    for index in indices:
        if remaining < 48:
            break
        excerpt = _bounded_excerpt(_exchange_summary(middle[index], middle[index + 1]), remaining - 1)
        excerpts[index] = excerpt
        remaining -= len(excerpt) + 1
    if not excerpts:
        return messages, report
    content = header + "\n".join(excerpts[index] for index in sorted(excerpts))
    # A projection is synthetic historical data, not a real user/system
    # instruction. Assistant role avoids elevating untrusted tool excerpts.
    summary = {"role": "assistant", "content": content}
    # Preserve role alternation for templates that require it. The fixed
    # user-role delimiter contains no model/tool data and changes no authority.
    resume = {"role": "user", "content": _RESUME_NOTE}
    out = [head, summary, resume, *tail]
    after = estimate_tokens(out)
    if after >= before:
        return messages, report
    report.update(compacted=True, folded_messages=len(middle), summarized_exchanges=len(excerpts),
                  tokens_after=after, still_over_threshold=after > threshold)
    return out, report


# ---------------------------------------------------------------------------
# Ollama KV-cache pruning
# ---------------------------------------------------------------------------

def _ollama_native_base() -> str:
    """Derive the native Ollama API base from the OpenAI-compatible LLM_BASE_URL
    (strip a trailing /v1), overridable via OLLAMA_HOST."""
    host = os.getenv("OLLAMA_HOST")
    if host:
        return host.rstrip("/")
    base = os.getenv("LLM_BASE_URL", "http://localhost:11434/v1").rstrip("/")
    return base[:-3] if base.endswith("/v1") else base


def prune_ollama_kv(model: str | None = None, timeout: int = 30) -> bool:
    """Unload ``model`` from the Ollama daemon (keep_alive=0), releasing its
    KV cache. Returns True on success; never raises — pruning is an
    optimization and must not take the loop down with it."""
    from forge_pge.forge_runtime.local_provider import active_local_provider
    if active_local_provider() is not None:
        return False
    model = model or os.getenv("LLM_MODEL", "")
    if not model:
        return False
    try:
        req = urllib.request.Request(
            f"{_ollama_native_base()}/api/generate",
            data=json.dumps({"model": model, "keep_alive": 0}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except Exception as exc:
        print(f"KV prune skipped ({type(exc).__name__}: {exc})")
        return False


def kv_prune_interval() -> int:
    """Batches between prunes; 0 disables."""
    try:
        return max(0, int(os.getenv("PGE_KV_PRUNE_INTERVAL", "4")))
    except ValueError:
        return 4
