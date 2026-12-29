"""Narrow LLM transport protocol, request/response types, and prompt budget guard."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, runtime_checkable

MAX_SDK_PROMPT_UNITS = 140_000


class TransportError(RuntimeError):
    """A safe-to-display transport failure; raw SDK/HTTP/credential details are omitted."""


class TransportRejectedError(TransportError):
    """The provider refused the call or was never reached: no reply was generated or billed.

    Only this failure may be retried without the user's say-so.
    """


class TransportTimeoutError(TimeoutError):
    """The transport call timed out; local stream/process cleanup has been attempted."""


class PromptBudgetError(ValueError):
    """Preflight rejection before any transport call when prompt exceeds UTF-16 budget."""


def check_prompt_budget(prompt: str) -> None:
    """Validate that ``prompt`` is non-empty and within ``MAX_SDK_PROMPT_UNITS`` UTF-16 code units."""
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt must be a non-empty string")
    units = len(prompt) + sum(ord(char) > 0xFFFF for char in prompt)
    if units > MAX_SDK_PROMPT_UNITS:
        raise PromptBudgetError(
            f"prompt exceeds {MAX_SDK_PROMPT_UNITS} UTF-16 code units; reduce the source/peer payload"
        )


@dataclass
class TransportRequest:
    """Backend-agnostic single-turn invocation parameters."""

    prompt: str
    model: str
    system_role: str = ""
    history: tuple[dict, ...] | list[dict] = ()
    thread_id: str | None = None
    cwd: Path | None = None
    timeout_seconds: float = 300.0
    on_thread: Callable[[str], None] | None = None
    request_id: str | None = None
    base_url: str | None = None


@dataclass
class TransportResponse:
    """Backend-agnostic single-turn response payload."""

    thread_id: str
    model: str
    text: str
    usage: dict = field(default_factory=dict)
    duration_ms: int = 0
    history: list[dict] = field(default_factory=list)


@runtime_checkable
class LLMTransport(Protocol):
    """Narrow async protocol implemented by API and Amp SDK transports."""

    async def invoke(self, request: TransportRequest) -> TransportResponse: ...
