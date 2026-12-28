"""Unified ai-council CLI tests (offline --prepare-only, view, setup, and run)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from ai_council import cli, workspace
from ai_council.config import ConfigurationError
from ai_council.transports.amp import AmpCallError
from ai_council.transports.base import TransportRequest, TransportResponse

_ENV_KEYS = (
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "OPENROUTER_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "AMP_API_KEY",
    "AMP_URL",
)


class CliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="ai-council-cli-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        clean_env = {k: v for k, v in os.environ.items() if k not in _ENV_KEYS}
        clean_env["AI_COUNCIL_HOME"] = str(self.home)
        self.enterContext(patch.dict(os.environ, clean_env, clear=True))

    def test_completions_print_script_for_each_shell(self) -> None:
        for shell, marker in (("bash", "complete -o default"), ("zsh", "#compdef"), ("fish", "complete -c")):
            stdout = io.StringIO()
            with self.subTest(shell=shell), contextlib.redirect_stdout(stdout):
                self.assertEqual(0, cli.main(["completions", shell]))
                script = stdout.getvalue()
                self.assertIn(marker, script)
                for word in ("prepare-only", "reasoning", "runs-root", "list-models"):
                    self.assertIn(word, script)

    def test_completions_reject_unknown_shell(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx:
            cli.main(["completions", "tcsh"])
        self.assertEqual(2, ctx.exception.code)

    def test_completions_broken_pipe_unit_returns_zero_with_empty_stderr(self) -> None:
        class _BrokenOut(io.StringIO):
            def write(self, s: str) -> int:
                raise BrokenPipeError("Broken pipe")

        err = io.StringIO()
        with (
            contextlib.redirect_stdout(_BrokenOut()),
            contextlib.redirect_stderr(err),
        ):
            rc = cli.main(["completions", "zsh"])
        self.assertEqual(0, rc)
        self.assertEqual("", err.getvalue())

    def test_completions_windows_einval_pipe_returns_zero_with_empty_stderr(self) -> None:
        class _WinBrokenOut(io.StringIO):
            def flush(self) -> None:
                raise OSError(22, "Invalid argument")

        err = io.StringIO()
        with (
            contextlib.redirect_stdout(_WinBrokenOut()),
            contextlib.redirect_stderr(err),
        ):
            rc = cli.main(["completions", "zsh"])
        self.assertEqual(0, rc)
        self.assertEqual("", err.getvalue())

    def test_completions_non_pipe_oserror_is_not_swallowed(self) -> None:
        class _PermissionOut(io.StringIO):
            def flush(self) -> None:
                raise PermissionError(13, "Permission denied")

        err = io.StringIO()
        with (
            contextlib.redirect_stdout(_PermissionOut()),
            contextlib.redirect_stderr(err),
        ):
            rc = cli.main(["completions", "zsh"])
        self.assertEqual(2, rc)
        self.assertIn("PermissionError", err.getvalue())

    def test_completions_broken_pipe_falls_back_when_devnull_dup2_fails(self) -> None:
        class _BrokenFdOut(io.StringIO):
            def fileno(self) -> int:
                return 99

            def write(self, s: str) -> int:
                raise BrokenPipeError("Broken pipe")

            def flush(self) -> None:
                self.flushed = True

        out = _BrokenFdOut()
        err = io.StringIO()
        dup2_calls: list[tuple[int, int]] = []

        def fake_dup2(src: int, dst: int) -> int:
            dup2_calls.append((src, dst))
            if len(dup2_calls) == 1:
                raise OSError(22, "Invalid argument")
            return dst

        orig_open = os.open
        orig_close = os.close

        def fake_open(path: object, flags: int, mode: int = 0o777) -> int:
            if path == os.devnull:
                return 88
            return orig_open(path, flags, mode)

        def fake_close(fd: int) -> None:
            if fd == 88:
                return
            orig_close(fd)

        with (
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
            patch("os.open", side_effect=fake_open),
            patch("os.close", side_effect=fake_close),
            patch("os.dup2", side_effect=fake_dup2),
        ):
            rc = cli.main(["completions", "zsh"])
        self.assertEqual(0, rc)
        self.assertEqual("", err.getvalue())
        self.assertEqual(2, len(dup2_calls))
        self.assertEqual(99, dup2_calls[1][1])
        self.assertTrue(getattr(out, "flushed", False))

    def test_completions_broken_pipe_subprocess_exits_cleanly(self) -> None:
        read_fd, write_fd = os.pipe()
        os.close(read_fd)
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "ai_council.cli", "completions", "zsh"],
                check=False,
                stdout=write_fd,
                stderr=subprocess.PIPE,
                text=True,
                timeout=10,
            )
        finally:
            os.close(write_fd)
        self.assertEqual(0, proc.returncode, f"stderr={proc.stderr!r}")
        self.assertEqual("", proc.stderr)

    def test_prepare_only_succeeds_offline_without_keys_or_amp_cli(self) -> None:
        run_dir = self.root / "prep-run"
        stdout = io.StringIO()
        with (
            patch.dict(sys.modules, {"amp_sdk": None}),
            patch("shutil.which", return_value=None),
            contextlib.redirect_stdout(stdout),
        ):
            rc = cli.main(["--prompt", "Compare A and B", "--prepare-only", "--run-dir", str(run_dir)])
        self.assertEqual(0, rc)
        self.assertTrue((run_dir / "manifest.json").is_file())
        self.assertTrue((run_dir / "01-analyst.txt").is_file())
        self.assertTrue((run_dir / "02-critic.txt").is_file())
        self.assertTrue((run_dir / "03-practical.txt").is_file())
        manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual("Compare A and B", manifest["council_config"]["prompt"])
        self.assertIn("Source snapshot prepared", stdout.getvalue())

    def test_run_subcommand_prepare_only_with_context_files(self) -> None:
        repo = self.root / "repo"
        (repo / "docs").mkdir(parents=True)
        (repo / "docs" / "spec.md").write_text("# Spec\nFirst line\nSecond line\n", encoding="utf-8")
        run_dir = self.root / "ctx-run"
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            rc = cli.main(
                [
                    "run",
                    "--prompt",
                    "Review spec",
                    "--repo",
                    str(repo),
                    "--context",
                    "docs/spec.md",
                    "--prepare-only",
                    "--run-dir",
                    str(run_dir),
                ]
            )
        self.assertEqual(0, rc)
        manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(["docs/spec.md"], manifest["context_paths"])
        pack_text = (run_dir / "01-analyst.txt").read_text(encoding="utf-8")
        self.assertIn("First line", pack_text)

    def test_view_subcommand_renders_index_and_decisions(self) -> None:
        runs_root = self.root / "runs"
        run_one = runs_root / "run-001"
        run_one.mkdir(parents=True)
        (run_one / "state.json").write_text(
            json.dumps(
                {
                    "status": "complete",
                    "started_at": "2026-12-10T10:00:00+00:00",
                    "configuration": {"prompt": "Evaluate design X"},
                    "coordinator": {"summary": "Adopt X with guardrails."},
                }
            ),
            encoding="utf-8",
        )
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            rc = cli.main(["view", "--runs-root", str(runs_root)])
        self.assertEqual(0, rc)
        self.assertEqual(str((runs_root / "index.html").resolve()), stdout.getvalue().strip())
        self.assertTrue((runs_root / "index.html").is_file())
        self.assertTrue((runs_root / "decisions.md").is_file())
        self.assertTrue((run_one / "report.html").is_file())
        self.assertIn("Evaluate design X", (runs_root / "decisions.md").read_text(encoding="utf-8"))

    def test_view_subcommand_single_run_dir_and_open(self) -> None:
        run_dir = self.root / "single-run"
        run_dir.mkdir()
        (run_dir / "state.json").write_text(
            json.dumps({"status": "complete", "configuration": {"prompt": "Single question"}}),
            encoding="utf-8",
        )
        stdout = io.StringIO()
        with (
            contextlib.redirect_stdout(stdout),
            patch("ai_council.cli.webbrowser.open") as browser_open,
        ):
            rc = cli.main(["view", "--run-dir", str(run_dir), "--open"])
        self.assertEqual(0, rc)
        report_html = (run_dir / "report.html").resolve()
        self.assertEqual(str(report_html), stdout.getvalue().strip())
        browser_open.assert_called_once_with(report_html.as_uri())

    def test_setup_subcommand_origin_and_show(self) -> None:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            rc = cli.main(["setup", "--origin", "https://Team-1.ampcode.app/"])
        self.assertEqual(0, rc)
        self.assertEqual("https://team-1.ampcode.app", workspace.current_origin())
        self.assertEqual(
            "https://team-1.ampcode.app",
            (self.home / "workspace.txt").read_text(encoding="utf-8").strip(),
        )

        show_out = io.StringIO()
        with contextlib.redirect_stdout(show_out):
            rc_show = cli.main(["setup", "--show"])
        self.assertEqual(0, rc_show)
        self.assertIn(str(self.home), show_out.getvalue())
        self.assertIn("https://team-1.ampcode.app", show_out.getvalue())

        bad_err = io.StringIO()
        with contextlib.redirect_stderr(bad_err):
            rc_bad = cli.main(["setup", "--origin", "http://not-amp.example"])
        self.assertNotEqual(0, rc_bad)
        self.assertIn("ampcode", bad_err.getvalue())

    def test_setup_list_models_uses_cli_without_importing_amp_sdk(self) -> None:
        cli.main(["setup", "--origin", "https://team-1.ampcode.app"])
        fake_stdout = json.dumps(
            {
                "models": [
                    {"id": "anthropic/claude-sonnet-4-6", "available": True},
                    {"id": "openai/gpt-5", "available": False},
                ]
            }
        ).encode("utf-8")

        class FakeCompleted:
            stdout = fake_stdout

        out = io.StringIO()
        with (
            patch.dict(sys.modules, {"amp_sdk": None}),
            patch("ai_council.cli.find_cli", return_value=Path("/usr/local/bin/amp")),
            patch("ai_council.cli.subprocess.run", return_value=FakeCompleted()),
            contextlib.redirect_stdout(out),
        ):
            rc = cli.main(["setup", "--list-models"])
        self.assertEqual(0, rc)
        self.assertIn("anthropic/claude-sonnet-4-6", out.getvalue())
        self.assertNotIn("openai/gpt-5", out.getvalue())

        err = io.StringIO()
        with (
            patch("ai_council.cli.find_cli", side_effect=AmpCallError("The existing Amp CLI is not available on PATH")),
            contextlib.redirect_stderr(err),
        ):
            rc_missing = cli.main(["setup", "--list-models"])
        self.assertNotEqual(0, rc_missing)
        self.assertIn("Amp CLI", err.getvalue())

    def test_live_run_with_mocked_transport_and_yes_flag(self) -> None:
        run_dir = self.root / "live-run"
        roles = ("analyst", "critic", "practical")

        class FakeTransport:
            async def invoke(self, request: TransportRequest) -> TransportResponse:
                assert request.request_id is not None
                name = request.request_id.rsplit(":", 1)[1]
                role = "coordinator" if name == "brief" else name.split("-", 2)[2]
                tid = "T-" + str(uuid.uuid5(uuid.NAMESPACE_DNS, role))
                if request.on_thread is not None:
                    request.on_thread(tid)
                if name == "brief":
                    payload: dict = {"ready": True}
                elif role == "coordinator":
                    payload = {
                        "verification_status": "reasoned_only",
                        "complete": True,
                        "summary": "Pick option A.",
                        "answer": "Option A is simpler.",
                        "unresolved": [],
                        "next_questions": [],
                        "recommendations": [
                            {
                                "finding_id": r + "-1",
                                "title": f"Rec {r}",
                                "decision": "propose",
                                "rationale": "Solid evidence.",
                                "risks": ["Low risk"],
                                "validation": ["Check test"],
                                "evidence": [],
                            }
                            for r in roles
                        ],
                    }
                else:
                    payload = {
                        "verification_status": "reasoned_only",
                        "summary": f"{role} summary",
                        "findings": [
                            {
                                "id": f"{role}-1",
                                "title": f"{role} title",
                                "analysis": "Analysis.",
                                "proposal": "Proposal.",
                                "rationale": "Rationale.",
                                "risks": ["Risk"],
                                "validation": ["Validate"],
                                "evidence": [],
                            }
                        ],
                        "peer_responses": [],
                    }
                return TransportResponse(thread_id=tid, model=request.model, text=json.dumps(payload))

        stdout = io.StringIO()
        with (
            patch("ai_council.cli.build_transport", return_value=FakeTransport()),
            contextlib.redirect_stdout(stdout),
        ):
            rc = cli.main(
                [
                    "run",
                    "--prompt",
                    "Choose A or B",
                    "--run-dir",
                    str(run_dir),
                    "--transport",
                    "api",
                    "--skip-intake",
                    "--yes",
                    "--reasoning",
                    "low",
                    "--max-iterations",
                    "1",
                ]
            )
        self.assertEqual(0, rc)
        self.assertTrue((run_dir / "report.md").is_file())
        self.assertTrue((run_dir / "report.html").is_file())
        self.assertIn("Option A is simpler.", (run_dir / "report.md").read_text(encoding="utf-8"))

    def test_invalid_flag_combinations_and_safe_errors(self) -> None:
        run_dir = self.root / "bad-run"
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cli.main(["--follow-up", "Why?", "--run-dir", str(run_dir)])
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cli.main(["--resume", "--prompt", "New prompt", "--run-dir", str(run_dir)])

        secret = "sk-ant-super-secret-value-999"
        err = io.StringIO()
        with (
            patch("ai_council.cli.build_context_pack", side_effect=RuntimeError(secret)),
            contextlib.redirect_stderr(err),
        ):
            rc = cli.main(["--prompt", "Test", "--prepare-only", "--run-dir", str(run_dir)])
        self.assertNotEqual(0, rc)
        self.assertNotIn(secret, err.getvalue())

    def test_console_helpers_and_non_tty_guard(self) -> None:
        questions = [
            {
                "question": "Pick caching?",
                "why": "Sets latency",
                "recommended": "In-memory",
                "reason": "Smallest option",
                "options": ["In-memory", "Redis"],
            }
        ]
        assessment = {"summary": "Needs caching choice.", "gaps": ["Cache type"], "suggested_context": []}
        with contextlib.redirect_stdout(io.StringIO()):
            assumed = cli.accept_recommendations(questions, assessment)
        self.assertEqual([{"source": "assumed"}], assumed)

        with patch("sys.stdin") as mock_stdin:
            mock_stdin.isatty.return_value = False
            with self.assertRaises(ConfigurationError):
                cli.console_ask(questions, assessment)
            with self.assertRaises(ConfigurationError):
                cli.console_choose_level("medium", "Needs critique.", {"low": 5, "medium": 10})

        with (
            patch("sys.stdin") as mock_stdin,
            patch("builtins.input", side_effect=["2", ""]),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            mock_stdin.isatty.return_value = True
            replies = cli.console_ask(questions, assessment)
            chosen = cli.console_choose_level("medium", "Needs critique.", {"low": 5, "medium": 10})
        self.assertEqual([{"source": "user", "answer": "Redis"}], replies)
        self.assertEqual("medium", chosen)

    def test_show_question_sanitizes_control_and_bidi_chars(self) -> None:
        question = {
            "question": "Pick\u202e cache?\x07",
            "why": "Sets\x00 latency",
            "options": ["Mem\u202c", "Disk"],
            "recommended": "Mem\u202c",
            "reason": "Smallest\x1b option",
        }
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli._show_question(1, question)
        text = out.getvalue()
        self.assertNotIn("\u202e", text)
        self.assertNotIn("\u202c", text)
        self.assertNotIn("\x07", text)
        self.assertNotIn("\x00", text)
        self.assertNotIn("\x1b", text)

    def test_show_pages_updates_index_with_relative_ai_council_home(self) -> None:
        with contextlib.chdir(self.root):
            rel_home = Path(os.path.relpath(self.home, Path.cwd()))
            runs_root = workspace.get_runs_dir("")
            run_dir = runs_root / "run-rel-001"
            run_dir.mkdir(parents=True)
            (run_dir / "state.json").write_text(
                json.dumps({"status": "complete", "configuration": {"prompt": "Relative home"}}),
                encoding="utf-8",
            )
            out = io.StringIO()
            with (
                patch.dict(os.environ, {"AI_COUNCIL_HOME": str(rel_home)}),
                contextlib.redirect_stdout(out),
            ):
                cli.show_pages(run_dir, open_page=False)
            self.assertIn("Decision log:", out.getvalue())
            self.assertTrue((runs_root / "index.html").is_file())
            self.assertTrue((runs_root / "decisions.md").is_file())
