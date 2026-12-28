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

from . import __version__, completions, view
from .config import DEFAULT_CONFIGURATION, ConfigurationError, resolve_configuration, validate_configuration
from .ledger import _local_file, save_json
from .orchestrator import run_council
from .prompts import LEVEL_WORDS, ROUNDS
from .source_pack import SourcePackError, _absolute_path, build_context_pack
from .transports import PromptBudgetError, TransportError, TransportTimeoutError, build_transport
from .transports.amp import _child_environment, find_cli
from .validation import MAX_INTAKE_ANSWER, _printable
from .workspace import current_origin, get_home, get_runs_dir, validate_origin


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
            "Subcommands: run (default), view, setup, completions."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--repo", type=Path, help="Context root directory for --context files")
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
    task = parser.add_mutually_exclusive_group()
    task.add_argument("--prompt", help="Task for a general-purpose council")
    task.add_argument("--prompt-file", type=Path, help="Read the task from a UTF-8 text file")
    parser.add_argument("--model", action="append", help="Override one configured role: role=provider/model")
    parser.add_argument(
        "--context",
        action="append",
        help="Exact root-relative code/document path; requires --repo",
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
    parser.add_argument("--call-timeout", type=float, default=300)
    parser.add_argument("--total-timeout", type=float, default=1200)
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
    return 0


def _handle_run(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    if args.follow_up is not None and (not args.resume or args.prepare_only):
        parser.error("--follow-up asks about a finished run: add --resume and that run's --run-dir")

    accept_recs = bool(args.yes or args.accept_recommendations)
    if args.resume:
        if args.run_dir is None:
            parser.error("--resume requires --run-dir")
        if args.skip_intake or any(
            value is not None
            for value in (
                args.config,
                args.prompt,
                args.prompt_file,
                args.model,
                args.context,
                args.repo,
                args.reasoning,
                args.transport,
                args.base_url,
            )
        ):
            parser.error(
                "Resume uses the saved configuration; start a new run to change task, models, "
                "context, transport or reasoning level"
            )
        run_dir = _absolute_path(args.run_dir)
        manifest = json.loads(_local_file(run_dir, "manifest.json", ".json").read_text(encoding="utf-8"))
        configuration = validate_configuration(manifest.get("council_config", DEFAULT_CONFIGURATION))
        origin = ""
        if configuration.get("transport") == "amp":
            origin = current_origin()
            if not origin or (manifest.get("amp_url") and manifest["amp_url"] != origin):
                raise ConfigurationError(
                    "Run Amp origin is missing or different; select the original workspace or start a new run"
                )
        else:
            origin = manifest.get("amp_url", "")
    else:
        configuration = resolve_configuration(
            args.config,
            prompt=args.prompt,
            prompt_file=args.prompt_file,
            model_overrides=args.model,
            context_files=args.context,
            intake=not args.skip_intake,
            reasoning=args.reasoning,
            transport=args.transport,
            base_url=args.base_url,
            run_defaults=True,
        )
        level = configuration.get("reasoning")
        if level is None and (args.max_iterations == 1 or args.reasoning is not None):
            parser.error("Reasoning levels and a maximum loop count of 1 need a custom task; use --prompt")
        if level in ROUNDS and ROUNDS[level] > (args.max_iterations or 3):
            parser.error(
                f"--reasoning {level} needs {ROUNDS[level]} rounds, more than "
                f"--max-iterations {args.max_iterations}"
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
        if configuration["context_files"] and args.repo is None:
            parser.error("--repo is required as the context root when context files are selected")

        origin = ""
        if configuration.get("transport") == "amp":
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
        root = args.repo if args.repo is not None else default_root
        roles = tuple(role for role in configuration["models"] if role != "coordinator")
        manifest = build_context_pack(root, run_dir, configuration["context_files"], roles)
        if origin:
            manifest["amp_url"] = origin
        manifest["council_config"] = configuration
        save_json(run_dir / "manifest.json", manifest)

    if args.prepare_only:
        print("Source snapshot prepared; no model calls were made.")
        print("Prepared run: " + str(run_dir))
        return 0

    transport = build_transport(configuration, origin=origin)
    saved = args.resume and (run_dir / "state.json").exists()
    max_iterations = args.max_iterations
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

    state = asyncio.run(
        run_council(
            run_dir,
            manifest,
            transport=transport,
            ask=accept_recommendations if accept_recs else console_ask,
            choose_level=None if accept_recs else console_choose_level,
            follow_up=args.follow_up,
            max_iterations=max_iterations,
            call_timeout=args.call_timeout,
            total_timeout=args.total_timeout,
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
    report_origin = origin if configuration.get("transport") == "amp" else ""
    show_pages(run_dir, args.view, amp_url=report_origin)
    if args.follow_up is not None:
        return 0 if state["follow_ups"][-1]["answer"] else 2
    return 0 if state["status"] == "complete" else 2


def main(argv: list[str] | None = None) -> int:
    """Unified CLI entrypoint for ``ai-council`` (``run``, ``view``, ``setup``, ``completions`` and top-level flags)."""
    tokens = list(sys.argv[1:] if argv is None else argv)
    subcommand = tokens[0] if tokens and tokens[0] in {"run", "view", "setup", "completions"} else ""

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
    ) as error:
        print(f"Council blocked ({type(error).__name__}): {error}", file=sys.stderr)
        return 2
    except ValueError as error:
        detail = (
            str(error)
            if subcommand in {"setup", "view"}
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
