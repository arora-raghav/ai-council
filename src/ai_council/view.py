"""Static HTML views of saved council runs: one page per run and a decision log.

Standard library only (plus workspace helpers): no network, no JavaScript, no
external fonts or images. Each run's state.json becomes a report.html beside it;
the runs folder gets index.html and decisions.md. Every value read from
state.json is treated as untrusted text and escaped before it is shown. Output
is derived entirely from the state files, so regenerating gives the same bytes.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import webbrowser
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

from .citations import verify_state_citations
from .usage import summarize_run_usage
from .workspace import current_origin, get_runs_dir, validate_origin

_THREAD_ID = re.compile(r"T-[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_CSP = "default-src 'none'; style-src 'unsafe-inline'"
_DOT = " \u00b7 "

# Control characters (except tab and newline), bidirectional overrides and lone surrogates.
_UNSAFE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\ud800-\udfff]")
_CODE_SPAN = re.compile(r"`([^`\n]+)`")
_LINK = re.compile(r"!?\[([^\]\n]{0,300})\]\((?:[^()\n]|\([^()\n]*\)){0,2000}\)")
_BOLD = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
_FENCE = re.compile(r"(`{3,}|~{3,})(.*)")
_HEADING = re.compile(r"(#{1,6})\s+(.*)")
_RULE = re.compile(r"-{3,}|\*{3,}|_{3,}")
_ITEM = re.compile(r"([-*+]|\d{1,9}[.)])\s+(.*)")
_SENTENCE_END = re.compile(r"(?<!e\.g\.)(?<!i\.e\.)(?<!vs\.)(?<=[.!?])\s+")
_MARKDOWN_SPECIAL = re.compile(r"([\\\[\]<>`*])")

_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_STATUS = {
    "complete": ("Finished", "ok"),
    "iteration_limit": ("Stopped at the round limit: draft, not accepted", "warn"),
    "blocked": ("Stopped by an error", "bad"),
    "running": ("Not finished", "info"),
}
_UNKNOWN_STATUS = ("Status not recorded", "info")
_DRAFT = {
    "iteration_limit": "Draft. The council reached its round limit and its checks did not "
    "accept this answer.",
    "blocked": "Draft. The run stopped on an error, so the checks did not accept this answer.",
}
_DRAFT_DEFAULT = "Draft. The run has not finished, so the checks did not accept this answer."
_NO_ANSWER = "No answer was saved for this run."
_LEVELS = ("low", "medium", "high")
_LEVEL_SOURCE = {
    "recommended": "the suggested level",
    "user": "you chose it",
    "fixed": "fixed for this run",
}
_ANSWER_SOURCE = {
    "user": "you typed this",
    "accepted": "you accepted the suggestion",
    "assumed": "assumed, you were not asked",
}
_VERDICT = {"accepted": ("Accepted", "ok"), "rejected": ("Rejected", "info")}
_DECISION = {
    "propose": ("Proposed", "ok"),
    "verify_first": ("Check first", "warn"),
    "measure_first": ("Measure first", "warn"),
    "reject": ("Rejected", "info"),
}
_HELPERS = ("intake", "advocate", "explainer")
_ROLE_WORDS = {
    "coordinator": "Coordinator (wrote the answer)",
    "intake": "Intake (asked you questions)",
    "advocate": "Devil's advocate",
    "explainer": "Plain-language writer",
}

_CSS = """
:root{color-scheme:light dark;--bg:#fafaf8;--fg:#1c1e21;--muted:#59606a;--line:#d9dde2;
--card:#ffffff;--accent:#0b57b0;--code:#eef0f3;--ok-bg:#d9f2e0;--ok-fg:#0d5524;
--warn-bg:#fcebc0;--warn-fg:#664400;--bad-bg:#fad9d6;--bad-fg:#84190f;--info-bg:#dde7f7;
--info-fg:#1c3d74}
@media (prefers-color-scheme:dark){:root{--bg:#16181b;--fg:#e8eaed;--muted:#a4abb3;
--line:#363a40;--card:#1e2125;--accent:#8fbcff;--code:#272b31;--ok-bg:#12381f;--ok-fg:#a6e4b7;
--warn-bg:#40300a;--warn-fg:#f5d68d;--bad-bg:#47181a;--bad-fg:#f8b6b0;--info-bg:#1b2c4a;
--info-fg:#b7cef8}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);overflow-wrap:anywhere;
font:16px/1.65 system-ui,-apple-system,"Segoe UI",Roboto,Helvetica,Arial,sans-serif}
main{max-width:820px;margin:0 auto;padding:20px 20px 64px}
a{color:var(--accent)}
h1{font-size:1.05rem;margin:14px 0 6px;color:var(--muted);font-weight:600}
h1.title{font-size:1.7rem;color:var(--fg);margin:8px 0 4px;line-height:1.25}
h2{font-size:1.25rem;margin:0 0 10px;line-height:1.3}
h3{font-size:1.05rem;margin:18px 0 6px}
h4,h5,h6{font-size:1rem;margin:14px 0 4px}
p{margin:0 0 10px}
ul,ol{margin:0 0 10px;padding-left:1.4em}
li{margin:3px 0}
section,article{background:var(--card);border:1px solid var(--line);border-radius:10px;
padding:16px 18px 8px;margin:16px 0}
article h2{font-size:1.1rem;margin-bottom:6px}
.nav,.meta,.note,.src,.folder,footer{color:var(--muted);font-size:.9rem}
.meta{margin:6px 0}
.question{white-space:pre-wrap;font-size:1.2rem;line-height:1.45;margin:0 0 10px}
.badge{display:inline-block;padding:1px 10px;border-radius:999px;font-size:.8rem;
font-weight:600;line-height:1.6;background:var(--info-bg);color:var(--info-fg)}
.ok{background:var(--ok-bg);color:var(--ok-fg)}
.warn{background:var(--warn-bg);color:var(--warn-fg)}
.bad{background:var(--bad-bg);color:var(--bad-fg)}
.draft{background:var(--warn-bg);color:var(--warn-fg);border-radius:6px;padding:6px 10px;
font-weight:600}
.k{font-weight:600;color:var(--muted)}
.tight{list-style:none;padding:0}
.tight>li{margin:0 0 10px;padding-left:12px;border-left:3px solid var(--line);line-height:1.5}
.tight div{margin:1px 0}
.tight ul{margin:0 0 4px}
dl{margin:0 0 10px}
dt{font-weight:600;margin-top:10px}
dd{margin:2px 0 0 0}
.src{white-space:nowrap}
code,pre{font-family:ui-monospace,Consolas,"Cascadia Mono",Menlo,monospace;font-size:.9em}
code{background:var(--code);border-radius:4px;padding:1px 4px}
pre{background:var(--code);border-radius:6px;padding:10px 12px;overflow-x:auto;
overflow-wrap:normal;line-height:1.45}
pre code{background:none;padding:0}
hr{border:0;border-top:1px solid var(--line);margin:14px 0}
details{border:1px solid var(--line);border-radius:10px;background:var(--card);margin:10px 0;
padding:0 18px}
summary{cursor:pointer;font-weight:600;padding:10px 0}
details[open]>summary{border-bottom:1px solid var(--line);margin-bottom:12px}
details.inline,footer details{border:0;background:none;padding:0;margin:0 0 10px}
details.inline>summary,footer summary{font-weight:400;color:var(--accent);padding:0}
details.inline[open]>summary,footer details[open]>summary{border:0;margin-bottom:6px}
footer{margin-top:24px}
@media (max-width:520px){main{padding:12px 12px 48px}section,article{padding:12px 12px 4px}
.question{font-size:1.05rem}h1.title{font-size:1.4rem}}
""".strip()


# ---------------------------------------------------------------------------------------------
# Reading untrusted values


def _text(value: object) -> str:
    """Return a cleaned string, or an empty string for anything that is not a string."""
    if not isinstance(value, str):
        return ""
    return _UNSAFE.sub("", value.replace("\r\n", "\n").replace("\r", "\n")).strip()


def _one_line(value: object) -> str:
    """Return cleaned text with every run of whitespace, including newlines, as one space."""
    return " ".join(_text(value).split())


def _dict(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _list(value: object) -> list:
    return value if isinstance(value, list) else []


def _lines(value: object) -> list[str]:
    """Return the non-empty one-line strings of a list, ignoring everything else."""
    return [line for line in (_one_line(item) for item in _list(value)) if line]


def _cut(text: str, limit: int) -> str:
    """Shorten text to about limit characters, ending with an ellipsis when cut."""
    if len(text) <= limit:
        return text
    head = text[: limit - 1]
    space = head.rfind(" ")
    if space >= limit - 25:
        head = head[:space]
    return head.rstrip(" ,;:") + "\u2026"


def _parse_time(value: object) -> datetime | None:
    """Parse an ISO 8601 time into UTC; a time without an offset is taken as UTC."""
    text = _text(value)
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        parsed = parsed.astimezone(UTC)
        parsed.timestamp()
    except (ValueError, OverflowError, OSError):
        return None
    return parsed


def _show_time(when: datetime) -> str:
    """Format a time in this computer's time zone, for example 7 Dec 2026, 14:15."""
    try:
        local = when.astimezone()
    except (ValueError, OverflowError, OSError):
        local = when
    return f"{local.day} {_MONTHS[local.month - 1]} {local.year}, {local:%H:%M}"


def _load_state(run_dir: Path) -> dict:
    """Return a run's state; raise ValueError when it is unreadable or not a JSON object."""
    try:
        state = json.loads((run_dir / "state.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError) as error:
        raise ValueError(f"state.json in {run_dir.name!r} could not be read") from error
    if not isinstance(state, dict):
        raise ValueError(f"state.json in {run_dir.name!r} is not a JSON object")  # noqa: TRY004
    return state


def _resolve_amp_url(amp_url: str) -> str:
    if amp_url:
        return validate_origin(amp_url)
    return current_origin()


# ---------------------------------------------------------------------------------------------
# Safe Markdown subset


def _plain_inline(text: str) -> str:
    return _BOLD.sub(r"<strong>\1</strong>", html.escape(_LINK.sub(r"\1", text)))


def _inline(text: str) -> str:
    """Escape one line, then render inline code and bold. Links and images keep text only."""
    parts: list[str] = []
    last = 0
    for match in _CODE_SPAN.finditer(text):
        parts.append(_plain_inline(text[last : match.start()]))
        parts.append(f"<code>{html.escape(match.group(1))}</code>")
        last = match.end()
    parts.append(_plain_inline(text[last:]))
    return "".join(parts)


def _markdown(text: str, top: int = 3) -> str:
    """Render paragraphs, headings, lists, fenced code, inline code and bold, all escaped.

    Headings start at level top so they sit below the page's own section titles. Anything
    outside this subset is shown as escaped text.
    """
    out: list[str] = []
    paragraph: list[str] = []
    lists: list[tuple[int, str]] = []
    blank = False

    def end_paragraph() -> None:
        if paragraph:
            out.append("<p>" + "<br>\n".join(paragraph) + "</p>")
            paragraph.clear()

    def end_lists(keep_indent: int = -1) -> None:
        while lists and lists[-1][0] > keep_indent:
            out.append(f"</li></{lists.pop()[1]}>")

    rows = text.split("\n")
    index = 0
    while index < len(rows):
        raw = rows[index].expandtabs(4)
        index += 1
        stripped = raw.strip()
        indent = len(raw) - len(raw.lstrip(" "))
        if not stripped:
            end_paragraph()
            blank = True
            continue

        fence = _FENCE.fullmatch(stripped)
        if fence and not (fence.group(1)[0] == "`" and "`" in fence.group(2)):
            marker = fence.group(1)
            end_paragraph()
            if not (lists and indent > lists[-1][0]):
                end_lists()
            code: list[str] = []
            while index < len(rows):
                line = rows[index].expandtabs(4)
                index += 1
                closing = line.strip()
                if closing.startswith(marker) and set(closing) == {marker[0]}:
                    break
                code.append(line[min(indent, len(line) - len(line.lstrip(" "))) :])
            out.append("<pre><code>" + html.escape("\n".join(code)) + "</code></pre>")
            blank = False
            continue

        heading = _HEADING.fullmatch(stripped)
        if heading:
            end_paragraph()
            end_lists()
            level = min(top + len(heading.group(1)) - 1, 6)
            title = re.sub(r"\s+#+$", "", heading.group(2))
            out.append(f"<h{level}>{_inline(title)}</h{level}>")
            blank = False
            continue

        if _RULE.fullmatch(stripped):
            end_paragraph()
            end_lists()
            out.append("<hr>")
            blank = False
            continue

        if stripped.startswith("|"):
            end_paragraph()
            end_lists()
            table = [stripped]
            while index < len(rows) and rows[index].strip().startswith("|"):
                table.append(rows[index].strip())
                index += 1
            out.append("<pre>" + html.escape("\n".join(table)) + "</pre>")
            blank = False
            continue

        item = _ITEM.fullmatch(stripped)
        if item:
            end_paragraph()
            tag = "ul" if item.group(1) in "-*+" else "ol"
            end_lists(indent)
            if lists and lists[-1] == (indent, tag):
                out.append("</li>")
            else:
                if lists and lists[-1][0] == indent:
                    out.append(f"</li></{lists.pop()[1]}>")
                start = ""
                if tag == "ol" and int(item.group(1)[:-1]) != 1:
                    start = f' start="{int(item.group(1)[:-1])}"'
                out.append(f"<{tag}{start}>")
                lists.append((indent, tag))
            out.append("<li>" + _inline(item.group(2)))
            blank = False
            continue

        if lists:
            if not blank or indent >= 2:
                out.append("<br>\n" + _inline(stripped))
                blank = False
                continue
            end_lists()
        paragraph.append(_inline(stripped))
        blank = False

    end_paragraph()
    end_lists()
    return "\n".join(out)


def _plain_sentences(text: str, limit: int = 300) -> str:
    """Return the first one or two sentences of text as one plain line."""
    rows = [row for row in text.split("\n") if not _HEADING.fullmatch(row.strip())]
    rows = [re.sub(r"^\s*([-*+]|\d{1,9}[.)])\s+", "", row) for row in rows]
    flat = _LINK.sub(r"\1", " ".join(" ".join(rows).split())).replace("**", "").replace("`", "")
    sentences = _SENTENCE_END.split(flat)
    chosen = sentences[0]
    if len(sentences) > 1 and len(chosen) + len(sentences[1]) < limit - 20:
        chosen += " " + sentences[1]
    return _cut(chosen, limit)


# ---------------------------------------------------------------------------------------------
# Facts shared by the run page and the decision log


@dataclass(frozen=True)
class _Entry:
    """What the decision log shows for one run."""

    folder: str
    when: datetime
    when_recorded: bool
    question: str
    status: str
    level: str
    decision: str
    disagreements: tuple[tuple[str, str], ...]


def _disagreements(state: dict) -> list[dict[str, str]] | None:
    """Return the usable disagreements, or None when the run did not record the list."""
    if not isinstance(state.get("disagreements"), list):
        return None
    found = []
    for item in state["disagreements"]:
        fields = {
            key: _one_line(_dict(item).get(key))
            for key in ("topic", "positions", "chosen", "settle")
        }
        if any(fields.values()):
            found.append(fields)
    return found


def _level(state: dict) -> str:
    level = _text(_dict(state.get("reasoning")).get("level")).lower()
    return level if level in _LEVELS else ""


def _entry(run_dir: Path, state: dict) -> _Entry:
    when = _parse_time(state.get("started_at"))
    recorded = when is not None
    if when is None:
        try:
            modified = (run_dir / "state.json").stat().st_mtime
            when = datetime.fromtimestamp(modified, UTC)
        except (OSError, ValueError, OverflowError):
            when = datetime.fromtimestamp(0, UTC)
    prompt = _text(_dict(state.get("configuration")).get("prompt"))
    answer = _text(_dict(state.get("explainer")).get("plain_answer")) or _text(
        _dict(state.get("coordinator")).get("summary")
    )
    topics = tuple(
        (_cut(item["topic"] or "(no topic)", 140), _cut(item["chosen"], 200))
        for item in (_disagreements(state) or [])[:3]
    )
    return _Entry(
        folder=_one_line(run_dir.name) or "run",
        when=when,
        when_recorded=recorded,
        question=_cut(_one_line(prompt.split("\n")[0]), 120) if prompt else "",
        status=_text(state.get("status")),
        level=_level(state),
        decision=_plain_sentences(answer) if answer else "",
        disagreements=topics,
    )


def _badge(words: str, tone: str) -> str:
    return f'<span class="badge {tone}">{html.escape(words)}</span>'


def _time_html(entry: _Entry) -> str:
    shown = _show_time(entry.when) + ("" if entry.when_recorded else " (file date)")
    stamp = entry.when.isoformat(timespec="seconds")
    return f'<time datetime="{html.escape(stamp)}">{html.escape(shown)}</time>'


def _page(title: str, body: str) -> str:
    return (
        '<!DOCTYPE html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        f'<meta http-equiv="Content-Security-Policy" content="{_CSP}">\n'
        '<meta name="referrer" content="no-referrer">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{html.escape(title)}</title>\n<style>\n{_CSS}\n</style>\n</head>\n"
        f"<body>\n<main>\n{body}\n</main>\n</body>\n</html>\n"
    )


def _notes(errors: object, label: str) -> str:
    return "".join(
        f'<p class="note">{html.escape(label)}: {html.escape(line)}</p>\n' for line in _lines(errors)
    )


def _bullets(lines: list[str]) -> str:
    return "<ul>\n" + "".join(f"<li>{_inline(line)}</li>\n" for line in lines) + "</ul>"


# ---------------------------------------------------------------------------------------------
# The run page


def _header(state: dict, entry: _Entry) -> str:
    words, tone = _STATUS.get(entry.status, _UNKNOWN_STATUS)
    meta = [_badge(words, tone), _time_html(entry)]
    finished = _parse_time(state.get("finished_at"))
    if entry.when_recorded and finished is not None:
        seconds = (finished - entry.when).total_seconds()
        if 0 <= seconds < 60:
            meta.append("took under a minute")
        elif 60 <= seconds < 48 * 3600:
            minutes = round(seconds / 60)
            took = f"{minutes} min" if minutes < 120 else f"{minutes // 60} h {minutes % 60} min"
            meta.append(f"took {took}")
    if isinstance(state.get("iterations"), list) and state["iterations"]:
        rounds = len(state["iterations"])
        meta.append(f"{rounds} debate round{'' if rounds == 1 else 's'}")
    out = [
        '<p class="nav"><a href="../index.html">\u2190 All decisions</a></p>',
        "<header>",
        f'<p class="meta">{_DOT.join(meta)}</p>',
        "<h1>The question</h1>",
    ]

    prompt = _text(_dict(state.get("configuration")).get("prompt"))
    rows = prompt.split("\n")
    if not prompt:
        out.append('<p class="note">The question was not saved with this run.</p>')
    elif len(rows) <= 6 and len(prompt) <= 600:
        out.append(f'<div class="question">{html.escape(prompt)}</div>')
    else:
        preview = _cut("\n".join(rows[:4]), 400).rstrip("\u2026. ") + " \u2026"
        out.append(f'<div class="question">{html.escape(preview)}</div>')
        out.append(
            '<details class="inline"><summary>Show the whole question</summary>'
            f'<div class="question">{html.escape(prompt)}</div></details>'
        )

    if entry.level:
        reasoning = _dict(state.get("reasoning"))
        extra = [_LEVEL_SOURCE.get(_text(reasoning.get("source")), "")]
        recommended = _text(reasoning.get("recommended")).lower()
        if recommended in _LEVELS and recommended != entry.level:
            extra.append(f"the suggested level was {recommended}")
        detail = "; ".join(part for part in extra if part)
        line = f"<strong>Reasoning level: {entry.level.capitalize()}</strong>"
        if detail:
            line += f" ({html.escape(detail)})"
        reason = _one_line(reasoning.get("reason"))
        if reason:
            line += f". {html.escape(reason)}"
        out.append(f'<p class="meta">{line}</p>')
    out.append("</header>")
    return "\n".join(out)


def _plain_section(state: dict, status: str) -> str:
    explainer = _dict(state.get("explainer"))
    plain = _text(explainer.get("plain_answer"))
    summary = _text(_dict(state.get("coordinator")).get("summary"))
    out = ["<section>", "<h2>In plain words</h2>"]
    if status != "complete" and (plain or summary):
        out.append(f'<p class="draft">{_DRAFT.get(status, _DRAFT_DEFAULT)}</p>')
    if plain:
        out.append(_markdown(plain, 4))
        example = _text(explainer.get("example"))
        if example:
            out.append("<h3>Example</h3>\n" + _markdown(example, 4))
        next_step = _text(explainer.get("next_step"))
        if next_step:
            out.append("<h3>What to do first</h3>\n" + _markdown(next_step, 4))
    elif summary:
        if isinstance(state.get("explainer"), dict):
            out.append(
                '<p class="note">No plain-language version was saved, so this is the '
                "coordinator's summary.</p>"
            )
        out.append(_markdown(summary, 4))
    else:
        out.append(f"<p>{_NO_ANSWER}</p>")
    out.append(_notes(explainer.get("errors"), "Plain-language rewrite problem") + "</section>")
    return "\n".join(out)


def _disagreement_section(state: dict, status: str) -> str:
    found = _disagreements(state)
    if found is None or (not found and status != "complete"):
        return ""
    out = ["<section>", "<h2>Where they disagreed</h2>"]
    if not found:
        out.append("<p>No real disagreement.</p>")
    else:
        out.append('<ul class="tight">')
        for item in found[:3]:
            rows = [f"<div><strong>{_inline(item['topic'] or '(no topic)')}</strong></div>"]
            if item["positions"]:
                rows.append(f"<div>{_inline(item['positions'])}</div>")
            if item["chosen"]:
                rows.append(f'<div><span class="k">Chosen:</span> {_inline(item["chosen"])}</div>')
            if item["settle"]:
                rows.append(f'<div><span class="k">To settle it:</span> {_inline(item["settle"])}</div>')
            out.append("<li>" + "".join(rows) + "</li>")
        out.append("</ul>")
        if len(found) > 3:
            out.append(f'<p class="note">{len(found) - 3} more not shown.</p>')
    out.append("</section>")
    return "\n".join(out)


def _advocate_section(state: dict) -> str:
    advocate = _dict(state.get("advocate"))
    responses: dict[str, dict] = {}
    for response in _list(state.get("objection_responses")):
        identity = _text(_dict(response).get("id"))
        if identity:
            responses.setdefault(identity, response)
    items = []
    for objection in _list(advocate.get("objections")):
        objection = _dict(objection)
        claim = _text(objection.get("objection"))
        if not claim:
            continue
        response = responses.get(_text(objection.get("id")))
        if response is None:
            rows = [f'<div>{_badge("Not answered", "warn")} {_inline(_one_line(claim))}</div>']
        else:
            words, tone = _VERDICT.get(_text(response.get("verdict")).lower(), ("Answered", "info"))
            rows = [f"<div>{_badge(words, tone)} {_inline(_one_line(claim))}</div>"]
        if_right = _one_line(objection.get("if_right"))
        if if_right:
            rows.append(f'<div><span class="k">If it is right:</span> {_inline(if_right)}</div>')
        reply = _one_line(_dict(response).get("response"))
        if reply:
            rows.append(f'<div><span class="k">Response:</span> {_inline(reply)}</div>')
        items.append("<li>" + "".join(rows) + "</li>")
    notes = _notes(advocate.get("errors"), "Devil's advocate problem")
    if not items and not notes and not isinstance(advocate.get("objections"), list):
        return ""
    out = ["<section>", "<h2>Devil's advocate</h2>"]
    if items:
        out.append('<ul class="tight">\n' + "\n".join(items) + "\n</ul>")
    elif not notes:
        out.append("<p>No objections were raised.</p>")
    out.append(notes + "</section>")
    return "\n".join(out)


def _intake_section(state: dict) -> str:
    rows = []
    notes = ""
    for round_ in _list(_dict(state.get("intake")).get("rounds")):
        round_ = _dict(round_)
        notes += _notes(round_.get("errors"), "Intake limit")
        for answer in _list(round_.get("answers")):
            answer = _dict(answer)
            question = _one_line(answer.get("question"))
            reply = _text(answer.get("answer"))
            if not question and not reply:
                continue
            source = _ANSWER_SOURCE.get(_text(answer.get("source")).lower(), "")
            label = f' <span class="src">({source})</span>' if source else ""
            rows.append(
                f"<dt>{_inline(question or '(question not recorded)')}</dt>\n"
                f"<dd>{_inline(_one_line(reply) or '(no answer)')}{label}</dd>"
            )
    if not rows and not notes:
        return ""
    body = "<dl>\n" + "\n".join(rows) + "\n</dl>\n" if rows else ""
    return f"<section>\n<h2>What you told the council</h2>\n{body}{notes}</section>"


def _follow_up_section(state: dict) -> str:
    rows = []
    for item in _list(state.get("follow_ups")):
        item = _dict(item)
        question = _one_line(item.get("question"))
        reply = _text(item.get("answer"))
        if not question and not reply:
            continue
        asked = _parse_time(item.get("asked_at"))
        when = f' <span class="src">({html.escape(_show_time(asked))})</span>' if asked else ""
        body = _markdown(reply, 4) if reply else "<p>(no answer)</p>"
        if item.get("needs_new_run") is True:
            body += '\n<p class="note">This needs a new council run to answer properly.</p>'
        rows.append(f"<dt>{_inline(question or '(question not recorded)')}{when}</dt>\n<dd>{body}</dd>")
    if not rows:
        return ""
    body = "\n".join(rows)
    return f"<section>\n<h2>Follow-up questions</h2>\n<dl>\n{body}\n</dl>\n</section>"


_CITATION_TONE = {
    "exact": ("Exact citation", "ok"),
    "approximate": ("Approximate citation", "warn"),
    "missing": ("Missing citation", "bad"),
    "stale": ("Stale citation", "bad"),
    "invalid": ("Invalid citation", "bad"),
}


def _safe_citation_results(run_dir: Path, state: dict) -> dict | None:
    manifest_path = run_dir / "manifest.json"
    if not manifest_path.is_file():
        return None
    try:
        return verify_state_citations(run_dir, state)
    except Exception:  # noqa: BLE001 - damaged manifests must not break static view
        return None


def _safe_usage_summary(run_dir: Path, state: dict) -> dict | None:
    if not isinstance(state.get("operations"), dict) or not state["operations"]:
        return None
    try:
        return summarize_run_usage(run_dir, state=state)
    except Exception:  # noqa: BLE001 - damaged operations must not break static view
        return None


def _recommendations(coordinator: dict, citation_results: dict | None = None) -> str:
    rec_citations = (
        citation_results.get("recommendations", [])
        if isinstance(citation_results, dict) and isinstance(citation_results.get("recommendations"), list)
        else []
    )
    items = []
    for idx, raw_item in enumerate(_list(coordinator.get("recommendations"))):
        item = _dict(raw_item)
        title = _one_line(item.get("title"))
        rationale = _text(item.get("rationale"))
        if not title and not rationale:
            continue
        decision = _DECISION.get(_text(item.get("decision")).lower())
        badges = []
        if decision:
            badges.append(_badge(*decision))
        for field in ("severity", "confidence"):
            val = _one_line(item.get(field)).lower()
            if val in ("critical", "high", "medium", "low"):
                tone = "bad" if val == "critical" else "warn" if val == "high" else "info"
                badges.append(_badge(f"{field}: {val}", tone))
        prefix = " ".join(badges) + " " if badges else ""
        rows = [f"<div>{prefix}<strong>{_inline(title or '(untitled)')}</strong></div>"]
        if rationale:
            rows.append(f"<div>{_inline(_one_line(rationale))}</div>")
        for label, key in (("Risks", "risks"), ("How to check", "validation")):
            lines = _lines(item.get(key))
            if lines:
                rows.append(f'<div><span class="k">{label}:</span></div>' + _bullets(lines))
        ev_items = _list(item.get("evidence"))
        item_ver = rec_citations[idx] if idx < len(rec_citations) and isinstance(rec_citations[idx], list) else []
        if ev_items:
            ev_rows: list[str] = []
            for ev_idx, raw_ev in enumerate(ev_items):
                ev = _dict(raw_ev)
                path = _one_line(ev.get("path"))
                start = ev.get("start_line")
                end = ev.get("end_line")
                if not path and not isinstance(start, int):
                    continue
                loc = f"{path}:{start}-{end}" if isinstance(start, int) and isinstance(end, int) else path
                ver = item_ver[ev_idx] if ev_idx < len(item_ver) and isinstance(item_ver[ev_idx], dict) else None
                badge_html = ""
                if ver is not None:
                    st = _one_line(ver.get("status")).lower()
                    words, tone = _CITATION_TONE.get(st, ("Unverified", "info"))
                    badge_html = " " + _badge(words, tone)
                ev_rows.append(f"<li><code>{html.escape(loc)}</code>{badge_html}</li>")
            if ev_rows:
                rows.append('<div><span class="k">Evidence:</span></div><ul>\n' + "\n".join(ev_rows) + "\n</ul>")
        items.append("<li>" + "".join(rows) + "</li>")
    return '<ul class="tight">\n' + "\n".join(items) + "\n</ul>" if items else ""


def _participants(state: dict, amp_url: str = "") -> str:
    configuration = _dict(state.get("configuration"))
    threads = _dict(state.get("threads"))
    models = _dict(configuration.get("models")) or _dict(state.get("models"))
    people = {role: _one_line(model) for role, model in models.items()}
    for helper in _HELPERS:
        model = _one_line(_dict(configuration.get(helper)).get("model"))
        if model or helper in threads:
            people.setdefault(helper, model)
    for role in threads:
        people.setdefault(role, "")
    is_api = configuration.get("transport") == "api"
    items = []
    for role, model in people.items():
        name = _one_line(role)
        label = _ROLE_WORDS.get(name) or name.replace("_", " ").capitalize() or "(unnamed)"
        row = f"<strong>{html.escape(label)}</strong>{_DOT}"
        row += f"<code>{html.escape(model)}</code>" if model else "model not recorded"
        thread = threads.get(role)
        if (
            not is_api
            and amp_url
            and state.get("amp_url") == amp_url
            and isinstance(thread, str)
            and _THREAD_ID.fullmatch(thread)
        ):
            safe_url = html.escape(amp_url, quote=True)
            row += (
                f'{_DOT}<a href="{safe_url}/threads/{thread}" '
                'rel="noopener noreferrer">Open the conversation</a>'
            )
        items.append(f"<li>{row}</li>")
    return "<ul>\n" + "\n".join(items) + "\n</ul>" if items else ""


def _usage_section(usage_summary: dict | None) -> str:
    if not isinstance(usage_summary, dict):
        return ""
    totals = _dict(usage_summary.get("totals"))
    if (
        totals.get("usage_availability") == "unavailable"
        and totals.get("latency_availability") == "unavailable"
        and totals.get("cost_availability") == "unavailable"
    ):
        return ""
    rows: list[str] = []
    if totals.get("total_tokens") is not None:
        tok_detail = str(totals["total_tokens"])
        if totals.get("input_tokens") is not None and totals.get("output_tokens") is not None:
            tok_detail += f" ({totals['input_tokens']} in / {totals['output_tokens']} out)"
        rows.append(f"<li><span class=\"k\">Tokens:</span> {html.escape(tok_detail)}</li>")
    if totals.get("total_duration_ms") is not None:
        rows.append(f"<li><span class=\"k\">Duration:</span> {totals['total_duration_ms']} ms</li>")
    if totals.get("estimated_cost_usd") is not None:
        rows.append(
            f"<li><span class=\"k\">Estimated cost:</span> ${totals['estimated_cost_usd']:.4f} "
            f"({html.escape(_one_line(totals.get('cost_availability', 'estimated')))})</li>"
        )
    subscription_calls = totals.get("subscription_calls")
    if isinstance(subscription_calls, int) and subscription_calls > 0:
        rows.append(
            f"<li><span class=\"k\">Sign-in billing:</span> {subscription_calls} "
            f"call{'s' if subscription_calls != 1 else ''} billed to your Amp account, not priced here</li>"
        )
    if not rows:
        return ""
    note = html.escape(_one_line(usage_summary.get("pricing_source", "")) or "Estimated from local records.")
    return "<ul>\n" + "\n".join(rows) + f"\n</ul>\n<p class=\"note\">{note}</p>"


def _collapsed(
    state: dict,
    amp_url: str = "",
    *,
    citation_results: dict | None = None,
    usage_summary: dict | None = None,
) -> str:
    coordinator = _dict(state.get("coordinator"))
    answer = _text(coordinator.get("answer"))
    unresolved = _lines(coordinator.get("unresolved"))
    blocks = (
        ("Full answer", _markdown(answer) if answer else ""),
        ("Recommendations", _recommendations(coordinator, citation_results=citation_results)),
        ("Still uncertain", _bullets(unresolved) if unresolved else ""),
        ("Who took part", _participants(state, amp_url=amp_url)),
        ("Usage & cost estimate", _usage_section(usage_summary)),
    )
    return "\n".join(
        f"<details>\n<summary>{title}</summary>\n{body}\n</details>" for title, body in blocks if body
    )


def _footer(state: dict, *, citation_results: dict | None = None) -> str:
    out = [
        "<footer>",
        "<p>This is a reasoned answer from AI models. It has not been independently verified.</p>",
    ]
    if isinstance(citation_results, dict):
        csum = _dict(citation_results.get("summary"))
        total = csum.get("total", 0)
        if isinstance(total, int) and total > 0:
            out.append(
                '<p class="note">Citations verified against snapshot: '
                f"{csum.get('exact', 0)} exact, "
                f"{csum.get('approximate', 0)} approximate, "
                f"{csum.get('missing', 0)} missing, "
                f"{csum.get('stale', 0)} stale, "
                f"{csum.get('invalid', 0)} invalid.</p>"
            )
    errors = _lines(state.get("verification_errors"))
    if errors:
        count = "1 check did not pass" if len(errors) == 1 else f"{len(errors)} checks did not pass"
        items = "".join(f"<li>{html.escape(line)}</li>\n" for line in errors)
        out.append(
            f"<details open>\n<summary>{count}</summary>\n<ul>\n{items}</ul>\n</details>"
            if len(errors) <= 3
            else f"<details>\n<summary>{count}</summary>\n<ul>\n{items}</ul>\n</details>"
        )
    out.append("</footer>")
    return "\n".join(out)


def _run_page(
    state: dict,
    entry: _Entry,
    amp_url: str = "",
    *,
    citation_results: dict | None = None,
    usage_summary: dict | None = None,
) -> str:
    parts = (
        _header(state, entry),
        _plain_section(state, entry.status),
        _disagreement_section(state, entry.status),
        _advocate_section(state),
        _intake_section(state),
        _follow_up_section(state),
        _collapsed(
            state,
            amp_url=amp_url,
            citation_results=citation_results,
            usage_summary=usage_summary,
        ),
        _footer(state, citation_results=citation_results),
    )
    title = entry.question or f"Council run {entry.folder}"
    return _page(title, "\n".join(part for part in parts if part))


# ---------------------------------------------------------------------------------------------
# The decision log


def _decision_label(status: str) -> str:
    return "Decision" if status == "complete" else "Draft answer (not accepted)"


def _index_page(entries: list[_Entry], unreadable: list[str]) -> str:
    out = [
        '<h1 class="title">Decision log</h1>',
        '<p class="meta">What the council was asked and what it answered. Newest first.</p>',
    ]
    if not entries:
        out.append("<p>No saved runs yet.</p>")
    for entry in entries:
        words, tone = _STATUS.get(entry.status, _UNKNOWN_STATUS)
        meta = [_badge(words, tone), _time_html(entry)]
        if entry.level:
            meta.append(f"Reasoning: {entry.level}")
        meta.append(f'<span class="folder">{html.escape(entry.folder)}</span>')
        link = html.escape(quote(entry.folder) + "/report.html")
        question = html.escape(entry.question or "Question not recorded")
        out += [
            "<article>",
            f'<p class="meta">{_DOT.join(meta)}</p>',
            f'<h2><a href="{link}">{question}</a></h2>',
        ]
        if entry.decision:
            out.append(
                f'<p><span class="k">{_decision_label(entry.status)}:</span> '
                f"{html.escape(entry.decision)}</p>"
            )
        else:
            out.append(f'<p class="note">{_NO_ANSWER}</p>')
        if entry.disagreements:
            out.append('<ul class="tight">')
            for topic, chosen in entry.disagreements:
                picked = f' <span class="k">Chosen:</span> {html.escape(chosen)}' if chosen else ""
                out.append(f"<li><strong>{html.escape(topic)}</strong>{picked}</li>")
            out.append("</ul>")
        out.append("</article>")
    if unreadable:
        out.append(
            "<section>\n<h2>Could not be read</h2>\n"
            '<p class="note">These run folders have a state.json that is damaged or not '
            "in the expected form.</p>\n<ul>"
        )
        out += [f"<li>{html.escape(name)}</li>" for name in unreadable]
        out.append("</ul>\n</section>")
    out.append(
        "<footer><p>Made from each run's saved state.json. These are reasoned answers "
        "from AI models, not independently verified.</p></footer>"
    )
    return _page("Decision log", "\n".join(out))


def _md(text: str) -> str:
    """Return one line of Markdown-safe text: no newlines, link or HTML syntax escaped."""
    return _MARKDOWN_SPECIAL.sub(r"\\\1", " ".join(text.split()))


def _decisions_markdown(entries: list[_Entry], unreadable: list[str]) -> str:
    out = [
        "# Decision log",
        "",
        "What the council was asked and what it answered. Newest first.",
        "",
    ]
    if not entries:
        out += ["No saved runs yet.", ""]
    for entry in entries:
        when = _show_time(entry.when) + ("" if entry.when_recorded else " (file date)")
        out.append(f"- **{when}**: {_md(entry.question or 'Question not recorded')}")
        out.append(f"  - Status: {_STATUS.get(entry.status, _UNKNOWN_STATUS)[0]}")
        if entry.level:
            out.append(f"  - Reasoning level: {entry.level}")
        if entry.decision:
            out.append(f"  - {_decision_label(entry.status)}: {_md(entry.decision)}")
        else:
            out.append(f"  - {_NO_ANSWER}")
        for topic, chosen in entry.disagreements:
            out.append(f"  - Disagreed on: {_md(topic)}")
            if chosen:
                out.append(f"    - Chosen: {_md(chosen)}")
        target = quote(entry.folder) + "/report.md"
        out.append(f"  - Report: [{_md(entry.folder)}/report.md]({target})")
    if unreadable:
        out += ["", "## Could not be read", ""]
        out += [f"- {_md(name)}" for name in unreadable]
    return "\n".join(out).rstrip("\n") + "\n"


# ---------------------------------------------------------------------------------------------
# Public functions


def _write_text(path: Path, text: str) -> None:
    """Write UTF-8 text with LF newlines to a temporary sibling, then replace the target."""
    temporary = path.with_name(path.name + ".tmp")
    try:
        with open(temporary, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(temporary, path)
    except BaseException:
        with suppress(OSError):
            temporary.unlink(missing_ok=True)
        raise


def render_run(run_dir: Path, amp_url: str = "") -> Path:
    """Write report.html from the run's state.json and return its path.

    Raises ValueError when state.json is missing, unreadable or not a JSON object.
    """
    run_dir = Path(run_dir)
    origin = _resolve_amp_url(amp_url)
    state = _load_state(run_dir)
    citation_results = _safe_citation_results(run_dir, state)
    usage_summary = _safe_usage_summary(run_dir, state)
    target = run_dir / "report.html"
    _write_text(
        target,
        _run_page(
            state,
            _entry(run_dir, state),
            amp_url=origin,
            citation_results=citation_results,
            usage_summary=usage_summary,
        ),
    )
    return target


def render_index(runs_root: Path, amp_url: str = "") -> Path:
    """Render every run under runs_root, then write index.html and decisions.md there.

    A run folder whose state.json cannot be used is listed by name instead of stopping the page.
    """
    runs_root = Path(runs_root)
    origin = _resolve_amp_url(amp_url)
    entries: list[_Entry] = []
    unreadable: list[str] = []
    for child in sorted(runs_root.iterdir(), key=lambda path: path.name):
        if not child.is_dir() or not (child / "state.json").exists():
            continue
        try:
            if child.is_symlink() or child.is_junction():
                raise ValueError("linked folders are not followed")
            state = _load_state(child)
            render_run(child, amp_url=origin)
            entries.append(_entry(child, state))
        except Exception:  # noqa: BLE001 - one bad run must not break the whole page
            unreadable.append(_one_line(child.name) or "(unnamed folder)")
    entries.sort(key=lambda entry: (entry.when.timestamp(), entry.folder), reverse=True)
    _write_text(runs_root / "decisions.md", _decisions_markdown(entries, unreadable))
    target = runs_root / "index.html"
    _write_text(target, _index_page(entries, unreadable))
    return target


def main(argv: list[str] | None = None) -> int:
    """Command line: render the decision log and print the path of index.html."""
    parser = argparse.ArgumentParser(
        description="Turn saved council runs into pages you can open in a browser."
    )
    parser.add_argument(
        "--runs-root",
        type=Path,
        default=None,
        help="folder that holds the workspace's local runs",
    )
    parser.add_argument(
        "--open",
        action="store_true",
        help="open the decision log in the default browser",
    )
    arguments = parser.parse_args(argv)
    runs_root = arguments.runs_root if arguments.runs_root is not None else get_runs_dir()
    if not runs_root.is_dir():
        parser.error(f"runs folder not found: {runs_root}")
    index = render_index(runs_root.resolve())
    print(index)
    if arguments.open:
        webbrowser.open(index.as_uri())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
