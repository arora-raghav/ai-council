"""Tests for deterministic JSON and SARIF 2.1.0 report rendering."""

from __future__ import annotations

import json
import math
import tempfile
import unittest
from pathlib import Path

from ai_council.report_json import (
    SARIF_VERSION,
    SCHEMA_VERSION,
    build_json_report,
    build_sarif_report,
    write_json_report,
    write_sarif_report,
)
from ai_council.source_pack import build_context_pack


def _complete_state() -> dict:
    return {
        "run_id": "run-abc123",
        "status": "complete",
        "started_at": "2026-12-28T10:00:00+00:00",
        "finished_at": "2026-12-28T10:02:00+00:00",
        "snapshot_sha256": "deadbeef" * 8,
        "models": {
            "analyst": "anthropic/claude-sonnet-4-6",
            "critic": "google/gemini-2.5-pro",
            "practical": "anthropic/claude-opus-4-6",
            "coordinator": "openai/gpt-5",
        },
        "configuration": {
            "mode": "general",
            "transport": "api",
            "prompt": "Review\r\nsrc/app.py\x00\u202e for safety.",
            "models": {
                "analyst": "anthropic/claude-sonnet-4-6",
                "critic": "google/gemini-2.5-pro",
                "practical": "anthropic/claude-opus-4-6",
                "coordinator": "openai/gpt-5",
            },
            "context_files": ["src/app.py"],
            "reasoning": "medium",
            "intake": {"model": "anthropic/claude-opus-4-6"},
            "advocate": {"model": "openai/gpt-5"},
            "explainer": {"model": "anthropic/claude-sonnet-4-6"},
        },
        "reasoning": {
            "level": "medium",
            "recommended": "medium",
            "reason": "Two rounds suffice.",
            "source": "recommended",
        },
        "intake": {
            "done": True,
            "rounds": [
                {
                    "assessment": {
                        "summary": "Clear scope.",
                        "gaps": ["Latency target"],
                        "suggested_context": ["README.md"],
                    },
                    "answers": [
                        {"question": "Target p99?", "answer": "50ms", "source": "user"},
                    ],
                    "errors": [],
                }
            ],
        },
        "explainer": {
            "plain_answer": "Validate inputs before writing.\rLine two.",
            "example": "Reject empty IDs.",
            "next_step": "Add a unit test.",
            "errors": [],
        },
        "disagreements": [
            {
                "topic": "Cache scope",
                "positions": "Shared vs per-worker",
                "chosen": "Per-worker",
                "settle": "Load test",
            }
        ],
        "advocate": {
            "objections": [
                {
                    "id": "objection-1",
                    "objection": "Cold start latency spikes.",
                    "if_right": "Prewarm cache.",
                }
            ],
            "errors": [],
        },
        "objection_responses": [
            {
                "id": "objection-1",
                "verdict": "accepted",
                "response": "Added prewarm step.",
            }
        ],
        "follow_ups": [
            {
                "question": "Does this apply to batch jobs?",
                "asked_at": "2026-12-28T10:05:00+00:00",
                "answer": "Yes, share the validator.",
                "needs_new_run": False,
            }
        ],
        "coordinator": {
            "summary": "Harden input validation.",
            "answer": "Reject malformed inputs at the boundary.",
            "complete": True,
            "recommendations": [
                {
                    "finding_id": "analyst-1",
                    "title": "Check token format",
                    "severity": "high",
                    "confidence": "high",
                    "category": "security",
                    "decision": "propose",
                    "rationale": "Prevents injection.",
                    "risks": ["May reject legacy tokens"],
                    "validation": ["Run auth tests"],
                    "evidence": [
                        {
                            "path": "src/app.py",
                            "start_line": 1,
                            "end_line": 2,
                            "quote": "def handle(x):",
                        }
                    ],
                }
            ],
            "unresolved": ["Legacy token sunset date"],
        },
        "verification_errors": [],
        "disagreement_errors": [],
        "qualification_notes": [],
        "operations": {
            "brief": {"role": "coordinator", "status": "done", "model": "openai/gpt-5"},
        },
        "iterations": [],
    }


class ReportJsonTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="ai-council-report-json-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_complete_report_is_deterministic_sanitized_and_atomic(self) -> None:
        repo = self.root / "repo"
        (repo / "src").mkdir(parents=True)
        (repo / "src" / "app.py").write_text("def handle(x):\n    return x\n", encoding="utf-8")

        run_dir = self.root / "run"
        manifest = build_context_pack(
            repo,
            run_dir,
            ["src/app.py"],
            ("analyst", "critic", "practical"),
        )
        state = _complete_state()
        state["snapshot_sha256"] = manifest["snapshot_sha256"]

        path_one = write_json_report(run_dir, state, manifest=manifest)
        bytes_one = path_one.read_bytes()
        path_two = write_json_report(run_dir, state, manifest=manifest)
        bytes_two = path_two.read_bytes()

        self.assertEqual(bytes_one, bytes_two)
        self.assertFalse((run_dir / "report.json.tmp").exists())

        parsed = json.loads(bytes_one.decode("utf-8"))
        self.assertEqual(SCHEMA_VERSION, parsed["schema_version"])
        self.assertEqual("complete", parsed["status"])
        self.assertIsNone(parsed["blocked_reason"])
        self.assertEqual("Review\nsrc/app.py for safety.", parsed["task"])
        self.assertEqual("Validate inputs before writing.\nLine two.", parsed["explainer"]["plain_answer"])
        self.assertEqual(1, len(parsed["follow_ups"]))
        self.assertEqual("medium", parsed["reasoning"]["level"])
        self.assertTrue(parsed["verification"]["passed"])
        self.assertTrue(parsed["citations"]["verified_against_snapshot"])
        self.assertEqual(1, parsed["citations"]["summary"]["exact"])
        self.assertEqual("accepted", parsed["findings"][0]["status"])
        self.assertEqual("verified", parsed["findings"][0]["evidence_status"])

    def test_blocked_and_missing_sections_report(self) -> None:
        state = {
            "run_id": "run-blocked",
            "status": "blocked",
            "operations": {
                "iteration-1-critic": {
                    "role": "critic",
                    "status": "unknown",
                    "error_type": "TransportTimeoutError",
                    "error_detail": "Request timed out",
                }
            },
            "verification_errors": ["Citation missing"],
        }
        payload = build_json_report(state)
        self.assertEqual("blocked", payload["status"])
        self.assertIn("iteration-1-critic: Request timed out", payload["blocked_reason"])
        self.assertFalse(payload["verification"]["passed"])
        self.assertEqual(["Citation missing"], payload["verification"]["errors"])
        self.assertEqual([], payload["findings"])
        self.assertIsNone(payload["explainer"])

    def test_rejects_nan_and_non_serializable_values(self) -> None:
        bad_nan = _complete_state()
        bad_nan["coordinator"]["score"] = math.nan
        with self.assertRaises(ValueError):
            build_json_report(bad_nan)

        bad_obj = _complete_state()
        bad_obj["coordinator"]["raw"] = object()
        with self.assertRaises(TypeError):
            build_json_report(bad_obj)

        with self.assertRaises(TypeError):
            build_json_report(["not", "a", "dict"])  # type: ignore[arg-type]

    def test_sarif_export_produces_valid_sarif_2_1_0(self) -> None:
        repo = self.root / "repo"
        (repo / "src").mkdir(parents=True)
        (repo / "src" / "app.py").write_text("def handle(x):\n    return x\n", encoding="utf-8")
        run_dir = self.root / "run-sarif"
        manifest = build_context_pack(
            repo,
            run_dir,
            ["src/app.py"],
            ("analyst", "critic", "practical"),
        )
        state = _complete_state()
        state["snapshot_sha256"] = manifest["snapshot_sha256"]

        sarif_path = write_sarif_report(run_dir, state, manifest=manifest)
        sarif = json.loads(sarif_path.read_text(encoding="utf-8"))
        self.assertEqual(SARIF_VERSION, sarif["version"])
        self.assertEqual(1, len(sarif["runs"]))
        run = sarif["runs"][0]
        self.assertEqual("ai-council", run["tool"]["driver"]["name"])
        self.assertEqual(1, len(run["results"]))
        result = run["results"][0]
        self.assertEqual("error", result["level"])
        self.assertEqual("src/app.py", result["locations"][0]["physicalLocation"]["artifactLocation"]["uri"])
        self.assertEqual(1, result["locations"][0]["physicalLocation"]["region"]["startLine"])

        # Evidence-free finding still produces valid SARIF without physicalLocation.
        no_ev_state = _complete_state()
        no_ev_state["coordinator"]["recommendations"][0]["evidence"] = []
        no_ev_sarif = build_sarif_report(no_ev_state)
        self.assertNotIn("locations", no_ev_sarif["runs"][0]["results"][0])


if __name__ == "__main__":
    unittest.main()
