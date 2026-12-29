"""Regression tests for failures found by running the whole product end to end."""

from __future__ import annotations

import asyncio
import hashlib
import http.client
import json
import subprocess
from functools import partial
from pathlib import Path

import httpx
import pytest
from test_web_ui import _FakeTransport

from ai_council import batch, cli, prompts
from ai_council.config import ConfigurationError, apply_model_overrides, resolve_configuration
from ai_council.git_diff import build_git_context_pack, collect_git_review
from ai_council.ledger import LedgerError, RunLockedError, recover_run
from ai_council.orchestrator import CouncilBlockedError, run_council
from ai_council.transports import (
    ApiTransport,
    TransportError,
    TransportRejectedError,
    TransportRequest,
    TransportTimeoutError,
)
from ai_council.transports.api import _retry_wait
from ai_council.web_ui import CouncilWebApp, CouncilWebServer

ROLES = ("analyst", "critic", "practical")
KEYS = ("AI_COUNCIL_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY")


# ---------- Git reviews ----------


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "sub").mkdir(parents=True)
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "council-test@example.com")
    _git(root, "config", "user.name", "Council Test")
    _git(root, "config", "core.autocrlf", "false")
    for name, text in {"app.py": "x = 1\n", ".env": "KEY=old\n", "server.pem": "old\n", "sub/m.py": "y = 1\n"}.items():
        (root / name).write_text(text, encoding="utf-8", newline="\n")
    _git(root, "add", "-A", "-f")
    _git(root, "commit", "-m", "init")
    return root


def _change_everything(repo: Path) -> None:
    (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
    (repo / ".env").write_text("KEY=FAKESECRET1\n", encoding="utf-8")
    (repo / "server.pem").write_text("FAKESECRET2\n", encoding="utf-8")


@pytest.mark.parametrize("committed", [False, True])
def test_refused_files_never_reach_the_patch(repo: Path, committed: bool) -> None:
    _git(repo, "switch", "-c", "feature")
    _change_everything(repo)
    if committed:
        _git(repo, "commit", "-am", "change")
        review = collect_git_review(repo, base="main", head="feature")
    else:
        review = collect_git_review(repo)
    assert "FAKESECRET" not in json.dumps(review)
    assert "x = 2" in review["diff_text"]
    assert review["included_files"] == ["app.py"]
    assert {item["path"] for item in review["skipped_files"]} == {".env", "server.pem"}


def test_branch_review_snapshots_the_head_commit_not_the_checkout(repo: Path, tmp_path: Path) -> None:
    _git(repo, "switch", "-c", "feature")
    (repo / "app.py").write_text("x = 'FEATURE'\n", encoding="utf-8", newline="\n")
    _git(repo, "commit", "-am", "change")
    _git(repo, "switch", "main")
    run_dir = tmp_path / "run"
    build_git_context_pack(repo, run_dir, ROLES, base="main", head="feature")
    assert (run_dir / "source" / "app.py").read_text(encoding="utf-8") == "x = 'FEATURE'\n"


def test_subdirectory_repo_and_forced_colour(repo: Path) -> None:
    (repo / "sub" / "m.py").write_text("y = 2\n", encoding="utf-8")
    _git(repo, "config", "color.ui", "always")
    review = collect_git_review(repo / "sub")
    assert review["included_files"] == ["m.py"]
    assert "+y = 2" in review["diff_text"]
    assert "[3" not in review["diff_text"]


# ---------- API transport ----------


def _ok(text: str = "{}", finish: str = "stop") -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"finish_reason": finish, "message": {"content": text}}]})


def _invoke(handler, model: str = "openai/m", timeout: float = 5.0):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await ApiTransport(client=client).invoke(
                TransportRequest(prompt="hi", model=model, timeout_seconds=timeout)
            )

    return asyncio.run(go())


@pytest.fixture
def keys(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in KEYS:
        monkeypatch.setenv(name, "test-key")


@pytest.mark.usefixtures("keys")
def test_rate_limit_is_retried_until_it_clears() -> None:
    replies = [httpx.Response(429, headers={"retry-after": "0"}), _ok("done")]
    assert _invoke(lambda _: replies.pop(0)).text == "done"


@pytest.mark.usefixtures("keys")
@pytest.mark.parametrize(("status", "retry_after", "calls", "rejected"), [
    (429, "0", 3, True), (429, "3600", 1, True), (401, "0", 1, True), (500, "0", 1, False),
])
def test_only_rate_limits_are_retried(status: int, retry_after: str, calls: int, rejected: bool) -> None:
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status, headers={"retry-after": retry_after})

    with pytest.raises(TransportError) as caught:
        _invoke(handler)
    assert len(seen) == calls
    assert isinstance(caught.value, TransportRejectedError) is rejected


def test_retry_wait_tolerates_odd_headers() -> None:
    def wait(value: str) -> float | None:
        return _retry_wait(httpx.Response(429, headers={"retry-after": value}), 1)

    assert wait("Wed, 21 Oct 2026 07:28:00 GMT") == 4.0
    assert wait("-5") == 0.0
    assert wait("31") is None
    assert wait("nan") is None


@pytest.mark.usefixtures("keys")
def test_truncated_replies_are_refused() -> None:
    with pytest.raises(TransportError, match="cut off"):
        _invoke(lambda _: _ok('{"a":', "length"))
    body = {"content": [{"type": "text", "text": '{"a":'}], "stop_reason": "max_tokens"}
    with pytest.raises(TransportError, match="cut off"):
        _invoke(lambda _: httpx.Response(200, json=body), "anthropic/m")


@pytest.mark.usefixtures("keys")
def test_timeout_bounds_the_whole_call_and_is_not_a_rejection() -> None:
    async def slow(_: httpx.Request) -> httpx.Response:
        await asyncio.sleep(30)
        return _ok()

    with pytest.raises(TransportTimeoutError) as caught:
        _invoke(slow, timeout=0.05)
    assert not isinstance(caught.value, TransportRejectedError)


@pytest.mark.usefixtures("keys")
def test_unreachable_provider_is_a_rejection() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    with pytest.raises(TransportRejectedError):
        _invoke(refuse)


# ---------- Recovery ----------


def _manifest(run_dir: Path) -> dict:
    models = {role: "openai/m" for role in (*ROLES, "coordinator")}
    for role in ROLES:
        (run_dir / f"{role}.txt").write_text("No context files selected.", encoding="utf-8")
    return {
        "snapshot_sha256": hashlib.sha256(b"amp-explicit-text-context-v1\0").hexdigest(),
        "source_root": "source",
        "files": {},
        "snapshot_format": "explicit-text-context-v1",
        "context_paths": [],
        "packs": {role: f"{role}.txt" for role in ROLES},
        "council_config": {
            "mode": "general",
            "prompt": "Pick a queue.",
            "models": models,
            "roles": {role: f"Examine {role}" for role in models},
            "context_files": [],
            "transport": "api",
            "reasoning": "low",
        },
    }


class _FailsOnce(_FakeTransport):
    def __init__(self, error: Exception) -> None:
        super().__init__()
        self.error: Exception | None = error

    async def invoke(self, request: TransportRequest):
        if (request.request_id or "").endswith("iteration-1-analyst") and self.error:
            error, self.error = self.error, None
            raise error
        return await super().invoke(request)


def _council(run_dir: Path, manifest: dict, transport, **options) -> dict:
    asyncio.run(run_council(run_dir, manifest, transport=transport, **options))
    return json.loads((run_dir / "state.json").read_text(encoding="utf-8"))


def test_missing_key_is_found_before_anything_starts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in KEYS:
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(TransportRejectedError, match="OPENAI_API_KEY"):
        _council(tmp_path, _manifest(tmp_path), ApiTransport())
    assert not (tmp_path / "state.json").exists()


def test_rejected_call_is_made_again_on_resume(tmp_path: Path) -> None:
    manifest, transport = _manifest(tmp_path), _FailsOnce(TransportRejectedError("HTTP status 429"))
    with pytest.raises(CouncilBlockedError, match="analyst: HTTP status 429"):
        _council(tmp_path, manifest, transport)
    state = _council(tmp_path, manifest, transport, resume=True)
    assert state["status"] == "complete"
    assert "blocked_reason" not in state
    assert [item["operation"] for item in state["recovery_attempts"]] == ["iteration-1-analyst"]
    # Work that was already paid for is not repeated.
    assert len(transport.calls) == len(set(transport.calls))


def test_unknown_call_needs_permission_before_a_second_attempt(tmp_path: Path) -> None:
    manifest, transport = _manifest(tmp_path), _FailsOnce(TransportTimeoutError("timed out"))
    with pytest.raises(CouncilBlockedError):
        _council(tmp_path, manifest, transport)
    with pytest.raises(LedgerError, match="--retry-unknown"):
        _council(tmp_path, manifest, transport, resume=True)
    assert recover_run(tmp_path)["uncertain"] == ["iteration-1-analyst"]
    assert recover_run(tmp_path, retry_unknown=True)["released"] == ["iteration-1-analyst"]
    assert _council(tmp_path, manifest, transport, resume=True)["status"] == "complete"


def test_stale_lock_is_explained_and_cleared_only_on_request(tmp_path: Path) -> None:
    manifest, transport = _manifest(tmp_path), _FakeTransport()
    _council(tmp_path, manifest, transport)
    (tmp_path / "run.lock").write_text("4242", encoding="ascii")
    with pytest.raises(RunLockedError, match="process 4242.*--clear-lock"):
        _council(tmp_path, manifest, transport, resume=True, follow_up="Why?")
    assert recover_run(tmp_path)["locked"]
    assert not recover_run(tmp_path, clear_lock=True)["locked"]


# ---------- Configuration, prompts, findings gate ----------


def test_all_override_sets_every_role_and_named_roles_win() -> None:
    config = resolve_configuration(prompt="Compare two options.", intake=True, run_defaults=True)
    updated = apply_model_overrides(config, ["critic=openai/b", "all=openai/a"])
    assert updated["models"] == {
        "analyst": "openai/a", "critic": "openai/b", "practical": "openai/a", "coordinator": "openai/a",
    }
    assert {updated[name]["model"] for name in ("intake", "advocate", "explainer")} == {"openai/a"}
    with pytest.raises(ConfigurationError, match="Duplicate"):
        apply_model_overrides(config, ["all=openai/a", "all=openai/b"])


def test_prompts_ask_for_the_ratings_that_findings_report() -> None:
    assert '"severity":"critical|high|medium|low"' in prompts.RATING_SHAPE
    source = Path(prompts.__file__).read_text(encoding="utf-8")
    assert source.count("{RATING_SHAPE}") == 2


def test_fail_on_gates_by_severity(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    state = _council(tmp_path, _manifest(tmp_path), _FakeTransport())
    state["coordinator"]["recommendations"][0]["severity"] = "medium"
    (tmp_path / "state.json").write_text(json.dumps(state), encoding="utf-8")
    command = ["findings", "--run-dir", str(tmp_path), "--fail-on"]
    assert cli.main([*command, "high"]) == 0
    assert cli.main([*command, "medium"]) == 3
    # A review that never finished must not pass a CI gate.
    (tmp_path / "state.json").write_text(json.dumps({**state, "status": "blocked"}), encoding="utf-8")
    assert cli.main([*command, "critical"]) == 2
    capsys.readouterr()


# ---------- Batches and schedules ----------


def test_due_schedule_runs_once_and_batches_compare(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("AI_COUNCIL_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(batch, "run_batch", partial(batch.run_batch, transport_factory=lambda: _FakeTransport()))
    spec = tmp_path / "spec.json"
    models = {role: "openai/m" for role in (*ROLES, "coordinator")}
    spec.write_text(json.dumps({
        "version": 1, "name": "nightly", "schedule": {"enabled": True, "interval_minutes": 60},
        "targets": [{"id": "one", "prompt": "Pick a queue.", "reasoning": "low", "models": models}],
    }), encoding="utf-8")
    assert cli.main(["batch", "schedule-save", "--schedule-file", str(spec)]) == 0
    due = ["batch", "schedule-run-due", "--yes", "--runs-root", str(tmp_path / "due")]
    assert cli.main(due) == 0
    assert "Executed 1 due" in capsys.readouterr().out
    assert cli.main(due) == 0
    assert "Executed 0 due" in capsys.readouterr().out

    for side in ("a", "b"):
        assert cli.main(["batch", "run", "--spec", str(spec), "--runs-root", str(tmp_path / side), "--yes"]) == 0
    compared = batch.compare_batches(tmp_path / "a", tmp_path / "b")
    assert [(item["id"], item["comparison"]["comparable"]) for item in compared["targets"]] == [("one", True)]


# ---------- Web UI ----------


def test_web_ui_refuses_foreign_host_headers(tmp_path: Path) -> None:
    app = CouncilWebApp(runs_root=tmp_path / "runs", home=tmp_path / "home")
    with CouncilWebServer(app, host="127.0.0.1", port=0) as server:
        port = int(server.url.rsplit(":", 1)[1])
        for host, expected in ((f"127.0.0.1:{port}", 200), (f"localhost:{port}", 200), ("evil.example", 403)):
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            connection.request("GET", "/api/meta", headers={"Host": host})
            assert connection.getresponse().status == expected
            connection.close()


def test_web_ui_model_for_every_role_covers_composed_roles(tmp_path: Path) -> None:
    app = CouncilWebApp(runs_root=tmp_path / "runs", home=tmp_path / "home")
    chosen = ["security_reviewer", "performance_reviewer", "code_maintainer"]
    config = app._build_configuration({"prompt": "Audit.", "specialist_roles": chosen, "models": {"all": "openai/a"}})
    assert set(config["models"]) == {*chosen, "coordinator"}
    assert set(config["models"].values()) == {"openai/a"}
