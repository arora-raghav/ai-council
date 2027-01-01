"""Thin, local-only stdlib web UI over AI Council's CLI pipeline and ``state.json``.

Zero runtime dependencies beyond the Python standard library and existing
``ai_council`` modules. Binds strictly to loopback (``127.0.0.1`` / ``localhost`` /
``::1``), never stores or displays API keys or credentials, never exposes
remote tools or repository editing, and derives all persisted run state from
``state.json`` and ``manifest.json``.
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
from pathlib import Path
from typing import Any, Self
from urllib.parse import parse_qs, unquote, urlparse

from .config import (
    _HELPERS,
    DEFAULT_GENERAL_MODELS,
    ConfigurationError,
    apply_model_overrides,
    resolve_configuration,
    validate_configuration,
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
    "style-src 'self' 'unsafe-inline'; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "frame-ancestors 'none'"
)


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


def _model_suggestions() -> list[str]:
    models = [
        *DEFAULT_GENERAL_MODELS.values(),
        *(model for model, _ in _HELPERS.values()),
        *_DEMO_COUNCIL.values(),
        "anthropic/claude-opus-4-6",
        "deepseek/deepseek-reasoner",
        *(example for _, _, example in _PROVIDERS),
    ]
    return sorted(dict.fromkeys(models))


def _env_is_set(name: str) -> bool:
    return bool(os.environ.get(name, "").strip())


def _key_status(model: str, *, base_url: str | None = None, transport: str | None = None) -> dict[str, Any]:
    """Whether ``model``'s API key is in the environment: names of variables only, never values."""
    if transport == "amp":
        return {"status": "amp", "env_vars": []}
    try:
        _, url, _, env_vars = _resolve_route(model, base_url)
    except TransportError:
        return {"status": "unsupported", "env_vars": []}
    set_by = next((name for name in env_vars if _env_is_set(name)), None)
    if set_by is not None:
        status = "set"
    elif model.startswith("ollama/") or _is_local_url(url):
        status = "not_needed"
    else:
        status = "missing"
    return {"status": status, "env_vars": list(env_vars), "set_by": set_by}


def provider_key_status() -> list[dict[str, Any]]:
    """Each API provider and whether its key is set; reports variable names only."""
    result = []
    for provider_id, label, example in _PROVIDERS:
        result.append({"id": provider_id, "label": label, "example_model": example, **_key_status(example)})
    return result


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
        for seat in seats:
            seat["key"] = _key_status(seat["model"], base_url=base_url, transport=transport)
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
        if config.get("transport") == "amp":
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


_INDEX_HTML_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>AI Council</title>
<script src="/app.js"></script>
<style>
  :root {
    color-scheme: light;
    --bg: #f4f6f8;
    --surface: #ffffff;
    --rail: #eceff3;
    --raised: #f7f8fa;
    --text: #17212b;
    --muted: #515d6b;
    --border: #d7dde4;
    --border-strong: #b9c2cc;
    --accent: #1d5bbf;
    --accent-hover: #174b9f;
    --accent-fg: #ffffff;
    --accent-soft: #e5edfa;
    --ok: #146c43;
    --ok-soft: #e1f2e7;
    --warn: #8a4a00;
    --warn-soft: #fcefd9;
    --bad: #b42318;
    --bad-soft: #fcebe9;
    --code-bg: #eef1f4;
    --focus: #1d5bbf;
    --shadow: 0 1px 2px rgba(16, 24, 32, 0.06), 0 2px 8px rgba(16, 24, 32, 0.05);
    --radius: 8px;
    --font: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
    --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    --fs: 15px;
    --fs-sm: 13px;
    --fs-lg: 17px;
    --fs-xl: 21px;
    --s1: 4px;
    --s2: 8px;
    --s3: 12px;
    --s4: 16px;
    --s5: 24px;
    --s6: 32px;
    --control-h: 36px;
  }
  :root[data-theme="dark"] {
    color-scheme: dark;
    --bg: #0f1418;
    --surface: #161c22;
    --rail: #12171c;
    --raised: #1b222a;
    --text: #e4e9ee;
    --muted: #9ba7b3;
    --border: #2a333c;
    --border-strong: #3b4651;
    --accent: #7aa7f5;
    --accent-hover: #9bbdf8;
    --accent-fg: #0b1322;
    --accent-soft: #1b2a42;
    --ok: #67c892;
    --ok-soft: #14301f;
    --warn: #f0b457;
    --warn-soft: #382a12;
    --bad: #ff8d82;
    --bad-soft: #3b1b18;
    --code-bg: #0d1216;
    --focus: #7aa7f5;
    --shadow: 0 1px 2px rgba(0, 0, 0, 0.4);
  }
  :root[data-density="compact"] {
    --fs: 14px;
    --fs-sm: 12.5px;
    --fs-lg: 16px;
    --fs-xl: 19px;
    --s2: 6px;
    --s3: 8px;
    --s4: 12px;
    --s5: 18px;
    --s6: 24px;
    --control-h: 30px;
  }
  * { box-sizing: border-box; }
  html, body { height: 100%; }
  body { margin: 0; font: var(--fs)/1.5 var(--font); color: var(--text); background: var(--bg); -webkit-font-smoothing: antialiased; }
  ::selection { background: var(--accent-soft); color: var(--text); }
  a { color: var(--accent); text-underline-offset: 2px; }
  code, .mono { font-family: var(--mono); font-size: 0.92em; }
  code { background: var(--code-bg); padding: 1px 5px; border-radius: 4px; }
  h1, h2, h3 { line-height: 1.3; text-wrap: balance; margin: 0; }
  h1 { font-size: var(--fs-xl); font-weight: 650; }
  h2 { font-size: var(--fs-lg); font-weight: 650; }
  h3 { font-size: var(--fs); font-weight: 650; }
  p { margin: 0; text-wrap: pretty; }
  :focus-visible { outline: 2px solid var(--focus); outline-offset: 2px; }
  .visually-hidden { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); white-space: nowrap; }
  .skip-link { position: absolute; left: var(--s2); top: -40px; background: var(--surface); padding: var(--s2) var(--s3); border-radius: var(--radius); z-index: 10; }
  .skip-link:focus { top: var(--s2); }

  /* Shell */
  .topbar { position: sticky; top: 0; z-index: 5; display: flex; align-items: center; gap: var(--s3); height: 52px; padding: 0 var(--s4); background: var(--surface); border-bottom: 1px solid var(--border); }
  .brand { display: flex; align-items: baseline; gap: var(--s2); font-weight: 700; font-size: var(--fs-lg); color: var(--text); text-decoration: none; }
  .brand small { font-weight: 500; font-size: var(--fs-sm); color: var(--muted); }
  .topbar nav { margin-left: auto; display: flex; gap: var(--s2); }
  .shell { display: grid; grid-template-columns: minmax(260px, 320px) 1fr; height: calc(100vh - 52px); }
  .sidebar { display: flex; flex-direction: column; min-height: 0; background: var(--rail); border-right: 1px solid var(--border); }
  .sidebar-head { padding: var(--s4) var(--s4) var(--s3); display: grid; gap: var(--s2); border-bottom: 1px solid var(--border); }
  .sidebar-head .row { display: flex; gap: var(--s2); }
  .run-list { list-style: none; margin: 0; padding: var(--s2); overflow-y: auto; flex: 1; }
  .run-list li + li { margin-top: 2px; }
  .run-btn { display: grid; gap: 2px; width: 100%; text-align: left; padding: var(--s2) var(--s3); border: 1px solid transparent; border-radius: var(--radius); background: transparent; color: inherit; font: inherit; cursor: pointer; }
  .run-btn:hover { background: var(--surface); border-color: var(--border); }
  .run-btn[aria-current="true"] { background: var(--surface); border-color: var(--border-strong); box-shadow: var(--shadow); }
  .run-btn .prompt { display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; overflow-wrap: anywhere; }
  .run-btn .meta { font-size: var(--fs-sm); color: var(--muted); display: flex; gap: var(--s2); flex-wrap: wrap; align-items: center; }
  .list-note { padding: var(--s4); color: var(--muted); font-size: var(--fs-sm); }
  main { overflow-y: auto; min-width: 0; }
  main:focus { outline: none; }
  .view { max-width: 920px; margin: 0 auto; padding: var(--s5) var(--s5) var(--s6); }
  .view-head { display: grid; gap: var(--s2); margin-bottom: var(--s5); }
  .lede { color: var(--muted); max-width: 70ch; }

  /* Controls */
  label, .label { display: block; font-weight: 600; font-size: var(--fs-sm); margin-bottom: var(--s1); }
  .hint { color: var(--muted); font-size: var(--fs-sm); font-weight: 400; }
  input[type="text"], input[type="search"], textarea, select {
    width: 100%; min-height: var(--control-h); padding: 6px 10px; border: 1px solid var(--border-strong); border-radius: 6px;
    background: var(--surface); color: var(--text); font: inherit; }
  input::placeholder, textarea::placeholder { color: var(--muted); opacity: 0.85; }
  textarea { resize: vertical; min-height: 96px; line-height: 1.45; }
  input:hover, textarea:hover, select:hover { border-color: var(--muted); }
  input[aria-invalid="true"] { border-color: var(--bad); }
  input[type="checkbox"], input[type="radio"] { accent-color: var(--accent); width: 16px; height: 16px; margin: 0; }
  .check { display: flex; gap: var(--s2); align-items: flex-start; font-weight: 400; font-size: var(--fs); }
  .check input { margin-top: 3px; flex: none; }
  .btn { display: inline-flex; align-items: center; justify-content: center; gap: var(--s2); min-height: var(--control-h); padding: 0 14px;
    border-radius: 6px; border: 1px solid var(--border-strong); background: var(--surface); color: var(--text);
    font: inherit; font-weight: 600; cursor: pointer; text-decoration: none; white-space: nowrap; transition: background-color 150ms ease-out, border-color 150ms ease-out; }
  .btn:hover { background: var(--raised); border-color: var(--muted); }
  .btn.primary { background: var(--accent); border-color: var(--accent); color: var(--accent-fg); }
  .btn.primary:hover { background: var(--accent-hover); border-color: var(--accent-hover); }
  .btn.ghost { border-color: transparent; background: transparent; }
  .btn.ghost:hover { background: var(--raised); }
  .btn.ghost[aria-current="page"] { background: var(--accent-soft); color: var(--accent); }
  .btn.small { min-height: 28px; padding: 0 10px; font-size: var(--fs-sm); }
  .btn:disabled { opacity: 0.55; cursor: not-allowed; }
  .btn-row { display: flex; gap: var(--s2); flex-wrap: wrap; align-items: center; }
  .field { display: grid; gap: 2px; }
  .grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: var(--s4); }
  form .stack, .stack { display: grid; gap: var(--s4); }
  .panel { background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius); padding: var(--s4); }
  .panel + .panel { margin-top: var(--s4); }
  .panel-head { display: flex; align-items: center; justify-content: space-between; gap: var(--s3); flex-wrap: wrap; margin-bottom: var(--s3); }
  details.disclosure > summary { cursor: pointer; font-weight: 600; padding: var(--s2) 0; list-style-position: inside; }
  details.disclosure[open] > summary { margin-bottom: var(--s3); }

  /* Status */
  .pill { display: inline-flex; align-items: center; gap: 6px; padding: 1px 8px; border-radius: 999px; font-size: var(--fs-sm); font-weight: 600; line-height: 1.6;
    background: var(--raised); color: var(--muted); border: 1px solid var(--border); white-space: nowrap; }
  .pill::before { content: ""; width: 7px; height: 7px; border-radius: 50%; background: currentColor; }
  .pill.plain::before { display: none; }
  .pill.ok { background: var(--ok-soft); color: var(--ok); border-color: transparent; }
  .pill.warn { background: var(--warn-soft); color: var(--warn); border-color: transparent; }
  .pill.bad { background: var(--bad-soft); color: var(--bad); border-color: transparent; }
  .pill.info { background: var(--accent-soft); color: var(--accent); border-color: transparent; }
  .notice { display: grid; gap: var(--s1); padding: var(--s3) var(--s4); border-radius: var(--radius); border: 1px solid var(--border); background: var(--raised); }
  .notice.bad { background: var(--bad-soft); border-color: transparent; color: var(--text); }
  .notice.bad strong { color: var(--bad); }
  .notice.warn { background: var(--warn-soft); border-color: transparent; }
  .notice.warn strong { color: var(--warn); }
  .notice.info { background: var(--accent-soft); border-color: transparent; }
  .progress { height: 3px; border-radius: 2px; background: var(--border); overflow: hidden; }
  .progress::after { content: ""; display: block; height: 100%; width: 35%; background: var(--accent); animation: slide 1.4s cubic-bezier(0.16, 1, 0.3, 1) infinite; }
  @keyframes slide { from { transform: translateX(-100%); } to { transform: translateX(300%); } }
  @media (prefers-reduced-motion: reduce) { .progress::after { animation: none; width: 100%; opacity: 0.5; } .btn { transition: none; } }

  /* Council editor */
  .seats { display: grid; grid-template-columns: minmax(150px, 0.8fr) minmax(0, 2fr) minmax(120px, 1fr); border: 1px solid var(--border); border-radius: var(--radius); overflow: hidden; }
  .seats > div { padding: var(--s2) var(--s3); border-top: 1px solid var(--border); display: flex; flex-direction: column; justify-content: center; min-width: 0; }
  .seats > .seat-head { border-top: 0; background: var(--raised); font-size: var(--fs-sm); font-weight: 600; color: var(--muted); }
  .seats > .all-row { background: var(--accent-soft); }
  .seats .seat-name { font-weight: 600; }
  .seats .seat-desc { font-size: var(--fs-sm); color: var(--muted); }
  .seats input { font-family: var(--mono); font-size: 0.9em; }
  .seats input:disabled { opacity: 0.55; }
  .key-cell { font-size: var(--fs-sm); align-items: flex-start; gap: 2px; }
  .key-cell .env { font-family: var(--mono); font-size: 0.9em; color: var(--muted); overflow-wrap: anywhere; }
  .form-actions { display: flex; gap: var(--s3); align-items: center; flex-wrap: wrap; position: sticky; bottom: 0; padding: var(--s3) 0; background: var(--bg); border-top: 1px solid var(--border); margin-top: var(--s2); }
  .form-actions .hint { margin-left: auto; }

  /* Run detail */
  .run-title { font-size: var(--fs-xl); font-weight: 650; overflow-wrap: anywhere; max-width: 75ch; }
  .meta-list { display: flex; flex-wrap: wrap; gap: var(--s1) var(--s4); margin: 0; font-size: var(--fs-sm); color: var(--muted); }
  .meta-list div { display: flex; gap: 6px; }
  .meta-list dt { font-weight: 600; }
  .meta-list dd { margin: 0; font-variant-numeric: tabular-nums; }
  .section { background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius); margin-top: var(--s4); }
  .section > summary { display: flex; align-items: center; gap: var(--s2); padding: var(--s3) var(--s4); cursor: pointer; list-style: none; font-weight: 650; font-size: var(--fs-lg); }
  .section > summary::-webkit-details-marker { display: none; }
  .section > summary::before { content: ""; width: 7px; height: 7px; border-right: 2px solid var(--muted); border-bottom: 2px solid var(--muted); transform: rotate(-45deg); transition: transform 150ms ease-out; flex: none; margin-right: 4px; }
  .section[open] > summary::before { transform: rotate(45deg); }
  .section > summary .count { color: var(--muted); font-weight: 500; font-size: var(--fs); }
  .section-body { padding: 0 var(--s4) var(--s4); display: grid; gap: var(--s4); }
  .prose { max-width: 72ch; display: grid; gap: var(--s2); }
  .prose p { white-space: pre-wrap; }
  .kv { display: grid; grid-template-columns: max-content 1fr; gap: var(--s1) var(--s4); margin: 0; }
  .kv dt { color: var(--muted); font-weight: 600; font-size: var(--fs-sm); padding-top: 1px; }
  .kv dd { margin: 0; }
  .item { border-top: 1px solid var(--border); padding-top: var(--s3); display: grid; gap: var(--s2); }
  .item:first-child { border-top: 0; padding-top: 0; }
  .item-head { display: flex; gap: var(--s2); align-items: baseline; flex-wrap: wrap; }
  .item-head h3 { flex: 1 1 240px; }
  ul.plain { margin: 0; padding-left: 1.2em; }
  .quote { font-family: var(--mono); font-size: 0.88em; background: var(--code-bg); border-radius: 6px; padding: var(--s2) var(--s3); white-space: pre-wrap; overflow-x: auto; margin: 0; }
  table.data { width: 100%; border-collapse: collapse; font-size: var(--fs-sm); }
  table.data th, table.data td { text-align: left; padding: 6px var(--s2); border-bottom: 1px solid var(--border); vertical-align: top; }
  table.data th { color: var(--muted); font-weight: 600; }
  table.data td.num, table.data th.num { text-align: right; font-variant-numeric: tabular-nums; }
  .table-wrap { overflow-x: auto; }
  .empty { display: grid; gap: var(--s3); justify-items: start; padding: var(--s6) 0; max-width: 60ch; }
  .alert-slot:empty, #form-error:empty { display: none; }
  .skeleton { height: 14px; border-radius: 4px; background: var(--border); opacity: 0.6; }

  /* Settings */
  .radio-row { display: flex; gap: var(--s4); flex-wrap: wrap; }
  .layout-list { list-style: none; margin: 0; padding: 0; border: 1px solid var(--border); border-radius: var(--radius); }
  .layout-list li { display: flex; align-items: center; gap: var(--s3); padding: var(--s2) var(--s3); border-top: 1px solid var(--border); }
  .layout-list li:first-child { border-top: 0; }
  .layout-list .name { flex: 1; font-weight: 600; }

  /* Narrow screens: the run list becomes its own view. */
  .only-narrow { display: none; }
  @media (min-width: 861px) { body { overflow: hidden; } }
  @media (max-width: 860px) {
    .shell { grid-template-columns: minmax(0, 1fr); height: auto; }
    .topbar { gap: var(--s2); padding: 0 var(--s3); }
    .topbar nav { gap: 2px; }
    .topbar nav .btn { padding: 0 10px; }
    .layout-list li { flex-wrap: wrap; }
    .layout-list .name { flex-basis: 100%; }
    .hide-narrow { display: none; }
    .sidebar { border-right: 0; min-height: calc(100vh - 52px); }
    body:not([data-view="runs"]) .sidebar { display: none; }
    body[data-view="runs"] main { display: none; }
    .only-narrow { display: inline-flex; }
    .view { padding: var(--s4); }
    .grid-2 { grid-template-columns: 1fr; }
    .seats { grid-template-columns: 1fr; }
    .seats > .seat-head { display: none; }
    .seats > div { border-top: 0; padding-top: 2px; padding-bottom: 2px; }
    .seats > div.seat-label { border-top: 1px solid var(--border); padding-top: var(--s3); }
    .seats > div.key-cell { padding-bottom: var(--s3); }
    .brand small { display: none; }
    input[type="text"], input[type="search"], textarea, select { font-size: 16px; }
  }
</style>
</head>
<body data-csrf="__CSRF_TOKEN__" data-view="loading">
<a class="skip-link" href="#main">Skip to content</a>
<header class="topbar">
  <a class="brand" href="#/">AI Council <small>local</small></a>
  <nav aria-label="Primary">
    <a class="btn ghost only-narrow" href="#/runs" data-nav="runs">Runs</a>
    <a class="btn ghost" href="#/new" data-nav="new">New run</a>
    <a class="btn ghost" href="#/settings" data-nav="settings">Settings</a>
  </nav>
</header>
<div class="shell">
  <aside class="sidebar" aria-label="Saved runs">
    <div class="sidebar-head">
      <label class="visually-hidden" for="history-query">Search runs</label>
      <input id="history-query" type="search" placeholder="Search runs  ( / )" autocomplete="off">
      <div class="row">
        <label class="visually-hidden" for="history-status">Status</label>
        <select id="history-status">
          <option value="">All statuses</option>
          <option value="complete">Complete</option>
          <option value="running">Running</option>
          <option value="blocked">Blocked</option>
          <option value="iteration_limit">Round limit reached</option>
        </select>
      </div>
    </div>
    <ul id="runs-list" class="run-list" aria-live="polite"></ul>
  </aside>
  <main id="main" tabindex="-1"></main>
</div>
<datalist id="model-suggestions"></datalist>
</body>
</html>
"""

# Raw string: the JavaScript keeps its own backslash escapes.
_APP_JS = r"""(function () {
  "use strict";

  // Preferences live only in this browser. They hold display choices and model IDs, never keys.
  const PREFS_KEY = "ai-council.ui.v1";
  const SECTIONS = [
    { id: "answer", label: "Answer" },
    { id: "recommendations", label: "Recommendations" },
    { id: "disagreements", label: "Disagreements" },
    { id: "advocate", label: "Devil's Advocate" },
    { id: "followups", label: "Follow-up questions" },
    { id: "usage", label: "Council and usage" },
  ];
  const DEFAULT_PREFS = {
    theme: "system",
    density: "comfortable",
    sectionOrder: SECTIONS.map((s) => s.id),
    sectionOpen: { answer: true, recommendations: true, disagreements: true, advocate: true, followups: true, usage: false },
    councilModels: {},
  };

  function loadPrefs() {
    let saved = {};
    try { saved = JSON.parse(window.localStorage.getItem(PREFS_KEY) || "{}") || {}; } catch (e) { saved = {}; }
    const prefs = Object.assign({}, DEFAULT_PREFS, saved);
    prefs.sectionOpen = Object.assign({}, DEFAULT_PREFS.sectionOpen, saved.sectionOpen || {});
    const known = SECTIONS.map((s) => s.id);
    const order = Array.isArray(saved.sectionOrder) ? saved.sectionOrder.filter((id) => known.includes(id)) : [];
    prefs.sectionOrder = order.concat(known.filter((id) => !order.includes(id)));
    if (!prefs.councilModels || typeof prefs.councilModels !== "object") prefs.councilModels = {};
    return prefs;
  }
  function savePrefs() {
    try { window.localStorage.setItem(PREFS_KEY, JSON.stringify(prefs)); } catch (e) { /* storage disabled */ }
  }
  const systemDark = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;
  function applyAppearance() {
    const root = document.documentElement;
    const dark = prefs.theme === "dark" || (prefs.theme === "system" && systemDark && systemDark.matches);
    root.dataset.theme = dark ? "dark" : "light";
    root.dataset.density = prefs.density === "compact" ? "compact" : "comfortable";
  }
  const prefs = loadPrefs();
  applyAppearance();  // Runs in <head>, before first paint.
  if (systemDark && systemDark.addEventListener) systemDark.addEventListener("change", applyAppearance);

  // ---------------------------------------------------------------- helpers
  let csrf = "";
  let meta = null;
  let providers = null;
  let runs = [];
  let currentRunId = null;
  let pollTimer = null;
  let previewTimer = null;
  let previewSeq = 0;
  let main = null;

  function h(tag, attrs) {
    const node = document.createElement(tag);
    if (attrs) {
      Object.entries(attrs).forEach(([k, v]) => {
        if (v === null || v === undefined || v === false) return;
        if (k === "class") node.className = v;
        else if (k === "text") node.textContent = String(v);
        else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
        else node.setAttribute(k, v === true ? "" : String(v));
      });
    }
    for (let i = 2; i < arguments.length; i++) append(node, arguments[i]);
    return node;
  }
  function append(node, child) {
    if (child === null || child === undefined || child === false) return;
    if (Array.isArray(child)) { child.forEach((c) => append(node, c)); return; }
    node.appendChild(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  function byId(id) { return document.getElementById(id); }

  async function api(path, options) {
    const opts = Object.assign({ headers: {} }, options || {});
    if (opts.method && opts.method !== "GET") {
      opts.headers["X-CSRF-Token"] = csrf;
      opts.headers["Content-Type"] = "application/json";
    }
    let resp;
    try {
      resp = await fetch(path, opts);
    } catch (e) {
      throw new Error("Cannot reach the local AI Council server. Is `ai-council ui` still running?");
    }
    const type = resp.headers.get("content-type") || "";
    const data = type.includes("application/json") ? await resp.json() : await resp.text();
    if (resp.status === 403 && data && String(data.error || "").includes("CSRF")) {
      throw new Error("This page is out of date: the AI Council server restarted. Reload the page and try again.");
    }
    if (!resp.ok) throw new Error((data && data.error) ? data.error : ("Request failed (HTTP " + resp.status + ")."));
    return data;
  }

  const STATUS = {
    complete: ["Complete", "ok"],
    running: ["Running", "info"],
    prepared: ["Prepared", "plain"],
    blocked: ["Blocked", "bad"],
    error: ["Failed", "bad"],
    iteration_limit: ["Round limit reached", "warn"],
  };
  function statusPill(status) {
    const [label, tone] = STATUS[status] || [String(status || "Unknown").replace(/_/g, " "), "plain"];
    return h("span", { class: "pill " + tone, text: label });
  }
  const FINDING_STATUS = {
    accepted: ["Accepted", "ok"],
    needs_confirmation: ["Needs confirmation", "warn"],
    rejected: ["Rejected", "bad"],
    unresolved: ["Unresolved", "plain"],
  };
  const DECISIONS = { propose: "Proposed", verify_first: "Verify first", measure_first: "Measure first", reject: "Reject" };
  const STAGES = {
    running: "Council is working", resuming: "Resuming", follow_up: "Answering follow-up",
    writing_reports: "Writing reports", complete: "Complete", error: "Failed",
  };
  function humanize(value) { return String(value || "").replace(/_/g, " "); }
  function duration(ms) {
    if (ms === null || ms === undefined) return "";
    const s = Math.round(ms / 1000);
    if (s < 60) return s + "s";
    const m = Math.floor(s / 60);
    return m + "m " + (s % 60) + "s";
  }
  function when(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (isNaN(d)) return "";
    const diff = (Date.now() - d.getTime()) / 1000;
    if (diff < 60) return "just now";
    if (diff < 3600) return Math.floor(diff / 60) + " min ago";
    if (diff < 86400) return Math.floor(diff / 3600) + " h ago";
    return d.toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
  }
  function money(v) {
    if (typeof v !== "number") return "";
    return v < 0.01 ? "<$0.01" : "$" + v.toFixed(2);
  }
  function numberFmt(v) { return typeof v === "number" ? v.toLocaleString() : ""; }
  function seatLabel(id) {
    const seat = meta && meta.seats.find((s) => s.id === id);
    return seat ? seat.label : humanize(id).replace(/\b\w/g, (c) => c.toUpperCase());
  }

  // ---------------------------------------------------------------- routing
  function route() {
    const hash = location.hash || "#/";
    const parts = hash.slice(2).split("/");
    const narrow = window.matchMedia("(max-width: 860px)").matches;
    stopPolling();
    if (parts[0] === "new") return showNew();
    if (parts[0] === "settings") return showSettings();
    if (parts[0] === "run" && parts[1]) return showRun(decodeURIComponent(parts[1]));
    if (parts[0] === "runs" || narrow) return setView("runs", null);
    if (runs.length) return showRun(runs[0].folder);
    return showNew();
  }
  function setView(view, content) {
    document.body.dataset.view = view;
    document.querySelectorAll("[data-nav]").forEach((a) => {
      if (a.dataset.nav === view) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
    });
    if (view !== "run") currentRunId = null;
    markCurrentRun();
    if (content) {
      main.replaceChildren(content);
    }
  }
  function focusMain() { main.focus({ preventScroll: true }); main.scrollTop = 0; }

  // ---------------------------------------------------------------- run list
  async function loadRuns() {
    const params = new URLSearchParams();
    const q = byId("history-query").value.trim();
    const st = byId("history-status").value;
    if (q) params.set("query", q);
    if (st) params.set("status", st);
    const list = byId("runs-list");
    try {
      const data = await api("/api/runs?" + params.toString());
      runs = data.runs || [];
    } catch (err) {
      list.replaceChildren(h("li", { class: "list-note" }, h("strong", { text: "Could not load runs. " }), err.message));
      return;
    }
    renderRunList(q || st);
  }
  function renderRunList(filtered) {
    const list = byId("runs-list");
    if (!runs.length) {
      list.replaceChildren(h("li", { class: "list-note" }, filtered
        ? "No runs match this search."
        : ["No runs yet. Runs you start here or with the ", h("code", { text: "ai-council" }), " command appear in this list."]));
      return;
    }
    list.replaceChildren(...runs.map((run) => {
      const live = run.live && run.live.active;
      const usage = run.usage || {};
      const models = new Set(Object.values(run.models || {}));
      return h("li", null, h("button", {
        type: "button", class: "run-btn", "data-run": run.folder,
        onclick: () => { location.hash = "#/run/" + encodeURIComponent(run.folder); },
      },
      h("span", { class: "prompt", text: run.prompt || run.folder }),
      h("span", { class: "meta" },
        statusPill(live ? "running" : run.status),
        h("span", { text: when(run.started_at) }),
        models.size ? h("span", { text: models.size + (models.size === 1 ? " model" : " models") }) : null,
        usage.estimated_cost_usd ? h("span", { text: money(usage.estimated_cost_usd) }) : null)));
    }));
    markCurrentRun();
  }
  function markCurrentRun() {
    document.querySelectorAll(".run-btn").forEach((b) => {
      if (b.dataset.run === currentRunId) b.setAttribute("aria-current", "true"); else b.removeAttribute("aria-current");
    });
  }

  // ---------------------------------------------------------------- new run
  function seatInputs() { return Array.from(document.querySelectorAll("[data-seat]")); }
  function collectModels() {
    const models = {};
    seatInputs().forEach((input) => {
      const v = input.value.trim();
      if (v && !input.disabled) models[input.dataset.seat] = v;
    });
    return models;
  }
  function collectForm() {
    return {
      prompt: byId("prompt").value,
      preset: byId("preset").value || null,
      reasoning: byId("reasoning").value,
      transport: byId("transport").value,
      models: collectModels(),
      repo: byId("repo").value.trim() || null,
      context_files: byId("context-files").value.split(/\r?\n/).map((s) => s.trim()).filter(Boolean),
      skip_intake: byId("skip-intake").checked,
      prepare_only: byId("prepare-only").checked,
    };
  }

  function showNew() {
    const reasoningOptions = meta.reasoning_levels.map((level) => {
      const rounds = meta.reasoning_rounds[level];
      const text = level === "auto" ? "Auto (intake recommends a level)"
        : level.charAt(0).toUpperCase() + level.slice(1) + " · " + rounds + (rounds === 1 ? " round" : " rounds");
      return h("option", { value: level, selected: level === "medium", text: text });
    });
    const presetOptions = [h("option", { value: "", text: "General council" })].concat(
      meta.presets.map((p) => h("option", { value: p.name, title: p.description || "", text: humanize(p.name).replace(/-/g, " ") + (p.builtin ? "" : " (yours)") })));

    const seatRows = [];
    seatRows.push(h("div", { class: "seat-head" }, "Seat"), h("div", { class: "seat-head" }, "Model"), h("div", { class: "seat-head" }, "API key"));
    meta.seats.forEach((seat) => {
      const rowClass = seat.id === "all" ? " all-row" : "";
      const inputId = "model-" + seat.id;
      seatRows.push(
        h("div", { class: "seat-label" + rowClass },
          h("label", { for: inputId, class: "seat-name", text: seat.label }),
          h("span", { class: "seat-desc", id: inputId + "-desc", text: seat.description })),
        h("div", { class: rowClass.trim() || null },
          h("input", {
            id: inputId, type: "text", "data-seat": seat.id, list: "model-suggestions", spellcheck: "false",
            autocomplete: "off", autocapitalize: "off", "aria-describedby": inputId + "-desc " + inputId + "-key",
            placeholder: seat.id === "all" ? "provider/model, e.g. openrouter/anthropic/claude-sonnet-4-6" : (seat.default_model || ""),
            value: prefs.councilModels[seat.id] || "",
          })),
        h("div", { class: "key-cell" + rowClass, id: inputId + "-key" }, seat.id === "all" ? h("span", { class: "hint", text: "Blank seats use this" }) : h("div", { class: "skeleton", style: "width:70%" })));
    });

    const form = h("form", { id: "new-run-form", class: "stack", novalidate: true },
      h("div", { class: "field" },
        h("label", { for: "prompt" }, "What should the council decide or review?"),
        h("textarea", { id: "prompt", required: true, rows: "5", placeholder: "e.g. Should we bound the worker queue or autoscale consumers? Review the attached handler for safety." })),
      h("div", { class: "grid-2" },
        h("div", { class: "field" }, h("label", { for: "preset" }, "Preset"), h("select", { id: "preset" }, presetOptions),
          h("span", { class: "hint", id: "preset-desc" })),
        h("div", { class: "field" }, h("label", { for: "reasoning" }, "Reasoning level"), h("select", { id: "reasoning" }, reasoningOptions),
          h("span", { class: "hint", text: "More rounds mean more debate and more model calls." }))),
      h("section", { class: "panel", "aria-labelledby": "council-h" },
        h("div", { class: "panel-head" },
          h("div", null, h("h2", { id: "council-h", text: "Council" }),
            h("p", { class: "hint", text: "Pick a model per seat, or leave a seat blank for the default. Any provider/model ID works." })),
          h("div", { class: "btn-row" },
            h("button", { type: "button", class: "btn small", id: "use-demo", text: "Use six-vendor demo council" }),
            h("button", { type: "button", class: "btn small ghost", id: "clear-models", text: "Clear models" }))),
        h("div", { class: "seats", role: "group", "aria-label": "Model per seat" }, seatRows),
        h("div", { id: "preview-notice", "aria-live": "polite", style: "margin-top: 12px" })),
      h("details", { class: "disclosure" },
        h("summary", null, "Attach code or documents ", h("span", { class: "hint", text: "(optional)" })),
        h("div", { class: "stack" },
          h("div", { class: "field" }, h("label", { for: "repo" }, "Repository folder"),
            h("input", { id: "repo", type: "text", placeholder: "/path/to/repo", spellcheck: "false", autocomplete: "off" })),
          h("div", { class: "field" }, h("label", { for: "context-files" }, "Files to include ", h("span", { class: "hint", text: "one path per line, relative to the folder" })),
            h("textarea", { id: "context-files", rows: "3", placeholder: "src/app.py", spellcheck: "false" })))),
      h("details", { class: "disclosure" },
        h("summary", null, "Advanced"),
        h("div", { class: "stack" },
          h("div", { class: "field", style: "max-width: 320px" }, h("label", { for: "transport" }, "Transport"),
            h("select", { id: "transport" }, h("option", { value: "api", text: "API (provider keys from environment)" }), h("option", { value: "amp", text: "Amp workspace" }))),
          h("label", { class: "check" }, h("input", { id: "skip-intake", type: "checkbox" }),
            h("span", null, "Skip intake questions ", h("span", { class: "hint", text: "In the web UI the intake's questions are answered with stated assumptions." }))),
          h("label", { class: "check" }, h("input", { id: "prepare-only", type: "checkbox" }),
            h("span", null, "Prepare the snapshot only ", h("span", { class: "hint", text: "No model calls; resume the run later." }))))),
      h("div", { id: "form-error", role: "alert" }),
      h("div", { class: "form-actions" },
        h("button", { type: "submit", class: "btn primary", id: "submit-run", text: "Start run" }),
        h("span", { class: "hint", text: "Ctrl or ⌘ + Enter to start" })));

    const view = h("div", { class: "view" },
      h("div", { class: "view-head" },
        h("h1", { text: "New run" }),
        runs.length ? null : h("p", { class: "lede", text: "Three specialists analyze your question, critique each other's work blind, and a coordinator writes one answer. A Devil's Advocate challenges it, and an Explainer restates it in plain language. Models only read what you send; nothing in your repository is changed." })),
      form);
    setView("new", view);

    const presetSel = byId("preset");
    const describePreset = () => {
      const p = meta.presets.find((x) => x.name === presetSel.value);
      byId("preset-desc").textContent = p ? (p.description || "") : "Analyst, Critic and Practical specialists with a Coordinator.";
    };
    describePreset();
    presetSel.addEventListener("change", () => { describePreset(); schedulePreview(); });
    byId("skip-intake").addEventListener("change", () => { syncIntakeSeat(); schedulePreview(); });
    ["reasoning", "transport"].forEach((id) => byId(id).addEventListener("change", schedulePreview));
    seatInputs().forEach((input) => input.addEventListener("input", () => {
      prefs.councilModels = collectModels();
      savePrefs();
      schedulePreview();
    }));
    byId("prepare-only").addEventListener("change", () => {
      byId("submit-run").textContent = byId("prepare-only").checked ? "Prepare snapshot" : "Start run";
    });
    byId("use-demo").addEventListener("click", () => {
      seatInputs().forEach((input) => { input.value = meta.demo_council[input.dataset.seat] || ""; });
      prefs.councilModels = collectModels(); savePrefs(); schedulePreview();
    });
    byId("clear-models").addEventListener("click", () => {
      seatInputs().forEach((input) => { input.value = ""; });
      prefs.councilModels = {}; savePrefs(); schedulePreview();
    });
    form.addEventListener("submit", submitRun);
    form.addEventListener("keydown", (evt) => {
      if (evt.key === "Enter" && (evt.metaKey || evt.ctrlKey)) { evt.preventDefault(); form.requestSubmit(); }
    });
    syncIntakeSeat();
    schedulePreview(0);
    focusMain();
    byId("prompt").focus();
  }
  function syncIntakeSeat() {
    const intake = byId("model-intake");
    if (!intake) return;
    const off = byId("skip-intake").checked;
    intake.disabled = off;
    byId("model-intake-desc").textContent = off ? "Off: intake questions are skipped" : "Asks clarifying questions first";
  }
  function schedulePreview(delay) {
    clearTimeout(previewTimer);
    previewTimer = setTimeout(runPreview, delay === undefined ? 300 : delay);
  }
  function keyCell(key, hideEnv) {
    if (!key) return null;
    if (key.status === "set") return h("span", { class: "pill ok", text: "Key set" });
    if (key.status === "not_needed") return h("span", { class: "pill plain", text: "No key needed" });
    if (key.status === "amp") return h("span", { class: "pill plain", text: "Via Amp" });
    if (key.status === "unsupported") return h("span", { class: "pill warn", text: "Unknown provider" });
    const vars = key.env_vars || [];
    if (hideEnv) return h("span", { class: "pill bad", text: "Key missing" });
    return [h("span", { class: "pill bad", text: "Key missing" }), h("span", { class: "env", title: vars.join(" or "), text: vars[0] || "" })];
  }
  async function runPreview() {
    const seq = ++previewSeq;
    const notice = byId("preview-notice");
    if (!notice) return;
    const body = collectForm();
    let data;
    try {
      data = await api("/api/preview", { method: "POST", body: JSON.stringify(body) });
    } catch (err) {
      if (seq !== previewSeq) return;
      notice.replaceChildren(h("div", { class: "notice bad" }, h("strong", { text: "This council can't start yet." }), h("span", { text: err.message })));
      return;
    }
    if (seq !== previewSeq || !byId("preview-notice")) return;
    const bySeat = {};
    data.seats.forEach((s) => { bySeat[s.id] = s; });
    meta.seats.forEach((seat) => {
      if (seat.id === "all") return;
      const input = byId("model-" + seat.id);
      const cell = byId("model-" + seat.id + "-key");
      const resolved = bySeat[seat.id];
      if (!resolved) {
        input.placeholder = "Not used in this run";
        cell.replaceChildren(h("span", { class: "hint", text: "Off" }));
        return;
      }
      input.placeholder = resolved.model;
      cell.replaceChildren(...[].concat(keyCell(resolved.key)));
    });
    const missing = data.seats.filter((s) => s.key.status === "missing");
    if (!missing.length) {
      notice.replaceChildren(h("p", { class: "hint", text: data.seats.length + " seats ready · reasoning " + (data.reasoning || "default") + " · " + (data.transport === "amp" ? "Amp workspace" : "provider APIs") + "." }));
      return;
    }
    notice.replaceChildren(h("div", { class: "notice warn" },
      h("strong", { text: missing.length === 1 ? "1 seat has no API key." : missing.length + " seats have no API key." }),
      h("span", null, missing.map((s) => s.label).join(", ") + " would fail. Set ",
        data.missing_keys.map((k, i) => [i ? ", " : "", h("code", { text: k })]),
        " in the shell that runs ", h("code", { text: "ai-council ui" }), " and restart it, or pick other models",
        missing.some((s) => s.id === "intake") ? ". To run without the Intake, tick Skip intake questions under Advanced. " : ". ",
        h("a", { href: "#/settings", text: "See provider keys" }))));
  }
  async function submitRun(evt) {
    evt.preventDefault();
    const errBox = byId("form-error");
    errBox.replaceChildren();
    const prompt = byId("prompt");
    if (!prompt.value.trim()) {
      prompt.setAttribute("aria-invalid", "true");
      errBox.replaceChildren(h("div", { class: "notice bad" }, h("strong", { text: "Describe the task first." }), h("span", { text: "The council needs a question or something to review." })));
      prompt.focus();
      return;
    }
    prompt.removeAttribute("aria-invalid");
    const btn = byId("submit-run");
    const label = btn.textContent;
    btn.disabled = true;
    btn.textContent = "Starting…";
    try {
      const created = await api("/api/runs", { method: "POST", body: JSON.stringify(collectForm()) });
      await loadRuns();
      location.hash = "#/run/" + encodeURIComponent(created.run_id);
    } catch (err) {
      errBox.replaceChildren(h("div", { class: "notice bad" }, h("strong", { text: "The run did not start." }), h("span", { text: err.message })));
      btn.disabled = false;
      btn.textContent = label;
    }
  }

  // ---------------------------------------------------------------- run detail
  function stopPolling() { if (pollTimer) { clearTimeout(pollTimer); pollTimer = null; } }
  async function showRun(runId, quiet) {
    currentRunId = runId;
    if (!quiet) {
      setView("run", h("div", { class: "view", "aria-busy": "true" },
        h("div", { class: "stack" }, h("div", { class: "skeleton", style: "width:40%;height:22px" }), h("div", { class: "skeleton", style: "width:70%" }), h("div", { class: "skeleton", style: "width:55%" }))));
      currentRunId = runId;
      markCurrentRun();
    }
    let data;
    try {
      data = await api("/api/runs/" + encodeURIComponent(runId));
    } catch (err) {
      if (currentRunId !== runId) return;
      setView("run", h("div", { class: "view" }, h("div", { class: "notice bad" }, h("strong", { text: "Could not open this run." }), h("span", { text: err.message })),
        h("p", { style: "margin-top:16px" }, h("a", { href: "#/new", text: "Start a new run" }))));
      currentRunId = runId;
      return;
    }
    if (currentRunId !== runId) return;
    const wasActive = main.dataset.active === "true";
    const openState = quiet ? captureOpenSections() : null;
    const scroll = main.scrollTop;
    setView("run", renderRun(data));
    currentRunId = runId;
    markCurrentRun();
    if (openState) restoreOpenSections(openState);
    if (quiet) main.scrollTop = scroll; else focusMain();
    const active = Boolean(data.live && data.live.active);
    main.dataset.active = String(active);
    if (active) {
      pollTimer = setTimeout(() => showRun(runId, true), 1500);
    } else if (wasActive && quiet) {
      loadRuns();
    }
  }
  function captureOpenSections() {
    const state = {};
    main.querySelectorAll("details[data-section]").forEach((d) => { state[d.dataset.section] = d.open; });
    return state;
  }
  function restoreOpenSections(state) {
    main.querySelectorAll("details[data-section]").forEach((d) => {
      if (d.dataset.section in state) d.open = state[d.dataset.section];
    });
  }

  function renderRun(data) {
    const r = data.report;
    const live = data.live;
    const active = Boolean(live && live.active);
    const runPath = "/api/runs/" + encodeURIComponent(data.run_id);
    const listed = runs.find((x) => x.folder === data.run_id) || {};
    const usage = (r && r.usage) || listed.usage || {};
    const status = active ? "running" : (live && live.error ? "error" : data.status);

    const metaItems = [["Run", h("span", { class: "mono", text: data.run_id })]];
    const started = (r && r.started_at) || listed.started_at;
    if (started) metaItems.push(["Started", new Date(started).toLocaleString()]);
    if (listed.duration_ms) metaItems.push(["Took", duration(listed.duration_ms)]);
    if (r && r.reasoning && r.reasoning.level) metaItems.push(["Reasoning", r.reasoning.level]);
    if (usage.estimated_cost_usd) metaItems.push(["Est. cost", money(usage.estimated_cost_usd)]);
    if (usage.total_tokens) metaItems.push(["Tokens", numberFmt(usage.total_tokens)]);

    const actions = h("div", { class: "btn-row" });
    if (r && !active) {
      actions.append(
        h("a", { class: "btn small", href: runPath + "/report.md", target: "_blank", rel: "noopener", text: "Markdown" }),
        h("a", { class: "btn small", href: runPath + "/report.json", target: "_blank", rel: "noopener", text: "JSON" }),
        h("a", { class: "btn small", href: runPath + "/report.sarif", target: "_blank", rel: "noopener", text: "SARIF" }));
    }
    const resumeErr = h("div", { role: "alert", class: "alert-slot" });
    if (!active && ["running", "prepared", "blocked"].includes(data.status)) {
      const resume = h("button", { type: "button", class: "btn small primary", text: data.status === "prepared" ? "Start run" : "Resume" });
      resume.addEventListener("click", async () => {
        resume.disabled = true;
        resumeErr.replaceChildren();
        try {
          await api(runPath + "/resume", { method: "POST", body: "{}" });
          showRun(data.run_id, true);
          loadRuns();
        } catch (err) {
          resume.disabled = false;
          resumeErr.replaceChildren(h("div", { class: "notice bad" }, h("strong", { text: "Could not resume." }), h("span", { text: err.message })));
        }
      });
      actions.prepend(resume);
    }

    const head = h("div", { class: "view-head" },
      h("div", { class: "btn-row" }, statusPill(status)),
      h("h1", { class: "run-title", text: (r && r.task) || listed.prompt || data.run_id }),
      h("dl", { class: "meta-list" }, metaItems.map(([k, v]) => h("div", null, h("dt", { text: k }), h("dd", null, v)))),
      actions.children.length ? actions : null, resumeErr);

    const body = h("div", null);
    if (active) {
      body.append(h("div", { class: "notice info", role: "status" },
        h("strong", { text: (STAGES[live.stage] || humanize(live.stage)) + " · " + duration(live.elapsed_ms) }),
        h("span", { class: "hint", text: "This page updates by itself. You can leave it; the run continues in the background." }),
        h("div", { class: "progress", "aria-hidden": "true" })));
      const ops = Object.entries(data.operations || {});
      if (ops.length) {
        const done = ops.filter(([, op]) => op && op.status === "done").length;
        body.append(h("div", { class: "section", style: "padding: 12px 16px" },
          h("h2", { style: "margin-bottom:8px", text: "Calls so far (" + done + " done)" }),
          h("div", { class: "table-wrap" }, h("table", { class: "data" },
            h("thead", null, h("tr", null, h("th", { text: "Call" }), h("th", { text: "Seat" }), h("th", { text: "Model" }), h("th", { text: "Status" }))),
            h("tbody", null, ops.map(([name, op]) => h("tr", null,
              h("td", { class: "mono", text: name }),
              h("td", { text: op && op.role ? seatLabel(op.role) : "" }),
              h("td", { class: "mono", text: (op && op.model) || "" }),
              h("td", null, h("span", { class: "pill " + (op && op.status === "done" ? "ok" : op && op.status === "rejected" ? "bad" : "plain"), text: humanize(op && op.status) })))))))));
      }
    }
    if (live && live.error) {
      body.append(h("div", { class: "notice bad", role: "alert" }, h("strong", { text: "The run stopped with an error." }), h("span", { text: live.error })));
    }
    if (r && r.blocked_reason) {
      body.append(h("div", { class: "notice bad", style: "margin-top:12px" },
        h("strong", { text: "Blocked: some model calls did not finish." }),
        h("span", { text: r.blocked_reason }),
        h("span", { class: "hint" }, "Resume retries calls that were refused. For calls with an unknown outcome, run ",
          h("code", { text: "ai-council recover --run-dir <run folder>" }), " first.")));
    }
    if (r && r.status === "iteration_limit" && !active) {
      body.append(h("div", { class: "notice warn", style: "margin-top:12px" },
        h("strong", { text: "The council used all its rounds without marking the answer complete." }),
        h("span", { text: "Treat the answer below as a draft, or ask a follow-up to close the open points." })));
    }
    if (!r) {
      if (!active) {
        body.append(h("div", { class: "empty" },
          h("h2", { text: data.status === "prepared" ? "Snapshot prepared" : "No report yet" }),
          h("p", { class: "lede", text: data.status === "prepared"
            ? "The context snapshot is saved, and no model has been called. Start the run when you are ready."
            : "This run has not written its results yet." })));
      }
      return h("div", { class: "view" }, head, body);
    }

    const builders = { answer: answerSection, recommendations: recommendationsSection, disagreements: disagreementsSection,
      advocate: advocateSection, followups: followUpSection, usage: usageSection };
    prefs.sectionOrder.forEach((id) => {
      const built = builders[id](r, data, active);
      if (!built) return;
      if (active && (built.count === 0 || built.empty)) return;  // Don't show "nothing found" mid-run.
      const label = SECTIONS.find((s) => s.id === id).label;
      body.append(h("details", { class: "section", "data-section": id, open: prefs.sectionOpen[id] !== false },
        h("summary", null, h("span", { text: label }), built.count !== undefined ? h("span", { class: "count", text: "(" + built.count + ")" }) : null),
        h("div", { class: "section-body" }, built.content)));
    });
    return h("div", { class: "view" }, head, body);
  }

  function paragraphs(text) { return String(text || "").split(/\n{2,}/).filter(Boolean).map((t) => h("p", { text: t })); }

  function answerSection(r) {
    const parts = [];
    const ex = r.explainer || {};
    if (ex.plain_answer) {
      parts.push(h("div", { class: "prose" }, h("h3", { text: "In plain language" }), paragraphs(ex.plain_answer),
        (ex.example || ex.next_step) ? h("dl", { class: "kv" },
          ex.example ? [h("dt", { text: "Example" }), h("dd", { text: ex.example })] : null,
          ex.next_step ? [h("dt", { text: "Next step" }), h("dd", { text: ex.next_step })] : null) : null));
    }
    const c = r.consensus || {};
    if (c.summary || c.answer) {
      parts.push(h("div", { class: "prose" }, h("h3", { text: "Council answer" }),
        c.summary ? h("p", null, h("strong", { text: c.summary })) : null, paragraphs(c.answer)));
    }
    if (c.unresolved && c.unresolved.length) {
      parts.push(h("div", { class: "prose" }, h("h3", { text: "Still open" }), h("ul", { class: "plain" }, c.unresolved.map((u) => h("li", { text: u })))));
    }
    if (!parts.length) return { empty: true, content: h("p", { class: "hint", text: "No answer was recorded." }) };
    return { content: parts };
  }

  function recommendationsSection(r) {
    const items = r.findings || [];
    if (!items.length) return { count: 0, content: h("p", { class: "hint", text: "No recommendations were recorded." }) };
    return {
      count: items.length,
      content: items.map((f) => {
        const [sLabel, sTone] = FINDING_STATUS[f.status] || [humanize(f.status), "plain"];
        const evidence = (f.evidence || []).map((ev) => h("div", { class: "stack", style: "gap:4px" },
          h("div", { class: "btn-row" },
            h("span", { class: "mono", text: ev.path + (ev.start_line ? ":" + ev.start_line + (ev.end_line && ev.end_line !== ev.start_line ? "-" + ev.end_line : "") : "") }),
            ev.verification_status ? h("span", { class: "pill " + (ev.verification_status === "exact" ? "ok" : ["missing", "stale", "invalid"].includes(ev.verification_status) ? "bad" : "plain"), text: "Citation " + humanize(ev.verification_status) }) : null),
          ev.quote ? h("pre", { class: "quote", text: ev.quote }) : null));
        return h("article", { class: "item" },
          h("div", { class: "item-head" },
            h("h3", { text: f.title || f.finding_id }),
            h("span", { class: "pill " + sTone, text: sLabel })),
          h("div", { class: "meta-list" },
            h("span", { text: "From " + seatLabel(f.role) }),
            f.decision && DECISIONS[f.decision] ? h("span", { text: DECISIONS[f.decision] }) : null,
            f.severity && f.severity !== "unspecified" ? h("span", { text: "Severity: " + f.severity }) : null,
            f.confidence && f.confidence !== "unspecified" ? h("span", { text: "Confidence: " + f.confidence }) : null,
            h("span", { class: "mono", text: f.finding_id })),
          f.rationale ? h("p", { class: "prose", text: f.rationale }) : null,
          (f.risks && f.risks.length) || (f.validation && f.validation.length) ? h("dl", { class: "kv" },
            f.risks && f.risks.length ? [h("dt", { text: "Risks" }), h("dd", { text: f.risks.join("; ") })] : null,
            f.validation && f.validation.length ? [h("dt", { text: "Validate by" }), h("dd", { text: f.validation.join("; ") })] : null) : null,
          evidence.length ? h("div", { class: "stack", style: "gap:8px" }, evidence) : null);
      }),
    };
  }

  function disagreementsSection(r) {
    const items = r.disagreements || [];
    if (!items.length) return { count: 0, content: h("p", { class: "hint", text: "The specialists did not record any disagreement." }) };
    return {
      count: items.length,
      content: items.map((d) => h("article", { class: "item" }, h("h3", { text: d.topic }),
        h("dl", { class: "kv" },
          d.positions ? [h("dt", { text: "Positions" }), h("dd", { text: d.positions })] : null,
          d.chosen ? [h("dt", { text: "Chosen" }), h("dd", { text: d.chosen })] : null,
          d.settle ? [h("dt", { text: "How to settle" }), h("dd", { text: d.settle })] : null))),
    };
  }

  function advocateSection(r) {
    const adv = r.advocate || {};
    const items = adv.objections || [];
    const errors = adv.errors || [];
    if (!items.length && !errors.length) {
      const used = r.configuration && r.configuration.helpers && r.configuration.helpers.advocate;
      return { count: 0, content: h("p", { class: "hint", text: used ? "The Devil's Advocate raised no objections." : "The Devil's Advocate was not part of this run." }) };
    }
    const verdictTone = { accepted: "ok", rejected: "bad", partially_accepted: "warn" };
    return {
      count: items.length,
      content: [].concat(items.map((o) => h("article", { class: "item" },
        h("div", { class: "item-head" }, h("h3", { text: o.objection }),
          h("span", { class: "pill " + (verdictTone[o.verdict] || "plain"), text: o.verdict ? "Council " + humanize(o.verdict) : "Not answered" })),
        h("dl", { class: "kv" },
          o.if_right ? [h("dt", { text: "If right" }), h("dd", { text: o.if_right })] : null,
          o.response ? [h("dt", { text: "Response" }), h("dd", { text: o.response })] : null))),
      errors.map((e) => h("p", { class: "hint", text: "The Devil's Advocate's reply could not be used: " + e }))),
    };
  }

  function followUpSection(r, data, active) {
    const items = r.follow_ups || [];
    const content = items.map((f) => h("article", { class: "item" },
      h("h3", { text: f.question }),
      f.error ? h("div", { class: "notice bad" }, h("span", { text: f.error })) : h("div", { class: "prose" }, paragraphs(f.answer)),
      f.needs_new_run ? h("p", { class: "hint", text: "The coordinator suggests a new run for this question." }) : null));
    if (r.status === "complete" || r.status === "iteration_limit") {
      const err = h("div", { role: "alert" });
      const input = h("textarea", { id: "follow-up-q", rows: "2", placeholder: "Ask the coordinator about this answer…" });
      const btn = h("button", { type: "submit", class: "btn primary", text: "Ask", disabled: active });
      const form = h("form", { class: "stack", style: "gap:8px" },
        h("label", { for: "follow-up-q", text: "Ask a follow-up" }), input,
        h("div", { class: "btn-row" }, btn, h("span", { class: "hint", text: "Answered from this run's saved context; costs one coordinator call." })), err);
      form.addEventListener("submit", async (evt) => {
        evt.preventDefault();
        err.replaceChildren();
        if (!input.value.trim()) { input.focus(); return; }
        btn.disabled = true;
        try {
          await api("/api/runs/" + encodeURIComponent(data.run_id) + "/follow-up", { method: "POST", body: JSON.stringify({ question: input.value.trim() }) });
          showRun(data.run_id, true);
        } catch (e) {
          btn.disabled = false;
          err.replaceChildren(h("div", { class: "notice bad" }, h("strong", { text: "The question was not sent." }), h("span", { text: e.message })));
        }
      });
      input.addEventListener("keydown", (evt) => {
        if (evt.key === "Enter" && (evt.metaKey || evt.ctrlKey)) { evt.preventDefault(); form.requestSubmit(); }
      });
      content.push(form);
    } else if (!items.length) {
      content.push(h("p", { class: "hint", text: "Follow-up questions are available once the run finishes." }));
    }
    return { count: items.length, content: content };
  }

  function usageSection(r, data, active) {
    if (active) return { empty: true, content: [] };
    const cfg = r.configuration || {};
    const seats = Object.entries(r.models || cfg.models || {}).map(([id, model]) => [id, model]);
    Object.entries(cfg.helpers || {}).forEach(([id, helper]) => { if (helper && helper.model) seats.push([id, helper.model]); });
    const u = r.usage || {};
    const ops = u.operations || [];
    const content = [
      h("div", { class: "table-wrap" }, h("table", { class: "data" },
        h("thead", null, h("tr", null, h("th", { text: "Seat" }), h("th", { text: "Model" }))),
        h("tbody", null, seats.map(([id, model]) => h("tr", null, h("td", { text: seatLabel(id) }), h("td", { class: "mono", text: model })))))),
    ];
    if (ops.length) {
      content.push(h("div", { class: "table-wrap" }, h("table", { class: "data" },
        h("caption", { class: "visually-hidden", text: "Model calls" }),
        h("thead", null, h("tr", null, h("th", { text: "Call" }), h("th", { text: "Model" }), h("th", { text: "Status" }),
          h("th", { class: "num", text: "Tokens" }), h("th", { class: "num", text: "Time" }))),
        h("tbody", null, ops.map((op) => h("tr", null, h("td", { class: "mono", text: op.name }), h("td", { class: "mono", text: op.model }),
          h("td", { text: humanize(op.status) }), h("td", { class: "num", text: numberFmt(op.total_tokens) }), h("td", { class: "num", text: duration(op.duration_ms) })))))));
    }
    if (u.estimated_cost_usd !== undefined && u.estimated_cost_usd !== null) {
      content.push(h("p", { class: "hint", text: "Estimated cost " + money(u.estimated_cost_usd) + (u.pricing_source ? " (" + u.pricing_source + ")" : "") + "." }));
    }
    return { content: content };
  }

  // ---------------------------------------------------------------- settings
  function showSettings() {
    const radios = (name, options, current, onChange) => h("div", { class: "radio-row", role: "radiogroup", "aria-labelledby": name + "-label" },
      options.map(([value, label]) => h("label", { class: "check" },
        h("input", { type: "radio", name: name, value: value, checked: current === value, onchange: () => onChange(value) }), label)));

    const layoutList = h("ul", { class: "layout-list" });
    const renderLayout = () => {
      layoutList.replaceChildren(...prefs.sectionOrder.map((id, index) => {
        const label = SECTIONS.find((s) => s.id === id).label;
        const move = (delta) => {
          const order = prefs.sectionOrder.slice();
          const [item] = order.splice(index, 1);
          order.splice(index + delta, 0, item);
          prefs.sectionOrder = order; savePrefs(); renderLayout();
          const again = layoutList.querySelector('[data-move="' + id + (delta < 0 ? '-up"]' : '-down"]'));
          if (again && !again.disabled) again.focus();
        };
        return h("li", null,
          h("span", { class: "name", text: (index + 1) + ". " + label }),
          h("label", { class: "check" }, h("input", { type: "checkbox", checked: prefs.sectionOpen[id] !== false,
            onchange: (e) => { prefs.sectionOpen[id] = e.target.checked; savePrefs(); } }), "Expanded"),
          h("button", { type: "button", class: "btn small", "data-move": id + "-up", disabled: index === 0, "aria-label": "Move " + label + " up", onclick: () => move(-1), text: "Up" }),
          h("button", { type: "button", class: "btn small", "data-move": id + "-down", disabled: index === prefs.sectionOrder.length - 1, "aria-label": "Move " + label + " down", onclick: () => move(1), text: "Down" }));
      }));
    };
    renderLayout();

    const providerBox = h("div", { "aria-live": "polite" });
    const view = h("div", { class: "view" },
      h("div", { class: "view-head" }, h("h1", { text: "Settings" }),
        h("p", { class: "lede", text: "Appearance and report layout are saved in this browser only. Provider keys are read from the environment of the process that runs ai-council ui." })),
      h("section", { class: "panel", "aria-labelledby": "appearance-h" },
        h("div", { class: "panel-head" }, h("h2", { id: "appearance-h", text: "Appearance" })),
        h("div", { class: "stack" },
          h("div", null, h("span", { class: "label", id: "theme-label", text: "Theme" }),
            radios("theme", [["system", "Match system"], ["light", "Light"], ["dark", "Dark"]], prefs.theme, (v) => { prefs.theme = v; savePrefs(); applyAppearance(); })),
          h("div", null, h("span", { class: "label", id: "density-label", text: "Density" }),
            radios("density", [["comfortable", "Comfortable"], ["compact", "Compact"]], prefs.density, (v) => { prefs.density = v; savePrefs(); applyAppearance(); })))),
      h("section", { class: "panel", "aria-labelledby": "layout-h" },
        h("div", { class: "panel-head" },
          h("div", null, h("h2", { id: "layout-h", text: "Run report layout" }), h("p", { class: "hint", text: "Choose the order of report sections and which start expanded." })),
          h("button", { type: "button", class: "btn small ghost", text: "Reset layout", onclick: () => {
            prefs.sectionOrder = DEFAULT_PREFS.sectionOrder.slice();
            prefs.sectionOpen = Object.assign({}, DEFAULT_PREFS.sectionOpen);
            savePrefs(); renderLayout();
          } })),
        layoutList),
      h("section", { class: "panel", "aria-labelledby": "providers-h" },
        h("div", { class: "panel-head" },
          h("div", null, h("h2", { id: "providers-h", text: "Provider keys" }),
            h("p", { class: "hint", text: "Shows only whether a key is set. Key values never leave the server process." })),
          h("button", { type: "button", class: "btn small", text: "Check again", onclick: () => loadProviders(providerBox) })),
        providerBox,
        h("details", { class: "disclosure", style: "margin-top:12px" }, h("summary", null, "How to add a key"),
          h("div", { class: "prose" },
            h("p", null, "Set the variable in the terminal that starts the UI, then restart it:"),
            h("pre", { class: "quote", text: "export GROQ_API_KEY=...        # macOS / Linux\n$env:GROQ_API_KEY = \"...\"      # Windows PowerShell\nai-council ui --open" }),
            h("p", { class: "hint" }, h("code", { text: "AI_COUNCIL_API_KEY" }), " works as a fallback for any provider. Local Ollama models need no key.")))),
      h("section", { class: "panel", "aria-labelledby": "storage-h" },
        h("div", { class: "panel-head" }, h("h2", { id: "storage-h", text: "Runs folder" })),
        h("p", { class: "mono", style: "overflow-wrap:anywhere", text: meta.runs_root }),
        h("p", { class: "hint", text: "Change it with ai-council ui --runs-root <folder>." })));
    setView("settings", view);
    loadProviders(providerBox);
    focusMain();
  }
  async function loadProviders(box) {
    box.replaceChildren(h("div", { class: "skeleton", style: "width:60%" }));
    try {
      providers = (await api("/api/providers")).providers;
    } catch (err) {
      box.replaceChildren(h("div", { class: "notice bad" }, h("strong", { text: "Could not check provider keys." }), h("span", { text: err.message })));
      return;
    }
    box.replaceChildren(h("div", { class: "table-wrap" }, h("table", { class: "data" },
      h("thead", null, h("tr", null, h("th", { text: "Provider" }), h("th", { text: "Status" }), h("th", { text: "Environment variable" }), h("th", { class: "hide-narrow", text: "Example model" }))),
      h("tbody", null, providers.map((p) => h("tr", null,
        h("td", { text: p.label }),
        h("td", null, keyCell(p, true)),
        h("td", { class: "mono", text: p.status === "set" ? p.set_by : (p.status === "not_needed" ? "none (OLLAMA_HOST optional)" : p.env_vars.join(" or ")) }),
        h("td", { class: "mono hide-narrow", text: p.example_model })))))));
  }

  // ---------------------------------------------------------------- boot
  document.addEventListener("DOMContentLoaded", async () => {
    csrf = document.body.dataset.csrf || "";
    main = byId("main");
    let searchTimer = null;
    byId("history-query").addEventListener("input", () => { clearTimeout(searchTimer); searchTimer = setTimeout(loadRuns, 200); });
    byId("history-status").addEventListener("change", loadRuns);
    document.addEventListener("keydown", (evt) => {
      const t = evt.target;
      const typing = t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.tagName === "SELECT" || t.isContentEditable);
      if (evt.key === "/" && !typing) {
        evt.preventDefault();
        if (window.matchMedia("(max-width: 860px)").matches && document.body.dataset.view !== "runs") location.hash = "#/runs";
        byId("history-query").focus();
      }
    });
    try {
      meta = await api("/api/meta");
    } catch (err) {
      main.replaceChildren(h("div", { class: "view" }, h("div", { class: "notice bad" }, h("strong", { text: "The UI could not load." }), h("span", { text: err.message }))));
      return;
    }
    byId("model-suggestions").replaceChildren(...meta.model_suggestions.map((m) => h("option", { value: m })));
    await loadRuns();
    window.addEventListener("hashchange", route);
    route();
  });
})();
"""


def _make_handler(app: CouncilWebApp) -> type[BaseHTTPRequestHandler]:
    index_bytes = _INDEX_HTML_TEMPLATE.replace(
        "__CSRF_TOKEN__", html.escape(app.csrf_token, quote=True)
    ).encode("utf-8")
    js_bytes = _APP_JS.encode("utf-8")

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
                if path == "/app.js":
                    self._send_bytes(HTTPStatus.OK, js_bytes, "application/javascript; charset=utf-8")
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
    "provider_key_status",
    "serve_web_ui",
]
