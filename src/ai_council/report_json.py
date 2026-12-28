"""Deterministic, sanitized JSON and SARIF 2.1.0 report renderers from saved council state."""

from __future__ import annotations

import contextlib
import json
import math
import os
import stat
from pathlib import Path
from typing import Any

from . import __version__
from .citations import verify_state_citations
from .config import DEFAULT_CONFIGURATION
from .findings import extract_structured_findings
from .report_md import _clean
from .usage import summarize_run_usage

SCHEMA_VERSION = "ai-council-report-v1"
SARIF_SCHEMA_URL = (
    "https://raw.githubusercontent.com/oasis-tcs/sarif-spec/master/Schemata/sarif-schema-2.1.0.json"
)
SARIF_VERSION = "2.1.0"

_SENSITIVE_KEY_PARTS = ("api_key", "secret", "password", "credential", "token")


def _sanitize_scalar(value: Any) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("Non-finite float values (NaN/Infinity) cannot be serialized to JSON reports.")
        return value
    if isinstance(value, str):
        return _clean(value)
    raise ValueError(f"Unsupported non-JSON-serializable value of type {type(value).__name__}.")


def _sanitize_str_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value:
        if isinstance(item, str):
            cleaned = _clean(item)
            if cleaned:
                out.append(cleaned)
    return out


def _sanitize_dict_strings(value: object) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    out: dict[str, str] = {}
    for key, item in value.items():
        if isinstance(key, str) and isinstance(item, str):
            k = _clean(key)
            if k and not any(part in k.casefold() for part in _SENSITIVE_KEY_PARTS):
                out[k] = _clean(item)
    return out


def _sanitize_configuration(raw_config: object) -> dict[str, Any]:
    config = raw_config if isinstance(raw_config, dict) else DEFAULT_CONFIGURATION
    helpers: dict[str, dict[str, str]] = {}
    for helper in ("intake", "advocate", "explainer"):
        helper_cfg = config.get(helper)
        if isinstance(helper_cfg, dict):
            model = _clean(helper_cfg.get("model", ""))
            if model:
                helpers[helper] = {"model": model}
    out: dict[str, Any] = {
        "mode": _clean(config.get("mode", "general")) or "general",
        "transport": _clean(config.get("transport", "api")) or "api",
        "models": _sanitize_dict_strings(config.get("models")),
        "context_files": _sanitize_str_list(config.get("context_files")),
        "helpers": helpers,
    }
    if isinstance(config.get("reasoning"), str):
        out["reasoning"] = _clean(config["reasoning"])
    return out


def _sanitize_intake(raw_intake: object) -> dict[str, Any] | None:
    if not isinstance(raw_intake, dict):
        return None
    raw_rounds = raw_intake.get("rounds")
    rounds: list[dict[str, Any]] = []
    if isinstance(raw_rounds, list):
        for entry in raw_rounds:
            if not isinstance(entry, dict):
                continue
            assessment = entry.get("assessment") if isinstance(entry.get("assessment"), dict) else {}
            answers: list[dict[str, str]] = []
            if isinstance(entry.get("answers"), list):
                for ans in entry["answers"]:
                    if isinstance(ans, dict):
                        answers.append(
                            {
                                "question": _clean(ans.get("question", "")),
                                "answer": _clean(ans.get("answer", "")),
                                "source": _clean(ans.get("source", "")),
                            }
                        )
            rounds.append(
                {
                    "summary": _clean(assessment.get("summary", "")),
                    "gaps": _sanitize_str_list(assessment.get("gaps")),
                    "suggested_context": _sanitize_str_list(assessment.get("suggested_context")),
                    "answers": answers,
                    "errors": _sanitize_str_list(entry.get("errors")),
                }
            )
    return {
        "done": bool(raw_intake.get("done", False)),
        "rounds": rounds,
    }


def _sanitize_reasoning(raw_reasoning: object) -> dict[str, Any] | None:
    if not isinstance(raw_reasoning, dict):
        return None
    level = _clean(raw_reasoning.get("level", ""))
    if not level:
        return None
    recommended = raw_reasoning.get("recommended")
    return {
        "level": level,
        "recommended": _clean(recommended) if isinstance(recommended, str) else None,
        "reason": _clean(raw_reasoning.get("reason", "")),
        "source": _clean(raw_reasoning.get("source", "")),
    }


def _sanitize_explainer(raw_explainer: object) -> dict[str, Any] | None:
    if not isinstance(raw_explainer, dict):
        return None
    return {
        "plain_answer": _clean(raw_explainer.get("plain_answer", "")),
        "example": _clean(raw_explainer.get("example", "")),
        "next_step": _clean(raw_explainer.get("next_step", "")),
        "errors": _sanitize_str_list(raw_explainer.get("errors")),
    }


def _sanitize_disagreements(raw_disagreements: object) -> list[dict[str, str]]:
    if not isinstance(raw_disagreements, list):
        return []
    out: list[dict[str, str]] = []
    for item in raw_disagreements:
        if not isinstance(item, dict):
            continue
        out.append(
            {
                "topic": _clean(item.get("topic", "")),
                "positions": _clean(item.get("positions", "")),
                "chosen": _clean(item.get("chosen", "")),
                "settle": _clean(item.get("settle", "")),
            }
        )
    return out


def _sanitize_advocate(raw_advocate: object, raw_responses: object) -> dict[str, Any]:
    adv = raw_advocate if isinstance(raw_advocate, dict) else {}
    raw_objections = adv.get("objections") if isinstance(adv.get("objections"), list) else []
    responses_by_id: dict[str, dict] = {}
    if isinstance(raw_responses, list):
        for resp in raw_responses:
            if isinstance(resp, dict) and isinstance(resp.get("id"), str):
                responses_by_id[_clean(resp["id"])] = resp

    objections: list[dict[str, Any]] = []
    for item in raw_objections:
        if not isinstance(item, dict):
            continue
        obj_id = _clean(item.get("id", ""))
        response = responses_by_id.get(obj_id)
        objections.append(
            {
                "id": obj_id,
                "objection": _clean(item.get("objection", "")),
                "if_right": _clean(item.get("if_right", "")),
                "verdict": _clean(response.get("verdict", "")) if response else "",
                "response": _clean(response.get("response", "")) if response else "",
            }
        )
    return {
        "objections": objections,
        "errors": _sanitize_str_list(adv.get("errors")),
    }


def _sanitize_follow_ups(raw_follow_ups: object) -> list[dict[str, Any]]:
    if not isinstance(raw_follow_ups, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw_follow_ups:
        if not isinstance(item, dict):
            continue
        out.append(
            {
                "question": _clean(item.get("question", "")),
                "asked_at": _clean(item.get("asked_at", "")) or None,
                "answer": _clean(item.get("answer", "")),
                "needs_new_run": bool(item.get("needs_new_run", False)),
                "error": _clean(item.get("error", "")) or None,
            }
        )
    return out


def _blocked_reason(state: dict, status: str) -> str | None:
    if status != "blocked":
        return None
    operations = state.get("operations")
    details: list[str] = []
    if isinstance(operations, dict):
        for name, op in sorted(operations.items()):
            if isinstance(op, dict) and op.get("status") != "done":
                detail = _clean(op.get("error_detail") or op.get("error_type") or "Outcome unknown")
                details.append(f"{_clean(name)}: {detail}")
    if details:
        return "; ".join(details)
    return "Run is blocked; inspect saved state before retrying."


def _inline_citations_summary(findings: list[dict]) -> dict[str, Any]:
    summary = {
        "total": 0,
        "exact": 0,
        "approximate": 0,
        "missing": 0,
        "stale": 0,
        "invalid": 0,
        "unverified": 0,
    }
    entries: list[dict[str, Any]] = []
    for finding in findings:
        for ev in finding.get("evidence", []):
            status = ev.get("verification_status", "unverified")
            summary["total"] += 1
            if status in summary:
                summary[status] += 1
            else:
                summary["unverified"] += 1
            entries.append(
                {
                    "finding_id": finding["finding_id"],
                    "path": ev["path"],
                    "start_line": ev["start_line"],
                    "end_line": ev["end_line"],
                    "quote": ev["quote"],
                    "status": status,
                }
            )
    return {
        "verified_against_snapshot": False,
        "summary": summary,
        "entries": entries,
    }


def _resolve_citations(
    state: dict,
    findings: list[dict],
    *,
    citation_results: dict | None,
    run_dir: Path | None,
    manifest: dict | None,
) -> tuple[dict | None, dict[str, Any]]:
    resolved_results = citation_results
    if resolved_results is None and run_dir is not None:
        manifest_path = Path(run_dir) / "manifest.json"
        if manifest is not None or manifest_path.is_file():
            resolved_results = verify_state_citations(Path(run_dir), state, manifest=manifest)

    if isinstance(resolved_results, dict):
        return resolved_results, {
            "verified_against_snapshot": True,
            "summary": dict(resolved_results.get("summary", {})),
            "recommendations": resolved_results.get("recommendations", []),
            "findings": resolved_results.get("findings", {}),
        }
    return None, _inline_citations_summary(findings)


def _state_usage_fallback(state: dict) -> dict[str, Any]:
    operations = state.get("operations") if isinstance(state.get("operations"), dict) else {}
    iterations = state.get("iterations") if isinstance(state.get("iterations"), list) else []
    diag = state.get("diagnostic_turns") if isinstance(state.get("diagnostic_turns"), list) else []
    recov = state.get("recovery_attempts") if isinstance(state.get("recovery_attempts"), list) else []
    done_count = sum(
        1 for op in operations.values() if isinstance(op, dict) and op.get("status") == "done"
    )
    return {
        "calls_total": len(operations),
        "calls_done": done_count,
        "calls_incomplete": len(operations) - done_count,
        "iterations_recorded": len(iterations),
        "diagnostic_turns": len(diag),
        "recovery_attempts": len(recov),
        "usage_availability": "unavailable",
        "cost_availability": "unavailable",
        "is_estimate": True,
    }


def _validate_json_tree(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("Non-finite float values (NaN/Infinity) cannot be serialized to JSON reports.")
        return value
    if isinstance(value, str):
        return _clean(value)
    if isinstance(value, list):
        return [_validate_json_tree(item) for item in value]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            if not isinstance(k, str):
                raise TypeError("JSON report object keys must be strings.")
            out[_clean(k)] = _validate_json_tree(v)
        return out
    raise TypeError(f"Unsupported value type {type(value).__name__} in report payload.")


def build_json_report(
    state: dict,
    *,
    citation_results: dict | None = None,
    run_dir: Path | None = None,
    manifest: dict | None = None,
    include_specialist_findings: bool = False,
) -> dict[str, Any]:
    """Build a deterministic, sanitized ``ai-council-report-v1`` dict from saved ``state``."""
    if not isinstance(state, dict):
        raise TypeError("Saved state must be a JSON object.")

    # Reject non-finite floats or non-serializable objects embedded in state early.
    _validate_json_tree(state)

    status = _clean(state.get("status", "unknown")) or "unknown"
    configuration = state.get("configuration")
    sanitized_config = _sanitize_configuration(configuration)
    prompt_text = ""
    if isinstance(configuration, dict) and isinstance(configuration.get("prompt"), str):
        prompt_text = _clean(configuration["prompt"])

    # Compute citations first if run_dir/manifest is available so findings reflect exact verification.
    resolved_citations = citation_results
    if resolved_citations is None and run_dir is not None:
        manifest_path = Path(run_dir) / "manifest.json"
        if manifest is not None or manifest_path.is_file():
            resolved_citations = verify_state_citations(Path(run_dir), state, manifest=manifest)

    findings = extract_structured_findings(
        state,
        citation_results=resolved_citations,
        include_specialist_findings=include_specialist_findings,
    )
    _, citations_block = _resolve_citations(
        state,
        findings,
        citation_results=resolved_citations,
        run_dir=run_dir,
        manifest=manifest,
    )

    coordinator = state.get("coordinator") if isinstance(state.get("coordinator"), dict) else {}
    models = _sanitize_dict_strings(state.get("models")) or sanitized_config["models"]
    started_at = _clean(state.get("started_at", "")) or None
    finished_at = _clean(state.get("finished_at", "")) or None
    verification_errors = _sanitize_str_list(state.get("verification_errors"))
    disagreement_errors = _sanitize_str_list(state.get("disagreement_errors"))
    qualification_notes = _sanitize_str_list(state.get("qualification_notes"))

    if run_dir is not None and (Path(run_dir) / "state.json").is_file():
        try:
            usage_block = summarize_run_usage(Path(run_dir))
        except Exception:  # noqa: BLE001
            usage_block = _state_usage_fallback(state)
    else:
        usage_block = _state_usage_fallback(state)

    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "run_id": _clean(state.get("run_id", "")),
        "status": status,
        "started_at": started_at,
        "finished_at": finished_at,
        "snapshot_sha256": _clean(state.get("snapshot_sha256", "")),
        "blocked_reason": _blocked_reason(state, status),
        "task": prompt_text,
        "configuration": sanitized_config,
        "models": models,
        "reasoning": _sanitize_reasoning(state.get("reasoning")),
        "intake": _sanitize_intake(state.get("intake")),
        "explainer": _sanitize_explainer(state.get("explainer")),
        "consensus": {
            "summary": _clean(coordinator.get("summary", "")),
            "answer": _clean(coordinator.get("answer", "")),
            "complete": bool(coordinator.get("complete", False)),
            "recommendations": findings if not include_specialist_findings else [
                f for f in findings if f.get("decision") in ("propose", "verify_first", "measure_first", "reject")
            ],
            "unresolved": _sanitize_str_list(coordinator.get("unresolved")),
        },
        "findings": findings,
        "disagreements": _sanitize_disagreements(state.get("disagreements")),
        "advocate": _sanitize_advocate(state.get("advocate"), state.get("objection_responses")),
        "follow_ups": _sanitize_follow_ups(state.get("follow_ups")),
        "citations": citations_block,
        "verification": {
            "passed": status == "complete" and not verification_errors,
            "errors": verification_errors,
            "disagreement_errors": disagreement_errors,
            "qualification_notes": qualification_notes,
        },
        "usage": usage_block,
    }
    return payload


def _sarif_level(finding: dict) -> str:
    severity = str(finding.get("severity", "unspecified")).lower()
    status = str(finding.get("status", "unresolved")).lower()
    if status == "rejected":
        return "note"
    if severity in ("critical", "high"):
        return "error"
    if severity == "medium":
        return "warning"
    return "note"


def build_sarif_report(
    state: dict,
    *,
    citation_results: dict | None = None,
    run_dir: Path | None = None,
    manifest: dict | None = None,
    include_specialist_findings: bool = False,
) -> dict[str, Any]:
    """Build a deterministic SARIF 2.1.0 report dict from saved ``state``."""
    report = build_json_report(
        state,
        citation_results=citation_results,
        run_dir=run_dir,
        manifest=manifest,
        include_specialist_findings=include_specialist_findings,
    )
    findings = report["findings"]

    rules: list[dict[str, Any]] = []
    seen_rules: set[str] = set()
    results: list[dict[str, Any]] = []

    for finding in findings:
        rule_id = f"ai-council/{finding['category'] or 'general'}"
        if rule_id not in seen_rules:
            seen_rules.add(rule_id)
            rules.append(
                {
                    "id": rule_id,
                    "name": finding["category"] or "general",
                    "shortDescription": {"text": f"AI Council finding ({finding['category'] or 'general'})"},
                }
            )

        locations: list[dict[str, Any]] = []
        for ev in finding.get("evidence", []):
            path = ev.get("path")
            if not path:
                continue
            region: dict[str, Any] = {}
            if isinstance(ev.get("start_line"), int) and ev["start_line"] >= 1:
                region["startLine"] = ev["start_line"]
            if isinstance(ev.get("end_line"), int) and ev["end_line"] >= region.get("startLine", 1):
                region["endLine"] = ev["end_line"]
            if ev.get("quote"):
                region["snippet"] = {"text": ev["quote"]}
            phys: dict[str, Any] = {"artifactLocation": {"uri": path}}
            if region:
                phys["region"] = region
            locations.append({"physicalLocation": phys})

        title = finding.get("title") or finding.get("finding_id") or "Finding"
        detail = finding.get("rationale") or finding.get("description") or title
        msg_text = f"[{finding['finding_id']}] {title}: {detail}" if detail != title else f"[{finding['finding_id']}] {title}"
        result_entry: dict[str, Any] = {
            "ruleId": rule_id,
            "level": _sarif_level(finding),
            "message": {"text": msg_text},
            "properties": {
                "finding_id": finding["finding_id"],
                "role": finding["role"],
                "severity": finding["severity"],
                "confidence": finding["confidence"],
                "status": finding["status"],
                "decision": finding["decision"],
                "evidence_status": finding["evidence_status"],
                "risks": finding["risks"],
                "validation": finding["validation"],
            },
        }
        if locations:
            result_entry["locations"] = locations
        results.append(result_entry)

    return {
        "$schema": SARIF_SCHEMA_URL,
        "version": SARIF_VERSION,
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": "ai-council",
                        "version": __version__,
                        "rules": rules,
                    }
                },
                "properties": {
                    "schema_version": report["schema_version"],
                    "run_id": report["run_id"],
                    "status": report["status"],
                    "snapshot_sha256": report["snapshot_sha256"],
                },
                "results": results,
            }
        ],
    }


def _atomic_write_json(target: Path, payload: dict[str, Any]) -> Path:
    if ".." in target.parts:
        raise ValueError("Report output path must not use parent traversal.")
    target_info = None
    with contextlib.suppress(OSError):
        target_info = target.lstat()
    if target_info is not None and stat.S_ISLNK(target_info.st_mode):
        raise ValueError("Report output path must not be a symbolic link.")

    encoded = json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp_info = None
    with contextlib.suppress(OSError):
        tmp_info = tmp.lstat()
    if tmp_info is not None and stat.S_ISLNK(tmp_info.st_mode):
        raise ValueError("Temporary report path must not be a symbolic link.")

    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(tmp, flags, 0o600)
        try:
            stream = os.fdopen(fd, "w", encoding="utf-8", newline="\n")
        except BaseException:
            with contextlib.suppress(OSError):
                os.close(fd)
            raise
        with stream:
            stream.write(encoded)
        tmp.replace(target)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise
    return target


def write_json_report(
    run_dir: Path,
    state: dict,
    *,
    output_path: Path | None = None,
    citation_results: dict | None = None,
    manifest: dict | None = None,
    include_specialist_findings: bool = False,
) -> Path:
    """Render and atomically write ``report.json`` inside ``run_dir`` (or ``output_path``)."""
    run_path = Path(run_dir)
    target = Path(output_path) if output_path is not None else run_path / "report.json"
    payload = build_json_report(
        state,
        citation_results=citation_results,
        run_dir=run_path,
        manifest=manifest,
        include_specialist_findings=include_specialist_findings,
    )
    return _atomic_write_json(target, payload)


def write_sarif_report(
    run_dir: Path,
    state: dict,
    *,
    output_path: Path | None = None,
    citation_results: dict | None = None,
    manifest: dict | None = None,
    include_specialist_findings: bool = False,
) -> Path:
    """Render and atomically write ``report.sarif`` inside ``run_dir`` (or ``output_path``)."""
    run_path = Path(run_dir)
    target = Path(output_path) if output_path is not None else run_path / "report.sarif"
    payload = build_sarif_report(
        state,
        citation_results=citation_results,
        run_dir=run_path,
        manifest=manifest,
        include_specialist_findings=include_specialist_findings,
    )
    return _atomic_write_json(target, payload)


__all__ = [
    "SARIF_SCHEMA_URL",
    "SARIF_VERSION",
    "SCHEMA_VERSION",
    "build_json_report",
    "build_sarif_report",
    "write_json_report",
    "write_sarif_report",
]
