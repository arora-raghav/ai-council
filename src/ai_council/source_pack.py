"""Bounded explicit text snapshots with exact grounding.

Only explicitly selected files are read. No source is imported or executed.
Callers must use a private run directory without concurrent filesystem writers.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
from pathlib import Path, PurePosixPath

MAX_TOTAL_BYTES = 8_000_000  # Complete sources + all packs + manifest, not per file.
MAX_EVIDENCE_LINES = 40
MAX_CONTEXT_PACK_UTF16_UNITS = 60_000  # Leave space for peer findings and prompts.
CONTEXT_SNAPSHOT_FORMAT = "explicit-text-context-v1"
CONTEXT_EXTENSIONS = frozenset({
    ".py", ".md", ".txt", ".json", ".yaml", ".yml", ".toml", ".sql",
    ".js", ".jsx", ".ts", ".tsx", ".sh", ".ps1", ".html", ".css", ".xml",
    ".java", ".cs", ".go", ".rs", ".c", ".h", ".cpp", ".rst", ".tf",
    ".rb", ".php", ".swift", ".kt", ".kts", ".scala", ".lua", ".dart", ".ex", ".exs",
    ".vue", ".svelte", ".scss", ".mjs", ".cjs", ".cc", ".hpp", ".bash", ".proto", ".graphql",
})
CONTEXT_FILENAMES = frozenset({"Dockerfile", "Makefile"})


class SourcePackError(ValueError):
    """Unsafe input, incomplete coverage, or an exceeded output budget."""


def _relative_context_path(value: object) -> str:
    """Screen explicit engineering-text names; this is not secret detection."""
    if (not isinstance(value, str) or not value
            or re.search(r'[\x00-\x1f\x7f<>:"\\|?*\[\]{}]', value)):
        raise SourcePackError("Expected a canonical root-relative text path without globs or ADS")
    path = PurePosixPath(value)
    if (path.is_absolute() or str(path) != value or ".." in path.parts
            or any(part.endswith((".", " ")) or part.startswith(" ") for part in path.parts)):
        raise SourcePackError("Unsafe root-relative text path")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise SourcePackError("Context paths must be UTF-8 text") from None
    for part in path.parts:
        name = part.casefold()
        if re.fullmatch(r"con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³]|conin\$|conout\$",
                        name.split(".", 1)[0].rstrip(" ")):
            raise SourcePackError("Windows device paths are not permitted")
        if (name.startswith(".env") or name in {".ssh", ".aws", ".azure", ".kube"}
                or re.search(r"(?:^|[._ -])(?:credentials?|secrets?|passwords?|tokens?|"
                             r"api[._ -]?keys?|private[._ -]?keys?|id_rsa|id_ed25519)"
                             r"(?:$|[._ -])", name)):
            raise SourcePackError("Credential-looking context paths are not permitted")
        if re.search(r"(?:^|[._ -])(?:exports?|dumps?|records|payroll)(?:$|[._ -])", name):
            raise SourcePackError("Data-export-looking context paths are not permitted")
    if (path.suffix.casefold() in {".json", ".txt", ".xml", ".sql", ".yaml", ".yml"}
            and re.search(r"(?:^|[._ -])(?:customers?|accounts?|transactions?|employees?|hr)"
                          r"(?:$|[._ -])", path.stem.casefold())):
        raise SourcePackError("Data-export-looking context paths are not permitted")
    if path.suffix.casefold() not in CONTEXT_EXTENSIONS and path.name not in CONTEXT_FILENAMES:
        raise SourcePackError("Context path must use an approved engineering-text extension or filename")
    return value


def _context_paths(values: object) -> list[str]:
    if not isinstance(values, list):
        raise SourcePackError("Context paths must be an explicit list")
    paths = [_relative_context_path(value) for value in values]
    if len(paths) != len({path.casefold() for path in paths}):
        raise SourcePackError("Context paths must be unique (including case-insensitive aliases)")
    return paths


def _is_os_symlink_prefix(part: Path) -> bool:
    """Return True for POSIX OS-managed root/temp mount aliases (e.g. macOS /var -> private/var)."""
    if os.name == "nt":
        return False
    if len(part.parts) == 2:
        return True
    temp_root = Path(os.path.abspath(tempfile.gettempdir()))
    return part in temp_root.parents


def _check_link_info(info: os.stat_result, *, allow_posix_symlink: bool = False) -> None:
    if getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
        raise SourcePackError("Symbolic links and reparse points are not permitted")
    if stat.S_ISLNK(info.st_mode) and not allow_posix_symlink:
        raise SourcePackError("Symbolic links and reparse points are not permitted")


def _no_links(path: Path) -> None:
    """Reject symlinks and Windows reparse points, skipping POSIX OS-level mount aliases."""
    for part in reversed((path, *path.parents)):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        allow_os = os.name != "nt" and part != path and _is_os_symlink_prefix(part)
        _check_link_info(info, allow_posix_symlink=allow_os)


def _no_links_relative(base: Path, target: Path) -> None:
    """Reject symlinks/reparse points between base and target and verify realpath containment."""
    try:
        rel = target.relative_to(base)
    except ValueError:
        raise SourcePackError("Path escaped its allowed directory") from None
    current = base
    for part in (None, *rel.parts):
        current = current if part is None else current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            continue
        _check_link_info(info, allow_posix_symlink=False)
    resolved_base = Path(os.path.realpath(base))
    resolved_target = Path(os.path.realpath(target))
    if not resolved_target.is_relative_to(resolved_base):
        raise SourcePackError("Symbolic links and reparse points are not permitted")


def _absolute_path(value: Path) -> Path:
    path = Path(value)
    if ".." in path.parts:
        raise SourcePackError("Parent traversal is not permitted")
    path = path.absolute()
    _no_links(path)
    return path


def _read_source(path: Path, limit: int) -> bytes:
    _no_links(path)
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode):
        raise SourcePackError("Source must be a regular file")
    if before.st_size > limit:
        raise SourcePackError("Total size budget exceeded")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if (not stat.S_ISREG(opened.st_mode)
                or (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino)):
            raise SourcePackError("Source changed during snapshot capture")
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise SourcePackError("Total size budget exceeded")
    return raw


def _source_lines(raw: bytes) -> list[str]:
    # Unlike str.splitlines(), this does not count Unicode separators inside
    # Python string literals as extra physical lines. Preserve all other text.
    text = raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    return lines


def _check_context_destination(dest: Path) -> None:
    # Destinations beneath the root are safe because selection is explicit.
    _no_links(dest)
    if dest.exists() and (not dest.is_dir() or next(dest.iterdir(), None) is not None):
        raise SourcePackError("Destination must be new or an empty directory")


def _render_context_pack(role: str, sources: dict[str, bytes]) -> str:
    sections = [f"EXPLICIT TEXT CONTEXT PACK: {role}\n",
                "Numbers before | are original one-based physical file lines.\n\n"]
    if not sources:
        sections.append("No context files selected (prompt-only task).\n")
    units = sum(len(section.encode("utf-16-le")) // 2 for section in sections)
    for number, (relative, raw) in enumerate(sources.items(), 1):
        lines = _source_lines(raw)
        span = f":L1-L{len(lines)}" if lines else " (empty file; 0 lines)"
        heading = f"CONTEXT FILE {number:03d}: {relative}{span}\n"
        units += len(heading.encode("utf-16-le")) // 2 + 1  # Final blank line.
        sections.append(heading)
        for index, line in enumerate(lines, 1):
            numbered = f"{index:6d} | {line}\n"
            units += len(numbered.encode("utf-16-le")) // 2
            if units > MAX_CONTEXT_PACK_UTF16_UNITS:
                raise SourcePackError(f"{role} pack exceeds {MAX_CONTEXT_PACK_UTF16_UNITS:,} UTF-16 units; "
                                      "select fewer or smaller context files")
            sections.append(numbered)
        sections.append("\n")
    if units > MAX_CONTEXT_PACK_UTF16_UNITS:
        raise SourcePackError(f"{role} pack exceeds {MAX_CONTEXT_PACK_UTF16_UNITS:,} UTF-16 units; "
                              "select fewer or smaller context files")
    return "".join(sections)


def build_context_pack(root: Path, dest: Path, paths: list[str],
                       roles: tuple[str, ...]) -> dict:
    """Snapshot only selected UTF-8 engineering text for exactly three roles.

    All validation and output budgeting precede destination creation. Paths keep
    caller order in context_paths and packs; the snapshot hash uses sorted paths,
    the domain tag b'amp-explicit-text-context-v1\\0', and
    8-byte big-endian path/content length framing. Original file bytes are copied
    unchanged; numbered lines and citations share BOM/newline handling.

    No imports, execution, Git inspection or recursive file discovery occur.
    Name screening is not content-based secret or record detection: callers must
    select non-secret code/docs, never credentials or business/HR data exports.
    Nonempty selections must include nonblank text for an exact citation;
    an empty selection remains a supported prompt-only task.
    Use a private destination without concurrent filesystem writers.
    """
    selected = _context_paths(paths)  # Validate every name before opening any file.
    if (not isinstance(roles, tuple) or len(roles) != 3
            or any(not isinstance(role, str)
                   or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", role) for role in roles)
            or len({role.casefold() for role in roles}) != 3):
        raise SourcePackError("Exactly three unique safe specialist role names are required")
    root, dest = _absolute_path(root), _absolute_path(dest)
    if not root.is_dir():
        raise SourcePackError("Context root must be an existing directory")
    _check_context_destination(dest)
    sources, files, total = {}, {}, 0
    has_citable_text = False
    for relative in selected:
        target = root / relative
        _no_links_relative(root, target)
        try:
            raw = _read_source(target, MAX_TOTAL_BYTES - total)
        except OSError:
            raise SourcePackError(f"Context source is missing or unreadable: {relative}") from None
        try:
            lines = _source_lines(raw)
        except UnicodeError:
            raise SourcePackError(f"Context source is not UTF-8 text: {relative}") from None
        if re.search(rb"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", raw):
            raise SourcePackError(f"Binary/control-byte context inputs are not permitted: {relative}")
        has_citable_text = has_citable_text or any(line.strip() for line in lines)
        sources[relative] = raw
        total += len(raw)
        files[relative] = {"sha256": hashlib.sha256(raw).hexdigest(), "line_count": len(lines)}
    if selected and not has_citable_text:
        raise SourcePackError("Selected context files must contain nonblank citable text")
    digest = hashlib.sha256(b"amp-explicit-text-context-v1\0")
    for relative, raw in sorted(sources.items()):
        encoded = relative.encode("utf-8")
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
        digest.update(len(raw).to_bytes(8, "big"))
        digest.update(raw)
    outputs = {f"source/{path}": raw for path, raw in sources.items()}
    packs = {}
    for index, role in enumerate(roles, 1):
        packs[role] = f"{index:02d}-{role}.txt"
        outputs[packs[role]] = _render_context_pack(role, sources).encode("utf-8")
    manifest = {
        "snapshot_sha256": digest.hexdigest(), "source_root": "source", "files": files,
        "packs": packs, "snapshot_format": CONTEXT_SNAPSHOT_FORMAT, "context_paths": selected,
    }
    outputs["manifest.json"] = (json.dumps(manifest, indent=2, sort_keys=True,
                                          ensure_ascii=True) + "\n").encode("utf-8")
    if sum(map(len, outputs.values())) > MAX_TOTAL_BYTES:
        raise SourcePackError("Total size budget exceeded (sources, packs and manifest)")
    _check_context_destination(dest)
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "source").mkdir(exist_ok=True)
    for relative, raw in outputs.items():
        target = dest / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        _no_links_relative(dest, target)
        with target.open("xb") as stream:
            stream.write(raw)
    return manifest


def validate_evidence(manifest: dict, run_dir: Path, evidence: dict) -> list[str]:
    """Ground one citation against immutable copied bytes, not its hypothesis.

    The caller must retain the builder's return value as the trusted manifest;
    a replaced manifest plus replaced files cannot establish independent trust.
    Empty list means valid grounding, not that a claim is correct.
    """
    if not isinstance(manifest, dict) or not isinstance(evidence, dict):
        return ["Manifest and evidence must be objects"]
    files = manifest.get("files")
    try:
        if manifest.get("snapshot_format") != CONTEXT_SNAPSHOT_FORMAT:
            return [f"Evidence requires the {CONTEXT_SNAPSHOT_FORMAT} snapshot format"]
        approved = _context_paths(manifest.get("context_paths"))
        if not isinstance(files, dict) or set(approved) != set(files):
            return ["Context paths must match the manifest-listed files"]
        relative = _relative_context_path(evidence.get("path"))
    except SourcePackError as exc:
        return [str(exc)]
    if relative not in files:
        return ["Evidence path is not an approved manifest-listed source file"]
    if manifest.get("source_root") != "source":
        return ["Manifest source_root must be 'source'"]
    entry = files[relative]
    if (not isinstance(entry, dict) or not isinstance(entry.get("sha256"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", entry["sha256"])
            or type(entry.get("line_count")) is not int or entry["line_count"] < 0):
        return ["Manifest file entry has an invalid sha256 or line_count"]
    start, end, quote = (evidence.get("start_line"), evidence.get("end_line"),
                         evidence.get("quote"))
    errors = []
    if type(start) is not int or type(end) is not int:
        errors.append("Evidence line numbers must be integers (not booleans)")
    elif start < 1 or end < start or end > entry["line_count"]:
        errors.append("Evidence line range is outside the source file")
    elif end - start + 1 > MAX_EVIDENCE_LINES:
        errors.append(f"Evidence line span exceeds {MAX_EVIDENCE_LINES} lines")
    if not isinstance(quote, str) or not quote.strip():
        errors.append("Evidence quote must be a nonempty exact string")
    if errors:
        return errors
    try:
        root = _absolute_path(run_dir)
        source_target = root / "source" / relative
        _no_links_relative(root, source_target)
        raw = _read_source(source_target, MAX_TOTAL_BYTES)
        if hashlib.sha256(raw).hexdigest() != entry["sha256"]:
            return ["Snapshot source file is modified (sha256 mismatch)"]
        lines = _source_lines(raw)
    except (OSError, ValueError, UnicodeError):
        return ["Snapshot source file is missing, unsafe, unreadable, or not UTF-8"]
    if len(lines) != entry["line_count"]:
        return ["Snapshot line count differs from the manifest"]
    if quote not in "\n".join(lines[start - 1:end]):
        return ["Evidence quote is not an exact substring of the cited lines"]
    return []
