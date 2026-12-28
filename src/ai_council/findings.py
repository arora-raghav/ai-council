"""Pure read-only extraction, normalization, filtering, and sorting of investigation findings."""

from __future__ import annotations

import re

SEVERITIES = ("critical", "high", "medium", "low", "unspecified")
CONFIDENCES = ("high", "medium", "low", "unspecified")
FINDING_STATUSES = ("accepted", "rejected", "unresolved", "needs_confirmation")
EVIDENCE_STATUSES = ("verified", "unverified", "partial", "none")

_SEVERITY_RANK = {name: idx for idx, name in enumerate(SEVERITIES)}
_CONFIDENCE_RANK = {name: idx for idx, name in enumerate(CONFIDENCES)}
_STATUS_RANK = {
    "accepted": 0,
    "needs_confirmation": 1,
    "unresolved": 2,
    "rejected": 3,
}
_SORT_KEYS = frozenset({"severity", "confidence", "status", "category", "finding_id"})

_VERIFIED_CITATION_STATUSES = frozenset({"exact", "verified"})
_FAILED_CITATION_STATUSES = frozenset({"approximate", "missing", "stale", "invalid"})
_KNOWN_CITATION_STATUSES = _VERIFIED_CITATION_STATUSES | _FAILED_CITATION_STATUSES | frozenset({"unverified"})

# Control characters (except tab and newline), bidirectional overrides, and lone surrogates.
_UNSAFE_TEXT_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\ud800-\udfff]")


def _clean_text(value: object) -> str:
    """Normalize line endings and strip unsafe control/bidi/surrogate characters."""
    if not isinstance(value, str):
        return ""
    normalized = value.replace("\r\n", "\n").replace("\r", "\n")
    return _UNSAFE_TEXT_RE.sub("", normalized).strip()


def _clean_str_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value:
        cleaned = _clean_text(item)
        if cleaned:
            out.append(cleaned)
    return out


def _normalize_enum(value: object, allowed: tuple[str, ...], default: str = "unspecified") -> str:
    cleaned = _clean_text(value).lower()
    return cleaned if cleaned in allowed else default


def _extract_category(item: dict) -> str:
    for key in ("category", "affected_area", "area", "domain"):
        cleaned = _clean_text(item.get(key))
        if cleaned:
            return cleaned
    return "general"


def _infer_role(item: dict, finding_id: str, default_role: str) -> str:
    explicit = _clean_text(item.get("role"))
    if explicit:
        return explicit
    if default_role and default_role != "coordinator":
        return default_role
    if "-" in finding_id:
        prefix = _clean_text(finding_id.split("-", 1)[0])
        if prefix and not prefix.isdigit() and prefix != "recommendation":
            return prefix
    return default_role or "unknown"


def _extract_recommended_action(item: dict) -> str:
    for key in ("recommended_action", "proposal", "next_step", "action", "decision"):
        cleaned = _clean_text(item.get(key))
        if cleaned:
            return cleaned
    return ""


def _citation_verification_status(result: object) -> str:
    if not isinstance(result, dict):
        return "unverified"
    raw_status = _clean_text(result.get("status")).lower()
    if raw_status in _KNOWN_CITATION_STATUSES:
        return raw_status
    if result.get("valid") is True:
        return "exact"
    if result.get("valid") is False:
        return "invalid"
    return "unverified"


def _normalize_evidence(raw_evidence: object, verification_list: object) -> tuple[list[dict], str]:
    if not isinstance(raw_evidence, list):
        return [], "none"

    ver_items = verification_list if isinstance(verification_list, list) else []
    evidence: list[dict] = []
    for idx, entry in enumerate(raw_evidence):
        if not isinstance(entry, dict):
            continue
        raw_start = entry.get("start_line")
        raw_end = entry.get("end_line")
        ver_status = _citation_verification_status(ver_items[idx]) if idx < len(ver_items) else "unverified"
        evidence.append(
            {
                "path": _clean_text(entry.get("path")),
                "start_line": raw_start if type(raw_start) is int else None,
                "end_line": raw_end if type(raw_end) is int else None,
                "quote": _clean_text(entry.get("quote")),
                "verification_status": ver_status,
            }
        )

    if not evidence:
        return [], "none"

    statuses = [item["verification_status"] for item in evidence]
    verified_count = sum(1 for st in statuses if st in _VERIFIED_CITATION_STATUSES)
    if verified_count == len(statuses):
        evidence_status = "verified"
    elif verified_count > 0:
        evidence_status = "partial"
    else:
        evidence_status = "unverified"
    return evidence, evidence_status


def _derive_status(
    run_status: str,
    decision: str,
    evidence: list[dict],
    *,
    finding_id: str = "",
    unresolved: list[str] | None = None,
    has_verification_errors: bool = False,
) -> str:
    if decision == "reject":
        return "rejected"
    if decision in ("verify_first", "measure_first"):
        return "needs_confirmation"
    if run_status != "complete":
        return "unresolved"
    if finding_id and unresolved:
        pattern = re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(finding_id)}(?![A-Za-z0-9_-])")
        if any(pattern.search(entry) for entry in unresolved):
            return "unresolved"
    if decision == "propose":
        if any(item["verification_status"] in _FAILED_CITATION_STATUSES for item in evidence):
            return "needs_confirmation"
        if has_verification_errors and evidence and any(
            item["verification_status"] not in _VERIFIED_CITATION_STATUSES for item in evidence
        ):
            return "needs_confirmation"
        return "accepted"
    return "unresolved"


def _recommendation_citations(citation_results: dict | None, idx: int, finding_id: str) -> object:
    if not isinstance(citation_results, dict):
        return None
    recs = citation_results.get("recommendations")
    if isinstance(recs, list) and idx < len(recs):
        return recs[idx]
    if isinstance(recs, dict) and finding_id in recs:
        return recs[finding_id]
    findings_map = citation_results.get("findings")
    if isinstance(findings_map, dict) and finding_id in findings_map:
        return findings_map[finding_id]
    if finding_id in citation_results and isinstance(citation_results[finding_id], list):
        return citation_results[finding_id]
    return None


def _specialist_citations(citation_results: dict | None, finding_id: str) -> object:
    if not isinstance(citation_results, dict):
        return None
    findings_map = citation_results.get("findings")
    if isinstance(findings_map, dict) and finding_id in findings_map:
        return findings_map[finding_id]
    if finding_id in citation_results and isinstance(citation_results[finding_id], list):
        return citation_results[finding_id]
    return None


def _normalize_record(
    item: dict,
    *,
    finding_id: str,
    role: str,
    run_status: str,
    verification_list: object,
    is_specialist: bool,
    unresolved: list[str] | None = None,
    has_verification_errors: bool = False,
) -> dict:
    rationale = _clean_text(item.get("rationale"))
    analysis = _clean_text(item.get("analysis"))
    explicit_desc = _clean_text(item.get("description"))
    description = explicit_desc or (analysis or rationale if is_specialist else rationale or analysis)

    decision = _clean_text(item.get("decision")).lower()
    evidence, evidence_status = _normalize_evidence(item.get("evidence"), verification_list)
    status = _derive_status(
        run_status,
        decision,
        evidence,
        finding_id=finding_id,
        unresolved=unresolved,
        has_verification_errors=has_verification_errors,
    )

    return {
        "finding_id": finding_id,
        "title": _clean_text(item.get("title")),
        "role": role,
        "severity": _normalize_enum(item.get("severity"), SEVERITIES),
        "confidence": _normalize_enum(item.get("confidence"), CONFIDENCES),
        "category": _extract_category(item),
        "description": description,
        "rationale": rationale,
        "recommended_action": _extract_recommended_action(item),
        "decision": decision,
        "status": status,
        "evidence": evidence,
        "evidence_status": evidence_status,
        "risks": _clean_str_list(item.get("risks")),
        "validation": _clean_str_list(item.get("validation")),
    }


def extract_structured_findings(
    state: dict,
    *,
    citation_results: dict | None = None,
    include_specialist_findings: bool = False,
) -> list[dict]:
    """Extract and normalize findings from ``state`` (and optional ``citation_results``)."""
    state_dict = state if isinstance(state, dict) else {}
    run_status = _clean_text(state_dict.get("status")).lower()
    citations = citation_results if isinstance(citation_results, dict) else None

    results: list[dict] = []

    coordinator = state_dict.get("coordinator")
    unresolved = _clean_str_list(coordinator.get("unresolved")) if isinstance(coordinator, dict) else []
    verification_errors = _clean_str_list(state_dict.get("verification_errors"))
    has_verification_errors = bool(verification_errors)
    recommendations = (
        coordinator.get("recommendations")
        if isinstance(coordinator, dict) and isinstance(coordinator.get("recommendations"), list)
        else []
    )
    for idx, item in enumerate(recommendations):
        if not isinstance(item, dict):
            continue
        raw_id = _clean_text(item.get("finding_id")) or _clean_text(item.get("id"))
        finding_id = raw_id or f"recommendation-{idx + 1}"
        role = _infer_role(item, finding_id, "coordinator")
        ver_list = _recommendation_citations(citations, idx, finding_id)
        results.append(
            _normalize_record(
                item,
                finding_id=finding_id,
                role=role,
                run_status=run_status,
                verification_list=ver_list,
                is_specialist=False,
                unresolved=unresolved,
                has_verification_errors=has_verification_errors,
            )
        )

    if include_specialist_findings:
        iterations = state_dict.get("iterations")
        if isinstance(iterations, list) and iterations:
            last_iter = iterations[-1]
            analyses = last_iter.get("analyses") if isinstance(last_iter, dict) else None
            if isinstance(analyses, dict):
                for raw_role, analysis in analyses.items():
                    if not isinstance(analysis, dict):
                        continue
                    role_name = _clean_text(raw_role)
                    findings_list = analysis.get("findings")
                    if not isinstance(findings_list, list):
                        continue
                    for idx, item in enumerate(findings_list):
                        if not isinstance(item, dict):
                            continue
                        raw_id = _clean_text(item.get("id")) or _clean_text(item.get("finding_id"))
                        finding_id = raw_id or f"{role_name or 'specialist'}-{idx + 1}"
                        role = _infer_role(item, finding_id, role_name)
                        ver_list = _specialist_citations(citations, finding_id)
                        results.append(
                            _normalize_record(
                                item,
                                finding_id=finding_id,
                                role=role,
                                run_status=run_status,
                                verification_list=ver_list,
                                is_specialist=True,
                                unresolved=unresolved,
                                has_verification_errors=has_verification_errors,
                            )
                        )

    return results


def filter_findings(
    findings: list[dict],
    *,
    severity: str | None = None,
    confidence: str | None = None,
    category: str | None = None,
    status: str | None = None,
) -> list[dict]:
    """Return findings matching all provided non-None filter criteria."""
    checks: list[tuple[str, str]] = []
    for field, target in (
        ("severity", severity),
        ("confidence", confidence),
        ("category", category),
        ("status", status),
    ):
        if target is not None:
            checks.append((field, _clean_text(target).lower()))

    filtered: list[dict] = []
    for item in findings:
        if not isinstance(item, dict):
            continue
        if all(_clean_text(item.get(field)).lower() == expected for field, expected in checks):
            filtered.append(item)
    return filtered


def sort_findings(
    findings: list[dict],
    *,
    by: str = "severity",
    reverse: bool = False,
) -> list[dict]:
    """Return findings sorted by ``severity``, ``confidence``, ``status``, ``category``, or ``finding_id``."""
    if by not in _SORT_KEYS:
        raise ValueError(f"Unsupported sort key {by!r}; expected one of {sorted(_SORT_KEYS)}")

    def _key(item: dict) -> tuple:
        finding_id = _clean_text(item.get("finding_id")).lower()
        if by == "severity":
            sev = _clean_text(item.get("severity")).lower()
            return (_SEVERITY_RANK.get(sev, len(SEVERITIES)), finding_id)
        if by == "confidence":
            conf = _clean_text(item.get("confidence")).lower()
            return (_CONFIDENCE_RANK.get(conf, len(CONFIDENCES)), finding_id)
        if by == "status":
            st = _clean_text(item.get("status")).lower()
            return (_STATUS_RANK.get(st, len(_STATUS_RANK)), finding_id)
        if by == "category":
            return (_clean_text(item.get("category")).lower(), finding_id)
        return (finding_id,)

    valid_items = [item for item in findings if isinstance(item, dict)]
    return sorted(valid_items, key=_key, reverse=reverse)


__all__ = [
    "CONFIDENCES",
    "EVIDENCE_STATUSES",
    "FINDING_STATUSES",
    "SEVERITIES",
    "extract_structured_findings",
    "filter_findings",
    "sort_findings",
]
