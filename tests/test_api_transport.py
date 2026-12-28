"""Tests for standard HTTP API transport and transport factory."""

from __future__ import annotations

import io
import json
import os
import re
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

import httpx

from ai_council.config import ConfigurationError
from ai_council.transports import (
    AmpTransport,
    ApiTransport,
    LLMTransport,
    PromptBudgetError,
    TransportError,
    TransportRequest,
    TransportTimeoutError,
    build_transport,
)

_TID_RE = re.compile(r"T-[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\Z")


class ApiTransportTests(unittest.IsolatedAsyncioTestCase):
    def _mock_client(self, handler):
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def test_implements_llm_transport_protocol(self) -> None:
        self.assertIsInstance(ApiTransport(), LLMTransport)

    async def test_anthropic_messages_format_and_history(self) -> None:
        captured: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["url"] = str(request.url)
            captured["headers"] = dict(request.headers)
            captured["body"] = json.loads(request.content.decode("utf-8"))
            return httpx.Response(
                200,
                json={
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-sonnet-4-6",
                    "stop_reason": "end_turn",
                    "content": [{"type": "text", "text": "anthropic reply"}],
                    "usage": {"input_tokens": 10, "output_tokens": 5},
                },
            )

        observed: list[str] = []
        prior = [{"role": "user", "content": "prev"}, {"role": "assistant", "content": "ok"}]
        async with self._mock_client(handler) as client:
            transport = ApiTransport(client=client)
            with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "synthetic-anth-key"}, clear=True):
                response = await transport.invoke(
                    TransportRequest(
                        prompt="next question",
                        model="anthropic/claude-sonnet-4-6",
                        system_role="Be concise",
                        history=prior,
                        on_thread=observed.append,
                    )
                )

        self.assertEqual(captured["url"], "https://api.anthropic.com/v1/messages")
        self.assertEqual(captured["headers"]["x-api-key"], "synthetic-anth-key")
        self.assertEqual(captured["headers"]["anthropic-version"], "2023-06-01")
        self.assertEqual(captured["body"]["model"], "claude-sonnet-4-6")
        self.assertEqual(captured["body"]["system"], "Be concise")
        self.assertNotIn("tools", captured["body"])
        self.assertEqual(
            captured["body"]["messages"],
            [*prior, {"role": "user", "content": "next question"}],
        )
        self.assertEqual(len(observed), 1)
        self.assertRegex(observed[0], _TID_RE)
        self.assertEqual(response.thread_id, observed[0])
        self.assertEqual(response.model, "anthropic/claude-sonnet-4-6")
        self.assertEqual(response.text, "anthropic reply")
        self.assertEqual(response.usage, {"input_tokens": 10, "output_tokens": 5})
        self.assertEqual(
            response.history,
            [
                *prior,
                {"role": "user", "content": "next question"},
                {"role": "assistant", "content": "anthropic reply"},
            ],
        )

    async def test_openai_openrouter_google_chat_completions_formats(self) -> None:
        cases = [
            (
                "openai/gpt-5",
                {"OPENAI_API_KEY": "synthetic-openai-key"},
                "https://api.openai.com/v1/chat/completions",
                "gpt-5",
                "synthetic-openai-key",
            ),
            (
                "openrouter/anthropic/claude-sonnet-4-6",
                {"OPENROUTER_API_KEY": "synthetic-or-key"},
                "https://openrouter.ai/api/v1/chat/completions",
                "anthropic/claude-sonnet-4-6",
                "synthetic-or-key",
            ),
            (
                "google/gemini-2.5-pro",
                {"GEMINI_API_KEY": "synthetic-gem-key"},
                "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
                "gemini-2.5-pro",
                "synthetic-gem-key",
            ),
            (
                "google-vertex/gemini-2.5-pro",
                {"GOOGLE_API_KEY": "synthetic-goog-key"},
                "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
                "gemini-2.5-pro",
                "synthetic-goog-key",
            ),
            (
                "openai/gpt-5",
                {"AI_COUNCIL_API_KEY": "synthetic-shared-key"},
                "https://api.openai.com/v1/chat/completions",
                "gpt-5",
                "synthetic-shared-key",
            ),
        ]
        for model, env, expected_url, expected_model, expected_key in cases:
            with self.subTest(model=model, env_keys=list(env)):
                captured: dict = {}

                def handler(request: httpx.Request, target: dict = captured) -> httpx.Response:
                    target["url"] = str(request.url)
                    target["headers"] = dict(request.headers)
                    target["body"] = json.loads(request.content.decode("utf-8"))
                    return httpx.Response(
                        200,
                        json={
                            "choices": [
                                {
                                    "message": {"role": "assistant", "content": "compat reply"},
                                    "finish_reason": "stop",
                                }
                            ],
                            "usage": {"prompt_tokens": 8, "completion_tokens": 4},
                        },
                    )

                async with self._mock_client(handler) as client:
                    transport = ApiTransport(client=client)
                    with patch.dict(os.environ, env, clear=True):
                        response = await transport.invoke(
                            TransportRequest(
                                prompt="hello",
                                model=model,
                                system_role="system instructions",
                            )
                        )

                self.assertEqual(captured["url"], expected_url)
                self.assertEqual(captured["headers"]["authorization"], f"Bearer {expected_key}")
                self.assertEqual(captured["body"]["model"], expected_model)
                self.assertNotIn("tools", captured["body"])
                self.assertEqual(
                    captured["body"]["messages"],
                    [
                        {"role": "system", "content": "system instructions"},
                        {"role": "user", "content": "hello"},
                    ],
                )
                self.assertEqual(response.text, "compat reply")
                self.assertEqual(response.model, model)

    async def test_ollama_requires_no_api_key_and_supports_ollama_host(self) -> None:
        captured_urls: list[str] = []
        captured_headers: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured_urls.append(str(request.url))
            captured_headers.append(dict(request.headers))
            return httpx.Response(
                200,
                json={"choices": [{"message": {"role": "assistant", "content": "local reply"}}]},
            )

        async with self._mock_client(handler) as client:
            transport = ApiTransport(client=client)
            with patch.dict(os.environ, {}, clear=True):
                res1 = await transport.invoke(TransportRequest(prompt="hi", model="ollama/llama3.2"))
            with patch.dict(os.environ, {"OLLAMA_HOST": "http://127.0.0.1:11435"}, clear=True):
                res2 = await transport.invoke(TransportRequest(prompt="hi", model="ollama/llama3.2"))

        self.assertEqual(res1.text, "local reply")
        self.assertEqual(res2.text, "local reply")
        self.assertEqual(
            captured_urls,
            [
                "http://localhost:11434/v1/chat/completions",
                "http://127.0.0.1:11435/v1/chat/completions",
            ],
        )
        self.assertNotIn("authorization", captured_headers[0])

    async def test_custom_base_url_routing_and_local_optional_key(self) -> None:
        captured: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["url"] = str(request.url)
            captured["headers"] = dict(request.headers)
            return httpx.Response(
                200,
                json={"choices": [{"message": {"role": "assistant", "content": "custom reply"}}]},
            )

        async with self._mock_client(handler) as client:
            transport = ApiTransport(base_url="https://proxy.example/v1", client=client)
            with patch.dict(os.environ, {"OPENAI_API_KEY": "synthetic-key"}, clear=True):
                await transport.invoke(TransportRequest(prompt="hi", model="openai/gpt-5"))
            self.assertEqual(captured["url"], "https://proxy.example/v1/chat/completions")

            with patch.dict(os.environ, {}, clear=True):
                await transport.invoke(
                    TransportRequest(
                        prompt="hi",
                        model="custom/qwen",
                        base_url="http://127.0.0.1:8000/v1",
                    )
                )
            self.assertEqual(captured["url"], "http://127.0.0.1:8000/v1/chat/completions")
            self.assertNotIn("authorization", captured["headers"])

            with (
                patch.dict(os.environ, {}, clear=True),
                self.assertRaisesRegex(TransportError, "OPENAI_API_KEY"),
            ):
                await transport.invoke(TransportRequest(prompt="hi", model="openai/gpt-5"))

    async def test_compatible_provider_urls_and_env_var_order(self) -> None:
        captured: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["url"] = str(request.url)
            captured["auth"] = request.headers.get("authorization")
            return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

        cases = [
            ("groq", "GROQ_API_KEY", "https://api.groq.com/openai/v1/chat/completions"),
            ("deepseek", "DEEPSEEK_API_KEY", "https://api.deepseek.com/chat/completions"),
            ("mistral", "MISTRAL_API_KEY", "https://api.mistral.ai/v1/chat/completions"),
            ("together", "TOGETHER_API_KEY", "https://api.together.ai/v1/chat/completions"),
        ]
        async with self._mock_client(handler) as client:
            transport = ApiTransport(client=client)
            for provider, env_var, url in cases:
                request = TransportRequest(prompt="hi", model=f"{provider}/some-model")
                both = {env_var: "own-key", "AI_COUNCIL_API_KEY": "shared-key"}
                for env, key in ((both, "own-key"), ({"AI_COUNCIL_API_KEY": "shared-key"}, "shared-key")):
                    with self.subTest(provider=provider, key=key), patch.dict(os.environ, env, clear=True):
                        await transport.invoke(request)
                        self.assertEqual(captured, {"url": url, "auth": f"Bearer {key}"})

                with self.subTest(provider=provider, base_url=True), patch.dict(os.environ, both, clear=True):
                    await transport.invoke(
                        TransportRequest(prompt="hi", model=request.model, base_url="https://proxy.example/v1")
                    )
                    self.assertEqual(captured["url"], "https://proxy.example/v1/chat/completions")
                    self.assertEqual(captured["auth"], "Bearer own-key")

                with (
                    self.subTest(provider=provider, missing_key=True),
                    patch.dict(os.environ, {}, clear=True),
                    self.assertRaisesRegex(TransportError, env_var),
                ):
                    await transport.invoke(request)

    async def test_tool_calls_and_tool_use_rejected(self) -> None:
        bad_payloads = [
            (
                "openai/gpt-5",
                {"OPENAI_API_KEY": "k"},
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [{"id": "c1", "type": "function"}],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ]
                },
            ),
            (
                "openai/gpt-5",
                {"OPENAI_API_KEY": "k"},
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "ok",
                                "function_call": {"name": "read_file"},
                            },
                            "finish_reason": "function_call",
                        }
                    ]
                },
            ),
            (
                "anthropic/claude-sonnet-4-6",
                {"ANTHROPIC_API_KEY": "k"},
                {
                    "stop_reason": "tool_use",
                    "content": [{"type": "tool_use", "id": "tu_1", "name": "bash", "input": {}}],
                },
            ),
            (
                "anthropic/claude-sonnet-4-6",
                {"ANTHROPIC_API_KEY": "k"},
                {
                    "stop_reason": "end_turn",
                    "content": [
                        {"type": "text", "text": "hi"},
                        {"type": "tool_use", "id": "tu_1", "name": "bash", "input": {}},
                    ],
                },
            ),
        ]
        for model, env, payload in bad_payloads:
            with self.subTest(model=model, payload=payload):
                async with self._mock_client(lambda _req, body=payload: httpx.Response(200, json=body)) as client:
                    transport = ApiTransport(client=client)
                    with (
                        patch.dict(os.environ, env, clear=True),
                        self.assertRaisesRegex(TransportError, "Safety violation: tool use was emitted"),
                    ):
                        await transport.invoke(TransportRequest(prompt="hi", model=model))

    async def test_missing_api_key_error_names_env_var_only(self) -> None:
        cases = [
            ("anthropic/claude-sonnet-4-6", "ANTHROPIC_API_KEY"),
            ("openai/gpt-5", "OPENAI_API_KEY"),
            ("openrouter/openai/gpt-5", "OPENROUTER_API_KEY"),
            ("google/gemini-2.5-pro", "GEMINI_API_KEY"),
        ]
        called = False

        def handler(_req: httpx.Request) -> httpx.Response:
            nonlocal called
            called = True
            return httpx.Response(200, json={})

        async with self._mock_client(handler) as client:
            transport = ApiTransport(client=client)
            for model, expected_env in cases:
                with (
                    self.subTest(model=model),
                    patch.dict(os.environ, {}, clear=True),
                    self.assertRaisesRegex(TransportError, expected_env),
                ):
                    await transport.invoke(TransportRequest(prompt="hi", model=model))
        self.assertFalse(called)

    async def test_http_error_and_timeout_never_echo_secrets_or_body(self) -> None:
        secret = "sk-synthetic-super-secret-99999"
        raw_body = "upstream raw diagnostic secret body"

        def fail_http(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(401, text=raw_body)

        stdout, stderr = io.StringIO(), io.StringIO()
        async with self._mock_client(fail_http) as client:
            transport = ApiTransport(client=client)
            with (
                redirect_stdout(stdout),
                redirect_stderr(stderr),
                patch.dict(os.environ, {"OPENAI_API_KEY": secret}, clear=True),
                self.assertRaisesRegex(TransportError, "401") as ctx,
            ):
                await transport.invoke(TransportRequest(prompt="hi", model="openai/gpt-5"))
        self.assertNotIn(secret, str(ctx.exception))
        self.assertNotIn(raw_body, str(ctx.exception))
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), "")

        def redirect_http(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(302, headers={"location": "https://other.invalid/"}, text="redirect")

        async with self._mock_client(redirect_http) as client:
            transport = ApiTransport(client=client)
            with (
                patch.dict(os.environ, {"OPENAI_API_KEY": secret}, clear=True),
                self.assertRaisesRegex(TransportError, "HTTP status 302"),
            ):
                await transport.invoke(TransportRequest(prompt="hi", model="openai/gpt-5"))

        for bad_model in ("/model", "openai/"):
            async with self._mock_client(fail_http) as client:
                transport = ApiTransport(client=client)
                with self.subTest(bad_model=bad_model), self.assertRaisesRegex(ValueError, "provider/model"):
                    await transport.invoke(TransportRequest(prompt="hi", model=bad_model))

        def timeout_handler(req: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("timed out with secret " + secret, request=req)

        observed: list[str] = []
        async with self._mock_client(timeout_handler) as client:
            transport = ApiTransport(client=client)
            with (
                patch.dict(os.environ, {"OPENAI_API_KEY": secret}, clear=True),
                self.assertRaises(TransportTimeoutError) as t_ctx,
            ):
                await transport.invoke(
                    TransportRequest(
                        prompt="hi",
                        model="openai/gpt-5",
                        on_thread=observed.append,
                    )
                )
        self.assertEqual(len(observed), 1)
        self.assertRegex(observed[0], _TID_RE)
        self.assertNotIn(secret, str(t_ctx.exception))

    async def test_http_error_includes_model_without_secrets_or_body(self) -> None:
        secret = "sk-synthetic-super-secret-88888"
        raw_body = "upstream secret response payload"
        model = "openrouter/anthropic/claude-sonnet-4-6"

        def fail_http(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(
                402,
                headers={"x-upstream-secret": secret},
                text=raw_body,
            )

        async with self._mock_client(fail_http) as client:
            transport = ApiTransport(client=client)
            with (
                patch.dict(os.environ, {"OPENROUTER_API_KEY": secret}, clear=True),
                self.assertRaises(TransportError) as ctx,
            ):
                await transport.invoke(TransportRequest(prompt="hi", model=model))

        msg = str(ctx.exception)
        self.assertIn(model, msg)
        self.assertIn("HTTP status 402", msg)
        self.assertNotIn(secret, msg)
        self.assertNotIn(raw_body, msg)
        self.assertNotIn("openrouter.ai", msg)

    async def test_existing_thread_id_reused_and_prompt_budget_enforced(self) -> None:
        existing_tid = "T-00000000-0000-4000-8000-000000000099"
        called = 0

        def handler(_req: httpx.Request) -> httpx.Response:
            nonlocal called
            called += 1
            return httpx.Response(
                200,
                json={"choices": [{"message": {"role": "assistant", "content": "ok"}}]},
            )

        observed: list[str] = []
        async with self._mock_client(handler) as client:
            transport = ApiTransport(client=client)
            with patch.dict(os.environ, {"OPENAI_API_KEY": "k"}, clear=True):
                res = await transport.invoke(
                    TransportRequest(
                        prompt="hi",
                        model="openai/gpt-5",
                        thread_id=existing_tid,
                        on_thread=observed.append,
                    )
                )
                with self.assertRaises(PromptBudgetError):
                    await transport.invoke(TransportRequest(prompt="x" * 140_001, model="openai/gpt-5"))
                with self.assertRaises(ValueError):
                    await transport.invoke(TransportRequest(prompt="   ", model="openai/gpt-5"))

        self.assertEqual(res.thread_id, existing_tid)
        self.assertEqual(observed, [existing_tid])
        self.assertEqual(called, 1)

    async def test_build_transport_factory(self) -> None:
        default_t = build_transport({})
        self.assertIsInstance(default_t, ApiTransport)

        api_t = build_transport({"transport": "api", "base_url": "https://example.com/v1"})
        self.assertIsInstance(api_t, ApiTransport)
        self.assertEqual(api_t.base_url, "https://example.com/v1")

        amp_t = build_transport({"transport": "amp"}, origin="https://ampcode.com")
        self.assertIsInstance(amp_t, AmpTransport)
        self.assertNotIn("amp_sdk", sys.modules)

        with self.assertRaises(ConfigurationError):
            build_transport({"transport": "bogus"})


if __name__ == "__main__":
    unittest.main()
