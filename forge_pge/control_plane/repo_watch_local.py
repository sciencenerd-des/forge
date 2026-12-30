"""Opt-in local commentary. Neither model text nor the key enters the receipt store."""

from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from .database import SessionLocal
from .repo_watch_store import WatchReceipt

BASE = "http://127.0.0.1:8888/v1/"
CHECKS = {"head": "Resolve HEAD commit", "tree": "Read pinned root tree"}
_LABEL_TO_ALIAS = {label: alias for alias, label in CHECKS.items()}
MUSE = "unsloth/Muse-Glimmer-1.5-30B-GGUF"


class LocalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    receipt_id: UUID | None = None  # omitted for connection discovery
    model: str | None = Field(default=None, min_length=1, max_length=200)
    effort: Literal["low", "medium", "high", "xhigh"] | None = None
    budget: int = Field(default=4096, strict=True, ge=256, le=131072)
    generation: int = Field(default=512, strict=True, ge=64, le=2048)


class LocalResult(BaseModel):
    status: Literal["ready", "complete", "blocked"] = "blocked"
    phase: Literal["connection", "receipt", "count", "generation", "validation"] = "connection"
    message: str = "Local service unavailable."
    model: str | None = None
    context: int | None = None
    reasoning: bool = False
    input_tokens: int | None = None
    completion_tokens: int | None = None
    finish: Literal["stop", "length", "tool_calls", "other"] | None = None
    elapsed_ms: int = 0


class Blocked(Exception):
    """Only fixed, safe UI messages."""


def number(value):
    return value if type(value) is int and 0 < value <= 16_777_216 else None


async def call(client, path, body=None):
    async with client.stream("POST" if body else "GET", path, json=body) as res:
        if path == "props" and res.status_code in (404, 405):
            # Some servers only report the active window during token counting.
            return {}
        if res.status_code in (401, 403):
            raise Blocked("Unsloth rejected the local key. Check Settings → API.")
        if res.status_code != 200 or res.headers.get("content-encoding", "identity") != "identity":
            raise Blocked(f"Local {path} unavailable (HTTP {res.status_code}).")
        raw = bytearray()
        async for chunk in res.aiter_raw():
            raw.extend(chunk)
            if len(raw) > 2_097_152:
                raise Blocked("Local response exceeded the size limit.")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError
        return data


async def resident(client, key):
    rows = (await call(client, "models"))["data"]
    ids = [
        r["id"]
        for r in rows
        if r.get("loaded") is True and r.get("type") not in ("embeddings", "embedding")
    ]
    if (
        len(ids) != 1
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/+@ -]{0,199}", ids[0])
        or key in ids[0]
    ):
        raise Blocked("Load exactly one local chat model in Unsloth, then reconnect.")
    return ids[0]


def receipt_facts(identifier):
    with SessionLocal() as db:
        row = db.get(WatchReceipt, str(identifier))
        if row is None:
            raise Blocked("Saved receipt unavailable.")
        data = row.public()
    checks = {}
    for check in data["checks"]:
        alias = _LABEL_TO_ALIAS.get(check.get("name"))
        code = check.get("exit_code")
        if alias is not None and type(code) is int and -255 <= code <= 255:
            checks[alias] = code
    if not checks or data["status"] not in ("passed", "failed", "blocked"):
        raise Blocked("No completed Git check to highlight.")
    return {"status": data["status"], "checks": checks}


async def explain(client, request, result, key):
    result.phase = "receipt"
    facts = await asyncio.to_thread(receipt_facts, request.receipt_id)
    if request.model != result.model:
        raise Blocked("Loaded model changed. Reconnect before explaining.")
    if request.effort and not result.reasoning:
        raise Blocked("This model has no verified reasoning control.")
    body = {
        "model": result.model,
        "stream": False,
        "enable_tools": False,
        "max_tokens": request.generation,
        "context_overflow": "error",
        "messages": [
            {
                "role": "system",
                "content": 'Choose one observed check. Reply only {"focus":"head"} or {"focus":"tree"}. Do not assess or change the verdict.',
            },
            {"role": "user", "content": json.dumps(facts)},
        ],
    }
    if result.reasoning:
        body.update(reasoning_effort=request.effort or "low", temperature=1.0, top_p=0.95)
    result.phase = "count"
    count = await call(
        client, "chat/count_tokens", {**body, "reserve_output_tokens": request.generation}
    )
    if count.get("model") != result.model or not number(count.get("input_tokens")):
        raise Blocked("Exact prompt count for this model unavailable. No generation sent.")
    result.input_tokens = count["input_tokens"]
    reported = number(count.get("context_length"))
    if reported and result.context and reported != result.context:
        result.context = None
        raise Blocked("Context reports disagree. Reconnect.")
    result.context = reported or result.context
    if not result.context:
        raise Blocked("Loaded context unavailable. No generation sent.")
    if (
        result.input_tokens + request.generation > min(request.budget, result.context)
        or count.get("fits_context") is False
    ):
        raise Blocked(
            "Prompt and generation exceed the budget or loaded context. Reduce generation or increase the Forge budget."
        )
    if await resident(client, key) != result.model:
        raise Blocked("Loaded model changed. Reconnect.")
    result.phase = "generation"
    data = await call(client, "chat/completions", body)
    result.phase = "validation"
    choices = data["choices"]
    if len(choices) != 1:
        raise ValueError
    choice = choices[0]
    finish = choice.get("finish_reason")
    result.finish = finish if finish in ("stop", "length", "tool_calls") else "other"
    usage = data.get("usage") or {}
    result.completion_tokens = number(usage.get("completion_tokens"))
    if "completion_tokens" in usage and not result.completion_tokens:
        raise Blocked("Invalid generation usage. Answer discarded.")
    msg = choice["message"]
    if (
        msg.get("tool_calls") not in (None, [])
        or msg.get("function_call") is not None
        or result.finish != "stop"
    ):
        raise Blocked("No complete, tool-free answer. Check the finish reason and generation cap.")
    if (result.completion_tokens or 0) > request.generation or (
        "prompt_tokens" in usage and number(usage["prompt_tokens"]) != result.input_tokens
    ):
        raise Blocked("Usage differs from the reserved tokens. Answer discarded.")
    if not isinstance(msg["content"], str) or len(msg["content"]) > 512:
        raise ValueError
    pairs = json.loads(msg["content"], object_pairs_hook=lambda p: p)
    for alias, code in facts["checks"].items():
        if pairs == [("focus", alias)]:
            result.message = f"{CHECKS[alias]} exited {code}."
            result.status = "complete"
            return
    raise Blocked("The answer did not select a recorded check.")


async def inspect_local(request: LocalRequest, key: str) -> LocalResult:
    import httpx

    start = time.monotonic()
    result = LocalResult()
    try:
        async with (
            asyncio.timeout(120),
            httpx.AsyncClient(
                base_url=BASE,
                trust_env=False,
                follow_redirects=False,
                timeout=120,
                headers={"Authorization": "Bearer " + key, "Accept-Encoding": "identity"},
            ) as client,
        ):
            result.model = await resident(client, key)
            result.reasoning = result.model == MUSE
            props = await call(client, "props")
            if props.get("model_path") == result.model:
                result.context = number(
                    (props.get("default_generation_settings") or {}).get("n_ctx")
                )
            if request.receipt_id is None:
                result.status = "ready"
                result.message = "Connected. Choose a saved receipt."
            else:
                await explain(client, request, result, key)
    except Blocked as exc:
        result.message = str(exc)
    except (TimeoutError, httpx.TimeoutException):
        result.message = "Local request timed out."
    except (
        httpx.HTTPError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        IndexError,
        RecursionError,
    ):
        result.message = "Invalid or unavailable local response. No explanation accepted."
    result.elapsed_ms = round((time.monotonic() - start) * 1000)
    return result
