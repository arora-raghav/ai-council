"""Saved council presets: portable JSON validation, built-in starters, and safe atomic storage.

Presets never store API keys or provider credentials. Validation and path-safety
primitives are reused directly from ``ai_council.config`` and ``ai_council.workspace``.
"""

from __future__ import annotations

import contextlib
import copy
import json
import math
import os
import re
import stat
from pathlib import Path

from .config import (
    _HELPERS,
    DEFAULT_GENERAL_MODELS,
    MAX_ROLE_UNITS,
    REASONING_LEVELS,
    TRANSPORT_MODES,
    ConfigurationError,
    _base_url,
    _check_keys,
    _context_list,
    _helper,
    _is_os_symlink_prefix,
    _json_object,
    _model,
    _read_text_file,
    _role_map,
    _text,
    validate_configuration,
)
from .prompts import ROUNDS
from .workspace import get_home

MAX_DESCRIPTION_CHARS = 400
MAX_CALL_TIMEOUT = 3600.0
MAX_TOTAL_TIMEOUT = 7200.0

_PRESET_NAME_PATTERN = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z", re.ASCII)
_WINDOWS_DEVICE_PATTERN = re.compile(
    r"con|prn|aux|nul|com[1-9]|lpt[1-9]|conin\$|conout\$",
    re.ASCII,
)
_CREDENTIAL_KEY_PATTERN = re.compile(
    r"^(?:api[_-]?key|apikey|access[_-]?token|auth[_-]?token|bearer(?:[_-]?token)?|"
    r"refresh[_-]?token|id[_-]?token|token|secrets?|client[_-]?secret|api[_-]?secret|"
    r"secret[_-]?key|passwords?|passwd|credentials?|private[_-]?keys?|authorization|"
    r"x[_-]?api[_-]?key|.*(?:[_-]|^)(?:api[_-]?key|token|secret|password|passwd|credential|private[_-]?key))$|"
    r"(?:api|private)Key|(?:access|auth|refresh)Token|clientSecret",
    re.IGNORECASE,
)

PRESET_KEYS = frozenset({
    "name",
    "description",
    "models",
    "roles",
    "reasoning",
    "transport",
    "base_url",
    "context_files",
    "intake",
    "advocate",
    "explainer",
    "max_iterations",
    "call_timeout",
    "total_timeout",
})

_BUILTIN_PRESET_SPECS: dict[str, dict] = {
    "architecture-review": {
        "name": "architecture-review",
        "description": "Evaluate system architecture, scalability tradeoffs, failure modes, and incremental rollout.",
        "roles": {
            "analyst": (
                "Analyze architectural options, component boundaries, data flows, scalability, "
                "and operational tradeoffs grounded in the supplied context."
            ),
            "critic": (
                "Challenge hidden coupling, single points of failure, migration hazards, "
                "and unverified capacity or consistency assumptions."
            ),
            "practical": (
                "Assess implementation effort, observability, rollback safety, and the smallest "
                "reversible next step to validate the architecture."
            ),
            "coordinator": (
                "Synthesize specialist analyses into a clear architecture decision with explicit "
                "tradeoffs, unresolved risks, and a concrete validation plan."
            ),
        },
        "reasoning": "auto",
        "intake": True,
        "advocate": True,
        "explainer": True,
    },
    "security-review": {
        "name": "security-review",
        "description": "Review threat models, trust boundaries, authn/authz invariants, and concrete mitigations.",
        "roles": {
            "analyst": (
                "Map trust boundaries, attack surface, authentication, authorization, input "
                "validation, and sensitive data handling in the supplied design or code."
            ),
            "critic": (
                "Identify concrete abuse cases, privilege-escalation paths, fail-open behavior, "
                "injection or parsing risks, and missing security controls."
            ),
            "practical": (
                "Recommend least-privilege, defense-in-depth mitigations, audit logging, and "
                "verifiable security tests without breaking legitimate workflows."
            ),
            "coordinator": (
                "Prioritize findings by exploitability and impact, resolve disagreements, and "
                "deliver an actionable security hardening and verification plan."
            ),
        },
        "reasoning": "high",
        "intake": True,
        "advocate": True,
        "explainer": True,
    },
    "code-review": {
        "name": "code-review",
        "description": "Inspect code changes for correctness, edge cases, maintainability, and test coverage.",
        "roles": {
            "analyst": (
                "Examine correctness, state transitions, API contracts, concurrency invariants, "
                "and adherence to surrounding codebase conventions."
            ),
            "critic": (
                "Find edge-case bugs, error-handling gaps, resource leaks, performance "
                "regressions, and missing negative tests."
            ),
            "practical": (
                "Assess clarity, backward compatibility, minimal-diff simplifications, and the "
                "exact unit or integration tests needed before merge."
            ),
            "coordinator": (
                "Produce a clear code-review verdict distinguishing blocking defects from "
                "optional improvements, grounded in cited lines."
            ),
        },
        "reasoning": "medium",
        "intake": True,
        "advocate": True,
        "explainer": True,
    },
    "product-decision": {
        "name": "product-decision",
        "description": "Weigh product options against user outcomes, opportunity cost, adoption risk, and MVP scope.",
        "roles": {
            "analyst": (
                "Compare product alternatives by user value, strategic alignment, measurable "
                "outcomes, and opportunity cost."
            ),
            "critic": (
                "Challenge demand assumptions, adoption friction, cannibalization risks, edge "
                "user cohorts, and irreversible commitments."
            ),
            "practical": (
                "Define the smallest testable slice, delivery sequencing, success metrics, "
                "and reversible experiment plan."
            ),
            "coordinator": (
                "Synthesize a decision memo stating what to build or defer, key tradeoffs, "
                "open uncertainties, and how to validate with users."
            ),
        },
        "reasoning": "auto",
        "intake": True,
        "advocate": True,
        "explainer": True,
    },
    "accessibility-review": {
        "name": "accessibility-review",
        "description": "Audit UI flows for WCAG 2.2 AA conformance, keyboard navigation, and assistive-tech usability.",
        "roles": {
            "analyst": (
                "Evaluate semantic structure, keyboard operability, focus management, labeling, "
                "contrast, and WCAG 2.2 AA criteria."
            ),
            "critic": (
                "Identify screen-reader traps, missing live-region announcements, motion or "
                "cognitive barriers, and custom-widget ARIA pitfalls."
            ),
            "practical": (
                "Recommend native HTML/ARIA fixes, low-friction UI adjustments, and automated "
                "plus manual assistive-technology verification steps."
            ),
            "coordinator": (
                "Prioritize accessibility remediations by user impact with clear implementation "
                "guidance and verification checks."
            ),
        },
        "reasoning": "medium",
        "intake": True,
        "advocate": True,
        "explainer": True,
    },
    "privacy-review": {
        "name": "privacy-review",
        "description": "Assess data minimization, retention, leakage risks, user consent, and privacy controls.",
        "roles": {
            "analyst": (
                "Trace personal or sensitive data collection, purpose limitation, retention, "
                "access paths, and third-party sharing."
            ),
            "critic": (
                "Uncover accidental logging or telemetry leakage, re-identification vectors, "
                "shadow copies, over-collection, and deletion gaps."
            ),
            "practical": (
                "Propose data minimization, encryption or pseudonymization, retention "
                "enforcement, and verifiable deletion or consent controls."
            ),
            "coordinator": (
                "Deliver a privacy impact summary with prioritized engineering controls, "
                "residual risks, and validation steps."
            ),
        },
        "reasoning": "high",
        "intake": True,
        "advocate": True,
        "explainer": True,
    },
}

BUILTIN_PRESETS: dict[str, dict] = copy.deepcopy(_BUILTIN_PRESET_SPECS)


def get_presets_dir(home: Path | None = None) -> Path:
    """Return the local presets storage directory for ``home`` or the workspace home."""
    if home is not None:
        base = Path(home)
        if ".." in base.parts:
            raise ConfigurationError("Presets home directory must not use parent traversal.")
    else:
        base = get_home()
    return base / "presets"


def validate_preset_name(name: object) -> str:
    """Validate a portable ASCII preset slug, rejecting traversal and Windows device names."""
    if not isinstance(name, str) or not name:
        raise ConfigurationError(
            "Preset name must be a nonempty ASCII slug matching [a-z0-9][a-z0-9_-]{0,63}."
        )
    if ".." in name or "/" in name or "\\" in name:
        raise ConfigurationError("Preset name must not contain path separators or parent traversal.")
    if not _PRESET_NAME_PATTERN.fullmatch(name):
        raise ConfigurationError(
            "Preset name must match [a-z0-9][a-z0-9_-]{0,63} using lowercase ASCII letters and digits."
        )
    stem = name.split(".", 1)[0].rstrip(" ")
    if _WINDOWS_DEVICE_PATTERN.fullmatch(stem):
        raise ConfigurationError("Preset name cannot be a reserved Windows device name.")
    return name


def _reject_credential_keys(value: object, *, check_nested_dicts: bool = True) -> None:
    if not isinstance(value, dict):
        return
    for key, item in value.items():
        if isinstance(key, str) and _CREDENTIAL_KEY_PATTERN.search(key):
            raise ConfigurationError("Presets cannot store API keys, tokens, or credential-like fields.")
        if check_nested_dicts and isinstance(item, dict):
            _reject_credential_keys(item, check_nested_dicts=True)


def _validate_max_iterations(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 3:
        raise ConfigurationError("max_iterations must be an integer between 1 and 3.")
    return value


def _validate_timeout(value: object, label: str, upper_bound: float) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
        or value > upper_bound
    ):
        raise ConfigurationError(f"{label} must be a positive finite number <= {int(upper_bound)}.")
    return float(value)


def _no_links(path: Path, label: str = "Preset path") -> None:
    """Reject symlinks and Windows reparse points on existing ancestors/target."""
    if ".." in path.parts:
        raise ConfigurationError(f"{label} must not use parent traversal.")
    abs_path = path.absolute()
    for part in reversed((abs_path, *abs_path.parents)):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            raise ConfigurationError(f"{label} could not be accessed safely.") from None
        if getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
            raise ConfigurationError(f"{label} must not use symbolic links or reparse points.")
        if stat.S_ISLNK(info.st_mode):
            if os.name != "nt" and part != abs_path and _is_os_symlink_prefix(part):
                continue
            raise ConfigurationError(f"{label} must not use symbolic links or reparse points.")


def _preset_file_path(name: str, home: Path | None = None) -> tuple[Path, Path]:
    slug = validate_preset_name(name)
    presets_dir = get_presets_dir(home)
    _no_links(presets_dir, "Presets directory")
    path = presets_dir / f"{slug}.json"
    _no_links(path, "Preset file")
    return presets_dir, path


def validate_preset(value: object) -> dict:
    """Validate and normalize a portable council preset object."""
    if not isinstance(value, dict):
        raise ConfigurationError("Preset must be a JSON object.")
    _reject_credential_keys(value)
    _check_keys(value, PRESET_KEYS, "Preset")

    normalized: dict = {"name": validate_preset_name(value.get("name"))}

    if "description" in value:
        desc = _text(value["description"], "Preset description", MAX_DESCRIPTION_CHARS)
        if "\x7f" in desc:
            raise ConfigurationError("Preset description contains unsupported control characters.")
        normalized["description"] = desc

    for key in ("models", "roles"):
        if key in value and not isinstance(value[key], dict):
            raise ConfigurationError(f"{key} must be an object keyed by role ID.")
    models = _role_map(value["models"], "models") if "models" in value else {}
    roles = _role_map(value["roles"], "roles") if "roles" in value else {}

    builtin_roles = set(DEFAULT_GENERAL_MODELS)
    if (set(models) | set(roles)) - builtin_roles:
        if len(models) != 4 or "coordinator" not in models:
            raise ConfigurationError(
                "Custom role IDs require a full models object with exactly three "
                "specialists and coordinator."
            )
        specialists = set(models) - {"coordinator"}
        if set(roles) - set(models) or not specialists.issubset(roles):
            raise ConfigurationError(
                "Custom roles require instructions for every specialist, with no "
                "roles outside models; coordinator instructions may be omitted."
            )

    if "models" in value:
        normalized["models"] = {role: _model(model) for role, model in models.items()}
    if "roles" in value:
        normalized["roles"] = {
            role: _text(instructions, "Role instructions", MAX_ROLE_UNITS)
            for role, instructions in roles.items()
        }

    if "context_files" in value:
        normalized["context_files"] = _context_list(value["context_files"])

    if "reasoning" in value:
        level = value["reasoning"]
        if not isinstance(level, str) or level not in ("auto", *REASONING_LEVELS):
            raise ConfigurationError("reasoning must be auto, low, medium or high.")
        normalized["reasoning"] = level

    if "transport" in value:
        transport = value["transport"]
        if not isinstance(transport, str) or transport not in TRANSPORT_MODES:
            raise ConfigurationError("transport must be api or amp.")
        normalized["transport"] = transport

    if "base_url" in value:
        normalized["base_url"] = _base_url(value["base_url"])

    for helper_name in _HELPERS:
        if helper_name in value:
            raw_helper = value[helper_name]
            validated_helper = _helper(helper_name, raw_helper)
            if raw_helper is False:
                normalized[helper_name] = False
            elif raw_helper is True:
                normalized[helper_name] = True
            else:
                # Preserve only explicitly authored helper keys after validation.
                assert validated_helper is not None
                normalized[helper_name] = {k: validated_helper[k] for k in raw_helper}

    if "max_iterations" in value:
        normalized["max_iterations"] = _validate_max_iterations(value["max_iterations"])
    if "call_timeout" in value:
        normalized["call_timeout"] = _validate_timeout(value["call_timeout"], "call_timeout", MAX_CALL_TIMEOUT)
    if "total_timeout" in value:
        normalized["total_timeout"] = _validate_timeout(value["total_timeout"], "total_timeout", MAX_TOTAL_TIMEOUT)

    # Cross-validate config-layer semantics (e.g. reasoning=auto requires intake,
    # advocate/explainer require reasoning) against validate_configuration.
    config_probe: dict = {"prompt": "Preset validation probe."}
    for key in (
        "models",
        "roles",
        "context_files",
        "reasoning",
        "transport",
        "base_url",
        *_HELPERS,
    ):
        if key in normalized:
            config_probe[key] = copy.deepcopy(normalized[key])
    validate_configuration(config_probe)

    if "reasoning" in normalized and "max_iterations" in normalized:
        level = normalized["reasoning"]
        if level in ROUNDS and ROUNDS[level] > normalized["max_iterations"]:
            raise ConfigurationError(
                f"Reasoning level {level} needs {ROUNDS[level]} rounds, more than "
                f"max_iterations {normalized['max_iterations']}."
            )

    return normalized


def _read_preset_file(path: Path, expected_name: str | None = None) -> dict:
    text = _read_text_file(path, "Preset file")
    try:
        raw = json.loads(text, object_pairs_hook=_json_object)
    except ConfigurationError:
        raise
    except (ValueError, RecursionError):
        raise ConfigurationError("Preset file must contain valid JSON; check its syntax.") from None
    validated = validate_preset(raw)
    if expected_name is not None and validated["name"] != expected_name:
        raise ConfigurationError("Preset name inside file must match preset filename.")
    return validated


def _path_exists_no_follow(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def list_presets(home: Path | None = None) -> list[dict]:
    """Return built-in starter presets and user-saved presets, flagged with ``builtin``."""
    presets_dir = get_presets_dir(home)
    _no_links(presets_dir, "Presets directory")

    user_presets: dict[str, dict] = {}
    dir_info = _path_exists_no_follow(presets_dir)
    if dir_info is not None:
        if not stat.S_ISDIR(dir_info.st_mode):
            raise ConfigurationError("Presets path must be a directory.")
        for entry in sorted(presets_dir.iterdir(), key=lambda p: p.name):
            if entry.name.endswith(".json.tmp"):
                continue
            entry_info = _path_exists_no_follow(entry)
            if entry_info is None:
                continue
            if stat.S_ISLNK(entry_info.st_mode) or (
                getattr(entry_info, "st_file_attributes", 0)
                & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
            ):
                raise ConfigurationError("Preset file must not use symbolic links or reparse points.")
            if entry.suffix != ".json":
                continue
            slug = validate_preset_name(entry.stem)
            loaded = _read_preset_file(entry, expected_name=slug)
            user_presets[slug] = loaded

    items: list[dict] = []
    all_names = sorted(set(_BUILTIN_PRESET_SPECS) | set(user_presets))
    for name in all_names:
        if name in user_presets:
            items.append({**copy.deepcopy(user_presets[name]), "builtin": False})
        else:
            items.append({**copy.deepcopy(_BUILTIN_PRESET_SPECS[name]), "builtin": True})
    return items


def load_preset(name: str, home: Path | None = None) -> dict:
    """Load a user-saved preset by slug, falling back to built-in starter presets."""
    presets_dir, path = _preset_file_path(name, home)
    dir_info = _path_exists_no_follow(presets_dir)
    if dir_info is not None and not stat.S_ISDIR(dir_info.st_mode):
        raise ConfigurationError("Presets path must be a directory.")
    if _path_exists_no_follow(path) is not None:
        return _read_preset_file(path, expected_name=name)
    if name in _BUILTIN_PRESET_SPECS:
        return copy.deepcopy(_BUILTIN_PRESET_SPECS[name])
    raise ConfigurationError("Preset not found.")


def save_preset(preset: dict, home: Path | None = None, *, overwrite: bool = True) -> Path:
    """Validate and atomically write a preset JSON file under ``get_presets_dir(home)``."""
    validated = validate_preset(preset)
    presets_dir, target = _preset_file_path(validated["name"], home)

    dir_info = _path_exists_no_follow(presets_dir)
    if dir_info is not None and not stat.S_ISDIR(dir_info.st_mode):
        raise ConfigurationError("Presets path must be a directory.")
    presets_dir.mkdir(parents=True, exist_ok=True)
    _no_links(presets_dir, "Presets directory")

    existing = _path_exists_no_follow(target)
    if existing is not None:
        if not stat.S_ISREG(existing.st_mode):
            raise ConfigurationError("Preset file must be a regular, non-symlink file.")
        if not overwrite:
            raise ConfigurationError("Preset already exists.")

    tmp = target.with_suffix(target.suffix + ".tmp")
    _no_links(tmp, "Preset temporary file")
    tmp_info = _path_exists_no_follow(tmp)
    if tmp_info is not None and not stat.S_ISREG(tmp_info.st_mode):
        raise ConfigurationError("Preset temporary file must be a regular, non-symlink file.")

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


def duplicate_preset(
    source_name: str,
    target_name: str,
    home: Path | None = None,
    *,
    overwrite: bool = False,
) -> Path:
    """Copy an existing built-in or user preset to a new preset slug."""
    source_slug = validate_preset_name(source_name)
    target_slug = validate_preset_name(target_name)
    if source_slug == target_slug:
        raise ConfigurationError("Target preset name must differ from source preset name.")
    if target_slug in _BUILTIN_PRESET_SPECS and not overwrite:
        raise ConfigurationError("Preset already exists as a built-in preset; pass overwrite=True to override.")
    source = load_preset(source_slug, home=home)
    duplicated = {**source, "name": target_slug}
    return save_preset(duplicated, home=home, overwrite=overwrite)


def delete_preset(name: str, home: Path | None = None) -> Path:
    """Delete a user-saved preset file. Built-in presets without user overrides cannot be deleted."""
    slug = validate_preset_name(name)
    presets_dir, target = _preset_file_path(slug, home)
    dir_info = _path_exists_no_follow(presets_dir)
    if dir_info is not None and not stat.S_ISDIR(dir_info.st_mode):
        raise ConfigurationError("Presets path must be a directory.")
    info = _path_exists_no_follow(target)
    if info is None:
        if slug in _BUILTIN_PRESET_SPECS:
            raise ConfigurationError("Built-in presets cannot be deleted unless overridden by a saved preset.")
        raise ConfigurationError("Preset not found.")
    if not stat.S_ISREG(info.st_mode):
        raise ConfigurationError("Preset file must be a regular, non-symlink file.")
    target.unlink()
    return target


def apply_preset(
    preset: str | dict,
    *,
    prompt: str,
    home: Path | None = None,
    model_overrides: list[str] | None = None,
    context_files: list[str] | None = None,
    intake: bool | None = None,
    reasoning: str | None = None,
    transport: str | None = None,
    base_url: str | None = None,
    max_iterations: int | None = None,
    call_timeout: float | None = None,
    total_timeout: float | None = None,
    run_defaults: bool = False,
) -> dict:
    """Merge a preset with explicit overrides and return validated configuration + runtime overrides."""
    resolved_preset = load_preset(preset, home=home) if isinstance(preset, str) else validate_preset(preset)

    value: dict = {"prompt": prompt}
    for key in (
        "models",
        "roles",
        "context_files",
        "reasoning",
        "transport",
        "base_url",
        *_HELPERS,
    ):
        if key in resolved_preset:
            value[key] = copy.deepcopy(resolved_preset[key])

    if context_files is not None:
        value["context_files"] = _context_list(context_files)
    if intake is False:
        value["intake"] = False
    elif intake is True:
        value.setdefault("intake", True)
    if reasoning is not None:
        value["reasoning"] = reasoning
    if transport is not None:
        value["transport"] = transport
    if base_url is not None:
        value["base_url"] = base_url
    if run_defaults:
        value.setdefault("advocate", True)
        value.setdefault("explainer", True)
        value.setdefault("reasoning", "auto" if value.get("intake", False) is not False else "medium")

    normalized = validate_configuration(value)

    if model_overrides is not None:
        if not isinstance(model_overrides, list):
            raise ConfigurationError("model_overrides must be a list of role=provider/model strings.")
        seen: set[str] = set()
        for override in model_overrides:
            if not isinstance(override, str) or override.count("=") != 1:
                raise ConfigurationError("Each model override must use role=provider/model syntax.")
            role, model = override.split("=", 1)
            target = normalized.get(role) if role in _HELPERS else normalized["models"]
            if target is None:
                raise ConfigurationError(
                    f"Model override names {role}, but {role} is disabled for this run."
                )
            key = "model" if role in _HELPERS else role
            if key not in target:
                raise ConfigurationError("Model override names an unknown role; select a configured role ID.")
            if role in seen:
                raise ConfigurationError("Duplicate model override; supply each role only once.")
            seen.add(role)
            target[key] = _model(model)
        normalized = validate_configuration(normalized)

    effective_max_iterations = (
        _validate_max_iterations(max_iterations)
        if max_iterations is not None
        else resolved_preset.get("max_iterations")
    )
    if (
        effective_max_iterations is not None
        and "reasoning" in normalized
        and normalized["reasoning"] in ROUNDS
        and ROUNDS[normalized["reasoning"]] > effective_max_iterations
    ):
        raise ConfigurationError(
            f"Reasoning level {normalized['reasoning']} needs {ROUNDS[normalized['reasoning']]} rounds, "
            f"more than max_iterations {effective_max_iterations}."
        )

    effective_call_timeout = (
        _validate_timeout(call_timeout, "call_timeout", MAX_CALL_TIMEOUT)
        if call_timeout is not None
        else resolved_preset.get("call_timeout")
    )
    effective_total_timeout = (
        _validate_timeout(total_timeout, "total_timeout", MAX_TOTAL_TIMEOUT)
        if total_timeout is not None
        else resolved_preset.get("total_timeout")
    )

    return {
        "preset": resolved_preset["name"],
        "configuration": normalized,
        "max_iterations": effective_max_iterations,
        "call_timeout": effective_call_timeout,
        "total_timeout": effective_total_timeout,
    }


__all__ = [
    "BUILTIN_PRESETS",
    "MAX_CALL_TIMEOUT",
    "MAX_DESCRIPTION_CHARS",
    "MAX_TOTAL_TIMEOUT",
    "PRESET_KEYS",
    "apply_preset",
    "delete_preset",
    "duplicate_preset",
    "get_presets_dir",
    "list_presets",
    "load_preset",
    "save_preset",
    "validate_preset",
    "validate_preset_name",
]
