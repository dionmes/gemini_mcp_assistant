"""OAuth sign-in to the MCP server, following the MCP authorization spec.

When the MCP server answers 401, this module finds out how to sign in to it:

  1. Protected resource metadata (RFC 9728), located through the server's
     `WWW-Authenticate` header, names the authorization server and the
     resource identifier to bind tokens to.
  2. Authorization server metadata (RFC 8414 / OpenID Connect discovery) gives
     the authorize, token and registration endpoints.
  3. Dynamic client registration (RFC 7591) registers this integration as a
     public client, so nobody has to create a client ID by hand.

The sign-in itself is Home Assistant's own OAuth2 config-flow machinery with
PKCE (`McpOAuth2Implementation`), which also refreshes the tokens afterwards.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import logging
import re
from typing import Any

import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from yarl import URL

from homeassistant.exceptions import (
    HomeAssistantError,
    OAuth2TokenRequestReauthError,
    OAuth2TokenRequestTransientError,
)
from homeassistant.helpers.config_entry_oauth2_flow import (
    LocalOAuth2ImplementationWithPkce,
)
from homeassistant.util.ssl import get_default_context

from .const import (
    CONF_AUTHORIZE_URL,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_REDIRECT_URI,
    CONF_RESOURCE,
    CONF_SCOPE,
    CONF_TOKEN_AUTH_METHOD,
    CONF_TOKEN_URL,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

CLIENT_NAME = "Gemini MCP Assistant (Home Assistant)"

# Same defaults the mcp SDK's own HTTP client uses: 30s for connect/write/pool,
# 300s read because the server may hold the response stream open.
_MCP_TIMEOUT = 30.0
_MCP_SSE_READ_TIMEOUT = 300.0

# Token endpoint statuses that really mean the sign-in is gone (RFC 6749 §5.2:
# invalid_grant and the like are 400, invalid_client may be 401). Any other
# 4xx says nothing about the refresh token.
_REAUTH_STATUSES = frozenset({400, 401})

_RESOURCE_METADATA_RE = re.compile(r'resource_metadata="([^"]+)"')
_SCOPE_RE = re.compile(r'scope="([^"]+)"')

_PROBE_REQUEST = {
    "jsonrpc": "2.0",
    "id": 0,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "gemini_mcp_assistant", "version": "0"},
    },
}
_PROBE_HEADERS = {"Accept": "application/json, text/event-stream"}


class CannotConnect(HomeAssistantError):
    """The MCP server or its authorization server could not be reached."""


class InvalidAuth(HomeAssistantError):
    """The MCP server rejected the credentials (HTTP 401)."""


class DiscoveryFailed(HomeAssistantError):
    """The server needs a sign-in but does not say where or how."""


class RegistrationUnsupported(HomeAssistantError):
    """The authorization server offers no dynamic client registration."""


class RegistrationFailed(HomeAssistantError):
    """The authorization server refused to register this integration."""


@dataclass
class AuthChallenge:
    """What the MCP server's 401 `WWW-Authenticate` header says (RFC 9728 §5.1)."""

    resource_metadata_url: str | None = None
    scope: str | None = None


@dataclass
class AuthServer:
    """How to sign in to the MCP server."""

    authorize_url: str
    token_url: str
    registration_url: str | None
    resource: str
    scope: str | None


async def _raise_on_post_error(response: httpx2.Response) -> None:
    """Raise for error responses to POSTs, so a 401 surfaces as HTTPStatusError.

    Only POSTs: a 405 on the optional GET event stream is normal.
    """
    if response.request.method == "POST":
        response.raise_for_status()


def mcp_http_client(headers: dict[str, str] | None = None) -> httpx2.AsyncClient:
    """Build an HTTP client for the MCP and authorization servers.

    Uses Home Assistant's preloaded SSL context: letting httpx2 load the CA
    bundle from disk for every client would block the event loop. The caller
    must close it (use it as an async context manager).
    """
    return httpx2.AsyncClient(
        headers=headers or {},
        timeout=httpx2.Timeout(_MCP_TIMEOUT, read=_MCP_SSE_READ_TIMEOUT),
        verify=get_default_context(),
        follow_redirects=True,
        event_hooks={"response": [_raise_on_post_error]},
    )


def is_unauthorized(err: BaseException) -> bool:
    """Return whether `err`, or anything it wraps, is an HTTP 401 response."""
    seen: set[int] = set()
    pending: list[BaseException] = [err]
    while pending:
        exc = pending.pop()
        if id(exc) in seen:
            continue
        seen.add(id(exc))
        if (
            isinstance(exc, httpx2.HTTPStatusError)
            and exc.response.status_code == 401
        ):
            return True
        if isinstance(exc, BaseExceptionGroup):
            pending.extend(exc.exceptions)
        for linked in (exc.__cause__, exc.__context__):
            if linked is not None:
                pending.append(linked)
    return False


async def async_auth_challenge(url: str) -> AuthChallenge | None:
    """Probe the MCP server without credentials.

    Returns None when it lets us in without signing in, or the challenge from
    its 401 response when it needs a sign-in.
    """
    try:
        async with mcp_http_client() as client:
            # The event hook raises for error statuses; a 401 is the answer
            # we are looking for, not a failure.
            response = await client.post(
                url, json=_PROBE_REQUEST, headers=_PROBE_HEADERS
            )
            # It let us in: close the session the probe opened.
            if session_id := response.headers.get("mcp-session-id"):
                try:
                    await client.delete(url, headers={"mcp-session-id": session_id})
                except httpx2.HTTPError:
                    pass
    except httpx2.HTTPStatusError as err:
        if err.response.status_code != 401:
            _LOGGER.info("MCP server %s answered %s", url, err.response.status_code)
            raise CannotConnect from err
        header = err.response.headers.get("www-authenticate", "")
        metadata = _RESOURCE_METADATA_RE.search(header)
        scope = _SCOPE_RE.search(header)
        return AuthChallenge(
            resource_metadata_url=(
                str(URL(url).join(URL(metadata.group(1)))) if metadata else None
            ),
            scope=scope.group(1) if scope else None,
        )
    except (httpx2.HTTPError, ValueError) as err:
        _LOGGER.info("Cannot reach MCP server %s: %s", url, err)
        raise CannotConnect from err
    return None


async def async_discover(url: str, challenge: AuthChallenge) -> AuthServer:
    """Find the authorization server for the MCP server at `url`."""
    mcp_url = URL(url)
    resource_candidates = [
        candidate
        for candidate in (
            challenge.resource_metadata_url,
            str(mcp_url.with_path(f"/.well-known/oauth-protected-resource{mcp_url.path}")),
            str(mcp_url.with_path("/.well-known/oauth-protected-resource")),
        )
        if candidate
    ]

    async with mcp_http_client() as client:
        # RFC 9728 §3.3: the metadata must be about this very resource. The
        # host-wide document can describe a different one (on Home Assistant
        # it describes HA itself), so a mismatch is skipped, not trusted.
        resource_meta = await _async_first_json(
            client,
            dict.fromkeys(resource_candidates),
            lambda data: bool(data.get("authorization_servers"))
            and _same_resource(data.get("resource"), url),
        )
        if resource_meta is not None:
            issuer = resource_meta["authorization_servers"][0]
            resource = resource_meta["resource"]
            resource_scopes = resource_meta.get("scopes_supported")
        else:
            # Servers predating RFC 9728 support (MCP 2025-03-26) act as their
            # own authorization server at their origin.
            issuer = str(mcp_url.origin())
            resource = url
            resource_scopes = None

        server_meta = await _async_first_json(
            client,
            _authorization_server_metadata_urls(URL(issuer)),
            lambda data: bool(
                data.get("authorization_endpoint") and data.get("token_endpoint")
            ),
        )
    if server_meta is None:
        raise DiscoveryFailed(f"No authorization server metadata found for {issuer}")

    # MCP spec scope selection: the 401 challenge first, then the scopes the
    # resource metadata lists, else leave it to the authorization server.
    scope = challenge.scope or (" ".join(resource_scopes) if resource_scopes else None)
    return AuthServer(
        authorize_url=str(URL(issuer).join(URL(server_meta["authorization_endpoint"]))),
        token_url=str(URL(issuer).join(URL(server_meta["token_endpoint"]))),
        registration_url=(
            str(URL(issuer).join(URL(registration)))
            if (registration := server_meta.get("registration_endpoint"))
            else None
        ),
        resource=resource,
        scope=scope,
    )


async def async_register_client(
    server: AuthServer, redirect_uri: str
) -> dict[str, str]:
    """Register this integration with the authorization server (RFC 7591).

    Registers as a public client (no secret; PKCE protects the code exchange).
    Returns the entry data describing the registered client.
    """
    if server.registration_url is None:
        raise RegistrationUnsupported
    request: dict[str, Any] = {
        "client_name": CLIENT_NAME,
        "redirect_uris": [redirect_uri],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }
    if server.scope:
        request["scope"] = server.scope
    try:
        async with mcp_http_client() as client:
            response = await client.post(server.registration_url, json=request)
            registered = response.json()
    except httpx2.HTTPStatusError as err:
        _LOGGER.error(
            "Client registration at %s refused (%s): %s",
            server.registration_url,
            err.response.status_code,
            err.response.text[:500],
        )
        raise RegistrationFailed from err
    except (httpx2.HTTPError, ValueError) as err:
        _LOGGER.error("Client registration at %s failed: %s", server.registration_url, err)
        raise CannotConnect from err
    if not isinstance(registered, dict) or not registered.get("client_id"):
        _LOGGER.error("Client registration returned no client_id: %s", registered)
        raise RegistrationFailed

    client_data = {
        CONF_CLIENT_ID: registered["client_id"],
        CONF_TOKEN_AUTH_METHOD: registered.get("token_endpoint_auth_method", "none"),
        CONF_REDIRECT_URI: redirect_uri,
    }
    if registered.get("client_secret"):
        client_data[CONF_CLIENT_SECRET] = registered["client_secret"]
    return client_data


async def async_validate(url: str, access_token: str | None) -> str:
    """Open a real MCP session and list its tools; return the server's name."""
    headers = {"Authorization": f"Bearer {access_token}"} if access_token else None
    try:
        async with (
            mcp_http_client(headers) as http_client,
            streamable_http_client(url, http_client=http_client) as (read, write),
            ClientSession(read, write) as session,
        ):
            result = await session.initialize()
            await session.list_tools()
            return result.server_info.name
    except Exception as err:  # noqa: BLE001 -- anything failing here means "cannot use it"
        if is_unauthorized(err):
            raise InvalidAuth from err
        _LOGGER.info("MCP session with %s failed: %r", url, err)
        raise CannotConnect from err


class McpOAuth2Implementation(LocalOAuth2ImplementationWithPkce):
    """Authorization code + PKCE sign-in for one registered client.

    Built from config entry (or flow) data, so the same client keeps
    refreshing tokens after Home Assistant restarts.
    """

    def __init__(self, hass, data: Mapping[str, Any]) -> None:
        """Initialize from the entry data written by the config flow."""
        super().__init__(
            hass,
            # The implementation's "domain" is the key stored as the entry's
            # auth_implementation; one per registered client.
            f"{DOMAIN}_{data[CONF_CLIENT_ID]}",
            client_id=data[CONF_CLIENT_ID],
            authorize_url=data[CONF_AUTHORIZE_URL],
            token_url=data[CONF_TOKEN_URL],
            client_secret=data.get(CONF_CLIENT_SECRET, ""),
        )
        if data.get(CONF_TOKEN_AUTH_METHOD) == "client_secret_basic" and self.client_secret:
            self.token_auth_method = "client_secret_basic"
        self._redirect_uri: str = data[CONF_REDIRECT_URI]
        self._scope: str | None = data.get(CONF_SCOPE)
        self._resource: str | None = data.get(CONF_RESOURCE)

    @property
    def name(self) -> str:
        """Name of the implementation."""
        return "MCP server sign-in"

    @property
    def service_domain(self) -> str:
        """Report token errors under this integration's domain."""
        return DOMAIN

    @property
    def redirect_uri(self) -> str:
        """Use exactly the redirect URI the client was registered with."""
        return self._redirect_uri

    @property
    def extra_authorize_data(self) -> dict:
        """Add the scope and the RFC 8707 resource the token is for."""
        data: dict[str, str] = {}
        if self._scope:
            data["scope"] = self._scope
        if self._resource:
            data["resource"] = self._resource
        data.update(super().extra_authorize_data)
        return data

    async def _async_refresh_token(self, token: dict) -> dict:
        """Refresh the token; only ask for a new sign-in when it was refused.

        Home Assistant's helper treats every 4xx from the token endpoint as a
        refused refresh token and starts reauth. When the authorization server
        runs inside Home Assistant itself (for example an OIDC provider
        integration), its token endpoint answers 404 until that integration
        has loaded, which happens after this one during startup. That
        answered 404, not an expired sign-in, is why every restart asked for
        a new sign-in. Anything but 400/401 is now a temporary failure, so
        setup is retried and the stored refresh token is used once the
        endpoint is up.
        """
        try:
            return await super()._async_refresh_token(token)
        except OAuth2TokenRequestReauthError as err:
            if err.status in _REAUTH_STATUSES:
                raise
            _LOGGER.info(
                "Token endpoint %s answered %s to a refresh; retrying later",
                self.token_url,
                err.status,
            )
            raise OAuth2TokenRequestTransientError(
                request_info=err.request_info,
                history=err.history,
                status=err.status,
                message=err.message,
                headers=err.headers,
                domain=self.service_domain,
            ) from err


def _same_resource(resource: Any, url: str) -> bool:
    return isinstance(resource, str) and resource.rstrip("/") == url.rstrip("/")


def _authorization_server_metadata_urls(issuer: URL) -> list[str]:
    """RFC 8414 §3.1 and OpenID Connect discovery locations for `issuer`."""
    path = issuer.path.rstrip("/")
    if path:
        paths = [
            f"/.well-known/oauth-authorization-server{path}",
            f"/.well-known/openid-configuration{path}",
            f"{path}/.well-known/openid-configuration",
        ]
    else:
        paths = [
            "/.well-known/oauth-authorization-server",
            "/.well-known/openid-configuration",
        ]
    return [str(issuer.with_path(p)) for p in paths]


async def _async_first_json(client: httpx2.AsyncClient, urls, accept) -> dict | None:
    """GET each URL in order; return the first JSON object `accept` approves."""
    for url in urls:
        try:
            response = await client.get(url)
            if response.status_code != 200:
                continue
            data = response.json()
        except (httpx2.HTTPError, ValueError) as err:
            _LOGGER.debug("Metadata at %s unavailable: %s", url, err)
            continue
        if isinstance(data, dict) and accept(data):
            return data
        _LOGGER.debug("Ignoring metadata at %s: %s", url, data)
    return None
