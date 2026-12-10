"""
Tests for multi-user mode: other people connect with their own API keys.
"""

import os
import pathlib
import sys
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
from cryptography.fernet import Fernet
from pydantic import AnyUrl

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
os.environ.setdefault("API_KEY", "test")
os.environ.setdefault("ATHLETE_ID", "i1")

from mcp.server.auth.provider import AuthorizationParams  # noqa: E402
from mcp.shared.auth import OAuthClientInformationFull  # noqa: E402
from starlette.applications import Starlette  # noqa: E402
from starlette.routing import Route  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from intervals_mcp_server import connect_page  # noqa: E402
from intervals_mcp_server.api import client as api_client  # noqa: E402
from intervals_mcp_server.auth import (  # noqa: E402
    MULTI_USER_TOKEN_PREFIX,
    SingleClientOAuthProvider,
)
from intervals_mcp_server.utils import user_credentials  # noqa: E402
from intervals_mcp_server.utils.user_credentials import UserCredentials  # noqa: E402
from intervals_mcp_server.utils.validation import resolve_athlete_id  # noqa: E402

OWNER_ID = "owner-client"
OWNER_SECRET = "owner-secret"
BASE = "https://mcp.example.com"
REDIRECT = "https://claude.ai/api/mcp/auth_callback"


def _provider(multi_user: bool = True) -> SingleClientOAuthProvider:
    key = Fernet.generate_key().decode() if multi_user else None
    return SingleClientOAuthProvider(OWNER_ID, OWNER_SECRET, base_url=BASE, multi_user_key=key)


def _params() -> AuthorizationParams:
    return AuthorizationParams(
        state="st",
        scopes=None,
        code_challenge="abc123",
        redirect_uri=AnyUrl(REDIRECT),
        redirect_uri_provided_explicitly=True,
    )


async def _register(provider: SingleClientOAuthProvider, client_id: str = "friend") -> None:
    await provider.register_client(
        OAuthClientInformationFull(
            client_id=client_id,
            redirect_uris=[AnyUrl(REDIRECT)],
            token_endpoint_auth_method="none",
            grant_types=["authorization_code"],
            response_types=["code"],
        )
    )


def _request_id(url: str) -> str:
    return parse_qs(urlparse(url).query)["request"][0]


class TestProviderMultiUser:
    @pytest.mark.asyncio
    async def test_registration_disabled_without_key(self):
        provider = _provider(multi_user=False)
        assert not provider.multi_user_enabled
        with pytest.raises(NotImplementedError):
            await _register(provider)
        assert await provider.get_client("friend") is None

    @pytest.mark.asyncio
    async def test_registered_client_is_found(self):
        provider = _provider()
        await _register(provider)
        found = await provider.get_client("friend")
        assert found is not None
        assert found.client_id == "friend"
        assert found.validate_scope("") == []

    @pytest.mark.asyncio
    async def test_full_flow_issues_token_with_credentials(self):
        provider = _provider()
        await _register(provider)
        client = await provider.get_client("friend")
        assert client is not None

        connect_url = await provider.authorize(client, _params())
        assert connect_url.startswith(f"{BASE}/connect?request=")
        request_id = _request_id(connect_url)
        assert provider.has_pending(request_id)

        redirect = provider.complete_connect(request_id, UserCredentials("i42", "friend-key"))
        assert redirect is not None and redirect.startswith(REDIRECT)
        code_value = parse_qs(urlparse(redirect).query)["code"][0]
        assert not provider.has_pending(request_id)

        code = await provider.load_authorization_code(client, code_value)
        assert code is not None
        token = await provider.exchange_authorization_code(client, code)
        assert token.access_token.startswith(MULTI_USER_TOKEN_PREFIX)
        assert "friend-key" not in token.access_token

        access = await provider.load_access_token(token.access_token)
        assert access is not None
        assert access.claims[user_credentials.USER_ATHLETE_ID_CLAIM] == "i42"
        assert access.claims[user_credentials.USER_API_KEY_CLAIM] == "friend-key"

    @pytest.mark.asyncio
    async def test_tampered_or_foreign_token_is_rejected(self):
        provider = _provider()
        other = _provider()
        await _register(other)
        client = await other.get_client("friend")
        assert client is not None
        request_id = _request_id(await other.authorize(client, _params()))
        redirect = other.complete_connect(request_id, UserCredentials("i42", "k"))
        assert redirect is not None
        code = await other.load_authorization_code(
            client, parse_qs(urlparse(redirect).query)["code"][0]
        )
        assert code is not None
        token = (await other.exchange_authorization_code(client, code)).access_token

        assert await provider.load_access_token(token) is None
        assert await other.load_access_token(token[:-2] + "xx") is None
        assert await provider.load_access_token(MULTI_USER_TOKEN_PREFIX + "garbage") is None

    @pytest.mark.asyncio
    async def test_multi_user_code_without_credentials_is_refused(self):
        provider = _provider()
        await _register(provider)
        client = await provider.get_client("friend")
        assert client is not None
        code_value = provider._issue_code("friend", _params())  # pylint: disable=protected-access
        code = await provider.load_authorization_code(client, code_value)
        assert code is not None
        with pytest.raises(ValueError):
            await provider.exchange_authorization_code(client, code)

    @pytest.mark.asyncio
    async def test_owner_flow_unchanged(self):
        provider = _provider()
        owner = await provider.get_client(OWNER_ID)
        assert owner is not None
        redirect = await provider.authorize(owner, _params())
        assert redirect.startswith(REDIRECT) and "code=" in redirect
        code = await provider.load_authorization_code(
            owner, parse_qs(urlparse(redirect).query)["code"][0]
        )
        assert code is not None
        token = await provider.exchange_authorization_code(owner, code)
        assert token.access_token == OWNER_SECRET
        access = await provider.load_access_token(OWNER_SECRET)
        assert access is not None and not access.claims

    def test_unknown_connect_request(self):
        provider = _provider()
        assert not provider.has_pending("nope")
        assert provider.complete_connect("nope", UserCredentials("i1", "k")) is None


class TestCredentialResolution:
    def test_user_credentials_override_owner_defaults(self, monkeypatch):
        token = SimpleNamespace(
            claims={
                user_credentials.USER_ATHLETE_ID_CLAIM: "i42",
                user_credentials.USER_API_KEY_CLAIM: "friend-key",
            }
        )
        monkeypatch.setattr(
            "fastmcp.server.dependencies.get_access_token", lambda: token, raising=True
        )
        assert user_credentials.current_user_credentials() == UserCredentials("i42", "friend-key")

        athlete_id, error = resolve_athlete_id("", "i1")
        assert (athlete_id, error) == ("i42", None)

        _, auth, _, error = api_client._prepare_request_config(  # pylint: disable=protected-access
            "/athlete/i42", None, "GET"
        )
        assert error is None
        assert auth._auth_header == api_client.httpx.BasicAuth("API_KEY", "friend-key")._auth_header  # pylint: disable=protected-access

    def test_owner_defaults_without_user(self, monkeypatch):
        monkeypatch.setattr(
            "fastmcp.server.dependencies.get_access_token", lambda: None, raising=True
        )
        assert user_credentials.current_user_credentials() is None
        assert resolve_athlete_id("", "i1") == ("i1", None)


class TestConnectPage:
    def _client(self, provider, monkeypatch, valid: bool) -> TestClient:
        async def fake_verify(athlete_id, api_key):
            return valid

        monkeypatch.setattr(connect_page, "verify_credentials", fake_verify)
        app = Starlette(
            routes=[
                Route(
                    "/connect",
                    connect_page.make_connect_handler(provider),
                    methods=["GET", "POST"],
                )
            ]
        )
        return TestClient(app, follow_redirects=False)

    @pytest.mark.asyncio
    async def test_connect_flow(self, monkeypatch):
        provider = _provider()
        await _register(provider)
        client = await provider.get_client("friend")
        assert client is not None
        request_id = _request_id(await provider.authorize(client, _params()))

        http = self._client(provider, monkeypatch, valid=True)
        page = http.get(f"/connect?request={request_id}")
        assert page.status_code == 200
        assert request_id in page.text

        bad = http.post(
            "/connect", data={"request": request_id, "athlete_id": "x<y", "api_key": "k"}
        )
        assert bad.status_code == 400
        assert "x&lt;y" in bad.text

        ok = http.post(
            "/connect", data={"request": request_id, "athlete_id": "i42", "api_key": "k"}
        )
        assert ok.status_code == 302
        assert ok.headers["location"].startswith(REDIRECT)

    @pytest.mark.asyncio
    async def test_rejected_key_keeps_request_open(self, monkeypatch):
        provider = _provider()
        await _register(provider)
        client = await provider.get_client("friend")
        assert client is not None
        request_id = _request_id(await provider.authorize(client, _params()))

        http = self._client(provider, monkeypatch, valid=False)
        resp = http.post(
            "/connect", data={"request": request_id, "athlete_id": "i42", "api_key": "k"}
        )
        assert resp.status_code == 400
        assert provider.has_pending(request_id)

    def test_expired_request(self, monkeypatch):
        http = self._client(_provider(), monkeypatch, valid=True)
        assert http.get("/connect?request=nope").status_code == 400
