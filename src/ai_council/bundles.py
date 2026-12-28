"""Shareable, privacy-preserving, integrity-verifiable council review bundles.

Exports a deterministic ``.zip`` archive from a run directory without altering
``state.json``, ``run.lock``, or ``manifest.json``. Never includes credentials,
API keys, raw ``base_url``/``amp_url`` endpoints, raw ``operations`` diagnostics,
or ``conversations``. Source snapshot files and prompt text are opt-in only and
explicitly disclosed in ``bundle-manifest.json``.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import os
import re
import stat
import tempfile
import zipfile
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from .config import DEFAULT_CONFIGURATION
from .ledger import _local_file
from .report_md import _clean, write_report
from .source_pack import (
    CONTEXT_SNAPSHOT_FORMAT,
    MAX_TOTAL_BYTES,
    SourcePackError,
    _absolute_path,
    _context_paths,
    _no_links,
    _no_links_relative,
    _read_source,
)

BUNDLE_FORMAT = "ai-council-bundle-v1"
REPORT_SCHEMA = "ai-council-report-v1"
BUNDLE_DOMAIN_TAG = b"ai-council-bundle-v1\0"
SNAPSHOT_DOMAIN_TAG = b"amp-explicit-text-context-v1\0"

MAX_JSON_BYTES = 4_000_000
MAX_BUNDLE_BYTES = 32_000_000
MAX_UNCOMPRESSED_BYTES = 32_000_000
MAX_ARCHIVE_ENTRIES = 2_000
MAX_SIGNER_LENGTH = 128

_HEX64 = re.compile(r"[0-9a-f]{64}\Z")
_FIXED_ZIP_DATE = (2026, 1, 1, 0, 0, 0)
_PROMPT_REDACTED_NOTE = "[Prompt omitted; export with include_prompt=True to include it.]"

_DISALLOWED_KEYS = frozenset({
    "amp_url",
    "api_key",
    "access_token",
    "auth_token",
    "authorization",
    "base_url",
    "blocked_reason",
    "conversations",
    "credential",
    "credentials",
    "diagnostic_turns",
    "env",
    "error_detail",
    "operations",
    "origin",
    "password",
    "passwd",
    "private_key",
    "recovery_attempts",
    "secret",
    "token",
})

_SECRET_TEXT_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._-]{8,}\b", re.IGNORECASE),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(
        r"\b(?:api[_-]?key|access[_-]?token|auth[_-]?token|secret|password)\s*[:=]\s*[^\s,;\"']{6,}",
        re.IGNORECASE,
    ),
)


class BundleError(ValueError):
    """Unsafe bundle input, missing required artifacts, or invalid export parameters."""


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _json_object(pairs: list[tuple[str, object]]) -> dict:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def _parse_json_dict(raw: bytes, label: str) -> dict:
    try:
        parsed = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_json_object)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise BundleError(f"{label} is not valid JSON: {exc}") from None
    if not isinstance(parsed, dict):
        raise BundleError(f"{label} must be a JSON object")
    return parsed


def _canonical_json_bytes(value: dict) -> bytes:
    return (json.dumps(value, indent=2, sort_keys=True, ensure_ascii=True) + "\n").encode("utf-8")


def _canonical_signing_payload(manifest_without_sig: dict) -> bytes:
    encoded = json.dumps(
        manifest_without_sig,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return BUNDLE_DOMAIN_TAG + encoded


def _scrub_text(value: str) -> str:
    cleaned = _clean(value)
    for pattern in _SECRET_TEXT_PATTERNS:
        cleaned = pattern.sub("[REDACTED]", cleaned)
    return cleaned


def _sanitize_value(value: object) -> object:
    if isinstance(value, str):
        return _scrub_text(value)
    if isinstance(value, list):
        return [_sanitize_value(item) for item in value]
    if isinstance(value, dict):
        sanitized: dict[str, object] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                continue
            folded = key.casefold()
            if folded in _DISALLOWED_KEYS or any(
                part in folded for part in ("api_key", "secret", "password", "credential", "token")
            ):
                continue
            sanitized[key] = _sanitize_value(item)
        return sanitized
    if isinstance(value, (bool, int, float)) or value is None:
        return value
    return str(value)


def _sanitize_configuration(raw_config: object, *, include_prompt: bool) -> dict:
    config = raw_config if isinstance(raw_config, dict) else copy.deepcopy(DEFAULT_CONFIGURATION)
    out: dict[str, object] = {
        "mode": _scrub_text(str(config.get("mode", "general"))) or "general",
    }
    if include_prompt:
        prompt_val = config.get("prompt", "")
        out["prompt"] = _scrub_text(prompt_val) if isinstance(prompt_val, str) else ""
    if isinstance(config.get("models"), dict):
        out["models"] = {
            str(role): _scrub_text(str(model))
            for role, model in config["models"].items()
            if isinstance(role, str) and isinstance(model, str)
        }
    if isinstance(config.get("roles"), dict):
        out["roles"] = {
            str(role): _scrub_text(str(text))
            for role, text in config["roles"].items()
            if isinstance(role, str) and isinstance(text, str)
        }
    if isinstance(config.get("context_files"), list):
        out["context_files"] = [
            _scrub_text(item) for item in config["context_files"] if isinstance(item, str)
        ]
    if isinstance(config.get("reasoning"), str):
        out["reasoning"] = _scrub_text(config["reasoning"])
    if isinstance(config.get("transport"), str):
        out["transport"] = _scrub_text(config["transport"])
    for helper in ("intake", "advocate", "explainer"):
        helper_val = config.get(helper)
        if isinstance(helper_val, dict):
            cleaned_helper: dict[str, str] = {}
            if isinstance(helper_val.get("model"), str):
                cleaned_helper["model"] = _scrub_text(helper_val["model"])
            if isinstance(helper_val.get("instructions"), str):
                cleaned_helper["instructions"] = _scrub_text(helper_val["instructions"])
            out[helper] = cleaned_helper
    return out


def _sanitize_intake(raw_intake: object, *, include_prompt: bool) -> dict | None:
    if not isinstance(raw_intake, dict):
        return None
    sanitized = _sanitize_value(raw_intake)
    if not isinstance(sanitized, dict):
        return None
    if not include_prompt and isinstance(sanitized.get("rounds"), list):
        for round_entry in sanitized["rounds"]:
            if isinstance(round_entry, dict) and isinstance(round_entry.get("answers"), list):
                for ans in round_entry["answers"]:
                    if isinstance(ans, dict) and ans.get("source") == "user" and "answer" in ans:
                        ans["answer"] = "[Redacted; export with include_prompt=True]"
    return sanitized


def _sanitize_follow_ups(raw_follow_ups: object, *, include_prompt: bool) -> list[dict] | None:
    if not isinstance(raw_follow_ups, list):
        return None
    items = _sanitize_value(raw_follow_ups)
    if not isinstance(items, list):
        return None
    cleaned: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        entry = dict(item)
        if not include_prompt and "question" in entry:
            entry["question"] = "[Redacted; export with include_prompt=True]"
        cleaned.append(entry)
    return cleaned


def _build_report_payload(state: dict, snapshot_sha256: str, *, include_prompt: bool) -> dict:
    operations = state.get("operations") if isinstance(state.get("operations"), dict) else {}
    iterations = state.get("iterations") if isinstance(state.get("iterations"), list) else []
    config = _sanitize_configuration(state.get("configuration"), include_prompt=include_prompt)
    payload: dict[str, object] = {
        "report_schema": REPORT_SCHEMA,
        "run_id": _scrub_text(str(state.get("run_id", ""))),
        "status": _scrub_text(str(state.get("status", "unknown"))) or "unknown",
        "snapshot_sha256": snapshot_sha256,
        "prompt_included": include_prompt,
        "models": config.get("models", {}),
        "counts": {
            "operations": len(operations),
            "iterations": len(iterations),
        },
        "verification_errors": _sanitize_value(state.get("verification_errors", [])),
    }
    if include_prompt:
        payload["prompt"] = config.get("prompt", "")
    for field in ("started_at", "finished_at"):
        if isinstance(state.get(field), str):
            payload[field] = _scrub_text(state[field])
    if isinstance(state.get("max_iterations"), int) and type(state["max_iterations"]) is int:
        payload["max_iterations"] = state["max_iterations"]
    for field in (
        "reasoning",
        "coordinator",
        "explainer",
        "disagreements",
        "disagreement_errors",
        "advocate",
        "objection_responses",
        "qualification_notes",
        "iterations",
    ):
        if field in state:
            payload[field] = _sanitize_value(state[field])
    intake = _sanitize_intake(state.get("intake"), include_prompt=include_prompt)
    if intake is not None:
        payload["intake"] = intake
    follow_ups = _sanitize_follow_ups(state.get("follow_ups"), include_prompt=include_prompt)
    if follow_ups is not None:
        payload["follow_ups"] = follow_ups
    return payload


def _build_state_metadata(state: dict, snapshot_sha256: str, *, include_prompt: bool) -> dict:
    operations = state.get("operations") if isinstance(state.get("operations"), dict) else {}
    iterations = state.get("iterations") if isinstance(state.get("iterations"), list) else []
    config = _sanitize_configuration(state.get("configuration"), include_prompt=include_prompt)
    threads = state.get("threads") if isinstance(state.get("threads"), dict) else {}
    meta: dict[str, object] = {
        "run_id": _scrub_text(str(state.get("run_id", ""))),
        "status": _scrub_text(str(state.get("status", "unknown"))) or "unknown",
        "snapshot_sha256": snapshot_sha256,
        "configuration": config,
        "models": config.get("models", {}),
        "threads": {
            str(role): _scrub_text(str(tid))
            for role, tid in threads.items()
            if isinstance(role, str) and isinstance(tid, str)
        },
        "counts": {
            "operations": len(operations),
            "iterations": len(iterations),
        },
    }
    for field in ("started_at", "finished_at"):
        if isinstance(state.get(field), str):
            meta[field] = _scrub_text(state[field])
    if isinstance(state.get("max_iterations"), int) and type(state["max_iterations"]) is int:
        meta["max_iterations"] = state["max_iterations"]
    if isinstance(state.get("reasoning"), dict):
        meta["reasoning"] = _sanitize_value(state["reasoning"])
    if isinstance(state.get("pack_hashes"), dict):
        meta["pack_hashes"] = _sanitize_value(state["pack_hashes"])
    return meta


def _render_sanitized_report_md(state: dict, snapshot_sha256: str, *, include_prompt: bool) -> bytes:
    config = _sanitize_configuration(state.get("configuration"), include_prompt=include_prompt)
    if not include_prompt:
        config["prompt"] = _PROMPT_REDACTED_NOTE
    report_state: dict[str, object] = {
        "status": _scrub_text(str(state.get("status", "unknown"))) or "unknown",
        "snapshot_sha256": snapshot_sha256,
        "configuration": config,
        "models": config.get("models", {}),
        "threads": _sanitize_value(state.get("threads", {})),
        "operations": {},
        "iterations": _sanitize_value(state.get("iterations", [])),
        "verification_errors": _sanitize_value(state.get("verification_errors", [])),
    }
    for field in (
        "reasoning",
        "coordinator",
        "explainer",
        "disagreements",
        "disagreement_errors",
        "advocate",
        "objection_responses",
        "qualification_notes",
    ):
        if field in state:
            report_state[field] = _sanitize_value(state[field])
    intake = _sanitize_intake(state.get("intake"), include_prompt=include_prompt)
    if intake is not None:
        report_state["intake"] = intake
    follow_ups = _sanitize_follow_ups(state.get("follow_ups"), include_prompt=include_prompt)
    if follow_ups is not None:
        report_state["follow_ups"] = follow_ups

    with tempfile.TemporaryDirectory(prefix=".bundle-report-") as tmp_dir:
        report_path = write_report(Path(tmp_dir), report_state, amp_url="")
        return report_path.read_bytes()


def _build_disclosures(
    *,
    include_sources: bool,
    include_prompt: bool,
    include_state_metadata: bool,
    signed: bool,
    signer: str,
) -> list[str]:
    disclosures = [
        "Source snapshot files are included in this bundle (opt-in)."
        if include_sources
        else "Source snapshot files are NOT included in this bundle (opt-in with include_sources=True).",
        "Task prompt text is included in this bundle (opt-in)."
        if include_prompt
        else "Task prompt text is redacted/omitted from this bundle (opt-in with include_prompt=True).",
        "Sanitized run state metadata is included; credentials, base_url, amp_url, raw operations diagnostics, and conversations are excluded."
        if include_state_metadata
        else "Run state metadata is omitted; credentials, base_url, amp_url, raw operations diagnostics, and conversations are excluded.",
        f"Bundle manifest is signed with HMAC-SHA256 (signer: {signer or 'unspecified'})."
        if signed
        else "Bundle manifest is unsigned.",
    ]
    return disclosures


def _read_run_json(run_dir: Path, filename: str) -> dict:
    target = _local_file(run_dir, filename, ".json")
    _no_links_relative(run_dir, target)
    try:
        raw = _read_source(target, MAX_JSON_BYTES)
    except (OSError, SourcePackError) as exc:
        raise BundleError(f"Could not read {filename} safely: {exc}") from None
    return _parse_json_dict(raw, filename)


def _compute_snapshot_digest(sources: dict[str, bytes]) -> str:
    digest = hashlib.sha256(SNAPSHOT_DOMAIN_TAG)
    for relative, raw in sorted(sources.items()):
        encoded = relative.encode("utf-8")
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
        digest.update(len(raw).to_bytes(8, "big"))
        digest.update(raw)
    return digest.hexdigest()


def _collect_sources(run_dir: Path, manifest: dict, expected_sha256: str) -> tuple[dict[str, bytes], dict]:
    if manifest.get("snapshot_format") != CONTEXT_SNAPSHOT_FORMAT:
        raise BundleError(f"Snapshot format must be {CONTEXT_SNAPSHOT_FORMAT}")
    if manifest.get("source_root") != "source":
        raise BundleError("Snapshot source_root must be 'source'")
    try:
        context_paths = _context_paths(manifest.get("context_paths"))
    except SourcePackError as exc:
        raise BundleError(str(exc)) from None
    files = manifest.get("files")
    if not isinstance(files, dict) or set(files) != set(context_paths):
        raise BundleError("Manifest context_paths must match listed snapshot files")

    source_root = run_dir / "source"
    if context_paths:
        _no_links_relative(run_dir, source_root)
        if not source_root.is_dir():
            raise BundleError("Snapshot source directory is missing")

    sources: dict[str, bytes] = {}
    clean_files: dict[str, dict[str, object]] = {}
    total_bytes = 0
    for relative in sorted(files):
        entry = files[relative]
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("sha256"), str)
            or not _HEX64.fullmatch(entry["sha256"])
            or type(entry.get("line_count")) is not int
            or entry["line_count"] < 0
        ):
            raise BundleError(f"Invalid manifest entry for {relative}")
        target = source_root / relative
        try:
            _no_links_relative(source_root, target)
            raw = _read_source(target, MAX_TOTAL_BYTES - total_bytes)
        except (OSError, SourcePackError) as exc:
            raise BundleError(f"Snapshot source {relative} is missing or unsafe: {exc}") from None
        if hashlib.sha256(raw).hexdigest() != entry["sha256"]:
            raise BundleError(f"Snapshot source {relative} failed SHA-256 verification")
        total_bytes += len(raw)
        sources[relative] = raw
        clean_files[relative] = {"sha256": entry["sha256"], "line_count": entry["line_count"]}

    computed_sha = _compute_snapshot_digest(sources)
    if computed_sha != expected_sha256:
        raise BundleError("Source snapshot SHA-256 does not match manifest/state")

    snapshot_meta = {
        "snapshot_format": CONTEXT_SNAPSHOT_FORMAT,
        "source_root": "source",
        "context_paths": list(context_paths),
        "files": clean_files,
    }
    return {f"source/{rel}": raw for rel, raw in sources.items()}, snapshot_meta


def export_bundle(
    run_dir: Path,
    output_path: Path,
    *,
    include_sources: bool = False,
    include_prompt: bool = False,
    include_state_metadata: bool = True,
    signing_key: str | None = None,
    signer: str | None = None,
    created_at: str | None = None,
) -> dict:
    """Export a deterministic, sanitized ``.zip`` review bundle from ``run_dir``.

    Does not acquire ``run.lock`` or modify any file inside ``run_dir``.
    """
    if signing_key is not None and (not isinstance(signing_key, str) or not signing_key):
        raise BundleError("signing_key must be a non-empty string when provided")
    if signer is not None and signing_key is None:
        raise BundleError("signer requires signing_key")
    resolved_signer = ""
    if signer is not None:
        if not isinstance(signer, str):
            raise BundleError("signer must be a string")
        resolved_signer = _clean(signer)
        if len(resolved_signer) > MAX_SIGNER_LENGTH:
            raise BundleError(f"signer exceeds {MAX_SIGNER_LENGTH} characters")

    if created_at is not None and (not isinstance(created_at, str) or not created_at.strip()):
        raise BundleError("created_at must be a non-empty ISO-8601 string")
    resolved_created_at = _clean(created_at) if created_at is not None else _now()

    try:
        resolved_run_dir = _absolute_path(Path(run_dir))
        resolved_output = _absolute_path(Path(output_path))
    except SourcePackError as exc:
        raise BundleError(str(exc)) from None

    if not resolved_run_dir.is_dir():
        raise BundleError("run_dir must be an existing directory")
    if resolved_output.exists() and resolved_output.is_dir():
        raise BundleError("output_path must be a file path, not a directory")
    if resolved_output.is_relative_to(resolved_run_dir):
        rel_out = resolved_output.relative_to(resolved_run_dir)
        if rel_out.parts and (
            rel_out.parts[0] == "source"
            or rel_out.as_posix() in {"state.json", "manifest.json", "run.lock", "report.md"}
        ):
            raise BundleError("output_path must not overwrite run_dir state, lock, or snapshot files")

    state = _read_run_json(resolved_run_dir, "state.json")
    manifest_file = _local_file(resolved_run_dir, "manifest.json", ".json")
    run_manifest: dict | None = None
    if manifest_file.exists():
        run_manifest = _read_run_json(resolved_run_dir, "manifest.json")
    elif include_sources:
        raise BundleError("manifest.json is required in run_dir when include_sources=True")

    snapshot_sha = state.get("snapshot_sha256")
    manifest_sha = run_manifest.get("snapshot_sha256") if run_manifest is not None else None
    if snapshot_sha and manifest_sha and snapshot_sha != manifest_sha:
        raise BundleError("state.json and manifest.json disagree on snapshot_sha256")
    resolved_snapshot_sha = snapshot_sha or manifest_sha or ""
    if not isinstance(resolved_snapshot_sha, str) or not _HEX64.fullmatch(resolved_snapshot_sha):
        raise BundleError("Valid 64-hex snapshot_sha256 is required in state.json or manifest.json")

    artifacts_raw: dict[str, bytes] = {
        "report.json": _canonical_json_bytes(
            _build_report_payload(state, resolved_snapshot_sha, include_prompt=include_prompt)
        ),
        "report.md": _render_sanitized_report_md(
            state, resolved_snapshot_sha, include_prompt=include_prompt
        ),
    }
    if include_state_metadata:
        artifacts_raw["state-metadata.json"] = _canonical_json_bytes(
            _build_state_metadata(state, resolved_snapshot_sha, include_prompt=include_prompt)
        )

    snapshot_meta: dict | None = None
    if include_sources:
        assert run_manifest is not None
        source_bytes, snapshot_meta = _collect_sources(
            resolved_run_dir, run_manifest, resolved_snapshot_sha
        )
        artifacts_raw.update(source_bytes)

    artifacts_index = {
        path: {"sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}
        for path, raw in sorted(artifacts_raw.items())
    }
    disclosures = _build_disclosures(
        include_sources=include_sources,
        include_prompt=include_prompt,
        include_state_metadata=include_state_metadata,
        signed=signing_key is not None,
        signer=resolved_signer,
    )

    bundle_manifest: dict[str, object] = {
        "bundle_format": BUNDLE_FORMAT,
        "run_id": _scrub_text(str(state.get("run_id", ""))),
        "snapshot_sha256": resolved_snapshot_sha,
        "created_at": resolved_created_at,
        "sensitive_content_included": {
            "sources": bool(include_sources),
            "prompt": bool(include_prompt),
        },
        "include_state_metadata": bool(include_state_metadata),
        "disclosures": disclosures,
        "artifacts": artifacts_index,
    }
    if snapshot_meta is not None:
        bundle_manifest["snapshot"] = snapshot_meta

    if signing_key is not None:
        canonical = _canonical_signing_payload(bundle_manifest)
        digest = hmac.new(signing_key.encode("utf-8"), canonical, hashlib.sha256).hexdigest()
        bundle_manifest["signature"] = {
            "algorithm": "hmac-sha256",
            "signer": resolved_signer,
            "hmac_sha256": digest,
        }

    all_entries = {"bundle-manifest.json": _canonical_json_bytes(bundle_manifest), **artifacts_raw}
    if sum(len(raw) for raw in all_entries.values()) > MAX_UNCOMPRESSED_BYTES:
        raise BundleError("Bundle size exceeds maximum allowed budget")

    resolved_output.parent.mkdir(parents=True, exist_ok=True)
    _no_links(resolved_output.parent)
    fd, tmp_name = tempfile.mkstemp(
        dir=resolved_output.parent,
        prefix=f".{resolved_output.name}.",
        suffix=".tmp",
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        with zipfile.ZipFile(tmp_path, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            for arcname, raw in sorted(all_entries.items()):
                info = zipfile.ZipInfo(filename=arcname, date_time=_FIXED_ZIP_DATE)
                info.compress_type = zipfile.ZIP_DEFLATED
                info.create_system = 3
                info.external_attr = (stat.S_IFREG | 0o644) << 16
                zf.writestr(info, raw)
        tmp_path.replace(resolved_output)
    except BaseException:
        with suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise

    return copy.deepcopy(bundle_manifest)


def _validate_archive_entry(info: zipfile.ZipInfo) -> str | None:
    name = info.filename
    if not name or "\x00" in name:
        return f"Unsafe archive entry path (empty or NUL): {name!r}"
    if "\\" in name:
        return f"Unsafe archive entry path (backslash not permitted): {name!r}"
    if ":" in name:
        return f"Unsafe archive entry path (drive/ADS colon not permitted): {name!r}"
    if name.startswith("/"):
        return f"Unsafe archive entry path (absolute path not permitted): {name!r}"
    if info.is_dir() or name.endswith("/"):
        return f"Unexpected directory entry in bundle archive: {name!r}"
    posix = PurePosixPath(name)
    if posix.is_absolute() or ".." in posix.parts or "." in posix.parts or str(posix) != name:
        return f"Unsafe archive entry path (path traversal or non-canonical): {name!r}"
    mode = info.external_attr >> 16
    file_type = stat.S_IFMT(mode)
    if file_type != 0:
        if stat.S_ISLNK(mode):
            return f"Unsafe archive entry (symbolic link not permitted): {name!r}"
        if not stat.S_ISREG(mode):
            return f"Unsafe archive entry (non-regular file mode): {name!r}"
    if info.file_size < 0 or info.file_size > MAX_UNCOMPRESSED_BYTES:
        return f"Archive entry exceeds maximum size limit: {name!r}"
    return None


def _read_zip_entry_bounded(zf: zipfile.ZipFile, info: zipfile.ZipInfo, limit: int) -> bytes:
    with zf.open(info, "r") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise BundleError(f"Archive entry {info.filename!r} exceeded size budget during decompression")
    return data


def _invalid_result(errors: list[str]) -> dict:
    return {
        "valid": False,
        "bundle_integrity": "invalid",
        "snapshot_integrity": "not_included",
        "signature_status": "unsigned",
        "signer": "",
        "missing_components": [],
        "modified_components": [],
        "disclosures": [],
        "errors": errors,
    }


def verify_bundle(bundle_path: Path, *, signing_key: str | None = None) -> dict:
    """Verify a ``.zip`` review bundle's archive safety, SHA-256 artifacts, snapshot, and signature."""
    if signing_key is not None and (not isinstance(signing_key, str) or not signing_key):
        raise BundleError("signing_key must be a non-empty string when provided")

    try:
        resolved = _absolute_path(Path(bundle_path))
    except SourcePackError as exc:
        raise BundleError(str(exc)) from None

    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        before = resolved.lstat()
        if not stat.S_ISREG(before.st_mode):
            raise BundleError("Bundle path must be an existing regular file")
        if before.st_size > MAX_BUNDLE_BYTES:
            return _invalid_result(["Bundle file exceeds maximum allowed size"])
        with os.fdopen(os.open(resolved, flags), "rb") as stream:
            opened = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(opened.st_mode)
                or (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino)
            ):
                raise BundleError("Bundle file changed during verification")
            return _verify_open_bundle(stream, signing_key=signing_key)
    except FileNotFoundError:
        raise BundleError(f"Bundle file not found: {resolved}") from None
    except OSError as exc:
        raise BundleError(f"Could not open bundle file: {exc}") from None


def _verify_open_bundle(stream, *, signing_key: str | None) -> dict:
    try:
        zf = zipfile.ZipFile(stream, mode="r")
    except (zipfile.BadZipFile, OSError, ValueError) as exc:
        return _invalid_result([f"Invalid ZIP bundle archive: {exc}"])

    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_ARCHIVE_ENTRIES:
            return _invalid_result(["Bundle archive exceeds maximum entry count"])

        errors: list[str] = []
        entries_by_name: dict[str, zipfile.ZipInfo] = {}
        seen_folded: set[str] = set()
        declared_total = 0

        for info in infos:
            entry_error = _validate_archive_entry(info)
            if entry_error is not None:
                errors.append(entry_error)
                continue
            folded = info.filename.casefold()
            if info.filename in entries_by_name or folded in seen_folded:
                errors.append(f"Duplicate archive entry: {info.filename!r}")
                continue
            entries_by_name[info.filename] = info
            seen_folded.add(folded)
            declared_total += info.file_size
            if declared_total > MAX_UNCOMPRESSED_BYTES:
                errors.append("Bundle archive uncompressed size exceeds budget")
                break

        if errors:
            return _invalid_result(errors)

        if "bundle-manifest.json" not in entries_by_name:
            res = _invalid_result(["Missing required bundle-manifest.json"])
            res["missing_components"] = ["bundle-manifest.json"]
            return res

        try:
            manifest_raw = _read_zip_entry_bounded(
                zf, entries_by_name["bundle-manifest.json"], MAX_JSON_BYTES
            )
            manifest = _parse_json_dict(manifest_raw, "bundle-manifest.json")
        except (BundleError, zipfile.BadZipFile, OSError, RuntimeError, ValueError) as exc:
            return _invalid_result([str(exc)])

        if manifest.get("bundle_format") != BUNDLE_FORMAT:
            return _invalid_result([f"Unsupported bundle_format: {manifest.get('bundle_format')!r}"])

        snapshot_sha = manifest.get("snapshot_sha256")
        if not isinstance(snapshot_sha, str) or not _HEX64.fullmatch(snapshot_sha):
            return _invalid_result(["bundle-manifest.json has invalid snapshot_sha256"])

        sensitive = manifest.get("sensitive_content_included")
        if (
            not isinstance(sensitive, dict)
            or type(sensitive.get("sources")) is not bool
            or type(sensitive.get("prompt")) is not bool
        ):
            return _invalid_result(["bundle-manifest.json has invalid sensitive_content_included"])

        disclosures_raw = manifest.get("disclosures")
        if not isinstance(disclosures_raw, list) or not all(
            isinstance(item, str) for item in disclosures_raw
        ):
            return _invalid_result(["bundle-manifest.json has invalid disclosures list"])
        disclosures = list(disclosures_raw)

        artifacts = manifest.get("artifacts")
        if not isinstance(artifacts, dict):
            return _invalid_result(["bundle-manifest.json has invalid artifacts map"])

        missing_components: list[str] = []
        modified_components: list[str] = []
        verified_bytes: dict[str, bytes] = {}
        total_read = len(manifest_raw)

        for arcname in sorted(artifacts):
            meta = artifacts[arcname]
            if not isinstance(arcname, str) or arcname == "bundle-manifest.json":
                errors.append(f"Invalid artifact path in manifest: {arcname!r}")
                continue
            probe_info = zipfile.ZipInfo(filename=arcname)
            probe_err = _validate_archive_entry(probe_info)
            if probe_err is not None:
                errors.append(probe_err)
                continue
            if (
                not isinstance(meta, dict)
                or not isinstance(meta.get("sha256"), str)
                or not _HEX64.fullmatch(meta["sha256"])
                or type(meta.get("bytes")) is not int
                or meta["bytes"] < 0
            ):
                errors.append(f"Invalid artifact metadata for {arcname}")
                continue
            if arcname not in entries_by_name:
                missing_components.append(arcname)
                continue
            try:
                raw = _read_zip_entry_bounded(
                    zf, entries_by_name[arcname], MAX_UNCOMPRESSED_BYTES - total_read
                )
            except (BundleError, zipfile.BadZipFile, OSError, RuntimeError, ValueError) as exc:
                errors.append(f"Could not read artifact {arcname}: {exc}")
                continue
            total_read += len(raw)
            if len(raw) != meta["bytes"] or hashlib.sha256(raw).hexdigest() != meta["sha256"]:
                modified_components.append(arcname)
            else:
                verified_bytes[arcname] = raw

        expected_entries = {"bundle-manifest.json", *artifacts.keys()}
        for extra in sorted(set(entries_by_name) - expected_entries):
            errors.append(f"Unexpected unmanifested archive entry: {extra}")

        bundle_integrity = (
            "valid"
            if not missing_components and not modified_components and not errors
            else "invalid"
        )

        # Verify source snapshot integrity separately from bundle artifact integrity.
        sources_included = sensitive["sources"]
        source_entries = sorted(name for name in entries_by_name if name.startswith("source/"))
        if not sources_included:
            if source_entries or any(name.startswith("source/") for name in artifacts):
                snapshot_integrity = "invalid"
                errors.append("Source files present even though sensitive_content_included.sources is false")
            else:
                snapshot_integrity = "not_included"
        else:
            snapshot_integrity = _verify_snapshot_section(
                manifest, snapshot_sha, verified_bytes, source_entries, errors
            )

        # Verify optional HMAC-SHA256 signature over canonical manifest payload.
        signature_status, signer = _verify_signature(manifest, signing_key, errors)

        valid = (
            bundle_integrity == "valid"
            and snapshot_integrity in ("valid", "not_included")
            and not errors
            and (
                signature_status == "valid"
                or (signature_status == "unsigned" and signing_key is None)
            )
        )

        return {
            "valid": valid,
            "bundle_integrity": bundle_integrity,
            "snapshot_integrity": snapshot_integrity,
            "signature_status": signature_status,
            "signer": signer,
            "missing_components": missing_components,
            "modified_components": modified_components,
            "disclosures": disclosures,
            "errors": errors,
        }


def _verify_snapshot_section(
    manifest: dict,
    snapshot_sha: str,
    verified_bytes: dict[str, bytes],
    source_entries: list[str],
    errors: list[str],
) -> str:
    snapshot = manifest.get("snapshot")
    if not isinstance(snapshot, dict):
        errors.append("Missing snapshot metadata in bundle-manifest.json")
        return "invalid"
    if snapshot.get("snapshot_format") != CONTEXT_SNAPSHOT_FORMAT:
        errors.append(f"Unsupported snapshot_format: {snapshot.get('snapshot_format')!r}")
        return "invalid"
    if snapshot.get("source_root") != "source":
        errors.append("Snapshot source_root must be 'source'")
        return "invalid"
    try:
        context_paths = _context_paths(snapshot.get("context_paths"))
    except SourcePackError as exc:
        errors.append(str(exc))
        return "invalid"
    files = snapshot.get("files")
    if not isinstance(files, dict) or set(files) != set(context_paths):
        errors.append("Snapshot context_paths must match snapshot files")
        return "invalid"

    expected_source_names = {f"source/{rel}" for rel in files}
    if set(source_entries) != expected_source_names:
        errors.append("Snapshot source archive entries do not match snapshot file list")
        return "invalid"

    sources: dict[str, bytes] = {}
    for rel, entry in sorted(files.items()):
        arcname = f"source/{rel}"
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("sha256"), str)
            or not _HEX64.fullmatch(entry["sha256"])
        ):
            errors.append(f"Invalid snapshot file entry for {rel}")
            return "invalid"
        if arcname not in verified_bytes:
            errors.append(f"Snapshot source {rel} failed bundle artifact verification")
            return "invalid"
        raw = verified_bytes[arcname]
        if hashlib.sha256(raw).hexdigest() != entry["sha256"]:
            errors.append(f"Snapshot source {rel} SHA-256 mismatch")
            return "invalid"
        sources[rel] = raw

    if _compute_snapshot_digest(sources) != snapshot_sha:
        errors.append("Recomputed snapshot SHA-256 does not match bundle-manifest.json")
        return "invalid"
    return "valid"


def _verify_signature(
    manifest: dict, signing_key: str | None, errors: list[str]
) -> tuple[str, str]:
    sig = manifest.get("signature")
    if sig is None:
        if signing_key is not None:
            errors.append("Bundle is unsigned; cannot verify with the provided signing_key")
        return "unsigned", ""

    if not isinstance(sig, dict):
        errors.append("Invalid signature object in bundle-manifest.json")
        return "invalid", ""

    signer = _clean(sig.get("signer", "")) if isinstance(sig.get("signer"), str) else ""
    if sig.get("algorithm") != "hmac-sha256" or not isinstance(sig.get("hmac_sha256"), str) or not _HEX64.fullmatch(sig["hmac_sha256"]):
        errors.append("Unsupported or malformed signature metadata")
        return "invalid", signer

    if signing_key is None:
        errors.append("Signing key is required to verify bundle signature")
        return "key_required", signer

    payload_without_sig = {key: value for key, value in manifest.items() if key != "signature"}
    canonical = _canonical_signing_payload(payload_without_sig)
    expected = hmac.new(signing_key.encode("utf-8"), canonical, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig["hmac_sha256"]):
        errors.append("HMAC-SHA256 signature verification failed")
        return "invalid", signer

    return "valid", signer
