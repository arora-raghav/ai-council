"""Per-seat routing: each call goes to the API transport or to a sign-in backend by model prefix.

``amp/<provider>/<model>`` runs that seat in the user's Amp workspace through the existing,
fail-closed ``AmpTransport``; every other model goes to ``ApiTransport`` unchanged.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace

from ..config import ConfigurationError, backend_of
from ..workspace import current_origin
from .amp import AmpCallError, AmpTransport, _load_sdk, find_cli
from .api import ApiTransport
from .base import TransportRejectedError, TransportRequest, TransportResponse


def check_amp_ready(origin: str) -> None:
    """Refuse before any call when an ``amp/`` seat cannot run: no SDK, no CLI or no workspace."""
    try:
        _load_sdk()
    except ConfigurationError as exc:
        raise TransportRejectedError(str(exc)) from None
    try:
        find_cli()
    except AmpCallError:
        raise TransportRejectedError(
            "Amp seats need the Amp CLI on PATH; install it and sign in with: amp login"
        ) from None
    if not origin:
        raise TransportRejectedError(
            "Amp seats need an Amp workspace: run ai-council setup --origin <url> first"
        )


class RouterTransport:
    """Sends ``amp/`` seats to Amp and every other seat to the provider API."""

    def __init__(self, base_url: str | None = None, origin: str = "", api: ApiTransport | None = None) -> None:
        self.api = api if api is not None else ApiTransport(base_url=base_url)
        self.origin = origin or current_origin()
        self._amp: AmpTransport | None = None

    def _amp_transport(self) -> AmpTransport:
        if self._amp is None:
            self._amp = AmpTransport(origin=self.origin)
        return self._amp

    def check_credentials(self, models: Iterable[str], base_url: str | None = None) -> None:
        """Refuse before the first paid call when any seat's key or sign-in backend is missing."""
        models = list(models)
        api_models = [model for model in models if backend_of(model) == "api"]
        if api_models:
            self.api.check_credentials(api_models, base_url)
        if any(backend_of(model) == "amp" for model in models):
            check_amp_ready(self.origin)

    async def invoke(self, request: TransportRequest) -> TransportResponse:
        backend = backend_of(request.model) if isinstance(request.model, str) else "api"
        if backend == "api":
            return await self.api.invoke(request)
        prefix = backend + "/"
        response = await self._amp_transport().invoke(replace(request, model=request.model[len(prefix):]))
        # The ledger and usage report keep the seat's backend; an unprefixed model would be
        # priced as if it had been paid through the provider API.
        return replace(response, model=prefix + response.model)

    async def aclose(self) -> None:
        await self.api.aclose()
