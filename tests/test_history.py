"""Tests for saved run history, filtering, comparison, and safe reruns."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_council.config import ConfigurationError, resolve_configuration
from ai_council.history import compare_runs, list_runs, prepare_rerun
from ai_council.source_pack import SourcePackError, build_context_pack


def _write_saved_run(
    run_dir: Path,
    *,
    run_id: str,
    status: str,
    started_at: str,
    finished_at: str | None,
    prompt: str,
    summary: str,
    models: dict[str, str] | None = None,
    recommendations: list[dict] | None = None,
    disagreements: list[dict] | None = None,
    repo_root: Path | None = None,
    context_files: list[str] | None = None,
    duration_ms: int = 1200,
    total_tokens: int = 300,
) -> Path:
    run_dir.mkdir(parents=True, exist_ok=True)
    ctx = context_files or []
    resolved_models = models or {
        "analyst": "anthropic/claude-sonnet-4-6",
        "critic": "google/gemini-2.5-pro",
        "practical": "anthropic/claude-opus-4-6",
        "coordinator": "openai/gpt-5",
    }
    overrides = [f"{role}={model}" for role, model in resolved_models.items()]
    config = resolve_configuration(
        prompt=prompt,
        model_overrides=overrides,
        context_files=ctx,
        reasoning="medium",
        intake=False,
    )
    if repo_root is not None:
        manifest = build_context_pack(
            repo_root,
            run_dir,
            ctx,
            ("analyst", "critic", "practical"),
        )
    else:
        manifest = build_context_pack(
            run_dir,
            run_dir,
            [],
            ("analyst", "critic", "practical"),
        )
    manifest["council_config"] = config
    (run_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    state = {
        "run_id": run_id,
        "status": status,
        "started_at": started_at,
        "finished_at": finished_at,
        "snapshot_sha256": manifest["snapshot_sha256"],
        "models": resolved_models,
        "configuration": config,
        "reasoning": {"level": "medium", "source": "fixed", "reason": ""},
        "coordinator": {
            "summary": summary,
            "answer": summary,
            "complete": status == "complete",
            "recommendations": recommendations or [],
            "unresolved": [],
        },
        "disagreements": disagreements or [],
        "operations": {
            "brief": {
                "role": "coordinator",
                "status": "done",
                "model": resolved_models["coordinator"],
                "duration_ms": duration_ms,
                "usage": {"input_tokens": total_tokens // 2, "output_tokens": total_tokens - total_tokens // 2},
            }
        },
    }
    (run_dir / "state.json").write_text(json.dumps(state), encoding="utf-8")
    return run_dir


class HistoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="ai-council-history-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.runs_root = self.root / "runs"
        self.runs_root.mkdir()

    def test_list_and_filter_runs_skips_unreadable_and_symlinks(self) -> None:
        _write_saved_run(
            self.runs_root / "run-1",
            run_id="run-1",
            status="complete",
            started_at="2026-12-28T09:00:00+00:00",
            finished_at="2026-12-28T09:01:00+00:00",
            prompt="Review cache invalidation",
            summary="Use bounded TTL.",
        )
        _write_saved_run(
            self.runs_root / "run-2",
            run_id="run-2",
            status="blocked",
            started_at="2026-12-28T10:00:00+00:00",
            finished_at=None,
            prompt="Review SQLite WAL locking",
            summary="",
            models={
                "analyst": "openrouter/anthropic/claude-sonnet-4-6",
                "critic": "google/gemini-2.5-pro",
                "practical": "anthropic/claude-opus-4-6",
                "coordinator": "openai/gpt-5",
            },
        )
        bad_dir = self.runs_root / "run-broken"
        bad_dir.mkdir()
        (bad_dir / "state.json").write_text("{not-json", encoding="utf-8")

        link_dir = self.runs_root / "run-link"
        link_dir.symlink_to(self.runs_root / "run-1")

        listed = list_runs(self.runs_root)
        self.assertEqual(["run-2", "run-1"], [r["run_id"] for r in listed["runs"]])
        self.assertEqual(1, len(listed["unreadable"]))
        self.assertEqual("run-broken", listed["unreadable"][0]["folder"])

        filtered_status = list_runs(self.runs_root, status="complete")
        self.assertEqual(["run-1"], [r["run_id"] for r in filtered_status["runs"]])

        filtered_query = list_runs(self.runs_root, query="SQLite")
        self.assertEqual(["run-2"], [r["run_id"] for r in filtered_query["runs"]])

        filtered_model = list_runs(self.runs_root, model="openrouter/")
        self.assertEqual(["run-2"], [r["run_id"] for r in filtered_model["runs"]])

    def test_compare_runs_surfaces_diffs_and_snapshot_warnings(self) -> None:
        repo_a = self.root / "repo-a"
        (repo_a / "src").mkdir(parents=True)
        (repo_a / "src" / "app.py").write_text("def a():\n    return 1\n", encoding="utf-8")

        repo_b = self.root / "repo-b"
        (repo_b / "src").mkdir(parents=True)
        (repo_b / "src" / "app.py").write_text("def a():\n    return 2\n", encoding="utf-8")

        run_a = _write_saved_run(
            self.runs_root / "run-a",
            run_id="run-a",
            status="complete",
            started_at="2026-12-28T09:00:00+00:00",
            finished_at="2026-12-28T09:01:00+00:00",
            prompt="Review app.py",
            summary="Keep version 1.",
            repo_root=repo_a,
            context_files=["src/app.py"],
            recommendations=[
                {
                    "finding_id": "analyst-1",
                    "title": "Check bounds",
                    "decision": "propose",
                    "evidence": [{"path": "src/app.py", "start_line": 1, "end_line": 2, "quote": "def a():"}],
                }
            ],
            disagreements=[{"topic": "Return value", "chosen": "1", "settle": "Unit test"}],
            duration_ms=1000,
            total_tokens=200,
        )
        run_b = _write_saved_run(
            self.runs_root / "run-b",
            run_id="run-b",
            status="complete",
            started_at="2026-12-28T10:00:00+00:00",
            finished_at="2026-12-28T10:02:00+00:00",
            prompt="Review app.py",
            summary="Switch to version 2.",
            repo_root=repo_b,
            context_files=["src/app.py"],
            models={
                "analyst": "openai/gpt-5",
                "critic": "google/gemini-2.5-pro",
                "practical": "anthropic/claude-opus-4-6",
                "coordinator": "openai/gpt-5",
            },
            recommendations=[
                {
                    "finding_id": "analyst-1",
                    "title": "Check bounds",
                    "decision": "verify_first",
                    "evidence": [{"path": "src/app.py", "start_line": 1, "end_line": 2, "quote": "def a():"}],
                },
                {"finding_id": "critic-1", "title": "Add test", "decision": "propose"},
            ],
            duration_ms=1800,
            total_tokens=500,
        )

        diff = compare_runs(run_a, run_b)
        self.assertTrue(diff["compatibility"]["same_prompt"])
        self.assertFalse(diff["compatibility"]["same_snapshot"])
        self.assertFalse(diff["compatibility"]["same_models"])
        self.assertTrue(diff["compatibility"]["warnings"])
        self.assertIn("analyst", diff["configuration_diff"]["model_diffs"])
        self.assertTrue(diff["consensus"]["summary_changed"])
        self.assertEqual(1, len(diff["consensus"]["recommendations"]["added"]))
        self.assertEqual(1, len(diff["consensus"]["recommendations"]["changed"]))
        self.assertEqual(1, len(diff["disagreements"]["removed"]))
        self.assertEqual(800, diff["performance"]["duration_ms"]["delta"])
        self.assertEqual(300, diff["performance"]["usage"]["total_tokens_delta"])

    def test_prepare_rerun_carries_verified_snapshot_and_applies_preset_or_models(self) -> None:
        home = self.root / "home"
        home.mkdir()
        repo = self.root / "repo"
        (repo / "src").mkdir(parents=True)
        (repo / "src" / "app.py").write_text("def handle():\n    return 42\n", encoding="utf-8")

        src_run = _write_saved_run(
            self.runs_root / "src-run",
            run_id="src-run",
            status="complete",
            started_at="2026-12-28T09:00:00+00:00",
            finished_at="2026-12-28T09:01:00+00:00",
            prompt="Review handler",
            summary="Looks solid.",
            repo_root=repo,
            context_files=["src/app.py"],
        )

        # Mutate the original repo to prove rerun uses the immutable snapshot, not current checkout.
        (repo / "src" / "app.py").write_text("MUTATED", encoding="utf-8")

        with patch.dict(os.environ, {"AI_COUNCIL_HOME": str(home)}):
            rerun = prepare_rerun(
                src_run,
                self.runs_root / "rerun-1",
                preset="security-review",
                model_overrides=["analyst=openai/gpt-5"],
            )

        self.assertEqual(rerun["manifest"]["snapshot_sha256"], json.loads((src_run / "manifest.json").read_text())["snapshot_sha256"])
        self.assertEqual("openai/gpt-5", rerun["configuration"]["models"]["analyst"])
        self.assertIn("def handle():", (self.runs_root / "rerun-1" / "source" / "src" / "app.py").read_text())

        # Corrupting source snapshot triggers fail-closed SourcePackError.
        (src_run / "source" / "src" / "app.py").write_text("TAMPERED", encoding="utf-8")
        with self.assertRaises(SourcePackError):
            prepare_rerun(src_run, self.runs_root / "rerun-bad")

        with self.assertRaises(ConfigurationError):
            prepare_rerun(src_run, src_run)


if __name__ == "__main__":
    unittest.main()
