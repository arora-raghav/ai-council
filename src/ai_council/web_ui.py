"""Thin, local-only stdlib web UI over AI Council's CLI pipeline and ``state.json``.

Zero runtime dependencies beyond the Python standard library and existing
``ai_council`` modules. The page, stylesheet, script and font are package data in
``ai_council/web`` and are served from this process only (no CDN, no build step).
Binds strictly to loopback (``127.0.0.1`` / ``localhost`` / ``::1``), checks the
``Host`` header and a per-process CSRF token, never exposes remote tools or
repository editing, and derives all persisted run state from ``state.json`` and
``manifest.json``.

API keys can be saved from Settings (see :mod:`ai_council.credentials`). They are
accepted only by CSRF-checked POST requests and are never returned, logged or
rendered: responses report only whether a key is set, where from, and when it was saved.
"""

from __future__ import annotations

import asyncio
import html
import json
import os
import re
import secrets
import threading
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any, Self
from urllib.parse import parse_qs, unquote, urlparse

import httpx

from . import providers as providers_mod
from .backends import backends_payload
from .config import (
    _HELPERS,
    DEFAULT_GENERAL_MODELS,
    ConfigurationError,
    apply_model_overrides,
    backend_of,
    resolve_configuration,
    uses_amp,
    validate_configuration,
)
from .credentials import (
    SAVABLE_ENV_VARS,
    CredentialError,
    credentials_path,
    key_source,
    lookup_key,
    remove_key,
    save_key,
    saved_key_metadata,
    validate_key,
)
from .history import compare_runs, list_runs
from .ledger import _local_file, save_json, uncertain_operations
from .orchestrator import run_council
from .presets import _no_links, _path_exists_no_follow, apply_preset, list_presets
from .prompts import ROUNDS
from .report_json import build_json_report, build_sarif_report, write_json_report
from .report_md import _clean, write_report
from .roles import compose_council_roles, list_roles
from .source_pack import SourcePackError, _absolute_path, build_context_pack
from .transports import (
    LLMTransport,
    PromptBudgetError,
    TransportError,
    TransportTimeoutError,
    build_transport,
)
from .transports.api import _is_local_url, _resolve_route
from .usage import aggregate_usage
from .workspace import current_origin, get_runs_dir

_MAX_BODY_BYTES = 256 * 1024
_RUN_FOLDER_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}\Z", re.ASCII)
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

_UI_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "font-src 'self'; "
    "img-src 'self'; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)

# Files served from the ``ai_council/web`` package folder: URL path -> (file, content type).
_STATIC_FILES = {
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/fonts/schibsted-grotesk.woff2": ("fonts/schibsted-grotesk.woff2", "font/woff2"),
}
_CSRF_PLACEHOLDER = "__CSRF_TOKEN__"


def _web_asset(name: str) -> bytes:
    """Bytes of a file in the packaged ``ai_council/web`` folder."""
    return resources.files("ai_council").joinpath("web", *name.split("/")).read_bytes()


# Council seats in display order, with the CLI's role names (``--model <id>=provider/model``).
# "all" is the CLI's ``all=`` override: it fills every seat left blank.
_SEATS = (
    ("all", "All seats", "Default for every seat left blank"),
    ("analyst", "Analyst", "Compares the credible options"),
    ("critic", "Critic", "Challenges assumptions and claims"),
    ("practical", "Practical", "Checks effort, steps and validation"),
    ("coordinator", "Coordinator", "Synthesizes the final answer"),
    ("advocate", "Devil's Advocate", "Argues against the draft answer"),
    ("explainer", "Explainer", "Rewrites the answer in plain language"),
    ("intake", "Intake", "Asks clarifying questions first"),
)
_SEAT_LABELS = {seat_id: label for seat_id, label, _ in _SEATS}

# The six-model, five-vendor council from the README's live demo.
_DEMO_COUNCIL = {
    "analyst": "groq/qwen/qwen3.8-27b",
    "critic": "groq/openai/gpt-oss-120b",
    "practical": "openrouter/nvidia/nemotron-3.5-super-vl:free",
    "coordinator": "deepseek/deepseek-chat",
    "advocate": "google/gemini-3.5-flash-lite",
    "explainer": "openrouter/nvidia/nemotron-3.5-lightning:free",
}

# Providers the API transport routes, with an example model ID (README "Model Backends").
# The first variable ``_resolve_route`` lists for the example model is the one a saved key is stored under.
_PROVIDERS = (
    ("openai", "OpenAI", "openai/gpt-5"),
    ("anthropic", "Anthropic", "anthropic/claude-sonnet-4-6"),
    ("google", "Google Gemini", "google/gemini-2.5-pro"),
    ("openrouter", "OpenRouter", "openrouter/anthropic/claude-sonnet-4-6"),
    ("groq", "Groq", "groq/llama-3.3-70b-versatile"),
    ("deepseek", "DeepSeek", "deepseek/deepseek-chat"),
    ("mistral", "Mistral", "mistral/mistral-large-latest"),
    ("together", "Together AI", "together/meta-llama/Llama-3.3-70B-Instruct-Turbo"),
    ("ollama", "Local Ollama", "ollama/qwen2.5-coder:32b"),
)


def _provider_rows() -> list[dict[str, Any]]:
    """Providers shown in Settings: the built-in list, known providers the user added (or has a key for),
    then custom endpoints. Each row has ``id``, ``label``, ``example_model`` and ``kind``."""
    rows: list[dict[str, Any]] = [
        {"id": pid, "label": label, "example_model": example, "kind": "builtin"} for pid, label, example in _PROVIDERS
    ]
    enabled = set(providers_mod.enabled_known())
    saved = saved_key_metadata()
    custom_by_id = providers_mod.custom_providers()
    for known in providers_mod.KNOWN_PROVIDERS.values():
        if known.id in custom_by_id:
            continue
        if known.id in enabled or _env_is_set(known.env_var) or known.env_var in saved:
            rows.append({"id": known.id, "label": known.label, "example_model": known.example_model, "kind": "known"})
    for custom in custom_by_id.values():
        rows.append(
            {
                "id": custom.slug,
                "label": custom.label,
                "example_model": custom.example_model or f"{custom.slug}/<model>",
                "kind": "custom",
                "custom": custom.public(),
            }
        )
    return rows


def _provider_row(provider_id: Any) -> dict[str, Any]:
    if isinstance(provider_id, str):
        for row in _provider_rows():
            if row["id"] == provider_id:
                return row
        if provider_id in providers_mod.KNOWN_PROVIDERS:
            known = providers_mod.KNOWN_PROVIDERS[provider_id]
            return {"id": known.id, "label": known.label, "example_model": known.example_model, "kind": "known"}
    raise CredentialError("Unknown provider.")


def _model_suggestions() -> list[str]:
    models = [
        *DEFAULT_GENERAL_MODELS.values(),
        *(model for model, _ in _HELPERS.values()),
        *_DEMO_COUNCIL.values(),
        "anthropic/claude-opus-4-6",
        "deepseek/deepseek-reasoner",
        *(row["example_model"] for row in _provider_rows() if "<" not in row["example_model"]),
    ]
    return sorted(dict.fromkeys(models))


def _env_is_set(name: str) -> bool:
    return bool(os.environ.get(name, "").strip())


def _key_status(model: str, *, base_url: str | None = None, transport: str | None = None) -> dict[str, Any]:
    """Whether ``model`` has an API key, from the environment or saved: variable names only, never values."""
    if transport == "amp":
        return {"status": "amp", "env_vars": []}
    try:
        _, url, _, env_vars = _resolve_route(model, base_url)
    except TransportError:
        return {"status": "unsupported", "env_vars": []}
    source = key_source(env_vars)
    set_by = source[0] if source else None
    if set_by is not None:
        status = "set"
    elif model.startswith("ollama/") or _is_local_url(url):
        status = "not_needed"
    else:
        status = "missing"
    return {"status": status, "env_vars": list(env_vars), "set_by": set_by}


def _route_model(row: dict[str, Any]) -> str:
    return row["example_model"] if "<" not in row["example_model"] else f"{row['id']}/model"


def provider_key_status() -> list[dict[str, Any]]:
    """Each API provider and whether its key is set; reports variable names only."""
    result = []
    for row in _provider_rows():
        result.append(
            {
                "id": row["id"],
                "label": row["label"],
                "example_model": row["example_model"],
                "kind": row["kind"],
                **_key_status(_route_model(row)),
            }
        )
    return result


def _provider_env_vars(provider_id: str) -> tuple[str, ...]:
    return _resolve_route(_route_model(_provider_row(provider_id)), None)[3]


def _savable_env_var(provider_id: Any) -> str:
    """The variable a key for ``provider_id`` is saved under (its own variable, never the shared fallback)."""
    if not isinstance(provider_id, str):
        raise CredentialError("provider must be a provider ID.")
    env_var = _provider_env_vars(provider_id)[0]
    if env_var not in SAVABLE_ENV_VARS and env_var not in providers_mod.custom_env_vars():
        raise CredentialError("This provider does not need a key.")
    return env_var


def credentials_payload() -> dict[str, Any]:
    """Per provider: where its key comes from and whether one is saved. Never key values."""
    saved = saved_key_metadata()
    custom_vars = providers_mod.custom_env_vars()
    providers = []
    shown: set[str] = set()
    for row in _provider_rows():
        provider_id = row["id"]
        shown.add(provider_id)
        env_vars = _provider_env_vars(provider_id)
        own = env_vars[0] if env_vars and (env_vars[0] in SAVABLE_ENV_VARS or env_vars[0] in custom_vars) else None
        in_env = next((name for name in env_vars if _env_is_set(name)), None)
        entry = saved.get(own) if own else None
        item = {
            "id": provider_id,
            "label": row["label"],
            "kind": row["kind"],
            "example_model": row["example_model"],
            "env_var": own,
            "env_vars": list(env_vars),
            "savable": own is not None,
            "in_environment": in_env,
            "saved": entry is not None,
            "saved_at": entry.get("saved_at") if entry else None,
            "testable": _key_check(provider_id) is not None,
        }
        if row["kind"] == "custom":
            item["custom"] = row["custom"]
        providers.append(item)
    available = [
        {"id": k.id, "label": k.label, "env_var": k.env_var, "example_model": k.example_model}
        for k in providers_mod.KNOWN_PROVIDERS.values()
        if k.id not in shown
    ]
    return {
        "path": str(credentials_path()),
        "providers_path": str(providers_mod.providers_path()),
        "providers": providers,
        "available": available,
    }


# Free, read-only endpoints that confirm a key is accepted without running a model (no tokens are used).
_KEY_CHECKS: dict[str, tuple[str, str]] = {
    "openai": ("https://api.openai.com/v1/models", "bearer"),
    "anthropic": ("https://api.anthropic.com/v1/models", "anthropic"),
    "google": ("https://generativelanguage.googleapis.com/v1beta/openai/models", "bearer"),
    "openrouter": ("https://openrouter.ai/api/v1/key", "bearer"),
    "groq": ("https://api.groq.com/openai/v1/models", "bearer"),
    "deepseek": ("https://api.deepseek.com/models", "bearer"),
    "mistral": ("https://api.mistral.ai/v1/models", "bearer"),
    "together": ("https://api.together.ai/v1/models", "bearer"),
    **{k.id: (k.models_url, "bearer") for k in providers_mod.KNOWN_PROVIDERS.values() if k.models_url},
}


def _key_check(provider_id: str) -> tuple[str, str] | None:
    if provider_id in _KEY_CHECKS:
        return _KEY_CHECKS[provider_id]
    custom = providers_mod.custom_provider(provider_id)
    if custom is not None:
        if custom.models_url() == "https://llm.onerouter.pro/v1/models":
            return None
        return custom.models_url(), ("anthropic" if custom.api_style == "anthropic" else "bearer")
    return None


def check_provider_key(
    provider_id: Any,
    *,
    client_factory: Callable[[], httpx.Client] | None = None,
) -> dict[str, Any]:
    """Ask the provider whether its key is accepted, using a model-list endpoint that costs nothing.

    Returns ``{"provider", "ok", "message"}``. Neither the key nor the provider's response body is returned.
    """
    check = _key_check(provider_id) if isinstance(provider_id, str) else None
    if check is None:
        raise CredentialError("This provider has no free key check.")
    url, scheme = check
    key = lookup_key(_provider_env_vars(provider_id))
    if not key and not _is_local_url(url):
        return {"provider": provider_id, "ok": False, "message": "No key is set for this provider."}
    headers: dict[str, str] = {}
    if key:
        headers = {"anthropic-version": "2023-06-01", "x-api-key": key} if scheme == "anthropic" else {
            "authorization": f"Bearer {key}"
        }
    factory = client_factory or (lambda: httpx.Client(timeout=10.0, follow_redirects=False))
    try:
        with factory() as client:
            response = client.get(url, headers=headers)
    except httpx.TimeoutException:
        return {"provider": provider_id, "ok": False, "message": "The provider did not answer within 10 seconds."}
    except httpx.HTTPError:
        return {"provider": provider_id, "ok": False, "message": "Could not reach the provider. Check the connection."}
    code = response.status_code
    if 200 <= code < 300:
        return {"provider": provider_id, "ok": True, "message": "Key accepted."}
    if code in (401, 403):
        message = "The provider rejected this key."
    elif code == 429:
        message = "The provider is rate limiting this key; it may still be valid."
    else:
        message = f"The provider answered with HTTP {code}."
    return {"provider": provider_id, "ok": False, "message": message}


def _validate_loopback_host(host: str) -> str:
    cleaned = host.strip()
    if cleaned not in _LOOPBACK_HOSTS:
        raise ConfigurationError(
            "Local web UI only binds to loopback addresses (127.0.0.1, localhost, or ::1)."
        )
    return cleaned


def _validate_run_id(run_id: str) -> str:
    cleaned = unquote(run_id).strip()
    if (
        not cleaned
        or ".." in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or not _RUN_FOLDER_PATTERN.fullmatch(cleaned)
    ):
        raise ConfigurationError("Invalid run identifier.")
    return cleaned


def _resolve_run_dir(runs_root: Path, run_id: str) -> Path:
    safe_id = _validate_run_id(run_id)
    root = _absolute_path(runs_root)
    _no_links(root, "Runs root")
    candidate = root / safe_id
    _no_links(candidate, "Run directory")
    info = _path_exists_no_follow(candidate)
    if info is None:
        raise FileNotFoundError(f"Run not found: {safe_id}")
    return candidate


def _accept_intake_assumptions(questions: list[dict], assessment: dict) -> list[dict]:
    del assessment
    return [{"source": "assumed"} for _ in questions]


def _default_root() -> Path:
    home = Path.home()
    return home if home.is_dir() else Path.cwd()


def _safe_error_message(exc: BaseException) -> str:
    if isinstance(
        exc,
        (
            CredentialError,
            ConfigurationError,
            SourcePackError,
            TransportError,
            TransportTimeoutError,
            PromptBudgetError,
            FileNotFoundError,
            ValueError,
        ),
    ):
        return _clean(str(exc)) or type(exc).__name__
    return f"{type(exc).__name__}: Inspect run state and local diagnostics."


class _JobTracker:
    """In-memory tracker for active background run threads (never replaces ``state.json``)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, dict[str, Any]] = {}

    def start(self, run_id: str, stage: str) -> None:
        with self._lock:
            self._jobs[run_id] = {
                "active": True,
                "stage": stage,
                "started_monotonic": time.monotonic(),
                "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "error": None,
            }

    def update(self, run_id: str, stage: str) -> None:
        with self._lock:
            job = self._jobs.get(run_id)
            if job is not None:
                job["stage"] = stage

    def finish(self, run_id: str, *, stage: str, error: str | None = None) -> None:
        with self._lock:
            job = self._jobs.get(run_id)
            if job is not None:
                job["active"] = False
                job["stage"] = stage
                job["error"] = error
                job["elapsed_ms"] = int((time.monotonic() - job["started_monotonic"]) * 1000)

    def snapshot(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(run_id)
            if job is None:
                return None
            elapsed = (
                int((time.monotonic() - job["started_monotonic"]) * 1000)
                if job["active"]
                else job.get("elapsed_ms", 0)
            )
            return {
                "active": job["active"],
                "stage": job["stage"],
                "started_at": job["started_at"],
                "elapsed_ms": elapsed,
                "error": job["error"],
            }

    def wait_all(self, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                if not any(job["active"] for job in self._jobs.values()):
                    return
            time.sleep(0.02)


class CouncilWebApp:
    """Application controller for the local web UI, reusable in tests and HTTP server."""

    def __init__(
        self,
        *,
        runs_root: Path | None = None,
        home: Path | None = None,
        transport_factory: Callable[[dict, str], LLMTransport] | None = None,
    ) -> None:
        self.home = _absolute_path(home) if home is not None else None
        self.runs_root = (
            _absolute_path(runs_root)
            if runs_root is not None
            else get_runs_dir()
        )
        self.runs_root.mkdir(parents=True, exist_ok=True)
        self.transport_factory = transport_factory or build_transport
        self.csrf_token = secrets.token_urlsafe(24)
        self.jobs = _JobTracker()
        self.http_client_factory: Callable[[], httpx.Client] | None = None

    def metadata(self) -> dict[str, Any]:
        return {
            "runs_root": str(self.runs_root),
            "csrf_token": self.csrf_token,
            "presets": list_presets(home=self.home),
            "roles": list_roles(home=self.home),
            "reasoning_levels": ["auto", "low", "medium", "high"],
            "reasoning_rounds": dict(ROUNDS),
            "transports": ["api", "amp"],
            "seats": [
                {
                    "id": seat_id,
                    "label": label,
                    "description": description,
                    "default_model": (
                        DEFAULT_GENERAL_MODELS.get(seat_id)
                        or (_HELPERS[seat_id][0] if seat_id in _HELPERS else None)
                    ),
                }
                for seat_id, label, description in _SEATS
            ],
            "demo_council": dict(_DEMO_COUNCIL),
            "model_suggestions": _model_suggestions(),
        }

    def providers_payload(self) -> dict[str, Any]:
        return {"providers": provider_key_status()}

    def credentials_payload(self) -> dict[str, Any]:
        return credentials_payload()

    def backends_payload(self, *, refresh: bool = False) -> dict[str, Any]:
        """Sign-in backends: installed, signed in and the commands to fix each. Never tokens."""
        return backends_payload(refresh=refresh)

    def save_credential(self, body: dict[str, Any]) -> dict[str, Any]:
        """Save a key sent from Settings. The response describes the stored state, never the key."""
        env_var = _savable_env_var(body.get("provider"))
        save_key(env_var, body.get("key") if isinstance(body.get("key"), str) else "")
        return credentials_payload()

    def remove_credential(self, body: dict[str, Any]) -> dict[str, Any]:
        remove_key(_savable_env_var(body.get("provider")))
        return credentials_payload()

    def check_credential(self, body: dict[str, Any]) -> dict[str, Any]:
        return check_provider_key(body.get("provider"), client_factory=self.http_client_factory)

    def add_provider(self, body: dict[str, Any]) -> dict[str, Any]:
        """Add a known provider or a custom endpoint, optionally with its key. Never echoes the key."""
        raw_key = body.get("key")
        key = validate_key(raw_key) if isinstance(raw_key, str) and raw_key.strip() else None
        if raw_key is not None and not isinstance(raw_key, str):
            raise CredentialError("The key must be text.")
        kind = body.get("kind")
        if kind == "known":
            known = providers_mod.enable_known(body.get("id"))
            env_var, provider_id = known.env_var, known.id
        elif kind == "custom":
            custom = providers_mod.add_custom(
                slug=body.get("slug"),
                label=body.get("label"),
                base_url=body.get("base_url"),
                api_style=body.get("api_style"),
                example_model=body.get("example_model"),
            )
            env_var, provider_id = custom.env_var, custom.slug
        else:
            raise CredentialError("kind must be known or custom.")
        if key is not None:
            save_key(env_var, key)
        return {"added": provider_id, **credentials_payload()}

    def update_provider(self, body: dict[str, Any]) -> dict[str, Any]:
        """Edit a custom provider's name, base URL, API style or example model."""
        slug = body.get("slug")
        current = providers_mod.custom_provider(slug) if isinstance(slug, str) else None
        if current is None:
            raise CredentialError("Unknown provider.")
        providers_mod.add_custom(
            slug=slug,
            label=body.get("label", current.label),
            base_url=body.get("base_url", current.base_url),
            api_style=body.get("api_style", current.api_style),
            example_model=body.get("example_model", current.example_model),
            replace=True,
        )
        return credentials_payload()

    def remove_provider(self, body: dict[str, Any]) -> dict[str, Any]:
        """Remove a custom provider or hide a known one, deleting its saved key too."""
        provider_id = body.get("provider")
        if isinstance(provider_id, str) and providers_mod.custom_provider(provider_id) is not None:
            remove_key(providers_mod.custom_env_var(provider_id))
            providers_mod.remove_custom(provider_id)
        elif isinstance(provider_id, str) and provider_id in providers_mod.KNOWN_PROVIDERS:
            remove_key(providers_mod.KNOWN_PROVIDERS[provider_id].env_var)
            providers_mod.disable_known(provider_id)
        else:
            raise CredentialError("Only added providers can be removed.")
        return credentials_payload()

    def preview_configuration(self, body: dict[str, Any]) -> dict[str, Any]:
        """Resolve a new-run form exactly as ``create_run`` would, without creating anything."""
        if not isinstance(body, dict):
            raise ConfigurationError("Request body must be a JSON object.")
        draft = dict(body)
        prompt = draft.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            draft["prompt"] = "Preview"
        config = self._build_configuration(draft)
        base_url = config.get("base_url")
        transport = config.get("transport")
        seats: list[dict[str, Any]] = []
        specialists = [role for role in config["models"] if role != "coordinator"]
        for role in [*specialists, "coordinator"]:
            seats.append({"id": role, "label": _SEAT_LABELS.get(role, role.replace("_", " ").title()),
                          "model": config["models"][role]})
        for helper in ("advocate", "explainer", "intake"):
            if helper in config:
                seats.append({"id": helper, "label": _SEAT_LABELS[helper], "model": config[helper]["model"]})
        backends: dict[str, dict[str, Any]] = {}
        if transport != "amp" and any(backend_of(seat["model"]) != "api" for seat in seats):
            backends = {item["id"]: item for item in self.backends_payload()["backends"]}
        for seat in seats:
            backend = backend_of(seat["model"]) if transport != "amp" else "api"
            if backend == "api":
                seat["key"] = _key_status(seat["model"], base_url=base_url, transport=transport)
                continue
            info = backends[backend]
            seat["key"] = {
                "status": "backend_ready" if info["ready"] else "backend_missing",
                "backend": backend,
                "label": info["label"],
                "problem": info["problem"],
                "env_vars": [],
            }
        return {
            "seats": seats,
            "reasoning": config.get("reasoning"),
            "transport": transport or "api",
            "missing_keys": sorted({
                name
                for seat in seats
                if seat["key"]["status"] == "missing"
                for name in seat["key"]["env_vars"][:1]
            }),
        }

    def list_runs_payload(
        self,
        *,
        status: str | None = None,
        query: str | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        result = list_runs(
            self.runs_root,
            status=status,
            query=query,
            model=model,
            include_usage=True,
        )
        for item in result["runs"]:
            job = self.jobs.snapshot(item["folder"])
            if job is not None:
                item["live"] = job
        return result

    def _build_configuration(self, body: dict[str, Any]) -> dict[str, Any]:
        prompt = body.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ConfigurationError("prompt must be a nonempty string.")

        raw_context = body.get("context_files", [])
        if isinstance(raw_context, str):
            context_files = [line.strip() for line in raw_context.splitlines() if line.strip()]
        elif isinstance(raw_context, list):
            context_files = [str(item).strip() for item in raw_context if str(item).strip()]
        else:
            raise ConfigurationError("context_files must be a list of relative paths.")

        reasoning = body.get("reasoning")
        if reasoning == "":
            reasoning = None
        transport = body.get("transport") or None
        base_url = body.get("base_url") or None
        skip_intake = bool(body.get("skip_intake", False))
        intake_flag = not skip_intake

        raw_models = body.get("models")
        model_overrides: list[str] | None = None
        if isinstance(raw_models, dict):
            model_overrides = [
                f"{role}={model}"
                for role, model in raw_models.items()
                if isinstance(role, str) and isinstance(model, str) and model.strip()
            ]
        elif isinstance(raw_models, list):
            model_overrides = [str(item) for item in raw_models if str(item).strip()]

        preset_name = body.get("preset")
        specialist_roles = body.get("specialist_roles")

        if preset_name:
            applied = apply_preset(
                str(preset_name),
                prompt=prompt,
                home=self.home,
                model_overrides=None if specialist_roles is not None else model_overrides,
                context_files=context_files,
                intake=intake_flag,
                reasoning=reasoning,
                transport=transport,
                base_url=base_url,
                run_defaults=True,
            )
            config = applied["configuration"]
        else:
            config = resolve_configuration(
                prompt=prompt,
                model_overrides=None if specialist_roles is not None else model_overrides,
                context_files=context_files,
                intake=intake_flag,
                reasoning=reasoning or "auto",
                transport=transport,
                base_url=base_url,
                run_defaults=True,
            )

        if specialist_roles is not None:
            if not isinstance(specialist_roles, list) or len(specialist_roles) != 3:
                raise ConfigurationError("specialist_roles must select exactly 3 specialist role IDs.")
            composed = compose_council_roles(
                [str(item) for item in specialist_roles],
                home=self.home,
                coordinator_model=config["models"].get("coordinator"),
            )
            config["models"] = composed["models"]
            config["roles"] = composed["roles"]
            config = validate_configuration(config)
            if model_overrides:
                config = apply_model_overrides(config, model_overrides)

        return config

    def _spawn_background_run(
        self,
        run_id: str,
        run_dir: Path,
        manifest: dict[str, Any],
        configuration: dict[str, Any],
        *,
        max_iterations: int,
        call_timeout: float,
        total_timeout: float,
        resume: bool = False,
        follow_up: str | None = None,
    ) -> None:
        self.jobs.start(run_id, "follow_up" if follow_up else ("resuming" if resume else "running"))

        def _worker() -> None:
            try:
                origin = manifest.get("amp_url", "")
                transport = self.transport_factory(configuration, origin)
                state = asyncio.run(
                    run_council(
                        run_dir,
                        manifest,
                        transport=transport,
                        ask=_accept_intake_assumptions,
                        choose_level=None,
                        follow_up=follow_up,
                        max_iterations=max_iterations,
                        call_timeout=call_timeout,
                        total_timeout=total_timeout,
                        resume=resume,
                    )
                )
                self.jobs.update(run_id, "writing_reports")
                amp_url = origin if configuration.get("transport") == "amp" else ""
                write_report(run_dir, state, amp_url=amp_url)
                write_json_report(run_dir, state, manifest=manifest)
                self.jobs.finish(run_id, stage=str(state.get("status", "complete")))
            except BaseException as exc:  # noqa: BLE001
                self.jobs.finish(run_id, stage="error", error=_safe_error_message(exc))

        thread = threading.Thread(target=_worker, name=f"ai-council-{run_id}", daemon=True)
        thread.start()

    def create_run(self, body: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise ConfigurationError("Request body must be a JSON object.")

        config = self._build_configuration(body)
        repo_raw = body.get("repo")
        repo_path: Path | None = None
        if isinstance(repo_raw, str) and repo_raw.strip():
            repo_path = _absolute_path(Path(repo_raw.strip()))
            if not repo_path.is_dir():
                raise ConfigurationError("Selected repository directory does not exist.")
        if config["context_files"] and repo_path is None:
            raise ConfigurationError("repo is required when context_files are selected.")

        origin = ""
        if uses_amp(config):
            origin = current_origin()
            if not origin:
                raise ConfigurationError(
                    "Select an Amp workspace first (ai-council setup --origin <url>)."
                )

        max_iterations = body.get("max_iterations")
        if max_iterations is None:
            max_iterations = 3 if "reasoning" in config else 2
        if isinstance(max_iterations, bool) or not isinstance(max_iterations, int) or not 1 <= max_iterations <= 3:
            raise ConfigurationError("max_iterations must be 1, 2, or 3.")
        level = config.get("reasoning")
        if level in ROUNDS and ROUNDS[level] > max_iterations:
            raise ConfigurationError(
                f"Reasoning level {level} needs {ROUNDS[level]} rounds, exceeding max_iterations={max_iterations}."
            )

        stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        run_id = f"run-{stamp}-{uuid.uuid4().hex[:6]}"
        run_dir = _resolve_run_dir_for_create(self.runs_root, run_id)

        roles = tuple(role for role in config["models"] if role != "coordinator")
        manifest = build_context_pack(
            repo_path if repo_path is not None else _default_root(),
            run_dir,
            config["context_files"],
            roles,
        )
        if origin:
            manifest["amp_url"] = origin
        manifest["council_config"] = config
        save_json(run_dir / "manifest.json", manifest)

        prepare_only = bool(body.get("prepare_only", False))
        if not prepare_only:
            self._spawn_background_run(
                run_id,
                run_dir,
                manifest,
                config,
                max_iterations=max_iterations,
                call_timeout=float(body.get("call_timeout", 300.0)),
                total_timeout=float(body.get("total_timeout", 1200.0)),
                resume=False,
            )

        return {
            "run_id": run_id,
            "run_dir": str(run_dir),
            "prepared_only": prepare_only,
            "status": "prepared" if prepare_only else "running",
        }

    def get_run(self, run_id: str) -> dict[str, Any]:
        run_dir = _resolve_run_dir(self.runs_root, run_id)
        job = self.jobs.snapshot(run_dir.name)
        state_path = run_dir / "state.json"
        manifest_path = run_dir / "manifest.json"
        manifest = (
            json.loads(_local_file(run_dir, "manifest.json", ".json").read_text(encoding="utf-8"))
            if manifest_path.is_file()
            else None
        )
        if not state_path.is_file():
            if job is not None or manifest is not None:
                return {
                    "run_id": run_dir.name,
                    "status": "running" if (job and job["active"]) else "prepared",
                    "live": job,
                    "manifest_present": manifest is not None,
                    "report": None,
                }
            raise FileNotFoundError(f"state.json not found for {run_dir.name}")

        raw_state = json.loads(_local_file(run_dir, "state.json", ".json").read_text(encoding="utf-8"))
        if not isinstance(raw_state, dict):
            raise TypeError("Saved state.json must be a JSON object.")
        report = build_json_report(raw_state, run_dir=run_dir, manifest=manifest)
        operations = raw_state.get("operations") if isinstance(raw_state.get("operations"), dict) else {}
        return {
            "run_id": run_dir.name,
            "status": report["status"],
            "live": job,
            "operations": operations,
            "report": report,
            "has_report_md": (run_dir / "report.md").is_file(),
            "has_report_json": (run_dir / "report.json").is_file(),
        }

    def get_report_markdown(self, run_id: str) -> str:
        run_dir = _resolve_run_dir(self.runs_root, run_id)
        md_path = run_dir / "report.md"
        if md_path.is_file():
            return _local_file(run_dir, "report.md", ".md").read_text(encoding="utf-8")
        state = json.loads(_local_file(run_dir, "state.json", ".json").read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            raise TypeError("Saved state.json must be a JSON object.")
        rendered = write_report(run_dir, state)
        return rendered.read_text(encoding="utf-8")

    def get_report_json(self, run_id: str) -> dict[str, Any]:
        run_dir = _resolve_run_dir(self.runs_root, run_id)
        state = json.loads(_local_file(run_dir, "state.json", ".json").read_text(encoding="utf-8"))
        manifest = (
            json.loads(_local_file(run_dir, "manifest.json", ".json").read_text(encoding="utf-8"))
            if (run_dir / "manifest.json").is_file()
            else None
        )
        return build_json_report(state, run_dir=run_dir, manifest=manifest)

    def get_report_sarif(self, run_id: str) -> dict[str, Any]:
        run_dir = _resolve_run_dir(self.runs_root, run_id)
        state = json.loads(_local_file(run_dir, "state.json", ".json").read_text(encoding="utf-8"))
        manifest = (
            json.loads(_local_file(run_dir, "manifest.json", ".json").read_text(encoding="utf-8"))
            if (run_dir / "manifest.json").is_file()
            else None
        )
        return build_sarif_report(state, run_dir=run_dir, manifest=manifest)

    def resume_run(self, run_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        run_dir = _resolve_run_dir(self.runs_root, run_id)
        job = self.jobs.snapshot(run_dir.name)
        if job is not None and job["active"]:
            raise ConfigurationError("Run is already active.")

        manifest = json.loads(_local_file(run_dir, "manifest.json", ".json").read_text(encoding="utf-8"))
        config = validate_configuration(manifest.get("council_config", {}))
        state_path = run_dir / "state.json"
        has_state = state_path.is_file()
        max_iterations = 3 if "reasoning" in config else 2
        if has_state:
            state = json.loads(_local_file(run_dir, "state.json", ".json").read_text(encoding="utf-8"))
            if not isinstance(state, dict):
                raise ValueError("Saved state.json must be a JSON object.")
            status = str(state.get("status", ""))
            if status in ("complete", "iteration_limit"):
                raise ConfigurationError(f"Run is already finished ({status}); use follow-up instead.")
            uncertain = uncertain_operations(state)
            if uncertain:
                raise ConfigurationError(
                    "Run is blocked by calls with an unknown outcome: " + ", ".join(uncertain)
                    + f". Allow a second attempt with: ai-council recover --run-dir {run_dir} --retry-unknown"
                )
            max_iterations = int(state.get("max_iterations", max_iterations))

        req = body or {}
        self._spawn_background_run(
            run_dir.name,
            run_dir,
            manifest,
            config,
            max_iterations=max_iterations,
            call_timeout=float(req.get("call_timeout", 300.0)),
            total_timeout=float(req.get("total_timeout", 1200.0)),
            resume=has_state,
        )
        return {"run_id": run_dir.name, "status": "running", "resumed": has_state}

    def follow_up_run(self, run_id: str, body: dict[str, Any]) -> dict[str, Any]:
        run_dir = _resolve_run_dir(self.runs_root, run_id)
        job = self.jobs.snapshot(run_dir.name)
        if job is not None and job["active"]:
            raise ConfigurationError("Run is currently active; wait for it to finish.")
        if not isinstance(body, dict) or not isinstance(body.get("question"), str) or not body["question"].strip():
            raise ConfigurationError("question must be a nonempty string.")

        manifest = json.loads(_local_file(run_dir, "manifest.json", ".json").read_text(encoding="utf-8"))
        config = validate_configuration(manifest.get("council_config", {}))
        state = json.loads(_local_file(run_dir, "state.json", ".json").read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            raise TypeError("Saved state.json must be a JSON object.")
        if state.get("status") not in ("complete", "iteration_limit"):
            raise ConfigurationError(
                f"Follow-up questions require a finished run; current status is {state.get('status')}."
            )

        max_iterations = int(state.get("max_iterations", 3 if "reasoning" in config else 2))
        self._spawn_background_run(
            run_dir.name,
            run_dir,
            manifest,
            config,
            max_iterations=max_iterations,
            call_timeout=float(body.get("call_timeout", 300.0)),
            total_timeout=float(body.get("total_timeout", 1200.0)),
            resume=True,
            follow_up=body["question"].strip(),
        )
        return {"run_id": run_dir.name, "status": "running", "follow_up": body["question"].strip()}

    def compare(self, left_id: str, right_id: str) -> dict[str, Any]:
        left_dir = _resolve_run_dir(self.runs_root, left_id)
        right_dir = _resolve_run_dir(self.runs_root, right_id)
        return compare_runs(left_dir, right_dir)

    def usage_summary(self) -> dict[str, Any]:
        listed = list_runs(self.runs_root)
        run_dirs = [Path(item["run_dir"]) for item in listed["runs"]]
        return aggregate_usage(run_dirs)


def _resolve_run_dir_for_create(runs_root: Path, run_id: str) -> Path:
    safe_id = _validate_run_id(run_id)
    root = _absolute_path(runs_root)
    _no_links(root, "Runs root")
    candidate = root / safe_id
    _no_links(candidate, "Run directory")
    return candidate


def _make_handler(app: CouncilWebApp) -> type[BaseHTTPRequestHandler]:
    index_bytes = _web_asset("index.html").replace(
        _CSRF_PLACEHOLDER.encode("ascii"), html.escape(app.csrf_token, quote=True).encode("ascii")
    )
    static = {path: (_web_asset(name), content_type) for path, (name, content_type) in _STATIC_FILES.items()}

    class CouncilRequestHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: object) -> None:
            # Suppress noisy default stderr request logs; never log request bodies or headers.
            return

        def _send_bytes(
            self,
            status: int,
            body: bytes,
            content_type: str,
            *,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", _UI_CSP)
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, status: int, payload: Any) -> None:
            encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
            self._send_bytes(status, encoded, "application/json; charset=utf-8")

        def _send_error_json(self, status: int, exc: BaseException | str) -> None:
            msg = exc if isinstance(exc, str) else _safe_error_message(exc)
            self._send_json(status, {"error": msg})

        def _read_json_body(self) -> dict[str, Any]:
            raw_len = self.headers.get("Content-Length")
            if not raw_len:
                return {}
            try:
                length = int(raw_len)
            except ValueError:
                raise ConfigurationError("Invalid Content-Length header.") from None
            if length < 0 or length > _MAX_BODY_BYTES:
                raise ConfigurationError("Request body exceeds maximum size limit.")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                raise ConfigurationError("Request body must be valid UTF-8 JSON.") from None
            if not isinstance(data, dict):
                raise ConfigurationError("Request body must be a JSON object.")
            return data

        def _check_host(self) -> bool:
            """Refuse DNS-rebound requests, whose Host is a foreign name for this address."""
            try:
                host = urlparse("//" + self.headers.get("Host", "")).hostname
            except ValueError:
                host = None
            if host in _LOOPBACK_HOSTS:
                return True
            self.close_connection = True
            self._send_error_json(HTTPStatus.FORBIDDEN, "Unexpected Host header.")
            return False

        def _check_csrf(self) -> None:
            token = self.headers.get("X-CSRF-Token", "")
            if not secrets.compare_digest(token, app.csrf_token):
                raise PermissionError("Missing or invalid CSRF token.")

        def do_GET(self) -> None:
            if not self._check_host():
                return
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            try:
                if path == "/":
                    self._send_bytes(HTTPStatus.OK, index_bytes, "text/html; charset=utf-8")
                    return
                if path in static:
                    body, content_type = static[path]
                    self._send_bytes(HTTPStatus.OK, body, content_type)
                    return
                if path == "/api/meta":
                    self._send_json(HTTPStatus.OK, app.metadata())
                    return
                if path == "/api/runs":
                    payload = app.list_runs_payload(
                        status=qs.get("status", [None])[0],
                        query=qs.get("query", [None])[0],
                        model=qs.get("model", [None])[0],
                    )
                    self._send_json(HTTPStatus.OK, payload)
                    return
                if path == "/api/compare":
                    left = qs.get("left", [None])[0]
                    right = qs.get("right", [None])[0]
                    if not left or not right:
                        raise ConfigurationError("left and right query parameters are required.")
                    self._send_json(HTTPStatus.OK, app.compare(left, right))
                    return
                if path == "/api/usage":
                    self._send_json(HTTPStatus.OK, app.usage_summary())
                    return
                if path == "/api/providers":
                    self._send_json(HTTPStatus.OK, app.providers_payload())
                    return
                if path == "/api/credentials":
                    self._send_json(HTTPStatus.OK, app.credentials_payload())
                    return
                if path == "/api/backends":
                    # Checking a sign-in runs the provider's CLI, so a cross-site GET must not start it.
                    if not secrets.compare_digest(self.headers.get("X-CSRF-Token", ""), app.csrf_token):
                        self._send_error_json(HTTPStatus.FORBIDDEN, "Missing or invalid CSRF token.")
                        return
                    refresh = qs.get("refresh", [""])[0] == "1"
                    self._send_json(HTTPStatus.OK, app.backends_payload(refresh=refresh))
                    return

                if path.startswith("/api/runs/"):
                    rest = path[len("/api/runs/") :]
                    parts = rest.split("/")
                    if len(parts) == 1:
                        self._send_json(HTTPStatus.OK, app.get_run(parts[0]))
                        return
                    if len(parts) == 2 and parts[1] == "report.md":
                        md = app.get_report_markdown(parts[0])
                        self._send_bytes(HTTPStatus.OK, md.encode("utf-8"), "text/markdown; charset=utf-8")
                        return
                    if len(parts) == 2 and parts[1] == "report.json":
                        self._send_json(HTTPStatus.OK, app.get_report_json(parts[0]))
                        return
                    if len(parts) == 2 and parts[1] == "report.sarif":
                        self._send_json(HTTPStatus.OK, app.get_report_sarif(parts[0]))
                        return

                self._send_error_json(HTTPStatus.NOT_FOUND, "Not found.")
            except FileNotFoundError as exc:
                self._send_error_json(HTTPStatus.NOT_FOUND, exc)
            except (ConfigurationError, SourcePackError, ValueError, TypeError) as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, exc)
            except Exception as exc:  # noqa: BLE001
                self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, exc)

        def do_POST(self) -> None:
            # A refused request may leave its body unread, so never reuse the connection.
            self.close_connection = True
            if not self._check_host():
                return
            parsed = urlparse(self.path)
            path = parsed.path
            try:
                self._check_csrf()
                body = self._read_json_body()

                if path == "/api/runs":
                    self._send_json(HTTPStatus.CREATED, app.create_run(body))
                    return
                if path == "/api/preview":
                    self._send_json(HTTPStatus.OK, app.preview_configuration(body))
                    return
                if path == "/api/credentials":
                    self._send_json(HTTPStatus.OK, app.save_credential(body))
                    return
                if path == "/api/credentials/remove":
                    self._send_json(HTTPStatus.OK, app.remove_credential(body))
                    return
                if path == "/api/credentials/test":
                    self._send_json(HTTPStatus.OK, app.check_credential(body))
                    return
                if path == "/api/providers/add":
                    self._send_json(HTTPStatus.OK, app.add_provider(body))
                    return
                if path == "/api/providers/update":
                    self._send_json(HTTPStatus.OK, app.update_provider(body))
                    return
                if path == "/api/providers/remove":
                    self._send_json(HTTPStatus.OK, app.remove_provider(body))
                    return

                if path.startswith("/api/runs/"):
                    rest = path[len("/api/runs/") :]
                    parts = rest.split("/")
                    if len(parts) == 2 and parts[1] == "resume":
                        self._send_json(HTTPStatus.ACCEPTED, app.resume_run(parts[0], body))
                        return
                    if len(parts) == 2 and parts[1] == "follow-up":
                        self._send_json(HTTPStatus.ACCEPTED, app.follow_up_run(parts[0], body))
                        return

                self._send_error_json(HTTPStatus.NOT_FOUND, "Not found.")
            except PermissionError as exc:
                self._send_error_json(HTTPStatus.FORBIDDEN, str(exc))
            except FileNotFoundError as exc:
                self._send_error_json(HTTPStatus.NOT_FOUND, exc)
            except (ConfigurationError, SourcePackError, ValueError, TypeError) as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, exc)
            except Exception as exc:  # noqa: BLE001
                self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, exc)

    return CouncilRequestHandler


class CouncilWebServer:
    """Managed loopback ``ThreadingHTTPServer`` wrapping :class:`CouncilWebApp`."""

    def __init__(
        self,
        app: CouncilWebApp,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
    ) -> None:
        safe_host = _validate_loopback_host(host)
        self.app = app
        self.httpd = ThreadingHTTPServer((safe_host, port), _make_handler(app))
        self.host = safe_host
        self.port = int(self.httpd.server_address[1])
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        display_host = f"[{self.host}]" if ":" in self.host else self.host
        return f"http://{display_host}:{self.port}"

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self.app.jobs.wait_all(timeout=5.0)
        self.httpd.shutdown()
        self.httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.stop()


def serve_web_ui(
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    runs_root: Path | None = None,
    home: Path | None = None,
    open_browser: bool = False,
) -> int:
    """Start the local web UI server and block until interrupted."""
    import webbrowser

    app = CouncilWebApp(runs_root=runs_root, home=home)
    server = CouncilWebServer(app, host=host, port=port)
    print(f"AI Council local UI listening at {server.url}", flush=True)
    if open_browser:
        webbrowser.open(server.url)
    try:
        server.httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
    return 0


__all__ = [
    "CouncilWebApp",
    "CouncilWebServer",
    "check_provider_key",
    "credentials_payload",
    "provider_key_status",
    "serve_web_ui",
]
