"""Pure validation and peer-rotation contract tests."""

from __future__ import annotations

import hashlib
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import ClassVar

from ai_council.config import DEFAULT_CONFIGURATION
from ai_council.validation import (
    MAX_CRISP,
    MAX_EXPLAINER,
    MAX_INTAKE_ANSWER,
    MAX_INTAKE_TEXT,
    check_disagreements,
    check_explainer,
    check_intake,
    check_objection_responses,
    check_objections,
    check_reply,
    named_responses,
    parse_reply,
    peer_view,
    recommended_level,
    validate_intake_answers,
)


class ValidationTests(unittest.TestCase):
    AUDIENCE: ClassVar[dict[str, object]] = {
        "question": "Who reads the documentation?",
        "why": "The audience sets the depth.",
        "recommended": "New contributors",
        "reason": "The task describes a small library.",
        "options": ["New contributors", "API consumers"],
    }
    FORMAT: ClassVar[dict[str, object]] = {
        "question": "Which output format do you want?",
        "why": "It decides the deliverable.",
        "recommended": "A Markdown outline",
        "reason": "The task asks for a structure.",
        "options": [],
    }
    HOSTING: ClassVar[dict[str, object]] = {
        "question": "Where is the documentation hosted?",
        "why": "Hosting limits navigation.",
        "recommended": "In the repository",
        "reason": "Operators already read the repository.",
        "options": [],
    }

    @staticmethod
    def assessment(*questions: dict | str) -> dict:
        return {
            "summary": "The task names a deliverable but not its readers.",
            "gaps": ["The audience is not stated."],
            "questions": list(questions),
            "suggested_context": ["The current documentation index"],
        }

    def test_parse_reply_strips_markdown_fences_and_requires_object(self) -> None:
        self.assertEqual({"ok": 1}, parse_reply('```json\n{"ok": 1}\n```'))
        self.assertEqual({"ok": 2}, parse_reply('```\n{"ok": 2}\n```'))
        self.assertEqual({"ok": 3}, parse_reply('  {"ok": 3}  '))
        with self.assertRaisesRegex(ValueError, "JSON object"):
            parse_reply("[1, 2, 3]")
        with self.assertRaises(json.JSONDecodeError):
            parse_reply("not json")

    def test_parse_reply_recovers_surrounding_prose_and_unescaped_quotes(self) -> None:
        self.assertEqual(
            {"ok": 4},
            parse_reply('Here is the reply:\n```json\n{"ok": 4}\n```\nHope this helps.'),
        )
        self.assertEqual(
            {"ok": 5},
            parse_reply('Sure, here you go:\n{"ok": 5}\nLet me know!'),
        )
        self.assertEqual(
            {"ok": 6},
            parse_reply('Note {placeholder} below:\n{"ok": 6}\nDone {end}.'),
        )
        self.assertEqual(
            {"quote": 'use "|".join(action.option_strings)', "other": "ok"},
            parse_reply('{\n  "quote": "use "|".join(action.option_strings)",\n  "other": "ok"\n}'),
        )
        self.assertEqual(
            {"quote": '"|".join(action.option_strings)', "other": "ok"},
            parse_reply('{\n  "quote": ""|".join(action.option_strings)",\n  "other": "ok"\n}'),
        )
        self.assertEqual(
            {"quote": 'data = {"key": 1}', "other": "ok"},
            parse_reply('{"quote": "data = {"key": 1}", "other": "ok"}'),
        )
        self.assertEqual(
            {"escaped": 'say "hi"', "slash": "C:\\", "broken": 'a "b" c'},
            parse_reply(r'{"escaped": "say \"hi\"", "slash": "C:\\", "broken": "a "b" c"}'),
        )
        self.assertEqual(
            {"multi": "line 1\nline 2\tindented", "ok": True},
            parse_reply('{"multi": "line 1\nline 2\tindented", "ok": true}'),
        )
        self.assertEqual(
            {"quote": 'x = "hello"', "ok": 1},
            parse_reply('Analysis:\n```json\n{"quote": "x = "hello"", "ok": 1}\n```\nEnd.'),
        )
        self.assertEqual(
            {"answer": "```python\nx = 1\n```"},
            parse_reply('Here:\n```json\n{"answer": "```python\nx = 1\n```"}\n```'),
        )
        with self.assertRaisesRegex(ValueError, "JSON object"):
            parse_reply('Result:\n```json\n[1, 2, 3]\n```')
        with self.assertRaises(json.JSONDecodeError):
            parse_reply("{broken: not json")
        with self.assertRaises(json.JSONDecodeError):
            parse_reply('{"findings": [unquoted, {"ok": 1}]}')

    def test_intake_contract_keeps_usable_questions_and_strips_console_control_text(self) -> None:
        escape = dict(self.AUDIENCE, question="\x1b[2JWho reads it?", options=["A\x07", "B"])
        questions, errors = check_intake(
            self.assessment(
                escape,
                dict(self.FORMAT, why="x" * (MAX_INTAKE_TEXT + 1)),
                dict(self.FORMAT, options="none"),
                dict(self.FORMAT, recommended=""),
                "not an object",
                self.HOSTING,
                self.FORMAT,
            ),
            6,
        )
        self.assertEqual(
            ["[2JWho reads it?", self.HOSTING["question"]],
            [question["question"] for question in questions],
        )
        self.assertEqual(["A", "B"], questions[0]["options"])
        self.assertEqual(5, len(errors))
        self.assertIn("7 questions were returned; only the first 6 are asked", errors)
        self.assertEqual(([], []), check_intake(self.assessment(), 5))
        self.assertEqual(4, len(check_intake({"parse_error": "synthetic"}, 5)[1]))

    def test_validate_intake_answers_rejects_mismatched_or_invalid_replies(self) -> None:
        questions = [self.AUDIENCE, self.FORMAT]
        checked = validate_intake_answers(
            questions,
            [{"source": "user", "answer": "  Platform engineers  "}, {"source": "accepted"}],
        )
        self.assertEqual(
            [
                {"question": self.AUDIENCE["question"], "answer": "Platform engineers", "source": "user"},
                {"question": self.FORMAT["question"], "answer": "A Markdown outline", "source": "accepted"},
            ],
            checked,
        )
        for bad in (
            [{"source": "accepted"}],
            [{"source": "user", "answer": "   "}, {"source": "accepted"}],
            [{"source": "model"}, {"source": "accepted"}],
            [{"source": "user", "answer": "x" * (MAX_INTAKE_ANSWER + 1)}, {"source": "accepted"}],
        ):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "Intake answer"):
                validate_intake_answers(questions, bad)

    def test_recommended_level_accepts_valid_levels_only(self) -> None:
        self.assertEqual(
            ("high", "Costly to reverse."),
            recommended_level({"reasoning": {"level": "high", "reason": "Costly to reverse."}}),
        )
        self.assertEqual((None, ""), recommended_level({"reasoning": {"level": "extreme", "reason": "Nope"}}))
        self.assertEqual((None, ""), recommended_level({"reasoning": {"level": "low", "reason": ""}}))
        self.assertEqual((None, ""), recommended_level({}))

    def test_peer_view_rotates_and_reverses_and_named_responses_restores_ids(self) -> None:
        specialists = ("analyst", "critic", "practical")
        previous = {
            role: {"findings": [{"id": f"{role}-1", "title": f"Idea from {role}"}]}
            for role in specialists
        }
        view_r2, labels_r2 = peer_view("analyst", specialists, previous, iteration=2)
        self.assertEqual(["F1", "F2"], [item["id"] for item in view_r2])
        self.assertEqual({"F1": "critic-1", "F2": "practical-1"}, labels_r2)

        view_r3, labels_r3 = peer_view("analyst", specialists, previous, iteration=3)
        self.assertEqual(["Idea from practical", "Idea from critic"], [item["title"] for item in view_r3])
        self.assertEqual({"F1": "practical-1", "F2": "critic-1"}, labels_r3)

        restored = named_responses(
            {"peer_responses": [{"finding_id": "F1", "verdict": "support", "reason": "ok"}]},
            labels_r3,
        )
        self.assertEqual("practical-1", restored["peer_responses"][0]["finding_id"])

    def test_disagreements_objections_and_explainer_validation(self) -> None:
        dispute = {
            "topic": "Where examples live",
            "positions": "One wants inline; two want one page.",
            "chosen": "One shared page.",
            "settle": "Ask five readers.",
        }
        wordy = dict(dispute, positions="x" * (MAX_CRISP + 1))
        kept, errors = check_disagreements({"disagreements": [dispute, wordy, dispute, dispute]})
        self.assertEqual([dispute, dispute], kept)
        self.assertEqual(2, len(errors))

        objections, obj_errors = check_objections(
            {"objections": [{"objection": "Risky", "if_right": "Change"}, {"objection": "", "if_right": "x"}]}
        )
        self.assertEqual([{"id": "objection-1", "objection": "Risky", "if_right": "Change"}], objections)
        self.assertEqual(1, len(obj_errors))

        answered, unanswered = check_objection_responses(
            {"objection_responses": [{"id": "objection-1", "verdict": "accepted", "response": "Fixed."}]},
            [{"id": "objection-1"}, {"id": "objection-2"}],
        )
        self.assertEqual(1, len(answered))
        self.assertEqual(["objection_responses needs an accepted or rejected response to objection-2"], unanswered)

        explainer = check_explainer({"plain_answer": "", "next_step": "x" * (MAX_EXPLAINER + 1)})
        self.assertEqual("", explainer["plain_answer"])
        self.assertEqual("", explainer["next_step"])
        self.assertEqual(3, len(explainer["errors"]))

        explainer_empty_example = check_explainer(
            {"plain_answer": "", "example": "", "next_step": "x" * (MAX_EXPLAINER + 1)}
        )
        self.assertEqual(2, len(explainer_empty_example["errors"]))

    def test_check_reply_verifies_citations_and_blind_peer_weakness(self) -> None:
        with TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            relative = "docs/layout.md"
            raw = b"# Synthetic library design\nSeparate tutorials and reference.\n"
            source = run_dir / "source" / relative
            source.parent.mkdir(parents=True)
            source.write_bytes(raw)
            manifest = {
                "snapshot_format": "explicit-text-context-v1",
                "source_root": "source",
                "context_paths": [relative],
                "files": {relative: {"sha256": hashlib.sha256(raw).hexdigest(), "line_count": 2}},
                "packs": {"analyst": "01-analyst.txt", "critic": "02-critic.txt", "practical": "03-practical.txt"},
                "council_config": DEFAULT_CONFIGURATION,
            }
            valid = {
                "verification_status": "reasoned_only",
                "summary": "Separate tutorials and reference",
                "findings": [
                    {
                        "id": "analyst-1",
                        "title": "Separate reading goals",
                        "analysis": "Learning and lookup differ.",
                        "proposal": "Split sections.",
                        "rationale": "Faster navigation.",
                        "risks": ["Duplication"],
                        "validation": ["Test lookup"],
                        "evidence": [
                            {
                                "path": relative,
                                "start_line": 2,
                                "end_line": 2,
                                "quote": "Separate tutorials and reference.",
                            }
                        ],
                    }
                ],
                "peer_responses": [
                    {
                        "finding_id": "critic-1",
                        "verdict": "support",
                        "reason": "Matches search patterns.",
                        "weakness": "Tried on one team only.",
                    }
                ],
            }
            self.assertEqual([], check_reply("analyst", valid, manifest, run_dir, {"critic-1"}, every_peer=True))

            no_weakness = json.loads(json.dumps(valid))
            no_weakness["peer_responses"][0]["weakness"] = ""
            errs = check_reply("analyst", no_weakness, manifest, run_dir, {"critic-1"}, every_peer=True)
            self.assertTrue(any("weakest point in weakness" in e for e in errs))

            bad_quote = json.loads(json.dumps(valid))
            bad_quote["findings"][0]["evidence"][0]["quote"] = "A nonexistent requirement"
            self.assertTrue(check_reply("analyst", bad_quote, manifest, run_dir))

            no_citations = json.loads(json.dumps(valid))
            no_citations["findings"][0]["evidence"] = []
            self.assertTrue(check_reply("analyst", no_citations, manifest, run_dir))

    def test_check_reply_rejects_nonempty_evidence_when_no_reference_files_supplied(self) -> None:
        with TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            manifest = {
                "snapshot_format": "explicit-text-context-v1",
                "source_root": "source",
                "context_paths": [],
                "files": {},
                "packs": {},
                "council_config": DEFAULT_CONFIGURATION,
            }
            base = {
                "verification_status": "reasoned_only",
                "summary": "General architecture advice",
                "findings": [
                    {
                        "id": "analyst-1",
                        "title": "Keep boundaries explicit",
                        "analysis": "Clear modules reduce coupling.",
                        "proposal": "Split config and runtime.",
                        "rationale": "Easier testing.",
                        "risks": ["More files"],
                        "validation": ["Run unit tests"],
                        "evidence": [],
                    }
                ],
            }
            self.assertEqual([], check_reply("analyst", base, manifest, run_dir))

            for bad_evidence in (
                ["clarifications"],
                [{"path": "clarifications", "start_line": 1, "end_line": 1, "quote": "foo"}],
                "none",
                [1, 2],
            ):
                bad = json.loads(json.dumps(base))
                bad["findings"][0]["evidence"] = bad_evidence
                errs = check_reply("analyst", bad, manifest, run_dir)
                self.assertEqual(
                    ["findings[0].evidence must be [] when no reference files were supplied"],
                    errs,
                    f"unexpected errors for {bad_evidence!r}",
                )
