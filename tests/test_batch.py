"""Tests for batch and scheduled local council reviews."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import tempfile
import unittest
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from ai_council.batch import (
    BATCH_FORMAT,
    _rel_report_path,
    disable_schedule,
    enable_schedule,
    get_schedules_dir,
    is_schedule_due,
    list_batch_specs,
    load_batch_spec,
    record_schedule_run,
    run_batch,
    save_batch_spec,
    validate_batch_spec,
)
from ai_council.config import ConfigurationError
from ai_council.transports.base import (
    TransportError,
    TransportRequest,
    TransportResponse,
    TransportTimeoutError,
)


class FakeTransport:
    """Fake async LLMTransport mirroring orchestrator/CLI test harnesses."""

    def __init__(self, handler) -> None:
        self.handler = handler
        self.requests: list[TransportRequest] = []

    async def invoke(self, request: TransportRequest) -> TransportResponse:
        self.requests.append(request)
        return await self.handler(request)


def _ground_evidence(cwd: Path | None) -> list[dict]:
    """Read the first non-empty line of the first context file in ``cwd`` for valid citation."""
    if cwd is None:
        return []
    manifest_path = cwd / "manifest.json"
    if not manifest_path.is_file():
        return []
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    files = manifest.get("files") or {}
    if not files:
        return []
    rel = min(files)
    raw_lines = (cwd / "source" / rel).read_text(encoding="utf-8-sig").splitlines()
    for idx, line in enumerate(raw_lines, 1):
        if line.strip():
            return [{"path": rel, "start_line": idx, "end_line": idx, "quote": line}]
    return []


def _standard_transport_factory(
    *,
    fail_on_prompt_substring: str | None = None,
    fail_exc_factory=None,
    override_decision: str = "propose",
    override_chosen: str = "Option A",
):
    """Build a transport factory producing valid council responses per request."""
    transports: list[FakeTransport] = []

    async def handle(request: TransportRequest) -> TransportResponse:
        assert request.request_id is not None
        run_id, name = request.request_id.rsplit(":", 1)
        if name == "brief":
            role = "coordinator"
        elif "-" in name and name.rsplit("-", 1)[1] in ("analyst", "critic", "practical", "coordinator"):
            role = name.rsplit("-", 1)[1]
        else:
            role = name
        thread_id = "T-" + str(uuid.uuid5(uuid.NAMESPACE_DNS, f"{run_id}:{role}"))
        if request.on_thread is not None:
            request.on_thread(thread_id)

        if fail_on_prompt_substring and fail_on_prompt_substring in request.prompt:
            if fail_exc_factory is not None:
                raise fail_exc_factory()
            raise TransportTimeoutError("Synthetic transport timeout")

        evidence = _ground_evidence(request.cwd)
        base = {
            "verification_status": "reasoned_only",
            "summary": "Balanced engineering recommendation.",
        }
        if name == "brief":
            reply: dict = {"ready": True}
        elif role == "coordinator":
            reply = dict(
                base,
                complete=True,
                answer="Adopt the structured review plan.",
                unresolved=[],
                next_questions=[],
                disagreements=[
                    {
                        "topic": "Rollout pace",
                        "positions": "Gradual vs immediate cutover",
                        "chosen": override_chosen,
                        "settle": "Canary metrics after 24h",
                    }
                ],
                recommendations=[
                    {
                        "finding_id": f"{other}-1",
                        "title": f"Recommendation from {other}",
                        "decision": override_decision if other == "analyst" else "propose",
                        "rationale": "Grounded in target review.",
                        "risks": ["Monitor regression rate"],
                        "validation": ["Run integration suite"],
                        "evidence": evidence,
                    }
                    for other in ("analyst", "critic", "practical")
                ],
            )
        else:
            await asyncio.sleep(0)
            other = next(item for item in ("analyst", "critic", "practical") if item != role)
            reply = dict(
                base,
                findings=[
                    {
                        "id": f"{role}-1",
                        "title": f"Finding from {role}",
                        "analysis": "Detailed analysis.",
                        "proposal": "Apply focused improvement.",
                        "rationale": "Reduces operational risk.",
                        "risks": ["Edge case coverage"],
                        "validation": ["Verify test assertions"],
                        "evidence": evidence,
                    }
                ],
                peer_responses=(
                    [
                        {
                            "finding_id": f"{other}-1",
                            "verdict": "accept",
                            "reason": "Consistent with findings",
                        }
                    ]
                    if "iteration-2-" in name
                    else []
                ),
            )
        return TransportResponse(
            thread_id=thread_id,
            model=request.model,
            text=json.dumps(reply),
            usage={"input_tokens": 10, "output_tokens": 20},
        )

    def factory(_configuration: dict, origin: str = "") -> FakeTransport:
        transport = FakeTransport(handle)
        transports.append(transport)
        return transport

    return factory, transports


class BatchSpecAndScheduleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="ai-council-batch-spec-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.enterContext(patch.dict(os.environ, {"AI_COUNCIL_HOME": str(self.home)}))

    def test_validate_batch_spec_rejects_invalid_ids_duplicates_and_secrets(self) -> None:
        with self.assertRaises(ConfigurationError):
            validate_batch_spec({"targets": []})

        with self.assertRaises(ConfigurationError):
            validate_batch_spec({"targets": [{"id": "Bad_ID", "prompt": "Review"}]})

        with self.assertRaises(ConfigurationError):
            validate_batch_spec(
                {
                    "targets": [
                        {"id": "dup", "prompt": "One"},
                        {"id": "dup", "prompt": "Two"},
                    ]
                }
            )

        with self.assertRaises(ConfigurationError):
            validate_batch_spec(
                {
                    "targets": [
                        {
                            "id": "secret-ctx",
                            "prompt": "Review",
                            "repo": str(self.root),
                            "context_files": [".env"],
                        }
                    ]
                }
            )

        with self.assertRaises(ConfigurationError):
            validate_batch_spec(
                {
                    "targets": [
                        {
                            "id": "traversal-repo",
                            "prompt": "Review",
                            "repo": str(self.root / ".." / "escape"),
                        }
                    ]
                }
            )

        with self.assertRaises(ConfigurationError):
            validate_batch_spec(
                {
                    "targets": [
                        {
                            "id": "bad-git-ref",
                            "prompt": "Review",
                            "repo": str(self.root),
                            "git_base": "--upload-pack=evil",
                        }
                    ]
                }
            )

        with self.assertRaises(ConfigurationError):
            validate_batch_spec(
                {
                    "targets": [
                        {
                            "id": "head-no-base",
                            "prompt": "Review",
                            "repo": str(self.root),
                            "git_head": "HEAD",
                        }
                    ]
                }
            )

    def test_validate_batch_spec_supports_config_file_and_prompt_file(self) -> None:
        cfg_file = self.root / "council.json"
        cfg_file.write_text(
            json.dumps(
                {
                    "models": {
                        "analyst": "openai/gpt-5",
                        "critic": "google/gemini-2.5-pro",
                        "practical": "anthropic/claude-sonnet-4-6",
                        "coordinator": "anthropic/claude-opus-4-6",
                    },
                    "reasoning": "low",
                }
            ),
            encoding="utf-8",
        )
        prompt_file = self.root / "prompt.txt"
        prompt_file.write_text("Review architecture boundaries.", encoding="utf-8")

        spec = validate_batch_spec(
            {
                "name": "Nightly checks",
                "targets": [
                    {
                        "id": "arch-review",
                        "config": str(cfg_file),
                        "prompt_file": str(prompt_file),
                        "max_iterations": 1,
                    }
                ],
            }
        )
        self.assertEqual("Nightly checks", spec["name"])
        target = spec["targets"][0]
        self.assertEqual("Review architecture boundaries.", target["configuration"]["prompt"])
        self.assertEqual("openai/gpt-5", target["configuration"]["models"]["analyst"])
        self.assertEqual("low", target["configuration"]["reasoning"])
        self.assertFalse(spec["schedule"]["enabled"])

    def test_schedule_enable_disable_persistence_and_due_check(self) -> None:
        schedules_dir = get_schedules_dir()
        self.assertEqual(self.home / "schedules", schedules_dir)
        spec_path = schedules_dir / "nightly.json"

        raw_spec = {
            "name": "Nightly repo sweep",
            "targets": [{"id": "svc-a", "prompt": "Review service A", "reasoning": "low"}],
        }
        saved = save_batch_spec(raw_spec, spec_path)
        self.assertTrue(saved.is_file())

        loaded = load_batch_spec(saved)
        self.assertFalse(loaded["schedule"]["enabled"])
        self.assertFalse(is_schedule_due(loaded))

        enabled = enable_schedule(saved, interval_minutes=60, cron_hint="0 * * * *")
        self.assertTrue(enabled["schedule"]["enabled"])
        self.assertEqual(60, enabled["schedule"]["interval_minutes"])
        self.assertEqual("0 * * * *", enabled["schedule"]["cron_hint"])
        self.assertTrue(is_schedule_due(load_batch_spec(saved)))

        now = datetime(2026, 12, 28, 12, 0, 0, tzinfo=UTC)
        record_schedule_run(saved, ran_at=(now - timedelta(minutes=30)).isoformat(timespec="seconds"))
        self.assertFalse(is_schedule_due(load_batch_spec(saved), now=now))
        self.assertTrue(is_schedule_due(load_batch_spec(saved), now=now + timedelta(minutes=31)))

        disabled = disable_schedule(saved)
        self.assertFalse(disabled["schedule"]["enabled"])
        self.assertEqual(60, disabled["schedule"]["interval_minutes"])
        self.assertFalse(is_schedule_due(load_batch_spec(saved), now=now + timedelta(hours=5)))

        # Symlinked files and non-JSON files in schedules dir are ignored by list_batch_specs.
        (schedules_dir / "notes.txt").write_text("ignore me", encoding="utf-8")
        link_path = schedules_dir / "linked.json"
        link_path.symlink_to(saved)
        listed = list_batch_specs()
        self.assertEqual([saved.resolve()], [p.resolve() for p in listed])


class BatchExecutionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="ai-council-batch-run-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.runs_root = self.root / "batch-runs"

    async def test_multi_target_batch_produces_independent_ledgers_and_summary(self) -> None:
        repo_a = self.root / "repo-a"
        (repo_a / "src").mkdir(parents=True)
        (repo_a / "src" / "app.py").write_text("def run():\n    return 1\n", encoding="utf-8")

        spec = {
            "name": "Core batch",
            "targets": [
                {
                    "id": "target-a",
                    "prompt": "Review target A app.py",
                    "repo": str(repo_a),
                    "context_files": ["src/app.py"],
                    "reasoning": "low",
                    "max_iterations": 1,
                },
                {
                    "id": "target-b",
                    "prompt": "Review target B design",
                    "reasoning": "low",
                    "max_iterations": 1,
                },
                {
                    "id": "target-disabled",
                    "enabled": False,
                    "prompt": "Should not execute",
                    "reasoning": "low",
                },
            ],
        }
        factory, transports = _standard_transport_factory()
        summary = await run_batch(spec, runs_root=self.runs_root, transport_factory=factory)

        self.assertEqual(BATCH_FORMAT, summary["batch_format"])
        self.assertEqual(3, summary["counts"]["total"])
        self.assertEqual(2, summary["counts"]["complete"])
        self.assertEqual(1, summary["counts"]["disabled"])
        self.assertEqual(0, summary["counts"]["failed"])
        self.assertEqual(2, len(transports))

        by_id = {item["id"]: item for item in summary["targets"]}
        self.assertEqual("complete", by_id["target-a"]["status"])
        self.assertEqual("complete", by_id["target-b"]["status"])
        self.assertEqual("disabled", by_id["target-disabled"]["status"])
        self.assertNotEqual(by_id["target-a"]["run_dir"], by_id["target-b"]["run_dir"])

        for tid in ("target-a", "target-b"):
            run_dir = Path(by_id[tid]["run_dir"])
            self.assertTrue((run_dir / "state.json").is_file())
            self.assertTrue((run_dir / "manifest.json").is_file())
            self.assertTrue((run_dir / "report.md").is_file())
            self.assertFalse((run_dir / "run.lock").exists())

        summary_json = self.runs_root / "batch-summary.json"
        summary_md = self.runs_root / "batch-summary.md"
        self.assertTrue(summary_json.is_file())
        self.assertTrue(summary_md.is_file())
        loaded_json = json.loads(summary_json.read_text(encoding="utf-8"))
        self.assertEqual(summary["batch_id"], loaded_json["batch_id"])
        md_text = summary_md.read_text(encoding="utf-8")
        self.assertIn("target-a", md_text)
        self.assertIn("target-b", md_text)
        self.assertIn(by_id["target-a"]["report_md_rel"], md_text)
        self.assertIn(by_id["target-b"]["report_md_rel"], md_text)

    async def test_failing_target_does_not_block_sibling_targets(self) -> None:
        missing_repo = self.root / "does-not-exist"
        spec = {
            "targets": [
                {
                    "id": "bad-repo",
                    "prompt": "Review missing repo",
                    "repo": str(missing_repo),
                    "reasoning": "low",
                },
                {
                    "id": "transport-err",
                    "prompt": "TRIGGER_FAIL please",
                    "reasoning": "low",
                },
                {
                    "id": "healthy-sibling",
                    "prompt": "Review healthy service",
                    "reasoning": "low",
                },
            ]
        }

        def make_transport_error() -> TransportError:
            return TransportError("Synthetic upstream failure")

        factory, _ = _standard_transport_factory(
            fail_on_prompt_substring="TRIGGER_FAIL",
            fail_exc_factory=make_transport_error,
        )
        summary = await run_batch(spec, runs_root=self.runs_root, transport_factory=factory)

        self.assertEqual(3, summary["counts"]["total"])
        self.assertEqual(2, summary["counts"]["failed"])
        self.assertEqual(1, summary["counts"]["complete"])

        by_id = {item["id"]: item for item in summary["targets"]}
        self.assertEqual("failed", by_id["bad-repo"]["status"])
        self.assertEqual("SourcePackError", by_id["bad-repo"]["error_type"])
        self.assertEqual("failed", by_id["transport-err"]["status"])
        self.assertEqual("complete", by_id["healthy-sibling"]["status"])
        self.assertTrue(Path(by_id["healthy-sibling"]["report_md"]).is_file())

    async def test_retry_failed_refuses_unknown_and_started_operations(self) -> None:
        spec = {
            "targets": [
                {
                    "id": "timeout-target",
                    "prompt": "TRIGGER_TIMEOUT review",
                    "reasoning": "low",
                },
                {
                    "id": "ok-target",
                    "prompt": "Healthy target",
                    "reasoning": "low",
                },
            ]
        }
        factory1, _ = _standard_transport_factory(
            fail_on_prompt_substring="TRIGGER_TIMEOUT",
            fail_exc_factory=lambda: TransportTimeoutError("Synthetic timeout"),
        )
        first = await run_batch(spec, runs_root=self.runs_root, transport_factory=factory1)
        by_id1 = {item["id"]: item for item in first["targets"]}
        self.assertEqual("failed", by_id1["timeout-target"]["status"])
        self.assertEqual("complete", by_id1["ok-target"]["status"])

        timeout_state = json.loads(
            (Path(by_id1["timeout-target"]["run_dir"]) / "state.json").read_text(encoding="utf-8")
        )
        self.assertEqual("unknown", timeout_state["operations"]["iteration-1-analyst"]["status"])

        # Add a third target whose prior state simulates a crashed `started` operation.
        started_run_dir = self.runs_root / "started-target-existing"
        started_run_dir.mkdir(parents=True)
        (started_run_dir / "state.json").write_text(
            json.dumps(
                {
                    "run_id": "run-started",
                    "status": "blocked",
                    "operations": {"brief": {"role": "coordinator", "status": "started"}},
                }
            ),
            encoding="utf-8",
        )
        # Seed prior batch-summary.json with started-target pointing to started_run_dir.
        summary_file = self.runs_root / "batch-summary.json"
        prior_summary = json.loads(summary_file.read_text(encoding="utf-8"))
        prior_summary["targets"].append(
            {
                "id": "started-target",
                "enabled": True,
                "status": "failed",
                "run_dir": str(started_run_dir),
            }
        )
        summary_file.write_text(json.dumps(prior_summary), encoding="utf-8")

        retry_spec = {
            "targets": [
                {"id": "timeout-target", "prompt": "TRIGGER_TIMEOUT review", "reasoning": "low"},
                {"id": "ok-target", "prompt": "Healthy target", "reasoning": "low"},
                {"id": "started-target", "prompt": "Crashed target", "reasoning": "low"},
            ]
        }
        factory2, transports2 = _standard_transport_factory()
        retried = await run_batch(
            retry_spec,
            runs_root=self.runs_root,
            transport_factory=factory2,
            retry_failed=True,
        )
        by_id2 = {item["id"]: item for item in retried["targets"]}

        # Neither unknown nor started targets may be silently retried, and ok-target is reused.
        self.assertEqual("skipped_uncertain", by_id2["timeout-target"]["status"])
        self.assertIn("iteration-1-analyst", by_id2["timeout-target"]["uncertain_operations"])
        self.assertEqual("skipped_uncertain", by_id2["started-target"]["status"])
        self.assertEqual(["brief"], by_id2["started-target"]["uncertain_operations"])
        self.assertEqual("complete", by_id2["ok-target"]["status"])
        self.assertTrue(by_id2["ok-target"]["reused"])
        self.assertEqual(0, len(transports2))

        md_text = (self.runs_root / "batch-summary.md").read_text(encoding="utf-8")
        self.assertIn("skipped_uncertain", md_text)
        self.assertIn("Uncertain operations (not retried):", md_text)

    def _init_git_repo_with_diff(self) -> tuple[Path, str]:
        repo = self.root / "git-repo"
        repo.mkdir()
        subprocess.run(["git", "init", str(repo)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(
            ["git", "-C", str(repo), "config", "user.email", "test@example.com"],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(repo), "config", "user.name", "Test User"],
            check=True,
        )
        src_file = repo / "service.py"
        src_file.write_text("def handle():\n    return 'v1'\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "service.py"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "initial"], check=True, stdout=subprocess.DEVNULL)
        base_sha = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

        src_file.write_text("def handle():\n    return 'v2'\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "service.py"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "update"], check=True, stdout=subprocess.DEVNULL)
        return repo, base_sha

    async def test_git_diff_target_and_previous_run_comparison_and_report_json_link(self) -> None:
        repo, base_sha = self._init_git_repo_with_diff()

        spec1 = {
            "targets": [
                {
                    "id": "diff-review",
                    "prompt": "Review recent commit",
                    "repo": str(repo),
                    "git_base": base_sha,
                    "git_head": "HEAD",
                    "reasoning": "low",
                }
            ]
        }
        factory1, _ = _standard_transport_factory(override_decision="verify_first", override_chosen="Option A")
        summary1 = await run_batch(spec1, runs_root=self.runs_root, transport_factory=factory1)
        run_dir1 = Path(summary1["targets"][0]["run_dir"])
        manifest1 = json.loads((run_dir1 / "manifest.json").read_text(encoding="utf-8"))
        self.assertIn("service.py", manifest1["files"])
        self.assertIn("Git diff target", manifest1["council_config"]["prompt"])
        # Simulate optional report.json existing in run_dir for linking verification.
        (run_dir1 / "report.json").write_text(json.dumps({"schema": "ai-council-report-v1"}), encoding="utf-8")

        spec2 = {
            "targets": [
                {
                    "id": "diff-review",
                    "prompt": "Review recent commit",
                    "repo": str(repo),
                    "git_base": base_sha,
                    "git_head": "HEAD",
                    "reasoning": "low",
                    "previous_run_dir": str(run_dir1),
                }
            ]
        }
        factory2, _ = _standard_transport_factory(override_decision="propose", override_chosen="Option B")
        summary2 = await run_batch(spec2, runs_root=self.runs_root, transport_factory=factory2)

        target2 = summary2["targets"][0]
        comp = target2["comparison"]
        self.assertIsNotNone(comp)
        self.assertTrue(comp["comparable"])
        self.assertEqual(1, len(comp["changed_decisions"]))
        self.assertEqual("verify_first", comp["changed_decisions"][0]["previous_decision"])
        self.assertEqual("propose", comp["changed_decisions"][0]["current_decision"])
        self.assertEqual(1, len(comp["changed_disagreements"]))
        self.assertEqual("Option B", comp["changed_disagreements"][0]["current_chosen"])

        md_text = (self.runs_root / "batch-summary.md").read_text(encoding="utf-8")
        self.assertIn("Comparison vs previous", md_text)
        self.assertIn("1 decision changes", md_text)

        # Also verify report_json link is surfaced when report.json exists in current run_dir.
        (Path(target2["run_dir"]) / "report.json").write_text("{}", encoding="utf-8")
        summary3 = await run_batch(
            {
                "targets": [
                    {
                        "id": "diff-review",
                        "prompt": "Review recent commit",
                        "repo": str(repo),
                        "git_base": base_sha,
                        "git_head": "HEAD",
                        "reasoning": "low",
                    }
                ]
            },
            runs_root=self.runs_root,
            transport_factory=factory2,
            retry_failed=True,
        )
        # Reused run_dir from summary2 now has report.json linked.
        self.assertTrue(summary3["targets"][0]["report_json_rel"].endswith("report.json"))
        self.assertIn("Report (JSON):", (self.runs_root / "batch-summary.md").read_text(encoding="utf-8"))

    def test_rel_report_path_normalizes_windows_separators(self) -> None:
        with (
            patch("ai_council.batch.os.path.relpath", return_value="target-a\\report.md"),
            patch("ai_council.batch.os.sep", "\\"),
        ):
            self.assertEqual(
                "target-a/report.md",
                _rel_report_path(self.runs_root, self.runs_root / "target-a" / "report.md"),
            )


if __name__ == "__main__":
    unittest.main()
