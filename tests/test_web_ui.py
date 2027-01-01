"""Tests for the local-only AI Council web UI server and API."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from ai_council.config import ConfigurationError, resolve_configuration
from ai_council.presets import apply_preset
from ai_council.transports.base import TransportRequest, TransportResponse
from ai_council.web_ui import CouncilWebApp, CouncilWebServer, provider_key_status


class _FakeTransport:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def invoke(self, request: TransportRequest) -> TransportResponse:
        rid = request.request_id or ""
        op = rid.split(":", 1)[1] if ":" in rid else rid
        self.calls.append(op)
        if op == "brief" or op.startswith("follow-up-"):
            role = "coordinator"
        else:
            role = op.rsplit("-", 1)[-1]
        if op == "brief":
            text = json.dumps({"ready": True})
        elif op == "iteration-1-coordinator":
            text = json.dumps(
                {
                    "verification_status": "reasoned_only",
                    "complete": True,
                    "summary": "Adopt bounded queue.",
                    "answer": "Use a bounded queue with backpressure.",
                    "next_questions": [],
                    "recommendations": [
                        {
                            "finding_id": "analyst-1",
                            "title": "Bound queue capacity",
                            "decision": "propose",
                            "rationale": "Prevents OOM.",
                            "risks": ["Drops load"],
                            "validation": ["Load test"],
                            "evidence": [],
                        },
                        {
                            "finding_id": "critic-1",
                            "title": "Add timeout",
                            "decision": "verify_first",
                            "rationale": "Avoids stall.",
                            "risks": ["Premature timeout"],
                            "validation": ["Chaos test"],
                            "evidence": [],
                        },
                        {
                            "finding_id": "practical-1",
                            "title": "Log drops",
                            "decision": "propose",
                            "rationale": "Visibility.",
                            "risks": ["Log noise"],
                            "validation": ["Metrics test"],
                            "evidence": [],
                        },
                    ],
                    "unresolved": [],
                }
            )
        elif op == "explainer":
            text = json.dumps(
                {
                    "plain_answer": "Limit the queue size so memory stays safe.",
                    "example": "Cap at 1000 items.",
                    "next_step": "Add a metric.",
                }
            )
        elif op.startswith("follow-up-"):
            text = json.dumps({"answer": "Yes, monitor queue depth.", "needs_new_run": False})
        else:
            text = json.dumps(
                {
                    "verification_status": "reasoned_only",
                    "summary": f"{role} summary",
                    "findings": [
                        {
                            "id": f"{role}-1",
                            "title": f"{role} finding",
                            "analysis": "Details",
                            "proposal": "Fix it",
                            "rationale": "Because it prevents failure.",
                            "risks": ["Minor overhead"],
                            "validation": ["Run unit tests"],
                            "evidence": [],
                        }
                    ],
                    "peer_responses": [],
                }
            )
        return TransportResponse(
            text=text,
            thread_id=f"T-{role}",
            model=request.model,
            usage={"input_tokens": 10, "output_tokens": 20},
            duration_ms=25,
        )


def _http_json(url: str, *, method: str = "GET", body: dict | None = None, headers: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = Request(url, data=data, method=method, headers=headers or {})
    try:
        with urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def _http_text(url: str) -> tuple[int, str, dict]:
    with urlopen(url, timeout=5) as resp:
        return resp.status, resp.read().decode("utf-8"), dict(resp.headers)


class WebUITests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="ai-council-webui-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.runs_root = self.root / "runs"
        self.home.mkdir()
        self.runs_root.mkdir()
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "AI_COUNCIL_HOME": str(self.home),
                    "OPENAI_API_KEY": "sk-super-secret-do-not-leak",
                },
            )
        )

    def test_rejects_non_loopback_host(self) -> None:
        app = CouncilWebApp(runs_root=self.runs_root, home=self.home)
        with self.assertRaises(ConfigurationError):
            CouncilWebServer(app, host="0.0.0.0", port=0)

    def test_full_lifecycle_create_poll_report_history_follow_up_and_security(self) -> None:
        fake = _FakeTransport()
        app = CouncilWebApp(
            runs_root=self.runs_root,
            home=self.home,
            transport_factory=lambda cfg, origin: fake,
        )
        with CouncilWebServer(app, host="127.0.0.1", port=0) as server:
            # 1. HTML + static JS + CSP + zero credential storage
            status, index_html, headers = _http_text(server.url + "/")
            self.assertEqual(200, status)
            self.assertIn("default-src 'self'", headers.get("Content-Security-Policy", ""))
            self.assertNotIn("sk-super-secret-do-not-leak", index_html)

            status, app_js, _ = _http_text(server.url + "/app.js")
            self.assertEqual(200, status)
            # Browser storage holds display preferences under one key, never credentials.
            self.assertNotIn("sessionStorage", app_js)
            self.assertEqual(
                app_js.count("localStorage"),
                app_js.count("localStorage.getItem(PREFS_KEY)") + app_js.count("localStorage.setItem(PREFS_KEY,"),
            )
            self.assertNotIn("innerHTML", app_js)

            # 2. Metadata includes presets, roles, csrf_token
            status, meta = _http_json(server.url + "/api/meta")
            self.assertEqual(200, status)
            csrf = meta["csrf_token"]
            self.assertTrue(any(p["name"] == "security-review" for p in meta["presets"]))
            self.assertTrue(any(r["id"] == "security_reviewer" for r in meta["roles"]))

            # 3. Missing CSRF token rejected
            status, err = _http_json(
                server.url + "/api/runs",
                method="POST",
                body={"prompt": "Test"},
            )
            self.assertEqual(403, status)
            self.assertIn("CSRF", err["error"])

            # 4. Create a run and wait for completion
            status, created = _http_json(
                server.url + "/api/runs",
                method="POST",
                headers={"X-CSRF-Token": csrf, "Content-Type": "application/json"},
                body={
                    "prompt": "Should we bound the worker queue?",
                    "reasoning": "low",
                    "skip_intake": True,
                },
            )
            self.assertEqual(201, status)
            run_id = created["run_id"]
            app.jobs.wait_all(timeout=5.0)

            # 5. Retrieve run detail, report.md, report.json, report.sarif
            status, detail = _http_json(server.url + f"/api/runs/{run_id}")
            self.assertEqual(200, status)
            self.assertEqual("complete", detail["status"])
            self.assertEqual("Adopt bounded queue.", detail["report"]["consensus"]["summary"])
            self.assertNotIn("sk-super-secret-do-not-leak", json.dumps(detail))

            status, md_text, _ = _http_text(server.url + f"/api/runs/{run_id}/report.md")
            self.assertEqual(200, status)
            self.assertIn("Adopt bounded queue.", md_text)

            status, json_rep = _http_json(server.url + f"/api/runs/{run_id}/report.json")
            self.assertEqual(200, status)
            self.assertEqual("ai-council-report-v1", json_rep["schema_version"])

            status, sarif_rep = _http_json(server.url + f"/api/runs/{run_id}/report.sarif")
            self.assertEqual(200, status)
            self.assertEqual("2.1.0", sarif_rep["version"])

            # 6. History list & usage endpoint
            status, history = _http_json(server.url + "/api/runs?status=complete")
            self.assertEqual(200, status)
            self.assertEqual([run_id], [r["folder"] for r in history["runs"]])

            status, usage = _http_json(server.url + "/api/usage")
            self.assertEqual(200, status)
            self.assertEqual(1, usage["run_count"])

            # 7. Follow-up question on eligible completed run
            status, fu = _http_json(
                server.url + f"/api/runs/{run_id}/follow-up",
                method="POST",
                headers={"X-CSRF-Token": csrf, "Content-Type": "application/json"},
                body={"question": "Should we alert on queue depth?"},
            )
            self.assertEqual(202, status)
            self.assertEqual("running", fu["status"])
            app.jobs.wait_all(timeout=5.0)

            status, detail_after = _http_json(server.url + f"/api/runs/{run_id}")
            self.assertEqual(200, status)
            self.assertEqual(1, len(detail_after["report"]["follow_ups"]))
            self.assertIn("monitor queue depth", detail_after["report"]["follow_ups"][0]["answer"])

            # 8. Invalid run states & traversal rejected cleanly
            status, _ = _http_json(server.url + "/api/runs/does-not-exist")
            self.assertEqual(404, status)

            status, _ = _http_json(server.url + "/api/runs/..%2Fetc")
            self.assertEqual(400, status)

            status, _ = _http_json(
                server.url + f"/api/runs/{run_id}/resume",
                method="POST",
                headers={"X-CSRF-Token": csrf, "Content-Type": "application/json"},
                body={},
            )
            self.assertEqual(400, status)

    def test_per_seat_models_build_the_same_configuration_as_the_cli(self) -> None:
        app = CouncilWebApp(runs_root=self.runs_root, home=self.home)
        seats = {
            "all": "openrouter/anthropic/claude-sonnet-4-6",
            "analyst": "groq/qwen/qwen3.8-27b",
            "critic": "groq/openai/gpt-oss-120b",
            "coordinator": "deepseek/deepseek-chat",
            "advocate": "google/gemini-3.5-flash-lite",
            "explainer": "ollama/qwen2.5-coder:32b",
            "practical": "",
        }
        cli_flags = [f"{role}={model}" for role, model in seats.items() if model]
        prompt = "Is this refund handler safe to ship?"

        from_ui = app._build_configuration(
            {"prompt": prompt, "models": seats, "reasoning": "medium", "skip_intake": True}
        )
        from_cli = resolve_configuration(
            prompt=prompt, model_overrides=cli_flags, intake=False, reasoning="medium", run_defaults=True
        )
        self.assertEqual(from_cli, from_ui)
        self.assertEqual("openrouter/anthropic/claude-sonnet-4-6", from_ui["models"]["practical"])
        self.assertEqual("ollama/qwen2.5-coder:32b", from_ui["explainer"]["model"])

        with_preset = app._build_configuration(
            {"prompt": prompt, "preset": "code-review", "models": seats, "reasoning": "high", "skip_intake": False}
        )
        cli_preset = apply_preset(
            "code-review", prompt=prompt, home=self.home, model_overrides=cli_flags,
            context_files=[], intake=True, reasoning="high", run_defaults=True,
        )["configuration"]
        self.assertEqual(cli_preset, with_preset)

        # The intake seat only exists when the intake is on, exactly like the CLI.
        with self.assertRaises(ConfigurationError):
            app._build_configuration(
                {"prompt": prompt, "models": {"intake": "openai/gpt-5"}, "reasoning": "low", "skip_intake": True}
            )

    def test_preview_resolves_each_seat_and_the_demo_council(self) -> None:
        app = CouncilWebApp(runs_root=self.runs_root, home=self.home)
        meta = app.metadata()
        self.assertEqual(
            ["all", "analyst", "critic", "practical", "coordinator", "advocate", "explainer", "intake"],
            [seat["id"] for seat in meta["seats"]],
        )
        preview = app.preview_configuration(
            {"prompt": "", "models": meta["demo_council"], "reasoning": "medium", "skip_intake": True}
        )
        resolved = {seat["id"]: seat["model"] for seat in preview["seats"]}
        self.assertEqual(meta["demo_council"], resolved)
        statuses = {seat["id"]: seat["key"]["status"] for seat in preview["seats"]}
        self.assertEqual("missing", statuses["analyst"])  # GROQ_API_KEY is not set in this test.
        self.assertIn("GROQ_API_KEY", preview["missing_keys"])

        with patch.dict(os.environ, {"GROQ_API_KEY": "gsk-test-value"}):
            preview = app.preview_configuration({"models": {"all": "groq/llama-3.3-70b-versatile"}, "reasoning": "low"})
        self.assertEqual({"set"}, {seat["key"]["status"] for seat in preview["seats"]})
        self.assertIn("intake", [seat["id"] for seat in preview["seats"]])

        amp = app.preview_configuration({"models": {"all": "groq/x"}, "reasoning": "low", "transport": "amp"})
        self.assertEqual({"amp"}, {seat["key"]["status"] for seat in amp["seats"]})
        self.assertEqual([], amp["missing_keys"])

        with self.assertRaises(ConfigurationError):
            app.preview_configuration({"models": {"analyst": "https://evil.example/model"}, "reasoning": "low"})
        self.assertEqual([], list(self.runs_root.iterdir()))  # Previews never create runs.

    def test_provider_status_never_returns_key_material(self) -> None:
        secrets_in_env = {
            "ANTHROPIC_API_KEY": "sk-ant-very-secret-value-123456",
            "GROQ_API_KEY": "  gsk_another_secret_987654  ",
            "AI_COUNCIL_API_KEY": "",
            "GEMINI_API_KEY": "",
            "GOOGLE_API_KEY": "",
        }
        with patch.dict(os.environ, secrets_in_env):
            statuses = {item["id"]: item for item in provider_key_status()}
            app = CouncilWebApp(runs_root=self.runs_root, home=self.home)
            with CouncilWebServer(app, host="127.0.0.1", port=0) as server:
                _, providers = _http_json(server.url + "/api/providers")
                _, meta = _http_json(server.url + "/api/meta")
                _, preview = _http_json(
                    server.url + "/api/preview",
                    method="POST",
                    headers={"X-CSRF-Token": app.csrf_token, "Content-Type": "application/json"},
                    body={"models": {"all": "anthropic/claude-sonnet-4-6"}, "reasoning": "low"},
                )
        self.assertEqual("set", statuses["anthropic"]["status"])
        self.assertEqual("ANTHROPIC_API_KEY", statuses["anthropic"]["set_by"])
        self.assertEqual("set", statuses["openai"]["status"])  # from setUp
        self.assertEqual("missing", statuses["google"]["status"])
        self.assertEqual("not_needed", statuses["ollama"]["status"])
        self.assertEqual(providers["providers"], list(statuses.values()))
        for payload in (providers, meta, preview, statuses):
            text = json.dumps(payload)
            for value in ("sk-ant-very-secret", "gsk_another_secret", "sk-super-secret", "123456", "987654"):
                self.assertNotIn(value, text)
        allowed_keys = {"id", "label", "example_model", "status", "env_vars", "set_by", "kind"}
        for item in providers["providers"]:
            self.assertEqual(allowed_keys, set(item))

    def test_preview_endpoint_enforces_csrf_and_host_checks(self) -> None:
        app = CouncilWebApp(runs_root=self.runs_root, home=self.home)
        with CouncilWebServer(app, host="127.0.0.1", port=0) as server:
            status, err = _http_json(server.url + "/api/preview", method="POST", body={"reasoning": "low"})
            self.assertEqual(403, status)
            self.assertIn("CSRF", err["error"])

            good = {"X-CSRF-Token": app.csrf_token, "Content-Type": "application/json"}
            status, _ = _http_json(
                server.url + "/api/preview", method="POST", body={"reasoning": "low"},
                headers={**good, "Host": "attacker.example"},
            )
            self.assertEqual(403, status)
            status, _ = _http_json(server.url + "/api/providers", headers={"Host": "attacker.example"})
            self.assertEqual(403, status)

            status, preview = _http_json(server.url + "/api/preview", method="POST", body={"reasoning": "low"}, headers=good)
            self.assertEqual(200, status)
            self.assertEqual("coordinator", preview["seats"][3]["id"])

            status, err = _http_json(
                server.url + "/api/preview", method="POST", headers=good,
                body={"reasoning": "auto", "skip_intake": True},
            )
            self.assertEqual(400, status)
            self.assertIn("intake", err["error"])

    def test_blocked_run_cannot_resume_or_follow_up(self) -> None:
        app = CouncilWebApp(runs_root=self.runs_root, home=self.home)
        bad_run = self.runs_root / "run-blocked"
        bad_run.mkdir()
        (bad_run / "manifest.json").write_text(
            json.dumps(
                {
                    "snapshot_format": "explicit-text-context-v1",
                    "source_root": "source",
                    "files": {},
                    "packs": {"analyst": "01.txt", "critic": "02.txt", "practical": "03.txt"},
                    "council_config": {
                        "mode": "general",
                        "prompt": "Blocked task",
                        "models": {
                            "analyst": "openai/gpt-5",
                            "critic": "openai/gpt-5",
                            "practical": "openai/gpt-5",
                            "coordinator": "openai/gpt-5",
                        },
                        "roles": {
                            "analyst": "a",
                            "critic": "c",
                            "practical": "p",
                            "coordinator": "coord",
                        },
                        "context_files": [],
                    },
                }
            ),
            encoding="utf-8",
        )
        (bad_run / "state.json").write_text(
            json.dumps(
                {
                    "run_id": "run-blocked",
                    "status": "blocked",
                    "operations": {"brief": {"status": "unknown", "error_detail": "Timeout"}},
                }
            ),
            encoding="utf-8",
        )

        with self.assertRaises(ConfigurationError):
            app.resume_run("run-blocked")
        with self.assertRaises(ConfigurationError):
            app.follow_up_run("run-blocked", {"question": "What happened?"})


if __name__ == "__main__":
    unittest.main()
