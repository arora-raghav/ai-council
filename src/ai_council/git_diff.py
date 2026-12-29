"""Read-only Git branch/PR and working-tree diff snapshot extraction."""

from __future__ import annotations

import os
import re
import stat
import subprocess
import tempfile
from pathlib import Path

from .config import _secret_named
from .source_pack import (
    MAX_CONTEXT_PACK_UTF16_UNITS,
    MAX_TOTAL_BYTES,
    SourcePackError,
    _absolute_path,
    _no_links_relative,
    _read_source,
    _relative_context_path,
    _render_context_pack,
    _source_lines,
    build_context_pack,
)

GIT_TIMEOUT_SECONDS = 30
DEFAULT_MAX_DIFF_BYTES = 200_000
DEFAULT_PACK_MAX_DIFF_BYTES = 120_000

_REF_CONTROL_OR_SPACE = re.compile(r"[\x00-\x20\x7f]")
_REF_FORBIDDEN = re.compile(r"[~^:?*\[\]\\]|\.\.|@\{")
_BINARY_DIFF_LINE = re.compile(r"^(?:Binary files .+ differ|GIT binary patch)$", re.MULTILINE)
_BINARY_BYTES = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_MAX_EXCLUDE_CHARS = 20_000  # Windows caps a whole command line near 32,000 characters.
_DIFF = ("diff", "--no-ext-diff", "--no-textconv", "--no-color", "--relative")
_SAFE_CONTROL_SANITIZE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class GitDiffError(SourcePackError):
    """Read-only Git inspection failed; the message is safe to display."""


def _validate_ref(value: object, *, label: str = "Git ref") -> str:
    if not isinstance(value, str) or not value:
        raise GitDiffError(f"{label} must be a non-empty string")
    if value.startswith("-"):
        raise GitDiffError(f"{label} must not start with '-'")
    if _REF_CONTROL_OR_SPACE.search(value):
        raise GitDiffError(f"{label} contains control characters or whitespace")
    if _REF_FORBIDDEN.search(value) or "//" in value:
        raise GitDiffError(f"{label} contains unsafe git ref syntax")
    if value.startswith("/") or value.endswith(("/", ".", ".lock")):
        raise GitDiffError(f"{label} has an invalid git ref boundary")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise GitDiffError(f"{label} must be valid UTF-8") from None
    return value


def _run_git(repo_root: Path, args: list[str], *, timeout: int = GIT_TIMEOUT_SECONDS) -> bytes:
    cmd = ["git", *args]
    try:
        result = subprocess.run(
            cmd,
            cwd=repo_root,
            capture_output=True,
            text=False,
            check=False,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
    except FileNotFoundError:
        raise GitDiffError("Git executable was not found on PATH") from None
    except subprocess.TimeoutExpired:
        raise GitDiffError(f"Git command timed out after {timeout}s") from None
    except OSError as exc:
        raise GitDiffError(f"Failed to invoke git: {exc}") from None
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        detail = _SAFE_CONTROL_SANITIZE.sub(" ", detail)[:240]
        raise GitDiffError(f"Git command failed: {detail or f'exit code {result.returncode}'}")
    return result.stdout


def _try_git(repo_root: Path, args: list[str], *, timeout: int = GIT_TIMEOUT_SECONDS) -> tuple[int, bytes, bytes]:
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=repo_root,
            capture_output=True,
            text=False,
            check=False,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
    except FileNotFoundError:
        raise GitDiffError("Git executable was not found on PATH") from None
    except subprocess.TimeoutExpired:
        raise GitDiffError(f"Git command timed out after {timeout}s") from None
    except OSError as exc:
        raise GitDiffError(f"Failed to invoke git: {exc}") from None
    return result.returncode, result.stdout, result.stderr


def _ensure_worktree(repo_root: Path) -> Path:
    resolved = _absolute_path(repo_root)
    if not resolved.is_dir():
        raise GitDiffError(f"Repository path is not an existing directory: {repo_root}")
    rc, out, _ = _try_git(resolved, ["rev-parse", "--is-inside-work-tree"])
    if rc != 0 or out.strip() != b"true":
        raise GitDiffError(f"Path is not inside a Git working tree: {repo_root}")
    top_out = _run_git(resolved, ["rev-parse", "--show-toplevel"])
    top_str = top_out.decode("utf-8", errors="surrogateescape").rstrip("\r\n")
    try:
        top_real = Path(os.path.realpath(top_str))
        root_real = Path(os.path.realpath(resolved))
    except OSError as exc:
        raise GitDiffError(f"Failed to resolve Git repository root: {exc}") from None
    if top_real != root_real and not root_real.is_relative_to(top_real):
        raise GitDiffError("Git top-level does not match the requested repository path")
    return resolved


def _resolve_commit(repo_root: Path, ref: str, *, label: str) -> str:
    validated = _validate_ref(ref, label=label)
    rc, out, err = _try_git(repo_root, ["rev-parse", "--verify", "--end-of-options", f"{validated}^{{commit}}"])
    if rc != 0:
        detail = err.decode("utf-8", errors="replace").strip()
        detail = _SAFE_CONTROL_SANITIZE.sub(" ", detail)[:200]
        raise GitDiffError(f"Invalid {label} '{validated}': {detail or 'unknown revision'}")
    return out.decode("ascii").strip()


def _has_head_commit(repo_root: Path) -> bool:
    rc, _, _ = _try_git(repo_root, ["rev-parse", "--verify", "--end-of-options", "HEAD^{commit}"])
    return rc == 0


def _decode_git_path(raw: bytes) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise GitDiffError("Changed path is not valid UTF-8") from None


def _parse_name_status_z(raw: bytes) -> list[dict[str, str]]:
    if not raw:
        return []
    tokens = raw.split(b"\x00")
    if tokens and tokens[-1] == b"":
        tokens.pop()
    entries: list[dict[str, str]] = []
    idx = 0
    while idx < len(tokens):
        status_token = tokens[idx].decode("ascii", errors="replace")
        idx += 1
        if not status_token:
            continue
        code = status_token[0]
        if code in {"R", "C"}:
            if idx + 1 >= len(tokens):
                raise GitDiffError("Malformed git diff --name-status -z output")
            old_path = _decode_git_path(tokens[idx])
            new_path = _decode_git_path(tokens[idx + 1])
            idx += 2
            entries.append({"status": status_token, "path": new_path, "old_path": old_path})
        else:
            if idx >= len(tokens):
                raise GitDiffError("Malformed git diff --name-status -z output")
            path = _decode_git_path(tokens[idx])
            idx += 1
            entries.append({"status": status_token, "path": path})
    return entries


def _parse_numstat_z(raw: bytes) -> set[str]:
    """Return paths reported as binary (`-\\t-\\t<path>`) by git diff --numstat -z."""
    binary_paths: set[str] = set()
    if not raw:
        return binary_paths
    tokens = raw.split(b"\x00")
    if tokens and tokens[-1] == b"":
        tokens.pop()
    idx = 0
    while idx < len(tokens):
        entry = tokens[idx]
        idx += 1
        if not entry:
            continue
        parts = entry.split(b"\t", 2)
        if len(parts) != 3:
            continue
        added, deleted, path_bytes = parts
        if path_bytes == b"":
            # Rename record in -z numstat: `added\tdeleted\t\0old\0new`
            if idx + 1 >= len(tokens):
                break
            path_bytes = tokens[idx + 1]
            idx += 2
        if added == b"-" and deleted == b"-":
            binary_paths.add(path_bytes.decode("utf-8", errors="replace"))
    return binary_paths


def _sanitize_and_truncate_diff(raw_diff: bytes, max_diff_bytes: int) -> tuple[str, bool, bool]:
    if max_diff_bytes < 1:
        raise GitDiffError("max_diff_bytes must be a positive integer")
    text = raw_diff.decode("utf-8", errors="replace")
    text = _SAFE_CONTROL_SANITIZE.sub("", text)
    has_binary_marker = bool(_BINARY_DIFF_LINE.search(text))
    encoded = text.encode("utf-8")
    total_bytes = len(encoded)
    if total_bytes <= max_diff_bytes:
        return text, False, has_binary_marker
    notice = f"\n[TRUNCATED: diff output {total_bytes} bytes exceeded max_diff_bytes={max_diff_bytes}]\n"
    notice_bytes = len(notice.encode("utf-8"))
    keep = max(0, max_diff_bytes - notice_bytes)
    prefix = encoded[:keep].decode("utf-8", errors="ignore")
    last_nl = prefix.rfind("\n")
    if last_nl > 0:
        prefix = prefix[: last_nl + 1]
    return prefix + notice, True, has_binary_marker


def _classify_changed_file(
    repo_root: Path,
    rel_path: str,
    status: str,
    binary_paths: set[str],
) -> tuple[bool, str | None]:
    """Return (include, skip_reason)."""
    status_code = status[0] if status else ""
    if status_code == "D":
        return False, "deleted in diff"
    if rel_path in binary_paths:
        return False, "binary file"
    try:
        validated = _relative_context_path(rel_path)
    except SourcePackError as exc:
        return False, str(exc)

    target = repo_root / validated
    try:
        _no_links_relative(repo_root, target)
    except SourcePackError as exc:
        return False, str(exc)

    try:
        info = target.lstat()
    except FileNotFoundError:
        return False, "file missing on disk"
    except OSError as exc:
        return False, f"unreadable file ({exc})"

    if stat.S_ISLNK(info.st_mode):
        return False, "symbolic link"
    if not stat.S_ISREG(info.st_mode):
        return False, "not a regular file"
    if info.st_size > MAX_TOTAL_BYTES:
        return False, f"exceeds MAX_TOTAL_BYTES ({MAX_TOTAL_BYTES})"

    try:
        raw = _read_source(target, MAX_TOTAL_BYTES)
    except SourcePackError as exc:
        return False, str(exc)
    except OSError as exc:
        return False, f"unreadable file ({exc})"
    return _classify_text(raw)


def _classify_text(raw: bytes) -> tuple[bool, str | None]:
    try:
        lines = _source_lines(raw)
    except UnicodeError:
        return False, "not valid UTF-8 text"
    if _BINARY_BYTES.search(raw):
        return False, "binary or control bytes detected"
    if not any(line.strip() for line in lines):
        return False, "empty or whitespace-only file"
    return True, None


def _sendable_path(path: str) -> bool:
    """Whether a changed path passes the same name screening as a context file."""
    try:
        _relative_context_path(path)
    except SourcePackError:
        return False
    return not _secret_named(Path(path))


def _patch(repo_root: Path, args: list[str], entries: list[dict[str, str]]) -> bytes:
    """The patch text without any file that context screening refuses.

    Skipping a credential file from the snapshot is worthless if its changed
    lines still reach the model providers through the patch.
    """
    refused = sorted(
        {
            path
            for entry in entries
            for path in (entry["path"], entry.get("old_path"))
            if path is not None and not _sendable_path(path)
        }
    )
    if not refused:
        return _run_git(repo_root, [*_DIFF, *args, "--"])
    if sum(len(path) + 24 for path in refused) > _MAX_EXCLUDE_CHARS:
        return b"[patch omitted: too many changed files failed context screening]\n"
    excludes = [f":(exclude,literal){path}" for path in refused]
    return _run_git(repo_root, [*_DIFF, *args, "--", ".", *excludes])


def _untracked(repo_root: Path) -> list[str]:
    raw = _run_git(repo_root, ["ls-files", "--others", "--exclude-standard", "-z"])
    return [_decode_git_path(token) for token in raw.split(b"\x00") if token]


def _commit_tree(repo_root: Path, commit: str) -> dict[str, tuple[str, str, int]]:
    """Map each path under ``repo_root`` in ``commit`` to its (mode, blob id, size)."""
    tree: dict[str, tuple[str, str, int]] = {}
    for record in _run_git(repo_root, ["ls-tree", "-r", "-l", "-z", commit]).split(b"\x00"):
        meta, tab, path = record.partition(b"\t")
        fields = meta.decode("ascii", errors="replace").split()
        if tab and len(fields) == 4 and fields[1] == "blob":
            tree[path.decode("utf-8", errors="replace")] = (fields[0], fields[2], int(fields[3]))
    return tree


def _read_blob(repo_root: Path, blob: str) -> bytes:
    return _run_git(repo_root, ["cat-file", "blob", blob])


def _classify_committed_file(
    repo_root: Path,
    rel_path: str,
    status: str,
    binary_paths: set[str],
    tree: dict[str, tuple[str, str, int]],
) -> tuple[bool, str | None]:
    """Like ``_classify_changed_file``, for the reviewed commit instead of the working tree."""
    if status.startswith("D"):
        return False, "deleted in diff"
    if rel_path in binary_paths:
        return False, "binary file"
    try:
        _relative_context_path(rel_path)
    except SourcePackError as exc:
        return False, str(exc)
    if rel_path not in tree:
        return False, "not a file in the reviewed commit"
    mode, blob, size = tree[rel_path]
    if mode == "120000":
        return False, "Symbolic links and reparse points are not permitted"
    if size > MAX_TOTAL_BYTES:
        return False, f"exceeds MAX_TOTAL_BYTES ({MAX_TOTAL_BYTES})"
    return _classify_text(_read_blob(repo_root, blob))


def _collect_worktree_diff(
    repo_root: Path,
    *,
    head: str,
    max_diff_bytes: int,
) -> tuple[str, str, str, list[dict[str, str]], set[str], bytes]:
    has_head = _has_head_commit(repo_root)
    if has_head:
        head_sha = _resolve_commit(repo_root, head, label="head")
        # Compare working tree + index against validated head ref
        ns_raw = _run_git(
            repo_root,
            [*_DIFF, "--name-status", "-z", head_sha, "--"],
        )
        num_raw = _run_git(
            repo_root,
            [*_DIFF, "--no-renames", "--numstat", "-z", head_sha, "--"],
        )
        entries = _parse_name_status_z(ns_raw)
        diff_raw = _patch(repo_root, [head_sha], entries)
        binary_paths = _parse_numstat_z(num_raw)

        # Include untracked non-ignored files when reviewing current working tree against HEAD
        if head == "HEAD":
            known = {entry["path"] for entry in entries}
            entries += [{"status": "??", "path": p} for p in _untracked(repo_root) if p not in known]
        return head_sha, head_sha, head_sha, entries, binary_paths, diff_raw

    # Unborn repository (no commits yet): inspect staged changes + untracked files
    ns_raw = _run_git(repo_root, [*_DIFF, "--cached", "--name-status", "-z"])
    num_raw = _run_git(
        repo_root,
        [*_DIFF, "--cached", "--no-renames", "--numstat", "-z"],
    )
    entries = _parse_name_status_z(ns_raw)
    diff_raw = _patch(repo_root, ["--cached"], entries)
    binary_paths = _parse_numstat_z(num_raw)
    known = {entry["path"] for entry in entries}
    entries += [{"status": "??", "path": p} for p in _untracked(repo_root) if p not in known]
    return "", "", "", entries, binary_paths, diff_raw


def collect_git_review(
    repo_root: Path,
    *,
    base: str | None = None,
    head: str = "HEAD",
    max_diff_bytes: int = DEFAULT_MAX_DIFF_BYTES,
) -> dict:
    """Collect a read-only Git diff review summary and safe context-file classification."""
    if type(max_diff_bytes) is not int or max_diff_bytes < 1:
        raise GitDiffError("max_diff_bytes must be a positive integer")
    resolved_root = _ensure_worktree(repo_root)
    # A base..head review reads the head commit, which need not be what is checked out.
    tree: dict[str, tuple[str, str, int]] | None = None

    if base is None or base == "WORKTREE":
        base_label = "WORKTREE"
        head_label = _validate_ref(head, label="head")
        base_sha, head_sha, merge_base_sha, entries, binary_paths, diff_raw = _collect_worktree_diff(
            resolved_root,
            head=head_label,
            max_diff_bytes=max_diff_bytes,
        )
    else:
        base_label = _validate_ref(base, label="base")
        head_label = _validate_ref(head, label="head")
        base_sha = _resolve_commit(resolved_root, base_label, label="base")
        head_sha = _resolve_commit(resolved_root, head_label, label="head")

        mb_rc, mb_out, _ = _try_git(resolved_root, ["merge-base", base_sha, head_sha])
        if mb_rc == 0 and mb_out.strip():
            merge_base_sha = mb_out.decode("ascii").strip()
            diff_range = f"{base_sha}...{head_sha}"
        else:
            merge_base_sha = base_sha
            diff_range = f"{base_sha}..{head_sha}"

        ns_raw = _run_git(
            resolved_root,
            [*_DIFF, "--name-status", "-z", diff_range, "--"],
        )
        num_raw = _run_git(
            resolved_root,
            [*_DIFF, "--no-renames", "--numstat", "-z", diff_range, "--"],
        )
        entries = _parse_name_status_z(ns_raw)
        diff_raw = _patch(resolved_root, [diff_range], entries)
        binary_paths = _parse_numstat_z(num_raw)
        tree = _commit_tree(resolved_root, head_sha)

    if not entries and not diff_raw.strip():
        raise GitDiffError(f"No changes found for git diff ({base_label} -> {head_label})")

    diff_text, diff_truncated, has_binary_marker = _sanitize_and_truncate_diff(diff_raw, max_diff_bytes)

    included_files: list[str] = []
    skipped_files: list[dict[str, str]] = []
    seen_included: set[str] = set()

    for entry in entries:
        rel_path = entry["path"]
        status = entry["status"]
        include, reason = (
            _classify_changed_file(resolved_root, rel_path, status, binary_paths)
            if tree is None
            else _classify_committed_file(resolved_root, rel_path, status, binary_paths, tree)
        )
        if include:
            case_key = rel_path.casefold()
            if case_key in seen_included:
                skipped_files.append({
                    "path": rel_path,
                    "status": status,
                    "reason": "case-insensitive duplicate path",
                })
                continue
            seen_included.add(case_key)
            included_files.append(rel_path)
        else:
            skipped_files.append({
                "path": rel_path,
                "status": status,
                "reason": reason or "excluded",
            })

    return {
        "repo_root": str(resolved_root),
        "base": base_label,
        "head": head_label,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "merge_base_sha": merge_base_sha,
        "changed_files": entries,
        "included_files": included_files,
        "skipped_files": skipped_files,
        "diff_text": diff_text,
        "diff_truncated": diff_truncated,
        "has_binary_diff": has_binary_marker or bool(binary_paths),
    }


def _select_within_pack_budget(
    repo_root: Path,
    included_files: list[str],
    roles: tuple[str, ...],
) -> tuple[list[str], list[dict[str, str]]]:
    """Select as many included files as fit within build_context_pack UTF-16 and byte budgets."""
    selected: list[str] = []
    budget_skipped: list[dict[str, str]] = []
    sources: dict[str, bytes] = {}
    total_bytes = 0

    for rel_path in included_files:
        raw = _read_source(repo_root / rel_path, MAX_TOTAL_BYTES)
        candidate_total = total_bytes + len(raw)
        if candidate_total > MAX_TOTAL_BYTES // 2:
            budget_skipped.append({
                "path": rel_path,
                "status": "M",
                "reason": f"skipped to stay within total snapshot byte budget ({MAX_TOTAL_BYTES})",
            })
            continue

        candidate_sources = {**sources, rel_path: raw}
        fits = True
        try:
            for role in roles:
                _render_context_pack(role, candidate_sources)
        except SourcePackError:
            fits = False

        if not fits:
            budget_skipped.append({
                "path": rel_path,
                "status": "M",
                "reason": f"skipped to stay within {MAX_CONTEXT_PACK_UTF16_UNITS:,} UTF-16 unit pack budget",
            })
            continue

        sources[rel_path] = raw
        total_bytes = candidate_total
        selected.append(rel_path)

    return selected, budget_skipped


def build_git_context_pack(
    repo_root: Path,
    run_dir: Path,
    roles: tuple[str, ...],
    *,
    base: str | None = None,
    head: str = "HEAD",
    max_diff_bytes: int = DEFAULT_PACK_MAX_DIFF_BYTES,
) -> tuple[dict, dict]:
    """Collect a Git review and build a bounded explicit-text-context-v1 snapshot."""
    review = collect_git_review(
        repo_root,
        base=base,
        head=head,
        max_diff_bytes=max_diff_bytes,
    )
    repo = Path(review["repo_root"])
    with tempfile.TemporaryDirectory(prefix="ai-council-git-") as scratch:
        source_root = repo
        if review["base"] != "WORKTREE":
            source_root = Path(scratch)
            tree = _commit_tree(repo, review["head_sha"])
            for relative in review["included_files"]:
                target = source_root / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(_read_blob(repo, tree[relative][1]))
        selected_paths, budget_skipped = _select_within_pack_budget(
            source_root,
            review["included_files"],
            roles,
        )
        if budget_skipped:
            review = {
                **review,
                "included_files": selected_paths,
                "skipped_files": [*review["skipped_files"], *budget_skipped],
            }
        manifest = build_context_pack(source_root, run_dir, selected_paths, roles)
    return manifest, review
