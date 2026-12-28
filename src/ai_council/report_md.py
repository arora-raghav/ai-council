"""Pure Markdown report renderer from saved council state."""

from __future__ import annotations

import re
from contextlib import suppress
from pathlib import Path

from .citations import verify_state_citations
from .config import DEFAULT_CONFIGURATION
from .findings import extract_structured_findings
from .prompts import LEVEL_WORDS
from .usage import summarize_run_usage
from .validation import ANSWER_SOURCES

_UNSAFE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\ud800-\udfff]")
_MARKDOWN_SPECIAL = re.compile(r"([\\\[\]`*])")
_HTML_TAG = re.compile(r"<(?=[/!?a-zA-Z])")
_MD_LINK_SCHEME = re.compile(r"(!?\[[^\]\n]*\])\(([^)\n]*)\)")


def _clean(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return _UNSAFE.sub("", value.replace("\r\n", "\n").replace("\r", "\n")).strip()


def _md_code(value: object) -> str:
    """Return one line of text safe inside inline Markdown backticks."""
    cleaned = _clean(value)
    return " ".join(cleaned.split()).replace("`", "'") if cleaned else ""


def _md_inline(value: object) -> str:
    """Return one line of Markdown-safe text: control/bidi stripped, link and HTML syntax escaped."""
    cleaned = _clean(value)
    if not cleaned:
        return ""
    collapsed = " ".join(cleaned.split()).replace("<", "&lt;").replace(">", "&gt;")
    return _MARKDOWN_SPECIAL.sub(r"\\\1", collapsed)


def _md_block(value: object) -> str:
    """Neutralize raw HTML tags, unsafe schemes, and bidi overrides while keeping Markdown blocks."""
    cleaned = _clean(value)
    if not cleaned:
        return ""
    neutralized = _HTML_TAG.sub("&lt;", cleaned)

    def _safe_link(match: re.Match[str]) -> str:
        label, target = match.group(1), match.group(2)
        stripped = target.strip().lower()
        if not stripped.startswith(("https://", "http://")):
            return "\\" + label + "(" + target + ")"
        return match.group(0)

    return _MD_LINK_SCHEME.sub(_safe_link, neutralized)


def _objects(value: dict, key: str) -> list[dict]:
    items = value.get(key)
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _safe_citation_results(run_dir: Path, state: dict, manifest: dict | None) -> dict | None:
    if manifest is None and not (run_dir / "manifest.json").is_file():
        return None
    try:
        return verify_state_citations(run_dir, state, manifest=manifest)
    except Exception:  # noqa: BLE001 - partial/synthetic states must still render report.md
        return None


def _safe_usage_summary(run_dir: Path, state: dict) -> dict | None:
    if not isinstance(state.get("operations"), dict) or not state["operations"]:
        return None
    try:
        return summarize_run_usage(run_dir, state=state)
    except Exception:  # noqa: BLE001 - partial/synthetic states must still render report.md
        return None


def write_report(
    run_dir: Path,
    state: dict,
    amp_url: str = "",
    *,
    manifest: dict | None = None,
) -> Path:
    """Render ``report.md`` inside ``run_dir`` from ``state`` and return its path."""
    configuration = state.get("configuration", DEFAULT_CONFIGURATION)
    origin = amp_url.strip().rstrip("/") if isinstance(amp_url, str) and amp_url.strip() else ""
    threads = state.get("threads") if isinstance(state.get("threads"), dict) else {}
    operations = state.get("operations") if isinstance(state.get("operations"), dict) else {}
    iterations = state.get("iterations") if isinstance(state.get("iterations"), list) else []

    def _thread_ref(role: str) -> str:
        thread = threads.get(role)
        if not isinstance(thread, str) or not thread.strip():
            return "Not started"
        if origin:
            return f"[Open thread]({origin}/threads/{thread.strip()})"
        return f"Thread `{_md_code(thread)}`"

    lines = [
        "# Four-thread task council",
        "",
        f"Status: **{state['status']}**",
        "",
        "This is a reasoned deliverable, not independently verified execution.",
        f"Snapshot SHA-256: `{_md_code(state.get('snapshot_sha256', ''))}`",
        "",
        "## Task",
        "",
        _md_block(configuration.get("prompt", "")),
        "",
        "## Participants",
        "",
    ]
    models = state.get("models", configuration.get("models", {}))
    if isinstance(models, dict):
        for role, model in models.items():
            lines.append(f"- {_md_inline(role)}: `{_md_code(model)}` — {_thread_ref(role)}")
    for name, job in (
        ("intake", "asks the user before the council starts"),
        ("advocate", "argues against the draft answer"),
        ("explainer", "rewrites the final answer in plain language"),
    ):
        if name in configuration and isinstance(configuration[name], dict):
            lines.append(
                f"- {name} ({job}): `{_md_code(configuration[name].get('model', ''))}`, {_thread_ref(name)}"
            )

    reasoning = state.get("reasoning")
    if isinstance(reasoning, dict) and reasoning.get("level") in LEVEL_WORDS:
        chosen = {
            "fixed": "set for this run",
            "user": "chosen by the user",
            "recommended": "recommended by the intake",
        }.get(reasoning.get("source"), "configured")
        reason_text = _md_inline(reasoning.get("reason", ""))
        lines += [
            "",
            f"Reasoning level: **{reasoning['level']}** ({LEVEL_WORDS[reasoning['level']]}; {chosen}). {reason_text}".rstrip(),
        ]

    intake = configuration.get("intake")
    if intake:
        lines += ["", "## Prompt intake", ""]
        intake_state = state.get("intake") if isinstance(state.get("intake"), dict) else {}
        rounds = intake_state.get("rounds") if isinstance(intake_state.get("rounds"), list) else []
        if not rounds:
            lines.append("The intake has not assessed the task yet.")
        for entry in rounds:
            assessment = entry.get("assessment", {})
            summary = _md_inline(assessment.get("summary")) or "No usable assessment was returned."
            lines += [summary, ""]
            for title, field in (
                ("What the council would have to guess", "gaps"),
                ("Context that would help a new run", "suggested_context"),
            ):
                items = assessment.get(field)
                if isinstance(items, list) and items:
                    lines += [title + ":"] + [f"- {_md_inline(item)}" for item in items] + [""]
            for answer in entry.get("answers", []):
                source_label = ANSWER_SOURCES.get(answer.get("source"), "unknown source")
                lines += [
                    f"- **{_md_inline(answer.get('question', ''))}**",
                    f"  {_md_inline(answer.get('answer', ''))} ({source_label})",
                ]
            if entry.get("questions") and "answers" not in entry:
                lines.append("The intake's questions have not been answered yet.")
            lines += [f"- Intake limit: {_md_inline(error)}" for error in entry.get("errors", [])]
            lines.append("")
        if rounds and not any(entry.get("questions") for entry in rounds):
            lines.append("The intake asked no questions; the council worked from the task as written.")

    final = state.get("coordinator") if isinstance(state.get("coordinator"), dict) else {}
    if state.get("status") == "blocked":
        lines += ["", "## Execution blocker", ""]
        for name, operation in operations.items():
            if isinstance(operation, dict) and operation.get("status") != "done":
                detail = operation.get("error_detail", operation.get("error_type", "Outcome unknown"))
                lines.append(f"- {_md_inline(name)}: {_md_inline(detail)}")
        lines.append(
            "No completed council synthesis is accepted. Inspect and reconcile saved threads before any further model call."
        )

    accepted = state.get("status") == "complete"
    plain = state.get("explainer") if isinstance(state.get("explainer"), dict) else {}
    plain_answer = _md_inline(plain.get("plain_answer"))
    if plain_answer:
        lines += [
            "",
            "## In plain words" if accepted else "## In plain words (draft, not accepted)",
            "",
            plain_answer,
        ]
        example = _md_inline(plain.get("example"))
        if example:
            lines += ["", "Example: " + example]
        next_step = _md_inline(plain.get("next_step"))
        if next_step:
            lines += ["", "What to do first: " + next_step]

    if "disagreements" in state and isinstance(state["disagreements"], list):
        lines += ["", "## Where they disagreed", ""]
        lines += [
            f"- **{_md_inline(item.get('topic', ''))}**: {_md_inline(item.get('positions', ''))} "
            f"Chosen: {_md_inline(item.get('chosen', ''))} "
            f"To settle it: {_md_inline(item.get('settle', ''))}"
            for item in state["disagreements"]
            if isinstance(item, dict)
        ]
        if not state["disagreements"]:
            lines.append("No real disagreement was reported.")

    advocate_state = state.get("advocate") if isinstance(state.get("advocate"), dict) else {}
    objections = (
        advocate_state.get("objections")
        if isinstance(advocate_state.get("objections"), list)
        else []
    )
    if objections:
        responses = {
            item["id"]: item
            for item in state.get("objection_responses", [])
            if isinstance(item, dict) and "id" in item
        }
        lines += ["", "## Devil's advocate", ""]
        for item in objections:
            response = responses.get(item.get("id"))
            lines += [
                f"- **{_md_inline(item.get('objection', ''))}** If right: {_md_inline(item.get('if_right', ''))}",
                f"  {str(response.get('verdict', '')).capitalize()}: {_md_inline(response.get('response', ''))}"
                if response
                else "  Not answered.",
            ]

    lines += [
        "",
        "## Answer" if accepted else "## Draft answer (not accepted)",
        "",
        _md_block(final.get("answer")) or "No completed answer yet.",
    ]
    lines += [
        "",
        "## Recommendation" if accepted else "## Draft recommendations (not accepted)",
        "",
        _md_inline(final.get("summary")) or "No completed synthesis yet.",
    ]
    citation_results = _safe_citation_results(run_dir, state, manifest)
    structured_findings = extract_structured_findings(state, citation_results=citation_results)
    structured_by_idx = {idx: entry for idx, entry in enumerate(structured_findings)}
    rec_citations = (
        citation_results.get("recommendations", [])
        if isinstance(citation_results, dict) and isinstance(citation_results.get("recommendations"), list)
        else []
    )
    for idx, item in enumerate(_objects(final, "recommendations")):
        structured = structured_by_idx.get(idx, {})
        lines += [
            "",
            f"### {_md_inline(item.get('finding_id', '?'))}: {_md_inline(item.get('title', ''))}",
            "",
            f"Decision: {_md_inline(item.get('decision', '?'))}",
        ]
        meta_parts: list[str] = []
        for label, key in (
            ("Status", "status"),
            ("Severity", "severity"),
            ("Confidence", "confidence"),
            ("Category", "category"),
        ):
            val = structured.get(key)
            if isinstance(val, str) and val and val != "unspecified" and not (key == "category" and val == "general"):
                meta_parts.append(f"{label}: {_md_inline(val)}")
        if meta_parts:
            lines.append(" · ".join(meta_parts))
        lines += [
            "",
            _md_inline(item.get("rationale", "")),
        ]
        for field in ("risks", "validation"):
            lines += ["", field.title() + ":"]
            if isinstance(item.get(field), list):
                lines += [f"- {_md_inline(value)}" for value in item[field]]
        lines += ["", "Evidence:"]
        item_verifications = rec_citations[idx] if idx < len(rec_citations) and isinstance(rec_citations[idx], list) else []
        for ev_idx, citation in enumerate(_objects(item, "evidence")):
            base_ref = f"`{_md_code(citation.get('path'))}:{citation.get('start_line')}-{citation.get('end_line')}`"
            if ev_idx < len(item_verifications) and isinstance(item_verifications[ev_idx], dict):
                ver = item_verifications[ev_idx]
                ver_status = _md_inline(ver.get("status", ""))
                ver_reason = _md_inline(ver.get("reason", ""))
                if ver_status == "exact":
                    lines.append(f"- {base_ref} (verified: exact)")
                elif ver_status:
                    suffix = f" ({ver_status}: {ver_reason})" if ver_reason else f" ({ver_status})"
                    lines.append(f"- {base_ref}{suffix}")
                else:
                    lines.append(f"- {base_ref}")
            else:
                lines.append(f"- {base_ref}")

    lines += ["", "## Remaining uncertainties", ""]
    if isinstance(final.get("unresolved"), list):
        lines += [f"- {_md_inline(value)}" for value in final["unresolved"]]

    if state.get("follow_ups"):
        lines += ["", "## Follow-up questions", ""]
        for item in state["follow_ups"]:
            if not isinstance(item, dict):
                continue
            answer_text = _md_inline(item.get("answer")) or "Not answered."
            lines += [
                f"- **{_md_inline(item.get('question', ''))}**",
                "  " + answer_text + (" This needs a new council run." if item.get("needs_new_run") else ""),
            ]

    lines += ["", "## Peer discussion", ""]
    for iteration in iterations:
        if not isinstance(iteration, dict):
            continue
        analyses = iteration.get("analyses")
        if not isinstance(analyses, dict):
            continue
        for role, analysis in analyses.items():
            if not isinstance(analysis, dict):
                continue
            for response in _objects(analysis, "peer_responses"):
                lines.append(
                    f"- Iteration {iteration.get('iteration')}, {_md_inline(role)} -> "
                    f"{_md_inline(response.get('finding_id'))}: **{_md_inline(response.get('verdict'))}**. "
                    f"{_md_inline(response.get('reason'))}"
                )

    if state.get("qualification_notes"):
        lines += ["", "## Qualification limits", ""]
        lines += [f"- {_md_inline(note)}" for note in state["qualification_notes"]]

    lines += ["", "## Host verification", ""]
    lines += [f"- {_md_inline(value)}" for value in state.get("verification_errors", [])]
    for label, errors in (
        ("Disagreement", state.get("disagreement_errors") or []),
        ("Devil's advocate", advocate_state.get("errors") or []),
        ("Plain-language", plain.get("errors") or []),
    ):
        lines += [f"- {label} limit: {_md_inline(error)}" for error in errors]

    if accepted:
        critiques = "peer critiques, " if len(iterations) > 1 else ""
        lines.append(
            f"- Passed: response contract, {critiques}all roles and a distinct thread for each of them."
        )
        if configuration.get("context_files"):
            lines.append("- Passed: exact citations against the selected context snapshot.")

    if isinstance(citation_results, dict):
        csum = citation_results.get("summary")
        if isinstance(csum, dict) and csum.get("total", 0) > 0:
            lines.append(
                "- Citations verified against snapshot: "
                f"{csum.get('exact', 0)} exact, "
                f"{csum.get('approximate', 0)} approximate, "
                f"{csum.get('missing', 0)} missing, "
                f"{csum.get('stale', 0)} stale, "
                f"{csum.get('invalid', 0)} invalid."
            )

    lines += [
        "",
        f"Model calls recorded: {len(operations)}. Analysis iterations recorded: {len(iterations)}.",
    ]
    usage_summary = _safe_usage_summary(run_dir, state)
    if isinstance(usage_summary, dict):
        totals = usage_summary.get("totals", {})
        parts: list[str] = []
        if totals.get("total_tokens") is not None:
            in_tok = totals.get("input_tokens")
            out_tok = totals.get("output_tokens")
            if in_tok is not None and out_tok is not None:
                parts.append(f"{totals['total_tokens']} tokens ({in_tok} in / {out_tok} out)")
            else:
                parts.append(f"{totals['total_tokens']} tokens")
        if totals.get("total_duration_ms") is not None:
            parts.append(f"duration {totals['total_duration_ms']} ms")
        if totals.get("estimated_cost_usd") is not None:
            parts.append(f"est. cost ${totals['estimated_cost_usd']:.4f}")
        if parts:
            avail = _md_inline(totals.get("usage_availability", "partial"))
            lines.append(
                f"Usage & latency ({avail}; estimated): " + ", ".join(parts) + "."
            )
    if state.get("diagnostic_turns"):
        lines += [
            "",
            f"Additional manually initiated diagnostic turns: {len(state['diagnostic_turns'])}.",
            "Reconciled or diagnostic turns may have unavailable usage; no complete usage or cost total is claimed.",
        ]
    if state.get("recovery_attempts"):
        lines += ["", f"Additional manually initiated recovery attempts: {len(state['recovery_attempts'])}."]
    lines += [
        "",
        "Remote-tool isolation and absence of remote access are not established.",
        "The client requests disabled tools and rejects any exposed tools or tool-use events it observes.",
        "Local tool settings are not a sandbox and do not disable server-managed MCP tools.",
        "Host checks establish the response contract and any citation grounding, not semantic correctness.",
        "",
    ]

    report_path = run_dir / "report.md"
    temporary = report_path.with_suffix(".md.tmp")
    try:
        temporary.write_text("\n".join(lines), encoding="utf-8")
        temporary.replace(report_path)
    except BaseException:
        with suppress(OSError):
            temporary.unlink(missing_ok=True)
        raise
    return report_path
