"""Specialist council role definitions, built-in templates, storage, and composition.

All role definitions enforce read-only, text-only model execution and never
store provider credentials. Validation and path-safety primitives are reused
directly from ``ai_council.config``, ``ai_council.presets``, and
``ai_council.workspace``.
"""

from __future__ import annotations

import contextlib
import copy
import json
import os
import re
import stat
from collections.abc import Sequence
from pathlib import Path

from .config import (
    _GENERAL_ROLES,
    _RESERVED_ROLES,
    _ROLE_PATTERN,
    DEFAULT_GENERAL_MODELS,
    MAX_ROLE_UNITS,
    ConfigurationError,
    _check_keys,
    _json_object,
    _model,
    _read_text_file,
    _role_map,
    _text,
    validate_configuration,
)
from .presets import (
    _CREDENTIAL_KEY_PATTERN,
    _WINDOWS_DEVICE_PATTERN,
    MAX_DESCRIPTION_CHARS,
    _no_links,
    _path_exists_no_follow,
)
from .workspace import get_home

MAX_ROLE_NAME_CHARS = 80
MAX_ROLE_DESCRIPTION_UNITS = MAX_DESCRIPTION_CHARS

EVIDENCE_POLICIES = ("required_when_context", "required", "advisory")
ITERATION_PARTICIPATIONS = ("all", "initial_only", "critique_and_synthesis")
INTERACTION_PERMISSIONS = ("read_only",)

ROLE_KEYS = frozenset({
    "id",
    "name",
    "description",
    "model",
    "instructions",
    "evidence_policy",
    "iteration_participation",
    "interaction_permissions",
})
REQUIRED_ROLE_KEYS = frozenset({"id", "name", "description", "model", "instructions"})

_UNSAFE_TEXT_PATTERN = re.compile(
    r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069\ud800-\udfff]"
)

_BUILTIN_ROLE_SPECS: dict[str, dict] = {
    "security_reviewer": {
        "id": "security_reviewer",
        "name": "Security reviewer",
        "description": (
            "Assess threat models, trust boundaries, authentication, authorization, "
            "input validation, and concrete exploit mitigations."
        ),
        "model": "anthropic/claude-opus-4-6",
        "instructions": (
            "Analyze trust boundaries, attack surfaces, authentication and authorization "
            "invariants, input validation, and sensitive data handling. Identify concrete "
            "abuse paths and recommend least-privilege, verifiable mitigations."
        ),
        "evidence_policy": "required_when_context",
        "iteration_participation": "all",
        "interaction_permissions": "read_only",
    },
    "privacy_reviewer": {
        "id": "privacy_reviewer",
        "name": "Privacy reviewer",
        "description": (
            "Evaluate data minimization, retention limits, consent, telemetry leakage, "
            "and personal data protection controls."
        ),
        "model": "anthropic/claude-sonnet-4-6",
        "instructions": (
            "Trace personal or sensitive data collection, purpose limitation, retention, "
            "sharing, and deletion paths. Flag accidental logging, telemetry leakage, and "
            "re-identification risks, and propose minimal privacy-preserving controls."
        ),
        "evidence_policy": "required_when_context",
        "iteration_participation": "all",
        "interaction_permissions": "read_only",
    },
    "accessibility_reviewer": {
        "id": "accessibility_reviewer",
        "name": "Accessibility reviewer",
        "description": (
            "Audit user interfaces and workflows for WCAG 2.2 AA conformance, keyboard "
            "operability, and assistive-technology usability."
        ),
        "model": "google/gemini-2.5-pro",
        "instructions": (
            "Evaluate semantic structure, keyboard navigation, focus management, "
            "labeling, contrast, and screen-reader behavior against WCAG 2.2 AA. "
            "Recommend native, low-friction fixes and concrete verification checks."
        ),
        "evidence_policy": "required_when_context",
        "iteration_participation": "all",
        "interaction_permissions": "read_only",
    },
    "performance_reviewer": {
        "id": "performance_reviewer",
        "name": "Performance reviewer",
        "description": (
            "Analyze latency, throughput, memory usage, algorithmic complexity, and "
            "resource contention under realistic load."
        ),
        "model": "openai/gpt-5",
        "instructions": (
            "Inspect hot paths, I/O amplification, concurrency bottlenecks, memory "
            "footprint, and tail-latency risks. Ground claims in measured or structural "
            "cost and propose targeted, verifiable optimizations."
        ),
        "evidence_policy": "required_when_context",
        "iteration_participation": "all",
        "interaction_permissions": "read_only",
    },
    "compliance_reviewer": {
        "id": "compliance_reviewer",
        "name": "Compliance reviewer",
        "description": (
            "Review auditability, policy adherence, regulatory obligations, retention "
            "records, and governance controls."
        ),
        "model": "anthropic/claude-sonnet-4-6",
        "instructions": (
            "Assess alignment with applicable regulatory, contractual, and internal "
            "governance controls including audit trails, access accountability, and "
            "retention obligations. Distinguish mandatory gaps from advisory improvements."
        ),
        "evidence_policy": "required_when_context",
        "iteration_participation": "all",
        "interaction_permissions": "read_only",
    },
    "domain_expert": {
        "id": "domain_expert",
        "name": "Domain expert",
        "description": (
            "Validate domain invariants, business rules, edge-case semantics, and "
            "alignment with real-world stakeholder workflows."
        ),
        "model": "google/gemini-2.5-pro",
        "instructions": (
            "Evaluate domain terminology, business-rule invariants, subtle edge cases, "
            "and workflow assumptions. Surface domain-specific failure modes and clarify "
            "implicit stakeholder constraints."
        ),
        "evidence_policy": "required_when_context",
        "iteration_participation": "all",
        "interaction_permissions": "read_only",
    },
    "code_maintainer": {
        "id": "code_maintainer",
        "name": "Code maintainer",
        "description": (
            "Evaluate code clarity, modularity, backward compatibility, testability, "
            "and long-term maintenance burden."
        ),
        "model": "openai/gpt-5",
        "instructions": (
            "Assess readability, module boundaries, API compatibility, error handling, "
            "and test coverage. Prefer minimal, idiomatic changes that fit existing "
            "conventions and minimize long-term maintenance cost."
        ),
        "evidence_policy": "required_when_context",
        "iteration_participation": "all",
        "interaction_permissions": "read_only",
    },
}

BUILTIN_ROLES: dict[str, dict] = copy.deepcopy(_BUILTIN_ROLE_SPECS)


def get_roles_dir(home: Path | None = None) -> Path:
    """Return the local custom roles storage directory for ``home`` or workspace home."""
    if home is not None:
        base = Path(home)
        if ".." in base.parts:
            raise ConfigurationError("Roles home directory must not use parent traversal.")
    else:
        base = get_home()
    return base / "roles"


def _reject_role_credential_keys(value: object) -> None:
    if not isinstance(value, dict):
        return
    for key, item in value.items():
        if isinstance(key, str) and _CREDENTIAL_KEY_PATTERN.search(key):
            raise ConfigurationError(
                "Role definitions cannot store API keys, tokens, or credential-like fields."
            )
        if isinstance(item, dict):
            _reject_role_credential_keys(item)


def _safe_text(value: object, label: str, limit: int, *, single_line: bool = False) -> str:
    cleaned = _text(value, label, limit)
    if _UNSAFE_TEXT_PATTERN.search(cleaned):
        raise ConfigurationError(f"{label} contains unsupported control or directionality characters.")
    if single_line and any(char in "\t\r\n" for char in cleaned):
        raise ConfigurationError(f"{label} must be single-line text without tabs or line breaks.")
    return cleaned


def validate_role_id(role_id: object) -> str:
    """Validate a specialist role ID against config role rules and reserved names."""
    if not isinstance(role_id, str) or not _ROLE_PATTERN.fullmatch(role_id):
        raise ConfigurationError(
            "Role ID must match [a-z][a-z0-9_]{0,31} using lowercase ASCII letters, digits, and underscores."
        )
    if role_id == "coordinator" or role_id in _RESERVED_ROLES:
        raise ConfigurationError(
            f"Role ID {role_id!r} is reserved; choose a specialist role ID not in reserved council or graph names."
        )
    # Reuse config's authoritative role-map validator as well.
    _role_map({role_id: None}, "Role ID")
    if _WINDOWS_DEVICE_PATTERN.fullmatch(role_id):
        raise ConfigurationError("Role ID cannot be a reserved Windows device name.")
    return role_id


def validate_role_definition(value: object) -> dict:
    """Validate and normalize a specialist council role definition."""
    if not isinstance(value, dict):
        raise ConfigurationError("Role definition must be a JSON object.")
    _reject_role_credential_keys(value)
    _check_keys(value, ROLE_KEYS, "Role definition")

    missing = sorted(REQUIRED_ROLE_KEYS - set(value))
    if missing:
        raise ConfigurationError(
            "Role definition is missing required fields: " + ", ".join(missing) + "."
        )

    role_id = validate_role_id(value["id"])
    name = _safe_text(value["name"], "Role name", MAX_ROLE_NAME_CHARS, single_line=True)
    description = _safe_text(value["description"], "Role description", MAX_ROLE_DESCRIPTION_UNITS)
    model = _model(value["model"])
    instructions = _safe_text(value["instructions"], "Role instructions", MAX_ROLE_UNITS)

    evidence_policy = value.get("evidence_policy", "required_when_context")
    if not isinstance(evidence_policy, str) or evidence_policy not in EVIDENCE_POLICIES:
        raise ConfigurationError(
            "evidence_policy must be required_when_context, required, or advisory."
        )

    iteration_participation = value.get("iteration_participation", "all")
    if (
        not isinstance(iteration_participation, str)
        or iteration_participation not in ITERATION_PARTICIPATIONS
    ):
        raise ConfigurationError(
            "iteration_participation must be all, initial_only, or critique_and_synthesis."
        )

    interaction_permissions = value.get("interaction_permissions", "read_only")
    if (
        not isinstance(interaction_permissions, str)
        or interaction_permissions not in INTERACTION_PERMISSIONS
    ):
        raise ConfigurationError(
            "interaction_permissions must be read_only; council specialists are strictly read-only."
        )

    return {
        "id": role_id,
        "name": name,
        "description": description,
        "model": model,
        "instructions": instructions,
        "evidence_policy": evidence_policy,
        "iteration_participation": iteration_participation,
        "interaction_permissions": interaction_permissions,
    }


def _role_file_path(role_id: str, home: Path | None = None) -> tuple[Path, Path]:
    validated_id = validate_role_id(role_id)
    roles_dir = get_roles_dir(home)
    _no_links(roles_dir, "Roles directory")
    path = roles_dir / f"{validated_id}.json"
    _no_links(path, "Role file")
    return roles_dir, path


def _read_role_file(path: Path, expected_id: str | None = None) -> dict:
    text = _read_text_file(path, "Role file")
    try:
        raw = json.loads(text, object_pairs_hook=_json_object)
    except ConfigurationError:
        raise
    except (ValueError, RecursionError):
        raise ConfigurationError("Role file must contain valid JSON; check its syntax.") from None
    validated = validate_role_definition(raw)
    if expected_id is not None and validated["id"] != expected_id:
        raise ConfigurationError("Role id inside file must match role filename.")
    return validated


def list_roles(home: Path | None = None) -> list[dict]:
    """Return built-in specialist roles and user-saved roles, flagged with ``builtin``."""
    roles_dir = get_roles_dir(home)
    _no_links(roles_dir, "Roles directory")

    user_roles: dict[str, dict] = {}
    dir_info = _path_exists_no_follow(roles_dir)
    if dir_info is not None:
        if not stat.S_ISDIR(dir_info.st_mode):
            raise ConfigurationError("Roles path must be a directory.")
        for entry in sorted(roles_dir.iterdir(), key=lambda p: p.name):
            if entry.name.endswith(".json.tmp"):
                continue
            entry_info = _path_exists_no_follow(entry)
            if entry_info is None:
                continue
            if stat.S_ISLNK(entry_info.st_mode) or (
                getattr(entry_info, "st_file_attributes", 0)
                & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
            ):
                raise ConfigurationError("Role file must not use symbolic links or reparse points.")
            if entry.suffix != ".json":
                continue
            role_id = validate_role_id(entry.stem)
            loaded = _read_role_file(entry, expected_id=role_id)
            user_roles[role_id] = loaded

    items: list[dict] = []
    all_ids = sorted(set(_BUILTIN_ROLE_SPECS) | set(user_roles))
    for role_id in all_ids:
        if role_id in user_roles:
            items.append({**copy.deepcopy(user_roles[role_id]), "builtin": False})
        else:
            items.append({**copy.deepcopy(_BUILTIN_ROLE_SPECS[role_id]), "builtin": True})
    return items


def load_role(role_id: str, home: Path | None = None) -> dict:
    """Load a user-saved role by ID, falling back to built-in specialist roles."""
    roles_dir, path = _role_file_path(role_id, home)
    dir_info = _path_exists_no_follow(roles_dir)
    if dir_info is not None and not stat.S_ISDIR(dir_info.st_mode):
        raise ConfigurationError("Roles path must be a directory.")
    if _path_exists_no_follow(path) is not None:
        return _read_role_file(path, expected_id=role_id)
    if role_id in _BUILTIN_ROLE_SPECS:
        return copy.deepcopy(_BUILTIN_ROLE_SPECS[role_id])
    raise ConfigurationError("Role not found.")


def save_role(role_def: dict, home: Path | None = None, *, overwrite: bool = True) -> Path:
    """Validate and atomically write a role definition JSON file under ``get_roles_dir(home)``."""
    validated = validate_role_definition(role_def)
    roles_dir, target = _role_file_path(validated["id"], home)

    dir_info = _path_exists_no_follow(roles_dir)
    if dir_info is not None and not stat.S_ISDIR(dir_info.st_mode):
        raise ConfigurationError("Roles path must be a directory.")
    roles_dir.mkdir(parents=True, exist_ok=True)
    _no_links(roles_dir, "Roles directory")

    existing = _path_exists_no_follow(target)
    if existing is not None:
        if not stat.S_ISREG(existing.st_mode):
            raise ConfigurationError("Role file must be a regular, non-symlink file.")
        if not overwrite:
            raise ConfigurationError("Role already exists.")

    tmp = target.with_suffix(target.suffix + ".tmp")
    _no_links(tmp, "Role temporary file")
    tmp_info = _path_exists_no_follow(tmp)
    if tmp_info is not None and not stat.S_ISREG(tmp_info.st_mode):
        raise ConfigurationError("Role temporary file must be a regular, non-symlink file.")

    payload = json.dumps(validated, indent=2, ensure_ascii=False) + "\n"
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(tmp, flags, 0o600)
        try:
            stream = os.fdopen(fd, "w", encoding="utf-8", newline="\n")
        except BaseException:
            with contextlib.suppress(OSError):
                os.close(fd)
            raise
        with stream:
            stream.write(payload)
        tmp.replace(target)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise
    return target


def delete_role(role_id: str, home: Path | None = None) -> Path:
    """Delete a user-saved role file. Built-in roles without user overrides cannot be deleted."""
    validated_id = validate_role_id(role_id)
    roles_dir, target = _role_file_path(validated_id, home)
    dir_info = _path_exists_no_follow(roles_dir)
    if dir_info is not None and not stat.S_ISDIR(dir_info.st_mode):
        raise ConfigurationError("Roles path must be a directory.")
    info = _path_exists_no_follow(target)
    if info is None:
        if validated_id in _BUILTIN_ROLE_SPECS:
            raise ConfigurationError(
                "Built-in roles cannot be deleted unless overridden by a saved role."
            )
        raise ConfigurationError("Role not found.")
    if not stat.S_ISREG(info.st_mode):
        raise ConfigurationError("Role file must be a regular, non-symlink file.")
    target.unlink()
    return target


def compose_council_roles(
    specialist_ids: Sequence[str],
    *,
    home: Path | None = None,
    inline_roles: dict[str, dict] | None = None,
    coordinator_model: str | None = None,
    coordinator_instructions: str | None = None,
) -> dict:
    """Compose 3 distinct specialist roles and the coordinator into council config maps."""
    if isinstance(specialist_ids, (str, bytes, bytearray)) or not isinstance(specialist_ids, Sequence):
        raise ConfigurationError("specialist_ids must be a sequence of exactly 3 specialist role IDs.")

    if len(specialist_ids) != 3:
        raise ConfigurationError(
            f"Council composition requires exactly 3 specialist roles; received {len(specialist_ids)}."
        )

    seen: set[str] = set()
    validated_ids: list[str] = []
    for raw_id in specialist_ids:
        role_id = validate_role_id(raw_id)
        if role_id in seen:
            raise ConfigurationError(
                f"Duplicate specialist role ID {role_id!r}; select 3 distinct specialists."
            )
        seen.add(role_id)
        validated_ids.append(role_id)

    resolved_inline: dict[str, dict] = {}
    if inline_roles is not None:
        inline_map = _role_map(inline_roles, "inline_roles")
        for key, raw_def in inline_map.items():
            if key == "coordinator":
                raise ConfigurationError("inline_roles cannot define coordinator.")
            validated_def = validate_role_definition(raw_def)
            if validated_def["id"] != key:
                raise ConfigurationError("inline_roles key must match role definition id.")
            resolved_inline[key] = validated_def

    resolved_specialists: dict[str, dict] = {}
    for role_id in validated_ids:
        if role_id in resolved_inline:
            resolved_specialists[role_id] = copy.deepcopy(resolved_inline[role_id])
        else:
            resolved_specialists[role_id] = load_role(role_id, home=home)

    coord_model = (
        _model(coordinator_model)
        if coordinator_model is not None
        else DEFAULT_GENERAL_MODELS["coordinator"]
    )
    coord_instructions = (
        _safe_text(coordinator_instructions, "Coordinator instructions", MAX_ROLE_UNITS)
        if coordinator_instructions is not None
        else dict(_GENERAL_ROLES)["coordinator"]
    )

    models = {role_id: role_def["model"] for role_id, role_def in resolved_specialists.items()}
    models["coordinator"] = coord_model

    roles = {role_id: role_def["instructions"] for role_id, role_def in resolved_specialists.items()}
    roles["coordinator"] = coord_instructions

    # Ensure resulting models & roles pass core configuration validation cleanly.
    validate_configuration({"prompt": "probe", "models": models, "roles": roles})

    return {
        "models": models,
        "roles": roles,
        "role_definitions": resolved_specialists,
    }


__all__ = [
    "BUILTIN_ROLES",
    "EVIDENCE_POLICIES",
    "INTERACTION_PERMISSIONS",
    "ITERATION_PARTICIPATIONS",
    "MAX_ROLE_DESCRIPTION_UNITS",
    "MAX_ROLE_NAME_CHARS",
    "REQUIRED_ROLE_KEYS",
    "ROLE_KEYS",
    "compose_council_roles",
    "delete_role",
    "get_roles_dir",
    "list_roles",
    "load_role",
    "save_role",
    "validate_role_definition",
    "validate_role_id",
]
