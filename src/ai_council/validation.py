"""Pure reply parsing, peer-review blinding/rotation, and schema/citation validation."""

from __future__ import annotations

import json
import re
from pathlib import Path

from .prompts import ROUNDS
from .source_pack import validate_evidence

MAX_INTAKE_TEXT = 600
MAX_INTAKE_OPTION = 200
MAX_INTAKE_ANSWER = 1000
ANSWER_SOURCES = {
    "user": "the user's own answer",
    "accepted": "the user accepted the intake recommendation",
    "assumed": "unconfirmed default; the user was not asked",
}
MAX_CRISP = 300          # one field of a disagreement; the prompt asks for 200
MAX_EXPLAINER = 4000     # one field of the plain-language answer
MAX_FOLLOW_UPS = 5       # follow-up questions per finished run
MAX_FOLLOW_UP_QUESTION = 4000


def _repair_json_strings(text: str, start: int = 0) -> tuple[str, int, bool]:
    """Escape unescaped quotes and raw control characters inside JSON string literals."""
    out: list[str] = []
    stack: list[list[str]] = []
    in_string = False
    in_key = False
    i = start
    n = len(text)
    while i < n:
        ch = text[i]
        if in_string:
            if ch == "\\" and i + 1 < n:
                out.append(text[i : i + 2])
                i += 2
                continue
            if ch == '"':
                j = i + 1
                while j < n and text[j] in " \t\r\n":
                    j += 1
                next_ch = text[j] if j < n else ""
                valid_follow = (":",) if in_key else (",", "}", "]", "")
                if next_ch in valid_follow:
                    in_string = False
                    out.append(ch)
                else:
                    out.append('\\"')
                i += 1
                continue
            if ch == "\n":
                out.append("\\n")
            elif ch == "\r":
                out.append("\\r")
            elif ch == "\t":
                out.append("\\t")
            elif ord(ch) < 0x20:
                out.append(f"\\u{ord(ch):04x}")
            else:
                out.append(ch)
            i += 1
            continue

        out.append(ch)
        if ch == "{":
            stack.append(["obj", "key"])
        elif ch == "[":
            stack.append(["arr", "value"])
        elif ch in ("}", "]"):
            if stack:
                stack.pop()
                if not stack:
                    return "".join(out), i + 1, True
        elif ch == ":":
            if stack and stack[-1][0] == "obj":
                stack[-1][1] = "value"
        elif ch == ",":
            if stack and stack[-1][0] == "obj":
                stack[-1][1] = "key"
        elif ch == '"':
            in_string = True
            in_key = bool(stack and stack[-1][0] == "obj" and stack[-1][1] == "key")
        i += 1
    return "".join(out), n, False


def _try_parse_candidate(candidate: str) -> dict | None:
    try:
        value = json.loads(candidate)
    except json.JSONDecodeError:
        repaired, _, _ = _repair_json_strings(candidate)
        try:
            value = json.loads(repaired)
        except json.JSONDecodeError:
            return None
    if not isinstance(value, dict):
        raise ValueError("Agent reply must be a JSON object")  # noqa: TRY004
    return value


def _recover_json(text: str, original_error: json.JSONDecodeError) -> dict:
    for match in re.finditer(r"```(?:json)?\s*(.*?)```", text, flags=re.DOTALL | re.IGNORECASE):
        candidate = match.group(1).strip()
        if candidate:
            parsed = _try_parse_candidate(candidate)
            if parsed is not None:
                return parsed

    decoder = json.JSONDecoder()
    pos = 0
    n = len(text)
    while pos < n:
        brace = text.find("{", pos)
        if brace == -1:
            break
        after = brace + 1
        while after < n and text[after] in " \t\r\n":
            after += 1
        if after >= n or text[after] not in ('"', "}"):
            pos = brace + 1
            continue
        try:
            value, _ = decoder.raw_decode(text, brace)
        except json.JSONDecodeError:
            repaired, end_pos, closed = _repair_json_strings(text, brace)
            try:
                value = json.loads(repaired)
            except json.JSONDecodeError:
                pos = end_pos if closed else brace + 1
                continue
        if not isinstance(value, dict):
            raise ValueError("Agent reply must be a JSON object")  # noqa: TRY004
        return value

    raise original_error


def parse_reply(text: str) -> dict:
    """Parse one JSON object reply from a model, stripping optional Markdown fences."""
    stripped = text.strip()
    if stripped.startswith("```json") and stripped.endswith("```"):
        stripped = stripped[7:-3].strip()
    elif stripped.startswith("```") and stripped.endswith("```"):
        stripped = stripped[3:-3].strip()
    try:
        value = json.loads(stripped)
    except json.JSONDecodeError as exc:
        return _recover_json(text, exc)
    if not isinstance(value, dict):
        raise ValueError("Agent reply must be a JSON object")  # noqa: TRY004
    return value


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _texts(value: object) -> bool:
    return isinstance(value, list) and bool(value) and all(_text(x) for x in value)


def _objects(value: dict, key: str) -> list[dict]:
    items = value.get(key)
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _printable(text: str) -> str:
    """Model text is shown on the user's console; drop control and escape characters."""
    return "".join(char if char.isprintable() or char in "\n\t" else " " for char in text).strip()


def check_intake(value: dict, limit: int) -> tuple[list[dict], list[str]]:
    """Return the questions that can be asked and what was wrong with the rest.

    The intake is advisory: a malformed assessment loses its questions and is
    reported, but does not stop the council from working on the task as written.
    """
    errors = []
    if not _text(value.get("summary")):
        errors.append("summary is required")
    for field in ("gaps", "suggested_context"):
        if not isinstance(value.get(field), list) or not all(_text(item) for item in value[field]):
            errors.append(f"{field} must be a list of strings (may be empty)")
    items = value.get("questions")
    if not isinstance(items, list):
        errors.append("questions must be a list (may be empty)")
        items = []
    if len(items) > limit:
        errors.append(f"{len(items)} questions were returned; only the first {limit} are asked")
    questions = []
    for index, item in enumerate(items[:limit]):
        fields = ("question", "why", "recommended", "reason")
        options = item.get("options", []) if isinstance(item, dict) else None
        if (
            not isinstance(options, list)
            or len(options) > 4
            or not all(_text(option) and len(option) <= MAX_INTAKE_OPTION for option in options)
            or not all(_text(item.get(field)) and len(item[field]) <= MAX_INTAKE_TEXT for field in fields)
        ):
            errors.append(f"questions[{index}] is malformed or too long and was not asked")
            continue
        question = {field: _printable(item[field]) for field in fields}
        question["options"] = [_printable(option) for option in options]
        if not all(question[field] for field in fields) or not all(question["options"]):
            errors.append(f"questions[{index}] has no printable text and was not asked")
            continue
        questions.append(question)
    return questions, errors


def validate_intake_answers(questions: list[dict], replies: object) -> list[dict]:
    """Pair each asked question with its answer and where the answer came from."""
    if not isinstance(replies, list) or len(replies) != len(questions):
        raise ValueError("Intake answers do not match the questions asked")
    answers = []
    for question, reply in zip(questions, replies):
        source = reply.get("source") if isinstance(reply, dict) else None
        if source not in ANSWER_SOURCES:
            raise ValueError("Intake answer has an unknown source")
        text = reply.get("answer") if source == "user" else question["recommended"]
        text = _printable(text) if isinstance(text, str) else ""
        if not text or len(text) > MAX_INTAKE_ANSWER:
            raise ValueError(f"Intake answers must be 1..{MAX_INTAKE_ANSWER} printable characters")
        answers.append({"question": question["question"], "answer": text, "source": source})
    return answers


def recommended_level(assessment: dict) -> tuple[str | None, str]:
    """The intake's reasoning level and its one-sentence reason, or (None, "")."""
    value = assessment.get("reasoning")
    if (
        isinstance(value, dict)
        and isinstance(value.get("level"), str)
        and value["level"] in ROUNDS
        and _text(value.get("reason"))
        and len(value["reason"]) <= MAX_INTAKE_TEXT
    ):
        return value["level"], _printable(value["reason"])
    return None, ""


def peer_view(
    role: str,
    specialists: tuple[str, ...],
    previous: dict,
    iteration: int,
) -> tuple[list[dict], dict[str, str]]:
    """Other specialists' findings without their authors, and each label's real finding ID.

    A reviewer tends to favour what it reads first. Each reader therefore starts
    with a different specialist's findings and the order reverses every round,
    so every specialist's work is read first by exactly one reviewer.
    """
    start = specialists.index(role)
    others = [specialists[(start + step) % len(specialists)] for step in range(1, len(specialists))]
    if iteration % 2:
        others.reverse()
    view, labels = [], {}
    for other in others:
        for item in _objects(previous.get(other, {}), "findings"):
            if _text(item.get("id")):
                label = f"F{len(view) + 1}"
                labels[label] = item["id"]
                view.append({**item, "id": label})
    return view, labels


def named_responses(reply: dict, labels: dict[str, str]) -> dict:
    """A copy of a specialist reply whose peer responses name real finding IDs."""
    responses = reply.get("peer_responses")
    if not isinstance(responses, list):
        return reply
    return {
        **reply,
        "peer_responses": [
            {**item, "finding_id": labels.get(item["finding_id"], item["finding_id"])}
            if isinstance(item, dict) and isinstance(item.get("finding_id"), str)
            else item
            for item in responses
        ],
    }


def check_disagreements(value: dict) -> tuple[list[dict], list[str]]:
    """Up to three short disagreements to show, and what was wrong with the rest."""
    items = value.get("disagreements")
    if not isinstance(items, list):
        return [], ["disagreements must be a list (may be empty)"]
    errors = [f"{len(items)} disagreements were returned; only the first 3 are shown"] if len(items) > 3 else []
    fields = ("topic", "positions", "chosen", "settle")
    kept = []
    for index, item in enumerate(items[:3]):
        if not isinstance(item, dict) or not all(
            _text(item.get(field)) and len(item[field]) <= MAX_CRISP for field in fields
        ):
            errors.append(
                f"disagreements[{index}] is malformed or over {MAX_CRISP} characters and is not shown"
            )
        else:
            kept.append({field: _printable(item[field]) for field in fields})
    return kept, errors


def check_objections(value: dict) -> tuple[list[dict], list[str]]:
    """The devil's advocate's usable objections with host-assigned IDs."""
    items = value.get("objections")
    if not isinstance(items, list):
        return [], ["objections must be a list"]
    errors = [f"{len(items)} objections were returned; only the first 3 are used"] if len(items) > 3 else []
    kept = []
    for index, item in enumerate(items[:3]):
        if not isinstance(item, dict) or not all(
            _text(item.get(field)) and len(item[field]) <= MAX_INTAKE_TEXT
            for field in ("objection", "if_right")
        ):
            errors.append(f"objections[{index}] is malformed or too long and was not used")
        else:
            kept.append(
                {
                    "id": f"objection-{len(kept) + 1}",
                    "objection": _printable(item["objection"]),
                    "if_right": _printable(item["if_right"]),
                }
            )
    if not kept:
        errors.append("no usable objection was returned; the draft went unchallenged")
    return kept, errors


def check_objection_responses(value: dict, objections: list[dict]) -> tuple[list[dict], list[str]]:
    """The coordinator's answer to each objection, and a host issue per unanswered one."""
    answered = {}
    for item in _objects(value, "objection_responses"):
        if (
            isinstance(item.get("id"), str)
            and item.get("verdict") in ("accepted", "rejected")
            and _text(item.get("response"))
        ):
            answered.setdefault(
                item["id"],
                {"id": item["id"], "verdict": item["verdict"], "response": item["response"].strip()},
            )
    identities = [objection["id"] for objection in objections]
    return (
        [answered[identity] for identity in identities if identity in answered],
        [
            f"objection_responses needs an accepted or rejected response to {identity}"
            for identity in identities
            if identity not in answered
        ],
    )


def check_explainer(value: dict) -> dict:
    """The plain-language answer; a field that cannot be used is left empty and reported."""
    result, errors = {}, []
    for field, required in (("plain_answer", True), ("example", False), ("next_step", True)):
        text = value.get(field)
        usable = isinstance(text, str) and len(text) <= MAX_EXPLAINER and (bool(text.strip()) or not required)
        result[field] = text.strip() if usable else ""
        if not usable:
            errors.append(f"{field} is missing or over {MAX_EXPLAINER} characters")
    return {**result, "errors": errors}


def check_reply(
    role: str,
    value: dict,
    manifest: dict,
    run_dir: Path,
    peer_ids: set[str] | None = None,
    every_peer: bool = False,
) -> list[str]:
    """Ground citations and check the public proposal contract, not its conclusions.

    With ``every_peer`` a specialist must respond to each peer finding and name
    its weakest point, so a reviewer cannot stop at the first one it reads.
    """
    errors = []
    citations_required = bool(manifest["files"])
    if value.get("verification_status") != "reasoned_only":
        errors.append("verification_status must be reasoned_only: no independent execution occurred")
    if not _text(value.get("summary")):
        errors.append("summary is required")
    key = "recommendations" if role == "coordinator" else "findings"
    items = value.get(key)
    minimum = 3 if role == "coordinator" else 1
    if not isinstance(items, list) or not minimum <= len(items) <= 6:
        errors.append(f"{key} must contain {minimum}..6 items")
        items = []
    seen = set()
    for index, item in enumerate(items):
        tag = f"{key}[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{tag} must be an object")
            continue
        identity = item.get("finding_id" if role == "coordinator" else "id")
        if not _text(identity) or identity in seen:
            errors.append(f"{tag} needs a unique finding identity")
        else:
            seen.add(identity)
        fields = (
            ("title", "rationale")
            if role == "coordinator"
            else ("title", "analysis", "proposal", "rationale")
        )
        for field in fields:
            if not _text(item.get(field)):
                errors.append(f"{tag}.{field} is required")
        if role != "coordinator" and _text(identity) and not identity.startswith(role + "-"):
            errors.append(f"{tag}.id must start with {role}-")
        if role == "coordinator" and item.get("decision") not in ("propose", "verify_first", "reject"):
            errors.append(f"{tag}.decision is invalid")
        for field in ("risks", "validation"):
            if not _texts(item.get(field)):
                errors.append(f"{tag}.{field} needs nonempty strings")
        citations = item.get("evidence")
        if not citations_required:
            if not isinstance(citations, list) or citations != []:
                errors.append(f"{tag}.evidence must be [] when no reference files were supplied")
        elif not isinstance(citations, list) or not 1 <= len(citations) <= 5:
            errors.append(f"{tag}.evidence needs 1..5 context citations")
        else:
            for citation in citations:
                if not isinstance(citation, dict):
                    errors.append(f"{tag}.evidence must contain objects")
                else:
                    errors.extend(
                        f"{tag}: {error}" for error in validate_evidence(manifest, run_dir, citation)
                    )
    if role == "coordinator":
        if not _text(value.get("answer")):
            errors.append("answer must contain the requested deliverable")
        if not isinstance(value.get("complete"), bool):
            errors.append("complete must be a boolean")
        for field in ("unresolved", "next_questions"):
            if not isinstance(value.get(field), list) or not all(_text(item) for item in value[field]):
                errors.append(f"{field} must be a list of strings (may be empty)")
    elif peer_ids is not None:
        responses = value.get("peer_responses")
        if not isinstance(responses, list) or not (responses or (every_peer and not peer_ids)):
            errors.append("At least one response to another specialist is required")
        else:
            for response in responses:
                if (
                    not isinstance(response, dict)
                    or not _text(response.get("finding_id"))
                    or response["finding_id"] not in peer_ids
                ):
                    errors.append("Peer response must name an actual other specialist finding")
                elif response.get("verdict") not in ("support", "challenge", "uncertain") or not _text(
                    response.get("reason")
                ):
                    errors.append("Peer response needs verdict and evidence-specific reason")
                elif every_peer and not _text(response.get("weakness")):
                    errors.append("Peer response must name the finding's weakest point in weakness")
            unanswered = len(
                peer_ids
                - {
                    response["finding_id"]
                    for response in responses
                    if isinstance(response, dict) and isinstance(response.get("finding_id"), str)
                }
            )
            if every_peer and unanswered:
                errors.append(f"Respond to every peer finding; {unanswered} had no response")
    return errors
