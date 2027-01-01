"""Dependency-free council configuration; diagnostics never include input text.

Only model identifiers and transport settings are selected here. Provider
credentials and context-file content are outside this module's responsibility.
"""

from __future__ import annotations

import copy
import json
import os
import re
import stat
import tempfile
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit


class ConfigurationError(ValueError):
    """A configuration cannot be used safely; the message is safe to display."""


MAX_FILE_BYTES = 256 * 1024
MAX_PROMPT_UNITS = 20_000
MAX_ROLE_UNITS = 4_000

_MODELS = (
    "anthropic/claude-sonnet-4-6",
    "google/gemini-2.5-pro",
    "anthropic/claude-opus-4-6",
    "openai/gpt-5",
)
_GENERAL_ROLES = (
    ("analyst", ("Analyze the task and compare credible alternatives. Explain the evidence, "
     "tradeoffs and uncertainties that distinguish the options.")),
    ("critic", ("Challenge assumptions, unsupported claims and proposed alternatives. "
     "Identify counterexamples, missing evidence and risks; explain what would change "
     "your assessment.")),
    ("practical", ("Assess practicality: implementation steps, dependencies, effort, "
     "operational constraints and validation. Prefer the smallest workable next step "
     "and make unresolved requirements explicit.")),
    ("coordinator", ("Synthesize the three specialists' analyses into an actionable answer. "
     "Resolve disagreements using evidence, retain material uncertainty and explain "
     "the next steps and how to validate them.")),
)
# Helper agents work around the council of three specialists and a coordinator.
# Each has its own thread and its own entry, not a role ID: default model and
# default instructions.
#   intake    assesses the task and questions the user before the council starts
#   advocate  argues against the council's draft answer before the last round
#   explainer rewrites the final answer in plain language
_HELPERS = {
    "intake": ("anthropic/claude-opus-4-6", (
        "Find what the council would have to guess: the goal and why it matters, the form "
        "and depth of the deliverable, what is in and out of scope, constraints that must "
        "hold, how the user will judge the answer, and facts found in neither the task nor "
        "the context. Put the question whose answer changes the council's output most first."
    )),
    "advocate": ("openai/gpt-5", (
        "Make the strongest case that the draft answer is wrong, risky or solves the wrong "
        "problem. Attack the conclusion and the assumptions it rests on, not the wording. "
        "Raise only objections that would change what the user should do if they are right."
    )),
    "explainer": ("anthropic/claude-sonnet-4-6", (
        "Rewrite the council's final answer for a reader who is not a specialist: everyday "
        "words, short sentences, the decision first. Give one concrete example when it makes "
        "the answer easier to follow. Change the wording, never the substance: add no claim, "
        "number or recommendation that the final answer does not contain."
    )),
}
_HELPER_KEYS = frozenset(("model", "instructions"))
# How much work the council does. "auto" lets the intake recommend a level that
# the user confirms; a named level is fixed for the run.
REASONING_LEVELS = ("low", "medium", "high")
TRANSPORT_MODES = ("api", "amp")
# Model prefixes that send one seat through a sign-in backend instead of an API key,
# e.g. ``amp/anthropic/claude-sonnet-4-6`` runs that seat in the user's Amp workspace.
SIGN_IN_BACKENDS = ("amp",)
_INPUT_KEYS = frozenset((
    "prompt", "models", "roles", "context_files", "reasoning",
    "transport", "base_url", *_HELPERS,
))
_NORMALIZED_KEYS = _INPUT_KEYS | {"mode"}
# A resolved configuration carries helpers, "reasoning", "transport", or "base_url"
# only when set, so saved configurations keep their identity on resume.
_REQUIRED_RESOLVED_KEYS = _NORMALIZED_KEYS - {"reasoning", "transport", "base_url", *_HELPERS}
_ROLE_PATTERN = re.compile(r"[a-z][a-z0-9_]{0,31}\Z", re.ASCII)
_MODEL_PATTERN = re.compile(
    r"[a-z][a-z0-9_-]{0,63}/[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}\Z", re.ASCII
)
_CREDENTIAL_PATTERN = re.compile(
    r"(?:^|[/._-])(?:sk[-_]|api[-_]?key|access[-_]?token|auth[-_]?token|"
    r"password|passwd|secret|credential|bearer)(?:$|[/._-]|[A-Z0-9])", re.IGNORECASE
)
_SECRET_NAME = re.compile(
    r"(?:^|[._-])(?:secrets?|credentials?|passwords?|passwd|tokens?|"
    r"api[_-]?keys?|private[_-]?keys?)(?:$|[._-])", re.IGNORECASE
)
_SECRET_SUFFIXES = frozenset((".pem", ".key", ".pfx", ".p12", ".jks", ".kdbx"))
_RESERVED_ROLES = frozenset((
    "brief", *_HELPERS, "start", "end", "__start__", "__end__",
    "iteration", "previous", "feedback", "analyses", "failures",
    "transport", "base_url",
))


def _defaults(prompt: str) -> dict:
    roles = dict(_GENERAL_ROLES)
    return {
        "mode": "general",
        "prompt": prompt,
        "models": dict(zip(roles, _MODELS)),
        "roles": roles,
        "context_files": [],
    }


# Public examples are deliberately independent of the immutable internal defaults.
# Mutating one of these dictionaries cannot alter subsequent resolution results.
DEFAULT_CONFIGURATION = _defaults("Describe the task for the council.")
DEFAULT_GENERAL_MODELS = dict(zip(dict(_GENERAL_ROLES), _MODELS))


def _check_keys(value: dict, allowed: frozenset, label: str) -> None:
    if any(not isinstance(key, str) or key not in allowed for key in value):
        raise ConfigurationError(
            f"{label} has unknown keys; allowed keys: " + ", ".join(sorted(allowed)) + "."
        )


def _text(value: object, label: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigurationError(f"{label} must be a nonempty string.")
    try:
        units = len(value.encode("utf-16-le")) // 2
    except UnicodeEncodeError:
        raise ConfigurationError(f"{label} must contain valid Unicode text.") from None
    if units > limit:
        raise ConfigurationError(f"{label} exceeds {limit} UTF-16 units; shorten it.")
    if any(ord(char) < 32 and char not in "\t\r\n" for char in value):
        raise ConfigurationError(f"{label} contains unsupported control characters.")
    return value.strip()


def _role_map(value: object, label: str) -> dict:
    if not isinstance(value, dict):
        raise ConfigurationError(f"{label} must be an object keyed by role ID.")
    for role in value:
        if (not isinstance(role, str) or not _ROLE_PATTERN.fullmatch(role)
                or role in _RESERVED_ROLES):
            raise ConfigurationError(
                f"{label} contains an invalid role ID; use [a-z][a-z0-9_]{{0,31}} "
                "and avoid brief, START/END and graph state-channel names "
                "(iteration, previous, feedback, analyses, failures). Configure "
                "the intake, advocate and explainer with their own entries."
            )
    return dict(value)


def _helper(name: str, value: object) -> dict | None:
    """Return an enabled helper agent's model and instructions, or None."""
    if value is False:
        return None
    if value is True:
        value = {}
    if not isinstance(value, dict):
        raise ConfigurationError(
            f"{name} must be true, false or an object with model and instructions."
        )
    _check_keys(value, _HELPER_KEYS, name)
    model, instructions = _HELPERS[name]
    return {
        "model": _model(value.get("model", model)),
        "instructions": _text(value.get("instructions", instructions),
                              f"{name.capitalize()} instructions", MAX_ROLE_UNITS),
    }


def _model(value: object) -> str:
    if (
        not isinstance(value, str)
        or not _MODEL_PATTERN.fullmatch(value)
        or "://" in value
        or "//" in value
        or ".." in value
        or value.endswith(("/", ":"))
        or any(
            not seg or seg.startswith(":") or seg.endswith(":")
            for seg in value.split("/", 1)[1].split("/")
        )
        or value.split("/", 1)[0] in {"http", "https", "file", "ftp"}
        or _CREDENTIAL_PATTERN.search(value)
    ):
        raise ConfigurationError(
            "models values must be provider/model identifiers for already connected "
            "models, not commands, URLs or credentials."
        )
    if backend_of(value) == "amp" and value.count("/") != 2:
        raise ConfigurationError(
            "An Amp seat names the Amp model after the prefix, e.g. amp/anthropic/claude-sonnet-4-6."
        )
    return value


def backend_of(model: str) -> str:
    """The backend a model identifier selects: a sign-in backend by prefix, else ``api``."""
    prefix, sep, _ = model.partition("/")
    return prefix if sep and prefix in SIGN_IN_BACKENDS else "api"


def configuration_models(configuration: dict) -> list[str]:
    """Every model a configuration calls: council seats, then enabled helpers."""
    models = list(configuration.get("models", {}).values())
    models += [configuration[name]["model"] for name in _HELPERS if isinstance(configuration.get(name), dict)]
    return models


def uses_amp(configuration: dict) -> bool:
    """Whether any call goes to Amp: the run-wide Amp transport or an ``amp/`` seat."""
    return configuration.get("transport") == "amp" or any(
        backend_of(model) == "amp" for model in configuration_models(configuration)
    )


def _transport(value: object) -> str:
    if not isinstance(value, str) or value not in TRANSPORT_MODES:
        raise ConfigurationError("transport must be api or amp.")
    return value


def _base_url(value: object) -> str:
    message = "base_url must be an http:// or https:// URL without credentials, query, or fragment."
    if not isinstance(value, str):
        raise ConfigurationError(message)
    url = value.strip()
    if not url or any(ord(char) <= 32 or ord(char) == 127 for char in url):
        raise ConfigurationError(message)
    if "?" in url or "#" in url:
        raise ConfigurationError(message)
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    try:
        _ = parsed.port
        host = parsed.hostname
    except ValueError:
        raise ConfigurationError(message) from None
    if (
        scheme not in {"http", "https"}
        or parsed.username is not None
        or parsed.password is not None
        or "@" in parsed.netloc
        or not parsed.netloc
        or not host
        or parsed.query
        or parsed.fragment
    ):
        raise ConfigurationError(message)
    return urlunsplit((scheme, parsed.netloc, parsed.path.rstrip("/"), "", ""))


def _secret_named(path: Path) -> bool:
    return any(
        part.lower().startswith(".env")
        or part.lower() in {".netrc", "_netrc", ".npmrc", ".pypirc", "id_rsa", "id_ed25519"}
        or Path(part).suffix.lower() in _SECRET_SUFFIXES
        or _SECRET_NAME.search(part)
        for part in path.parts
    )


def _context_list(value: object) -> list[str]:
    if not isinstance(value, list):
        raise ConfigurationError("context_files must be a list of nonempty path strings.")
    result = []
    for item in value:
        if (not isinstance(item, str) or not item.strip()
                or any(ord(char) < 32 for char in item)):
            raise ConfigurationError("context_files must be a list of nonempty path strings.")
        if _secret_named(Path(item)):
            raise ConfigurationError("context_files cannot select secret-named files or directories.")
        result.append(item)
    return result


def validate_configuration(value: dict) -> dict:
    """Normalize a partial authoring object or revalidate a resolved configuration.

    Every task requires a prompt. Only resolved configurations carry ``mode``.
    """
    if not isinstance(value, dict):
        raise ConfigurationError("configuration must be a JSON object.")
    _check_keys(value, _NORMALIZED_KEYS, "configuration")
    if value.get("mode", "general") != "general":
        raise ConfigurationError("mode must be general.")
    if "mode" in value and set(value) & _REQUIRED_RESOLVED_KEYS != _REQUIRED_RESOLVED_KEYS:
        raise ConfigurationError("A resolved configuration with mode must include all five fields.")
    normalized = _defaults(_text(value.get("prompt"), "prompt", MAX_PROMPT_UNITS))

    models = _role_map(value.get("models", {}), "models")
    roles = _role_map(value.get("roles", {}), "roles")
    if (set(models) | set(roles)) - set(normalized["models"]):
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
        normalized["models"] = {}
        normalized["roles"] = {"coordinator": normalized["roles"]["coordinator"]}
    for role, model in models.items():
        normalized["models"][role] = _model(model)
    for role, instructions in roles.items():
        normalized["roles"][role] = _text(instructions, "Role instructions", MAX_ROLE_UNITS)
    # Keep coordinator last and preserve the configured specialist order.
    order = [role for role in normalized["models"] if role != "coordinator"] + ["coordinator"]
    normalized["models"] = {role: normalized["models"][role] for role in order}
    normalized["roles"] = {role: normalized["roles"][role] for role in order}
    normalized["context_files"] = _context_list(value.get("context_files", []))
    for name in _HELPERS:
        helper = _helper(name, value.get(name, False))
        if helper is not None:
            normalized[name] = helper
    if "reasoning" in value:
        level = value["reasoning"]
        if not isinstance(level, str) or level not in ("auto", *REASONING_LEVELS):
            raise ConfigurationError("reasoning must be auto, low, medium or high.")
        if level == "auto" and "intake" not in normalized:
            raise ConfigurationError(
                "reasoning auto needs the intake to recommend a level; choose low, "
                "medium or high when the intake is off."
            )
        normalized["reasoning"] = level
    for name in ("advocate", "explainer"):
        if name in normalized and "reasoning" not in normalized:
            raise ConfigurationError(f"{name} needs a reasoning level; add reasoning.")
    if "transport" in value:
        normalized["transport"] = _transport(value["transport"])
        if normalized["transport"] == "amp" and any(
            backend_of(model) != "api" for model in configuration_models(normalized)
        ):
            raise ConfigurationError(
                "With transport amp every seat already runs on Amp; drop the amp/ prefix from model names."
            )
    if "base_url" in value:
        normalized["base_url"] = _base_url(value["base_url"])
    return normalized


def apply_model_overrides(configuration: dict, overrides: list[str]) -> dict:
    """Apply ``role=provider/model`` overrides to a resolved configuration.

    ``all=provider/model`` sets every enabled role and helper; a named role wins over it.
    """
    if not isinstance(overrides, list):
        raise ConfigurationError("model_overrides must be a list of role=provider/model strings.")
    updated = copy.deepcopy(configuration)
    chosen: dict[str, str] = {}
    for override in overrides:
        if not isinstance(override, str) or override.count("=") != 1:
            raise ConfigurationError("Each model override must use role=provider/model syntax.")
        role, model = override.split("=", 1)
        if role in chosen:
            raise ConfigurationError("Duplicate model override; supply each role only once.")
        chosen[role] = _model(model)
    if "all" in chosen and "all" not in updated["models"]:
        everywhere = chosen.pop("all")
        enabled = [*updated["models"], *(name for name in _HELPERS if name in updated)]
        chosen = {**dict.fromkeys(enabled, everywhere), **chosen}
    for role, model in chosen.items():
        # intake=provider/model (or advocate=, explainer=) selects a helper's model.
        if role in _HELPERS:
            if role not in updated:
                raise ConfigurationError(
                    f"Model override names {role}, but {role} is disabled for this run."
                )
            updated[role]["model"] = model
        elif role in updated["models"]:
            updated["models"][role] = model
        else:
            raise ConfigurationError("Model override names an unknown role; select a configured role ID.")
    return validate_configuration(updated)


def _is_os_symlink_prefix(part: Path) -> bool:
    if os.name == "nt":
        return False
    if len(part.parts) == 2:
        return True
    temp_root = Path(os.path.abspath(tempfile.gettempdir()))
    return part in temp_root.parents


def _read_text_file(value: Path, label: str) -> str:
    try:
        raw_path = Path(value)
        if ".." in raw_path.parts:
            raise ConfigurationError(f"{label} must not use parent traversal.")
        path = raw_path.absolute()
        if _secret_named(path):
            raise ConfigurationError(f"{label} cannot be a secret-named file or directory.")
        # Check leaf and non-OS-root ancestors, including Windows junctions.
        for part in (path, *path.parents):
            info = part.lstat()
            if getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
                raise ConfigurationError(f"{label} must not use symbolic links or reparse points.")
            if stat.S_ISLNK(info.st_mode):
                if os.name != "nt" and part != path and _is_os_symlink_prefix(part):
                    continue
                raise ConfigurationError(f"{label} must not use symbolic links or reparse points.")
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode):
            raise ConfigurationError(f"{label} must be a regular, non-symlink file.")
        if before.st_size > MAX_FILE_BYTES:
            raise ConfigurationError(f"{label} exceeds 256 KiB; use a smaller file.")
        with path.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            if (not stat.S_ISREG(opened.st_mode)
                    or (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino)):
                raise ConfigurationError(f"{label} changed during validation; retry with a regular file.")
            if opened.st_size > MAX_FILE_BYTES:
                raise ConfigurationError(f"{label} exceeds 256 KiB; use a smaller file.")
            data = stream.read(MAX_FILE_BYTES + 1)
        if len(data) > MAX_FILE_BYTES:
            raise ConfigurationError(f"{label} exceeds 256 KiB; use a smaller file.")
        return data.decode("utf-8-sig")
    except ConfigurationError:
        raise
    except UnicodeDecodeError:
        raise ConfigurationError(f"{label} must use UTF-8 encoding (a BOM is allowed).") from None
    except (OSError, TypeError, ValueError):
        raise ConfigurationError(
            f"{label} could not be read; supply an accessible regular UTF-8 file."
        ) from None


def _json_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ConfigurationError("Config file has duplicate JSON keys; keep each key once.")
        result[key] = value
    return result


def resolve_configuration(
    config_path: Path | None = None,
    *,
    prompt: str | None = None,
    prompt_file: Path | None = None,
    model_overrides: list[str] | None = None,
    context_files: list[str] | None = None,
    intake: bool | None = None,
    reasoning: str | None = None,
    transport: str | None = None,
    base_url: str | None = None,
    api_base_url: str | None = None,
    run_defaults: bool = False,
) -> dict:
    """Resolve file < CLI precedence, validate and return an independent dict.

    Context paths are selected but never opened here. Their content and file
    safety checks belong to the source-pack builder before snapshotting.

    ``intake`` None follows the config file (no intake when it has no entry).
    True enables the default intake reviewer for a custom prompt whose config
    has no intake entry; an explicit entry in the file, including false, wins.
    False disables the intake.

    ``reasoning`` fixes the level and wins over the config file.
    ``transport`` (``"api"`` or ``"amp"``) and ``base_url``/``api_base_url``
    win over the config file when supplied.
    ``run_defaults`` gives a custom prompt what a new command-line run starts
    with wherever the file is silent: the advocate, the explainer, and a
    reasoning level ("auto" when the intake is on to recommend one, else medium).
    """
    if prompt is not None and prompt_file is not None:
        raise ConfigurationError("Choose only one of prompt and prompt_file; they are mutually exclusive.")
    if base_url is not None and api_base_url is not None and base_url != api_base_url:
        raise ConfigurationError("Choose only one of base_url and api_base_url.")
    effective_base_url = base_url if base_url is not None else api_base_url

    value = {}
    if config_path is not None:
        text = _read_text_file(config_path, "Config file")
        try:
            value = json.loads(text, object_pairs_hook=_json_object)
        except ConfigurationError:
            raise
        except (ValueError, RecursionError):
            raise ConfigurationError("Config file must contain valid JSON; check its syntax.") from None
        if not isinstance(value, dict):
            raise ConfigurationError("Config file must contain a JSON object.")
        _check_keys(value, _INPUT_KEYS, "Config file")
        # Check field types before overrides; the CLI may supply the prompt or flags.
        if "prompt" in value:
            _text(value["prompt"], "prompt", MAX_PROMPT_UNITS)
        for model in _role_map(value.get("models", {}), "models").values():
            _model(model)
        for instructions in _role_map(value.get("roles", {}), "roles").values():
            _text(instructions, "Role instructions", MAX_ROLE_UNITS)
        if "context_files" in value:
            _context_list(value["context_files"])
        if "transport" in value:
            _transport(value["transport"])
        if "base_url" in value:
            _base_url(value["base_url"])
        for name in _HELPERS:
            if name in value:
                _helper(name, value[name])
    if prompt_file is not None:
        value["prompt"] = _read_text_file(prompt_file, "Prompt file")
    elif prompt is not None:
        value["prompt"] = prompt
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
    if effective_base_url is not None:
        value["base_url"] = effective_base_url
    if run_defaults:
        value.setdefault("advocate", True)
        value.setdefault("explainer", True)
        value.setdefault("reasoning", "auto" if value.get("intake", False) is not False else "medium")

    normalized = validate_configuration(value)
    if model_overrides is not None:
        return apply_model_overrides(normalized, model_overrides)
    return validate_configuration(normalized)
