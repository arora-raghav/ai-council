
"""Deterministic, sanitized JSON report export."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def _text(value: Any) -> str:
    """Return safe text values only."""
    if not isinstance(value, str):
        return ""

    return "".join(
        char for char in value
        if (
            char in "\n\t"
            or (
                ord(char) >= 32
                and not 0x7F <= ord(char) <= 0x9F
                and not 0x202A <= ord(char) <= 0x202E
                and not 0x2066 <= ord(char) <= 0x2069
                and not 0xD800 <= ord(char) <= 0xDFFF
            )
        )
    ).strip()

def _texts(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [_text(item) for item in value if isinstance(item, str)]


def _objects(value: Any, field: str) -> list[dict]:
    if not isinstance(value, dict):
        return []
    items = value.get(field)
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict)]


def _clean_evidence(value: Any) -> list[dict]:
    result = []

    if not isinstance(value, list):
        return result

    for item in value:
        if not isinstance(item, dict):
            continue

        path = _text(item.get("path"))
        quote = _text(item.get("quote"))
        start = item.get("start_line")
        end = item.get("end_line")

        if (
            not path
            or not quote
            or type(start) is not int
            or type(end) is not int
            or start < 1
            or end < start
        ):
            continue

        result.append({
            "path": path,
            "start_line": start,
            "end_line": end,
            "quote": quote,
        })

    return result


def build_json_report(state: dict) -> dict:
    """Build a stable public report from saved council state."""
    if not isinstance(state, dict):
        state = {}

    coordinator = state.get("coordinator")
    if not isinstance(coordinator, dict):
        coordinator = {}

    advocate = state.get("advocate")
    if not isinstance(advocate, dict):
        advocate = {}

    recommendations = []

    for item in _objects(coordinator, "recommendations"):
        recommendations.append({
            "finding_id": _text(item.get("finding_id")),
            "title": _text(item.get("title")),
            "decision": _text(item.get("decision")),
            "rationale": _text(item.get("rationale")),
            "risks": _texts(item.get("risks")),
            "validation": _texts(item.get("validation")),
            "evidence": _clean_evidence(item.get("evidence")),
        })

    objections = []

    for item in _objects(advocate, "objections"):
        objections.append({
            "id": _text(item.get("id")),
            "objection": _text(item.get("objection")),
            "if_right": _text(item.get("if_right")),
        })

    responses = []

    for item in _objects(state, "objection_responses"):
        responses.append({
            "id": _text(item.get("id")),
            "verdict": _text(item.get("verdict")),
            "response": _text(item.get("response")),
        })

    disagreements = []

    for item in _objects(state, "disagreements"):
        disagreements.append({
            "topic": _text(item.get("topic")),
            "positions": _text(item.get("positions")),
            "chosen": _text(item.get("chosen")),
            "settle": _text(item.get("settle")),
        })

    accepted = state.get("status") == "complete"

    report = {
        "schema_version": "1.0",
        "status": _text(state.get("status")),
        "accepted": accepted,
        "snapshot_sha256": _text(state.get("snapshot_sha256")),
        "consensus": {
            "complete": coordinator.get("complete") is True,
            "verification_status": _text(
                coordinator.get("verification_status")
            ),
            "answer": _text(coordinator.get("answer")),
            "summary": _text(coordinator.get("summary")),
            "recommendations": recommendations,
            "unresolved": _texts(coordinator.get("unresolved")),
        },
        "disagreements": disagreements,
        "devils_advocate": {
            "objections": objections,
            "responses": responses,
        },
        "citation_verification": (
            "Citations are exported from saved state. "
            "This report does not independently revalidate them."
        ),
    }

    return report


def write_json_report(run_dir: Path, state: dict) -> Path:
    """Write report.json deterministically and atomically."""
    path = run_dir / "report.json"
    temporary = path.with_suffix(".json.tmp")

    content = json.dumps(
        build_json_report(state),
        ensure_ascii=False,
        indent=2,
        sort_keys=True,
        allow_nan=False,
    ) + "\n"

    try:
        temporary.write_text(content, encoding="utf-8")
        temporary.replace(path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise

    return path
