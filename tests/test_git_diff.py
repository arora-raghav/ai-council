"""Tests for read-only Git branch/PR and working-tree diff extraction."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import ai_council.git_diff as gd
import ai_council.source_pack as sp


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _init_repo(repo: Path) -> None:
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "council-test@example.com")
    _git(repo, "config", "user.name", "Council Test")


def _commit_file(repo: Path, rel_path: str, content: bytes | str, message: str) -> str:
    target = repo / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, str):
        target.write_text(content, encoding="utf-8")
    else:
        target.write_bytes(content)
    _git(repo, "add", rel_path)
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


class GitDiffTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix=".git-diff-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.roles = ("analyst", "critic", "practical")

    def test_branch_diff_against_main(self):
        _init_repo(self.repo)
        base_sha = _commit_file(self.repo, "src/app.py", "def greet():\n    return 'hello'\n", "init")
        _git(self.repo, "checkout", "-b", "feature/greeting")
        head_sha = _commit_file(
            self.repo,
            "src/app.py",
            "def greet(name: str = 'world'):\n    return f'hello {name}'\n",
            "parameterize greet",
        )
        _commit_file(self.repo, "docs/notes.md", "# Notes\nUpdated greeting API.\n", "add notes")
        head_sha = _git(self.repo, "rev-parse", "HEAD")

        review = gd.collect_git_review(self.repo, base="main", head="HEAD")
        self.assertEqual(review["base"], "main")
        self.assertEqual(review["head"], "HEAD")
        self.assertEqual(review["base_sha"], base_sha)
        self.assertEqual(review["head_sha"], head_sha)
        self.assertEqual(review["merge_base_sha"], base_sha)
        self.assertEqual(review["included_files"], ["docs/notes.md", "src/app.py"])
        self.assertEqual(review["skipped_files"], [])
        self.assertFalse(review["diff_truncated"])
        self.assertIn("def greet(name: str = 'world'):", review["diff_text"])
        self.assertIn("Updated greeting API.", review["diff_text"])

    def test_commit_range_and_pr_checkout_diff(self):
        _init_repo(self.repo)
        c1 = _commit_file(self.repo, "README.md", "# Demo\n", "c1")
        _commit_file(self.repo, "src/core.py", "VALUE = 1\n", "c2")
        _git(self.repo, "checkout", "-b", "pr-branch")
        c3 = _commit_file(self.repo, "src/core.py", "VALUE = 2\n", "c3")
        _git(self.repo, "checkout", "main")
        _commit_file(self.repo, "docs/main_only.md", "Main branch doc\n", "c4 on main")
        _git(self.repo, "checkout", "pr-branch")

        # Three-dot comparison against main must only include pr-branch's changes (src/core.py),
        # not unrelated commits on main (docs/main_only.md).
        review = gd.collect_git_review(self.repo, base="main", head="pr-branch")
        self.assertEqual(review["included_files"], ["src/core.py"])
        self.assertEqual(review["head_sha"], c3)
        self.assertNotEqual(review["merge_base_sha"], review["base_sha"])

        # Explicit commit SHA range also works.
        sha_review = gd.collect_git_review(self.repo, base=c1, head=c3)
        self.assertEqual(sha_review["base_sha"], c1)
        self.assertEqual(sha_review["head_sha"], c3)
        self.assertEqual(sha_review["included_files"], ["src/core.py"])

    def test_worktree_diff_includes_staged_unstaged_and_untracked(self):
        _init_repo(self.repo)
        head_sha = _commit_file(self.repo, "src/main.py", "x = 1\n", "init")
        (self.repo / "src/main.py").write_text("x = 2\n", encoding="utf-8")
        (self.repo / "src/untracked.py").write_text("y = 3\n", encoding="utf-8")

        review = gd.collect_git_review(self.repo, base=None)
        self.assertEqual(review["base"], "WORKTREE")
        self.assertEqual(review["head"], "HEAD")
        self.assertEqual(review["head_sha"], head_sha)
        self.assertEqual(sorted(review["included_files"]), ["src/main.py", "src/untracked.py"])
        self.assertIn("+x = 2", review["diff_text"])

    def test_skips_binary_secrets_deleted_symlinks_and_unsupported_with_reasons(self):
        _init_repo(self.repo)
        _commit_file(self.repo, "keep.py", "ok = True\n", "init keep")
        _commit_file(self.repo, "to_delete.py", "gone = True\n", "init delete")
        _git(self.repo, "checkout", "-b", "topic")

        # Deleted file
        (self.repo / "to_delete.py").unlink()
        _git(self.repo, "rm", "to_delete.py")

        # Valid file
        (self.repo / "valid.py").write_text("answer = 42\n", encoding="utf-8")
        # Secret-named files
        (self.repo / ".env").write_text("SECRET=123\n", encoding="utf-8")
        (self.repo / "secrets.json").write_text('{"token": "abc"}\n', encoding="utf-8")
        # Unsupported extension
        (self.repo / "notes.csv").write_text("a,b\n1,2\n", encoding="utf-8")
        # Binary file
        (self.repo / "blob.bin").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x01\x02")
        # Symlink (if supported by OS)
        has_symlink = False
        try:
            (self.repo / "alias.py").symlink_to(self.repo / "valid.py")
            _git(self.repo, "add", "alias.py")
            has_symlink = True
        except OSError:
            pass

        _git(self.repo, "add", "valid.py", ".env", "secrets.json", "notes.csv", "blob.bin")
        _git(self.repo, "commit", "-m", "mixed changes")

        review = gd.collect_git_review(self.repo, base="main", head="topic")
        self.assertEqual(review["included_files"], ["valid.py"])
        self.assertTrue(review["has_binary_diff"])

        skipped_by_path = {item["path"]: item["reason"] for item in review["skipped_files"]}
        self.assertIn("to_delete.py", skipped_by_path)
        self.assertIn("deleted", skipped_by_path["to_delete.py"].lower())
        self.assertIn(".env", skipped_by_path)
        self.assertIn("Credential-looking", skipped_by_path[".env"])
        self.assertIn("secrets.json", skipped_by_path)
        self.assertIn("Credential-looking", skipped_by_path["secrets.json"])
        self.assertIn("notes.csv", skipped_by_path)
        self.assertIn("approved engineering-text", skipped_by_path["notes.csv"])
        self.assertIn("blob.bin", skipped_by_path)
        self.assertEqual(skipped_by_path["blob.bin"], "binary file")
        if has_symlink:
            self.assertIn("alias.py", skipped_by_path)
            self.assertIn("Symbolic links", skipped_by_path["alias.py"])

    def test_large_diff_is_truncated_cleanly(self):
        _init_repo(self.repo)
        _commit_file(self.repo, "big.py", "line_0 = 0\n", "init")
        _git(self.repo, "checkout", "-b", "large")
        body = "".join(f"line_{i} = {i}\n" for i in range(400))
        _commit_file(self.repo, "big.py", body, "big update")

        review = gd.collect_git_review(self.repo, base="main", head="large", max_diff_bytes=500)
        self.assertTrue(review["diff_truncated"])
        self.assertIn("[TRUNCATED:", review["diff_text"])
        self.assertLessEqual(len(review["diff_text"].encode("utf-8")), 500)

    def test_rejects_option_injection_and_unsafe_refs(self):
        _init_repo(self.repo)
        _commit_file(self.repo, "a.py", "x = 1\n", "init")

        bad_refs = (
            "",
            "--exec=touch /tmp/pwn",
            "-p",
            "--output=/tmp/evil",
            "main..HEAD",
            "main\nHEAD",
            "main HEAD",
            "main@{0}",
            "heads/bad.lock",
        )
        for bad in bad_refs:
            with self.subTest(bad=bad):
                with self.assertRaises(gd.GitDiffError):
                    gd.collect_git_review(self.repo, base=bad, head="HEAD")
                with self.assertRaises(gd.GitDiffError):
                    gd.collect_git_review(self.repo, base="main", head=bad)

    def test_rejects_non_git_dir_missing_git_and_empty_diff(self):
        non_git = self.root / "plain"
        non_git.mkdir()
        with self.assertRaisesRegex(gd.GitDiffError, "not inside a Git working tree"):
            gd.collect_git_review(non_git, base="main")

        _init_repo(self.repo)
        _commit_file(self.repo, "a.py", "x = 1\n", "init")
        with self.assertRaisesRegex(gd.GitDiffError, "No changes found"):
            gd.collect_git_review(self.repo, base="main", head="HEAD")

        with (
            patch.object(gd.subprocess, "run", side_effect=FileNotFoundError),
            self.assertRaisesRegex(gd.GitDiffError, "not found"),
        ):
            gd.collect_git_review(self.repo, base="main")

    def test_build_git_context_pack_produces_valid_manifest_and_respects_budget(self):
        _init_repo(self.repo)
        _commit_file(self.repo, "src/mod.py", "def run():\n    return 1\n", "init")
        _git(self.repo, "checkout", "-b", "feat")
        _commit_file(self.repo, "src/mod.py", "def run():\n    return 2\n", "update mod")
        _commit_file(self.repo, "docs/guide.md", "# Guide\nRead me.\n", "add guide")

        run_dir = self.root / "runs" / "git-review-1"
        manifest, review = gd.build_git_context_pack(
            self.repo,
            run_dir,
            self.roles,
            base="main",
            head="feat",
        )
        self.assertEqual(manifest["snapshot_format"], sp.CONTEXT_SNAPSHOT_FORMAT)
        self.assertEqual(manifest["source_root"], "source")
        self.assertEqual(set(manifest["files"]), {"docs/guide.md", "src/mod.py"})
        self.assertEqual(set(manifest["packs"]), set(self.roles))
        self.assertEqual(
            json.loads((run_dir / "manifest.json").read_text(encoding="utf-8")),
            manifest,
        )
        self.assertEqual(
            sp.validate_evidence(
                manifest,
                run_dir,
                {"path": "src/mod.py", "start_line": 2, "end_line": 2, "quote": "return 2"},
            ),
            [],
        )
        self.assertEqual(review["included_files"], ["docs/guide.md", "src/mod.py"])

    def test_build_git_context_pack_caps_files_exceeding_utf16_budget(self):
        _init_repo(self.repo)
        _commit_file(self.repo, "small.py", "x = 1\n", "init")
        _git(self.repo, "checkout", "-b", "oversize")
        _commit_file(self.repo, "small.py", "x = 2\n", "small change")
        # Exceeds 60,000 UTF-16 units by itself
        _commit_file(self.repo, "huge.txt", "a" * 65_000 + "\n", "huge file")

        run_dir = self.root / "runs" / "git-review-budget"
        manifest, review = gd.build_git_context_pack(
            self.repo,
            run_dir,
            self.roles,
            base="main",
            head="oversize",
        )
        self.assertEqual(manifest["context_paths"], ["small.py"])
        self.assertEqual(review["included_files"], ["small.py"])
        skipped = {item["path"]: item["reason"] for item in review["skipped_files"]}
        self.assertIn("huge.txt", skipped)
        self.assertIn("UTF-16 unit pack budget", skipped["huge.txt"])

    def test_uses_only_readonly_git_commands(self):
        _init_repo(self.repo)
        _commit_file(self.repo, "a.py", "x = 1\n", "init")
        _git(self.repo, "checkout", "-b", "feat")
        _commit_file(self.repo, "a.py", "x = 2\n", "edit")

        seen_subcommands: list[str] = []
        real_run = subprocess.run

        def spy_run(cmd, *args, **kwargs):
            if isinstance(cmd, list) and cmd and cmd[0] == "git":
                seen_subcommands.append(cmd[1])
            return real_run(cmd, *args, **kwargs)

        with patch.object(gd.subprocess, "run", side_effect=spy_run):
            gd.collect_git_review(self.repo, base="main", head="feat")

        self.assertTrue(seen_subcommands)
        self.assertTrue(
            set(seen_subcommands).issubset({"rev-parse", "diff", "ls-files", "ls-tree", "cat-file", "merge-base"}),
            f"Unexpected git subcommands: {seen_subcommands}",
        )


if __name__ == "__main__":
    unittest.main()
