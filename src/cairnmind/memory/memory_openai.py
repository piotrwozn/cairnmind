"""The knowledge agent's model on a server that speaks the OpenAI-compatible API.

It covers LM Studio, vLLM, llama.cpp, an Ollama on another host (its /v1 endpoint) and most model
servers. Requests are Chat Completions and /embeddings; replies are translated into the shape of
Ollama's /api/chat, which the knowledge agent reads, so the agent itself does not change.

Only a profile validated by memory_models.normalize_memory_model reaches this class: the address is
HTTPS unless it is loopback, and a remote address needs the person's explicit consent.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import time
from pathlib import Path
from typing import Any

import httpx

from cairnmind.agents.ollama import Ollama, OllamaUnavailable, validate_embeddings
from cairnmind.config import Settings

FINISH_REASONS = {"stop": "stop", "length": "length", "tool_calls": "tool_calls", "function_call": "tool_calls",
                  "content_filter": "other"}


def server_tag(base_url: str) -> str:
    """Names a server inside a vector namespace without writing its address into the store."""
    return "openai_compatible:" + hashlib.sha256(base_url.encode()).hexdigest()[:16]


def request_messages(messages: list[dict]) -> list[dict]:
    """Ollama-shaped history (tool calls with object arguments, tool replies by name) to Chat Completions.

    Each tool reply is matched, in order, to the call of the assistant turn before it, as the agent appends them.
    """
    result, pending, counter = [], [], 0
    for message in messages:
        role = message.get("role")
        if role == "assistant" and message.get("tool_calls"):
            calls, pending = [], []
            for call in message["tool_calls"]:
                function = call.get("function", {}) if isinstance(call, dict) else {}
                arguments = function.get("arguments", {}) if isinstance(function, dict) else {}
                counter += 1
                identifier = call.get("id") if isinstance(call, dict) and isinstance(call.get("id"), str) else (
                    f"call_{counter}")
                calls.append({"id": identifier, "type": "function", "function": {
                    "name": function.get("name", "") if isinstance(function, dict) else "",
                    "arguments": arguments if isinstance(arguments, str) else json.dumps(arguments, ensure_ascii=False),
                }})
                pending.append(identifier)
            result.append({"role": "assistant", "content": message.get("content") or "", "tool_calls": calls})
        elif role == "tool":
            counter += 1
            result.append({"role": "tool", "tool_call_id": pending.pop(0) if pending else f"call_{counter}",
                           "content": message.get("content", "")})
        else:
            result.append({key: value for key, value in message.items() if key in {"role", "content"}})
    return result


def ollama_reply(data: dict) -> dict:
    """A Chat Completions reply in the shape of Ollama's /api/chat."""
    if not isinstance(data, dict):
        raise OllamaUnavailable("Model server returned no chat message", endpoint="/chat/completions",
                                error_code="invalid_response")
    choices = data.get("choices")
    choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else None
    message = choice.get("message") if choice else None
    if choice is None or not isinstance(message, dict):
        raise OllamaUnavailable("Model server returned no chat message", endpoint="/chat/completions",
                                error_code="invalid_response")
    content = message.get("content")
    if content is not None and not isinstance(content, str):
        raise OllamaUnavailable("Model server returned an invalid content field", endpoint="/chat/completions",
                                error_code="invalid_response")
    result_message: dict[str, Any] = {"role": "assistant", "content": content or ""}
    raw_calls = message.get("tool_calls")
    if raw_calls is not None and not isinstance(raw_calls, list):
        raise OllamaUnavailable("Model server returned invalid tool calls", endpoint="/chat/completions",
                                error_code="invalid_response")
    calls = []
    for call in raw_calls or []:
        function = call.get("function") if isinstance(call, dict) else None
        if not isinstance(function, dict):
            calls.append({})  # the agent reports a broken tool protocol; nothing is invented here
            continue
        arguments = function.get("arguments")
        if arguments is None:
            arguments = {}
        elif isinstance(arguments, str):
            # Kept as text on invalid JSON so the agent answers the call with an error.
            with contextlib.suppress(ValueError, RecursionError):
                arguments = json.loads(arguments) if arguments.strip() else {}
        elif not isinstance(arguments, dict):
            raise OllamaUnavailable("Model server returned invalid tool arguments", endpoint="/chat/completions",
                                    error_code="invalid_response")
        fn_name = function.get("name")
        if fn_name is not None and not isinstance(fn_name, str):
            raise OllamaUnavailable("Model server returned an invalid tool name", endpoint="/chat/completions",
                                    error_code="invalid_response")
        converted = {"function": {"name": fn_name or "", "arguments": arguments}}
        if isinstance(call.get("id"), str):
            converted = {"id": call["id"], **converted}
        calls.append(converted)
    if calls:
        result_message["tool_calls"] = calls
    reply: dict[str, Any] = {"message": result_message}
    reason = choice.get("finish_reason")
    if reason is not None and not isinstance(reason, str):
        raise OllamaUnavailable("Model server returned an invalid finish reason", endpoint="/chat/completions",
                                error_code="invalid_response")
    if isinstance(reason, str):
        reply["done_reason"] = FINISH_REASONS.get(reason, reason)
    raw_usage = data.get("usage")
    usage = raw_usage if isinstance(raw_usage, dict) else {}
    for source, target in (("prompt_tokens", "prompt_eval_count"), ("completion_tokens", "eval_count")):
        if type(usage.get(source)) is int:
            reply[target] = usage[source]
    return reply


class OpenAICompatible(Ollama):
    """One role (chat or embedding) of the knowledge agent on an OpenAI-compatible server."""

    ENDPOINTS = frozenset({"/chat/completions", "/embeddings", "/models"})
    UNKNOWN_ENDPOINT = "/unknown"

    def __init__(self, settings: Settings, role: str, profile: dict, client: httpx.AsyncClient | None = None, *,
                 credential=None):
        super().__init__(settings, client, base_url=profile["base_url"], credential=credential,
                         num_ctx=profile.get("context_window"))
        self.role = role
        self.label = "Model server" if self.label == "Ollama" else "Local model server"
        self.tag = server_tag(profile["base_url"])
        self.reasoning_effort = profile.get("reasoning_effort")
        # The service sets this to False until its start check has answered (memory_fingerprint, #212).
        self.fingerprint_checked = True
        # Where the stored answer lives: the installation's data directory (memory_models._client).
        self.fingerprint_dir = Path(settings.data_dir)

    async def _chat(self, messages: list[dict], tools: list[dict] | None = None, **kwargs: Any) -> dict:
        """One request; Ollama.chat around it handles a server that refuses structured output (#231)."""
        options = {"num_predict": self.settings.answer_tokens, "temperature": 0}
        options.update(kwargs.pop("options", {}))
        schema = kwargs.pop("format", None)
        read_timeout = kwargs.pop("read_timeout", None)
        if kwargs:
            raise ValueError("Unsupported option for an OpenAI-compatible model server")
        payload: dict[str, Any] = {"model": self.settings.chat_model, "messages": request_messages(messages),
                                   "stream": False, "temperature": options.get("temperature", 0),
                                   "max_tokens": options["num_predict"]}
        if self.reasoning_effort is not None:
            payload["reasoning_effort"] = self.reasoning_effort
        if tools:
            payload["tools"] = tools
        if schema is not None:
            payload["response_format"] = {"type": "json_schema",
                                          "json_schema": {"name": "cairnmind_response", "schema": schema}}
        reply = await self._request("POST", "/chat/completions", json=payload, read_timeout=read_timeout)
        try:
            return ollama_reply(reply)
        except (ValueError, TypeError):
            raise OllamaUnavailable("Model server returned an invalid response", endpoint="/chat/completions",
                                    error_code="invalid_response") from None

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        data = await self._request("POST", "/embeddings", json={
            "model": self.settings.embedding_model, "input": texts, "encoding_format": "float"})
        rows = data.get("data")
        if (not isinstance(rows, list) or len(rows) != len(texts)
                or not all(isinstance(row, dict) and type(row.get("index")) is int for row in rows)
                or sorted(row["index"] for row in rows) != list(range(len(texts)))):
            raise OllamaUnavailable("Embedding model returned an incorrect number of vectors")
        return validate_embeddings([row.get("embedding") for row in sorted(rows, key=lambda row: row["index"])],
                                   len(texts))

    async def models(self) -> dict:
        data = await self._request("GET", "/models")
        rows = data.get("data")
        if not isinstance(rows, list):
            raise OllamaUnavailable("Model server list is invalid", endpoint="/models", error_code="invalid_response")
        result = {"models": [{"name": row["id"], "model": row["id"]} for row in rows
                             if isinstance(row, dict) and isinstance(row.get("id"), str)]}
        self._model_cache = (time.monotonic(), result)
        return result

    async def listed_identity(self, name: str) -> str:
        """The server and the model name, when the server lists the model. Such servers report no digest."""
        cached = self._model_cache
        data = cached[1] if cached and time.monotonic() - cached[0] < 30 else await self.models()
        if any(model.get("name") == name for model in data["models"]):
            return f"{name}@{self.tag}"
        raise OllamaUnavailable(f"{self.label} does not list the configured {self.role} model",
                                endpoint="/models", error_code="model_not_found")

    async def model_identity(self, name: str) -> str:
        """The server and the model name; for the embedding role also the generation of its weights, which
        a fixed request detects (memory_fingerprint, #212). The dimension is part of every vector index."""
        base = await self.listed_identity(name)
        if self.role != "embedding":
            return base
        from cairnmind.memory.memory_fingerprint import identity
        return identity(self.fingerprint_dir, base, checked=self.fingerprint_checked)
