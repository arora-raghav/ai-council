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
            "transports": ["api", "amp"],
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
<title>AI Council Local UI</title>
<style>
  :root {
    --bg: #f6f7f9;
    --card: #ffffff;
    --text: #17212b;
    --muted: #5a6572;
    --border: #dce2e8;
    --accent: #0f52ba;
    --ok: #157347;
    --warn: #b45309;
    --bad: #b42318;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font: 14px/1.5 system-ui, -apple-system, sans-serif; color: var(--text); background: var(--bg); }
  header { background: var(--card); border-bottom: 1px solid var(--border); padding: 14px 20px; display: flex; justify-content: space-between; align-items: center; }
  header h1 { margin: 0; font-size: 18px; }
  .note { color: var(--muted); font-size: 12px; }
  main { max-width: 1180px; margin: 18px auto; padding: 0 16px; display: grid; grid-template-columns: 380px 1fr; gap: 16px; }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 8px; padding: 16px; margin-bottom: 16px; }
  h2 { margin: 0 0 10px; font-size: 16px; }
  h3 { margin: 14px 0 6px; font-size: 14px; }
  label { display: block; font-weight: 600; margin: 10px 0 4px; font-size: 12px; }
  input[type="text"], textarea, select { width: 100%; padding: 8px; border: 1px solid var(--border); border-radius: 6px; font: inherit; }
  textarea { min-height: 90px; resize: vertical; }
  button { background: var(--accent); color: #fff; border: 0; border-radius: 6px; padding: 8px 14px; cursor: pointer; font: inherit; font-weight: 600; }
  button.secondary { background: #e9eef5; color: var(--text); }
  button:disabled { opacity: 0.55; cursor: not-allowed; }
  .row { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
  .badge { display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 600; background: #eef2f6; }
  .badge.complete { background: #e6f4ea; color: var(--ok); }
  .badge.blocked, .badge.error { background: #fdecea; color: var(--bad); }
  .badge.running { background: #e8f0fe; color: var(--accent); }
  .run-item { border-top: 1px solid var(--border); padding: 10px 0; cursor: pointer; }
  .run-item:first-child { border-top: 0; }
  pre { background: #f2f4f7; padding: 10px; border-radius: 6px; overflow: auto; white-space: pre-wrap; font-size: 12px; }
  .error-box { background: #fdecea; color: var(--bad); padding: 8px 10px; border-radius: 6px; margin-top: 8px; display: none; }
  @media (max-width: 900px) { main { grid-template-columns: 1fr; } }
</style>
</head>
<body data-csrf="__CSRF_TOKEN__">
<header>
  <div>
    <h1>AI Council</h1>
    <div class="note">Local-only interface over <code>state.json</code>. Read-only, text-only model calls. Keys come only from local environment variables.</div>
  </div>
  <div class="note" id="runs-root-label"></div>
</header>
<main>
  <section>
    <div class="card">
      <h2>New Council Run</h2>
      <form id="new-run-form">
        <label for="prompt">Task / Proposition</label>
        <textarea id="prompt" required placeholder="Compare tradeoffs or review selected files..."></textarea>

        <label for="preset">Preset</label>
        <select id="preset"><option value="">(Default council)</option></select>

        <label for="reasoning">Reasoning Level</label>
        <select id="reasoning">
          <option value="auto">auto</option>
          <option value="low">low</option>
          <option value="medium" selected>medium</option>
          <option value="high">high</option>
        </select>

        <label for="model-all">Model for every role (optional)</label>
        <input id="model-all" type="text" placeholder="openrouter/anthropic/claude-sonnet-4-6">

        <label for="transport">Transport</label>
        <select id="transport">
          <option value="api">api</option>
          <option value="amp">amp</option>
        </select>

        <label for="repo">Repo Path (optional, needed for context files)</label>
        <input id="repo" type="text" placeholder="/path/to/repo">

        <label for="context-files">Context Files (one relative path per line)</label>
        <textarea id="context-files" placeholder="src/app.py"></textarea>

        <div class="row" style="margin-top:8px;">
          <label style="margin:0;font-weight:normal;"><input id="skip-intake" type="checkbox"> Skip intake questions</label>
          <label style="margin:0;font-weight:normal;"><input id="prepare-only" type="checkbox"> Prepare snapshot only</label>
        </div>

        <div class="row" style="margin-top:12px;">
          <button type="submit">Start Run</button>
        </div>
        <div class="error-box" id="form-error"></div>
      </form>
    </div>

    <div class="card">
      <h2>Saved Runs</h2>
      <div class="row" style="margin-bottom:8px;">
        <input id="history-query" type="text" placeholder="Filter by prompt, model, or id..." style="flex:1;">
        <select id="history-status" style="width:110px;">
          <option value="">All</option>
          <option value="complete">complete</option>
          <option value="blocked">blocked</option>
          <option value="running">running</option>
          <option value="iteration_limit">iteration_limit</option>
        </select>
      </div>
      <div id="runs-list" class="note">Loading...</div>
    </div>
  </section>

  <section>
    <div class="card" id="detail-card">
      <h2>Run Details</h2>
      <p class="note">Select a saved run or start a new run to inspect live progress, recommendations, disagreements, Devil's Advocate objections, citations, and Markdown/JSON reports.</p>
      <div id="run-detail"></div>
    </div>
  </section>
</main>
<script src="/app.js"></script>
</body>
</html>
"""

_APP_JS = """(function() {
  const csrf = document.body.dataset.csrf || "";
  let currentRunId = null;
  let pollTimer = null;

  function el(tag, attrs, text) {
    const node = document.createElement(tag);
    if (attrs) {
      Object.entries(attrs).forEach(([k, v]) => {
        if (k === "class") node.className = v;
        else node.setAttribute(k, v);
      });
    }
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  async function api(path, options) {
    const opts = Object.assign({ headers: {} }, options || {});
    if (opts.method && opts.method !== "GET") {
      opts.headers["X-CSRF-Token"] = csrf;
      opts.headers["Content-Type"] = "application/json";
    }
    const resp = await fetch(path, opts);
    const contentType = resp.headers.get("content-type") || "";
    const data = contentType.includes("application/json") ? await resp.json() : await resp.text();
    if (!resp.ok) {
      const msg = (data && data.error) ? data.error : ("HTTP " + resp.status);
      throw new Error(msg);
    }
    return data;
  }

  async function loadMeta() {
    const meta = await api("/api/meta");
    document.getElementById("runs-root-label").textContent = "Runs: " + meta.runs_root;
    const presetSel = document.getElementById("preset");
    meta.presets.forEach((p) => {
      presetSel.appendChild(el("option", { value: p.name }, p.name + (p.builtin ? " (built-in)" : "")));
    });
  }

  async function loadRuns() {
    const q = document.getElementById("history-query").value.trim();
    const st = document.getElementById("history-status").value;
    const params = new URLSearchParams();
    if (q) params.set("query", q);
    if (st) params.set("status", st);
    const data = await api("/api/runs?" + params.toString());
    const box = document.getElementById("runs-list");
    box.innerHTML = "";
    if (!data.runs.length) {
      box.appendChild(el("p", { class: "note" }, "No saved runs match."));
      return;
    }
    data.runs.forEach((run) => {
      const row = el("div", { class: "run-item" });
      const head = el("div", { class: "row" });
      head.appendChild(el("span", { class: "badge " + run.status }, run.status));
      head.appendChild(el("strong", null, run.folder));
      row.appendChild(head);
      row.appendChild(el("div", { class: "note" }, (run.prompt || "").slice(0, 120)));
      row.addEventListener("click", () => selectRun(run.folder));
      box.appendChild(row);
    });
  }

  async function selectRun(runId) {
    currentRunId = runId;
    if (pollTimer) { clearTimeout(pollTimer); pollTimer = null; }
    const data = await api("/api/runs/" + encodeURIComponent(runId));
    renderDetail(data);
    if (data.live && data.live.active) {
      pollTimer = setTimeout(() => selectRun(runId), 1000);
    }
  }

  function renderDetail(data) {
    const container = document.getElementById("run-detail");
    container.innerHTML = "";

    const metaRow = el("div", { class: "row" });
    metaRow.appendChild(el("span", { class: "badge " + data.status }, data.status));
    metaRow.appendChild(el("strong", null, data.run_id));
    if (data.live) {
      metaRow.appendChild(el("span", { class: "note" }, "Stage: " + data.live.stage + " (" + Math.round((data.live.elapsed_ms || 0) / 1000) + "s)"));
    }
    container.appendChild(metaRow);

    if (data.live && data.live.error) {
      const err = el("div", { class: "error-box" }, data.live.error);
      err.style.display = "block";
      container.appendChild(err);
    }

    const actions = el("div", { class: "row", style: "margin:10px 0;" });
    if (data.report) {
      const mdLink = el("a", { href: "/api/runs/" + encodeURIComponent(data.run_id) + "/report.md", target: "_blank" }, "Markdown");
      const jsonLink = el("a", { href: "/api/runs/" + encodeURIComponent(data.run_id) + "/report.json", target: "_blank" }, "JSON");
      const sarifLink = el("a", { href: "/api/runs/" + encodeURIComponent(data.run_id) + "/report.sarif", target: "_blank" }, "SARIF");
      actions.appendChild(mdLink);
      actions.appendChild(jsonLink);
      actions.appendChild(sarifLink);
    }
    if (!(data.live && data.live.active) && ["running", "prepared", "blocked"].includes(data.status)) {
      const resumeBtn = el("button", { type: "button", class: "secondary" }, "Resume");
      resumeBtn.addEventListener("click", async () => {
        try {
          await api("/api/runs/" + encodeURIComponent(data.run_id) + "/resume", { method: "POST", body: "{}" });
          selectRun(data.run_id);
        } catch (err) {
          alert(err.message);
        }
      });
      actions.appendChild(resumeBtn);
    }
    container.appendChild(actions);

    if (!data.report) return;
    const r = data.report;

    if (r.blocked_reason) {
      const blk = el("div", { class: "error-box" }, r.blocked_reason);
      blk.style.display = "block";
      container.appendChild(blk);
    }

    container.appendChild(el("h3", null, "Task"));
    container.appendChild(el("p", null, r.task));

    container.appendChild(el("h3", null, "Consensus Summary"));
    container.appendChild(el("p", null, r.consensus.summary || r.consensus.answer || "No completed synthesis yet."));

    if (r.findings && r.findings.length) {
      container.appendChild(el("h3", null, "Findings & Recommendations (" + r.findings.length + ")"));
      r.findings.forEach((f) => {
        const card = el("div", { class: "card" });
        card.appendChild(el("strong", null, "[" + f.finding_id + "] " + (f.title || "") + " (" + f.status + " / " + f.evidence_status + ")"));
        if (f.rationale) card.appendChild(el("p", null, f.rationale));
        container.appendChild(card);
      });
    }

    if (r.disagreements && r.disagreements.length) {
      container.appendChild(el("h3", null, "Disagreements"));
      r.disagreements.forEach((d) => {
        container.appendChild(el("p", null, d.topic + " — Chosen: " + d.chosen));
      });
    }

    if (r.advocate && r.advocate.objections && r.advocate.objections.length) {
      container.appendChild(el("h3", null, "Devil's Advocate"));
      r.advocate.objections.forEach((o) => {
        container.appendChild(el("p", null, o.objection + " (" + (o.verdict || "unanswered") + ")"));
      });
    }

    if (r.status === "complete" || r.status === "iteration_limit") {
      container.appendChild(el("h3", null, "Follow-up Question"));
      const fRow = el("div", { class: "row" });
      const fInput = el("input", { type: "text", placeholder: "Ask the coordinator a follow-up question..." });
      const fBtn = el("button", { type: "button" }, "Ask");
      fBtn.addEventListener("click", async () => {
        if (!fInput.value.trim()) return;
        await api("/api/runs/" + encodeURIComponent(data.run_id) + "/follow-up", {
          method: "POST",
          body: JSON.stringify({ question: fInput.value.trim() }),
        });
        selectRun(data.run_id);
      });
      fRow.appendChild(fInput);
      fRow.appendChild(fBtn);
      container.appendChild(fRow);
    }
  }

  document.getElementById("new-run-form").addEventListener("submit", async (evt) => {
    evt.preventDefault();
    const errBox = document.getElementById("form-error");
    errBox.style.display = "none";
    try {
      const payload = {
        prompt: document.getElementById("prompt").value,
        preset: document.getElementById("preset").value || null,
        reasoning: document.getElementById("reasoning").value,
        transport: document.getElementById("transport").value,
        models: { all: document.getElementById("model-all").value.trim() },
        repo: document.getElementById("repo").value.trim() || null,
        context_files: document.getElementById("context-files").value.split(/\\r?\\n/).map((s) => s.trim()).filter(Boolean),
        skip_intake: document.getElementById("skip-intake").checked,
        prepare_only: document.getElementById("prepare-only").checked,
      };
      const created = await api("/api/runs", { method: "POST", body: JSON.stringify(payload) });
      await loadRuns();
      await selectRun(created.run_id);
    } catch (err) {
      errBox.textContent = err.message;
      errBox.style.display = "block";
    }
  });

  document.getElementById("history-query").addEventListener("input", loadRuns);
  document.getElementById("history-status").addEventListener("change", loadRuns);

  loadMeta().then(loadRuns).catch(() => {});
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
    "serve_web_ui",
]
