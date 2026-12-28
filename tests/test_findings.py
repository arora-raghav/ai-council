"""Tests for structured investigation findings extraction, filtering, and sorting."""

from __future__ import annotations

import unittest

from ai_council.findings import (
    extract_structured_findings,
    filter_findings,
    sort_findings,
)


class StructuredFindingsTests(unittest.TestCase):
    def test_extracts_complete_unresolved_and_evidence_free_findings(self) -> None:
        state = {
            "status": "complete",
            "verification_errors": [],
            "coordinator": {
                "unresolved": ["practical-1 needs load test"],
                "recommendations": [
                    {
                        "finding_id": "analyst-1",
                        "title": "Fix auth boundary\r\n",
                        "severity": "HIGH",
                        "confidence": "high",
                        "category": "security",
                        "decision": "propose",
                        "rationale": "Missing check\x00.",
                        "recommended_action": "Add verify_token()",
                        "risks": ["Latency"],
                        "validation": ["Run auth tests"],
                        "evidence": [
                            {
                                "path": "src/auth.py",
                                "start_line": 10,
                                "end_line": 12,
                                "quote": "return True",
                            }
                        ],
                    },
                    {
                        "finding_id": "critic-1",
                        "title": "Unverified claim",
                        "severity": "medium",
                        "confidence": "low",
                        "decision": "propose",
                        "rationale": "Line moved.",
                        "evidence": [
                            {
                                "path": "src/auth.py",
                                "start_line": 99,
                                "end_line": 100,
                                "quote": "missing",
                            }
                        ],
                    },
                    {
                        "finding_id": "practical-1",
                        "title": "Bench throughput",
                        "decision": "propose",
                        "rationale": "No code citation needed.",
                        "evidence": [],
                    },
                    {
                        "finding_id": "analyst-2",
                        "title": "Reject rewrite",
                        "severity": "low",
                        "decision": "reject",
                        "rationale": "Too risky.",
                        "evidence": [],
                    },
                ],
            },
        }
        citations = {
            "recommendations": [
                [{"status": "exact", "valid": True}],
                [{"status": "missing", "valid": False}],
                [],
                [],
            ]
        }

        findings = extract_structured_findings(state, citation_results=citations)
        self.assertEqual(4, len(findings))

        f0, f1, f2, f3 = findings
        self.assertEqual("accepted", f0["status"])
        self.assertEqual("verified", f0["evidence_status"])
        self.assertEqual("Fix auth boundary", f0["title"])
        self.assertEqual("Missing check.", f0["rationale"])

        self.assertEqual("needs_confirmation", f1["status"])
        self.assertEqual("unverified", f1["evidence_status"])

        self.assertEqual("unresolved", f2["status"])
        self.assertEqual("none", f2["evidence_status"])
        self.assertEqual("unspecified", f2["severity"])

        self.assertEqual("rejected", f3["status"])

    def test_filter_and_sort_findings(self) -> None:
        state = {
            "status": "complete",
            "coordinator": {
                "recommendations": [
                    {
                        "finding_id": "practical-1",
                        "title": "Low item",
                        "severity": "low",
                        "confidence": "medium",
                        "category": "ops",
                        "decision": "verify_first",
                        "evidence": [],
                    },
                    {
                        "finding_id": "analyst-1",
                        "title": "Critical item",
                        "severity": "critical",
                        "confidence": "high",
                        "category": "security",
                        "decision": "propose",
                        "evidence": [],
                    },
                ]
            },
        }
        findings = extract_structured_findings(state)
        sorted_sev = sort_findings(findings, by="severity")
        self.assertEqual(["analyst-1", "practical-1"], [f["finding_id"] for f in sorted_sev])

        filtered = filter_findings(findings, severity="critical", status="accepted")
        self.assertEqual(["analyst-1"], [f["finding_id"] for f in filtered])

        with self.assertRaises(ValueError):
            sort_findings(findings, by="unknown")

    def test_specialist_findings_extraction_and_incomplete_run(self) -> None:
        state = {
            "status": "iteration_limit",
            "coordinator": {"recommendations": []},
            "iterations": [
                {
                    "iteration": 1,
                    "analyses": {
                        "analyst": {
                            "findings": [
                                {
                                    "id": "analyst-1",
                                    "title": "Spec finding",
                                    "analysis": "Detailed analysis.",
                                    "proposal": "Take action.",
                                    "decision": "propose",
                                    "evidence": [],
                                }
                            ]
                        }
                    },
                }
            ],
        }
        findings = extract_structured_findings(state, include_specialist_findings=True)
        self.assertEqual(1, len(findings))
        self.assertEqual("unresolved", findings[0]["status"])
        self.assertEqual("analyst", findings[0]["role"])
        self.assertEqual("Take action.", findings[0]["recommended_action"])


if __name__ == "__main__":
    unittest.main()
