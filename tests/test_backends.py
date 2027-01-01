"""Per-seat sign-in backends (``amp/`` prefix): routing, safety, readiness, usage and UI.

Only synthetic SDK streams and fake command runners are used: no model is called and no
sign-in on this machine is read.
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import test_amp_transport as amp_fakes
import test_orchestrator as orch_fakes
from test_web_ui import _http_json

from ai_council import backends
from ai_council.config import (
    ConfigurationError,
    apply_model_overrides,
    backend_of,
    resolve_configuration,
    uses_amp,
    validate_configuration,
)
from ai_council.ledger import _check_origin
from ai_council.orchestrator import CouncilBlockedError, run_council
from ai_council.transports import (
    AmpTransport,
    ApiTransport,
    RouterTransport,
    TransportError,
    TransportRejectedError,
    TransportRequest,
    TransportResponse,
    TransportTimeoutError,
    build_transport,
)
from ai_council.transports.amp import AmpCallError
from ai_council.usage import aggregate_usage, summarize_run_usage
from ai_council.web_ui import CouncilWebApp, CouncilWebServer

ORIGIN = "https://example.ampcode.app"
AMP_MODEL = "amp/anthropic/claude-sonnet-4-6"


class ConfigTests(unittest.TestCase):
    def test_backend_of(self) -> None:
        self.assertEqual("amp", backend_of("amp/anthropic/claude-sonnet-4-6"))
        self.assertEqual("api", backend_of("anthropic/claude-sonnet-4-6"))
        self.assertEqual("api", backend_of("openrouter/amp/x"))
        self.assertEqual("api", backend_of("amp"))

    def test_amp_seat_needs_provider_and_model(self) -> None:
        config = resolve_configuration(prompt="Q", model_overrides=["critic=" + AMP_MODEL])
        self.assertEqual(AMP_MODEL, config["models"]["critic"])
        self.assertTrue(uses_amp(config))
        for bad in ("amp/claude-sonnet-4-6", "amp/a/b/c"):
            with self.assertRaisesRegex(ConfigurationError, "amp/anthropic/claude-sonnet-4-6"):
                resolve_configuration(prompt="Q", model_overrides=["critic=" + bad])

    def test_helper_seat_counts_for_uses_amp(self) -> None:
        config = resolve_configuration(prompt="Q", run_defaults=True, model_overrides=["advocate=" + AMP_MODEL])
        self.assertNotIn("amp/", json.dumps(config["models"]))
        self.assertTrue(uses_amp(config))
        self.assertFalse(uses_amp(resolve_configuration(prompt="Q")))

    def test_run_wide_amp_rejects_prefixed_seats_but_stays_compatible(self) -> None:
        plain = resolve_configuration(prompt="Q", transport="amp")
        self.assertTrue(uses_amp(plain))
        with self.assertRaisesRegex(ConfigurationError, "drop the amp/ prefix"):
            resolve_configuration(prompt="Q", transport="amp", model_overrides=["critic=" + AMP_MODEL])

    def test_per_seat_amp_run_needs_its_workspace_on_resume(self) -> None:
        config = resolve_configuration(prompt="Q", model_overrides=["critic=" + AMP_MODEL])
        with self.assertRaisesRegex(ConfigurationError, "origin"):
            _check_origin(config, "")
        with self.assertRaisesRegex(ConfigurationError, "origin"):
            _check_origin(config, ORIGIN, "https://ampcode.com")
        _check_origin(config, ORIGIN, ORIGIN)

    def test_ui_and_cli_build_the_same_configuration(self) -> None:
        cli = resolve_configuration(
            prompt="Pick a queue design",
            model_overrides=["critic=" + AMP_MODEL, "analyst=openai/gpt-5"],
            intake=True,
            reasoning="auto",
            run_defaults=True,
        )
        with tempfile.TemporaryDirectory() as tmp:
            app = CouncilWebApp(runs_root=Path(tmp) / "runs", home=Path(tmp) / "home")
            ui = app._build_configuration(
                {"prompt": "Pick a queue design", "models": {"critic": AMP_MODEL, "analyst": "openai/gpt-5"}}
            )
        self.assertEqual(cli, ui)
        # A saved run configuration round-trips unchanged, so resume sees the same seats.
        self.assertEqual(ui, validate_configuration(json.loads(json.dumps(ui))))
        self.assertEqual(ui, apply_model_overrides(ui, []))


class BuildTransportTests(unittest.TestCase):
    def test_plain_councils_keep_their_transport(self) -> None:
        self.assertIsInstance(build_transport({"models": {"critic": "openai/gpt-5"}}), ApiTransport)
        self.assertIsInstance(build_transport({"transport": "amp"}, origin=ORIGIN), AmpTransport)

    def test_prefixed_seat_gets_router_without_importing_the_sdk(self) -> None:
        sys.modules.pop("amp_sdk", None)
        transport = build_transport({"models": {"critic": AMP_MODEL}}, origin=ORIGIN)
        self.assertIsInstance(transport, RouterTransport)
        self.assertEqual(ORIGIN, transport.origin)
        self.assertNotIn("amp_sdk", sys.modules)


class _FakeApi:
    def __init__(self, handler=None) -> None:
        self.handler = handler
        self.requests: list[TransportRequest] = []
        self.checked: list[list[str]] = []

    def check_credentials(self, models, base_url=None) -> None:
        self.checked.append(list(models))

    async def invoke(self, request: TransportRequest) -> TransportResponse:
        self.requests.append(request)
        if self.handler is not None:
            return await self.handler(request)
        return TransportResponse(thread_id="T-api", model=request.model, text="api")

    async def aclose(self) -> None:
        pass


class RouterTests(unittest.IsolatedAsyncioTestCase):
    async def test_routes_by_prefix_and_keeps_prefix_in_response(self) -> None:
        api = _FakeApi()
        router = RouterTransport(api=api, origin=ORIGIN)
        amp = SimpleNamespace(
            invoke=AsyncMock(return_value=TransportResponse(thread_id="T-amp", model="anthropic/claude-sonnet-4-6", text="amp"))
        )
        router._amp = amp
        api_reply = await router.invoke(TransportRequest(prompt="p", model="openai/gpt-5"))
        amp_reply = await router.invoke(TransportRequest(prompt="p", model=AMP_MODEL, request_id="r:critic"))
        self.assertEqual("api", api_reply.text)
        self.assertEqual(["openai/gpt-5"], [r.model for r in api.requests])
        sent = amp.invoke.await_args.args[0]
        self.assertEqual("anthropic/claude-sonnet-4-6", sent.model)
        self.assertEqual("r:critic", sent.request_id)
        self.assertEqual(AMP_MODEL, amp_reply.model)

    def test_check_credentials_splits_api_and_amp(self) -> None:
        api = _FakeApi()
        router = RouterTransport(api=api, origin=ORIGIN)
        with patch("ai_council.transports.router.check_amp_ready") as ready:
            router.check_credentials(["openai/gpt-5", AMP_MODEL])
        self.assertEqual([["openai/gpt-5"]], api.checked)
        ready.assert_called_once_with(ORIGIN)

    def test_not_installed_no_cli_and_no_workspace_are_rejected_before_any_call(self) -> None:
        router = RouterTransport(api=_FakeApi(), origin=ORIGIN)
        with patch(
            "ai_council.transports.router._load_sdk",
            side_effect=ConfigurationError("Amp transport requires the optional 'amp' extra: pip install 'ai-council-cli[amp]'"),
        ), self.assertRaisesRegex(TransportRejectedError, r"pip install 'ai-council-cli\[amp\]'"):
            router.check_credentials([AMP_MODEL])
        with patch("ai_council.transports.router._load_sdk"), patch(
            "ai_council.transports.router.find_cli", side_effect=AmpCallError("missing")
        ), self.assertRaisesRegex(TransportRejectedError, "amp login"):
            router.check_credentials([AMP_MODEL])
        router.origin = ""
        with patch("ai_council.transports.router._load_sdk"), patch(
            "ai_council.transports.router.find_cli"
        ), self.assertRaisesRegex(TransportRejectedError, "ai-council setup --origin"):
            router.check_credentials([AMP_MODEL])


class RouterAmpSafetyTests(unittest.IsolatedAsyncioTestCase):
    """The router's amp/ path runs the real fail-closed AmpTransport over a synthetic SDK stream."""

    async def asyncSetUp(self) -> None:
        self.enterContext(patch.dict(sys.modules, {"amp_sdk": amp_fakes.FAKE_SDK, "amp_sdk.core": amp_fakes.FAKE_CORE}))
        temp = tempfile.TemporaryDirectory(prefix="router-amp-")
        self.addCleanup(temp.cleanup)
        self.cwd = Path(temp.name).resolve()
        self.events: list = []
        self.closed = False
        self.options: list = []

        async def fake_stream(prompt, options, **_kwargs):
            self.options.append(options)
            try:
                for event in self.events:
                    if event == "sleep":
                        await asyncio.sleep(10)
                    yield event
            finally:
                self.closed = True

        self.enterContext(
            patch("ai_council.transports.amp._export_thread_model", new=AsyncMock(return_value=amp_fakes.MODEL))
        )
        self.enterContext(patch("ai_council.transports.amp._sdk_stream", side_effect=fake_stream))
        self.enterContext(
            patch(
                "ai_council.transports.amp.asyncio.create_subprocess_exec",
                side_effect=AssertionError("Tests must not launch an actual subprocess"),
            )
        )
        self.router = RouterTransport(api=_FakeApi(), origin=ORIGIN)

    async def invoke(self, timeout: float = 1.0) -> TransportResponse:
        return await self.router.invoke(
            TransportRequest(prompt="p", model="amp/" + amp_fakes.MODEL, cwd=self.cwd, timeout_seconds=timeout)
        )

    async def test_success_asks_amp_for_zero_tools(self) -> None:
        self.events = [amp_fakes.init(), amp_fakes.assistant(), amp_fakes.result()]
        reply = await self.invoke()
        self.assertEqual("amp/" + amp_fakes.MODEL, reply.model)
        self.assertEqual({"input_tokens": 12, "output_tokens": 3}, reply.usage)
        self.assertTrue(self.closed)
        self.assertFalse(list(self.cwd.iterdir()), "the settings file is removed after the call")

    async def test_every_tool_event_is_rejected(self) -> None:
        tool_block = {"type": "tool_use", "id": "x", "name": "Bash", "input": {}}
        cases = {
            "tool_use block": [amp_fakes.init(), amp_fakes.assistant(message={"model": amp_fakes.MODEL, "content": [tool_block]})],
            "tool_result block": [
                amp_fakes.init(),
                amp_fakes.assistant(message={"model": amp_fakes.MODEL, "content": [{"type": "tool_result", "tool_use_id": "x"}]}),
            ],
            "tool_use stop": [
                amp_fakes.init(),
                amp_fakes.assistant(message={"model": amp_fakes.MODEL, "content": [{"type": "text", "text": "a"}], "stop_reason": "tool_use"}),
            ],
            "sub-agent output": [amp_fakes.init(), amp_fakes.assistant(parent_tool_use_id="x")],
            "tools exposed": [amp_fakes.init(tools=["Bash"])],
            "mcp exposed": [amp_fakes.init(mcp_servers=[{"name": "x"}])],
        }
        for label, events in cases.items():
            with self.subTest(label):
                self.events = [*events, amp_fakes.result()]
                with self.assertRaisesRegex(TransportError, "Safety violation") as caught:
                    await self.invoke()
                self.assertNotIsInstance(caught.exception, TransportRejectedError)
                self.assertTrue(self.closed)

    async def test_timeout_closes_the_stream(self) -> None:
        self.events = [amp_fakes.init(), "sleep"]
        with self.assertRaises(TransportTimeoutError):
            await self.invoke(timeout=0.05)
        self.assertTrue(self.closed)


class CouncilWithAmpSeatTests(unittest.IsolatedAsyncioTestCase):
    """A full council where only the critic runs on Amp."""

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.run_dir = Path(temp.name) / "run"
        self.run_dir.mkdir()
        home = Path(temp.name) / "home"
        home.mkdir()
        (home / "workspace.txt").write_text(ORIGIN + "\n", encoding="utf-8")
        self.enterContext(patch.dict(os.environ, {"AI_COUNCIL_HOME": str(home)}))
        self.origin = ORIGIN

    def manifest(self) -> dict:
        manifest = orch_fakes.OrchestratorTests.general_manifest(self)
        manifest["council_config"]["models"]["critic"] = "amp/synthetic/shared-model"
        return manifest

    def router(self, amp_handler) -> tuple[RouterTransport, _FakeApi, list[TransportRequest]]:
        _calls, recording = orch_fakes.OrchestratorTests.general_transport()
        api = _FakeApi(recording.invoke)
        router = RouterTransport(api=api, origin=ORIGIN)
        amp_requests: list[TransportRequest] = []

        async def amp_invoke(request: TransportRequest) -> TransportResponse:
            amp_requests.append(request)
            return await amp_handler(request, recording)

        router._amp = SimpleNamespace(invoke=amp_invoke)
        return router, api, amp_requests

    def state(self) -> dict:
        return json.loads((self.run_dir / "state.json").read_text(encoding="utf-8"))

    async def test_amp_seat_runs_on_amp_and_is_billed_as_subscription(self) -> None:
        async def through(request, recording):
            reply = await recording.invoke(request)
            return TransportResponse(
                thread_id=reply.thread_id, model=request.model, text=reply.text, usage={"input_tokens": 100, "output_tokens": 50}
            )

        router, api, amp_requests = self.router(through)
        with patch("ai_council.transports.router.check_amp_ready"):
            state = await run_council(self.run_dir, self.manifest(), transport=router)
        self.assertEqual("complete", state["status"])
        self.assertTrue(amp_requests)
        self.assertEqual({"synthetic/shared-model"}, {r.model for r in amp_requests})
        self.assertTrue(all(r.request_id.endswith("-critic") for r in amp_requests))
        self.assertFalse(any(r.request_id.endswith("-critic") for r in api.requests))
        saved = self.state()
        self.assertEqual("amp/synthetic/shared-model", saved["operations"]["iteration-1-critic"]["model"])
        self.assertEqual(ORIGIN, saved["amp_url"])

        usage = summarize_run_usage(self.run_dir)
        critic = [op for op in usage["operations"] if op["role"] == "critic"]
        self.assertTrue(critic and all(op["cost_status"] == "subscription" for op in critic))
        self.assertTrue(all(op["estimated_cost_usd"] is None for op in critic))
        self.assertEqual(150, critic[0]["total_tokens"])
        self.assertEqual(len(critic), usage["totals"]["subscription_calls"])
        self.assertEqual("subscription", usage["by_role"]["critic"]["cost_availability"])
        report = (self.run_dir / "report.md").read_text(encoding="utf-8")
        self.assertNotIn(ORIGIN + "/threads/", report)

    async def test_tool_use_on_the_amp_seat_fails_safely_and_is_recorded_unknown(self) -> None:
        async def tool_use(request, recording):
            if request.on_thread is not None:
                request.on_thread("T-00000000-0000-4000-8000-00000000000c")
            raise AmpCallError("Safety violation: tool use was emitted")

        router, _api, _amp = self.router(tool_use)
        with patch("ai_council.transports.router.check_amp_ready"), self.assertRaisesRegex(CouncilBlockedError, "Safety"):
            await run_council(self.run_dir, self.manifest(), transport=router)
        operations = self.state()["operations"]
        self.assertEqual("unknown", operations["iteration-1-critic"]["status"])
        self.assertEqual("done", operations["brief"]["status"])

    async def test_missing_amp_setup_stops_the_run_before_any_call(self) -> None:
        async def never(request, recording):
            raise AssertionError("no call may be made")

        router, api, amp_requests = self.router(never)
        with patch(
            "ai_council.transports.router.check_amp_ready",
            side_effect=TransportRejectedError("Amp seats need the Amp CLI on PATH; install it and sign in with: amp login"),
        ), self.assertRaises(TransportRejectedError):
            await run_council(self.run_dir, self.manifest(), transport=router)
        self.assertEqual([], api.requests)
        self.assertEqual([], amp_requests)
        self.assertFalse((self.run_dir / "state.json").exists())

    async def test_per_seat_amp_run_without_workspace_is_refused(self) -> None:
        (Path(os.environ["AI_COUNCIL_HOME"]) / "workspace.txt").unlink()
        router, api, _ = self.router(None)
        with self.assertRaisesRegex(ConfigurationError, "Amp origin"):
            await run_council(self.run_dir, self.manifest(), transport=router)
        self.assertEqual([], api.requests)


class UsageTests(unittest.TestCase):
    def write_state(self, root: Path, name: str, operations: dict) -> Path:
        run = root / name
        run.mkdir()
        (run / "state.json").write_text(json.dumps({"run_id": name, "status": "complete", "operations": operations}))
        return run

    def op(self, model: str) -> dict:
        return {"role": "critic", "status": "done", "model": model, "usage": {"input_tokens": 1000, "output_tokens": 1000}}

    def test_subscription_is_never_a_zero_dollar_cost(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            only_amp = self.write_state(root, "a", {"brief": self.op(AMP_MODEL)})
            mixed = self.write_state(root, "b", {"brief": self.op("openai/gpt-5"), "x": self.op(AMP_MODEL)})
            amp_totals = summarize_run_usage(only_amp)["totals"]
            self.assertIsNone(amp_totals["estimated_cost_usd"])
            self.assertEqual("subscription", amp_totals["cost_availability"])
            self.assertEqual(2000, amp_totals["total_tokens"])
            mixed_totals = summarize_run_usage(mixed)["totals"]
            self.assertEqual("estimated", mixed_totals["cost_availability"])
            self.assertAlmostEqual(0.01125, mixed_totals["estimated_cost_usd"])
            self.assertEqual(1, mixed_totals["subscription_calls"])
            both = aggregate_usage([only_amp, mixed])["totals"]
            self.assertEqual("estimated", both["cost_availability"])
            self.assertEqual(2, both["subscription_calls"])
            self.assertEqual("subscription", aggregate_usage([only_amp])["totals"]["cost_availability"])


def _completed(stdout: str, code: int = 0):
    return subprocess.CompletedProcess(args=[], returncode=code, stdout=stdout.encode())


SECRET_ACCOUNTS = json.dumps(
    {"accounts": [{"email": "person@example.com", "token": "sgamp_user_SECRET123", "url": ORIGIN}]}
)


class BackendStatusTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        (self.home / "workspace.txt").write_text(ORIGIN + "\n", encoding="utf-8")
        self.enterContext(patch.dict(os.environ, {"AI_COUNCIL_HOME": str(self.home)}))
        self.enterContext(patch("ai_council.backends.find_cli", return_value=Path("/usr/local/bin/amp")))
        self.enterContext(patch("ai_council.backends.importlib.util.find_spec", return_value=object()))
        self.runs: list[dict] = []

    def runner(self, stdout: str, code: int = 0):
        def run(args, **kwargs):
            self.runs.append({"args": args, **kwargs})
            return _completed(stdout, code)

        return run

    def test_signed_in_is_ready_and_leaks_nothing(self) -> None:
        payload = backends.backends_payload(refresh=True, run=self.runner(SECRET_ACCOUNTS))
        amp = payload["backends"][0]
        self.assertTrue(amp["ready"])
        self.assertIs(True, amp["signed_in"])
        text = json.dumps(payload)
        for leaked in ("SECRET123", "sgamp_", "person@example.com", '"token"', '"accounts"'):
            self.assertNotIn(leaked, text)
        call = self.runs[0]
        self.assertEqual([str(Path("/usr/local/bin/amp")), "account", "list", "--json"], call["args"])
        self.assertEqual(subprocess.DEVNULL, call["stdin"])
        self.assertEqual(subprocess.DEVNULL, call["stderr"])
        self.assertEqual(ORIGIN, call["env"]["AMP_URL"])
        self.assertNotIn("OPENAI_API_KEY", call["env"])
        self.assertEqual({"claude", "copilot"}, {x["id"] for x in payload["not_offered"]})

    def test_each_missing_piece_names_its_fix(self) -> None:
        amp = backends.amp_status(refresh=True, run=self.runner('{"accounts": []}'))
        self.assertIs(False, amp["signed_in"])
        self.assertFalse(amp["ready"])
        self.assertIn("signed in", amp["problem"])
        self.assertEqual("amp login", amp["sign_in_command"])

        amp = backends.amp_status(refresh=True, run=self.runner("not json"))
        self.assertIsNone(amp["signed_in"])
        self.assertFalse(amp["ready"])

        amp = backends.amp_status(refresh=True, run=self.runner(SECRET_ACCOUNTS, code=1))
        self.assertIsNone(amp["signed_in"])

        with patch("ai_council.backends.importlib.util.find_spec", return_value=None):
            amp = backends.amp_status(refresh=True, run=self.runner(SECRET_ACCOUNTS))
        self.assertFalse(amp["installed"])
        self.assertIn("not installed", amp["problem"])
        self.assertEqual("pip install 'ai-council-cli[amp]'", amp["install_command"])

        with patch("ai_council.backends.find_cli", side_effect=AmpCallError("x")):
            amp = backends.amp_status(refresh=True, run=self.runner(SECRET_ACCOUNTS))
        self.assertFalse(amp["cli_found"])
        self.assertIsNone(amp["signed_in"])

        (self.home / "workspace.txt").unlink()
        amp = backends.amp_status(refresh=True, run=self.runner(SECRET_ACCOUNTS))
        self.assertEqual("", amp["workspace"])
        self.assertIn("workspace", amp["problem"])

    def test_timeout_is_unknown_not_signed_in(self) -> None:
        def slow(args, **kwargs):
            self.assertEqual(backends._STATUS_TIMEOUT, kwargs["timeout"])
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])

        self.assertIsNone(backends.amp_status(refresh=True, run=slow)["signed_in"])

    def test_results_are_cached_until_refresh(self) -> None:
        backends.amp_status(refresh=True, run=self.runner(SECRET_ACCOUNTS))
        backends.amp_status(run=self.runner(SECRET_ACCOUNTS))
        self.assertEqual(1, len(self.runs))
        backends.amp_status(refresh=True, run=self.runner(SECRET_ACCOUNTS))
        self.assertEqual(2, len(self.runs))


class WebBackendsTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.dict(os.environ, {"AI_COUNCIL_HOME": str(self.root / "home")}))
        self.app = CouncilWebApp(runs_root=self.root / "runs", home=self.root / "home")
        self.status = {
            "id": "amp", "label": "Amp", "ready": False, "problem": "No Amp account is signed in.",
            "signed_in": False,
        }
        self.enterContext(
            patch("ai_council.web_ui.backends_payload", side_effect=lambda refresh=False: {
                "backends": [copy.deepcopy(self.status)], "not_offered": [],
            })
        )

    def test_api_backends_needs_csrf_and_loopback_host(self) -> None:
        with CouncilWebServer(self.app, host="127.0.0.1", port=0) as server:
            status, body = _http_json(server.url + "/api/backends")
            self.assertEqual(403, status)
            self.assertIn("CSRF", body["error"])
            good = {"X-CSRF-Token": self.app.csrf_token}
            status, _ = _http_json(server.url + "/api/backends", headers={**good, "Host": "attacker.example"})
            self.assertEqual(403, status)
            status, body = _http_json(server.url + "/api/backends?refresh=1", headers=good)
            self.assertEqual(200, status)
            self.assertEqual("amp", body["backends"][0]["id"])

    def test_preview_badges_amp_seats_and_warns_when_not_ready(self) -> None:
        body = {"prompt": "Q", "models": {"critic": AMP_MODEL, "analyst": "openai/gpt-5"}}
        preview = self.app.preview_configuration(body)
        seats = {seat["id"]: seat for seat in preview["seats"]}
        self.assertEqual("backend_missing", seats["critic"]["key"]["status"])
        self.assertEqual("No Amp account is signed in.", seats["critic"]["key"]["problem"])
        self.assertNotEqual("backend_missing", seats["analyst"]["key"]["status"])
        self.status.update(ready=True, problem=None, signed_in=True)
        preview = self.app.preview_configuration(body)
        self.assertEqual("backend_ready", {s["id"]: s for s in preview["seats"]}["critic"]["key"]["status"])

    def test_start_refuses_amp_seat_without_workspace(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "Amp workspace"):
            self.app.create_run({"prompt": "Q", "models": {"critic": AMP_MODEL}})


if __name__ == "__main__":
    unittest.main()
