"""Rendering contracts for the run pages and the decision log, using synthetic states only.

These tests do not start models, read real user runs, or use the network.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import patch

from ai_council import view
from ai_council.view import render_index, render_run

THREAD = "T-0b6c1c0e-5a0e-4c1e-9a53-0d6c8a3f2b11"
THREAD_LINK = re.compile(
    r"https://example\.ampcode\.app/threads/T-[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}"
)
SCRIPT = "<script>alert(1)</script>"
IMAGE = "<img src=x onerror=alert(1)>"
LINK = "[x](javascript:alert(1))"
BIDI = "\u202e\u2066\u2069\x00\x1b"
HOSTILE = f"{SCRIPT} {IMAGE} {LINK} {BIDI}"


class Page(HTMLParser):
    """Collects the real tags, attributes and visible text of a rendered page."""

    def __init__(self, markup: str) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: list[str] = []
        self.attributes: list[str] = []
        self.links: list[str] = []
        self.words: list[str] = []
        self.feed(markup)
        self.close()
        self.text = " ".join(" ".join(self.words).split())

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append(tag)
        self.attributes += [name for name, _ in attrs]
        self.links += [value for name, value in attrs if name in ("href", "src", "action") and value is not None]

    def handle_data(self, data: str) -> None:
        self.words.append(data)


def full_state() -> dict:
    return {
        "amp_url": "https://example.ampcode.app",
        "status": "complete",
        "started_at": "2026-12-07T12:00:00+00:00",
        "finished_at": "2026-12-07T12:14:00+00:00",
        "configuration": {
            "mode": "general",
            "prompt": "Design a synthetic caching layer for a price lookup service.",
            "models": {
                "analyst": "synthetic/model-a",
                "critic": "synthetic/model-b",
                "practical": "synthetic/model-c",
                "coordinator": "synthetic/model-d",
            },
            "intake": {"model": "synthetic/model-e", "instructions": "Ask first."},
            "advocate": {"model": "synthetic/model-f", "instructions": "Argue against."},
            "explainer": {"model": "synthetic/model-g", "instructions": "Use plain words."},
        },
        "threads": {
            "analyst": THREAD,
            "coordinator": THREAD.replace("0b6c", "1b6c"),
            "intake": "T-not-a-thread",
        },
        "reasoning": {
            "level": "medium",
            "recommended": "medium",
            "source": "recommended",
            "reason": "Several designs must be compared.",
        },
        "intake": {
            "done": True,
            "rounds": [
                {
                    "assessment": {"summary": "Needs a limit.", "gaps": [], "suggested_context": []},
                    "answers": [
                        {"question": "How stale can it be?", "answer": "Five seconds", "source": "user"},
                        {"question": "Which region first?", "answer": "One region", "source": "accepted"},
                        {"question": "Is there a budget?", "answer": "No new servers", "source": "assumed"},
                    ],
                    "errors": [],
                }
            ],
        },
        "explainer": {
            "plain_answer": "Keep recent prices in memory. Refresh them every five "
            "seconds. Third sentence stays on the run page.",
            "example": "A second lookup inside five seconds skips the slow service.",
            "next_step": "Measure how often the same price is asked for.",
            "errors": [],
        },
        "disagreements": [
            {
                "topic": "Shared or per-server cache",
                "positions": "Analyst wants shared; critic wants per-server.",
                "chosen": "Per-server first",
                "settle": "A load measurement",
            },
            {
                "topic": "Refresh timing",
                "positions": "Fixed versus jittered.",
                "chosen": "Jittered refresh",
                "settle": "Watch for refresh spikes",
            },
        ],
        "advocate": {
            "objections": [
                {
                    "id": "objection-1",
                    "objection": "Stale prices could be shown.",
                    "if_right": "Shorten the limit.",
                },
                {
                    "id": "objection-2",
                    "objection": "Memory use is unbounded.",
                    "if_right": "Add a size cap.",
                },
                {"id": "objection-3", "objection": "Nobody owns the cache.", "if_right": "Name one."},
            ],
            "errors": [],
        },
        "objection_responses": [
            {"id": "objection-2", "verdict": "accepted", "response": "A size cap was added."},
            {"id": "objection-1", "verdict": "rejected", "response": "Five seconds was agreed."},
        ],
        "coordinator": {
            "summary": "Coordinator summary that the explainer replaces.",
            "answer": "# Design\n\nUse a **bounded** map with `ttl=5`.\n\n- first point\n"
            "- second point\n\n1. step one\n2. step two\n\n```\nget(key) < 5\n```\n",
            "unresolved": ["Whether one region is enough."],
            "recommendations": [
                {
                    "finding_id": "analyst-1",
                    "title": "Add a bounded cache",
                    "decision": "verify_first",
                    "rationale": "Cheap to try.",
                    "risks": ["Stale reads"],
                    "validation": ["Replay one day"],
                }
            ],
        },
        "follow_ups": [
            {
                "question": "Does this change at night?",
                "answer": "No, same limit.",
                "needs_new_run": False,
                "asked_at": "2026-12-08T12:00:00+00:00",
            }
        ],
        "verification_errors": ["Synthetic host check failed."],
        "iterations": [{}, {}],
    }


class ViewTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.object(view, "current_origin", return_value="https://example.ampcode.app"))
        self.temp = tempfile.TemporaryDirectory(prefix="council-view-test-")
        self.addCleanup(self.temp.cleanup)
        self.runs = Path(self.temp.name)

    def save(self, name: str, state: dict | str) -> Path:
        """Write a synthetic state.json; a string is written as-is to model a damaged file."""
        folder = self.runs / name
        folder.mkdir()
        text = state if isinstance(state, str) else json.dumps(state)
        (folder / "state.json").write_text(text, encoding="utf-8")
        return folder

    def page(self, name: str, state: dict | str, *, amp_url: str = "") -> str:
        target = render_run(self.save(name, state), amp_url=amp_url)
        self.assertEqual(target, self.runs / name / "report.html")
        return target.read_text(encoding="utf-8")

    def test_full_state_renders_every_section_in_reading_order(self) -> None:
        markup = self.page("full", full_state(), amp_url="https://example.ampcode.app")
        page = Page(markup)
        expected = [
            "All decisions",
            "Finished",
            "Dec 2026",
            "2 debate rounds",
            "The question",
            "Design a synthetic caching layer",
            "Reasoning level: Medium",
            "Several designs must be compared.",
            "In plain words",
            "Keep recent prices in memory.",
            "Example",
            "A second lookup",
            "What to do first",
            "Measure how often",
            "Where they disagreed",
            "Shared or per-server cache",
            "Analyst wants shared",
            "Chosen: Per-server first",
            "To settle it: A load measurement",
            "Refresh timing",
            "Devil's advocate",
            "Rejected Stale prices could be shown.",
            "If it is right: Shorten the limit.",
            "Response: Five seconds was agreed.",
            "Accepted Memory use is unbounded.",
            "Not answered Nobody owns the cache.",
            "What you told the council",
            "Five seconds (you typed this)",
            "One region (you accepted the suggestion)",
            "No new servers (assumed, you were not asked)",
            "Follow-up questions",
            "Does this change at night?",
            "No, same limit.",
            "Full answer",
            "Design",
            "Recommendations",
            "Check first Add a bounded cache",
            "Still uncertain",
            "Whether one region is enough.",
            "Who took part",
            "Analyst",
            "synthetic/model-a",
            "Open the conversation",
            "reasoned answer from AI models",
            "not been independently verified",
            "1 check did not pass",
            "Synthetic host check failed.",
        ]
        position = 0
        for words in expected:
            found = page.text.find(words, position)
            self.assertGreaterEqual(found, 0, f"{words!r} is missing or out of order")
            position = found + len(words)
        self.assertNotIn("Draft", page.text)
        self.assertNotIn("Coordinator summary that the explainer replaces", page.text)
        self.assertEqual(
            page.links,
            [
                "../index.html",
                "https://example.ampcode.app/threads/" + THREAD,
                "https://example.ampcode.app/threads/" + THREAD.replace("0b6c", "1b6c"),
            ],
        )
        self.assertIn(
            '<meta http-equiv="Content-Security-Policy" '
            "content=\"default-src 'none'; style-src 'unsafe-inline'\">",
            markup,
        )
        self.assertEqual(page.tags.count("details"), 5)

    def test_answer_markdown_subset_becomes_real_elements(self) -> None:
        markup = self.page("markdown", full_state())
        answer = markup[markup.index("<summary>Full answer</summary>") :]
        self.assertIn("<h3>Design</h3>", answer)
        self.assertIn("<p>Use a <strong>bounded</strong> map with <code>ttl=5</code>.</p>", answer)
        self.assertRegex(answer, r"<ul>\s*<li>first point\s*</li>\s*<li>second point\s*</li></ul>")
        self.assertRegex(answer, r"<ol>\s*<li>step one\s*</li>\s*<li>step two\s*</li></ol>")
        self.assertIn("<pre><code>get(key) &lt; 5</code></pre>", answer)

    def test_long_question_is_collapsed_after_its_first_lines(self) -> None:
        state = full_state()
        state["configuration"]["prompt"] = "\n".join(f"Question line {n}." for n in range(1, 11))
        text = Page(self.page("long", state)).text
        shown, hidden = text.split("In plain words")[0].split("Show the whole question")
        self.assertIn("Question line 1.", shown)
        self.assertIn("Question line 4 \u2026", shown)
        self.assertNotIn("Question line 5.", shown)
        self.assertIn("Question line 1. Question line 2.", hidden)
        self.assertIn("Question line 10.", hidden)

    def test_unfinished_run_is_a_labelled_draft_using_the_coordinator_summary(self) -> None:
        state = full_state()
        state["status"] = "iteration_limit"
        del state["explainer"]
        text = Page(self.page("draft", state)).text
        self.assertIn("Stopped at the round limit: draft, not accepted", text)
        self.assertRegex(
            text,
            r"In plain words Draft\. .*checks did not accept this answer\. "
            r"Coordinator summary that the explainer replaces",
        )
        for status, words in (("blocked", "Stopped by an error"), ("running", "Not finished")):
            state["status"] = status
            state["disagreements"] = []
            text = Page(self.page(status, state)).text
            self.assertIn(words, text)
            self.assertIn("Draft.", text)
            self.assertNotIn("Where they disagreed", text)
        state["status"] = "complete"
        text = Page(self.page("agreed", state)).text
        self.assertIn("Where they disagreed No real disagreement.", text)
        self.assertNotIn("Draft", text)

    def test_hostile_text_and_bidi_never_become_markup_or_a_link(self) -> None:
        state = full_state()
        state["configuration"]["prompt"] = HOSTILE + "\nsecond line"
        state["configuration"]["models"]["analyst"] = HOSTILE
        state["threads"] = {
            "analyst": 'T-123"><script>',
            "critic": THREAD,
            "practical": THREAD + "/../x",
            '"><script>': THREAD + "\n",
        }
        state["reasoning"]["reason"] = HOSTILE
        state["explainer"] = {"plain_answer": HOSTILE, "example": HOSTILE, "next_step": HOSTILE}
        state["disagreements"] = [
            {
                "topic": HOSTILE + "\n- injected item\n# injected heading",
                "positions": HOSTILE,
                "settle": HOSTILE,
                "chosen": HOSTILE + "\n\n## chosen heading",
            }
        ]
        state["advocate"]["objections"][0].update(objection=HOSTILE, if_right=HOSTILE)
        state["objection_responses"][1]["response"] = HOSTILE
        state["intake"]["rounds"][0]["answers"][0].update(question=HOSTILE, answer=HOSTILE)
        state["follow_ups"][0].update(question=HOSTILE, answer=HOSTILE)
        state["coordinator"].update(
            summary=HOSTILE,
            unresolved=[HOSTILE],
            answer=f"# {HOSTILE}\n\n{HOSTILE} ![pic](https://example.invalid/a.png)\n\n"
            f"- {HOSTILE}\n\n```\n{HOSTILE}\n```\n\n`{SCRIPT}` **{IMAGE}**\n",
        )
        state["coordinator"]["recommendations"][0].update(
            title=HOSTILE,
            rationale=HOSTILE,
            risks=[HOSTILE],
            validation=[HOSTILE],
        )
        state["verification_errors"] = [HOSTILE]
        self.save("hostile", state)
        index = render_index(self.runs)

        for target in (self.runs / "hostile" / "report.html", index):
            markup = target.read_text(encoding="utf-8")
            page = Page(markup)
            self.assertNotIn("<script", markup.lower())
            self.assertFalse(any("javascript:" in link.lower() for link in page.links))
            for char in ("\u202e", "\u2066", "\u2069", "\x00", "\x1b"):
                self.assertNotIn(char, markup)
            self.assertFalse({"script", "img", "iframe", "object", "form"} & set(page.tags))
            self.assertFalse([name for name in page.attributes if name.startswith("on")])
            self.assertIn("alert(1)", page.text)
            for link in page.links:
                self.assertTrue(
                    link in ("../index.html", "hostile/report.html") or THREAD_LINK.fullmatch(link),
                    f"unexpected link target {link!r}",
                )
        report = Page((self.runs / "hostile" / "report.html").read_text(encoding="utf-8"))
        self.assertEqual(
            [link for link in report.links if link.startswith("https:")],
            ["https://example.ampcode.app/threads/" + THREAD],
        )
        self.assertNotIn("example.invalid", report.text.split("Full answer")[1])

        decisions = (self.runs / "decisions.md").read_text(encoding="utf-8")
        for char in ("\u202e", "\u2066", "\u2069", "\x00", "\x1b"):
            self.assertNotIn(char, decisions)
        decision_lines = decisions.splitlines()
        self.assertFalse(
            [
                line
                for line in decision_lines
                if "injected" in line and not line.startswith("  - Disagreed on: ")
            ]
        )
        self.assertFalse(
            [
                line
                for line in decision_lines
                if line.lstrip().startswith("#") and line != "# Decision log"
            ]
        )
        self.assertFalse(
            [
                line
                for line in decision_lines
                if re.search(r"(?<!\\)[\[<]", line) and not line.startswith("  - Report: [hostile/report.md]")
            ]
        )

    def test_old_format_state_with_few_fields_renders(self) -> None:
        folder = self.save(
            "old",
            {
                "status": "iteration_limit",
                "configuration": {"prompt": "An old synthetic question?"},
                "threads": {"coordinator": THREAD, "compute": THREAD.replace("0b6c", "2b6c")},
                "coordinator": {"summary": "An old synthetic summary."},
            },
        )
        os.utime(folder / "state.json", (1_800_000_000, 1_800_000_000))
        page = Page(render_run(folder).read_text(encoding="utf-8"))
        for words in (
            "An old synthetic question?",
            "An old synthetic summary.",
            "Draft.",
            "(file date)",
            "2027",
            "Who took part",
            "Compute",
            "model not recorded",
        ):
            self.assertIn(words, page.text)
        for absent in (
            "Where they disagreed",
            "Devil's advocate",
            "What you told the council",
            "Follow-up questions",
            "Full answer",
            "Reasoning level",
        ):
            self.assertNotIn(absent, page.text)
        # A saved thread without a workspace must not link to the current account.
        self.assertFalse(any(link.startswith("https:") for link in page.links))

    def test_other_workspace_cannot_redirect_thread_links(self) -> None:
        state = full_state()
        state["amp_url"] = "https://other.ampcode.app"
        page = Page(render_run(self.save("other", state)).read_text(encoding="utf-8"))
        self.assertFalse(any(link.startswith("https:") for link in page.links))

    def test_api_transport_omits_thread_links_even_when_origin_present(self) -> None:
        state = full_state()
        state["amp_url"] = ""
        state["configuration"]["transport"] = "api"
        page = Page(
            render_run(self.save("api-run", state), amp_url="https://example.ampcode.app").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(["../index.html"], page.links)
        self.assertNotIn("/threads/", " ".join(page.links))
        self.assertNotIn("Open the conversation", page.text)

    def test_empty_origin_renders_no_broken_thread_links(self) -> None:
        state = full_state()
        with patch.object(view, "current_origin", return_value=""):
            page = Page(render_run(self.save("no-origin", state), amp_url="").read_text(encoding="utf-8"))
        self.assertEqual(["../index.html"], page.links)

    def test_wrong_types_and_missing_fields_render_without_error(self) -> None:
        nested = full_state()
        nested["intake"]["rounds"] = [None, {"answers": "none"}, {"answers": [7, {"answer": 3}]}]
        nested["explainer"] = {"plain_answer": ["not", "text"], "errors": "oops"}
        nested["disagreements"] = [None, "text", {"topic": 5}, {"topic": "Kept topic"}]
        nested["advocate"] = {
            "objections": [
                None,
                {"id": ["x"], "objection": {"a": 1}},
                {"id": 4, "objection": "Kept objection"},
            ]
        }
        nested["objection_responses"] = [None, {"id": ["x"]}, {"id": "objection-1", "verdict": []}]
        nested["coordinator"]["recommendations"] = [
            3,
            {"title": None, "decision": ["x"]},
            {"title": "Kept title", "risks": "one"},
        ]
        nested["coordinator"]["unresolved"] = {"a": 1}
        nested["follow_ups"] = [None, {"question": "Kept question", "asked_at": "yesterday"}]
        nested["threads"] = {"analyst": 5, "critic": None, "extra": ["x"]}
        nested["started_at"] = "not a date"
        nested["status"] = ["complete"]
        nested["reasoning"] = {"level": {"a": 1}, "source": ["user"]}
        cases = {
            "empty": {},
            "flat": {
                "status": 3,
                "started_at": 12,
                "finished_at": [],
                "configuration": "none",
                "threads": [],
                "reasoning": "high",
                "intake": [],
                "explainer": "text",
                "disagreements": "none",
                "advocate": [],
                "objection_responses": {},
                "coordinator": None,
                "follow_ups": "none",
                "verification_errors": "x",
                "iterations": 4,
            },
            "nested": nested,
            "odd-text": {
                "status": "complete",
                "started_at": "9999-12-31T23:59:59+00:00",
                "configuration": {
                    "prompt": "odd \ud83d \x00\x1b text\r\nnext",
                    "models": {"": None, "a_b": 1},
                },
                "coordinator": {"summary": "x", "answer": "```\nnever closed\n- [a](b"},
            },
        }
        for name, state in cases.items():
            with self.subTest(name=name):
                text = Page(self.page(name, state)).text
                self.assertIn("The question", text)
                self.assertIn("not been independently verified", text)
        kept = Page((self.runs / "nested" / "report.html").read_text(encoding="utf-8")).text
        for words in (
            "Kept topic",
            "Not answered Kept objection",
            "Kept title",
            "Kept question",
            "Status not recorded",
            "(file date)",
        ):
            self.assertIn(words, kept)
        odd = Page((self.runs / "odd-text" / "report.html").read_text(encoding="utf-8")).text
        self.assertIn("odd text next", odd)
        render_index(self.runs)
        self.assertNotIn(
            "Could not be read",
            (self.runs / "index.html").read_text(encoding="utf-8"),
        )

    def test_index_lists_runs_newest_first_and_names_unreadable_folders(self) -> None:
        middle = full_state()
        middle["configuration"]["prompt"] = (
            "Middle question " + "with a very long first line " * 8 + "\nsecond line of prompt"
        )
        newest = {
            "status": "blocked",
            "started_at": "2026-12-09T12:00:00+00:00",
            "configuration": {"prompt": "Newest question"},
            "coordinator": {"summary": "Newest summary. Second sentence. Third sentence."},
        }
        self.save("b-middle", middle)
        self.save("a-newest", newest)
        oldest = self.save(
            "c oldest",
            {"status": "running", "configuration": {"prompt": "Oldest question"}},
        )
        os.utime(oldest / "state.json", (1_700_000_000, 1_700_000_000))
        self.save("broken-json", "{not json")
        self.save("broken-list", "[1, 2]")
        (self.runs / "no-state").mkdir()
        (self.runs / "loose-file.txt").write_text("synthetic", encoding="utf-8")

        index = render_index(self.runs)
        self.assertEqual(index, self.runs / "index.html")
        page = Page(index.read_text(encoding="utf-8"))
        self.assertEqual(
            page.links,
            ["a-newest/report.html", "b-middle/report.html", "c%20oldest/report.html"],
        )
        for folder in ("a-newest", "b-middle", "c oldest"):
            self.assertTrue((self.runs / folder / "report.html").is_file())
        for folder in ("broken-json", "broken-list", "no-state"):
            self.assertFalse((self.runs / folder / "report.html").exists())
        expected = [
            "Decision log",
            "Stopped by an error",
            "Dec 2026",
            "a-newest",
            "Newest question",
            "Draft answer (not accepted): Newest summary. Second sentence.",
            "Finished",
            "Dec 2026",
            "Reasoning: medium",
            "b-middle",
            "Middle question",
            "Decision: Keep recent prices in memory. Refresh them every five seconds.",
            "Shared or per-server cache Chosen: Per-server first",
            "Refresh timing Chosen: Jittered refresh",
            "Not finished",
            "2023",
            "(file date)",
            "c oldest",
            "Oldest question",
            "Could not be read",
            "broken-json",
            "broken-list",
        ]
        position = 0
        for words in expected:
            found = page.text.find(words, position)
            self.assertGreaterEqual(found, 0, f"{words!r} is missing or out of order")
            position = found + len(words)
        for absent in ("Third sentence", "second line of prompt", "no-state", "loose-file"):
            self.assertNotIn(absent, page.text)
        question_match = re.search(r"Middle question[^\u2026]*\u2026", page.text)
        assert question_match is not None
        self.assertLessEqual(len(question_match.group(0)), 121)

        decisions = (self.runs / "decisions.md").read_text(encoding="utf-8")
        marks = [
            decisions.index(words)
            for words in (
                "# Decision log",
                "Newest question",
                "  - Status: Stopped by an error",
                "  - Draft answer (not accepted): Newest summary. Second sentence.",
                "](a-newest/report.md)",
                "Middle question",
                "  - Status: Finished",
                "  - Reasoning level: medium",
                "  - Decision: Keep recent prices in memory. Refresh them every five seconds.",
                "  - Disagreed on: Shared or per-server cache",
                "    - Chosen: Per-server first",
                "](b-middle/report.md)",
                "Oldest question",
                "  - Status: Not finished",
                "](c%20oldest/report.md)",
                "## Could not be read",
                "- broken-json",
                "- broken-list",
            )
        ]
        self.assertEqual(marks, sorted(marks))
        self.assertNotIn("Third sentence", decisions)
        self.assertNotIn("no-state", decisions)

    def test_rendering_twice_gives_byte_identical_files_without_leftovers(self) -> None:
        self.save("one", full_state())
        self.save("two", {"status": "running"})
        self.save("bad", "{")
        render_index(self.runs)
        names = ("index.html", "decisions.md", "one/report.html", "two/report.html")
        first = {name: (self.runs / name).read_bytes() for name in names}
        files = sorted(path.relative_to(self.runs).as_posix() for path in self.runs.rglob("*"))
        render_index(self.runs)
        self.assertEqual({name: (self.runs / name).read_bytes() for name in names}, first)
        self.assertEqual(
            sorted(path.relative_to(self.runs).as_posix() for path in self.runs.rglob("*")),
            files,
        )
        self.assertFalse(list(self.runs.rglob("*.tmp")))
        for content in first.values():
            self.assertNotIn(b"\r", content)
            self.assertFalse(content.startswith(b"\xef\xbb\xbf"))
            self.assertTrue(content.endswith(b"\n"))

    def test_main_prints_the_index_path_and_opens_a_browser_only_when_asked(self) -> None:
        self.save("one", full_state())
        index = (self.runs / "index.html").resolve()
        for extra, opened in (([], []), (["--open"], [index.as_uri()])):
            output = io.StringIO()
            with (
                contextlib.redirect_stdout(output),
                patch.object(view.webbrowser, "open") as browser,
            ):
                rc = view.main(["--runs-root", str(self.runs), *extra])
            self.assertEqual(0, rc)
            self.assertEqual(output.getvalue().strip(), str(index))
            self.assertEqual([call.args[0] for call in browser.call_args_list], opened)
            self.assertTrue(index.is_file())
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            view.main(["--runs-root", str(self.runs / "missing")])

    def test_render_run_shows_citation_verification_and_usage_summary(self) -> None:
        from ai_council.source_pack import build_context_pack

        repo_dir = tempfile.TemporaryDirectory(prefix="council-view-repo-")
        self.addCleanup(repo_dir.cleanup)
        repo = Path(repo_dir.name)
        (repo / "src.py").write_text("alpha = 1\nbeta = 2\n", encoding="utf-8")
        run_dir = self.runs / "cited-run"
        run_dir.mkdir(parents=True)
        manifest = build_context_pack(repo, run_dir, ["src.py"], ("analyst", "critic", "practical"))
        (run_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

        state = full_state()
        state["snapshot_sha256"] = manifest["snapshot_sha256"]
        state["operations"] = {
            "1-analyst": {
                "status": "done",
                "duration_ms": 1500,
                "usage": {"input_tokens": 120, "output_tokens": 30, "total_tokens": 150},
            }
        }
        state["coordinator"]["recommendations"][0]["evidence"] = [
            {"path": "src.py", "start_line": 1, "end_line": 1, "quote": "alpha = 1"}
        ]
        (run_dir / "state.json").write_text(json.dumps(state), encoding="utf-8")

        html_text = render_run(run_dir).read_text(encoding="utf-8")
        page = Page(html_text)
        self.assertIn("Exact citation", page.text)
        self.assertIn("Citations verified against snapshot: 1 exact", page.text)
        self.assertIn("Usage & cost estimate", page.text)
        self.assertIn("150 (120 in / 30 out)", page.text)
