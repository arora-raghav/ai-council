"""Build the static GitHub Pages site for AI Council.

Two commands:

``import RUN_DIR NAME``
    Render a saved run with ``report_json.build_json_report`` (the same code that serves the web
    UI's report view and checks every citation against the snapshot), sanitize it, and write
    ``site/demo-runs/NAME/report.json``. Run this by hand when a demo run changes; the result is
    committed.

``build [--out _site]``
    Copy the committed site files, the web UI's stylesheet and font, and the demo reports into a
    static folder ready for GitHub Pages. Every text file written is scanned for secrets, local
    paths, thread links, e-mail addresses and unexpected hosts; the build fails if any appear.

Standard library only, apart from the ``ai_council`` package in this repository. Output is
deterministic: the same inputs produce byte-identical files.
"""

from __future__ import annotations

import argparse
import getpass
import html
import json
import re
import shutil
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
SITE_SRC = ROOT / "site"
DEMO_DIR = SITE_SRC / "demo-runs"
WEB_DIR = ROOT / "src" / "ai_council" / "web"
ASSETS_DIR = ROOT / "docs" / "assets"

SITE_URL = "https://arora-raghav.github.io/ai-council/"

# Demo runs in the order the site lists them.
DEMO_ORDER = ("refunds", "rent-or-buy")

# Top-level fields of an ai-council-report-v1 document the report view reads.
REPORT_KEYS = (
    "schema_version", "run_id", "status", "started_at", "finished_at", "snapshot_sha256",
    "blocked_reason", "task", "configuration", "models", "reasoning", "intake", "explainer",
    "consensus", "findings", "disagreements", "advocate", "follow_ups", "citations",
    "verification", "usage",
)
# Keys dropped wherever they appear: local locations, session links and raw model output.
DROP_KEYS = frozenset({
    "run_dir", "runs_root", "source_root", "workspace", "workspace_origin", "origin", "amp_url",
    "thread", "thread_id", "thread_url", "threads", "conversations", "raw", "raw_reply",
    "raw_response", "reply", "transcript", "messages", "prompt_text", "home",
})

# Hosts the built site may link to. Demo data may contain no URL at all.
SITE_HOSTS = frozenset({
    "arora-raghav.github.io", "github.com", "pypi.org", "www.w3.org", "scripts.sil.org",
})

_LEAK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (name, re.compile(rx)) for name, rx in (
        ("api key", r"\bsk-[A-Za-z0-9_-]{12,}"),
        ("api key", r"\bAIza[0-9A-Za-z_-]{20,}"),
        ("api key", r"\b(?:gsk|xai|pplx|fw|csk)_[A-Za-z0-9]{16,}"),
        ("api key", r"\bgh[pousr]_[A-Za-z0-9]{20,}|\bgithub_pat_[A-Za-z0-9_]{20,}"),
        ("api key", r"\bxox[abprs]-[A-Za-z0-9-]{10,}|\bAKIA[0-9A-Z]{16}\b"),
        ("api key", r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
        ("api key", r"(?i)\bbearer\s+[A-Za-z0-9._~+/-]{16,}"),
        ("api key", r"(?i)\b(?:api[_-]?key|secret|token|password)[\"']?\s*[:=]\s*[\"']?[A-Za-z0-9_./+-]{12,}"),
        ("local path", r"/Users/|/private/|/var/folders/|/tmp/|/home/[A-Za-z]|/root/"),
        ("local path", r"(?i)\b[A-Z]:\\\\?(?:Users|Documents and Settings)\\"),
        ("thread link", r"(?i)ampcode\.com|/threads/|\bT-[0-9a-f]{8}-[0-9a-f]{4}-"),
        ("e-mail address", r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}"),
        ("local host", r"(?i)\blocalhost\b|\b127\.0\.0\.1\b|\b0\.0\.0\.0\b|\.(?:local|internal|lan|localdomain)(?![\w-])"),
    )
)
_URL = re.compile(r"(?i)\b(?:https?|wss?|file)://([^/\s\"'<>)]*)")
_GENERIC_USERS = frozenset({"runner", "root", "user", "admin", "ubuntu", "vscode", "codespace", "github"})

TEXT_SUFFIXES = frozenset({".html", ".js", ".css", ".json", ".txt", ".svg", ".xml", ".webmanifest"})


def _local_markers() -> list[str]:
    """This machine's home folder and user name, which must never reach the site."""
    markers = [str(Path.home())]
    try:
        user = getpass.getuser()
    except Exception:  # noqa: BLE001 - no user name available
        user = ""
    if len(user) >= 4 and user.lower() not in _GENERIC_USERS:
        markers.append(user)
    return [m for m in markers if m and m not in ("/", "")]


def find_leaks(text: str, *, allow_hosts: frozenset[str] = frozenset()) -> list[str]:
    """Return a description of every sensitive-looking match in ``text`` (empty when clean)."""
    hits = [f"{name}: {m.group(0)[:60]!r}" for name, rx in _LEAK_PATTERNS for m in rx.finditer(text)]
    for m in _URL.finditer(text):
        host = m.group(1).rsplit("@", 1)[-1].split(":", 1)[0].lower()
        if host not in allow_hosts:
            hits.append(f"host: {m.group(0)[:60]!r}")
    for marker in _local_markers():
        if re.search(r"(?<![A-Za-z0-9])" + re.escape(marker) + r"(?![A-Za-z0-9])", text, re.IGNORECASE):
            hits.append("local user or home folder")
    return hits


def _strip(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _strip(v) for k, v in value.items() if k not in DROP_KEYS}
    if isinstance(value, list):
        return [_strip(v) for v in value]
    return value


def sanitize_report(report: dict[str, Any]) -> dict[str, Any]:
    """Keep only what the report view shows, then refuse anything that still looks sensitive."""
    if report.get("schema_version") != "ai-council-report-v1":
        raise ValueError("Not an ai-council-report-v1 document.")
    clean = _strip({k: report[k] for k in REPORT_KEYS if k in report})
    leaks = find_leaks(json.dumps(clean, ensure_ascii=False))
    if leaks:
        raise ValueError("Report still contains sensitive data: " + "; ".join(leaks))
    return clean


def run_summary(name: str, report: dict[str, Any]) -> dict[str, Any]:
    """The run-list row the web UI gets from ``history.list_runs``, built from the report."""
    usage = report.get("usage") or {}
    totals = usage.get("totals") or {}
    consensus = report.get("consensus") or {}
    return {
        "folder": name,
        "run_id": report.get("run_id", ""),
        "status": report.get("status", "unknown"),
        "started_at": report.get("started_at"),
        "finished_at": report.get("finished_at"),
        "prompt": report.get("task", ""),
        "summary": consensus.get("summary", ""),
        "plain_answer": (report.get("explainer") or {}).get("plain_answer", ""),
        "models": report.get("models") or {},
        "duration_ms": totals.get("total_duration_ms"),
        "usage": totals,
        "citations": (report.get("citations") or {}).get("summary"),
    }


def _dump(value: Any) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True) + "\n"


def import_run(run_dir: Path, name: str) -> Path:
    """Render ``run_dir`` with the report builder and write the sanitized demo report."""
    from ai_council.report_json import build_json_report

    if name not in DEMO_ORDER:
        raise ValueError(f"Unknown demo name {name!r}; expected one of {', '.join(DEMO_ORDER)}.")
    state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
    manifest_path = run_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.is_file() else None
    report = sanitize_report(build_json_report(state, run_dir=run_dir, manifest=manifest))
    target = DEMO_DIR / name / "report.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(_dump(report), encoding="utf-8", newline="\n")
    return target


def site_meta() -> dict[str, Any]:
    """Seat labels and the demo council, from the web UI module so the two never drift."""
    from ai_council.web_ui import _DEMO_COUNCIL, _SEATS

    return {
        "seats": [{"id": i, "label": label, "description": desc} for i, label, desc in _SEATS],
        "demo_council": dict(_DEMO_COUNCIL),
    }


# Demo recordings in order of preference, with the alt text and caption the home page shows.
DEMO_GIFS = (
    ("web-ui.gif", ("Walkthrough of the AI Council web UI: the home page, a new run with a six-vendor council, "
     "a report with a Devil's Advocate objection and exact citations, and Settings."), "The local web UI, start to report."),
    ("live-run.gif", ("Recording of a council run: the seats answer, critique each other, and the report opens "
     "with its verified citations."), "A live council run, start to report."),
    ("terminal-demo.gif", ("Recording of AI Council in a terminal: blind peer critique, a Devil's Advocate "
     "objection and citation checks."), "AI Council in the terminal."),
)


def _demo_gif() -> tuple[Path, str, str, int, int]:
    """The preferred demo GIF that exists, with its alt text, caption and pixel size."""
    for name, alt, caption in DEMO_GIFS:
        path = ASSETS_DIR / name
        if path.is_file():
            header = path.read_bytes()[:10]
            if header[:3] != b"GIF":
                raise ValueError(f"{name} is not a GIF.")
            width, height = int.from_bytes(header[6:8], "little"), int.from_bytes(header[8:10], "little")
            return path, alt, caption, width, height
    raise FileNotFoundError("No demo GIF found in docs/assets.")


def build(out: Path) -> list[Path]:
    """Write the static site into ``out`` (replaced) and return the files written."""
    if out.resolve() in (ROOT, SITE_SRC.resolve()) or ROOT.resolve().is_relative_to(out.resolve()):
        raise ValueError("Refusing to replace the repository or the site sources.")
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)

    def write(rel: str, text: str) -> None:
        path = out / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")

    def copy(src: Path, rel: str) -> None:
        path = out / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, path)

    for name in ("index.html", "404.html", "site.js", "site.css", "favicon.svg", "robots.txt", "theme.js"):
        copy(SITE_SRC / name, name)
    gif, alt, caption, width, height = _demo_gif()
    index = (out / "index.html").read_text(encoding="utf-8")
    for key, value in (("__DEMO_GIF__", "assets/" + gif.name), ("__DEMO_GIF_ALT__", alt),
                       ("__DEMO_GIF_CAPTION__", caption), ("__DEMO_GIF_SIZE__", f"{width}x{height}")):
        if key not in index:
            raise ValueError(f"index.html is missing {key}.")
        index = index.replace(key, html.escape(value, quote=True))
    write("index.html", index)

    # The web UI's stylesheet, with its root-relative font URL made relative for the /ai-council/ base.
    css = (WEB_DIR / "app.css").read_text(encoding="utf-8")
    font_url = 'url("/fonts/schibsted-grotesk.woff2")'
    if font_url not in css:
        raise ValueError("app.css font URL changed; update build_site.py.")
    write("app.css", css.replace(font_url, 'url("fonts/schibsted-grotesk.woff2")'))
    copy(WEB_DIR / "fonts" / "schibsted-grotesk.woff2", "fonts/schibsted-grotesk.woff2")
    copy(WEB_DIR / "fonts" / "OFL.txt", "fonts/OFL.txt")
    copy(gif, "assets/" + gif.name)
    copy(ASSETS_DIR / "social-preview.png", "assets/social-preview.png")

    summaries = []
    for name in DEMO_ORDER:
        raw = json.loads((DEMO_DIR / name / "report.json").read_text(encoding="utf-8"))
        report = sanitize_report(raw)
        write(f"data/runs/{name}.json", _dump({"run_id": name, "status": report["status"], "report": report}))
        summaries.append(run_summary(name, report))
    write("data/runs.json", _dump({"runs": summaries}))
    write("data/meta.json", _dump(site_meta()))

    files = sorted(p for p in out.rglob("*") if p.is_file())
    problems = scan_files(files, out)
    if problems:
        raise ValueError("Built site failed the sanitization scan:\n  " + "\n  ".join(problems))
    return files


def scan_files(files: list[Path], base: Path, *, allow_hosts: frozenset[str] = SITE_HOSTS) -> list[str]:
    """Scan text files for leaks; returns ``"relative/path: problem"`` lines."""
    problems = []
    for path in files:
        if path.suffix.lower() not in TEXT_SUFFIXES:
            continue
        rel = path.relative_to(base).as_posix()
        text = path.read_text(encoding="utf-8")
        hosts = frozenset() if rel.startswith(("data/", "demo-runs/")) else allow_hosts
        problems.extend(f"{rel}: {hit}" for hit in find_leaks(text, allow_hosts=hosts))
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    imp = sub.add_parser("import", help="Import a saved run as a sanitized demo report.")
    imp.add_argument("run_dir", type=Path)
    imp.add_argument("name", choices=DEMO_ORDER)
    bld = sub.add_parser("build", help="Build the static site.")
    bld.add_argument("--out", type=Path, default=ROOT / "_site")
    args = parser.parse_args(argv)
    try:
        if args.command == "import":
            print(import_run(args.run_dir, args.name).relative_to(ROOT).as_posix())
        else:
            files = build(args.out)
            print(f"Wrote {len(files)} files to {args.out}")
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
