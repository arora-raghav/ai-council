"""The GitHub Pages site: sanitized demo data, a clean build and a strict page policy."""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SITE = ROOT / "site"


def _load_build_site():
    spec = importlib.util.spec_from_file_location("build_site", ROOT / "scripts" / "build_site.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


build_site = _load_build_site()


@pytest.fixture(scope="module")
def built(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("site") / "_site"
    build_site.build(out)
    return out


def test_committed_demo_data_is_clean() -> None:
    files = sorted((SITE / "demo-runs").rglob("*"))
    names = {p.relative_to(SITE / "demo-runs").as_posix() for p in files if p.is_file()}
    assert names == {f"{name}/report.json" for name in build_site.DEMO_ORDER}
    assert build_site.scan_files([p for p in files if p.is_file()], SITE) == []
    for name in build_site.DEMO_ORDER:
        report = json.loads((SITE / "demo-runs" / name / "report.json").read_text(encoding="utf-8"))
        assert set(report) <= set(build_site.REPORT_KEYS)
        assert build_site.sanitize_report(report) == report


def test_site_sources_are_clean() -> None:
    files = [p for p in SITE.rglob("*") if p.is_file() and "demo-runs" not in p.parts]
    assert build_site.scan_files(files, ROOT) == []


def test_built_output_is_clean_and_complete(built: Path) -> None:
    files = sorted(p for p in built.rglob("*") if p.is_file())
    assert build_site.scan_files(files, built) == []
    rel = {p.relative_to(built).as_posix() for p in files}
    for required in (
        "index.html", "404.html", "site.js", "theme.js", "site.css", "app.css", "favicon.svg", "robots.txt",
        "fonts/schibsted-grotesk.woff2", "fonts/OFL.txt", "assets/social-preview.png",
        "data/meta.json", "data/runs.json", "data/runs/refunds.json", "data/runs/rent-or-buy.json",
    ):
        assert required in rel
    runs = json.loads((built / "data" / "runs.json").read_text(encoding="utf-8"))["runs"]
    assert [r["folder"] for r in runs] == list(build_site.DEMO_ORDER)
    for name in build_site.DEMO_ORDER:
        detail = json.loads((built / "data" / "runs" / f"{name}.json").read_text(encoding="utf-8"))
        report = detail["report"]
        assert report["consensus"]["answer"] and report["advocate"]["objections"]
        assert "run_dir" not in report["usage"]
    refunds = json.loads((built / "data" / "runs" / "refunds.json").read_text(encoding="utf-8"))["report"]
    assert refunds["citations"]["summary"]["total"] > 0


def test_build_is_deterministic(built: Path, tmp_path: Path) -> None:
    again = tmp_path / "_site"
    build_site.build(again)
    first = {p.relative_to(built): p.read_bytes() for p in built.rglob("*") if p.is_file()}
    second = {p.relative_to(again): p.read_bytes() for p in again.rglob("*") if p.is_file()}
    assert first == second


def test_pages_work_under_the_project_base_path(built: Path) -> None:
    index = (built / "index.html").read_text(encoding="utf-8")
    assert "__DEMO_GIF" not in index
    gif = re.search(r'data-demo-gif="([^"]+)"', index).group(1)
    assert (built / gif).is_file()
    # Every local reference is relative, so the site works under /ai-council/.
    for ref in re.findall(r'(?:href|src)="([^"]+)"', index):
        assert ref.startswith(("https://", "#")) or not ref.startswith("/"), ref
    css = (built / "app.css").read_text(encoding="utf-8")
    assert 'url("fonts/schibsted-grotesk.woff2")' in css and 'url("/' not in css
    js = (built / "site.js").read_text(encoding="utf-8")
    assert '"data/' in js and "/api/" not in js
    missing = (built / "404.html").read_text(encoding="utf-8")
    assert 'href="/ai-council/app.css"' in missing


@pytest.mark.parametrize("page", ["index.html", "404.html"])
def test_pages_have_a_strict_policy_and_no_inline_code(built: Path, page: str) -> None:
    html = (built / page).read_text(encoding="utf-8")
    csp = re.search(r'http-equiv="Content-Security-Policy" content="([^"]+)"', html)
    assert csp, "missing CSP meta tag"
    policy = csp.group(1)
    assert "default-src 'self'" in policy and "object-src 'none'" in policy
    assert "unsafe-inline" not in policy and "unsafe-eval" not in policy
    assert not re.search(r"<script(?![^>]*\bsrc=)", html), "inline script"
    assert "<style" not in html and " style=" not in html and not re.search(r"\son[a-z]+=", html)


def test_site_js_never_writes_html() -> None:
    js = (SITE / "site.js").read_text(encoding="utf-8")
    for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"):
        assert banned not in js
    assert not re.search(r"https?://(?!github\.com/arora-raghav/|pypi\.org/project/|www\.w3\.org/2000/svg)", js)


def test_index_has_social_and_canonical_meta(built: Path) -> None:
    html = (built / "index.html").read_text(encoding="utf-8")
    url = build_site.SITE_URL
    assert f'<link rel="canonical" href="{url}">' in html
    assert f'content="{url}assets/social-preview.png"' in html
    assert 'name="twitter:card" content="summary_large_image"' in html


@pytest.mark.parametrize(
    "text",
    [
        "key sk-proj-abcdefghijklmnop1234",
        "AIzaSyA1234567890abcdefghijklmnopq",
        "token: abcdefghijklmnop",
        "/Users/someone/project/file.py",
        "/private/tmp/run",
        "C:\\Users\\someone\\run",
        "/home/dev/runs",
        "https://ampcode.com/threads/T-12345678-1234-1234-1234-123456789abc",
        "mail me at person@example.com",
        "served from http://localhost:8765",
        "see https://intranet.example.org/doc",
        "Authorization: Bearer abcdefghijklmnopqrstuvwxyz",
    ],
)
def test_scanner_catches_sensitive_patterns(text: str) -> None:
    assert build_site.find_leaks(text)


def test_scanner_allows_listed_hosts_only() -> None:
    assert build_site.find_leaks("https://github.com/arora-raghav/ai-council", allow_hosts=build_site.SITE_HOSTS) == []
    assert build_site.find_leaks("https://github.com/arora-raghav/ai-council")  # data may contain no URL


def test_sanitize_drops_local_fields_and_refuses_leaks() -> None:
    report = json.loads((SITE / "demo-runs" / "refunds" / "report.json").read_text(encoding="utf-8"))
    dirty = json.loads(json.dumps(report))
    dirty["usage"]["run_dir"] = "/Users/someone/runs/refunds"
    dirty["amp_url"] = "https://ampcode.com/threads/T-1"
    dirty["consensus"]["threads"] = {"analyst": "T-1"}
    assert build_site.sanitize_report(dirty) == report
    dirty["consensus"]["answer"] = "See /Users/someone/notes.txt"
    with pytest.raises(ValueError, match="sensitive"):
        build_site.sanitize_report(dirty)


def test_build_refuses_to_replace_the_repository() -> None:
    with pytest.raises(ValueError):
        build_site.build(ROOT)
