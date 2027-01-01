"""Explicit, process-scoped Unsloth transport; never consult legacy profiles.

This is a model transport boundary, not a general-purpose network sandbox.
The local diagnostic does not execute project code or launch PGE.
"""
from __future__ import annotations

import http.client
import json
import threading
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from typing import Any

HOST = "127.0.0.1"
PORT = 8888
BASE_URL = f"http://{HOST}:{PORT}/v1"
MAX_BYTES = 2 * 1024 * 1024
MUSE_MODEL_ID = "unsloth/Muse-Glimmer-1.5-30B-GGUF"


class LocalProviderError(RuntimeError):
    """The exact explicitly selected local provider could not be used."""


class LocalProviderHTTPError(LocalProviderError):
    def __init__(self, status: int):
        self.status = status
        super().__init__(f"Local provider returned HTTP {status}; no fallback")


class LocalProviderTimeout(LocalProviderError):
    """The loopback server did not respond within the request timeout."""

    def __init__(self, message="Local provider request timed out", *, stage=None):
        super().__init__(message)
        self.stage = stage


@dataclass(frozen=True)
class LocalProvider:
    model_id: str
    bearer: str | None = field(default=None, repr=False)
    timeout: float = 120
    reasoning_effort: str | None = None

    def __post_init__(self):
        if (not isinstance(self.model_id, str) or not self.model_id.strip()
                or self.model_id != self.model_id.strip() or len(self.model_id) > 512
                or any(ord(c) < 32 or ord(c) == 127 for c in self.model_id)
                or self.model_id.casefold() == "auto"):
            raise LocalProviderError("Supply one exact advertised model ID, not auto")
        if self.bearer is not None and (
            not isinstance(self.bearer, str) or not self.bearer or len(self.bearer) > 4096
            or any(not 33 <= ord(c) <= 126 for c in self.bearer)
        ):
            raise LocalProviderError("Invalid local credential")
        if (self.bearer and self.bearer in self.model_id) or self.model_id.casefold().startswith("sk-unsloth-"):
            raise LocalProviderError("Model ID must not contain a local credential")
        if not 1 <= self.timeout <= 300:
            raise LocalProviderError("Local provider timeout must be between 1 and 300 seconds")
        if self.reasoning_effort not in {None, "none", "low", "medium", "high", "xhigh"}:
            raise LocalProviderError("Invalid explicit reasoning effort")
        if self.is_muse and self.reasoning_effort == "none":
            raise LocalProviderError("Muse Glimmer 1.5 requires low, medium, high or xhigh reasoning")

    @property
    def is_muse(self) -> bool:
        # Exact known model family including its advertised quant aliases.
        return self.model_id == MUSE_MODEL_ID or self.model_id.startswith(MUSE_MODEL_ID + ":")

    def _guard(self, conn: http.client.HTTPConnection):
        return nullcontext()

    def _routes(self):
        return {("GET", "/v1/models"), ("POST", "/v1/chat/completions"), ("POST", "/v1/chat/count_tokens")}

    def _connection(self):
        # Literal loopback, with no DNS, proxy, redirect handler or SDK fallback.
        return http.client.HTTPConnection(HOST, PORT, timeout=self.timeout)

    def _request(self, method: str, path: str, body: dict | None = None) -> dict:
        if (method, path) not in self._routes():
            raise LocalProviderError("Unexpected local provider route")
        try:
            encoded = json.dumps(body, ensure_ascii=True, allow_nan=False).encode("utf-8") if body is not None else None
        except (TypeError, ValueError):
            raise LocalProviderError("Invalid local model request") from None
        if encoded is not None and len(encoded) > MAX_BYTES:
            raise LocalProviderError("Local model request exceeds byte limit")
        headers = {"Accept": "application/json", "Connection": "close"}
        if encoded is not None:
            headers["Content-Type"] = "application/json"
        if self.bearer is not None:
            headers["Authorization"] = "Bearer " + self.bearer
        conn = self._connection()
        stage = "send"
        try:
            with self._guard(conn):
                conn.request(method, path, body=encoded, headers=headers)
                stage = "headers"
                with conn.getresponse() as response:
                    if response.status != 200:
                        # Never log the response body, Location header or bearer.
                        raise LocalProviderHTTPError(response.status)
                    stage = "body"
                    raw = response.read(MAX_BYTES + 1)
                    if len(raw) > MAX_BYTES:
                        raise LocalProviderError("Local provider response exceeds byte limit")
                    data = json.loads(raw)
                    if not isinstance(data, dict):
                        raise LocalProviderError("Invalid local response object")
                    return data
        except (TimeoutError, LocalProviderTimeout):
            # Socket timeouts and watchdog shutdowns cross the same boundary.
            raise LocalProviderTimeout(stage=stage) from None
        except (OSError, http.client.HTTPException, UnicodeError, ValueError):
            raise LocalProviderError("Local provider request failed or returned invalid JSON; no fallback") from None
        finally:
            conn.close()

    def verify_model(self, *, require_loaded: bool = False) -> bool | None:
        data = self._request("GET", "/v1/models")
        listed = data.get("data")
        matches = [item for item in listed if isinstance(item, dict) and item.get("id") == self.model_id] if isinstance(listed, list) else []
        if len(matches) != 1:
            raise LocalProviderError("Requested model ID is missing or ambiguous in local advertisement")
        if matches[0].get("type") in ("embedding", "embeddings"):
            raise LocalProviderError("Requested model is advertised as embeddings, not chat")
        loaded = matches[0].get("loaded")
        loaded = loaded if type(loaded) is bool else None
        if require_loaded and loaded is not True:
            raise LocalProviderError("Requested model is not explicitly reported loaded; refusing model switch")
        return loaded

    def _chat_body(self, messages: list[dict[str, Any]], *, max_tokens: int, schema: dict | None = None) -> dict:
        """Construct the exact body used for generation and any prior count."""
        if type(max_tokens) is not int or not 1 <= max_tokens <= 8192:
            raise LocalProviderError("Local output token limit must be between 1 and 8192")
        body: dict[str, Any] = {
            "model": self.model_id, "messages": messages, "stream": False,
            "max_tokens": max_tokens,
            "enable_tools": False, "context_overflow": "error",
        }
        if schema is not None:
            body["response_format"] = schema
        if self.is_muse:
            # Official Muse Glimmer 1.5 recommended sampling, consistent
            # with the previously verified Repo Watch local path. Leave top_k
            # to the server checkpoint default rather than invent a setting.
            body.update(temperature=1.0, top_p=0.95,
                        reasoning_effort=self.reasoning_effort or "low")
        elif self.reasoning_effort is not None:
            # Other models keep their own sampling defaults.
            body["reasoning_effort"] = self.reasoning_effort
        return body

    def chat(self, messages: list[dict[str, Any]], *, max_tokens: int, schema: dict | None = None) -> str:
        body = self._chat_body(messages, max_tokens=max_tokens, schema=schema)
        # Studio may list downloaded but unloaded models. Recheck residency
        # before every prompt; a missing flag never authorizes a load.
        self.verify_model(require_loaded=True)
        return self._complete(body)

    def _complete(self, body: dict) -> str:
        return self._content(self._request("POST", "/v1/chat/completions", body))

    def _content(self, data: dict) -> str:
        if data.get("model") != self.model_id:
            raise LocalProviderError("Local response did not identify the exact selected model")
        choices = data.get("choices")
        if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
            raise LocalProviderError("Local response must contain one choice")
        choice = choices[0]
        if choice.get("finish_reason") != "stop":
            raise LocalProviderError("Local completion did not stop normally")
        message = choice.get("message")
        if not isinstance(message, dict) or message.get("tool_calls") not in (None, []) or message.get("function_call") is not None:
            raise LocalProviderError("Local response attempted tool/function calls")
        content = message.get("content")
        if not isinstance(content, str):
            raise LocalProviderError("Local response is missing text content")
        return content


_BINDING_PENDING = object()
_binding: LocalProvider | object | None = None
_lock = threading.Lock()


def active_local_provider() -> LocalProvider | None:
    binding = _binding
    return binding if isinstance(binding, LocalProvider) else None


@contextmanager
def bind_local_provider(provider: LocalProvider):
    """Single process-wide binding (also visible to graph worker threads).

    No env-triggered activation; only trusted operator code can bind. Reject
    overlapping contexts instead of letting one task replace another's model.
    Callers must not start background work that outlives the binding.
    """
    global _binding
    with _lock:
        if _binding is not None:
            raise LocalProviderError("A local provider is already bound")
        _binding = _BINDING_PENDING
    try:
        provider.verify_model(require_loaded=True)
    except BaseException:
        with _lock:
            _binding = None
        raise
    with _lock:
        _binding = provider
    try:
        yield provider
    finally:
        with _lock:
            _binding = None


def strict_chat(messages: list[dict], *, max_tokens: int, schema: dict | None = None,
                model_id: str | None = None) -> str:
    provider = active_local_provider()
    if provider is None:
        raise LocalProviderError("No explicit local provider is bound")
    if model_id is not None and model_id != provider.model_id:
        raise LocalProviderError("Conflicting model ID; explicit local binding cannot be overridden")
    return provider.chat(messages, max_tokens=max_tokens, schema=schema)
