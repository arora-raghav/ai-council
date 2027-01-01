"""Pluggable LLM transport interfaces, implementations, and factory."""

from __future__ import annotations

from ..config import ConfigurationError, backend_of, configuration_models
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
from .router import RouterTransport


def build_transport(configuration: dict, origin: str = "") -> LLMTransport:
    """Instantiate the configured transport (``api`` by default, or optional ``amp``).

    With ``api``, seats whose model carries a sign-in prefix (``amp/...``) are routed to
    that backend; a council with no such seat gets the plain API transport.
    """
    mode = configuration.get("transport", "api")
    if mode == "api":
        if any(backend_of(model) != "api" for model in configuration_models(configuration)):
            return RouterTransport(base_url=configuration.get("base_url"), origin=origin)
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
    "RouterTransport",
    "TransportError",
    "TransportRejectedError",
    "TransportRequest",
    "TransportResponse",
    "TransportTimeoutError",
    "build_transport",
    "check_prompt_budget",
]
