"""Independent citation verification against immutable snapshot files in a run directory."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from .source_pack import (
    CONTEXT_SNAPSHOT_FORMAT,
    MAX_EVIDENCE_LINES,
    MAX_TOTAL_BYTES,
    SourcePackError,
    _absolute_path,
    _context_paths,
    _no_links_relative,
    _read_source,
    _relative_context_path,
    _source_lines,
)

STATUS_EXACT = "exact"
STATUS_APPROXIMATE = "approximate"
STATUS_MISSING = "missing"
STATUS_STALE = "stale"
STATUS_INVALID = "invalid"

CITATION_STATUSES = (
    STATUS_EXACT,
    STATUS_APPROXIMATE,
    STATUS_MISSING,
    STATUS_STALE,
    STATUS_INVALID,
)

_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_UNSAFE_TEXT_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\ud800-\udfff]")


def _sanitize_text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = value.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    return _UNSAFE_TEXT_RE.sub("", cleaned).strip()


def _result(
    status: str,
    *,
    path: str = "",
    start_line: int | None = None,
    end_line: int | None = None,
    reason: str = "",
    matched_lines: list[int] | None = None,
) -> dict:
    return {
        "status": status,
        "valid": status == STATUS_EXACT,
        "path": _sanitize_text(path),
        "start_line": start_line,
        "end_line": end_line,
        "reason": _sanitize_text(reason),
        "matched_lines": matched_lines,
    }


def _validate_manifest(manifest: object) -> tuple[dict | None, str]:
    if not isinstance(manifest, dict):
        return None, "Manifest must be an object"
    if manifest.get("snapshot_format") != CONTEXT_SNAPSHOT_FORMAT:
        return None, f"Evidence requires the {CONTEXT_SNAPSHOT_FORMAT} snapshot format"
    if manifest.get("source_root") != "source":
        return None, "Manifest source_root must be 'source'"
    snapshot_sha = manifest.get("snapshot_sha256")
    if not isinstance(snapshot_sha, str) or not _SHA256_RE.fullmatch(snapshot_sha):
        return None, "Manifest snapshot_sha256 is missing or invalid"
    try:
        approved = _context_paths(manifest.get("context_paths"))
    except SourcePackError as exc:
        return None, str(exc)
    files = manifest.get("files")
    if not isinstance(files, dict) or set(approved) != set(files):
        return None, "Context paths must match the manifest-listed files"
    return manifest, ""


def _load_manifest(run_dir: Path) -> tuple[dict | None, str]:
    try:
        root = _absolute_path(run_dir)
        manifest_path = root / "manifest.json"
        _no_links_relative(root, manifest_path)
        raw = _read_source(manifest_path, MAX_TOTAL_BYTES)
    except (SourcePackError, OSError) as exc:
        return None, f"Manifest is missing, unsafe, or unreadable: {exc}"
    try:
        parsed = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeError, json.JSONDecodeError, RecursionError):
        return None, "Manifest file is not valid UTF-8 JSON"
    return _validate_manifest(parsed)


def _parse_evidence(evidence: object) -> tuple[dict | None, dict | None]:
    """Validate evidence structure, safety, and types; return (parsed, invalid_result)."""
    if not isinstance(evidence, dict):
        return None, _result(STATUS_INVALID, reason="Evidence must be an object")

    raw_path = evidence.get("path")
    safe_path = _sanitize_text(raw_path)
    raw_start = evidence.get("start_line")
    raw_end = evidence.get("end_line")
    start = raw_start if type(raw_start) is int else None
    end = raw_end if type(raw_end) is int else None

    if not isinstance(raw_path, str) or not raw_path.strip():
        return None, _result(
            STATUS_INVALID,
            path=safe_path,
            start_line=start,
            end_line=end,
            reason="Evidence path must be a nonempty string",
        )
    if _UNSAFE_TEXT_RE.search(raw_path):
        return None, _result(
            STATUS_INVALID,
            path=safe_path,
            start_line=start,
            end_line=end,
            reason="Evidence path contains unsafe control or directionality characters",
        )
    try:
        relative = _relative_context_path(raw_path)
    except SourcePackError as exc:
        return None, _result(
            STATUS_INVALID,
            path=safe_path,
            start_line=start,
            end_line=end,
            reason=str(exc),
        )

    if start is None or end is None:
        return None, _result(
            STATUS_INVALID,
            path=relative,
            start_line=start,
            end_line=end,
            reason="Evidence line numbers must be integers (not booleans)",
        )
    if end < start:
        return None, _result(
            STATUS_INVALID,
            path=relative,
            start_line=start,
            end_line=end,
            reason="Evidence end_line must be >= start_line",
        )
    if end - start + 1 > MAX_EVIDENCE_LINES:
        return None, _result(
            STATUS_INVALID,
            path=relative,
            start_line=start,
            end_line=end,
            reason=f"Evidence line span exceeds {MAX_EVIDENCE_LINES} lines",
        )

    quote = evidence.get("quote")
    if not isinstance(quote, str) or not quote.strip():
        return None, _result(
            STATUS_INVALID,
            path=relative,
            start_line=start,
            end_line=end,
            reason="Evidence quote must be a nonempty exact string",
        )
    if _UNSAFE_TEXT_RE.search(quote):
        return None, _result(
            STATUS_INVALID,
            path=relative,
            start_line=start,
            end_line=end,
            reason="Evidence quote contains unsafe control or directionality characters",
        )

    return {"path": relative, "start_line": start, "end_line": end, "quote": quote}, None


def verify_citation(
    manifest: dict,
    run_dir: Path,
    evidence: object,
    *,
    snapshot_sha256: str | None = None,
) -> dict:
    """Verify one evidence citation solely against the snapshot under ``run_dir/source/``."""
    parsed, error_result = _parse_evidence(evidence)
    if error_result is not None or parsed is None:
        return error_result  # type: ignore[return-value]

    relative = parsed["path"]
    start = parsed["start_line"]
    end = parsed["end_line"]
    quote = parsed["quote"]

    valid_manifest, manifest_error = _validate_manifest(manifest)
    if valid_manifest is None:
        return _result(
            STATUS_INVALID,
            path=relative,
            start_line=start,
            end_line=end,
            reason=manifest_error,
        )

    try:
        root = _absolute_path(Path(run_dir))
        source_root = root / "source"
        _no_links_relative(root, source_root)
    except (SourcePackError, OSError) as exc:
        return _result(
            STATUS_INVALID,
            path=relative,
            start_line=start,
            end_line=end,
            reason=f"Snapshot directory is unsafe or invalid: {exc}",
        )

    files = valid_manifest["files"]
    if relative not in files:
        # Still verify no symlinked parent components exist for the plausible path inside source/.
        try:
            _no_links_relative(root, source_root / relative)
        except SourcePackError as exc:
            return _result(
                STATUS_INVALID,
                path=relative,
                start_line=start,
                end_line=end,
                reason=str(exc),
            )
        if snapshot_sha256 is not None and snapshot_sha256 != valid_manifest["snapshot_sha256"]:
            return _result(
                STATUS_STALE,
                path=relative,
                start_line=start,
                end_line=end,
                reason="State snapshot_sha256 mismatches manifest",
            )
        return _result(
            STATUS_MISSING,
            path=relative,
            start_line=start,
            end_line=end,
            reason="Evidence path is not in the snapshot manifest",
        )

    entry = files[relative]
    if (
        not isinstance(entry, dict)
        or not isinstance(entry.get("sha256"), str)
        or not _SHA256_RE.fullmatch(entry["sha256"])
        or type(entry.get("line_count")) is not int
        or entry["line_count"] < 0
    ):
        return _result(
            STATUS_INVALID,
            path=relative,
            start_line=start,
            end_line=end,
            reason="Manifest file entry has an invalid sha256 or line_count",
        )

    source_target = source_root / relative
    try:
        _no_links_relative(root, source_target)
        raw = _read_source(source_target, MAX_TOTAL_BYTES)
    except SourcePackError as exc:
        message = str(exc)
        if "Symbolic links" in message or "reparse" in message or "escaped" in message:
            return _result(
                STATUS_INVALID,
                path=relative,
                start_line=start,
                end_line=end,
                reason=message,
            )
        return _result(
            STATUS_MISSING,
            path=relative,
            start_line=start,
            end_line=end,
            reason=f"Snapshot source file is unreadable: {message}",
        )
    except OSError:
        return _result(
            STATUS_MISSING,
            path=relative,
            start_line=start,
            end_line=end,
            reason="Snapshot source file is missing or unreadable",
        )

    try:
        lines = _source_lines(raw)
    except UnicodeError:
        return _result(
            STATUS_MISSING,
            path=relative,
            start_line=start,
            end_line=end,
            reason="Snapshot source file is not valid UTF-8",
        )

    if snapshot_sha256 is not None and snapshot_sha256 != valid_manifest["snapshot_sha256"]:
        return _result(
            STATUS_STALE,
            path=relative,
            start_line=start,
            end_line=end,
            reason="State snapshot_sha256 mismatches manifest",
        )

    if hashlib.sha256(raw).hexdigest() != entry["sha256"]:
        return _result(
            STATUS_STALE,
            path=relative,
            start_line=start,
            end_line=end,
            reason="Snapshot source file sha256 mismatches manifest",
        )
    if len(lines) != entry["line_count"]:
        return _result(
            STATUS_STALE,
            path=relative,
            start_line=start,
            end_line=end,
            reason="Snapshot source file line_count mismatches manifest",
        )

    if start < 1 or end > entry["line_count"]:
        return _result(
            STATUS_MISSING,
            path=relative,
            start_line=start,
            end_line=end,
            reason="Evidence line range is outside the source file",
        )

    cited_text = "\n".join(lines[start - 1 : end])
    if quote in cited_text:
        return _result(
            STATUS_EXACT,
            path=relative,
            start_line=start,
            end_line=end,
            reason="Exact substring match in cited lines",
        )

    norm_quote = " ".join(quote.split())
    norm_cited = " ".join(cited_text.split())
    if norm_quote and norm_quote in norm_cited:
        return _result(
            STATUS_APPROXIMATE,
            path=relative,
            start_line=start,
            end_line=end,
            reason="Quote matches cited lines after whitespace normalization",
        )

    full_text = "\n".join(lines)
    match_offset = full_text.find(quote)
    if match_offset != -1:
        match_start = full_text.count("\n", 0, match_offset) + 1
        match_end = match_start + quote.rstrip("\n").count("\n")
        return _result(
            STATUS_APPROXIMATE,
            path=relative,
            start_line=start,
            end_line=end,
            reason=f"Exact quote found at lines {match_start}-{match_end} instead of {start}-{end}",
            matched_lines=[match_start, match_end],
        )

    return _result(
        STATUS_MISSING,
        path=relative,
        start_line=start,
        end_line=end,
        reason="Evidence quote was not found in the snapshot file",
    )


def verify_state_citations(
    run_dir: Path,
    state: dict,
    manifest: dict | None = None,
    *,
    include_findings: bool = True,
) -> dict:
    """Verify all citations in ``state`` against ``manifest`` (or ``run_dir/manifest.json``)."""
    state_dict = state if isinstance(state, dict) else {}
    run_path = Path(run_dir)

    if manifest is None:
        loaded_manifest, manifest_error = _load_manifest(run_path)
    else:
        loaded_manifest, manifest_error = _validate_manifest(manifest)

    state_snapshot_sha256: str | None = None
    if "snapshot_sha256" in state_dict and state_dict["snapshot_sha256"] is not None:
        raw_sha = state_dict["snapshot_sha256"]
        state_snapshot_sha256 = raw_sha if isinstance(raw_sha, str) else ""

    summary = {
        "total": 0,
        "exact": 0,
        "approximate": 0,
        "missing": 0,
        "stale": 0,
        "invalid": 0,
    }

    def _verify_one(evidence: object) -> dict:
        if loaded_manifest is None:
            _, error_result = _parse_evidence(evidence)
            if error_result is not None:
                res = error_result
            else:
                raw_ev = evidence if isinstance(evidence, dict) else {}
                raw_start = raw_ev.get("start_line")
                raw_end = raw_ev.get("end_line")
                res = _result(
                    STATUS_INVALID,
                    path=_sanitize_text(raw_ev.get("path")),
                    start_line=raw_start if type(raw_start) is int else None,
                    end_line=raw_end if type(raw_end) is int else None,
                    reason=manifest_error or "Manifest is missing or invalid",
                )
        else:
            res = verify_citation(
                loaded_manifest,
                run_path,
                evidence,
                snapshot_sha256=state_snapshot_sha256,
            )
        summary["total"] += 1
        summary[res["status"]] += 1
        return res

    coordinator = state_dict.get("coordinator")
    raw_recommendations = (
        coordinator.get("recommendations")
        if isinstance(coordinator, dict) and isinstance(coordinator.get("recommendations"), list)
        else []
    )
    recommendations_results: list[list[dict]] = []
    for item in raw_recommendations:
        if isinstance(item, dict) and isinstance(item.get("evidence"), list):
            recommendations_results.append([_verify_one(ev) for ev in item["evidence"]])
        else:
            recommendations_results.append([])

    findings_results: dict[str, list[dict]] = {}
    if include_findings:
        latest_findings: dict[str, list] = {}
        iterations = state_dict.get("iterations")
        if isinstance(iterations, list):
            for iter_idx, iteration in enumerate(iterations):
                if not isinstance(iteration, dict):
                    continue
                analyses = iteration.get("analyses")
                if not isinstance(analyses, dict):
                    continue
                for role, analysis in analyses.items():
                    if not isinstance(analysis, dict):
                        continue
                    findings = analysis.get("findings")
                    if not isinstance(findings, list):
                        continue
                    for finding_idx, finding in enumerate(findings):
                        if not isinstance(finding, dict):
                            continue
                        raw_id = finding.get("id")
                        finding_id = (
                            _sanitize_text(raw_id)
                            if isinstance(raw_id, str) and _sanitize_text(raw_id)
                            else f"iter-{iter_idx}-{_sanitize_text(role) or 'role'}-{finding_idx}"
                        )
                        evidence_list = finding.get("evidence")
                        latest_findings[finding_id] = (
                            evidence_list if isinstance(evidence_list, list) else []
                        )
        for finding_id, evidence_list in latest_findings.items():
            findings_results[finding_id] = [_verify_one(ev) for ev in evidence_list]

    return {
        "verified_at_snapshot": loaded_manifest["snapshot_sha256"] if loaded_manifest is not None else "",
        "summary": summary,
        "recommendations": recommendations_results,
        "findings": findings_results,
    }
