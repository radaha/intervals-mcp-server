"""
OAuth 2.0 authorization server for the Intervals.icu MCP Server.

Implements a minimal single-client OAuth provider that supports the
authorization code + PKCE flow used by Claude.ai and other MCP clients.
No persistent storage is needed: the client_secret is issued as the
access token, so tokens survive server restarts automatically.

Configure via:
  MCP_CLIENT_ID     — OAuth client ID to register in Claude.ai
  MCP_CLIENT_SECRET — OAuth client secret (also used as the access token)
  MCP_SERVER_URL    — Public HTTPS URL of this server (required for OAuth discovery)
  MULTI_USER_TOKEN_KEY — optional Fernet key. When set, other people can add
                      the connector by URL alone (dynamic client registration),
                      sign in with their own Intervals.icu athlete ID and API
                      key on the /connect page, and get an access token that
                      carries those credentials, encrypted with this key.
                      Rotating the key signs everyone except the owner out.

The owner's client (MCP_CLIENT_ID) keeps working exactly as before and uses
the API_KEY / ATHLETE_ID environment variables.
"""

import json
import secrets
import time
from dataclasses import dataclass
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

from pydantic import AnyHttpUrl, AnyUrl

from fastmcp.server.auth import AccessToken, OAuthProvider
from mcp.server.auth.provider import (
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    construct_redirect_uri,
)
from mcp.server.auth.settings import ClientRegistrationOptions
from mcp.shared.auth import InvalidRedirectUriError, OAuthClientInformationFull, OAuthToken

from intervals_mcp_server.utils.user_credentials import (
    USER_API_KEY_CLAIM,
    USER_ATHLETE_ID_CLAIM,
    UserCredentials,
)

# Authorization codes are valid for 5 minutes.
_AUTH_CODE_TTL_SECONDS = 300
# A person has 15 minutes to fill in the /connect form.
_PENDING_TTL_SECONDS = 900
# Prefix that marks a multi-user access token (vs. the owner's client secret).
MULTI_USER_TOKEN_PREFIX = "mu."
# Path of the sign-in page shown to multi-user clients.
CONNECT_PATH = "/connect"


@dataclass
class PendingAuthorization:
    """An authorization request waiting for the person to submit /connect."""

    client_id: str
    params: AuthorizationParams
    expires_at: float


class _FlexibleClient(OAuthClientInformationFull):
    """OAuthClientInformationFull that accepts any redirect URI and scope.

    This is safe for personal deployments because the authorization code
    flow still requires PKCE (code_challenge / code_verifier), so a
    stolen code cannot be exchanged without the original code_verifier.
    """

    def validate_redirect_uri(self, redirect_uri: Any) -> Any:
        if redirect_uri is None:
            raise InvalidRedirectUriError("redirect_uri must be specified")
        return redirect_uri

    def validate_scope(self, requested_scope: Any) -> Any:
        # Accept whatever scope the client requests. This single-client
        # deployment does not enforce scopes (the client_secret is the only
        # credential). The base class would reject any scope — including the
        # empty "scope=" that MCP clients such as Claude.ai send — because the
        # client is registered without scopes, which breaks the auth flow.
        if requested_scope is None:
            return None
        return [s for s in requested_scope.split(" ") if s]


class _RegisteredClient(OAuthClientInformationFull):
    """A dynamically registered (multi-user) client.

    Redirect URIs are checked against the registration as usual; scopes are
    relaxed the same way as for the owner's client.
    """

    def validate_scope(self, requested_scope: Any) -> Any:
        if requested_scope is None:
            return None
        return [s for s in requested_scope.split(" ") if s]


class SingleClientOAuthProvider(OAuthProvider):
    """Minimal OAuth 2.0 authorization server for single-client personal deployments.

    Implements the authorization code + PKCE flow. Auto-approves the
    authorization step (no login screen) and issues the client_secret as
    the access token so no server-side state is needed across restarts.
    """

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        base_url: AnyHttpUrl | str,
        multi_user_key: str | None = None,
    ) -> None:
        # Validate the key before anything else so a bad value fails at startup.
        self._fernet = Fernet(multi_user_key.encode()) if multi_user_key else None
        # This server is both the authorization server and the resource
        # server, so issuer_url/resource_base_url both point at base_url.
        # Dynamic client registration is only offered in multi-user mode.
        super().__init__(
            base_url=base_url,
            issuer_url=base_url,
            resource_base_url=base_url,
            client_registration_options=ClientRegistrationOptions(enabled=self._fernet is not None),
        )
        self._client_id = client_id
        self._client_secret = client_secret
        self._base_url = str(base_url).rstrip("/")
        self._codes: dict[str, AuthorizationCode] = {}
        # Multi-user state. All in memory: registered clients and pending
        # sign-ins are only needed for the few minutes of the connect flow;
        # access tokens themselves are self-contained.
        self._registered: dict[str, OAuthClientInformationFull] = {}
        self._pending: dict[str, PendingAuthorization] = {}
        self._code_credentials: dict[str, UserCredentials] = {}

    @property
    def multi_user_enabled(self) -> bool:
        """True when other people can connect with their own API keys."""
        return self._fernet is not None

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        if client_id != self._client_id:
            if self._fernet is None:
                return None
            registered = self._registered.get(client_id)
            if registered is None:
                return None
            # Keep the registered redirect URIs strict; only relax scopes.
            return _RegisteredClient(**registered.model_dump())
        return _FlexibleClient(
            client_id=self._client_id,
            client_secret=self._client_secret,
            # Placeholder satisfies min_length=1; validate_redirect_uri is overridden
            redirect_uris=[AnyUrl("https://placeholder.invalid")],
            grant_types=["authorization_code"],
            response_types=["code"],
            # Must be set explicitly: mcp >= 1.23 defaults this to None and the
            # token endpoint then rejects every request with "Unsupported auth
            # method: None". Clients send the secret in the token request body.
            token_endpoint_auth_method="client_secret_post",
        )

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        if self._fernet is None or not client_info.client_id:
            raise NotImplementedError("Dynamic client registration is not supported")
        self._registered[client_info.client_id] = client_info

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        if client.client_id and client.client_id != self._client_id:
            # Multi-user client: the person signs in with their own
            # Intervals.icu credentials on the /connect page first.
            self._drop_expired()
            request_id = secrets.token_urlsafe(32)
            self._pending[request_id] = PendingAuthorization(
                client_id=client.client_id,
                params=params,
                expires_at=time.time() + _PENDING_TTL_SECONDS,
            )
            return f"{self._base_url}{CONNECT_PATH}?request={request_id}"
        # Owner's client: auto-approve as before.
        code = self._issue_code(client.client_id or self._client_id, params)
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)

    def _issue_code(self, client_id: str, params: AuthorizationParams) -> str:
        code = secrets.token_urlsafe(32)
        self._codes[code] = AuthorizationCode(
            code=code,
            client_id=client_id,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            code_challenge=params.code_challenge,
            scopes=list(params.scopes or []),
            expires_at=time.time() + _AUTH_CODE_TTL_SECONDS,
        )
        return code

    def _drop_expired(self) -> None:
        now = time.time()
        for key in [k for k, v in self._pending.items() if v.expires_at < now]:
            del self._pending[key]

    def has_pending(self, request_id: str) -> bool:
        """True if request_id is a live /connect request."""
        self._drop_expired()
        return request_id in self._pending

    def complete_connect(self, request_id: str, credentials: UserCredentials) -> str | None:
        """Finish a /connect sign-in and return the client's redirect URL.

        The caller must have verified the credentials against Intervals.icu.
        Returns None if the request is unknown or expired.
        """
        self._drop_expired()
        pending = self._pending.pop(request_id, None)
        if pending is None:
            return None
        code = self._issue_code(pending.client_id, pending.params)
        self._code_credentials[code] = credentials
        return construct_redirect_uri(
            str(pending.params.redirect_uri), code=code, state=pending.params.state
        )

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        code = self._codes.get(authorization_code)
        if code is None:
            return None
        if code.expires_at < time.time():
            del self._codes[authorization_code]
            return None
        return code

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        self._codes.pop(authorization_code.code, None)
        credentials = self._code_credentials.pop(authorization_code.code, None)
        if credentials is not None and self._fernet is not None:
            payload = json.dumps({"a": credentials.athlete_id, "k": credentials.api_key})
            sealed = self._fernet.encrypt(payload.encode()).decode()
            return OAuthToken(access_token=MULTI_USER_TOKEN_PREFIX + sealed, token_type="Bearer")
        if authorization_code.client_id != self._client_id:
            # A multi-user code without credentials cannot be honoured.
            raise ValueError("Authorization code has no credentials")
        return OAuthToken(access_token=self._client_secret, token_type="Bearer")

    async def load_access_token(self, token: str) -> AccessToken | None:
        if secrets.compare_digest(token, self._client_secret):
            return AccessToken(token=token, client_id=self._client_id, scopes=[])
        if self._fernet is not None and token.startswith(MULTI_USER_TOKEN_PREFIX):
            try:
                raw = self._fernet.decrypt(token[len(MULTI_USER_TOKEN_PREFIX) :].encode())
                data = json.loads(raw)
                athlete_id, api_key = str(data["a"]), str(data["k"])
            except (InvalidToken, ValueError, KeyError, TypeError):
                return None
            return AccessToken(
                token=token,
                client_id="multi-user",
                scopes=[],
                claims={USER_ATHLETE_ID_CLAIM: athlete_id, USER_API_KEY_CLAIM: api_key},
            )
        return None

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> None:
        return None

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        raise NotImplementedError("Refresh tokens are not supported")

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        pass
