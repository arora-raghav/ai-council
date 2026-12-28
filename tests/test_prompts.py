"""Unit tests for prompt-building helpers and protocol constants."""

from __future__ import annotations

import json
import unittest

from ai_council import prompts
from ai_council.config import DEFAULT_CONFIGURATION


class PromptTests(unittest.TestCase):
    def test_public_exports_present(self) -> None:
        expected = [
            "RULES",
            "EVIDENCE",
            "INTAKE",
            "ROUNDS",
            "LEVEL_WORDS",
            "INTAKE_QUESTION_LIMITS",
            "intake_prompt",
            "intake_clarifications",
            "analyst_prompt",
            "coordinator_prompt",
            "advocate_prompt",
            "explainer_prompt",
            "follow_up_prompt",
        ]
        for name in expected:
            self.assertTrue(hasattr(prompts, name), f"Missing export: {name}")

    def test_rules_reminds_to_escape_double_quotes_in_json_strings(self) -> None:
        self.assertIn('\\"', prompts.RULES)
        self.assertIn("JSON string", prompts.RULES)

    def test_analyst_prompt_without_context_omits_excerpts_and_forbids_fake_citations(self) -> None:
        text = prompts.analyst_prompt(
            role="analyst",
            pack="",
            previous={},
            feedback=[],
            iteration=1,
            configuration=DEFAULT_CONFIGURATION,
            has_context=False,
            clarifications='CLARIFICATIONS:\n[{"question":"Q","answer":"A"}]\n',
        )
        self.assertIn('"evidence":[]', text)
        self.assertNotIn('"evidence":[...]', text)
        self.assertNotIn("CONTEXT EXCERPTS", text)
        self.assertIn("No reference files were supplied.", text)
        self.assertIn("CLARIFICATIONS", text)
        self.assertIn("USER TASK", text)
        self.assertIn("do not cite", text.lower())

    def test_analyst_prompt_with_context_retains_evidence_template_and_excerpts(self) -> None:
        text = prompts.analyst_prompt(
            role="analyst",
            pack="=== file.py ===\n1: print(1)\n",
            previous={},
            feedback=[],
            iteration=1,
            configuration=DEFAULT_CONFIGURATION,
            has_context=True,
        )
        self.assertIn('"evidence":[...]', text)
        self.assertIn("CONTEXT EXCERPTS (original path and line numbers; omitted text is not evidence):", text)
        self.assertIn("=== file.py ===", text)

    def test_coordinator_prompt_without_context_uses_empty_evidence_and_forbids_fake_citations(self) -> None:
        text = prompts.coordinator_prompt(
            analyses={"analyst": {"findings": []}},
            issues=[],
            iteration=1,
            configuration=DEFAULT_CONFIGURATION,
            has_context=False,
            clarifications='CLARIFICATIONS:\n[{"question":"Q","answer":"A"}]\n',
        )
        self.assertIn('"evidence":[]', text)
        self.assertNotIn('"evidence":[...]', text)
        self.assertIn("CLARIFICATIONS", text)
        self.assertIn("USER TASK", text)
        self.assertIn("Do not cite CLARIFICATIONS, USER TASK, or invented filenames in evidence.", text)

    def test_prompts_without_context_or_clarifications_do_not_inject_clarifications_word(self) -> None:
        analyst_text = prompts.analyst_prompt(
            role="analyst",
            pack="",
            previous={},
            feedback=[],
            iteration=1,
            configuration=DEFAULT_CONFIGURATION,
            has_context=False,
            clarifications="",
        )
        coordinator_text = prompts.coordinator_prompt(
            analyses={"analyst": {"findings": []}},
            issues=[],
            iteration=1,
            configuration=DEFAULT_CONFIGURATION,
            has_context=False,
            clarifications="",
        )
        self.assertNotIn("CLARIFICATIONS", analyst_text)
        self.assertNotIn("CLARIFICATIONS", coordinator_text)
        self.assertIn("do not cite", analyst_text.lower())
        self.assertIn("do not cite", coordinator_text.lower())

    def test_coordinator_prompt_with_context_avoids_substring_contradiction(self) -> None:
        text = prompts.coordinator_prompt(
            analyses={"analyst": {"findings": []}},
            issues=[],
            iteration=1,
            configuration=DEFAULT_CONFIGURATION,
            has_context=True,
        )
        self.assertIn('"evidence":[...]', text)
        self.assertNotIn("a nonempty exact contiguous substring", text)
        self.assertIn("verbatim", text.lower())
        self.assertIn("path", text)
        self.assertIn("start_line", text)
        self.assertIn("end_line", text)
        self.assertIn("quote", text)

    def test_analyst_prompt_lists_required_finding_ids_when_peers_hidden_nonempty(self) -> None:
        peers_hidden = [
            {"id": "F1", "title": "First"},
            {"id": "F2", "title": "Second"},
            {"id": "F3", "title": "Third"},
        ]
        text = prompts.analyst_prompt(
            role="critic",
            pack="",
            previous={},
            feedback=[],
            iteration=2,
            configuration=DEFAULT_CONFIGURATION,
            has_context=False,
            peers_hidden=peers_hidden,
        )
        expected_ids_json = json.dumps(["F1", "F2", "F3"])
        self.assertIn(expected_ids_json, text)

    def test_analyst_prompt_does_not_emit_empty_required_ids_when_peers_hidden_empty(self) -> None:
        text = prompts.analyst_prompt(
            role="critic",
            pack="",
            previous={},
            feedback=[],
            iteration=1,
            configuration=DEFAULT_CONFIGURATION,
            has_context=False,
            peers_hidden=[],
        )
        self.assertNotIn("REQUIRED PEER FINDING IDS", text)

    def test_coordinator_prompt_hints_complete_true_when_ready_and_false_when_not(self) -> None:
        iter1 = prompts.coordinator_prompt(
            analyses={"analyst": {"findings": []}},
            issues=[],
            iteration=1,
            configuration=DEFAULT_CONFIGURATION,
            has_context=False,
            single_round=False,
        )
        self.assertIn('"complete":false', iter1)

        iter2_ready = prompts.coordinator_prompt(
            analyses={"analyst": {"findings": []}},
            issues=[],
            iteration=2,
            configuration=DEFAULT_CONFIGURATION,
            has_context=False,
            single_round=False,
        )
        self.assertIn('"complete":true', iter2_ready)
        self.assertNotIn('"complete":false', iter2_ready)

        iter2_blocked = prompts.coordinator_prompt(
            analyses={"analyst": {"findings": []}},
            issues=["analyst: missing citation"],
            iteration=2,
            configuration=DEFAULT_CONFIGURATION,
            has_context=False,
            single_round=False,
        )
        self.assertIn('"complete":false', iter2_blocked)

        single_ready = prompts.coordinator_prompt(
            analyses={"analyst": {"findings": []}},
            issues=[],
            iteration=1,
            configuration=DEFAULT_CONFIGURATION,
            has_context=False,
            single_round=True,
        )
        self.assertIn('"complete":true', single_ready)

    def test_analyst_prompt_preserves_custom_pack_when_has_context_false(self) -> None:
        text = prompts.analyst_prompt(
            role="analyst",
            pack="custom-oversized-pack-text",
            previous={},
            feedback=[],
            iteration=1,
            configuration=DEFAULT_CONFIGURATION,
            has_context=False,
        )
        self.assertIn("custom-oversized-pack-text", text)
        self.assertNotIn("CONTEXT EXCERPTS", text)

    def test_prompts_remind_finding_id_key_and_required_coordinator_lists(self) -> None:
        analyst_text = prompts.analyst_prompt(
            role="analyst",
            pack="",
            previous={},
            feedback=[],
            iteration=2,
            configuration=DEFAULT_CONFIGURATION,
            has_context=False,
            peers_hidden=[{"id": "F1", "title": "First"}],
        )
        self.assertIn('"finding_id"', analyst_text)
        self.assertIn('not "id"', analyst_text)

        coord_text = prompts.coordinator_prompt(
            analyses={"analyst": {"findings": []}},
            issues=[],
            iteration=2,
            configuration=DEFAULT_CONFIGURATION,
            has_context=False,
            objections=[{"id": "objection-1", "objection": "Risk", "if_right": "Fix"}],
        )
        self.assertIn("unresolved", coord_text)
        self.assertIn("next_questions", coord_text)
        self.assertIn("use []", coord_text)
        self.assertIn("objection_responses", coord_text)


if __name__ == "__main__":
    unittest.main()
