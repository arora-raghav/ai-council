"""Provider API keys saved on this machine, for people who prefer not to export environment variables.

Keys live in ``<AI Council home>/credentials.json`` (see :func:`ai_council.workspace.get_home`), outside any
repository. The file is written atomically with mode ``0600`` inside a ``0700`` directory, and symlinks are
refused. Environment variables always win: a saved key is used only when none of a provider's variables is set.

Nothing in this module logs, prints or returns a key except :func:`lookup_key`, which the API transport calls
to authenticate a request.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .workspace import get_home

CREDENTIALS_FILE = "credentials.json"
_FORMAT_VERSION = 1
_MAX_KEY_LENGTH = 512
# Printable ASCII without spaces: every provider's key format fits, and pasted whitespace is rejected.
_KEY_PATTERN = re.compile(r"[\x21-\x7e]+\Z", re.ASCII)

# Environment variables a key may be saved under: each provider's own variable.
SAVABLE_ENV_VARS = frozenset(
    {
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "OPENROUTER_API_KEY",
        "GROQ_API_KEY",
        "DEEPSEEK_API_KEY",
        "MISTRAL_API_KEY",
        "TOGETHER_API_KEY",
    }
)


class CredentialError(ValueError):
    """A key could not be saved or removed. Messages never contain key material."""


def credentials_path() -> Path:
    """Where saved keys live: ``credentials.json`` in the AI Council home directory."""
    return get_home() / CREDENTIALS_FILE


def _read_store(path: Path) -> dict[str, Any]:
    if path.is_symlink():
        raise CredentialError(f"Refusing to read {path}: it is a symbolic link.")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return {}
    with os.fdopen(fd, "r", encoding="utf-8") as handle:
        try:
            data = json.load(handle)
        except ValueError:
            return {}
    return data if isinstance(data, dict) else {}


def _saved_entries(path: Path | None = None) -> dict[str, dict[str, Any]]:
    try:
        store = _read_store(path or credentials_path())
    except (OSError, CredentialError):
        return {}
    keys = store.get("keys")
    if not isinstance(keys, dict):
        return {}
    return {
        name: entry
        for name, entry in keys.items()
        if name in SAVABLE_ENV_VARS and isinstance(entry, dict) and isinstance(entry.get("value"), str)
        and entry["value"].strip()
    }


def _write_store(path: Path, entries: dict[str, dict[str, Any]]) -> None:
    """Atomically replace ``path`` with a ``0600`` file inside a ``0700`` directory."""
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if parent.is_symlink() or path.is_symlink():
        raise CredentialError(f"Refusing to write {path}: it or its folder is a symbolic link.")
    if os.name == "posix":
        os.chmod(parent, 0o700)
    fd, tmp_name = tempfile.mkstemp(prefix=".credentials-", suffix=".tmp", dir=parent)
    try:
        if os.name == "posix":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"version": _FORMAT_VERSION, "keys": entries}, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        with suppress(FileNotFoundError):
            os.unlink(tmp_name)
        raise
    if os.name == "posix":
        os.chmod(path, 0o600)


def _check_env_var(env_var: str) -> str:
    if env_var not in SAVABLE_ENV_VARS:
        raise CredentialError("Keys can only be saved for a known provider.")
    return env_var


def save_key(env_var: str, value: str) -> dict[str, Any]:
    """Save ``value`` as the key for ``env_var``; returns the entry's metadata, never the value."""
    _check_env_var(env_var)
    if not isinstance(value, str):
        raise CredentialError("The key must be text.")
    cleaned = value.strip()
    if not cleaned:
        raise CredentialError("Paste a key before saving.")
    if len(cleaned) > _MAX_KEY_LENGTH:
        raise CredentialError(f"That is longer than any provider key ({_MAX_KEY_LENGTH} characters at most).")
    if not _KEY_PATTERN.fullmatch(cleaned):
        raise CredentialError("That key contains spaces or characters that API keys do not use.")
    path = credentials_path()
    entries = _saved_entries(path)
    saved_at = datetime.now(UTC).isoformat(timespec="seconds")
    entries[env_var] = {"value": cleaned, "saved_at": saved_at}
    _write_store(path, entries)
    return {"env_var": env_var, "saved_at": saved_at}


def remove_key(env_var: str) -> bool:
    """Delete the saved key for ``env_var``. Returns whether one was saved."""
    _check_env_var(env_var)
    path = credentials_path()
    entries = _saved_entries(path)
    if env_var not in entries:
        return False
    del entries[env_var]
    _write_store(path, entries)
    return True


def saved_key_metadata() -> dict[str, dict[str, Any]]:
    """Saved keys by variable name, with when each was saved. Never includes key values."""
    return {name: {"saved_at": entry.get("saved_at")} for name, entry in _saved_entries().items()}


def key_source(env_vars: tuple[str, ...] | list[str]) -> tuple[str, str] | None:
    """``(variable, "environment" | "saved")`` for the key that would be used, or ``None``."""
    for name in env_vars:
        if os.environ.get(name, "").strip():
            return name, "environment"
    saved = _saved_entries()
    for name in env_vars:
        if name in saved:
            return name, "saved"
    return None


def lookup_key(env_vars: tuple[str, ...] | list[str]) -> str | None:
    """The key for the first of ``env_vars`` set in the environment, else the first saved one."""
    for name in env_vars:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    saved = _saved_entries()
    for name in env_vars:
        if name in saved:
            return saved[name]["value"].strip()
    return None


__all__ = [
    "SAVABLE_ENV_VARS",
    "CredentialError",
    "credentials_path",
    "key_source",
    "lookup_key",
    "remove_key",
    "save_key",
    "saved_key_metadata",
]
