"""Readiness of sign-in backends (model prefixes such as ``amp/``) for the UI and preflight.

Status comes from what is installed and from the provider's own CLI status command. Nothing
here reads, stores, logs or returns a token: the sign-in check keeps only whether the CLI
lists at least one saved account, and discards the rest of its output.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import threading
import time
from typing import Any

from .transports.amp import AmpCallError, _child_environment, find_cli
from .workspace import current_origin

_CACHE_SECONDS = 30.0
_STATUS_TIMEOUT = 10.0
_lock = threading.Lock()
_cache: dict[str, tuple[float, dict[str, Any]]] = {}

AMP_EXAMPLE_MODEL = "amp/anthropic/claude-sonnet-4-6"

# Sign-ins that were evaluated and are not offered, with the reason and the source checked.
NOT_OFFERED = (
    {
        "id": "claude",
        "label": "Claude subscription (Claude Agent SDK)",
        "reason": (
            "Anthropic's terms do not permit third-party tools to route requests through Claude "
            "Free, Pro or Max plan credentials. Use an Anthropic API key instead."
        ),
        "doc_url": "https://code.claude.com/docs/en/legal-and-compliance",
    },
    {
        "id": "copilot",
        "label": "GitHub Copilot (Copilot SDK)",
        "reason": (
            "The Copilot SDK is in alpha and it could not be verified that a session runs with no "
            "tools at all, which AI Council requires."
        ),
        "doc_url": "https://github.com/microsoft/copilot-sdk",
    },
)


_default_run = subprocess.run


def _amp_signed_in(origin: str, run=None) -> bool | None:
    """True or False from ``amp account list --json``; None when the CLI cannot say."""
    try:
        cli = find_cli()
        result = (run or _default_run)(
            [str(cli), "account", "list", "--json"],
            timeout=_STATUS_TIMEOUT,
            check=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=_child_environment(origin),
        )
        if result.returncode != 0:
            return None
        accounts = json.loads(result.stdout).get("accounts")
    except (AmpCallError, OSError, subprocess.SubprocessError, ValueError, AttributeError, TypeError):
        return None
    return bool(accounts) if isinstance(accounts, list) else None


def amp_status(*, refresh: bool = False, run=None) -> dict[str, Any]:
    """Installed, CLI found, workspace set and signed in, for ``amp/`` seats."""
    origin = current_origin()
    with _lock:
        cached = _cache.get("amp")
        if cached and not refresh and time.monotonic() - cached[0] < _CACHE_SECONDS and cached[1]["workspace"] == origin:
            return dict(cached[1])
    installed = importlib.util.find_spec("amp_sdk") is not None
    try:
        find_cli()
        cli_found = True
    except AmpCallError:
        cli_found = False
    signed_in = _amp_signed_in(origin, run) if cli_found else None
    if not installed:
        problem = "The Amp SDK is not installed."
    elif not cli_found:
        problem = "The Amp CLI is not on PATH."
    elif not origin:
        problem = "No Amp workspace is selected."
    elif signed_in is False:
        problem = "No Amp account is signed in."
    elif signed_in is None:
        problem = "Could not confirm the Amp sign-in."
    else:
        problem = None
    status = {
        "id": "amp",
        "label": "Amp",
        "prefix": "amp/",
        "example_model": AMP_EXAMPLE_MODEL,
        "installed": installed,
        "cli_found": cli_found,
        "workspace": origin,
        "signed_in": signed_in,
        "ready": problem is None,
        "problem": problem,
        "install_command": "pip install 'ai-council-cli[amp]'",
        "sign_in_command": "amp login",
        "workspace_command": "ai-council setup --origin <url>",
        "billing": "Calls are billed to your Amp account, not priced per token here.",
    }
    with _lock:
        _cache["amp"] = (time.monotonic(), status)
    return dict(status)


def backends_payload(*, refresh: bool = False, run=None) -> dict[str, Any]:
    """Every offered sign-in backend with its readiness, and the ones not offered with why."""
    return {
        "backends": [amp_status(refresh=refresh, run=run)],
        "not_offered": [dict(item) for item in NOT_OFFERED],
    }
