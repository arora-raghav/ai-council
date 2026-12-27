import json
import tempfile
import unittest
from pathlib import Path

from ai_council.report_json import build_json_report, write_json_report


class TestJsonReport(unittest.TestCase):

    def test_build_json_report(self):
        state = {
            "status": "complete",
            "snapshot_sha256": "abc123",
            "coordinator": {
                "answer": "Option A",
                "summary": "Option A is simpler.",
                "recommendations": [
                    {
                        "finding_id": "F1",
                        "title": "Finding 1",
                        "decision": "accepted",
                        "rationale": "Supported by evidence.",
                        "evidence": [
                            {
                                "path": "src/example.py",
                                "start_line": 10,
                                "end_line": 12,
                                "quote": "Example evidence",
                            }
                        ],
                    }
                ],
            },
            "disagreements": [],
            "advocate": {
                "objections": [],
            },
        }

        report = build_json_report(state)

        self.assertEqual(report["status"], "complete")
        self.assertEqual(report["snapshot_sha256"], "abc123")
        self.assertEqual(
            report["consensus"]["answer"],
            "Option A",
        )

    def test_missing_optional_sections(self):
        report = build_json_report({
            "status": "complete",
            "snapshot_sha256": "abc123",
        })

        self.assertEqual(report["disagreements"], [])
        self.assertEqual(
            report["devils_advocate"]["objections"],
            [],
        )

    def test_write_json_report(self):
        state = {
            "status": "complete",
            "snapshot_sha256": "abc123",
        }

        with tempfile.TemporaryDirectory() as directory:
            path = write_json_report(Path(directory), state)

            self.assertTrue(path.exists())

            with path.open(encoding="utf-8") as file:
                report = json.load(file)

            self.assertEqual(report["status"], "complete")


    def test_consensus_fields(self):
        report = build_json_report({
            "status": "complete",
            "coordinator": {
                "complete": True,
                "verification_status": "reasoned_only",
                "answer": "Option A",
            },
        })

        self.assertTrue(report["accepted"])
        self.assertTrue(report["consensus"]["complete"])
        self.assertEqual(
            report["consensus"]["verification_status"],
            "reasoned_only",
        )

    def test_sanitizes_evidence(self):
        report = build_json_report({
            "coordinator": {
                "recommendations": [{
                    "evidence": [{
                        "path": "src/example.py",
                        "start_line": 1,
                        "end_line": 2,
                        "quote": "Safe\u202e text",
                    }],
                }],
            },
        })

        evidence = report["consensus"]["recommendations"][0]["evidence"]

        self.assertEqual(evidence[0]["quote"], "Safe text")

    def test_deterministic_output(self):
        state = {
            "status": "complete",
            "snapshot_sha256": "abc123",
            "coordinator": {
                "answer": "Option A",
            },
        }

        first = json.dumps(build_json_report(state), sort_keys=True)
        second = json.dumps(build_json_report(state), sort_keys=True)

        self.assertEqual(first, second)


if __name__ == "__main__":
    unittest.main()