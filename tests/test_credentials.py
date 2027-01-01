"""Saved provider keys: storage, permissions, precedence, and the web UI endpoints that manage them."""

from __future__ import annotations

import json
import logging
import os
import stat
import sys
from pathlib import Path

import httpx
import pytest
from test_web_ui import _http_json, _http_text

from ai_council import credentials, workspace
from ai_council.transports.api import ApiTransport, _api_key
from ai_council.transports.base import TransportRejectedError
from ai_council.web_ui import CouncilWebApp, CouncilWebServer, check_provider_key

SECRET = "gsk_saved_secret_value_4242"
POSIX = os.name == "posix"


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (*credentials.SAVABLE_ENV_VARS, "AI_COUNCIL_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(name, raising=False)


def test_path_follows_ai_council_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(credentials, "get_home", workspace.get_home)
    monkeypatch.setenv("AI_COUNCIL_HOME", str(tmp_path / "home"))
    assert credentials.credentials_path() == tmp_path / "home" / "credentials.json"


@pytest.mark.skipif(not POSIX, reason="POSIX file modes")
def test_save_writes_owner_only_file_atomically(clean_env: None) -> None:
    meta = credentials.save_key("GROQ_API_KEY", f"  {SECRET}\n")
    path = credentials.credentials_path()
    assert meta["env_var"] == "GROQ_API_KEY" and SECRET not in json.dumps(meta)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert [p.name for p in path.parent.iterdir()] == ["credentials.json"]  # no temp files left behind
    assert json.loads(path.read_text())["keys"]["GROQ_API_KEY"]["value"] == SECRET  # stored trimmed
    assert credentials.saved_key_metadata() == {"GROQ_API_KEY": {"saved_at": meta["saved_at"]}}

    credentials.save_key("GROQ_API_KEY", "gsk_replacement")
    assert credentials.lookup_key(("GROQ_API_KEY",)) == "gsk_replacement"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_rejects_bad_keys_and_unknown_variables_without_echoing_them(clean_env: None) -> None:
    for bad in ("", "   ", "has space inside", "x" * 600, "line\nbreak"):
        with pytest.raises(credentials.CredentialError) as caught:
            credentials.save_key("GROQ_API_KEY", bad)
        assert bad.strip() == "" or bad.strip() not in str(caught.value)
    with pytest.raises(credentials.CredentialError):
        credentials.save_key("PATH", SECRET)
    with pytest.raises(credentials.CredentialError):
        credentials.save_key("AI_COUNCIL_API_KEY", SECRET)
    assert not credentials.credentials_path().exists()


@pytest.mark.skipif(not POSIX, reason="symlinks")
def test_refuses_symlinked_store(clean_env: None, tmp_path: Path) -> None:
    target = tmp_path / "elsewhere.json"
    target.write_text("{}")
    path = credentials.credentials_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(target)
    with pytest.raises(credentials.CredentialError):
        credentials.save_key("GROQ_API_KEY", SECRET)
    assert credentials.lookup_key(("GROQ_API_KEY",)) is None
    assert target.read_text() == "{}"


def test_environment_takes_precedence_and_transport_uses_saved_key(
    clean_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_vars = ("GROQ_API_KEY", "AI_COUNCIL_API_KEY")
    url = "https://api.groq.com/openai/v1/chat/completions"
    with pytest.raises(TransportRejectedError):
        _api_key("groq/llama-3.3-70b-versatile", url, env_vars)

    credentials.save_key("GROQ_API_KEY", SECRET)
    assert credentials.key_source(env_vars) == ("GROQ_API_KEY", "saved")
    assert _api_key("groq/llama-3.3-70b-versatile", url, env_vars) == SECRET
    ApiTransport().check_credentials(["groq/llama-3.3-70b-versatile"])

    monkeypatch.setenv("AI_COUNCIL_API_KEY", "shared-env-key")
    assert credentials.key_source(env_vars) == ("AI_COUNCIL_API_KEY", "environment")
    monkeypatch.setenv("GROQ_API_KEY", "env-wins")
    assert _api_key("groq/llama-3.3-70b-versatile", url, env_vars) == "env-wins"

    assert credentials.remove_key("GROQ_API_KEY") is True
    assert credentials.remove_key("GROQ_API_KEY") is False
    assert credentials.saved_key_metadata() == {}


def _headers(app: CouncilWebApp, **extra: str) -> dict[str, str]:
    return {"X-CSRF-Token": app.csrf_token, "Content-Type": "application/json", **extra}


def test_web_ui_saves_replaces_and_removes_keys_without_returning_them(
    clean_env: None, tmp_path: Path, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    caplog.set_level(logging.DEBUG)
    app = CouncilWebApp(runs_root=tmp_path / "runs", home=tmp_path / "home")
    responses: list[str] = []
    with CouncilWebServer(app, host="127.0.0.1", port=0) as server:
        status, before = _http_json(server.url + "/api/credentials")
        assert status == 200
        groq = next(p for p in before["providers"] if p["id"] == "groq")
        assert groq == {**groq, "env_var": "GROQ_API_KEY", "saved": False, "in_environment": None, "savable": True}
        assert next(p for p in before["providers"] if p["id"] == "ollama")["savable"] is False

        status, saved = _http_json(
            server.url + "/api/credentials", method="POST", headers=_headers(app), body={"provider": "groq", "key": SECRET}
        )
        assert status == 200
        groq = next(p for p in saved["providers"] if p["id"] == "groq")
        assert groq["saved"] is True and groq["saved_at"]
        responses.append(json.dumps(saved))

        for path in ("/api/credentials", "/api/providers", "/api/meta", "/api/runs"):
            status, payload = _http_json(server.url + path)
            assert status == 200
            responses.append(json.dumps(payload))
        status, preview = _http_json(
            server.url + "/api/preview", method="POST", headers=_headers(app),
            body={"models": {"all": "groq/llama-3.3-70b-versatile"}, "reasoning": "low", "skip_intake": True},
        )
        assert {seat["key"]["status"] for seat in preview["seats"]} == {"set"}
        responses.append(json.dumps(preview))
        for path in ("/", "/app.js", "/app.css"):
            responses.append(_http_text(server.url + path)[1])
        providers = json.loads(responses[2])["providers"]
        assert next(p for p in providers if p["id"] == "groq")["status"] == "set"

        status, replaced = _http_json(
            server.url + "/api/credentials", method="POST", headers=_headers(app), body={"provider": "groq", "key": "gsk_new_one"}
        )
        assert status == 200 and "gsk_new_one" not in json.dumps(replaced)

        status, err = _http_json(
            server.url + "/api/credentials", method="POST", headers=_headers(app), body={"provider": "groq", "key": "bad key " + SECRET}
        )
        assert status == 400 and SECRET not in json.dumps(err)
        status, err = _http_json(
            server.url + "/api/credentials", method="POST", headers=_headers(app), body={"provider": "ollama", "key": SECRET}
        )
        assert status == 400

        status, removed = _http_json(
            server.url + "/api/credentials/remove", method="POST", headers=_headers(app), body={"provider": "groq"}
        )
        assert status == 200
        assert next(p for p in removed["providers"] if p["id"] == "groq")["saved"] is False

    for text in responses:
        assert SECRET not in text and "4242" not in text
    captured = capsys.readouterr()
    assert SECRET not in captured.out + captured.err + caplog.text
    assert credentials.saved_key_metadata() == {}


def test_key_endpoints_enforce_csrf_and_host(clean_env: None, tmp_path: Path) -> None:
    app = CouncilWebApp(runs_root=tmp_path / "runs", home=tmp_path / "home")
    with CouncilWebServer(app, host="127.0.0.1", port=0) as server:
        for path in ("/api/credentials", "/api/credentials/remove", "/api/credentials/test"):
            status, err = _http_json(server.url + path, method="POST", body={"provider": "groq", "key": SECRET})
            assert status == 403 and "CSRF" in err["error"]
            status, _ = _http_json(
                server.url + path, method="POST", body={"provider": "groq", "key": SECRET},
                headers=_headers(app, Host="attacker.example"),
            )
            assert status == 403
        status, _ = _http_json(server.url + "/api/credentials", headers={"Host": "attacker.example"})
        assert status == 403
    assert not credentials.credentials_path().exists()


def test_check_provider_key_uses_a_free_endpoint_and_hides_the_key(clean_env: None) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        ok = request.headers.get("authorization") == f"Bearer {SECRET}"
        return httpx.Response(200 if ok else 401, json={"echo": request.headers.get("authorization")})

    factory = lambda: httpx.Client(transport=httpx.MockTransport(handler))
    assert check_provider_key("groq", client_factory=factory)["message"] == "No key is set for this provider."
    assert not seen

    credentials.save_key("GROQ_API_KEY", SECRET)
    result = check_provider_key("groq", client_factory=factory)
    assert result == {"provider": "groq", "ok": True, "message": "Key accepted."}
    assert seen[-1].method == "GET" and seen[-1].url.path == "/openai/v1/models"

    credentials.save_key("GROQ_API_KEY", "gsk_wrong")
    result = check_provider_key("groq", client_factory=factory)
    assert result["ok"] is False and "rejected" in result["message"] and "gsk_wrong" not in json.dumps(result)

    with pytest.raises(credentials.CredentialError):
        check_provider_key("ollama", client_factory=factory)


def test_packaged_web_assets_are_served_with_types(tmp_path: Path) -> None:
    app = CouncilWebApp(runs_root=tmp_path / "runs", home=tmp_path / "home")
    with CouncilWebServer(app, host="127.0.0.1", port=0) as server:
        status, page, headers = _http_text(server.url + "/")
        assert status == 200 and app.csrf_token in page and "__CSRF_TOKEN__" not in page
        csp = headers["Content-Security-Policy"]
        assert "style-src 'self';" in csp and "unsafe-inline" not in csp and "frame-ancestors 'none'" in csp
        _, css, headers = _http_text(server.url + "/app.css")
        assert headers["Content-Type"].startswith("text/css") and "@font-face" in css
        from urllib.request import urlopen

        with urlopen(server.url + "/fonts/schibsted-grotesk.woff2", timeout=5) as resp:
            assert resp.headers["Content-Type"] == "font/woff2"
            assert resp.read(4) == b"wOF2"
    assert (Path(sys.modules["ai_council"].__file__).parent / "web" / "fonts" / "OFL.txt").is_file()
