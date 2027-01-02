"""Standard HTTP LLM transport supporting Anthropic and OpenAI-compatible endpoints."""

from __future__ import annotations

import asyncio
import math
import os
import time
import uuid
from collections.abc import Iterable
from typing import Self
from urllib.parse import urlsplit

import httpx

from ..credentials import lookup_key
from ..providers import KNOWN_PROVIDERS, custom_provider
from .base import (
    TransportError,
    TransportRejectedError,
    TransportRequest,
    TransportResponse,
    TransportTimeoutError,
    check_prompt_budget,
)

_ANTHROPIC_VERSION = "2023-06-01"
_ANTHROPIC_DEFAULT_MAX_TOKENS = 16_000
_ANTHROPIC_MESSAGES_URL = "https://api.anthropic.com/v1/messages"
_OPENAI_COMPLETIONS_URL = "https://api.openai.com/v1/chat/completions"
_OPENROUTER_COMPLETIONS_URL = "https://openrouter.ai/api/v1/chat/completions"
_GOOGLE_COMPLETIONS_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
# provider prefix -> (default chat completions URL, API key env var)
_COMPATIBLE_PROVIDERS = {
    "groq": ("https://api.groq.com/openai/v1/chat/completions", "GROQ_API_KEY"),
    "deepseek": ("https://api.deepseek.com/chat/completions", "DEEPSEEK_API_KEY"),
    "mistral": ("https://api.mistral.ai/v1/chat/completions", "MISTRAL_API_KEY"),
    "together": ("https://api.together.ai/v1/chat/completions", "TOGETHER_API_KEY"),
    **{p.id: (p.chat_url, p.env_var) for p in KNOWN_PROVIDERS.values()},
}
_OLLAMA_DEFAULT_HOST = "http://localhost:11434"
# Statuses a provider answers before running the model, so nothing was generated or billed.
_REJECTED_STATUSES = frozenset({400, 401, 402, 403, 404, 413, 422, 429})
_STATUS_HINTS = {
    401: "check this provider's API key",
    402: "the provider account cannot pay for this call; add credit or choose another model",
    404: "check the model name",
    429: "rate limit or quota reached; wait or choose another model",
}
_RATE_LIMIT_RETRIES = 2
_MAX_RETRY_WAIT_SECONDS = 30.0
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _is_local_url(url: str) -> bool:
    try:
        host = urlsplit(url).hostname
    except ValueError:
        return False
    return host in _LOCAL_HOSTS


def _api_key(model: str, url: str, env_vars: tuple[str, ...]) -> str | None:
    """The key for ``model``; raises when the endpoint needs one and none is set.

    Environment variables come first; a key saved with ``ai-council ui`` Settings is the fallback.
    """
    key = lookup_key(env_vars)
    if key is None and not model.startswith("ollama/") and not _is_local_url(url):
        raise TransportRejectedError(
            "Missing API key: set " + " or ".join(env_vars) + " or save a key in ai-council ui Settings"
        )
    return key


def _retry_wait(response: httpx.Response, attempt: int) -> float | None:
    """Seconds to wait after a 429, or None when the provider asks for longer than is useful."""
    try:
        wait = float(response.headers.get("retry-after", ""))
    except ValueError:
        wait = 2.0 * 2**attempt
    return max(wait, 0.0) if wait <= _MAX_RETRY_WAIT_SECONDS else None


def _ollama_completions_url() -> str:
    host = os.environ.get("OLLAMA_HOST", "").strip()
    if not host:
        return f"{_OLLAMA_DEFAULT_HOST}/v1/chat/completions"
    if "://" not in host:
        host = f"http://{host}"
    host = host.rstrip("/")
    if host.endswith("/v1"):
        return f"{host}/chat/completions"
    return f"{host}/v1/chat/completions"


def _resolve_route(
    model: str,
    effective_base_url: str | None,
) -> tuple[str, str, str, tuple[str, ...]]:
    """Return ``(protocol, url, api_model, env_vars)`` for ``model`` and ``base_url``."""
    provider, sep, model_name = model.partition("/")
    if not sep:
        provider = ""
        model_name = model

    if provider == "anthropic":
        if effective_base_url:
            url = (
                effective_base_url
                if effective_base_url.endswith("/messages")
                else f"{effective_base_url}/messages"
            )
        else:
            url = _ANTHROPIC_MESSAGES_URL
        return ("anthropic", url, model_name, ("ANTHROPIC_API_KEY", "AI_COUNCIL_API_KEY"))

    custom = custom_provider(provider) if sep else None
    if custom is not None:
        # Added in ai-council ui Settings (providers.json). Only its own variable: the shared
        # AI_COUNCIL_API_KEY is never sent to a user-defined host.
        return (custom.api_style, custom.endpoint(effective_base_url), model_name, (custom.env_var,))

    if provider == "infron":
        url, key = _COMPATIBLE_PROVIDERS[provider]
        if effective_base_url and effective_base_url not in (url, url.removesuffix("/chat/completions")):
            raise TransportRejectedError("Use a custom provider for a different Infron endpoint")
        if "/" not in model_name or not all(model_name.split("/")):
            raise TransportRejectedError("Use infron/vendor/model with the complete model ID")
        return ("openai", url, model_name, (key,))

    if effective_base_url:
        url = (
            effective_base_url
            if effective_base_url.endswith("/chat/completions")
            else f"{effective_base_url}/chat/completions"
        )
        env_map = {
            "openai": ("OPENAI_API_KEY", "AI_COUNCIL_API_KEY"),
            "openrouter": ("OPENROUTER_API_KEY", "AI_COUNCIL_API_KEY"),
            "google": ("GEMINI_API_KEY", "GOOGLE_API_KEY", "AI_COUNCIL_API_KEY"),
            "google-vertex": ("GEMINI_API_KEY", "GOOGLE_API_KEY", "AI_COUNCIL_API_KEY"),
            "ollama": ("AI_COUNCIL_API_KEY",),
            **{name: (key, "AI_COUNCIL_API_KEY") for name, (_, key) in _COMPATIBLE_PROVIDERS.items()},
        }
        return ("openai", url, model_name, env_map.get(provider, ("OPENAI_API_KEY", "AI_COUNCIL_API_KEY")))

    if provider == "openai":
        return ("openai", _OPENAI_COMPLETIONS_URL, model_name, ("OPENAI_API_KEY", "AI_COUNCIL_API_KEY"))
    if provider == "openrouter":
        return ("openai", _OPENROUTER_COMPLETIONS_URL, model_name, ("OPENROUTER_API_KEY", "AI_COUNCIL_API_KEY"))
    if provider in {"google", "google-vertex"}:
        return (
            "openai",
            _GOOGLE_COMPLETIONS_URL,
            model_name,
            ("GEMINI_API_KEY", "GOOGLE_API_KEY", "AI_COUNCIL_API_KEY"),
        )
    if provider == "ollama":
        return ("openai", _ollama_completions_url(), model_name, ("AI_COUNCIL_API_KEY",))
    if provider in _COMPATIBLE_PROVIDERS:
        url, key = _COMPATIBLE_PROVIDERS[provider]
        return ("openai", url, model_name, (key, "AI_COUNCIL_API_KEY"))

    raise TransportError(
        f"Unsupported API provider: {provider or model!r}; configure base_url or use "
        "anthropic, openai, openrouter, google, groq, deepseek, mistral, together, xai, fireworks, cerebras, infron, "
        "perplexity, ollama, or a provider added in ai-council ui Settings"
    )


def _extract_anthropic_text(data: dict) -> tuple[str, dict]:
    if data.get("stop_reason") == "max_tokens":
        raise TransportError("The reply was cut off at the model's output limit")
    if data.get("stop_reason") == "tool_use":
        raise TransportError("Safety violation: tool use was emitted")
    content = data.get("content")
    if not isinstance(content, list):
        raise TransportError("Anthropic API response missing content list")
    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            raise TransportError("Anthropic API response contained malformed content block")
        block_type = block.get("type")
        if block_type in {"tool_use", "tool_result", "server_tool_use", "mcp_tool_use"} or (
            isinstance(block_type, str) and "tool" in block_type
        ):
            raise TransportError("Safety violation: tool use was emitted")
        if block_type == "text":
            text = block.get("text")
            if isinstance(text, str):
                parts.append(text)
    full_text = "".join(parts)
    if not full_text:
        raise TransportError("Anthropic API response contained no text output")
    usage = data.get("usage")
    return full_text, dict(usage) if isinstance(usage, dict) else {}


def _extract_openai_text(data: dict) -> tuple[str, dict]:
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        raise TransportError("API response contained no choices")
    choice = choices[0]
    if not isinstance(choice, dict):
        raise TransportError("API response contained malformed choice")
    if choice.get("finish_reason") == "length":
        raise TransportError("The reply was cut off at the model's output limit")
    if choice.get("finish_reason") in {"tool_calls", "function_call"}:
        raise TransportError("Safety violation: tool use was emitted")
    message = choice.get("message")
    if not isinstance(message, dict):
        raise TransportError("API response missing assistant message")
    if message.get("tool_calls") or message.get("function_call"):
        raise TransportError("Safety violation: tool use was emitted")
    content = message.get("content")
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if not isinstance(block, dict):
                raise TransportError("API response contained malformed content block")
            block_type = block.get("type")
            if block_type in {"tool_use", "tool_result", "tool_call"} or (
                isinstance(block_type, str) and "tool" in block_type
            ):
                raise TransportError("Safety violation: tool use was emitted")
            if block_type == "text" and isinstance(block.get("text"), str):
                parts.append(block["text"])
        text = "".join(parts)
    else:
        text = content
    if not isinstance(text, str) or not text:
        raise TransportError("API response contained no text output")
    usage = data.get("usage")
    return text, dict(usage) if isinstance(usage, dict) else {}


class ApiTransport:
    """Stateless, text-only HTTP transport for standard LLM provider APIs."""

    def __init__(
        self,
        base_url: str | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/") if base_url else None
        self._client = client

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close an injected ``httpx.AsyncClient`` if present."""
        if self._client is not None:
            await self._client.aclose()

    def check_credentials(self, models: Iterable[str], base_url: str | None = None) -> None:
        """Refuse before the first paid call when any model's API key is not set."""
        base = (base_url or self.base_url or "").rstrip("/") or None
        problems: dict[str, None] = {}
        for model in models:
            _, url, _, env_vars = _resolve_route(model, base)
            try:
                _api_key(model, url, env_vars)
            except TransportRejectedError as exc:
                problems[f"{exc} (for {model})"] = None
        if problems:
            raise TransportRejectedError("; ".join(problems))

    async def _post(self, url: str, payload: dict, headers: dict, timeout: float) -> httpx.Response:
        if self._client is not None:
            return await self._client.post(url, json=payload, headers=headers, timeout=timeout)
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            return await client.post(url, json=payload, headers=headers, timeout=timeout)

    async def invoke(self, request: TransportRequest) -> TransportResponse:
        """Execute a single text-only LLM turn over HTTPS/HTTP without tool definitions."""
        check_prompt_budget(request.prompt)
        if not isinstance(request.model, str) or not request.model or any(c.isspace() for c in request.model):
            raise ValueError("model must be an explicit model identifier")
        if "/" in request.model and not all(request.model.partition("/")[::2]):
            raise ValueError("model must be an explicit provider/model identifier")
        if not isinstance(request.timeout_seconds, (int, float)) or (
            not math.isfinite(request.timeout_seconds) or request.timeout_seconds <= 0
        ):
            raise ValueError("timeout_seconds must be finite and positive")
        if request.thread_id is not None and (
            not isinstance(request.thread_id, str) or not request.thread_id.strip()
        ):
            raise ValueError("thread_id must be a non-empty string when provided")

        raw_base = request.base_url if request.base_url is not None else self.base_url
        effective_base_url = raw_base.rstrip("/") if raw_base else None
        protocol, url, api_model, env_vars = _resolve_route(request.model, effective_base_url)

        api_key = _api_key(request.model, url, env_vars)

        thread_id = request.thread_id or f"T-{uuid.uuid4()}"
        if request.on_thread is not None:
            try:
                request.on_thread(thread_id)
            except Exception:  # noqa: BLE001
                raise TransportError("on_thread callback failed") from None

        headers: dict[str, str] = {"content-type": "application/json"}
        if protocol == "anthropic":
            if api_key:
                headers["x-api-key"] = api_key
            headers["anthropic-version"] = _ANTHROPIC_VERSION
            messages = [dict(turn) for turn in request.history]
            messages.append({"role": "user", "content": request.prompt})
            payload: dict = {
                "model": api_model,
                "max_tokens": _ANTHROPIC_DEFAULT_MAX_TOKENS,
                "messages": messages,
            }
            if request.system_role:
                payload["system"] = request.system_role
        else:
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
            messages = []
            if request.system_role:
                messages.append({"role": "system", "content": request.system_role})
            messages.extend(dict(turn) for turn in request.history)
            messages.append({"role": "user", "content": request.prompt})
            payload = {
                "model": api_model,
                "messages": messages,
            }

        started = time.perf_counter()
        try:
            # httpx applies its timeout to each read; this bounds the whole call.
            async with asyncio.timeout(request.timeout_seconds):
                for attempt in range(_RATE_LIMIT_RETRIES + 1):
                    response = await self._post(url, payload, headers, request.timeout_seconds)
                    if response.status_code != 429 or attempt == _RATE_LIMIT_RETRIES:
                        break
                    wait = _retry_wait(response, attempt)
                    if wait is None:
                        break
                    await asyncio.sleep(wait)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.UnsupportedProtocol, httpx.InvalidURL):
            raise TransportRejectedError("Could not connect to the API; nothing was sent") from None
        except (httpx.TimeoutException, TimeoutError):
            raise TransportTimeoutError("API call timed out; no retry was attempted") from None
        except httpx.HTTPError:
            raise TransportError("API request failed; network diagnostics suppressed") from None

        if not (200 <= response.status_code < 300):
            rejected = response.status_code in _REJECTED_STATUSES
            hint = _STATUS_HINTS.get(response.status_code)
            raise (TransportRejectedError if rejected else TransportError)(
                f"API request for {request.model} failed with HTTP status {response.status_code}"
                + (f" ({hint})" if hint else "")
            )

        try:
            data = response.json()
        except ValueError:
            raise TransportError("API response returned invalid JSON") from None
        if not isinstance(data, dict):
            raise TransportError("API response must be a JSON object")

        if protocol == "anthropic":
            text, usage = _extract_anthropic_text(data)
        else:
            text, usage = _extract_openai_text(data)

        updated_history = [dict(turn) for turn in request.history]
        updated_history.append({"role": "user", "content": request.prompt})
        updated_history.append({"role": "assistant", "content": text})
        duration_ms = round((time.perf_counter() - started) * 1000)

        return TransportResponse(
            thread_id=thread_id,
            model=request.model,
            text=text,
            usage=usage,
            duration_ms=duration_ms,
            history=updated_history,
        )
