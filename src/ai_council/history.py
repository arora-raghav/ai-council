"""Read-only run history discovery, filtering, side-by-side comparison, and safe reruns.

All state is read directly from existing run folders (``state.json`` and
``manifest.json``); no secondary database or index file is maintained.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .citations import verify_state_citations
from .config import (
    DEFAULT_CONFIGURATION,
    ConfigurationError,
    resolve_configuration,
    validate_configuration,
)
from .ledger import _local_file, save_json
from .presets import _no_links, _path_exists_no_follow, apply_preset
from .report_md import _clean
from .source_pack import SourcePackError, _absolute_path, build_context_pack
from .usage import summarize_run_usage
from .workspace import get_runs_dir


def _is_link_or_reparse(info: os.stat_result) -> bool:
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & reparse_flag)


def _read_json_object_nofollow(path: Path, label: str) -> dict[str, Any]:
    _no_links(path, label)
    info = _path_exists_no_follow(path)
    if info is None:
        raise ConfigurationError(f"{label} does not exist: {path.name}")
    if _is_link_or_reparse(info) or not stat.S_ISREG(info.st_mode):
        raise ConfigurationError(f"{label} must be a regular, non-symlink file.")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ConfigurationError(f"{label} is unreadable or invalid JSON.") from exc
    if not isinstance(data, dict):
        raise ConfigurationError(f"{label} must be a JSON object.")
    return data


def _parse_timestamp(value: object, fallback_path: Path) -> tuple[str, float]:
    if isinstance(value, str) and value.strip():
        raw = _clean(value)
        try:
            dt = datetime.fromisoformat(raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return dt.astimezone(UTC).isoformat(timespec="seconds"), dt.timestamp()
        except ValueError:
            pass
    try:
        ts = fallback_path.lstat().st_mtime
        return datetime.fromtimestamp(ts, tz=UTC).isoformat(timespec="seconds"), ts
    except OSError:
        return "", 0.0


def _duration_ms(state: dict, usage_summary: dict | None) -> int | None:
    if isinstance(usage_summary, dict):
        total_ms = usage_summary.get("totals", {}).get("total_duration_ms")
        if isinstance(total_ms, int) and total_ms >= 0:
            return total_ms
    started = state.get("started_at")
    finished = state.get("finished_at")
    if isinstance(started, str) and isinstance(finished, str):
        try:
            t0 = datetime.fromisoformat(started)
            t1 = datetime.fromisoformat(finished)
            if t0.tzinfo is None:
                t0 = t0.replace(tzinfo=UTC)
            if t1.tzinfo is None:
                t1 = t1.replace(tzinfo=UTC)
            delta = int((t1 - t0).total_seconds() * 1000)
            if delta >= 0:
                return delta
        except ValueError:
            return None
    return None


def _summarize_run_dir(run_dir: Path, *, include_usage: bool = False) -> dict[str, Any]:
    state_path = run_dir / "state.json"
    state = _read_json_object_nofollow(state_path, "Run state")
    manifest: dict[str, Any] | None = None
    if _path_exists_no_follow(run_dir / "manifest.json") is not None:
        manifest = _read_json_object_nofollow(run_dir / "manifest.json", "Run manifest")

    config = state.get("configuration")
    if not isinstance(config, dict):
        config = manifest.get("council_config", DEFAULT_CONFIGURATION) if manifest else DEFAULT_CONFIGURATION
    models = state.get("models") if isinstance(state.get("models"), dict) else config.get("models", {})
    clean_models = {
        _clean(k): _clean(v)
        for k, v in (models.items() if isinstance(models, dict) else ())
        if isinstance(k, str) and isinstance(v, str)
    }

    coordinator = state.get("coordinator") if isinstance(state.get("coordinator"), dict) else {}
    reasoning = state.get("reasoning") if isinstance(state.get("reasoning"), dict) else {}
    started_iso, started_ts = _parse_timestamp(state.get("started_at"), state_path)
    finished_iso, _ = _parse_timestamp(state.get("finished_at"), state_path)

    usage_summary = summarize_run_usage(run_dir) if include_usage else None
    duration = _duration_ms(state, usage_summary)

    return {
        "run_id": _clean(state.get("run_id", "")) or run_dir.name,
        "folder": run_dir.name,
        "run_dir": str(run_dir),
        "status": _clean(state.get("status", "unknown")) or "unknown",
        "started_at": started_iso,
        "finished_at": finished_iso if state.get("finished_at") else None,
        "_sort_ts": started_ts,
        "prompt": _clean(config.get("prompt", "")),
        "summary": _clean(coordinator.get("summary", "")),
        "models": clean_models,
        "reasoning": _clean(reasoning.get("level") or config.get("reasoning", "")) or None,
        "transport": _clean(config.get("transport", "api")) or "api",
        "snapshot_sha256": _clean(state.get("snapshot_sha256", "")),
        "context_files": [
            _clean(item)
            for item in (config.get("context_files") or [])
            if isinstance(item, str) and _clean(item)
        ],
        "duration_ms": duration,
        "has_report_md": (run_dir / "report.md").is_file(),
        "has_report_html": (run_dir / "report.html").is_file(),
        "has_report_json": (run_dir / "report.json").is_file(),
        "usage": usage_summary["totals"] if usage_summary is not None else None,
    }


def list_runs(
    runs_root: Path | None = None,
    *,
    status: str | None = None,
    query: str | None = None,
    model: str | None = None,
    limit: int | None = None,
    include_usage: bool = False,
) -> dict[str, Any]:
    """List and filter saved runs under ``runs_root`` (newest first), skipping unreadable entries."""
    root = _absolute_path(runs_root) if runs_root is not None else get_runs_dir()
    _no_links(root, "Runs directory")
    info = _path_exists_no_follow(root)
    if info is None:
        return {"runs_root": str(root), "runs": [], "unreadable": [], "total_matched": 0}
    if not stat.S_ISDIR(info.st_mode):
        raise ConfigurationError("Runs root must be a directory.")

    entries: list[dict[str, Any]] = []
    unreadable: list[dict[str, str]] = []

    for child in sorted(root.iterdir(), key=lambda p: p.name):
        child_info = _path_exists_no_follow(child)
        if child_info is None or _is_link_or_reparse(child_info) or not stat.S_ISDIR(child_info.st_mode):
            continue
        if _path_exists_no_follow(child / "state.json") is None:
            continue
        try:
            entries.append(_summarize_run_dir(child, include_usage=include_usage))
        except Exception as exc:  # noqa: BLE001 - unreadable run must not block history view
            unreadable.append({"folder": _clean(child.name) or "(unnamed)", "error": type(exc).__name__})

    entries.sort(key=lambda item: (item["_sort_ts"], item["folder"]), reverse=True)

    status_filter = _clean(status).casefold() if status else ""
    query_filter = _clean(query).casefold() if query else ""
    model_filter = _clean(model).casefold() if model else ""

    matched: list[dict[str, Any]] = []
    for item in entries:
        if status_filter and item["status"].casefold() != status_filter:
            continue
        if model_filter and not any(
            model_filter in mod.casefold() for mod in item["models"].values()
        ):
            continue
        if query_filter:
            haystack = " ".join(
                [
                    item["run_id"],
                    item["folder"],
                    item["prompt"],
                    item["summary"],
                    " ".join(item["models"].values()),
                ]
            ).casefold()
            if query_filter not in haystack:
                continue
        cleaned = {k: v for k, v in item.items() if k != "_sort_ts"}
        matched.append(cleaned)

    total_matched = len(matched)
    if limit is not None and limit >= 0:
        matched = matched[:limit]

    return {
        "runs_root": str(root),
        "runs": matched,
        "unreadable": unreadable,
        "total_matched": total_matched,
    }


def _verify_snapshot_integrity(run_dir: Path, manifest: dict, state: dict) -> None:
    if manifest.get("snapshot_format") != "explicit-text-context-v1":
        raise SourcePackError("Unsupported or missing snapshot format.")
    if manifest.get("source_root") != "source":
        raise SourcePackError("Unexpected snapshot source directory.")
    files = manifest.get("files")
    if not isinstance(files, dict):
        raise SourcePackError("Manifest files metadata must be an object.")
    digest = hashlib.sha256(b"amp-explicit-text-context-v1\0")
    for relative, info in sorted(files.items()):
        if not isinstance(relative, str) or not isinstance(info, dict):
            raise SourcePackError("Invalid manifest file entry.")
        path = _local_file(run_dir / "source", relative, None)
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != info.get("sha256"):
            raise SourcePackError(f"Snapshot integrity check failed: {relative}")
        encoded = relative.encode("utf-8")
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
        digest.update(len(raw).to_bytes(8, "big"))
        digest.update(raw)
    expected = manifest.get("snapshot_sha256")
    if expected and digest.hexdigest() != expected:
        raise SourcePackError("Snapshot digest mismatch against manifest.json.")
    state_sha = state.get("snapshot_sha256")
    if isinstance(state_sha, str) and state_sha and state_sha != digest.hexdigest():
        raise SourcePackError("Snapshot digest mismatch against state.json.")


def _recommendations_by_key(state: dict) -> dict[str, dict[str, str]]:
    coordinator = state.get("coordinator")
    if not isinstance(coordinator, dict) or not isinstance(coordinator.get("recommendations"), list):
        return {}
    out: dict[str, dict[str, str]] = {}
    for idx, item in enumerate(coordinator["recommendations"]):
        if not isinstance(item, dict):
            continue
        fid = _clean(item.get("finding_id", "")) or f"recommendation-{idx + 1}"
        out[fid] = {
            "finding_id": fid,
            "title": _clean(item.get("title", "")),
            "decision": _clean(item.get("decision", "")),
        }
    return out


def _disagreements_by_topic(state: dict) -> dict[str, dict[str, str]]:
    raw = state.get("disagreements")
    if not isinstance(raw, list):
        return {}
    out: dict[str, dict[str, str]] = {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        topic = _clean(item.get("topic", ""))
        if not topic:
            continue
        out[topic] = {
            "topic": topic,
            "chosen": _clean(item.get("chosen", "")),
            "settle": _clean(item.get("settle", "")),
        }
    return out


def _citation_snapshot(run_dir: Path, state: dict, manifest: dict | None) -> dict[str, Any]:
    if manifest is None:
        return {"verified": False, "summary": {"total": 0, "exact": 0, "approximate": 0, "missing": 0, "stale": 0, "invalid": 0}}
    res = verify_state_citations(run_dir, state, manifest=manifest)
    return {"verified": True, "summary": dict(res["summary"])}


def compare_runs(run_a: Path, run_b: Path) -> dict[str, Any]:
    """Compare two saved runs across config, snapshot, consensus, disagreements, evidence, duration, and usage."""
    dir_a = _absolute_path(run_a)
    dir_b = _absolute_path(run_b)

    state_a = _read_json_object_nofollow(dir_a / "state.json", "Run A state")
    state_b = _read_json_object_nofollow(dir_b / "state.json", "Run B state")

    manifest_a = (
        _read_json_object_nofollow(dir_a / "manifest.json", "Run A manifest")
        if _path_exists_no_follow(dir_a / "manifest.json") is not None
        else None
    )
    manifest_b = (
        _read_json_object_nofollow(dir_b / "manifest.json", "Run B manifest")
        if _path_exists_no_follow(dir_b / "manifest.json") is not None
        else None
    )

    summary_a = _summarize_run_dir(dir_a, include_usage=True)
    summary_b = _summarize_run_dir(dir_b, include_usage=True)

    same_prompt = summary_a["prompt"] == summary_b["prompt"]
    same_snapshot = bool(
        summary_a["snapshot_sha256"]
        and summary_b["snapshot_sha256"]
        and summary_a["snapshot_sha256"] == summary_b["snapshot_sha256"]
    )
    same_context_files = summary_a["context_files"] == summary_b["context_files"]
    same_models = summary_a["models"] == summary_b["models"]
    same_reasoning = summary_a["reasoning"] == summary_b["reasoning"]
    same_transport = summary_a["transport"] == summary_b["transport"]

    model_diffs: dict[str, dict[str, str | None]] = {}
    for role in sorted(set(summary_a["models"]) | set(summary_b["models"])):
        ma = summary_a["models"].get(role)
        mb = summary_b["models"].get(role)
        if ma != mb:
            model_diffs[role] = {"left": ma, "right": mb}

    recs_a = _recommendations_by_key(state_a)
    recs_b = _recommendations_by_key(state_b)
    rec_added = [recs_b[k] for k in sorted(set(recs_b) - set(recs_a))]
    rec_removed = [recs_a[k] for k in sorted(set(recs_a) - set(recs_b))]
    rec_changed = [
        {"finding_id": k, "left": recs_a[k], "right": recs_b[k]}
        for k in sorted(set(recs_a) & set(recs_b))
        if recs_a[k] != recs_b[k]
    ]
    rec_unchanged = [
        recs_a[k]
        for k in sorted(set(recs_a) & set(recs_b))
        if recs_a[k] == recs_b[k]
    ]

    dis_a = _disagreements_by_topic(state_a)
    dis_b = _disagreements_by_topic(state_b)
    dis_added = [dis_b[k] for k in sorted(set(dis_b) - set(dis_a))]
    dis_removed = [dis_a[k] for k in sorted(set(dis_a) - set(dis_b))]
    dis_changed = [
        {"topic": k, "left": dis_a[k], "right": dis_b[k]}
        for k in sorted(set(dis_a) & set(dis_b))
        if dis_a[k] != dis_b[k]
    ]

    citations_a = _citation_snapshot(dir_a, state_a, manifest_a)
    citations_b = _citation_snapshot(dir_b, state_b, manifest_b)

    warnings: list[str] = []
    if not same_snapshot:
        warnings.append(
            "Snapshots differ (or are absent); conclusions may reflect different source file contents."
        )
    if not same_prompt:
        warnings.append("Prompts differ between runs.")
    if not same_models or not same_reasoning or not same_transport:
        warnings.append("Model, reasoning, or transport configuration differs between runs.")

    coord_a = state_a.get("coordinator") if isinstance(state_a.get("coordinator"), dict) else {}
    coord_b = state_b.get("coordinator") if isinstance(state_b.get("coordinator"), dict) else {}

    dur_a = summary_a["duration_ms"]
    dur_b = summary_b["duration_ms"]
    duration_delta_ms = (dur_b - dur_a) if (dur_a is not None and dur_b is not None) else None

    usage_a = summary_a["usage"] or {}
    usage_b = summary_b["usage"] or {}
    tokens_a = usage_a.get("total_tokens")
    tokens_b = usage_b.get("total_tokens")
    token_delta = (tokens_b - tokens_a) if (isinstance(tokens_a, int) and isinstance(tokens_b, int)) else None

    return {
        "left": {k: v for k, v in summary_a.items() if k != "_sort_ts"},
        "right": {k: v for k, v in summary_b.items() if k != "_sort_ts"},
        "compatibility": {
            "same_prompt": same_prompt,
            "same_snapshot": same_snapshot,
            "same_context_files": same_context_files,
            "same_models": same_models,
            "same_reasoning": same_reasoning,
            "same_transport": same_transport,
            "warnings": warnings,
        },
        "configuration_diff": {
            "prompt_changed": not same_prompt,
            "model_diffs": model_diffs,
            "reasoning": {"left": summary_a["reasoning"], "right": summary_b["reasoning"]},
            "transport": {"left": summary_a["transport"], "right": summary_b["transport"]},
            "context_files": {"left": summary_a["context_files"], "right": summary_b["context_files"]},
        },
        "consensus": {
            "left_summary": _clean(coord_a.get("summary", "")),
            "right_summary": _clean(coord_b.get("summary", "")),
            "summary_changed": _clean(coord_a.get("summary", "")) != _clean(coord_b.get("summary", "")),
            "recommendations": {
                "added": rec_added,
                "removed": rec_removed,
                "changed": rec_changed,
                "unchanged": rec_unchanged,
            },
        },
        "disagreements": {
            "added": dis_added,
            "removed": dis_removed,
            "changed": dis_changed,
        },
        "evidence": {
            "left": citations_a,
            "right": citations_b,
        },
        "performance": {
            "duration_ms": {"left": dur_a, "right": dur_b, "delta": duration_delta_ms},
            "usage": {
                "left": usage_a,
                "right": usage_b,
                "total_tokens_delta": token_delta,
            },
        },
    }


def prepare_rerun(
    source_run_dir: Path,
    target_run_dir: Path,
    *,
    preset: str | dict | None = None,
    model_overrides: list[str] | None = None,
    reasoning: str | None = None,
    transport: str | None = None,
    base_url: str | None = None,
    intake: bool | None = None,
    home: Path | None = None,
) -> dict[str, Any]:
    """Prepare a fresh run directory from a saved run's verified snapshot and configuration."""
    src_dir = _absolute_path(source_run_dir)
    dst_dir = _absolute_path(target_run_dir)
    if src_dir == dst_dir:
        raise ConfigurationError("Target rerun directory must differ from source run directory.")
    if dst_dir.exists() and any(dst_dir.iterdir()):
        raise ConfigurationError("Target rerun directory already exists and is not empty.")

    state = _read_json_object_nofollow(src_dir / "state.json", "Source run state")
    manifest = _read_json_object_nofollow(src_dir / "manifest.json", "Source run manifest")
    _verify_snapshot_integrity(src_dir, manifest, state)

    saved_raw = state.get("configuration")
    if not isinstance(saved_raw, dict):
        saved_raw = manifest.get("council_config", DEFAULT_CONFIGURATION)
    saved_config = validate_configuration(copy.deepcopy(saved_raw))
    prompt = saved_config["prompt"]
    context_files = list(saved_config.get("context_files", []))

    if preset is not None:
        applied = apply_preset(
            preset,
            prompt=prompt,
            home=home,
            model_overrides=model_overrides,
            context_files=context_files,
            intake=intake,
            reasoning=reasoning,
            transport=transport,
            base_url=base_url,
            run_defaults=True,
        )
        new_config = applied["configuration"]
    else:
        merged_cfg = copy.deepcopy(saved_config)
        if intake is False:
            merged_cfg.pop("intake", None)
        elif intake is True and "intake" not in merged_cfg:
            merged_cfg["intake"] = {"model": DEFAULT_CONFIGURATION["intake"]["model"]}
        if reasoning is not None:
            merged_cfg["reasoning"] = reasoning
        if transport is not None:
            merged_cfg["transport"] = transport
        if base_url is not None:
            merged_cfg["base_url"] = base_url
        if model_overrides:
            # Reuse resolve_configuration's strict model override validation.
            probe = resolve_configuration(
                prompt=prompt,
                model_overrides=model_overrides,
                context_files=context_files,
                intake="intake" in merged_cfg,
                reasoning=merged_cfg.get("reasoning"),
                transport=merged_cfg.get("transport"),
                base_url=merged_cfg.get("base_url"),
            )
            for role, model_id in probe["models"].items():
                if role in merged_cfg["models"]:
                    merged_cfg["models"][role] = model_id
            for helper in ("intake", "advocate", "explainer"):
                if helper in probe and helper in merged_cfg:
                    merged_cfg[helper]["model"] = probe[helper]["model"]
        new_config = validate_configuration(merged_cfg)

    roles = tuple(role for role in new_config["models"] if role != "coordinator")
    new_manifest = build_context_pack(
        src_dir / "source",
        dst_dir,
        context_files,
        roles,
    )
    if manifest.get("amp_url") and new_config.get("transport") == "amp":
        new_manifest["amp_url"] = manifest["amp_url"]
    new_manifest["council_config"] = new_config
    new_manifest["rerun_from"] = {
        "run_id": _clean(state.get("run_id", "")) or src_dir.name,
        "snapshot_sha256": _clean(manifest.get("snapshot_sha256", "")),
    }
    save_json(dst_dir / "manifest.json", new_manifest)
    return {
        "run_dir": dst_dir,
        "manifest": new_manifest,
        "configuration": new_config,
    }


__all__ = [
    "compare_runs",
    "list_runs",
    "prepare_rerun",
]
