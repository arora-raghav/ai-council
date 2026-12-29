"""Explicit local batch and scheduled multi-target council reviews.

Zero runtime dependencies beyond the standard library and existing ``ai_council``
modules. Batch specifications and schedule metadata live in local JSON files
under ``get_home() / "schedules"`` (or a caller-supplied path) with no remote
daemon or background network service.
"""

from __future__ import annotations

import contextlib
import copy
import inspect
import json
import os
import re
import stat
import uuid
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from urllib.parse import quote

from .config import (
    _HELPERS,
    _NORMALIZED_KEYS,
    MAX_PROMPT_UNITS,
    ConfigurationError,
    _check_keys,
    _read_text_file,
    _secret_named,
    resolve_configuration,
    validate_configuration,
)
from .git_diff import build_git_context_pack
from .ledger import _local_file, save_json, uncertain_operations
from .orchestrator import run_council
from .presets import (
    _CREDENTIAL_KEY_PATTERN,
    MAX_CALL_TIMEOUT,
    MAX_TOTAL_TIMEOUT,
    _no_links,
    _path_exists_no_follow,
    _validate_max_iterations,
    _validate_timeout,
    apply_preset,
    validate_preset_name,
)
from .prompts import ROUNDS
from .report_md import _clean, _md_code, _md_inline
from .source_pack import SourcePackError, _absolute_path, build_context_pack
from .transports import build_transport
from .workspace import current_origin, get_home

BATCH_FORMAT = "ai-council-batch-v1"
_MAX_NAME_LEN = 128
_MAX_GIT_REF_LEN = 256
_MAX_DIFF_PROMPT_CHARS = 8_000

_TARGET_ID_PATTERN = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z", re.ASCII)
_WINDOWS_DEVICE_PATTERN = re.compile(
    r"con|prn|aux|nul|com[1-9]|lpt[1-9]|conin\$|conout\$",
    re.ASCII,
)
_GIT_REF_PATTERN = re.compile(r"[^\s\x00-\x1f\x7f\\:?*\[\]~^]{1,256}\Z")
_SECRET_SCRUB_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._-]{8,}\b", re.IGNORECASE),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(
        r"\b(?:api[_-]?key|access[_-]?token|auth[_-]?token|secret|password)\s*[:=]\s*[^\s,;\"']{6,}",
        re.IGNORECASE,
    ),
)

_SPEC_KEYS = frozenset({"version", "name", "description", "targets", "schedule"})
_SCHEDULE_KEYS = frozenset({"enabled", "interval_minutes", "cron_hint", "last_run_at"})
_TARGET_KEYS = frozenset({
    "id",
    "enabled",
    "prompt",
    "prompt_file",
    "preset",
    "config",
    "configuration",
    "repo",
    "context_files",
    "git_base",
    "git_head",
    "models",
    "roles",
    "intake",
    "advocate",
    "explainer",
    "reasoning",
    "transport",
    "base_url",
    "max_iterations",
    "call_timeout",
    "total_timeout",
    "previous_run_dir",
})
_CONFIG_OVERRIDE_KEYS = frozenset({
    "prompt",
    "models",
    "roles",
    "context_files",
    "intake",
    "advocate",
    "explainer",
    "reasoning",
    "transport",
    "base_url",
})


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _scrub(text: str) -> str:
    cleaned = _clean(text)
    for pattern in _SECRET_SCRUB_PATTERNS:
        cleaned = pattern.sub("[REDACTED]", cleaned)
    return cleaned


def _safe_error_text(exc: BaseException) -> str:
    if isinstance(
        exc,
        (
            ConfigurationError,
            SourcePackError,
            ValueError,
            OSError,
            TimeoutError,
            RuntimeError,
        ),
    ):
        detail = _scrub(str(exc))
        return detail or type(exc).__name__
    return type(exc).__name__


def _json_object(pairs: list[tuple[str, object]]) -> dict:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ConfigurationError("Batch file has duplicate JSON keys; keep each key once.")
        result[key] = value
    return result


def _reject_credential_keys_recursive(value: object) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str) and _CREDENTIAL_KEY_PATTERN.search(key):
                raise ConfigurationError(
                    "Batch specs and schedules cannot store API keys, tokens, or credential-like fields."
                )
            _reject_credential_keys_recursive(item)
    elif isinstance(value, list):
        for item in value:
            _reject_credential_keys_recursive(item)


def _plain_line(value: object, label: str, max_len: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigurationError(f"{label} must be a nonempty string.")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ConfigurationError(f"{label} contains unsupported control characters.")
    stripped = value.strip()
    if len(stripped) > max_len:
        raise ConfigurationError(f"{label} exceeds {max_len} characters.")
    return stripped


def _validate_local_path(value: object, label: str, *, allow_missing: bool = True) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigurationError(f"{label} must be a nonempty path string.")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ConfigurationError(f"{label} contains unsupported control characters.")
    raw = Path(value)
    if ".." in raw.parts:
        raise ConfigurationError(f"{label} must not use parent traversal.")
    if _secret_named(raw) or _secret_named(raw.absolute()):
        raise ConfigurationError(f"{label} cannot select secret-named files or directories.")
    _no_links(raw.absolute(), label)
    if not allow_missing and not raw.exists():
        raise ConfigurationError(f"{label} does not exist.")
    return value


def _validate_context_paths(value: object) -> list[str]:
    if not isinstance(value, list):
        raise ConfigurationError("context_files must be a list of nonempty relative path strings.")
    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        if (
            not isinstance(item, str)
            or not item.strip()
            or any(ord(char) < 32 or ord(char) == 127 for char in item)
        ):
            raise ConfigurationError("context_files must be a list of nonempty relative path strings.")
        if "\\" in item or ":" in item:
            raise ConfigurationError("context_files must use canonical forward-slash relative paths.")
        posix = PurePosixPath(item)
        if posix.is_absolute() or Path(item).is_absolute() or ".." in posix.parts or ".." in Path(item).parts:
            raise ConfigurationError("context_files must be relative paths without parent traversal.")
        if _secret_named(Path(item)):
            raise ConfigurationError("context_files cannot select secret-named files or directories.")
        folded = item.casefold()
        if folded in seen:
            raise ConfigurationError("context_files must not contain duplicate paths.")
        seen.add(folded)
        result.append(item)
    return result


def _validate_git_ref(value: object, label: str, *, allow_worktree: bool = False) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigurationError(f"{label} must be a nonempty git ref string.")
    ref = value.strip()
    if allow_worktree and ref == "WORKTREE":
        return ref
    if (
        len(ref) > _MAX_GIT_REF_LEN
        or ref.startswith(("-", "/"))
        or ref.endswith(("/", ".", ".lock"))
        or "//" in ref
        or ".." in ref
        or "@{" in ref
        or not _GIT_REF_PATTERN.fullmatch(ref)
    ):
        raise ConfigurationError(f"{label} is not a safe git ref.")
    return ref


def _positive_timeout(value: object, label: str, *, upper_bound: float) -> float:
    return _validate_timeout(value, label, upper_bound)


def _parse_iso_time(value: object, label: str) -> str:
    text = _plain_line(value, label, 64)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise ConfigurationError(f"{label} must be a valid ISO-8601 timestamp.") from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).isoformat(timespec="seconds")


def _write_text_atomic_nofollow(
    path: Path,
    text: str,
    *,
    mode: int = 0o600,
    label: str = "Batch file",
    overwrite: bool = True,
) -> Path:
    """Atomically write ``text`` to ``path`` using ``O_NOFOLLOW`` and symlink checks."""
    if ".." in path.parts:
        raise ConfigurationError(f"{label} must not use parent traversal.")
    parent = path.parent
    _no_links(parent, f"{label} directory")
    dir_info = _path_exists_no_follow(parent)
    if dir_info is not None and not stat.S_ISDIR(dir_info.st_mode):
        raise ConfigurationError(f"{label} directory path must be a directory.")
    parent.mkdir(parents=True, exist_ok=True)
    _no_links(parent, f"{label} directory")

    _no_links(path, label)
    existing = _path_exists_no_follow(path)
    if existing is not None:
        if not stat.S_ISREG(existing.st_mode):
            raise ConfigurationError(f"{label} must be a regular, non-symlink file.")
        if not overwrite:
            raise ConfigurationError(f"{label} already exists.")

    tmp = path.with_name(path.name + ".tmp")
    _no_links(tmp, f"{label} temporary file")
    tmp_info = _path_exists_no_follow(tmp)
    if tmp_info is not None and not stat.S_ISREG(tmp_info.st_mode):
        raise ConfigurationError(f"{label} temporary file must be a regular, non-symlink file.")

    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(tmp, flags, mode)
        try:
            stream = os.fdopen(fd, "w", encoding="utf-8", newline="\n")
        except BaseException:
            with contextlib.suppress(OSError):
                os.close(fd)
            raise
        with stream:
            stream.write(text)
        tmp.replace(path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise
    return path


def _write_json_atomic_nofollow(
    path: Path,
    payload: dict,
    *,
    mode: int = 0o600,
    label: str = "Batch file",
    overwrite: bool = True,
) -> Path:
    text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    return _write_text_atomic_nofollow(path, text, mode=mode, label=label, overwrite=overwrite)


def get_schedules_dir(home: Path | None = None) -> Path:
    """Return the local directory storing explicit batch/schedule JSON configs."""
    if home is not None:
        base = Path(home)
        if ".." in base.parts:
            raise ConfigurationError("Schedules home directory must not use parent traversal.")
    else:
        base = get_home()
    return base / "schedules"


def validate_schedule_name(name: object) -> str:
    """Validate a safe ASCII schedule slug, rejecting traversal and Windows device names."""
    if not isinstance(name, str) or not name:
        raise ConfigurationError(
            "Schedule name must be a nonempty ASCII slug matching [a-z0-9][a-z0-9_-]{0,63}."
        )
    if ".." in name or "/" in name or "\\" in name:
        raise ConfigurationError("Schedule name must not contain path separators or parent traversal.")
    if not _TARGET_ID_PATTERN.fullmatch(name):
        raise ConfigurationError(
            "Schedule name must match [a-z0-9][a-z0-9_-]{0,63} using lowercase ASCII letters and digits."
        )
    stem = name.split(".", 1)[0].rstrip(" ")
    if _WINDOWS_DEVICE_PATTERN.fullmatch(stem):
        raise ConfigurationError("Schedule name cannot be a reserved Windows device name.")
    return name


def validate_schedule(value: object) -> dict:
    """Validate and normalize optional local schedule metadata (opt-in only)."""
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise ConfigurationError("schedule must be a JSON object.")
    _reject_credential_keys_recursive(value)
    _check_keys(value, _SCHEDULE_KEYS, "schedule")

    enabled = value.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ConfigurationError("schedule.enabled must be a boolean.")

    interval = value.get("interval_minutes")
    if interval is not None and (
        isinstance(interval, bool) or not isinstance(interval, int) or interval < 1 or interval > 525_600
    ):
        raise ConfigurationError("schedule.interval_minutes must be an integer between 1 and 525600.")

    cron_hint = value.get("cron_hint")
    if cron_hint is not None:
        cron_hint = _plain_line(cron_hint, "schedule.cron_hint", _MAX_NAME_LEN)

    last_run_at = value.get("last_run_at")
    if last_run_at is not None:
        last_run_at = _parse_iso_time(last_run_at, "schedule.last_run_at")

    return {
        "enabled": enabled,
        "interval_minutes": interval,
        "cron_hint": cron_hint,
        "last_run_at": last_run_at,
    }


def _merge_config_overrides(base: dict, target: dict) -> dict:
    merged_cfg = copy.deepcopy(base)
    for key in _CONFIG_OVERRIDE_KEYS:
        if key not in target:
            continue
        if key in ("models", "roles") and isinstance(target[key], dict) and isinstance(merged_cfg.get(key), dict):
            combined = dict(merged_cfg[key])
            combined.update(target[key])
            merged_cfg[key] = combined
        elif key == "context_files":
            merged_cfg[key] = _validate_context_paths(target[key])
        else:
            merged_cfg[key] = copy.deepcopy(target[key])
    if "context_files" in merged_cfg:
        merged_cfg["context_files"] = _validate_context_paths(merged_cfg["context_files"])
    return validate_configuration(merged_cfg)


def _resolve_target_configuration(
    target: dict,
    *,
    home: Path | None = None,
) -> tuple[dict, str | None, dict[str, object]]:
    """Resolve target config via ``config.resolve_configuration`` / ``presets.apply_preset``."""
    if "prompt" in target and "prompt_file" in target:
        raise ConfigurationError("Target cannot specify both prompt and prompt_file.")

    if "configuration" in target and isinstance(target["configuration"], dict):
        # Allow idempotent re-validation of an already-normalized batch spec.
        validated_existing = validate_configuration(target["configuration"])
        preset_name = target.get("preset")
        if preset_name is not None:
            preset_name = validate_preset_name(preset_name)
        return validated_existing, preset_name, {}

    prompt_path = (
        Path(_validate_local_path(target["prompt_file"], "target.prompt_file"))
        if "prompt_file" in target
        else None
    )
    prompt_text = target.get("prompt")
    if prompt_path is not None:
        resolved_prompt = _read_text_file(prompt_path, "Prompt file")
    elif prompt_text is not None:
        if not isinstance(prompt_text, str) or not prompt_text.strip():
            raise ConfigurationError("prompt must be a nonempty string.")
        resolved_prompt = prompt_text
    else:
        resolved_prompt = None

    preset_name: str | None = None
    preset_runtime: dict[str, object] = {}

    if "preset" in target and target["preset"] is not None:
        if "config" in target:
            raise ConfigurationError("Target cannot specify both preset and config.")
        preset_name = validate_preset_name(target["preset"])
        if resolved_prompt is None:
            raise ConfigurationError("Target with preset must include a nonempty prompt or prompt_file.")

        if "context_files" in target:
            _validate_context_paths(target["context_files"])
        if "intake" in target and not isinstance(target["intake"], bool) and not isinstance(target["intake"], dict):
            raise ConfigurationError("intake must be true, false or an object with model and instructions.")

        intake_flag: bool | None = target["intake"] if isinstance(target.get("intake"), bool) else None
        applied = apply_preset(
            preset_name,
            prompt=resolved_prompt,
            home=home,
            context_files=target.get("context_files"),
            intake=intake_flag,
            reasoning=target.get("reasoning"),
            transport=target.get("transport"),
            base_url=target.get("base_url"),
            max_iterations=target.get("max_iterations"),
            call_timeout=target.get("call_timeout"),
            total_timeout=target.get("total_timeout"),
        )
        preset_runtime = {
            "max_iterations": applied["max_iterations"],
            "call_timeout": applied["call_timeout"],
            "total_timeout": applied["total_timeout"],
        }
        base_cfg = applied["configuration"]
        # Apply helper dict overrides or model/role overrides cleanly on top of preset output.
        if any(k in target for k in ("models", "roles", "advocate", "explainer")) or isinstance(
            target.get("intake"), dict
        ):
            base_cfg = _merge_config_overrides(base_cfg, target)
        return base_cfg, preset_name, preset_runtime

    if "config" in target:
        raw_cfg = target["config"]
        if isinstance(raw_cfg, dict):
            _check_keys(raw_cfg, _NORMALIZED_KEYS, "target.config")
            base_cfg = copy.deepcopy(raw_cfg)
            if prompt_path is not None and "prompt" not in base_cfg:
                base_cfg["prompt"] = resolved_prompt
            return _merge_config_overrides(base_cfg, target), None, {}
        if isinstance(raw_cfg, str):
            cfg_path = Path(_validate_local_path(raw_cfg, "target.config"))
            intake_flag = target["intake"] if isinstance(target.get("intake"), bool) else None
            base_cfg = resolve_configuration(
                cfg_path,
                prompt=prompt_text if isinstance(prompt_text, str) else None,
                prompt_file=prompt_path,
                context_files=_validate_context_paths(target["context_files"])
                if "context_files" in target
                else None,
                intake=intake_flag,
                reasoning=target.get("reasoning"),
                transport=target.get("transport"),
                base_url=target.get("base_url"),
            )
            if any(k in target for k in ("models", "roles", "advocate", "explainer")) or isinstance(
                target.get("intake"), dict
            ):
                base_cfg = _merge_config_overrides(base_cfg, target)
            return base_cfg, None, {}
        raise ConfigurationError("target.config must be a JSON object or path string.")

    # Direct target specification without preset or config file: validate via config.resolve_configuration.
    intake_flag = target["intake"] if isinstance(target.get("intake"), bool) else None
    base_cfg = resolve_configuration(
        prompt=prompt_text,
        prompt_file=prompt_path,
        context_files=_validate_context_paths(target["context_files"]) if "context_files" in target else None,
        intake=intake_flag,
        reasoning=target.get("reasoning"),
        transport=target.get("transport"),
        base_url=target.get("base_url"),
    )
    if any(k in target for k in ("models", "roles", "advocate", "explainer")) or isinstance(
        target.get("intake"), dict
    ):
        base_cfg = _merge_config_overrides(base_cfg, target)
    return base_cfg, None, {}


def _validate_target(target: object, seen_ids: set[str], *, home: Path | None = None) -> dict:
    if not isinstance(target, dict):
        raise ConfigurationError("Each batch target must be a JSON object.")
    _reject_credential_keys_recursive(target)
    _check_keys(target, _TARGET_KEYS, "batch target")

    target_id = target.get("id")
    if not isinstance(target_id, str) or not _TARGET_ID_PATTERN.fullmatch(target_id):
        raise ConfigurationError("target.id must match [a-z0-9][a-z0-9_-]{0,63}.")
    stem = target_id.split(".", 1)[0].rstrip(" ")
    if _WINDOWS_DEVICE_PATTERN.fullmatch(stem):
        raise ConfigurationError("target.id cannot be a reserved Windows device name.")
    if target_id in seen_ids:
        raise ConfigurationError(f"Duplicate target.id in batch spec: {target_id}")
    seen_ids.add(target_id)

    enabled = target.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ConfigurationError(f"target {target_id!r}: enabled must be a boolean.")

    resolved_config, preset_name, preset_runtime = _resolve_target_configuration(target, home=home)

    repo: str | None = None
    if "repo" in target and target["repo"] is not None:
        repo = _validate_local_path(target["repo"], f"target {target_id!r} repo")

    if resolved_config["context_files"] and repo is None:
        raise ConfigurationError(f"target {target_id!r}: repo is required when context_files are selected.")

    git_base: str | None = None
    git_head: str | None = None
    if "git_base" in target and target["git_base"] is not None:
        git_base = _validate_git_ref(
            target["git_base"],
            f"target {target_id!r} git_base",
            allow_worktree=True,
        )
    if "git_head" in target and target["git_head"] is not None:
        git_head = _validate_git_ref(target["git_head"], f"target {target_id!r} git_head")
    if git_base is not None or git_head is not None:
        if repo is None:
            raise ConfigurationError(f"target {target_id!r}: git_base/git_head requires repo.")
        if resolved_config["context_files"]:
            raise ConfigurationError(
                f"target {target_id!r}: cannot combine explicit context_files with git_base/git_head."
            )
        if git_base is None:
            raise ConfigurationError(f"target {target_id!r}: git_head requires git_base.")
        if git_head is None:
            git_head = "HEAD"

    leveled = "reasoning" in resolved_config
    fewest = 1 if leveled else 2
    default_iterations = 3 if leveled else 2
    raw_max_iter = target.get("max_iterations")
    if raw_max_iter is None:
        raw_max_iter = preset_runtime.get("max_iterations")
    max_iterations = default_iterations if raw_max_iter is None else _validate_max_iterations(raw_max_iter)
    if max_iterations < fewest:
        raise ConfigurationError(
            f"target {target_id!r}: max_iterations must be an integer between {fewest} and 3."
        )
    if leveled and resolved_config["reasoning"] in ROUNDS and ROUNDS[resolved_config["reasoning"]] > max_iterations:
        raise ConfigurationError(
            f"target {target_id!r}: reasoning {resolved_config['reasoning']} requires "
            f"{ROUNDS[resolved_config['reasoning']]} rounds, exceeding max_iterations={max_iterations}."
        )

    raw_call_timeout = target.get("call_timeout")
    if raw_call_timeout is None:
        raw_call_timeout = preset_runtime.get("call_timeout")
    call_timeout = (
        300.0
        if raw_call_timeout is None
        else _positive_timeout(raw_call_timeout, f"target {target_id!r} call_timeout", upper_bound=MAX_CALL_TIMEOUT)
    )

    raw_total_timeout = target.get("total_timeout")
    if raw_total_timeout is None:
        raw_total_timeout = preset_runtime.get("total_timeout")
    total_timeout = (
        1200.0
        if raw_total_timeout is None
        else _positive_timeout(raw_total_timeout, f"target {target_id!r} total_timeout", upper_bound=MAX_TOTAL_TIMEOUT)
    )

    previous_run_dir: str | None = None
    if "previous_run_dir" in target and target["previous_run_dir"] is not None:
        previous_run_dir = _validate_local_path(
            target["previous_run_dir"],
            f"target {target_id!r} previous_run_dir",
        )

    normalized: dict = {
        "id": target_id,
        "enabled": enabled,
        "prompt": resolved_config["prompt"],
        "configuration": resolved_config,
        "max_iterations": max_iterations,
        "call_timeout": call_timeout,
        "total_timeout": total_timeout,
    }
    if preset_name is not None:
        normalized["preset"] = preset_name
    if repo is not None:
        normalized["repo"] = repo
    if git_base is not None:
        normalized["git_base"] = git_base
    if git_head is not None:
        normalized["git_head"] = git_head
    if previous_run_dir is not None:
        normalized["previous_run_dir"] = previous_run_dir
    return normalized


def validate_batch_spec(spec: object, *, home: Path | None = None) -> dict:
    """Validate and normalize a local batch specification dictionary."""
    if not isinstance(spec, dict):
        raise ConfigurationError("Batch specification must be a JSON object.")
    _reject_credential_keys_recursive(spec)
    _check_keys(spec, _SPEC_KEYS, "batch specification")

    version = spec.get("version", 1)
    if isinstance(version, bool) or version != 1:
        raise ConfigurationError("Batch specification version must be 1.")

    normalized: dict = {"version": 1}
    if "name" in spec and spec["name"] is not None:
        normalized["name"] = _plain_line(spec["name"], "batch name", _MAX_NAME_LEN)
    if "description" in spec and spec["description"] is not None:
        normalized["description"] = _plain_line(spec["description"], "batch description", 400)

    raw_targets = spec.get("targets")
    if not isinstance(raw_targets, list) or not raw_targets:
        raise ConfigurationError("Batch specification must include a non-empty targets list.")

    seen_ids: set[str] = set()
    normalized["targets"] = [_validate_target(item, seen_ids, home=home) for item in raw_targets]
    normalized["schedule"] = validate_schedule(spec.get("schedule"))
    return normalized


def _raw_target_from_normalized(target: dict) -> dict:
    """Convert a normalized target back to a portable JSON object for persistence."""
    cfg = copy.deepcopy(target["configuration"])
    out: dict = {
        "id": target["id"],
        "enabled": target["enabled"],
        "prompt": cfg["prompt"],
        "models": cfg["models"],
        "roles": cfg["roles"],
        "context_files": cfg["context_files"],
        "max_iterations": target["max_iterations"],
        "call_timeout": target["call_timeout"],
        "total_timeout": target["total_timeout"],
    }
    if "preset" in target:
        out["preset"] = target["preset"]
    for opt_key in ("reasoning", "transport", "base_url", *_HELPERS):
        if opt_key in cfg:
            out[opt_key] = cfg[opt_key]
    for opt_target in ("repo", "git_base", "git_head", "previous_run_dir"):
        if opt_target in target:
            out[opt_target] = target[opt_target]
    return out


def _serializable_spec(normalized: dict) -> dict:
    out: dict = {"version": normalized["version"]}
    if "name" in normalized:
        out["name"] = normalized["name"]
    if "description" in normalized:
        out["description"] = normalized["description"]
    out["schedule"] = copy.deepcopy(normalized["schedule"])
    out["targets"] = [_raw_target_from_normalized(t) for t in normalized["targets"]]
    return out


def load_batch_spec(path: Path, *, home: Path | None = None) -> dict:
    """Read, validate, and normalize a local JSON batch spec file."""
    spec_path = Path(path)
    text = _read_text_file(spec_path, "Batch spec file")
    try:
        loaded = json.loads(text, object_pairs_hook=_json_object)
    except ConfigurationError:
        raise
    except (ValueError, RecursionError):
        raise ConfigurationError("Batch spec file must contain valid JSON; check its syntax.") from None
    return validate_batch_spec(loaded, home=home)


def save_batch_spec(spec: dict, path: Path, *, home: Path | None = None, overwrite: bool = True) -> Path:
    """Validate and atomically save a batch specification JSON file with ``O_NOFOLLOW``."""
    normalized = validate_batch_spec(spec, home=home)
    target_path = Path(path)
    _validate_local_path(str(target_path), "Batch spec output path")
    resolved = _absolute_path(target_path)
    return _write_json_atomic_nofollow(
        resolved,
        _serializable_spec(normalized),
        label="Batch spec file",
        overwrite=overwrite,
    )


def _schedule_file_path(name: str, home: Path | None = None) -> tuple[Path, Path]:
    slug = validate_schedule_name(name)
    schedules_dir = get_schedules_dir(home)
    _no_links(schedules_dir, "Schedules directory")
    path = schedules_dir / f"{slug}.json"
    _no_links(path, "Schedule file")
    return schedules_dir, path


def save_schedule(
    name_or_spec: str | dict,
    spec: dict | None = None,
    home: Path | None = None,
    *,
    overwrite: bool = True,
) -> Path:
    """Validate and atomically write a schedule spec under ``get_schedules_dir(home)``."""
    if isinstance(name_or_spec, dict):
        if spec is not None:
            raise ConfigurationError("Provide either (name, spec) or a single spec dict with 'name'.")
        raw_spec = name_or_spec
        name = raw_spec.get("name")
    else:
        name = name_or_spec
        raw_spec = spec

    slug = validate_schedule_name(name)
    normalized = validate_batch_spec(raw_spec, home=home)
    normalized.setdefault("name", slug)
    for item in normalized["targets"]:
        if "repo" in item:  # A scheduler starts in its own directory, not this one.
            item["repo"] = str(Path(item["repo"]).absolute())
    schedules_dir, target = _schedule_file_path(slug, home)

    dir_info = _path_exists_no_follow(schedules_dir)
    if dir_info is not None and not stat.S_ISDIR(dir_info.st_mode):
        raise ConfigurationError("Schedules path must be a directory.")

    return _write_json_atomic_nofollow(
        target,
        _serializable_spec(normalized),
        label="Schedule file",
        overwrite=overwrite,
    )


def load_schedule(name: str, home: Path | None = None) -> dict:
    """Load and validate a saved schedule JSON spec by slug."""
    slug = validate_schedule_name(name)
    schedules_dir, path = _schedule_file_path(slug, home)
    dir_info = _path_exists_no_follow(schedules_dir)
    if dir_info is not None and not stat.S_ISDIR(dir_info.st_mode):
        raise ConfigurationError("Schedules path must be a directory.")
    if _path_exists_no_follow(path) is None:
        raise ConfigurationError("Schedule not found.")
    loaded = load_batch_spec(path, home=home)
    loaded.setdefault("name", slug)
    return loaded


def list_schedules(home: Path | None = None) -> list[dict]:
    """List validated local schedule specs stored under ``get_schedules_dir(home)``."""
    schedules_dir = get_schedules_dir(home)
    _no_links(schedules_dir, "Schedules directory")
    dir_info = _path_exists_no_follow(schedules_dir)
    if dir_info is None:
        return []
    if not stat.S_ISDIR(dir_info.st_mode):
        raise ConfigurationError("Schedules path must be a directory.")

    items: list[dict] = []
    for entry in sorted(schedules_dir.iterdir(), key=lambda p: p.name):
        if entry.name.endswith(".json.tmp"):
            continue
        entry_info = _path_exists_no_follow(entry)
        if entry_info is None:
            continue
        if stat.S_ISLNK(entry_info.st_mode) or (
            getattr(entry_info, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        ):
            raise ConfigurationError("Schedule file must not use symbolic links or reparse points.")
        if entry.suffix != ".json":
            continue
        slug = validate_schedule_name(entry.stem)
        loaded = load_batch_spec(entry, home=home)
        loaded.setdefault("name", slug)
        items.append(loaded)
    return items


def list_batch_specs(schedules_dir: Path | None = None) -> list[Path]:
    """List non-symlink JSON batch specification paths in the local schedules directory."""
    directory = Path(schedules_dir) if schedules_dir is not None else get_schedules_dir()
    _no_links(directory, "Schedules directory")
    dir_info = _path_exists_no_follow(directory)
    if dir_info is None:
        return []
    if not stat.S_ISDIR(dir_info.st_mode):
        raise ConfigurationError("Schedules path is not a directory.")
    found: list[Path] = []
    for entry in sorted(directory.iterdir(), key=lambda p: p.name):
        if entry.name.endswith(".json.tmp"):
            continue
        entry_info = _path_exists_no_follow(entry)
        if entry_info is None:
            continue
        if stat.S_ISLNK(entry_info.st_mode) or (
            getattr(entry_info, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        ):
            continue
        if entry.suffix == ".json" and stat.S_ISREG(entry_info.st_mode):
            found.append(entry)
    return found


def _load_schedule_target(
    target: str | Path | dict,
    *,
    home: Path | None = None,
) -> tuple[dict, Path | None]:
    if isinstance(target, dict):
        return validate_batch_spec(target, home=home), None
    if isinstance(target, str):
        if _TARGET_ID_PATTERN.fullmatch(target):
            _, path = _schedule_file_path(target, home)
            return load_schedule(target, home=home), path
        path = Path(target)
        return load_batch_spec(path, home=home), _absolute_path(path)
    if isinstance(target, Path):
        return load_batch_spec(target, home=home), _absolute_path(target)
    raise ConfigurationError("Expected a schedule name, file path, or batch specification dict.")


def enable_schedule(
    target: str | Path | dict,
    home: Path | None = None,
    *,
    interval_minutes: int | None = None,
    cron_hint: str | None = None,
) -> dict:
    """Explicitly opt in local schedule metadata on a saved schedule, file path, or spec dict."""
    normalized, path = _load_schedule_target(target, home=home)
    schedule = dict(normalized["schedule"])
    schedule["enabled"] = True
    if interval_minutes is not None:
        schedule["interval_minutes"] = interval_minutes
    if cron_hint is not None:
        schedule["cron_hint"] = cron_hint
    normalized["schedule"] = validate_schedule(schedule)
    if path is not None:
        _write_json_atomic_nofollow(path, _serializable_spec(normalized), label="Schedule file")
    return normalized


def disable_schedule(target: str | Path | dict, home: Path | None = None) -> dict:
    """Explicitly disable local schedule metadata while preserving schedule settings."""
    normalized, path = _load_schedule_target(target, home=home)
    schedule = dict(normalized["schedule"])
    schedule["enabled"] = False
    normalized["schedule"] = validate_schedule(schedule)
    if path is not None:
        _write_json_atomic_nofollow(path, _serializable_spec(normalized), label="Schedule file")
    return normalized


def is_schedule_due(spec: dict, *, now: datetime | None = None, home: Path | None = None) -> bool:
    """Return True only when schedule is explicitly enabled and its interval has elapsed."""
    normalized = validate_batch_spec(spec, home=home)
    schedule = normalized["schedule"]
    if not schedule["enabled"]:
        return False
    last_run_at = schedule["last_run_at"]
    if last_run_at is None:
        return True
    interval = schedule["interval_minutes"]
    if interval is None:
        return False
    current = (now or datetime.now(UTC)).astimezone(UTC)
    previous = datetime.fromisoformat(last_run_at).astimezone(UTC)
    return (current - previous).total_seconds() >= interval * 60


def record_schedule_run(
    target: str | Path,
    home: Path | None = None,
    *,
    ran_at: str | None = None,
) -> dict:
    """Persist ``schedule.last_run_at`` on a saved schedule or batch spec file."""
    if isinstance(target, dict):
        raise ConfigurationError("record_schedule_run requires a schedule name or file path.")
    normalized, resolved = _load_schedule_target(target, home=home)
    assert resolved is not None
    schedule = dict(normalized["schedule"])
    schedule["last_run_at"] = ran_at if ran_at is not None else _now()
    normalized["schedule"] = validate_schedule(schedule)
    _write_json_atomic_nofollow(resolved, _serializable_spec(normalized), label="Schedule file")
    return normalized


def _utf16_units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _append_git_diff_prompt(configuration: dict, review: dict) -> dict:
    """Attach a bounded Git diff summary and patch to ``configuration['prompt']``."""
    updated = copy.deepcopy(configuration)
    base_label = review["base"]
    head_label = review["head"]
    changed = [entry["path"] for entry in review["changed_files"]]
    included = review["included_files"]
    skipped = review["skipped_files"]

    cleaned_patch = _scrub(review["diff_text"]).strip()
    if len(cleaned_patch) > _MAX_DIFF_PROMPT_CHARS:
        cleaned_patch = cleaned_patch[:_MAX_DIFF_PROMPT_CHARS] + "\n... [diff truncated]"

    def _build_block(patch_body: str) -> str:
        header = (
            f"\n\nGit diff target ({base_label} -> {head_label}):\n"
            f"Changed files ({len(changed)}): "
            + (", ".join(changed[:40]) if changed else "(none)")
            + f"\nSnapshot files included ({len(included)}): "
            + (", ".join(included[:40]) if included else "(none)")
        )
        if skipped:
            skipped_str = ", ".join(f"{item['path']} ({item['reason']})" for item in skipped[:15])
            header += f"\nSkipped files ({len(skipped)}): {skipped_str}"
        if patch_body:
            return header + f"\n\n```diff\n{patch_body}\n```"
        return header + "\n(no diff text)"

    block = _build_block(cleaned_patch)
    combined = updated["prompt"] + block
    while _utf16_units(combined) > MAX_PROMPT_UNITS:
        excess = _utf16_units(combined) - MAX_PROMPT_UNITS
        trim = max(256, excess + 64)
        if len(cleaned_patch) > trim:
            cleaned_patch = cleaned_patch[:-trim] + "\n... [diff truncated]"
            combined = updated["prompt"] + _build_block(cleaned_patch)
        else:
            header_only = _build_block("")
            combined = (
                updated["prompt"] + header_only
                if _utf16_units(updated["prompt"] + header_only) <= MAX_PROMPT_UNITS
                else updated["prompt"]
            )
            break

    updated["prompt"] = combined
    return updated


def _instantiate_transport(transport_factory, configuration: dict, origin: str):
    if hasattr(transport_factory, "invoke") and not callable(transport_factory):
        return transport_factory
    sig = inspect.signature(transport_factory)
    params = sig.parameters
    accepts_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    positional = [
        p
        for p in params.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params.values())
    if "origin" in params or accepts_kwargs:
        return transport_factory(configuration, origin=origin)
    if positional or has_varargs:
        return transport_factory(configuration)
    return transport_factory()


def _extract_recommendations(state: dict) -> list[dict]:
    coordinator = state.get("coordinator")
    if not isinstance(coordinator, dict):
        return []
    recs = coordinator.get("recommendations")
    if not isinstance(recs, list):
        return []
    out: list[dict] = []
    for item in recs:
        if not isinstance(item, dict):
            continue
        out.append({
            "finding_id": _clean(item.get("finding_id", "")),
            "title": _clean(item.get("title", "")),
            "decision": _clean(item.get("decision", "")),
        })
    return out


def _extract_disagreements(state: dict) -> list[dict]:
    raw = state.get("disagreements")
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        topic = _clean(item.get("topic", ""))
        chosen = _clean(item.get("chosen", ""))
        if topic or chosen:
            out.append({"topic": topic, "chosen": chosen})
    return out


def compare_runs(current_state: dict, previous_run_dir: Path) -> dict:
    """Compare current run status, prompt/snapshot match, recommendations, and disagreements."""
    prev_dir = Path(previous_run_dir)
    _validate_local_path(str(prev_dir), "previous_run_dir")
    state_file = prev_dir / "state.json"
    info = _path_exists_no_follow(state_file)
    if info is None or not stat.S_ISREG(info.st_mode):
        return {
            "previous_run_dir": str(prev_dir),
            "comparable": False,
            "error": "Previous state.json not found.",
        }
    try:
        prev_state = json.loads(state_file.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError) as exc:
        return {
            "previous_run_dir": str(prev_dir),
            "comparable": False,
            "error": f"Could not read previous state.json: {_safe_error_text(exc)}",
        }
    if not isinstance(prev_state, dict):
        return {
            "previous_run_dir": str(prev_dir),
            "comparable": False,
            "error": "Previous state.json is not a JSON object.",
        }

    prev_status = _clean(prev_state.get("status", ""))
    curr_status = _clean(current_state.get("status", ""))

    prev_cfg = prev_state.get("configuration") if isinstance(prev_state.get("configuration"), dict) else {}
    curr_cfg = current_state.get("configuration") if isinstance(current_state.get("configuration"), dict) else {}
    prev_prompt = _clean(prev_cfg.get("prompt", ""))
    curr_prompt = _clean(curr_cfg.get("prompt", ""))
    prompt_match = prev_prompt == curr_prompt

    prev_snap = _clean(prev_state.get("snapshot_sha256", ""))
    curr_snap = _clean(current_state.get("snapshot_sha256", ""))
    snapshot_match = prev_snap == curr_snap

    prev_recs = _extract_recommendations(prev_state)
    curr_recs = _extract_recommendations(current_state)
    prev_by_key = {(r["title"] or r["finding_id"]): r for r in prev_recs if (r["title"] or r["finding_id"])}
    curr_by_key = {(r["title"] or r["finding_id"]): r for r in curr_recs if (r["title"] or r["finding_id"])}

    added_recs = [curr_by_key[k] for k in curr_by_key if k not in prev_by_key]
    removed_recs = [prev_by_key[k] for k in prev_by_key if k not in curr_by_key]
    changed_decisions = [
        {
            "key": k,
            "previous_decision": prev_by_key[k]["decision"],
            "current_decision": curr_by_key[k]["decision"],
        }
        for k in curr_by_key
        if k in prev_by_key and prev_by_key[k]["decision"] != curr_by_key[k]["decision"]
    ]

    prev_dis = _extract_disagreements(prev_state)
    curr_dis = _extract_disagreements(current_state)
    prev_topics = {d["topic"]: d["chosen"] for d in prev_dis if d["topic"]}
    curr_topics = {d["topic"]: d["chosen"] for d in curr_dis if d["topic"]}

    added_topics = [t for t in curr_topics if t not in prev_topics]
    removed_topics = [t for t in prev_topics if t not in curr_topics]
    changed_topics = [
        {"topic": t, "previous_chosen": prev_topics[t], "current_chosen": curr_topics[t]}
        for t in curr_topics
        if t in prev_topics and prev_topics[t] != curr_topics[t]
    ]

    return {
        "previous_run_dir": str(prev_dir),
        "comparable": True,
        "previous_status": prev_status,
        "current_status": curr_status,
        "status_changed": prev_status != curr_status,
        "prompt_match": prompt_match,
        "snapshot_match": snapshot_match,
        "added_recommendations": added_recs,
        "removed_recommendations": removed_recs,
        "changed_decisions": changed_decisions,
        "previous_disagreement_count": len(prev_dis),
        "current_disagreement_count": len(curr_dis),
        "disagreement_count_delta": len(curr_dis) - len(prev_dis),
        "added_disagreements": added_topics,
        "removed_disagreements": removed_topics,
        "changed_disagreements": changed_topics,
    }


def _load_batch_summary(path: Path) -> dict:
    target = Path(path)
    if target.is_dir():
        target = target / "batch-summary.json"
    summary = _read_json_if_valid(target)
    if summary is None or summary.get("batch_format") != BATCH_FORMAT:
        raise ConfigurationError(f"No batch summary found at {target}")
    return summary


def compare_batches(left: Path, right: Path) -> dict:
    """Compare two saved batch summaries target by target, reading each run's ``state.json``."""
    sides = [
        {item["id"]: item for item in _load_batch_summary(path)["targets"] if isinstance(item, dict)}
        for path in (left, right)
    ]
    targets = []
    for target_id in sorted({*sides[0], *sides[1]}):
        before, after = (side.get(target_id) for side in sides)
        entry = {
            "id": target_id,
            "left_status": before["status"] if before else "absent",
            "right_status": after["status"] if after else "absent",
            "comparison": None,
        }
        if before and after and before.get("run_dir") and after.get("run_dir"):
            state = _read_json_if_valid(Path(after["run_dir"]) / "state.json")
            if state is not None:
                entry["comparison"] = compare_runs(state, Path(before["run_dir"]))
        targets.append(entry)
    return {"left": str(left), "right": str(right), "targets": targets}


def _read_json_if_valid(path: Path) -> dict | None:
    try:
        info = _path_exists_no_follow(path)
        if info is None or not stat.S_ISREG(info.st_mode):
            return None
        loaded = json.loads(path.read_text(encoding="utf-8-sig"))
        return loaded if isinstance(loaded, dict) else None
    except (OSError, ValueError, RecursionError):
        return None


def _rel_report_path(summary_dir: Path, file_path: Path) -> str:
    try:
        rel = os.path.relpath(file_path, summary_dir)
    except ValueError:
        return file_path.as_posix()
    if os.sep != "/":
        rel = rel.replace(os.sep, "/")
    return rel


def _build_target_result(
    target_id: str,
    *,
    enabled: bool,
    status: str,
    summary_dir: Path,
    run_dir: Path | None = None,
    state: dict | None = None,
    reused: bool = False,
    error_type: str = "",
    error: str = "",
    uncertain_operations: list[str] | None = None,
    previous_run_dir: Path | None = None,
) -> dict:
    report_md = run_dir / "report.md" if run_dir is not None else None
    report_json = run_dir / "report.json" if run_dir is not None else None
    has_md = bool(
        report_md is not None
        and (md_info := _path_exists_no_follow(report_md)) is not None
        and stat.S_ISREG(md_info.st_mode)
    )
    has_json = bool(
        report_json is not None
        and (json_info := _path_exists_no_follow(report_json)) is not None
        and stat.S_ISREG(json_info.st_mode)
    )

    result: dict = {
        "id": target_id,
        "enabled": enabled,
        "status": status,
        "run_dir": str(run_dir) if run_dir is not None else "",
        "run_id": _clean(state.get("run_id", "")) if isinstance(state, dict) else "",
        "report_md": str(report_md) if has_md else "",
        "report_md_rel": _rel_report_path(summary_dir, report_md) if (has_md and report_md is not None) else "",
        "report_json": str(report_json) if has_json else "",
        "report_json_rel": (
            _rel_report_path(summary_dir, report_json) if (has_json and report_json is not None) else ""
        ),
        "reused": reused,
        "recommendations": _extract_recommendations(state) if isinstance(state, dict) else [],
        "disagreements": _extract_disagreements(state) if isinstance(state, dict) else [],
    }
    if error_type:
        result["error_type"] = error_type
    if error:
        result["error"] = error
    if uncertain_operations:
        result["uncertain_operations"] = list(uncertain_operations)
    if (
        previous_run_dir is not None
        and isinstance(state, dict)
        and (run_dir is None or _absolute_path(previous_run_dir) != _absolute_path(run_dir))
    ):
        result["comparison"] = compare_runs(state, previous_run_dir)
    else:
        result["comparison"] = None
    return result


def _render_batch_summary_md(summary: dict) -> str:
    counts = summary["counts"]
    lines = [
        "# AI Council Batch Summary",
        "",
        f"- Batch ID: `{_md_code(summary['batch_id'])}`",
    ]
    if summary.get("name"):
        lines.append(f"- Name: {_md_inline(summary['name'])}")
    lines += [
        f"- Started: `{_md_code(summary['started_at'])}`",
        f"- Finished: `{_md_code(summary['finished_at'])}`",
        (
            f"- Counts: total={counts['total']}, complete={counts['complete']}, "
            f"iteration_limit={counts['iteration_limit']}, failed={counts['failed']}, "
            f"skipped_uncertain={counts['skipped_uncertain']}, disabled={counts['disabled']}"
        ),
        "",
        "## Targets",
        "",
    ]

    for item in summary["targets"]:
        lines.append(f"### {_md_inline(item['id'])}")
        lines.append("")
        lines.append(f"- Status: **{_md_inline(item['status'])}**")
        if item.get("run_id"):
            lines.append(f"- Run ID: `{_md_code(item['run_id'])}`")
        if item.get("reused"):
            lines.append("- Note: Reused prior completed run during retry.")
        if item.get("report_md_rel"):
            rel_md = quote(item["report_md_rel"], safe="/.")
            lines.append(f"- Report (Markdown): [{_md_inline(item['report_md_rel'])}]({rel_md})")
        if item.get("report_json_rel"):
            rel_json = quote(item["report_json_rel"], safe="/.")
            lines.append(f"- Report (JSON): [{_md_inline(item['report_json_rel'])}]({rel_json})")
        if item.get("error"):
            lines.append(f"- Error ({_md_inline(item.get('error_type', 'Error'))}): {_md_inline(item['error'])}")
        if item.get("uncertain_operations"):
            ops = ", ".join(_md_code(op) for op in item["uncertain_operations"])
            lines.append(f"- Uncertain operations (not retried): {ops}")
        recs = item.get("recommendations") or []
        if recs:
            lines.append("- Recommendations:")
            for rec in recs:
                lines.append(
                    f"  - `{_md_code(rec.get('finding_id', '?'))}` ({_md_inline(rec.get('decision', '?'))}): "
                    f"{_md_inline(rec.get('title', ''))}"
                )
        comp = item.get("comparison")
        if isinstance(comp, dict):
            if comp.get("comparable"):
                delta = comp["disagreement_count_delta"]
                delta_str = f"+{delta}" if delta > 0 else str(delta)
                lines.append(
                    f"- Comparison vs previous (`{_md_code(comp['previous_run_dir'])}`): "
                    f"status={_md_inline(comp['previous_status'])}->{_md_inline(comp['current_status'])}, "
                    f"prompt_match={comp['prompt_match']}, snapshot_match={comp['snapshot_match']}, "
                    f"+{len(comp['added_recommendations'])}/-{len(comp['removed_recommendations'])} recommendations, "
                    f"{len(comp['changed_decisions'])} decision changes, "
                    f"disagreement_delta={delta_str} ({len(comp['changed_disagreements'])} resolution changes)."
                )
            elif comp.get("error"):
                lines.append(f"- Comparison error: {_md_inline(comp['error'])}")
        lines.append("")

    lines += [
        "---",
        "",
        "These are reasoned AI council summaries, not independently verified execution.",
        "",
    ]
    return "\n".join(lines)


def _find_prior_target_entry(
    target_id: str,
    prior_summary: dict | None,
    runs_root: Path,
) -> tuple[dict | None, Path | None]:
    if isinstance(prior_summary, dict):
        for entry in prior_summary.get("targets", []):
            if isinstance(entry, dict) and entry.get("id") == target_id:
                raw_dir = entry.get("run_dir")
                return entry, (Path(raw_dir) if isinstance(raw_dir, str) and raw_dir else None)

    direct_dir = runs_root / target_id
    if direct_dir.is_dir() and (direct_dir / "state.json").exists():
        return None, direct_dir

    candidates = [
        entry
        for entry in sorted(runs_root.iterdir(), key=lambda p: p.name, reverse=True)
        if entry.is_dir()
        and not entry.is_symlink()
        and entry.name.startswith(f"{target_id}-")
        and (entry / "state.json").exists()
    ]
    if candidates:
        return None, candidates[0]
    return None, None


def _find_previous_completed_run(
    target: dict,
    prior_summary: dict | None,
    last_completed_runs: dict[str, str],
    *,
    explicit_previous: Path | None = None,
) -> Path | None:
    if explicit_previous is not None:
        return explicit_previous
    if "previous_run_dir" in target:
        return Path(target["previous_run_dir"])
    tid = target["id"]
    if tid in last_completed_runs:
        candidate = Path(last_completed_runs[tid])
        if candidate.is_dir():
            return candidate
    if isinstance(prior_summary, dict):
        for entry in prior_summary.get("targets", []):
            if (
                isinstance(entry, dict)
                and entry.get("id") == tid
                and entry.get("status") == "complete"
                and isinstance(entry.get("run_dir"), str)
                and entry["run_dir"]
            ):
                candidate = Path(entry["run_dir"])
                if candidate.is_dir():
                    return candidate
    return None


async def run_batch(
    spec: dict,
    *,
    runs_root: Path,
    transport_factory=build_transport,
    ask=None,
    choose_level=None,
    retry_failed: bool = False,
    previous_runs: dict[str, Path] | None = None,
    home: Path | None = None,
    summary_dir: Path | None = None,
) -> dict:
    """Execute enabled targets in ``spec`` independently under ``runs_root``.

    Each target receives its own ``run_dir``, ``manifest.json``, ``RunLedger``,
    and ``run.lock``. A failure in one target never blocks or aborts sibling
    targets. When ``retry_failed=True``, ``state.json`` is inspected first and
    any target with ``unknown`` or ``started`` operations is marked
    ``status="skipped_uncertain"`` and never silently retried.
    """
    normalized = (
        load_batch_spec(spec, home=home)
        if isinstance(spec, Path)
        else validate_batch_spec(spec, home=home)
    )
    resolved_runs_root = _absolute_path(Path(runs_root))
    if _secret_named(resolved_runs_root):
        raise ConfigurationError("runs_root cannot be a secret-named directory.")
    _no_links(resolved_runs_root, "runs_root")
    resolved_runs_root.mkdir(parents=True, exist_ok=True)
    _no_links(resolved_runs_root, "runs_root")

    if summary_dir is not None:
        resolved_summary_dir = _absolute_path(Path(summary_dir))
        if _secret_named(resolved_summary_dir):
            raise ConfigurationError("summary_dir cannot be a secret-named directory.")
        _no_links(resolved_summary_dir, "summary_dir")
        resolved_summary_dir.mkdir(parents=True, exist_ok=True)
        _no_links(resolved_summary_dir, "summary_dir")
    else:
        resolved_summary_dir = resolved_runs_root

    validated_previous_runs: dict[str, Path] = {}
    if previous_runs is not None:
        if not isinstance(previous_runs, dict):
            raise ConfigurationError("previous_runs must be a mapping of target ID to run directory path.")
        for tid, raw_prev in previous_runs.items():
            if not isinstance(tid, str) or not _TARGET_ID_PATTERN.fullmatch(tid):
                raise ConfigurationError(f"previous_runs contains invalid target ID: {tid!r}")
            prev_str = _validate_local_path(str(raw_prev), f"previous_runs[{tid!r}]")
            validated_previous_runs[tid] = Path(prev_str)

    prior_summary = _read_json_if_valid(resolved_summary_dir / "batch-summary.json")
    if prior_summary is None and resolved_summary_dir != resolved_runs_root:
        prior_summary = _read_json_if_valid(resolved_runs_root / "batch-summary.json")

    last_completed_runs: dict[str, str] = {}
    if isinstance(prior_summary, dict) and isinstance(prior_summary.get("last_completed_runs"), dict):
        for tid, rdir in prior_summary["last_completed_runs"].items():
            if isinstance(tid, str) and isinstance(rdir, str) and rdir:
                last_completed_runs[tid] = rdir

    batch_id = f"batch-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    started_at = _now()
    results: list[dict] = []

    for target in normalized["targets"]:
        tid = target["id"]
        if not target["enabled"]:
            results.append(
                _build_target_result(
                    tid,
                    enabled=False,
                    status="disabled",
                    summary_dir=resolved_summary_dir,
                )
            )
            continue

        previous_completed = _find_previous_completed_run(
            target,
            prior_summary,
            last_completed_runs,
            explicit_previous=validated_previous_runs.get(tid),
        )
        prior_entry, prior_run_dir = (
            _find_prior_target_entry(tid, prior_summary, resolved_runs_root)
            if retry_failed
            else (None, None)
        )

        # Fail-closed retry inspection before touching RunLedger or transport.
        resume_dir: Path | None = None
        if retry_failed and prior_run_dir is not None and prior_run_dir.exists():
            state_path = prior_run_dir / "state.json"
            if state_path.exists():
                prior_state = _read_json_if_valid(state_path)
                if prior_state is None:
                    results.append(
                        _build_target_result(
                            tid,
                            enabled=True,
                            status="skipped_uncertain",
                            summary_dir=resolved_summary_dir,
                            run_dir=prior_run_dir,
                            error_type="ValueError",
                            error=f"Refusing to retry target {tid!r}: state.json is unreadable or symlinked.",
                            previous_run_dir=previous_completed,
                        )
                    )
                    continue

                uncertain = uncertain_operations(prior_state)
                if uncertain:
                    results.append(
                        _build_target_result(
                            tid,
                            enabled=True,
                            status="skipped_uncertain",
                            summary_dir=resolved_summary_dir,
                            run_dir=prior_run_dir,
                            state=prior_state,
                            error_type="UncertainOperationError",
                            error=(
                                f"Refusing to silently retry target {tid!r}; inspect and reconcile "
                                "unknown/started operations first (ai-council recover): " + ", ".join(uncertain)
                            ),
                            uncertain_operations=uncertain,
                            previous_run_dir=previous_completed,
                        )
                    )
                    continue

                is_git_target = "git_base" in target or "git_head" in target
                if prior_state.get("status") == "complete" and (
                    is_git_target or prior_state.get("configuration") == target["configuration"]
                ):
                    results.append(
                        _build_target_result(
                            tid,
                            enabled=True,
                            status="complete",
                            summary_dir=resolved_summary_dir,
                            run_dir=prior_run_dir,
                            state=prior_state,
                            reused=True,
                            previous_run_dir=previous_completed,
                        )
                    )
                    last_completed_runs[tid] = str(prior_run_dir)
                    continue

                if (
                    prior_state.get("status") != "complete"
                    and (is_git_target or prior_state.get("configuration") == target["configuration"])
                    and (prior_run_dir / "manifest.json").is_file()
                ):
                    resume_dir = prior_run_dir
            elif isinstance(prior_entry, dict) and prior_entry.get("status") == "complete":
                resume_dir = None

        run_dir: Path | None = None
        try:
            if resume_dir is not None:
                run_dir = _absolute_path(resume_dir)
                manifest = json.loads(
                    _local_file(run_dir, "manifest.json", ".json").read_text(encoding="utf-8")
                )
                configuration = validate_configuration(manifest.get("council_config", {}))
                origin = ""
                if configuration.get("transport") == "amp":
                    origin = current_origin()
                    if not origin or (manifest.get("amp_url") and manifest["amp_url"] != origin):
                        raise ConfigurationError(
                            "Run Amp origin is missing or different; select the original workspace or start a new run"
                        )
                else:
                    origin = manifest.get("amp_url", "")
                transport = _instantiate_transport(transport_factory, configuration, origin)
                state = await run_council(
                    run_dir,
                    manifest,
                    transport=transport,
                    ask=ask,
                    choose_level=choose_level,
                    max_iterations=target["max_iterations"],
                    call_timeout=target["call_timeout"],
                    total_timeout=target["total_timeout"],
                    resume=True,
                )
            else:
                configuration = copy.deepcopy(target["configuration"])
                origin = ""
                if configuration.get("transport") == "amp":
                    origin = current_origin()
                    if not origin:
                        raise ConfigurationError(
                            "Select an Amp workspace before preparing an Amp run (ai-council setup --origin <url>)"
                        )

                stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
                run_dir = _absolute_path(resolved_runs_root / f"{tid}-{stamp}-{uuid.uuid4().hex[:6]}")
                roles = tuple(role for role in configuration["models"] if role != "coordinator")

                if "repo" in target:
                    repo_path = _absolute_path(Path(target["repo"]))
                    if not repo_path.is_dir():
                        raise SourcePackError(f"Target repository directory does not exist: {target['repo']}")
                    if "git_base" in target or "git_head" in target:
                        manifest, review = build_git_context_pack(
                            repo_path,
                            run_dir,
                            roles,
                            base=target.get("git_base"),
                            head=target.get("git_head", "HEAD"),
                        )
                        configuration = _append_git_diff_prompt(configuration, review)
                        configuration["context_files"] = list(manifest["context_paths"])
                        configuration = validate_configuration(configuration)
                    else:
                        manifest = build_context_pack(
                            repo_path,
                            run_dir,
                            configuration["context_files"],
                            roles,
                        )
                else:
                    manifest = build_context_pack(
                        resolved_runs_root,
                        run_dir,
                        configuration["context_files"],
                        roles,
                    )

                if origin:
                    manifest["amp_url"] = origin
                manifest["council_config"] = configuration
                save_json(run_dir / "manifest.json", manifest)

                transport = _instantiate_transport(transport_factory, configuration, origin)
                state = await run_council(
                    run_dir,
                    manifest,
                    transport=transport,
                    ask=ask,
                    choose_level=choose_level,
                    max_iterations=target["max_iterations"],
                    call_timeout=target["call_timeout"],
                    total_timeout=target["total_timeout"],
                    resume=False,
                )

            final_status = "complete" if state.get("status") == "complete" else "iteration_limit"
            results.append(
                _build_target_result(
                    tid,
                    enabled=True,
                    status=final_status,
                    summary_dir=resolved_summary_dir,
                    run_dir=run_dir,
                    state=state,
                    previous_run_dir=previous_completed,
                )
            )
            if final_status == "complete":
                last_completed_runs[tid] = str(run_dir)

        except Exception as exc:  # noqa: BLE001 - isolate target failure from siblings
            saved_state = _read_json_if_valid(run_dir / "state.json") if run_dir is not None else None
            results.append(
                _build_target_result(
                    tid,
                    enabled=True,
                    status="failed",
                    summary_dir=resolved_summary_dir,
                    run_dir=run_dir if (run_dir is not None and run_dir.exists()) else None,
                    state=saved_state,
                    error_type=type(exc).__name__,
                    error=_safe_error_text(exc),
                    previous_run_dir=previous_completed,
                )
            )

    finished_at = _now()
    counts = {
        "total": len(results),
        "enabled": sum(1 for r in results if r["enabled"]),
        "disabled": sum(1 for r in results if r["status"] == "disabled"),
        "complete": sum(1 for r in results if r["status"] == "complete"),
        "iteration_limit": sum(1 for r in results if r["status"] == "iteration_limit"),
        "failed": sum(1 for r in results if r["status"] == "failed"),
        "skipped_uncertain": sum(1 for r in results if r["status"] == "skipped_uncertain"),
    }

    summary_json_path = resolved_summary_dir / "batch-summary.json"
    summary_md_path = resolved_summary_dir / "batch-summary.md"
    summary: dict = {
        "batch_format": BATCH_FORMAT,
        "batch_id": batch_id,
        "started_at": started_at,
        "finished_at": finished_at,
        "runs_root": str(resolved_runs_root),
        "summary_dir": str(resolved_summary_dir),
        "summary_json": str(summary_json_path),
        "summary_md": str(summary_md_path),
        "counts": counts,
        "last_completed_runs": last_completed_runs,
        "targets": results,
    }
    if "name" in normalized:
        summary["name"] = normalized["name"]

    _write_json_atomic_nofollow(summary_json_path, summary, label="Batch summary JSON")
    _write_text_atomic_nofollow(
        summary_md_path,
        _render_batch_summary_md(summary),
        label="Batch summary Markdown",
    )
    return summary


__all__ = [
    "BATCH_FORMAT",
    "compare_batches",
    "compare_runs",
    "disable_schedule",
    "enable_schedule",
    "get_schedules_dir",
    "is_schedule_due",
    "list_batch_specs",
    "list_schedules",
    "load_batch_spec",
    "load_schedule",
    "record_schedule_run",
    "run_batch",
    "save_batch_spec",
    "save_schedule",
    "validate_batch_spec",
    "validate_schedule",
    "validate_schedule_name",
]
