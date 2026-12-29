"""Pluggable LLM transport interfaces, implementations, and factory."""

from __future__ import annotations

from ..config import ConfigurationError
from .amp import AmpTransport
from .api import ApiTransport
from .base import (
    MAX_SDK_PROMPT_UNITS,
    LLMTransport,
    PromptBudgetError,
    TransportError,
    TransportRejectedError,
    TransportRequest,
    TransportResponse,
    TransportTimeoutError,
    check_prompt_budget,
)


def build_transport(configuration: dict, origin: str = "") -> LLMTransport:
    """Instantiate the configured transport (``api`` by default, or optional ``amp``)."""
    mode = configuration.get("transport", "api")
    if mode == "api":
        return ApiTransport(base_url=configuration.get("base_url"))
    if mode == "amp":
        return AmpTransport(origin=origin)
    raise ConfigurationError("transport must be api or amp.")


__all__ = [
    "MAX_SDK_PROMPT_UNITS",
    "AmpTransport",
    "ApiTransport",
    "LLMTransport",
    "PromptBudgetError",
    "TransportError",
    "TransportRejectedError",
    "TransportRequest",
    "TransportResponse",
    "TransportTimeoutError",
    "build_transport",
    "check_prompt_budget",
]
