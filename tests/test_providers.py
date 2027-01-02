"""Known and custom providers added from Settings: validation, storage, routing and the web UI endpoints."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
from pathlib import Path

import httpx
import pytest
from test_web_ui import _http_json

from ai_council import credentials, providers
from ai_council.config import resolve_configuration
from ai_council.transports.api import ApiTransport, _resolve_route
from ai_council.transports.base import TransportError, TransportRejectedError, TransportRequest, TransportTimeoutError
from ai_council.web_ui import CouncilWebApp, CouncilWebServer, check_provider_key, credentials_payload

SECRET = "gw_custom_secret_value_9731"
POSIX = os.name == "posix"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (*credentials.SAVABLE_ENV_VARS, "AI_COUNCIL_API_KEY", "GOOGLE_API_KEY", "TEAM_GW_API_KEY"):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize("slug", ["", "A", "1abc", "has space", "trailing-", "x" * 40, "groq", "xai", "ai-council", "amp"])
def test_rejects_bad_or_clashing_slugs(slug: str) -> None:
    with pytest.raises(credentials.CredentialError):
        providers.validate_slug(slug)


@pytest.mark.parametrize(
    "url",
    [
        "", "gateway.example.com/v1", "ftp://example.com", "http://example.com/v1", "http://10.0.0.5/v1",
        "https://user:pw@example.com/v1", "https://key@example.com/v1", "https://example.com/v1?key=abc",
        "https://example.com/v1#x", "https://exa mple.com", "https://example.com:99999/v1", "javascript:alert(1)",
    ],
)
def test_rejects_unsafe_base_urls(url: str) -> None:
    with pytest.raises(credentials.CredentialError) as caught:
        providers.validate_base_url(url)
    assert "pw" not in str(caught.value) and "abc" not in str(caught.value)


@pytest.mark.parametrize(
    "url", ["https://gw.example.com/v1/", "http://localhost:8000/v1", "http://127.0.0.1:11434/v1", "http://[::1]:8000"]
)
def test_accepts_https_and_loopback_http(url: str) -> None:
    assert providers.validate_base_url(url) == url.rstrip("/")


def test_infron_route_uses_only_its_dedicated_key(monkeypatch: pytest.MonkeyPatch) -> None:
    model = "infron/qwen/qwen3.6-plus"
    url = "https://llm.onerouter.pro/v1/chat/completions"
    for base_url in (None, url, url.removesuffix("/chat/completions")):
        assert _resolve_route(model, base_url) == ("openai", url, "qwen/qwen3.6-plus", ("INFRON_API_KEY",))
    monkeypatch.setenv("AI_COUNCIL_API_KEY", "shared")
    monkeypatch.setenv("OPENAI_API_KEY", "unrelated")
    with pytest.raises(TransportRejectedError, match="INFRON_API_KEY"):
        ApiTransport().check_credentials([model])
    credentials.save_key("INFRON_API_KEY", SECRET)
    ApiTransport().check_credentials([model])
    with pytest.raises(TransportRejectedError):
        ApiTransport(base_url="https://other.example/v1").check_credentials([model])
    for bad in ("infron/bare", "infron//id", "infron/vendor/"):
        with pytest.raises(TransportRejectedError):
            _resolve_route(bad, None)

    item = next(p for p in credentials_payload()["providers"] if p["id"] == "infron")
    assert item["saved"] and not item["testable"] and item["example_model"] == model
    assert SECRET not in json.dumps(item)
    with pytest.raises(credentials.CredentialError, match="no free key check"):
        check_provider_key("infron")


def test_infron_settings_add_preview_and_remove(tmp_path: Path) -> None:
    app = CouncilWebApp(runs_root=tmp_path / "runs", home=tmp_path / "home")
    with CouncilWebServer(app, host="127.0.0.1", port=0) as server:
        post = lambda path, data: _http_json(server.url + path, method="POST", headers=_headers(app), body=data)
        status, added = post("/api/providers/add", {"kind": "known", "id": "infron", "key": SECRET})
        assert status == 200 and added["added"] == "infron"
        status, preview = post("/api/preview", {
            "prompt": "Test", "models": {"all": "infron/qwen/qwen3.6-plus"}, "skip_intake": True, "reasoning": "low",
        })
        assert status == 200, preview
        assert {seat["key"]["set_by"] for seat in preview["seats"]} == {"INFRON_API_KEY"}
        status, removed = post("/api/providers/remove", {"provider": "infron"})
        assert status == 200 and "infron" in {p["id"] for p in removed["available"]}
        assert credentials.lookup_key(("INFRON_API_KEY",)) is None
        assert SECRET not in json.dumps([added, preview, removed])


def test_infron_preserves_existing_custom_endpoint() -> None:
    previous = {"base_url": "https://private.example/v1", "api_style": "openai"}
    credentials.write_private_json(providers.providers_path(), {"custom": {"infron": previous}}, prefix=".providers-")
    credentials.save_key("INFRON_API_KEY", SECRET)
    items = [p for p in credentials_payload()["providers"] if p["id"] == "infron"]
    assert len(items) == 1 and items[0]["kind"] == "custom"
    assert _resolve_route("infron/internal", None)[1] == "https://private.example/v1/chat/completions"
    with pytest.raises(credentials.CredentialError):
        providers.enable_known("infron")
    providers.add_custom(
        slug="infron", label="Existing", replace=True, api_style="openai", base_url="https://llm.onerouter.pro/v1"
    )
    with pytest.raises(credentials.CredentialError, match="no free key check"):
        check_provider_key("infron")
    assert providers.remove_custom("infron").label == "Existing"
    with pytest.raises(credentials.CredentialError):
        providers.add_custom(slug="infron", label="New", **previous)


def test_infron_history_text_only_and_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INFRON_API_KEY", SECRET)
    model = "infron/openai/gpt-4o-mini"
    prior = [{"role": "user", "content": "one"}, {"role": "assistant", "content": "two"}]
    request = TransportRequest(prompt="three", model=model, history=prior, timeout_seconds=7)
    replies = iter(["ok", "tool", "timeout", "denied"])

    def handler(req: httpx.Request) -> httpx.Response:
        assert str(req.url) == "https://llm.onerouter.pro/v1/chat/completions"
        assert req.headers["authorization"] == f"Bearer {SECRET}"
        assert req.extensions["timeout"]["read"] == 7
        assert json.loads(req.content) == {
            "model": "openai/gpt-4o-mini", "messages": [*prior, {"role": "user", "content": "three"}],
        }
        kind = next(replies)
        if kind == "timeout":
            raise httpx.ReadTimeout(SECRET)
        if kind == "denied":
            return httpx.Response(401, text=SECRET)
        message = {"content": "four"} if kind == "ok" else {"tool_calls": [{"id": SECRET}]}
        return httpx.Response(200, json={"choices": [{"message": message}]})

    async def exercise() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            transport = ApiTransport(client=client)
            result = await transport.invoke(request)
            assert result.model == model and result.text == "four"
            for error in (TransportError, TransportTimeoutError, TransportRejectedError):
                with pytest.raises(error) as caught:
                    await transport.invoke(request)
                assert SECRET not in str(caught.value)

    _run(exercise())


def test_known_providers_route_without_being_added() -> None:
    protocol, url, model, env_vars = _resolve_route("xai/grok-4", None)
    assert (protocol, url, model, env_vars) == (
        "openai", "https://api.x.ai/v1/chat/completions", "grok-4", ("XAI_API_KEY", "AI_COUNCIL_API_KEY")
    )
    assert _resolve_route("fireworks/accounts/fireworks/models/x", None)[2] == "accounts/fireworks/models/x"


@pytest.mark.skipif(not POSIX, reason="POSIX file modes")
def test_custom_provider_store_is_private_and_has_no_keys() -> None:
    providers.add_custom(slug="team-gw", label="Team gateway", base_url="https://gw.example.com/v1", api_style="openai")
    credentials.save_key("TEAM_GW_API_KEY", SECRET)
    path = providers.providers_path()
    assert path.parent == credentials.credentials_path().parent
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert SECRET not in path.read_text()
    with pytest.raises(credentials.CredentialError):
        providers.add_custom(slug="team-gw", label="x", base_url="https://gw.example.com", api_style="openai")
    with pytest.raises(credentials.CredentialError):
        providers.add_custom(slug="other", label="x", base_url="https://gw.example.com", api_style="grpc")


def _run(coro):
    return asyncio.run(coro)


@pytest.mark.parametrize(("style", "path", "header"), [("openai", "/v1/chat/completions", "authorization"), ("anthropic", "/v1/messages", "x-api-key")])
def test_cli_configuration_and_transport_use_the_custom_provider(style: str, path: str, header: str) -> None:
    providers.add_custom(slug="team-gw", label="Team gateway", base_url="https://gw.example.com/v1", api_style=style)
    config = resolve_configuration(prompt="Should we cache?", model_overrides=["analyst=team-gw/some-model"])
    assert "team-gw/some-model" in json.dumps(config)

    transport = ApiTransport()
    with pytest.raises(TransportRejectedError) as missing:
        transport.check_credentials(["team-gw/some-model"])
    assert "TEAM_GW_API_KEY" in str(missing.value)

    os.environ["AI_COUNCIL_API_KEY"] = "shared-should-not-be-sent"
    try:
        with pytest.raises(TransportRejectedError):
            transport.check_credentials(["team-gw/some-model"])  # the shared key is never used for custom hosts
    finally:
        del os.environ["AI_COUNCIL_API_KEY"]

    credentials.save_key("TEAM_GW_API_KEY", SECRET)
    transport.check_credentials(["team-gw/some-model"])
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if style == "anthropic":
            return httpx.Response(200, json={"content": [{"type": "text", "text": "ok"}], "usage": {}})
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}], "usage": {}})

    async def call() -> str:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            result = await ApiTransport(client=client).invoke(TransportRequest(prompt="hi", model="team-gw/some-model"))
            return result.text

    assert _run(call()) == "ok"
    request = seen[0]
    assert str(request.url) == f"https://gw.example.com{path}"
    assert SECRET in request.headers[header]
    assert json.loads(request.content)["model"] == "some-model"


def test_local_custom_provider_needs_no_key() -> None:
    providers.add_custom(slug="vllm", label="vLLM", base_url="http://localhost:8000/v1", api_style="openai")
    ApiTransport().check_credentials(["vllm/meta-llama/Llama-3.1-8B-Instruct"])


def _headers(app: CouncilWebApp, **extra: str) -> dict[str, str]:
    return {"X-CSRF-Token": app.csrf_token, "Content-Type": "application/json", **extra}


def test_web_ui_adds_edits_and_removes_providers_without_leaking_keys(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    caplog.set_level(logging.DEBUG)
    app = CouncilWebApp(runs_root=tmp_path / "runs", home=tmp_path / "home")
    texts: list[str] = []
    with CouncilWebServer(app, host="127.0.0.1", port=0) as server:
        post = lambda path, body: _http_json(server.url + path, method="POST", headers=_headers(app), body=body)

        status, before = _http_json(server.url + "/api/credentials")
        assert {p["id"] for p in before["available"]} == set(providers.KNOWN_PROVIDERS)
        assert "xai" not in {p["id"] for p in before["providers"]}

        status, added = post("/api/providers/add", {"kind": "known", "id": "xai", "key": "xai-" + SECRET})
        assert status == 200 and added["added"] == "xai"
        xai = next(p for p in added["providers"] if p["id"] == "xai")
        assert xai["kind"] == "known" and xai["saved"] and xai["testable"]
        assert "xai" not in {p["id"] for p in added["available"]}
        texts.append(json.dumps(added))

        status, err = post("/api/providers/add", {"kind": "custom", "slug": "team-gw", "label": "Team gateway",
                                                  "base_url": "http://gw.example.com/v1", "api_style": "openai", "key": SECRET})
        assert status == 400 and "https" in err["error"]
        status, err = post("/api/providers/add", {"kind": "custom", "slug": "groq", "base_url": "https://x.example", "api_style": "openai"})
        assert status == 400
        status, err = post("/api/providers/add", {"kind": "custom", "slug": "team-gw", "base_url": "https://gw.example.com/v1",
                                                  "api_style": "openai", "key": "bad key " + SECRET})
        assert status == 400 and SECRET not in json.dumps(err)
        assert providers.custom_provider("team-gw") is None  # nothing is stored when the key is invalid
        texts.append(json.dumps(err))

        status, added = post("/api/providers/add", {"kind": "custom", "slug": "team-gw", "label": "Team gateway",
                                                    "base_url": "https://gw.example.com/v1", "api_style": "openai",
                                                    "example_model": "qwen3-coder", "key": SECRET})
        assert status == 200
        gw = next(p for p in added["providers"] if p["id"] == "team-gw")
        assert gw["kind"] == "custom" and gw["saved"] and gw["env_var"] == "TEAM_GW_API_KEY"
        assert gw["custom"]["base_url"] == "https://gw.example.com/v1" and gw["custom"]["example_model"] == "team-gw/qwen3-coder"
        texts.append(json.dumps(added))

        for path in ("/api/providers", "/api/meta", "/api/credentials"):
            status, payload = _http_json(server.url + path)
            texts.append(json.dumps(payload))
        listed = {p["id"]: p for p in json.loads(texts[-3])["providers"]}
        assert listed["team-gw"]["status"] == "set" and listed["team-gw"]["set_by"] == "TEAM_GW_API_KEY"
        assert listed["xai"]["status"] == "set"
        assert "team-gw/qwen3-coder" in json.loads(texts[-2])["model_suggestions"]

        status, preview = post("/api/preview", {"prompt": "x", "models": {"all": "team-gw/qwen3-coder"}, "reasoning": "low", "skip_intake": True})
        assert status == 200, preview
        assert {seat["key"]["status"] for seat in preview["seats"]} == {"set"}
        texts.append(json.dumps(preview))

        status, _ = post("/api/providers/update", {"slug": "team-gw", "base_url": "https://gw2.example.com/v1"})
        assert status == 200
        assert providers.custom_provider("team-gw").base_url == "https://gw2.example.com/v1"
        assert credentials.lookup_key(("TEAM_GW_API_KEY",)) == SECRET  # editing keeps the key
        status, _ = post("/api/providers/update", {"slug": "team-gw", "base_url": "https://u:p@gw.example.com"})
        assert status == 400

        status, removed = post("/api/providers/remove", {"provider": "team-gw"})
        assert status == 200 and "team-gw" not in {p["id"] for p in removed["providers"]}
        assert credentials.lookup_key(("TEAM_GW_API_KEY",)) is None
        status, removed = post("/api/providers/remove", {"provider": "xai"})
        assert status == 200 and "xai" in {p["id"] for p in removed["available"]}
        assert credentials.lookup_key(("XAI_API_KEY",)) is None
        status, _ = post("/api/providers/remove", {"provider": "groq"})
        assert status == 400

    for text in texts:
        assert SECRET not in text
    captured = capsys.readouterr()
    assert SECRET not in captured.out + captured.err + caplog.text
    assert SECRET not in providers.providers_path().read_text()


def test_provider_endpoints_enforce_csrf_and_host(tmp_path: Path) -> None:
    app = CouncilWebApp(runs_root=tmp_path / "runs", home=tmp_path / "home")
    body = {"kind": "custom", "slug": "team-gw", "base_url": "https://gw.example.com/v1", "api_style": "openai", "key": SECRET}
    with CouncilWebServer(app, host="127.0.0.1", port=0) as server:
        for path in ("/api/providers/add", "/api/providers/update", "/api/providers/remove"):
            status, _ = _http_json(server.url + path, method="POST", body=body, headers={"Content-Type": "application/json"})
            assert status == 403
            status, _ = _http_json(server.url + path, method="POST", body=body, headers=_headers(app, Host="evil.example"))
            assert status == 403
    assert providers.custom_providers() == {}
    assert not providers.providers_path().exists()


def test_custom_provider_key_check_uses_its_models_endpoint() -> None:
    providers.add_custom(slug="team-gw", label="Team gateway", base_url="https://gw.example.com/v1/chat/completions", api_style="openai")
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(401, json={"echo": request.headers.get("authorization")})

    factory = lambda: httpx.Client(transport=httpx.MockTransport(handler))
    assert check_provider_key("team-gw", client_factory=factory)["message"] == "No key is set for this provider."
    credentials.save_key("TEAM_GW_API_KEY", SECRET)
    result = check_provider_key("team-gw", client_factory=factory)
    assert result["ok"] is False and SECRET not in json.dumps(result)
    assert str(seen[-1].url) == "https://gw.example.com/v1/models" and seen[-1].method == "GET"


def test_damaged_or_hand_edited_store_is_ignored() -> None:
    path = providers.providers_path()
    credentials.write_private_json(path, {"custom": {"groq": {"base_url": "https://x.example", "api_style": "openai"},
                                                      "ok": {"base_url": "http://evil.example", "api_style": "openai"}}},
                                   prefix=".providers-")
    assert providers.custom_providers() == {}
    path.write_text("{not json")
    assert providers.custom_providers() == {} and providers.enabled_known() == []
