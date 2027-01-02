"""Packaging metadata and version consistency tests."""

from __future__ import annotations

import re
import tomllib
import unittest
from pathlib import Path

import yaml

import ai_council
from ai_council import cli

REPO_ROOT = Path(__file__).resolve().parent.parent


class PackagingTests(unittest.TestCase):
    def test_pyproject_metadata_and_version_match_package(self) -> None:
        data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        project = data["project"]
        self.assertEqual(project["name"], "ai-council-cli")
        self.assertEqual(project["version"], ai_council.__version__)
        self.assertEqual(project["version"], "0.3.0")
        self.assertEqual(project["scripts"]["ai-council"], "ai_council.cli:main")
        self.assertEqual(project["scripts"]["ai-council-cli"], "ai_council.cli:main")
        self.assertIn("Repository", project["urls"])
        self.assertTrue(project["classifiers"])

    def test_readme_does_not_instruct_bare_pip_or_uvx_ai_council(self) -> None:
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("pip install ai-council-cli", readme)
        self.assertIn("uvx ai-council-cli", readme)

        svg = (REPO_ROOT / "docs" / "assets" / "social-preview.svg").read_text(encoding="utf-8")
        self.assertIn("pip install ai-council-cli", svg)

        forbidden_patterns = (
            r"\bpip install ai-council\b(?!-cli)",
            r'pip install ["\']?ai-council\[amp\]',
            r"\buvx ai-council\b(?!-cli)",
        )
        docs_to_check = (
            REPO_ROOT / "README.md",
            REPO_ROOT / "docs" / "architecture.md",
            REPO_ROOT / "docs" / "assets" / "social-preview.svg",
        )
        for doc_path in docs_to_check:
            content = doc_path.read_text(encoding="utf-8")
            for pattern in forbidden_patterns:
                self.assertIsNone(
                    re.search(pattern, content),
                    f"{doc_path.relative_to(REPO_ROOT)} matched forbidden pattern {pattern!r}",
                )

    def test_readme_documents_portable_shell_completions(self) -> None:
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn('eval "$(ai-council completions bash)"', readme)
        self.assertIn('eval "$(ai-council completions zsh)"', readme)
        self.assertIn("ai-council-cli.fish", readme)
        self.assertNotIn("source <(ai-council completions", readme)

    def test_cli_help_references_ai_council_cli_amp(self) -> None:
        help_text = cli._build_run_parser().format_help()
        self.assertIn("ai-council-cli[amp]", help_text)
        self.assertNotIn("ai-council[amp]", help_text)

    def test_publish_workflow_uses_trusted_publishing_and_smoke_checks(self) -> None:
        workflow_text = (REPO_ROOT / ".github" / "workflows" / "publish.yml").read_text(encoding="utf-8")
        workflow = yaml.safe_load(workflow_text)

        self.assertEqual(workflow.get("permissions"), {"contents": "read"})

        jobs = workflow.get("jobs", {})
        self.assertIn("build", jobs)
        self.assertIn("publish", jobs)

        build_job = jobs["build"]
        build_runs = "\n".join(str(step.get("run", "")) for step in build_job.get("steps", []))
        self.assertIn('pip install -e ".[dev]"', build_runs)
        self.assertIn("ruff check src tests", build_runs)
        self.assertIn("pytest -v", build_runs)
        self.assertIn("twine check dist/*", build_runs)
        self.assertIn("ai-council --version", build_runs)
        self.assertIn("ai-council-cli --version", build_runs)

        publish_job = jobs["publish"]
        self.assertEqual(publish_job.get("permissions"), {"id-token": "write"})
        self.assertEqual(publish_job.get("environment", {}).get("name"), "pypi")
        publish_uses = [step.get("uses") for step in publish_job.get("steps", [])]
        self.assertIn("pypa/gh-action-pypi-publish@release/v1", publish_uses)
