"""Unified command-line entrypoint (`ai-council`) for runs, views, and setup."""

from __future__ import annotations

import argparse
import asyncio
import errno
import io
import json
import os
import subprocess
import sys
import tempfile
import uuid
import webbrowser
from datetime import UTC, datetime
from pathlib import Path

from . import (
    __version__,
    backends,
    batch,
    bundles,
    citations,
    completions,
    findings,
    git_diff,
    history,
    presets,
    report_json,
    report_md,
    roles,
    view,
    web_ui,
)
from .config import (
    DEFAULT_CONFIGURATION,
    ConfigurationError,
    _read_text_file,
    apply_model_overrides,
    resolve_configuration,
    uses_amp,
    validate_configuration,
)
from .ledger import LedgerError, _local_file, recover_run, save_json
from .orchestrator import CouncilBlockedError, run_council
from .prompts import LEVEL_WORDS, ROUNDS
from .source_pack import SourcePackError, _absolute_path, build_context_pack
from .transports import PromptBudgetError, TransportError, TransportTimeoutError, build_transport
from .transports.amp import _child_environment, find_cli
from .validation import MAX_INTAKE_ANSWER, _printable
from .workspace import current_origin, get_home, get_runs_dir, validate_origin

_SUBCOMMANDS = frozenset(
    {
        "run",
        "view",
        "setup",
        "completions",
        "ui",
        "presets",
        "roles",
        "history",
        "findings",
        "report",
        "bundle",
        "batch",
        "recover",
    }
)


def _say(text: str = "") -> None:
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    print(text.encode(encoding, "replace").decode(encoding), flush=True)


def _show_assessment(assessment: dict) -> None:
    _say()
    _say("Prompt intake: " + _printable(str(assessment.get("summary", "No summary was returned."))))
    for label, field in (("Gap", "gaps"), ("Context that would help", "suggested_context")):
        items = assessment.get(field)
        if isinstance(items, list):
            for item in items:
                if isinstance(item, str) and item.strip():
                    _say(f"  {label}: {_printable(item)}")


def _show_question(number: int, question: dict) -> None:
    _say()
    _say(f"Q{number}. {_printable(question['question'])}")
    _say(f"    Why it matters: {_printable(question['why'])}")
    for index, option in enumerate(question["options"], 1):
        _say(f"    {index}) {_printable(option)}")
    _say(f"    Recommended: {_printable(question['recommended'])}")
    _say(f"    Because: {_printable(question['reason'])}")


def _no_console() -> ConfigurationError:
    return ConfigurationError(
        "Prompt intake has questions but no console to ask them on. Resume this run "
        "from a terminal, or resume it with --yes (or --accept-recommendations)."
    )


def console_choose_level(level: str, reason: str, options: dict[str, int]) -> str:
    """Tell the user the recommended reasoning level; Enter keeps it."""
    if not sys.stdin.isatty():
        raise _no_console()
    _say()
    _say(f"Reasoning level: {level.upper()} ({LEVEL_WORDS[level]}; about {options[level]} more model calls).")
    if reason:
        _say("Why: " + reason)
    others = [name for name in options if name != level]
    if not others:
        _say("The maximum loop count allows no other level.")
        return level
    choices = " or ".join(f"{name} ({options[name]} calls)" for name in others)
    while True:
        try:
            reply = input(f"Press Enter to continue with {level}, or type {choices}: ").strip().lower()
        except EOFError:
            raise _no_console() from None
        if not reply:
            return level
        if reply in options:
            return reply
        _say("    Type one of: " + ", ".join(options))


def console_ask(questions: list[dict], assessment: dict) -> list[dict]:
    """Ask each intake question on the console; Enter accepts the recommendation."""
    closed = _no_console()
    if not sys.stdin.isatty():
        raise closed
    _show_assessment(assessment)
    _say()
    _say(
        f"{len(questions)} question(s) before the council starts. Press Enter to accept the "
        "recommendation, type an option number, or type your own answer."
    )
    _say("Do not type customer, production business or HR records, credentials or secrets.")
    answers = []
    for number, question in enumerate(questions, 1):
        _show_question(number, question)
        while True:
            try:
                reply = input("    Your answer [Enter = recommended]: ").strip()
            except EOFError:
                raise closed from None
            options = question["options"]
            if reply.isdigit() and 1 <= int(reply) <= len(options):
                reply = options[int(reply) - 1]
            if len(reply) > MAX_INTAKE_ANSWER:
                _say(f"    That is over {MAX_INTAKE_ANSWER} characters; shorten it.")
                continue
            answers.append(
                {"source": "user", "answer": reply}
                if reply and reply != question["recommended"]
                else {"source": "accepted"}
            )
            break
    return answers


def accept_recommendations(questions: list[dict], assessment: dict) -> list[dict]:
    """Use every recommendation without asking; the council treats them as assumptions."""
    _show_assessment(assessment)
    for number, question in enumerate(questions, 1):
        _show_question(number, question)
    _say()
    _say("Recommendations used without asking; the council treats them as unconfirmed assumptions.")
    return [{"source": "assumed"} for _ in questions]


def show_pages(run_dir: Path, open_page: bool = False, amp_url: str = "") -> None:
    """Write the run's browser page and, for a run in this tool's runs folder, the decision log.

    The pages only restate saved state, so a failure here never fails the run.
    """
    try:
        page = view.render_run(run_dir, amp_url=amp_url)
        print("Page: " + str(page))
        parent_real = os.path.realpath(run_dir.parent)
        if parent_real in (os.path.realpath(get_runs_dir("")), os.path.realpath(get_runs_dir())):
            print("Decision log: " + str(view.render_index(run_dir.parent, amp_url=amp_url)))
        if open_page:
            webbrowser.open(page.as_uri())
    except Exception as exc:  # noqa: BLE001
        print(
            f"The browser pages were not written ({type(exc).__name__}); report.md is complete.",
            flush=True,
        )


def _build_run_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ai-council",
        description=(
            "Run a bounded, read-only multi-model engineering council. "
            "Subcommands: run (default), view, setup, completions, ui, presets, "
            "roles, history, findings, report, bundle, batch, recover."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--repo", type=Path, help="Context root directory for --context or --git-diff")
    parser.add_argument("--run-dir", type=Path, help="Directory for snapshot, state, and reports")
    parser.add_argument("--resume", action="store_true", help="Resume an existing run in --run-dir")
    parser.add_argument(
        "--max-iterations",
        type=int,
        choices=(1, 2, 3),
        help="Maximum loop count: the most rounds a run may take (default 3 with reasoning levels, else 2)",
    )
    parser.add_argument(
        "--reasoning",
        choices=("auto", "low", "medium", "high"),
        help="Rounds of council work: low 1, medium 2, high 3; auto lets the intake recommend",
    )
    parser.add_argument(
        "--follow-up",
        help="Ask the coordinator of a finished run one question; needs --resume",
    )
    parser.add_argument(
        "--transport",
        choices=("api", "amp"),
        default=None,
        help="Model transport backend (default: api, or amp with optional ai-council-cli[amp])",
    )
    parser.add_argument("--base-url", default=None, help="Override API base URL (e.g. OpenRouter/Ollama)")
    parser.add_argument("--view", action="store_true", help="Open the run's page in the browser afterwards")
    parser.add_argument("--prepare-only", action="store_true", help="Create source packs without model calls")
    parser.add_argument("--config", type=Path, help="JSON task, model and role configuration")
    parser.add_argument("--preset", help="Saved or built-in preset name to apply")
    parser.add_argument(
        "--role",
        action="append",
        help="Compose 3 specialist role IDs (repeat --role or pass comma-separated IDs)",
    )
    task = parser.add_mutually_exclusive_group()
    task.add_argument("--prompt", help="Task for a general-purpose council")
    task.add_argument("--prompt-file", type=Path, help="Read the task from a UTF-8 text file")
    parser.add_argument(
        "--model",
        action="append",
        help=(
            "Override a role: role=provider/model, or all=provider/model for every role. "
            "Prefix amp/ to run that role in your Amp workspace, e.g. critic=amp/anthropic/claude-sonnet-4-6"
        ),
    )
    parser.add_argument(
        "--context",
        action="append",
        help="Exact root-relative code/document path; requires --repo",
    )
    parser.add_argument(
        "--git-diff",
        action="store_true",
        help="Build source snapshot from read-only local Git changes",
    )
    parser.add_argument("--git-base", default=None, help="Base Git ref for --git-diff (implies --git-diff)")
    parser.add_argument("--git-head", default=None, help="Head Git ref for --git-diff (default: HEAD)")
    parser.add_argument(
        "--sarif",
        action="store_true",
        help="Also write report.sarif alongside report.md and report.json",
    )
    parser.add_argument(
        "--skip-intake",
        action="store_true",
        help="Send a custom prompt to the council without the intake's questions",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Accept intake recommendations as stated assumptions without prompting",
    )
    parser.add_argument(
        "--accept-recommendations",
        action="store_true",
        help="Alias for --yes",
    )
    parser.add_argument("--call-timeout", type=float, default=None)
    parser.add_argument("--total-timeout", type=float, default=None)
    return parser


def _build_view_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ai-council view",
        description="Render static HTML views and decisions.md from saved council runs.",
    )
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--run-dir", type=Path, help="Render report.html for a single run folder")
    target.add_argument("--runs-root", type=Path, help="Render index.html and decisions.md for a runs folder")
    parser.add_argument("--origin", default=None, help="Approved Amp workspace origin URL for thread links")
    parser.add_argument("--open", action="store_true", help="Open the rendered page in the default browser")
    return parser


def _build_setup_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ai-council setup",
        description="Inspect local paths or configure an optional Amp workspace origin.",
    )
    parser.add_argument("--origin", default=None, help="Save an approved Amp workspace origin URL")
    parser.add_argument("--show", action="store_true", help="Print resolved home, origin, and runs directory")
    parser.add_argument(
        "--list-models",
        action="store_true",
        help="List available models via the local Amp CLI without inference",
    )
    return parser


def _build_completions_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ai-council completions",
        description="Print a shell completion script.",
    )
    parser.add_argument("shell", choices=completions.SHELLS)
    return parser


def _build_ui_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ai-council ui",
        description="Start the local loopback web UI for running and browsing council reviews.",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Loopback host address (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="TCP port to listen on (default: 8765)")
    parser.add_argument("--runs-root", type=Path, help="Runs directory to inspect")
    parser.add_argument("--open", action="store_true", help="Open the local web UI in the default browser")
    return parser


def _build_presets_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ai-council presets",
        description="List, inspect, save, duplicate, or delete council configuration presets.",
    )
    parser.add_argument(
        "action",
        nargs="?",
        default="list",
        choices=("list", "show", "save", "duplicate", "delete"),
        help="Preset action (default: list)",
    )
    parser.add_argument("--name", help="Preset name for show or delete")
    parser.add_argument("--file", type=Path, help="JSON preset file path for save")
    parser.add_argument("--source", help="Source preset name for duplicate")
    parser.add_argument("--target", help="Target preset name for duplicate")
    parser.add_argument("--overwrite", action="store_true", help="Overwrite an existing user preset")
    parser.add_argument("--json", action="store_true", help="Print JSON output")
    return parser


def _build_roles_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ai-council roles",
        description="List, inspect, save, delete, or compose specialist council roles.",
    )
    parser.add_argument(
        "action",
        nargs="?",
        default="list",
        choices=("list", "show", "save", "delete", "compose"),
        help="Role action (default: list)",
    )
    parser.add_argument("--id", help="Role ID for show or delete")
    parser.add_argument("--file", type=Path, help="JSON role definition file path for save")
    parser.add_argument(
        "--role",
        action="append",
        help="Specialist role ID for compose (repeat 3 times or pass comma-separated IDs)",
    )
    parser.add_argument("--overwrite", action="store_true", help="Overwrite an existing user role")
    parser.add_argument("--json", action="store_true", help="Print JSON output")
    return parser


def _build_history_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ai-council history",
        description="List saved runs, compare two runs, or prepare a verified rerun.",
    )
    parser.add_argument(
        "action",
        nargs="?",
        default="list",
        choices=("list", "compare", "rerun"),
        help="History action (default: list)",
    )
    parser.add_argument("--runs-root", type=Path, help="Runs directory to inspect")
    parser.add_argument("--status", help="Filter listed runs by status")
    parser.add_argument("--query", help="Filter listed runs by prompt, summary, or ID substring")
    parser.add_argument("--model", help="Filter listed runs by configured model ID")
    parser.add_argument("--limit", type=int, help="Maximum number of runs to display")
    parser.add_argument("--usage", action="store_true", help="Include usage and cost summaries")
    parser.add_argument("--left", type=Path, help="First run directory for compare")
    parser.add_argument("--right", type=Path, help="Second run directory for compare")
    parser.add_argument("--source-run", type=Path, help="Source run directory for rerun")
    parser.add_argument("--target-run", type=Path, help="Target run directory for rerun")
    parser.add_argument("--preset", help="Preset name to apply when preparing a rerun")
    parser.add_argument("--model-override", action="append", help="Override role=provider/model for rerun")
    parser.add_argument("--reasoning", choices=("auto", "low", "medium", "high"))
    parser.add_argument("--transport", choices=("api", "amp"))
    parser.add_argument("--base-url", help="Override API base URL for rerun")
    parser.add_argument("--json", action="store_true", help="Print JSON output")
    return parser


def _build_findings_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ai-council findings",
        description="Extract, filter, and sort structured findings from a saved run.",
    )
    parser.add_argument("--run-dir", type=Path, required=True, help="Run directory containing state.json")
    parser.add_argument("--severity", choices=findings.SEVERITIES, help="Filter by severity")
    parser.add_argument("--confidence", choices=findings.CONFIDENCES, help="Filter by confidence")
    parser.add_argument("--category", help="Filter by category")
    parser.add_argument("--status", choices=findings.FINDING_STATUSES, help="Filter by finding status")
    parser.add_argument(
        "--sort",
        default="severity",
        choices=("severity", "confidence", "status", "category", "finding_id"),
        help="Sort order (default: severity)",
    )
    parser.add_argument("--reverse", action="store_true", help="Reverse sort order")
    parser.add_argument(
        "--fail-on",
        choices=findings.SEVERITIES[:-1],
        help="Exit with 3 when a listed, not rejected finding is at least this severe, 2 if the run is unfinished",
    )
    parser.add_argument(
        "--include-specialists",
        action="store_true",
        help="Include specialist findings in addition to coordinator recommendations",
    )
    parser.add_argument(
        "--verify-citations",
        action="store_true",
        help="Verify citations against manifest snapshot before extracting findings",
    )
    parser.add_argument("--json", action="store_true", help="Print JSON output")
    return parser


def _build_report_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ai-council report",
        description="Generate machine-readable JSON, SARIF 2.1.0, or Markdown reports from a saved run.",
    )
    parser.add_argument("--run-dir", type=Path, required=True, help="Run directory containing state.json")
    parser.add_argument(
        "--format",
        default="json",
        choices=("json", "sarif", "md", "all"),
        help="Report format to generate (default: json)",
    )
    parser.add_argument("--output", type=Path, help="Explicit output path (for single format)")
    parser.add_argument(
        "--include-specialists",
        action="store_true",
        help="Include specialist findings in JSON/SARIF output",
    )
    parser.add_argument("--stdout", action="store_true", help="Print generated report content to stdout")
    return parser


def _build_bundle_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ai-council bundle",
        description="Export or verify a deterministic, sanitized .zip review bundle.",
    )
    parser.add_argument("action", choices=("export", "verify"), help="Bundle action")
    parser.add_argument("--run-dir", type=Path, help="Source run directory for export")
    parser.add_argument("--bundle", type=Path, required=True, help="Path to the .zip review bundle")
    parser.add_argument("--include-sources", action="store_true", help="Include source snapshot files")
    parser.add_argument("--include-prompt", action="store_true", help="Include prompt text in bundle")
    parser.add_argument("--no-state-metadata", action="store_true", help="Omit state-metadata.json")
    parser.add_argument(
        "--signing-key-env",
        help="Environment variable holding HMAC-SHA256 signing key (never pass secret on CLI)",
    )
    parser.add_argument("--signer", help="Optional signer identifier when signing")
    parser.add_argument("--json", action="store_true", help="Print JSON output")
    return parser


def _build_recover_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ai-council recover",
        description=(
            "Show what blocks a saved run and, when asked, unblock it. Makes no model calls; "
            "continue afterwards with --resume."
        ),
    )
    parser.add_argument("--run-dir", type=Path, required=True, help="Run directory to inspect")
    parser.add_argument(
        "--retry-unknown",
        action="store_true",
        help="Allow calls with an unknown outcome to be made again; they may be billed twice",
    )
    parser.add_argument(
        "--clear-lock",
        action="store_true",
        help="Remove run.lock; only when no council is working on the run",
    )
    parser.add_argument("--json", action="store_true", help="Print JSON output")
    return parser


def _build_batch_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ai-council batch",
        description="Run, compare, or schedule bounded local batch reviews.",
    )
    parser.add_argument(
        "action",
        nargs="?",
        default="run",
        choices=(
            "run",
            "compare",
            "schedule-list",
            "schedule-save",
            "schedule-enable",
            "schedule-disable",
            "schedule-run-due",
        ),
        help="Batch or schedule action (default: run)",
    )
    parser.add_argument("--spec", type=Path, help="Batch specification JSON file")
    parser.add_argument("--runs-root", type=Path, help="Root directory for batch target runs")
    parser.add_argument("--summary-dir", type=Path, help="Directory for batch summary outputs")
    parser.add_argument("--retry-failed", action="store_true", help="Resume incomplete targets")
    parser.add_argument("--yes", action="store_true", help="Accept intake recommendations without prompting")
    parser.add_argument("--left", type=Path, help="Left batch summary JSON or directory for compare")
    parser.add_argument("--right", type=Path, help="Right batch summary JSON or directory for compare")
    parser.add_argument("--schedule", help="Schedule name for schedule actions")
    parser.add_argument("--schedule-file", type=Path, help="Schedule JSON file for schedule-save")
    parser.add_argument("--json", action="store_true", help="Print JSON output")
    return parser


def _silence_broken_stdout() -> None:
    try:
        stdout_fd = sys.stdout.fileno()
    except (OSError, ValueError, AttributeError, io.UnsupportedOperation):
        return
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(devnull, stdout_fd)
        finally:
            os.close(devnull)
        sys.stdout.flush()
        return
    except (OSError, ValueError):
        pass
    try:
        with tempfile.TemporaryFile(mode="w+b") as tmp:
            os.dup2(tmp.fileno(), stdout_fd)
            sys.stdout.flush()
            return
    except (OSError, ValueError):
        pass
    sys.stdout = io.StringIO()


def _handle_completions(args: argparse.Namespace) -> int:
    run = _build_run_parser()
    parsers = {
        "": run,
        "run": run,
        "view": _build_view_parser(),
        "setup": _build_setup_parser(),
        "completions": _build_completions_parser(),
        "ui": _build_ui_parser(),
        "presets": _build_presets_parser(),
        "roles": _build_roles_parser(),
        "history": _build_history_parser(),
        "findings": _build_findings_parser(),
        "report": _build_report_parser(),
        "bundle": _build_bundle_parser(),
        "batch": _build_batch_parser(),
        "recover": _build_recover_parser(),
    }
    script = completions.render(args.shell, parsers)
    try:
        sys.stdout.write(script)
        sys.stdout.flush()
    except BrokenPipeError:
        _silence_broken_stdout()
    except OSError as error:
        if error.errno not in (errno.EPIPE, errno.EINVAL):
            raise
        _silence_broken_stdout()
    return 0


def _print_json(payload: object) -> None:
    print(json.dumps(payload, indent=2, ensure_ascii=False))


def _load_json_object_file(path: Path, label: str) -> dict:
    raw = _read_text_file(_absolute_path(path), label)
    try:
        data = json.loads(raw)
    except ValueError:
        raise ConfigurationError(f"{label} must contain valid JSON.") from None
    if not isinstance(data, dict):
        raise ConfigurationError(f"{label} must be a JSON object.")
    return data


def _parse_role_ids(raw_roles: list[str] | None) -> list[str]:
    if not raw_roles:
        return []
    result: list[str] = []
    for item in raw_roles:
        for part in item.split(","):
            stripped = part.strip()
            if stripped:
                result.append(stripped)
    return result


def _handle_ui(args: argparse.Namespace) -> int:
    runs_root = _absolute_path(args.runs_root) if args.runs_root is not None else None
    return web_ui.serve_web_ui(
        host=args.host,
        port=args.port,
        runs_root=runs_root,
        open_browser=args.open,
    )


def _handle_presets(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    action = args.action
    if action == "list":
        items = presets.list_presets()
        if args.json:
            _print_json(items)
        else:
            for item in items:
                tag = "built-in" if item.get("builtin") else "user"
                desc = _printable(str(item.get("description", "")))
                print(f"{item['name']} ({tag})" + (f" - {desc}" if desc else ""))
        return 0
    if action == "show":
        if not args.name:
            parser.error("presets show requires --name")
        item = presets.load_preset(args.name)
        _print_json(item)
        return 0
    if action == "save":
        if args.file is None:
            parser.error("presets save requires --file")
        data = _load_json_object_file(args.file, "Preset file")
        if args.name:
            data["name"] = args.name
        saved = presets.save_preset(data, overwrite=args.overwrite)
        if args.json:
            _print_json({"saved": str(saved), "name": data.get("name", "")})
        else:
            print(f"Saved preset: {saved}")
        return 0
    if action == "duplicate":
        if not args.source or not args.target:
            parser.error("presets duplicate requires --source and --target")
        saved = presets.duplicate_preset(args.source, args.target, overwrite=args.overwrite)
        if args.json:
            _print_json({"saved": str(saved), "source": args.source, "target": args.target})
        else:
            print(f"Duplicated preset to: {saved}")
        return 0
    if action == "delete":
        if not args.name:
            parser.error("presets delete requires --name")
        removed = presets.delete_preset(args.name)
        if args.json:
            _print_json({"deleted": str(removed), "name": args.name})
        else:
            print(f"Deleted preset: {removed}")
        return 0
    parser.error(f"unknown presets action: {action}")
    return 2


def _handle_roles(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    action = args.action
    if action == "list":
        items = roles.list_roles()
        if args.json:
            _print_json(items)
        else:
            for item in items:
                tag = "built-in" if item.get("builtin") else "user"
                print(f"{item['id']} ({tag}) - {_printable(item.get('name', ''))} [{item.get('model', '')}]")
        return 0
    if action == "show":
        if not args.id:
            parser.error("roles show requires --id")
        _print_json(roles.load_role(args.id))
        return 0
    if action == "save":
        if args.file is None:
            parser.error("roles save requires --file")
        data = _load_json_object_file(args.file, "Role file")
        if args.id:
            data["id"] = args.id
        saved = roles.save_role(data, overwrite=args.overwrite)
        if args.json:
            _print_json({"saved": str(saved), "id": data.get("id", "")})
        else:
            print(f"Saved role: {saved}")
        return 0
    if action == "delete":
        if not args.id:
            parser.error("roles delete requires --id")
        removed = roles.delete_role(args.id)
        if args.json:
            _print_json({"deleted": str(removed), "id": args.id})
        else:
            print(f"Deleted role: {removed}")
        return 0
    if action == "compose":
        role_ids = _parse_role_ids(args.role)
        if len(role_ids) != 3:
            parser.error("roles compose requires exactly 3 specialist role IDs via --role")
        composed = roles.compose_council_roles(role_ids)
        _print_json(composed)
        return 0
    parser.error(f"unknown roles action: {action}")
    return 2


def _handle_history(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    action = args.action
    if action == "list":
        runs_root = _absolute_path(args.runs_root) if args.runs_root is not None else None
        result = history.list_runs(
            runs_root,
            status=args.status,
            query=args.query,
            model=args.model,
            limit=args.limit,
            include_usage=args.usage,
        )
        if args.json:
            _print_json(result)
        else:
            runs = result["runs"]
            if not runs:
                print("No saved runs found.")
            for item in runs:
                prompt_preview = _printable(item.get("prompt", ""))[:80]
                line = f"{item['folder']} [{item['status']}] {prompt_preview}"
                if args.usage and isinstance(item.get("usage"), dict):
                    tok = item["usage"].get("total_tokens")
                    if tok is not None:
                        line += f" ({tok} tokens)"
                print(line)
        return 0
    if action == "compare":
        if args.left is None or args.right is None:
            parser.error("history compare requires --left and --right")
        diff = history.compare_runs(_absolute_path(args.left), _absolute_path(args.right))
        if args.json:
            _print_json(diff)
        else:
            print(f"Left:  {diff['left']['folder']} ({diff['left']['status']})")
            print(f"Right: {diff['right']['folder']} ({diff['right']['status']})")
            for warning in diff["compatibility"]["warnings"]:
                print(f"Warning: {warning}")
            recs = diff["consensus"]["recommendations"]
            print(
                f"Recommendations: +{len(recs['added'])} / -{len(recs['removed'])} / "
                f"~{len(recs['changed'])} / ={len(recs['unchanged'])}"
            )
        return 0
    if action == "rerun":
        if args.source_run is None or args.target_run is None:
            parser.error("history rerun requires --source-run and --target-run")
        prepared = history.prepare_rerun(
            _absolute_path(args.source_run),
            _absolute_path(args.target_run),
            preset=args.preset,
            model_overrides=args.model_override,
            reasoning=args.reasoning,
            transport=args.transport,
            base_url=args.base_url,
        )
        if args.json:
            _print_json(
                {
                    "run_dir": str(prepared["run_dir"]),
                    "rerun_from": prepared["manifest"].get("rerun_from", {}),
                    "configuration": prepared["configuration"],
                }
            )
        else:
            print(f"Prepared rerun: {prepared['run_dir']}")
            print(f"Resume with: ai-council run --resume --run-dir {prepared['run_dir']}")
        return 0
    parser.error(f"unknown history action: {action}")
    return 2


def _load_run_state(run_dir: Path) -> dict:
    path = _local_file(run_dir, "state.json", ".json")
    if not path.is_file():
        raise ConfigurationError(f"No council has run in {run_dir}: state.json is missing.")
    return json.loads(path.read_text(encoding="utf-8"))


def _handle_findings(args: argparse.Namespace) -> int:
    run_dir = _absolute_path(args.run_dir)
    state = _load_run_state(run_dir)
    citation_results = None
    manifest_file = _local_file(run_dir, "manifest.json", ".json")
    if args.verify_citations and manifest_file.exists():
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        citation_results = citations.verify_state_citations(run_dir, state, manifest=manifest)
    items = findings.extract_structured_findings(
        state,
        citation_results=citation_results,
        include_specialist_findings=args.include_specialists,
    )
    items = findings.filter_findings(
        items,
        severity=args.severity,
        confidence=args.confidence,
        category=args.category,
        status=args.status,
    )
    items = findings.sort_findings(items, by=args.sort, reverse=args.reverse)
    if args.json:
        _print_json(items)
    else:
        if not items:
            print("No findings matched.")
        for item in items:
            print(
                f"[{item['severity']}/{item['confidence']}/{item['status']}] "
                f"{item['finding_id']}: {_printable(item['title'])}"
            )
    if args.fail_on is not None:
        if state.get("status") not in ("complete", "iteration_limit"):
            raise ConfigurationError("--fail-on needs a finished run; this one has no final answer yet.")
        gate = findings.SEVERITIES[: findings.SEVERITIES.index(args.fail_on) + 1]
        if any(item["severity"] in gate and item["status"] != "rejected" for item in items):
            return 3
    return 0


def _handle_recover(args: argparse.Namespace) -> int:
    run_dir = _absolute_path(args.run_dir)
    result = recover_run(run_dir, retry_unknown=args.retry_unknown, clear_lock=args.clear_lock)
    if args.json:
        _print_json(result)
        return 0
    print(f"Status: {result['status']}" + (" (locked)" if result["locked"] else ""))
    for name in result["released"]:
        print(f"Will be called again on resume: {name}")
    for name in result["uncertain"]:
        print(f"Unknown outcome: {name}")
    if result["locked"]:
        print("If no council is working on this run, add --clear-lock.")
    if result["uncertain"]:
        print("These calls may already have been billed. Add --retry-unknown to allow a second attempt.")
    elif not result["locked"]:
        print(f'Continue with: ai-council --resume --run-dir "{run_dir}"')
    return 0


def _handle_report(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    run_dir = _absolute_path(args.run_dir)
    state = _load_run_state(run_dir)
    manifest_file = _local_file(run_dir, "manifest.json", ".json")
    manifest = json.loads(manifest_file.read_text(encoding="utf-8")) if manifest_file.exists() else None
    citation_results = (
        citations.verify_state_citations(run_dir, state, manifest=manifest)
        if manifest is not None
        else None
    )
    fmt = args.format
    if fmt == "all" and args.output is not None:
        parser.error("--output cannot be used with --format all")
    if fmt == "all" and args.stdout:
        parser.error("--stdout cannot be used with --format all")

    written: list[Path] = []
    if fmt in ("json", "all"):
        out_path = _absolute_path(args.output) if args.output is not None else None
        path = report_json.write_json_report(
            run_dir,
            state,
            output_path=out_path,
            citation_results=citation_results,
            manifest=manifest,
            include_specialist_findings=args.include_specialists,
        )
        written.append(path)
    if fmt in ("sarif", "all"):
        out_path = _absolute_path(args.output) if args.output is not None else None
        path = report_json.write_sarif_report(
            run_dir,
            state,
            output_path=out_path,
            citation_results=citation_results,
            manifest=manifest,
            include_specialist_findings=args.include_specialists,
        )
        written.append(path)
    if fmt in ("md", "all"):
        if args.output is not None:
            parser.error("--output is not supported for Markdown reports; report.md is written in --run-dir")
        path = report_md.write_report(run_dir, state, manifest=manifest)
        written.append(path)

    if args.stdout:
        sys.stdout.write(written[0].read_text(encoding="utf-8"))
    else:
        for path in written:
            print(path)
    return 0


def _handle_bundle(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    signing_key: str | None = None
    if args.signing_key_env:
        signing_key = os.environ.get(args.signing_key_env)
        if not signing_key:
            raise ConfigurationError(
                f"Signing key environment variable {args.signing_key_env!r} is unset or empty."
            )
    bundle_path = _absolute_path(args.bundle)
    if args.action == "export":
        if args.run_dir is None:
            parser.error("bundle export requires --run-dir")
        manifest = bundles.export_bundle(
            _absolute_path(args.run_dir),
            bundle_path,
            include_sources=args.include_sources,
            include_prompt=args.include_prompt,
            include_state_metadata=not args.no_state_metadata,
            signing_key=signing_key,
            signer=args.signer,
        )
        if args.json:
            _print_json({"bundle": str(bundle_path), "manifest": manifest})
        else:
            print(f"Exported bundle: {bundle_path}")
        return 0
    if args.action == "verify":
        result = bundles.verify_bundle(bundle_path, signing_key=signing_key)
        if args.json:
            _print_json(result)
        else:
            print(
                f"Valid: {result['valid']} "
                f"(bundle={result['bundle_integrity']}, "
                f"snapshot={result['snapshot_integrity']}, "
                f"signature={result['signature_status']})"
            )
            for err in result.get("errors", []):
                print(f"Error: {_printable(err)}")
        return 0 if result["valid"] else 2
    parser.error(f"unknown bundle action: {args.action}")
    return 2


def _handle_batch(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    action = args.action
    if action == "run":
        if args.spec is None:
            parser.error("batch run requires --spec")
        spec = _load_json_object_file(args.spec, "Batch spec")
        runs_root = _absolute_path(args.runs_root) if args.runs_root is not None else get_runs_dir("") / "batch"
        summary_dir = _absolute_path(args.summary_dir) if args.summary_dir is not None else None
        ask = accept_recommendations if args.yes else console_ask
        choose_level = None if args.yes else console_choose_level
        summary = asyncio.run(
            batch.run_batch(
                spec,
                runs_root=runs_root,
                ask=ask,
                choose_level=choose_level,
                retry_failed=args.retry_failed,
                summary_dir=summary_dir,
            )
        )
        if args.json:
            _print_json(summary)
        else:
            print(f"Batch summary JSON: {summary['summary_json']}")
            print(f"Batch summary Markdown: {summary['summary_md']}")
        counts = summary["counts"]
        return 0 if counts["failed"] == 0 and counts["skipped_uncertain"] == 0 else 2
    if action == "compare":
        if args.left is None or args.right is None:
            parser.error("batch compare requires --left and --right")
        diff = batch.compare_batches(_absolute_path(args.left), _absolute_path(args.right))
        if args.json:
            _print_json(diff)
        else:
            print(f"Batch compare: {len(diff['targets'])} target(s)")
            for item in diff["targets"]:
                line = f"{item['id']}: {item['left_status']} -> {item['right_status']}"
                comparison = item["comparison"]
                if comparison and comparison["comparable"]:
                    line += (
                        f", recommendations +{len(comparison['added_recommendations'])}"
                        f"/-{len(comparison['removed_recommendations'])}"
                        f", {len(comparison['changed_decisions'])} changed decision(s)"
                    )
                print(line)
        return 0
    if action == "schedule-list":
        items = batch.list_schedules()
        if args.json:
            _print_json(items)
        else:
            for item in items:
                schedule = item["schedule"]
                state_word = "enabled" if schedule["enabled"] else "disabled"
                interval = schedule["interval_minutes"]
                print(f"{item['name']} ({state_word}) " + (f"every {interval}m" if interval else "runs once"))
        return 0
    if action == "schedule-save":
        if args.schedule_file is None:
            parser.error("batch schedule-save requires --schedule-file")
        data = _load_json_object_file(args.schedule_file, "Schedule file")
        if args.schedule:
            data["name"] = args.schedule
        saved = batch.save_schedule(data)
        if args.json:
            _print_json({"saved": str(saved), "name": data.get("name", "")})
        else:
            print(f"Saved schedule: {saved}")
        return 0
    if action == "schedule-enable":
        if not args.schedule:
            parser.error("batch schedule-enable requires --schedule")
        batch.enable_schedule(args.schedule)
        print(f"Enabled schedule: {args.schedule}")
        return 0
    if action == "schedule-disable":
        if not args.schedule:
            parser.error("batch schedule-disable requires --schedule")
        batch.disable_schedule(args.schedule)
        print(f"Disabled schedule: {args.schedule}")
        return 0
    if action == "schedule-run-due":
        runs_root = _absolute_path(args.runs_root) if args.runs_root is not None else get_runs_dir("") / "batch"
        # The file name is the schedule's identity; the spec's own name is free text.
        specs = {path.stem: batch.load_batch_spec(path) for path in batch.list_batch_specs()}
        due = {name: spec for name, spec in specs.items() if batch.is_schedule_due(spec)}
        ask = accept_recommendations if args.yes else console_ask
        choose_level = None if args.yes else console_choose_level
        summaries = []
        for name, spec in due.items():
            summary = asyncio.run(
                batch.run_batch(
                    spec,
                    runs_root=runs_root / name,
                    ask=ask,
                    choose_level=choose_level,
                    retry_failed=args.retry_failed,
                )
            )
            batch.record_schedule_run(name)
            summaries.append({"schedule": name, "summary": summary})
        if args.json:
            _print_json({"executed": len(summaries), "runs": summaries})
        else:
            print(f"Executed {len(summaries)} due schedule(s).")
        troubled = any(
            item["summary"]["counts"]["failed"] or item["summary"]["counts"]["skipped_uncertain"]
            for item in summaries
        )
        return 2 if troubled else 0
    parser.error(f"unknown batch action: {action}")
    return 2


def _handle_view(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    origin = validate_origin(args.origin) if args.origin else ""
    if args.run_dir is not None:
        run_dir = _absolute_path(args.run_dir)
        if not run_dir.is_dir():
            parser.error(f"run folder not found: {run_dir}")
        page = view.render_run(run_dir, amp_url=origin)
    else:
        runs_root = (
            _absolute_path(args.runs_root)
            if args.runs_root is not None
            else get_runs_dir(origin if args.origin is not None else None)
        )
        if not runs_root.is_dir():
            parser.error(f"runs folder not found: {runs_root}")
        page = view.render_index(runs_root.resolve(), amp_url=origin)
    resolved = page.resolve()
    print(resolved)
    if args.open:
        webbrowser.open(resolved.as_uri())
    return 0


def _handle_setup(args: argparse.Namespace) -> int:
    if args.origin is not None:
        origin = validate_origin(args.origin)
        home = get_home()
        home.mkdir(parents=True, exist_ok=True)
        origin_file = home / "workspace.txt"
        tmp = origin_file.with_suffix(".txt.tmp")
        try:
            tmp.write_text(origin + "\n", encoding="utf-8")
            tmp.replace(origin_file)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        print(f"Saved workspace origin: {origin}")
        print(f"Runs directory: {get_runs_dir(origin)}")

    if args.list_models:
        origin = validate_origin(args.origin) if args.origin else current_origin()
        if not origin:
            raise ConfigurationError("No Amp workspace origin configured; pass --origin <url> first.")
        cli_path = find_cli()
        try:
            result = subprocess.run(
                [str(cli_path), "models", "--json"],
                timeout=30,
                check=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env={**_child_environment(origin)},
            )
            available = sorted(m["id"] for m in json.loads(result.stdout)["models"] if m.get("available"))
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
            raise ConfigurationError(
                "Could not read the model list. Check the URL, sign in with Amp and retry setup."
            ) from None
        print("Available models:")
        for model_id in available:
            print(f"  {model_id}")

    if args.show or (args.origin is None and not args.list_models):
        origin = current_origin()
        print(f"Home: {get_home()}")
        print(f"Origin: {origin or '(none)'}")
        print(f"Runs directory: {get_runs_dir()}")
        amp = backends.amp_status()
        print("Amp seats (amp/<provider>/<model>): " + ("ready" if amp["ready"] else "not ready; " + amp["problem"]))
    return 0


def _handle_run(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    if args.follow_up is not None and (not args.resume or args.prepare_only):
        parser.error("--follow-up asks about a finished run: add --resume and that run's --run-dir")

    accept_recs = bool(args.yes or args.accept_recommendations)
    preset_max_iterations: int | None = None
    preset_call_timeout: float | None = None
    preset_total_timeout: float | None = None

    if args.resume:
        if args.run_dir is None:
            parser.error("--resume requires --run-dir")
        if (
            args.skip_intake
            or args.git_diff
            or any(
                value is not None
                for value in (
                    args.config,
                    args.preset,
                    args.role,
                    args.prompt,
                    args.prompt_file,
                    args.model,
                    args.context,
                    args.repo,
                    args.reasoning,
                    args.transport,
                    args.base_url,
                    args.git_base,
                    args.git_head,
                )
            )
        ):
            parser.error(
                "Resume uses the saved configuration; start a new run to change task, models, "
                "context, transport or reasoning level"
            )
        run_dir = _absolute_path(args.run_dir)
        manifest_file = _local_file(run_dir, "manifest.json", ".json")
        if not manifest_file.is_file():
            raise ConfigurationError(f"No prepared run in {run_dir}: manifest.json is missing.")
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        configuration = validate_configuration(manifest.get("council_config", DEFAULT_CONFIGURATION))
        origin = ""
        if uses_amp(configuration):
            origin = current_origin()
            if not origin or (manifest.get("amp_url") and manifest["amp_url"] != origin):
                raise ConfigurationError(
                    "Run Amp origin is missing or different; select the original workspace or start a new run"
                )
        else:
            origin = manifest.get("amp_url", "")
    else:
        if args.preset is not None and args.config is not None:
            parser.error("--preset cannot be combined with --config")

        role_definitions: dict[str, dict] | None = None
        if args.preset is not None:
            prompt_text = args.prompt
            if args.prompt_file is not None:
                prompt_text = _read_text_file(_absolute_path(args.prompt_file), "Prompt file")
            if prompt_text is None:
                parser.error("--preset requires --prompt or --prompt-file")
            applied = presets.apply_preset(
                args.preset,
                prompt=prompt_text,
                model_overrides=None if args.role else args.model,
                context_files=args.context,
                intake=False if args.skip_intake else None,
                reasoning=args.reasoning,
                transport=args.transport,
                base_url=args.base_url,
                max_iterations=args.max_iterations,
                call_timeout=args.call_timeout,
                total_timeout=args.total_timeout,
                run_defaults=True,
            )
            configuration = applied["configuration"]
            preset_max_iterations = applied["max_iterations"]
            preset_call_timeout = applied["call_timeout"]
            preset_total_timeout = applied["total_timeout"]
        else:
            configuration = resolve_configuration(
                args.config,
                prompt=args.prompt,
                prompt_file=args.prompt_file,
                model_overrides=None if args.role else args.model,
                context_files=args.context,
                intake=not args.skip_intake,
                reasoning=args.reasoning,
                transport=args.transport,
                base_url=args.base_url,
                run_defaults=True,
            )

        if args.role:
            role_ids = _parse_role_ids(args.role)
            composed = roles.compose_council_roles(
                role_ids,
                coordinator_model=configuration["models"].get("coordinator"),
                coordinator_instructions=configuration["roles"].get("coordinator"),
            )
            configuration = validate_configuration(
                {**configuration, "models": composed["models"], "roles": composed["roles"]}
            )
            if args.model:
                configuration = apply_model_overrides(configuration, args.model)
            role_definitions = composed["role_definitions"]

        level = configuration.get("reasoning")
        max_iter_check = args.max_iterations if args.max_iterations is not None else preset_max_iterations
        if level is None and (max_iter_check == 1 or args.reasoning is not None):
            parser.error("Reasoning levels and a maximum loop count of 1 need a custom task; use --prompt")
        if level in ROUNDS and ROUNDS[level] > (max_iter_check or 3):
            parser.error(
                f"--reasoning {level} needs {ROUNDS[level]} rounds, more than "
                f"--max-iterations {max_iter_check}"
            )
        if (
            "intake" in configuration
            and not args.prepare_only
            and not accept_recs
            and not sys.stdin.isatty()
        ):
            parser.error(
                "The prompt intake asks its questions on the console, and this session has "
                "none. Add --yes to use its recommended answers as stated assumptions, "
                "or --skip-intake to run without the intake."
            )

        use_git_diff = bool(args.git_diff or args.git_base is not None or args.git_head is not None)
        if use_git_diff and configuration["context_files"]:
            parser.error("--git-diff cannot be combined with --context paths")
        if not use_git_diff and configuration["context_files"] and args.repo is None:
            parser.error("--repo is required as the context root when context files are selected")

        origin = ""
        if uses_amp(configuration):
            origin = current_origin()
            if not origin:
                raise ConfigurationError(
                    "Select an Amp workspace before preparing an Amp run (ai-council setup --origin <url>)"
                )

        if args.run_dir is not None:
            run_dir = _absolute_path(args.run_dir)
        else:
            runs_root = get_runs_dir(origin if configuration.get("transport") == "amp" else "")
            stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
            run_dir = _absolute_path(runs_root / f"run-{stamp}-{uuid.uuid4().hex[:6]}")

        default_root = Path.home() if Path.home().is_dir() else Path(tempfile.gettempdir())
        role_names = tuple(role for role in configuration["models"] if role != "coordinator")
        if use_git_diff:
            git_repo = args.repo if args.repo is not None else Path.cwd()
            manifest, review = git_diff.build_git_context_pack(
                git_repo,
                run_dir,
                role_names,
                base=args.git_base,
                head=args.git_head or "HEAD",
            )
            configuration = batch._append_git_diff_prompt(configuration, review)
            configuration["context_files"] = list(manifest["context_paths"])
            configuration = validate_configuration(configuration)
            manifest["git_review"] = {
                key: review[key]
                for key in ("repo_root", "base", "head", "included_files", "skipped_files", "truncated")
                if key in review
            }
        else:
            root = args.repo if args.repo is not None else default_root
            manifest = build_context_pack(root, run_dir, configuration["context_files"], role_names)

        if origin:
            manifest["amp_url"] = origin
        if role_definitions is not None:
            manifest["role_definitions"] = role_definitions
        manifest["council_config"] = configuration
        save_json(run_dir / "manifest.json", manifest)

    if args.prepare_only:
        print("Source snapshot prepared; no model calls were made.")
        print("Prepared run: " + str(run_dir))
        return 0

    transport = build_transport(configuration, origin=origin)
    saved = args.resume and (run_dir / "state.json").exists()
    max_iterations = args.max_iterations if args.max_iterations is not None else preset_max_iterations
    if max_iterations is None:
        max_iterations = (
            json.loads(_local_file(run_dir, "state.json", ".json").read_text(encoding="utf-8"))[
                "max_iterations"
            ]
            if saved
            else 3
            if "reasoning" in configuration
            else 2
        )
    call_timeout = (
        args.call_timeout
        if args.call_timeout is not None
        else (preset_call_timeout if preset_call_timeout is not None else 300.0)
    )
    total_timeout = (
        args.total_timeout
        if args.total_timeout is not None
        else (preset_total_timeout if preset_total_timeout is not None else 1200.0)
    )

    state = asyncio.run(
        run_council(
            run_dir,
            manifest,
            transport=transport,
            ask=accept_recommendations if accept_recs else console_ask,
            choose_level=None if accept_recs else console_choose_level,
            follow_up=args.follow_up,
            max_iterations=max_iterations,
            call_timeout=call_timeout,
            total_timeout=total_timeout,
            resume=saved,
        )
    )
    if args.follow_up is not None:
        entry = state["follow_ups"][-1]
        print("\n" + _printable(entry["answer"] or entry.get("error", "")))
        if entry["needs_new_run"]:
            print(
                "The coordinator says this needs analysis the council did not do; "
                "start a new run for it."
            )
    print("Report: " + str(run_dir / "report.md"))
    if args.sarif:
        sarif_path = report_json.write_sarif_report(run_dir, state, manifest=manifest)
        print("SARIF: " + str(sarif_path))
    report_origin = origin if configuration.get("transport") == "amp" else ""
    show_pages(run_dir, args.view, amp_url=report_origin)
    if args.follow_up is not None:
        return 0 if state["follow_ups"][-1]["answer"] else 2
    return 0 if state["status"] == "complete" else 2


def main(argv: list[str] | None = None) -> int:
    """Unified CLI entrypoint for ``ai-council`` and all council subcommands."""
    tokens = list(sys.argv[1:] if argv is None else argv)
    subcommand = tokens[0] if tokens and tokens[0] in _SUBCOMMANDS else ""

    try:
        if subcommand == "completions":
            return _handle_completions(_build_completions_parser().parse_args(tokens[1:]))
        if subcommand == "view":
            parser = _build_view_parser()
            args = parser.parse_args(tokens[1:])
            return _handle_view(args, parser)
        if subcommand == "setup":
            parser = _build_setup_parser()
            args = parser.parse_args(tokens[1:])
            return _handle_setup(args)
        if subcommand == "ui":
            parser = _build_ui_parser()
            args = parser.parse_args(tokens[1:])
            return _handle_ui(args)
        if subcommand == "presets":
            parser = _build_presets_parser()
            args = parser.parse_args(tokens[1:])
            return _handle_presets(args, parser)
        if subcommand == "roles":
            parser = _build_roles_parser()
            args = parser.parse_args(tokens[1:])
            return _handle_roles(args, parser)
        if subcommand == "history":
            parser = _build_history_parser()
            args = parser.parse_args(tokens[1:])
            return _handle_history(args, parser)
        if subcommand == "findings":
            parser = _build_findings_parser()
            args = parser.parse_args(tokens[1:])
            return _handle_findings(args)
        if subcommand == "recover":
            return _handle_recover(_build_recover_parser().parse_args(tokens[1:]))
        if subcommand == "report":
            parser = _build_report_parser()
            args = parser.parse_args(tokens[1:])
            return _handle_report(args, parser)
        if subcommand == "bundle":
            parser = _build_bundle_parser()
            args = parser.parse_args(tokens[1:])
            return _handle_bundle(args, parser)
        if subcommand == "batch":
            parser = _build_batch_parser()
            args = parser.parse_args(tokens[1:])
            return _handle_batch(args, parser)

        parser = _build_run_parser()
        run_tokens = tokens[1:] if subcommand == "run" else tokens
        args = parser.parse_args(run_tokens)
        return _handle_run(args, parser)
    except KeyboardInterrupt:
        print("Council cancelled; reconcile saved operations before resuming.", file=sys.stderr)
        return 130
    except (
        ConfigurationError,
        SourcePackError,
        TransportError,
        TransportTimeoutError,
        PromptBudgetError,
        bundles.BundleError,
        LedgerError,
        CouncilBlockedError,
    ) as error:
        print(f"Council blocked ({type(error).__name__}): {error}", file=sys.stderr)
        return 2
    except ValueError as error:
        detail = (
            str(error)
            if subcommand not in {"", "run"}
            else "Inspect the local state and safe diagnostics."
        )
        print(f"Council blocked ({type(error).__name__}): {detail}", file=sys.stderr)
        return 2
    except Exception as error:  # noqa: BLE001
        print(
            f"Council blocked ({type(error).__name__}): Inspect the local state and safe diagnostics.",
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    sys.exit(main())
