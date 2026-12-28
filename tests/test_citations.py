"""Tests for independent citation verification against immutable snapshot files."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path

from ai_council.citations import (
    CITATION_STATUSES,
    STATUS_APPROXIMATE,
    STATUS_EXACT,
    STATUS_INVALID,
    STATUS_MISSING,
    STATUS_STALE,
    verify_citation,
    verify_state_citations,
)
from ai_council.source_pack import MAX_EVIDENCE_LINES, build_context_pack


class CitationVerificationTests(unittest.TestCase):
    """Independent citation checks using real source_pack snapshots."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="citations-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.run_dir = self.root / "run"
        self.roles = ("analyst", "critic", "practical")

    def _write_repo_file(self, relative: str, content: bytes) -> None:
        target = self.repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)

    def _build_snapshot(self, files: dict[str, bytes]) -> dict:
        for relative, content in files.items():
            self._write_repo_file(relative, content)
        return build_context_pack(self.repo, self.run_dir, list(files), self.roles)

    def _symlink(self, link: Path, target: Path, *, target_is_directory: bool = False) -> None:
        try:
            link.symlink_to(target, target_is_directory=target_is_directory)
        except OSError as exc:
            if os.name == "nt":
                self.skipTest(f"OS symlink creation unavailable on this Windows host: {exc}")
            raise

    def test_exact_match_single_and_multiline(self) -> None:
        manifest = self._build_snapshot(
            {
                "src/app.py": b"def alpha():\n    return 1\n\ndef beta():\n    return 2\n",
            }
        )
        single = verify_citation(
            manifest,
            self.run_dir,
            {"path": "src/app.py", "start_line": 2, "end_line": 2, "quote": "return 1"},
        )
        self.assertEqual(single["status"], STATUS_EXACT)
        self.assertTrue(single["valid"])
        self.assertEqual(single["path"], "src/app.py")
        self.assertEqual(single["start_line"], 2)
        self.assertEqual(single["end_line"], 2)
        self.assertIsNone(single["matched_lines"])

        multi = verify_citation(
            manifest,
            self.run_dir,
            {
                "path": "src/app.py",
                "start_line": 4,
                "end_line": 5,
                "quote": "def beta():\n    return 2",
            },
        )
        self.assertEqual(multi["status"], STATUS_EXACT)
        self.assertTrue(multi["valid"])
        self.assertIsNone(multi["matched_lines"])

        # CRLF and UTF-8 BOM source files are normalized cleanly for exact single/multi-line matches.
        crlf_run = self.root / "run_crlf"
        self._write_repo_file("src/crlf.py", b"\xef\xbb\xbfline one\r\nline two\r\nline three\r\n")
        crlf_manifest = build_context_pack(self.repo, crlf_run, ["src/crlf.py"], self.roles)
        crlf_single = verify_citation(
            crlf_manifest,
            crlf_run,
            {"path": "src/crlf.py", "start_line": 1, "end_line": 1, "quote": "line one"},
        )
        self.assertEqual(crlf_single["status"], STATUS_EXACT)
        self.assertTrue(crlf_single["valid"])
        crlf_multi = verify_citation(
            crlf_manifest,
            crlf_run,
            {
                "path": "src/crlf.py",
                "start_line": 1,
                "end_line": 3,
                "quote": "line one\nline two\nline three",
            },
        )
        self.assertEqual(crlf_multi["status"], STATUS_EXACT)
        self.assertTrue(crlf_multi["valid"])

        # Modifying the original repo file after snapshot capture must NOT affect verification.
        self._write_repo_file("src/app.py", b"mutated outside snapshot\n")
        still_exact = verify_citation(
            manifest,
            self.run_dir,
            {"path": "src/app.py", "start_line": 1, "end_line": 1, "quote": "def alpha():"},
        )
        self.assertEqual(still_exact["status"], STATUS_EXACT)
        self.assertTrue(still_exact["valid"])

    def test_approximate_match_whitespace_and_moved_lines(self) -> None:
        manifest = self._build_snapshot(
            {
                "docs/spec.md": (
                    b"# Title\n"
                    b"    indented   words   here\n"
                    b"middle line\n"
                    b"target line four\n"
                    b"target line five\n"
                ),
            }
        )

        # Whitespace-normalized match within cited lines.
        ws_result = verify_citation(
            manifest,
            self.run_dir,
            {
                "path": "docs/spec.md",
                "start_line": 2,
                "end_line": 2,
                "quote": "indented words here",
            },
        )
        self.assertEqual(ws_result["status"], STATUS_APPROXIMATE)
        self.assertFalse(ws_result["valid"])
        self.assertIsNone(ws_result["matched_lines"])
        self.assertIn("whitespace", ws_result["reason"].lower())

        # Exact quote found elsewhere in the same snapshot file (moved line numbers).
        moved_single = verify_citation(
            manifest,
            self.run_dir,
            {
                "path": "docs/spec.md",
                "start_line": 1,
                "end_line": 2,
                "quote": "target line four",
            },
        )
        self.assertEqual(moved_single["status"], STATUS_APPROXIMATE)
        self.assertFalse(moved_single["valid"])
        self.assertEqual(moved_single["matched_lines"], [4, 4])

        moved_multi = verify_citation(
            manifest,
            self.run_dir,
            {
                "path": "docs/spec.md",
                "start_line": 1,
                "end_line": 2,
                "quote": "target line four\ntarget line five",
            },
        )
        self.assertEqual(moved_multi["status"], STATUS_APPROXIMATE)
        self.assertFalse(moved_multi["valid"])
        self.assertEqual(moved_multi["matched_lines"], [4, 5])

    def test_quote_mismatch_line_range_oob_and_missing_file_return_missing(self) -> None:
        manifest = self._build_snapshot(
            {
                "src/mod.py": b"line1\nline2\nline3\n",
            }
        )

        # Quote not anywhere in file.
        not_found = verify_citation(
            manifest,
            self.run_dir,
            {"path": "src/mod.py", "start_line": 1, "end_line": 2, "quote": "nonexistent text"},
        )
        self.assertEqual(not_found["status"], STATUS_MISSING)
        self.assertFalse(not_found["valid"])
        self.assertIn("not found", not_found["reason"].lower())

        # Line range out of bounds (start < 1 or end > line_count).
        for start, end in ((0, 1), (1, 4), (4, 5)):
            oob = verify_citation(
                manifest,
                self.run_dir,
                {"path": "src/mod.py", "start_line": start, "end_line": end, "quote": "line1"},
            )
            self.assertEqual(oob["status"], STATUS_MISSING)
            self.assertFalse(oob["valid"])
            self.assertIn("line range", oob["reason"].lower())

        # Plausible relative path not in manifest.
        unlisted = verify_citation(
            manifest,
            self.run_dir,
            {"path": "src/other.py", "start_line": 1, "end_line": 1, "quote": "line1"},
        )
        self.assertEqual(unlisted["status"], STATUS_MISSING)
        self.assertFalse(unlisted["valid"])
        self.assertIn("manifest", unlisted["reason"].lower())

        # Snapshot source file deleted from run_dir/source/.
        (self.run_dir / "source" / "src" / "mod.py").unlink()
        deleted = verify_citation(
            manifest,
            self.run_dir,
            {"path": "src/mod.py", "start_line": 1, "end_line": 1, "quote": "line1"},
        )
        self.assertEqual(deleted["status"], STATUS_MISSING)
        self.assertFalse(deleted["valid"])
        self.assertIn("missing", deleted["reason"].lower())

    def test_stale_snapshot_modified_file_or_manifest_mismatch(self) -> None:
        manifest = self._build_snapshot(
            {
                "src/mod.py": b"line1\nline2\n",
            }
        )
        snapshot_file = self.run_dir / "source" / "src" / "mod.py"

        # Same line count, modified content -> sha256 mismatch -> stale.
        snapshot_file.write_bytes(b"line1\nchanged2\n")
        modified = verify_citation(
            manifest,
            self.run_dir,
            {"path": "src/mod.py", "start_line": 1, "end_line": 1, "quote": "line1"},
        )
        self.assertEqual(modified["status"], STATUS_STALE)
        self.assertFalse(modified["valid"])
        self.assertIn("sha256", modified["reason"].lower())

        # Restore bytes, tamper manifest line_count -> stale.
        snapshot_file.write_bytes(b"line1\nline2\n")
        bad_line_manifest = {
            **manifest,
            "files": {
                "src/mod.py": {
                    "sha256": manifest["files"]["src/mod.py"]["sha256"],
                    "line_count": 3,
                }
            },
        }
        line_mismatch = verify_citation(
            bad_line_manifest,
            self.run_dir,
            {"path": "src/mod.py", "start_line": 1, "end_line": 1, "quote": "line1"},
        )
        self.assertEqual(line_mismatch["status"], STATUS_STALE)
        self.assertFalse(line_mismatch["valid"])
        self.assertIn("line_count", line_mismatch["reason"].lower())

        # State snapshot_sha256 mismatches manifest snapshot_sha256 -> stale.
        sha_mismatch = verify_citation(
            manifest,
            self.run_dir,
            {"path": "src/mod.py", "start_line": 1, "end_line": 1, "quote": "line1"},
            snapshot_sha256="0" * 64,
        )
        self.assertEqual(sha_mismatch["status"], STATUS_STALE)
        self.assertFalse(sha_mismatch["valid"])
        self.assertIn("snapshot_sha256", sha_mismatch["reason"].lower())

    def test_invalid_paths_controls_booleans_and_symlinks_fail_closed(self) -> None:
        manifest = self._build_snapshot(
            {
                "src/mod.py": b"alpha\nbeta\n",
            }
        )

        # Malformed evidence objects and bad types.
        for bad_ev in (None, "not a dict", [], 42):
            res = verify_citation(manifest, self.run_dir, bad_ev)
            self.assertEqual(res["status"], STATUS_INVALID)
            self.assertFalse(res["valid"])

        # Boolean or non-int line numbers, reversed range, exceeding MAX_EVIDENCE_LINES.
        bad_ranges = (
            {"path": "src/mod.py", "start_line": True, "end_line": 1, "quote": "alpha"},
            {"path": "src/mod.py", "start_line": 1, "end_line": False, "quote": "alpha"},
            {"path": "src/mod.py", "start_line": "1", "end_line": 1, "quote": "alpha"},
            {"path": "src/mod.py", "start_line": 2, "end_line": 1, "quote": "alpha"},
            {
                "path": "src/mod.py",
                "start_line": 1,
                "end_line": MAX_EVIDENCE_LINES + 1,
                "quote": "alpha",
            },
        )
        for ev in bad_ranges:
            res = verify_citation(manifest, self.run_dir, ev)
            self.assertEqual(res["status"], STATUS_INVALID)
            self.assertFalse(res["valid"])

        # Empty, non-string, or unsafe control/bidi characters in quote.
        bad_quotes = (
            "",
            "   \n\t ",
            None,
            123,
            "alpha\x00beta",
            "alpha\x1b[31mbeta",
            "alpha\x7fbeta",
            "alpha\x85beta",
            "alpha\u202ebeta",
            "alpha\u2066beta\u2069",
            "alpha\ud800beta",
        )
        for quote in bad_quotes:
            res = verify_citation(
                manifest,
                self.run_dir,
                {"path": "src/mod.py", "start_line": 1, "end_line": 1, "quote": quote},
            )
            self.assertEqual(res["status"], STATUS_INVALID)
            self.assertFalse(res["valid"])
            # Sanitized output must never retain unsafe control or bidi characters.
            self.assertNotIn("\u202e", res["reason"])
            self.assertNotIn("\x00", res["reason"])

        # Unsafe paths: absolute, traversal, Windows ADS/device names, credentials, bidi/controls.
        bad_paths = (
            "",
            "   ",
            "/etc/passwd",
            "/abs/src/mod.py",
            "C:/escape.py",
            "../outside.py",
            "src/../mod.py",
            "src\\mod.py",
            "src/mod.py:stream",
            "src/CON.py",
            "src/NUL.txt",
            "src/LPT1.txt",
            ".env",
            "config/credentials.json",
            "exports/customer_records.json",
            "src/mod\u202e.py",
            "src/mod\u2066.py",
            "src/mod\x00.py",
            "src/mod\x1f.py",
            "src/mod\ud800.py",
        )
        for path in bad_paths:
            res = verify_citation(
                manifest,
                self.run_dir,
                {"path": path, "start_line": 1, "end_line": 1, "quote": "alpha"},
            )
            self.assertEqual(res["status"], STATUS_INVALID, f"Expected invalid for {path!r}")
            self.assertFalse(res["valid"])
            for unsafe in ("\u202e", "\u2066", "\x00", "\x1f"):
                self.assertNotIn(unsafe, res["path"])
                self.assertNotIn(unsafe, res["reason"])

        # Symlink inside run_dir/source/ pointing outside run_dir must be invalid and never read.
        outside = self.root / "secret_outside.py"
        outside.write_bytes(b"SECRET\n")
        snapshot_target = self.run_dir / "source" / "src" / "mod.py"
        snapshot_target.unlink()
        self._symlink(snapshot_target, outside)
        sym_res = verify_citation(
            manifest,
            self.run_dir,
            {"path": "src/mod.py", "start_line": 1, "end_line": 1, "quote": "SECRET"},
        )
        self.assertEqual(sym_res["status"], STATUS_INVALID)
        self.assertFalse(sym_res["valid"])

    def test_verify_state_citations_aggregates_recommendations_and_findings(self) -> None:
        manifest = self._build_snapshot(
            {
                "src/a.py": b"one\ntwo\nthree\n",
                "src/b.py": b"  spaced   out\nsecond\n",
            }
        )
        state = {
            "snapshot_sha256": manifest["snapshot_sha256"],
            "coordinator": {
                "recommendations": [
                    {
                        "finding_id": "analyst-1",
                        "evidence": [
                            {"path": "src/a.py", "start_line": 1, "end_line": 1, "quote": "one"},
                            {"path": "src/b.py", "start_line": 1, "end_line": 1, "quote": "spaced out"},
                        ],
                    },
                    {
                        "finding_id": "critic-1",
                        "evidence": [
                            {"path": "src/a.py", "start_line": 1, "end_line": 1, "quote": "absent"},
                            {"path": "../escape.py", "start_line": 1, "end_line": 1, "quote": "x"},
                        ],
                    },
                ]
            },
            "iterations": [
                {
                    "iteration": 1,
                    "analyses": {
                        "analyst": {
                            "findings": [
                                {
                                    "id": "analyst-1",
                                    "evidence": [
                                        {
                                            "path": "src/a.py",
                                            "start_line": 2,
                                            "end_line": 3,
                                            "quote": "two\nthree",
                                        }
                                    ],
                                }
                            ]
                        }
                    },
                }
            ],
        }

        # Mutating the original repo checkout must NOT affect verify_state_citations.
        self._write_repo_file("src/a.py", b"completely overwritten in checkout\n")
        self._write_repo_file("src/b.py", b"overwritten\n")

        report = verify_state_citations(self.run_dir, state)
        self.assertEqual(report["verified_at_snapshot"], manifest["snapshot_sha256"])
        self.assertEqual(
            report["summary"],
            {
                "total": 5,
                "exact": 2,
                "approximate": 1,
                "missing": 1,
                "stale": 0,
                "invalid": 1,
            },
        )
        self.assertEqual(len(report["recommendations"]), 2)
        self.assertEqual(report["recommendations"][0][0]["status"], STATUS_EXACT)
        self.assertEqual(report["recommendations"][0][1]["status"], STATUS_APPROXIMATE)
        self.assertEqual(report["recommendations"][1][0]["status"], STATUS_MISSING)
        self.assertEqual(report["recommendations"][1][1]["status"], STATUS_INVALID)
        self.assertEqual(report["findings"]["analyst-1"][0]["status"], STATUS_EXACT)
        for status in report["summary"]:
            if status != "total":
                self.assertIn(status, CITATION_STATUSES)

        # Stale state snapshot_sha256 surfaces in verify_state_citations summary["stale"].
        stale_state = {**state, "snapshot_sha256": "f" * 64}
        stale_report = verify_state_citations(self.run_dir, stale_state)
        self.assertEqual(
            stale_report["summary"],
            {
                "total": 5,
                "exact": 0,
                "approximate": 0,
                "missing": 0,
                "stale": 4,
                "invalid": 1,
            },
        )

    def test_verify_state_citations_fails_closed_on_missing_invalid_or_symlinked_manifest(self) -> None:
        manifest = self._build_snapshot({"src/a.py": b"hello\n"})
        state = {
            "snapshot_sha256": manifest["snapshot_sha256"],
            "coordinator": {
                "recommendations": [
                    {
                        "finding_id": "analyst-1",
                        "evidence": [
                            {"path": "src/a.py", "start_line": 1, "end_line": 1, "quote": "hello"}
                        ],
                    }
                ]
            },
        }

        # Replace manifest.json with a symlink pointing outside run_dir.
        outside_manifest = self.root / "outside_manifest.json"
        outside_manifest.write_text(json.dumps(manifest), encoding="utf-8")
        manifest_path = self.run_dir / "manifest.json"
        manifest_path.unlink()
        self._symlink(manifest_path, outside_manifest)

        symlink_report = verify_state_citations(self.run_dir, state)
        self.assertEqual(symlink_report["verified_at_snapshot"], "")
        self.assertEqual(symlink_report["summary"]["total"], 1)
        self.assertEqual(symlink_report["summary"]["invalid"], 1)
        self.assertEqual(symlink_report["recommendations"][0][0]["status"], STATUS_INVALID)

        # Malformed JSON and invalid manifest schema also fail closed.
        manifest_path.unlink()
        manifest_path.write_text("{not valid json", encoding="utf-8")
        corrupt_report = verify_state_citations(self.run_dir, state)
        self.assertEqual(corrupt_report["verified_at_snapshot"], "")
        self.assertEqual(corrupt_report["summary"]["invalid"], 1)
        self.assertEqual(corrupt_report["recommendations"][0][0]["status"], STATUS_INVALID)

        bad_schema = {**manifest, "snapshot_format": "wrong-format"}
        manifest_path.write_text(json.dumps(bad_schema), encoding="utf-8")
        bad_schema_report = verify_state_citations(self.run_dir, state)
        self.assertEqual(bad_schema_report["verified_at_snapshot"], "")
        self.assertEqual(bad_schema_report["summary"]["invalid"], 1)
        self.assertEqual(bad_schema_report["recommendations"][0][0]["status"], STATUS_INVALID)

        # Missing manifest.json also fails closed.
        manifest_path.unlink()
        missing_report = verify_state_citations(self.run_dir, state)
        self.assertEqual(missing_report["verified_at_snapshot"], "")
        self.assertEqual(missing_report["summary"]["invalid"], 1)
        self.assertEqual(missing_report["recommendations"][0][0]["status"], STATUS_INVALID)

    def test_prompt_only_run_with_no_evidence_returns_zero_total(self) -> None:
        manifest = build_context_pack(self.repo, self.run_dir, [], self.roles)
        state = {
            "snapshot_sha256": hashlib.sha256(b"amp-explicit-text-context-v1\0").hexdigest(),
            "coordinator": {
                "recommendations": [
                    {"finding_id": "analyst-1", "evidence": []},
                ]
            },
            "iterations": [
                {
                    "iteration": 1,
                    "analyses": {
                        "analyst": {
                            "findings": [{"id": "analyst-1", "evidence": []}],
                        }
                    },
                }
            ],
        }
        report = verify_state_citations(self.run_dir, state)
        self.assertEqual(report["verified_at_snapshot"], manifest["snapshot_sha256"])
        self.assertEqual(
            report["summary"],
            {
                "total": 0,
                "exact": 0,
                "approximate": 0,
                "missing": 0,
                "stale": 0,
                "invalid": 0,
            },
        )
        self.assertEqual(report["recommendations"], [[]])
        self.assertEqual(report["findings"], {"analyst-1": []})


if __name__ == "__main__":
    unittest.main()
