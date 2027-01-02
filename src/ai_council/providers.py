"""Extra model providers: well-known OpenAI-compatible APIs and custom endpoints added by the user.

Custom endpoints and the list of known providers shown in ``ai-council ui`` Settings live in
``<AI Council home>/providers.json``, beside ``credentials.json`` and written the same way (atomic, mode ``0600``
in a ``0700`` directory, no symlinks). The file holds no secrets: a custom provider's key is saved in
``credentials.json`` under its own variable, ``<SLUG>_API_KEY``, or read from that environment variable.

Both the web UI and the ``ai-council`` command read this file, so ``--model analyst=mygw/some-model`` works
once ``mygw`` has been added.
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .credentials import CredentialError, credentials_path, read_private_json, write_private_json

PROVIDERS_FILE = "providers.json"
_FORMAT_VERSION = 1
API_STYLES = ("openai", "anthropic")
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_SLUG_PATTERN = re.compile(r"[a-z][a-z0-9-]{0,30}[a-z0-9]\Z|[a-z]\Z")
_MAX_LABEL = 60
_MAX_URL = 300
_MAX_CUSTOM = 30


@dataclass(frozen=True)
class KnownProvider:
    """A provider the API transport routes by prefix, offered in Settings under "Add provider"."""

    id: str
    label: str
    env_var: str
    chat_url: str
    models_url: str | None
    example_model: str


# OpenAI-compatible chat completions APIs. Routed by the API transport like groq/ or mistral/.
KNOWN_PROVIDERS: dict[str, KnownProvider] = {
    p.id: p
    for p in (
        KnownProvider(
            "xai", "xAI (Grok)", "XAI_API_KEY",
            "https://api.x.ai/v1/chat/completions", "https://api.x.ai/v1/models", "xai/grok-4",
        ),
        KnownProvider(
            "fireworks", "Fireworks AI", "FIREWORKS_API_KEY",
            "https://api.fireworks.ai/inference/v1/chat/completions",
            "https://api.fireworks.ai/inference/v1/models",
            "fireworks/accounts/fireworks/models/llama-v3p3-70b-instruct",
        ),
        KnownProvider(
            "cerebras", "Cerebras", "CEREBRAS_API_KEY",
            "https://api.cerebras.ai/v1/chat/completions", "https://api.cerebras.ai/v1/models",
            "cerebras/llama-3.3-70b",
        ),
        KnownProvider(
            "infron", "Infron", "INFRON_API_KEY",
            # The public model list does not validate a key.
            "https://llm.onerouter.pro/v1/chat/completions", None, "infron/qwen/qwen3.6-plus",
        ),
        KnownProvider(
            "perplexity", "Perplexity", "PERPLEXITY_API_KEY",
            "https://api.perplexity.ai/chat/completions", None, "perplexity/sonar-pro",
        ),
    )
}

# Prefixes the transport already owns; a custom provider cannot reuse one.
BUILTIN_PREFIXES = frozenset(
    {
        "openai", "anthropic", "google", "google-vertex", "openrouter", "groq", "deepseek", "mistral",
        "together", "ollama", "amp", *KNOWN_PROVIDERS,
    }
)
# Variables a custom provider's derived variable must not collide with.
_RESERVED_ENV_VARS = frozenset(
    {
        "AI_COUNCIL_API_KEY", "GOOGLE_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY",
        "OPENROUTER_API_KEY", "GROQ_API_KEY", "DEEPSEEK_API_KEY", "MISTRAL_API_KEY", "TOGETHER_API_KEY",
        *(p.env_var for p in KNOWN_PROVIDERS.values()),
    }
)


@dataclass(frozen=True)
class CustomProvider:
    """An OpenAI- or Anthropic-compatible endpoint the user added, addressed as ``<slug>/<model>``."""

    slug: str
    label: str
    base_url: str
    api_style: str
    example_model: str | None
    added_at: str | None

    @property
    def env_var(self) -> str:
        return custom_env_var(self.slug)

    def endpoint(self, base_url: str | None = None) -> str:
        """The chat URL for this provider (``/chat/completions`` or ``/messages`` under its base URL)."""
        base = (base_url or self.base_url).rstrip("/")
        suffix = "/messages" if self.api_style == "anthropic" else "/chat/completions"
        return base if base.endswith(suffix) else base + suffix

    def models_url(self) -> str:
        base = self.base_url.rstrip("/")
        for suffix in ("/chat/completions", "/messages"):
            base = base.removesuffix(suffix)
        return base + "/models"

    def public(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "label": self.label,
            "base_url": self.base_url,
            "api_style": self.api_style,
            "example_model": self.example_model,
            "env_var": self.env_var,
            "added_at": self.added_at,
        }


def providers_path() -> Path:
    """Where provider settings live: ``providers.json`` beside ``credentials.json`` in the AI Council home."""
    return credentials_path().parent / PROVIDERS_FILE


def custom_env_var(slug: str) -> str:
    return slug.upper().replace("-", "_") + "_API_KEY"


def _load() -> dict[str, Any]:
    try:
        data = read_private_json(providers_path())
    except (OSError, CredentialError):
        return {}
    return data


def _custom_from(raw: Any) -> dict[str, CustomProvider]:
    result: dict[str, CustomProvider] = {}
    if not isinstance(raw, dict):
        return result
    for slug, entry in raw.items():
        if not isinstance(entry, dict):
            continue
        try:
            provider = CustomProvider(
                slug=validate_slug(slug, existing=True),
                label=_clean_label(entry.get("label"), slug),
                base_url=validate_base_url(entry.get("base_url")),
                api_style=_check_style(entry.get("api_style")),
                example_model=_clean_example(entry.get("example_model"), slug),
                added_at=entry.get("added_at") if isinstance(entry.get("added_at"), str) else None,
            )
        except CredentialError:
            continue  # a hand-edited entry that no longer validates is ignored, never routed
        result[provider.slug] = provider
    return result


def custom_providers() -> dict[str, CustomProvider]:
    """Custom providers by slug, in the order they were added."""
    return _custom_from(_load().get("custom"))


def custom_provider(slug: str) -> CustomProvider | None:
    if not slug or (slug in BUILTIN_PREFIXES and slug != "infron"):
        return None
    return custom_providers().get(slug)


def enabled_known() -> list[str]:
    """Known providers the user added to the Settings list."""
    raw = _load().get("enabled")
    if not isinstance(raw, list):
        return []
    return [pid for pid in dict.fromkeys(raw) if isinstance(pid, str) and pid in KNOWN_PROVIDERS]


def custom_env_vars() -> frozenset[str]:
    return frozenset(p.env_var for p in custom_providers().values())


def _save(enabled: list[str], custom: dict[str, CustomProvider]) -> None:
    payload = {
        "version": _FORMAT_VERSION,
        "enabled": enabled,
        "custom": {
            slug: {k: v for k, v in p.public().items() if k not in {"slug", "env_var"}}
            for slug, p in custom.items()
        },
    }
    write_private_json(providers_path(), payload, prefix=".providers-")


# ------------------------------------------------------------------ validation


def validate_slug(value: Any, *, existing: bool = False) -> str:
    if not isinstance(value, str) or not _SLUG_PATTERN.fullmatch(value.strip()):
        raise CredentialError(
            "The ID must be 1 to 32 lowercase letters, digits or hyphens, starting with a letter."
        )
    slug = value.strip()
    # Settings allowed this ID before the preset existed. Keep a saved endpoint
    # in control of its own key instead of silently routing it to a different host.
    if existing and slug == "infron":
        return slug
    if slug in BUILTIN_PREFIXES:
        raise CredentialError(f"{slug!r} is already a built-in provider. Choose another ID.")
    if custom_env_var(slug) in _RESERVED_ENV_VARS:
        raise CredentialError(f"{slug!r} would share a key variable with a built-in provider. Choose another ID.")
    return slug


def validate_base_url(value: Any) -> str:
    """An ``https`` URL (``http`` only for this computer) with no credentials, query or fragment."""
    if not isinstance(value, str) or not value.strip():
        raise CredentialError("Enter the API base URL, such as https://gateway.example.com/v1.")
    url = value.strip()
    if len(url) > _MAX_URL or any(ch.isspace() or ord(ch) < 0x21 for ch in url):
        raise CredentialError("That base URL is not valid.")
    try:
        parts = urlsplit(url)
        host = parts.hostname
        parts.port  # noqa: B018 - raises on a malformed port
    except ValueError:
        raise CredentialError("That base URL is not valid.") from None
    if parts.scheme not in {"https", "http"} or not host:
        raise CredentialError("The base URL must start with https://.")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise CredentialError("Do not put a user name or key in the URL. Save the key separately.")
    if parts.query or parts.fragment or "?" in url or "#" in url:
        raise CredentialError("The base URL cannot have a query string or fragment.")
    if parts.scheme == "http" and not _is_loopback(host):
        raise CredentialError("Use https://. Plain http:// is allowed only for localhost.")
    return url.rstrip("/")


def _is_loopback(host: str) -> bool:
    if host in _LOCAL_HOSTS:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _check_style(value: Any) -> str:
    if value not in API_STYLES:
        raise CredentialError("The API style must be OpenAI-compatible or Anthropic-compatible.")
    return value


def _clean_label(value: Any, fallback: str) -> str:
    if value is None or (isinstance(value, str) and not value.strip()):
        return fallback
    if not isinstance(value, str):
        raise CredentialError("The name must be text.")
    label = " ".join(value.split())
    if len(label) > _MAX_LABEL or any(ord(ch) < 0x20 for ch in label):
        raise CredentialError(f"Keep the name under {_MAX_LABEL} characters.")
    return label


def _clean_example(value: Any, slug: str) -> str | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if not isinstance(value, str):
        raise CredentialError("The example model must be text.")
    model = value.strip()
    if not model.startswith(slug + "/"):
        model = f"{slug}/{model}"
    if len(model) > 200 or any(ch.isspace() for ch in model) or not model.partition("/")[2]:
        raise CredentialError("The example model must look like model-name, with no spaces.")
    return model


# ------------------------------------------------------------------ changes


def enable_known(provider_id: Any) -> KnownProvider:
    if not isinstance(provider_id, str) or provider_id not in KNOWN_PROVIDERS:
        raise CredentialError("Unknown provider.")
    if custom_provider(provider_id) is not None:
        raise CredentialError("A custom provider already uses this ID.")
    enabled = enabled_known()
    if provider_id not in enabled:
        enabled.append(provider_id)
    _save(enabled, custom_providers())
    return KNOWN_PROVIDERS[provider_id]


def disable_known(provider_id: Any) -> None:
    if not isinstance(provider_id, str) or provider_id not in KNOWN_PROVIDERS:
        raise CredentialError("Unknown provider.")
    _save([pid for pid in enabled_known() if pid != provider_id], custom_providers())


def add_custom(
    *, slug: Any, label: Any, base_url: Any, api_style: Any, example_model: Any = None, replace: bool = False
) -> CustomProvider:
    """Add (or with ``replace``, update) a custom provider. Returns it; never touches keys."""
    clean_slug = validate_slug(slug, existing=replace)
    current = custom_providers()
    if clean_slug in current and not replace:
        raise CredentialError(f"A provider with the ID {clean_slug!r} already exists.")
    if clean_slug not in current and replace:
        raise CredentialError("Unknown provider.")
    if clean_slug not in current and len(current) >= _MAX_CUSTOM:
        raise CredentialError(f"At most {_MAX_CUSTOM} custom providers can be added.")
    previous = current.get(clean_slug)
    provider = CustomProvider(
        slug=clean_slug,
        label=_clean_label(label, clean_slug),
        base_url=validate_base_url(base_url),
        api_style=_check_style(api_style),
        example_model=_clean_example(example_model, clean_slug),
        added_at=previous.added_at if previous else datetime.now(UTC).isoformat(timespec="seconds"),
    )
    current[clean_slug] = provider
    _save(enabled_known(), current)
    return provider


def remove_custom(slug: Any) -> CustomProvider:
    if not isinstance(slug, str):
        raise CredentialError("Unknown provider.")
    current = custom_providers()
    provider = current.pop(slug, None)
    if provider is None:
        raise CredentialError("Unknown provider.")
    _save(enabled_known(), current)
    return provider


__all__ = [
    "API_STYLES",
    "BUILTIN_PREFIXES",
    "KNOWN_PROVIDERS",
    "CustomProvider",
    "KnownProvider",
    "add_custom",
    "custom_env_var",
    "custom_env_vars",
    "custom_provider",
    "custom_providers",
    "disable_known",
    "enable_known",
    "enabled_known",
    "providers_path",
    "remove_custom",
    "validate_base_url",
    "validate_slug",
]
