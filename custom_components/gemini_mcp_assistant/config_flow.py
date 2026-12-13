"""Config flow for the Gemini MCP Assistant integration.

Setup asks for the Gemini settings and the MCP server URL. If the MCP server
requires a sign-in, the flow discovers its authorization server, registers
this integration as a client there, and sends the user to sign in (OAuth
authorization code + PKCE) before the entry is created. Reauth repeats the
sign-in with the same client when the session expires.
"""
from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import SOURCE_REAUTH, ConfigFlowResult
from homeassistant.helpers.config_entry_oauth2_flow import (
    AbstractOAuth2FlowHandler,
    async_get_redirect_uri,
)
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from . import oauth
from .const import (
    CONF_AUTH_IMPLEMENTATION,
    CONF_AUTHORIZE_URL,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_GEMINI_API_KEY,
    CONF_GEMINI_MODEL,
    CONF_MAX_TOOL_ITERATIONS,
    CONF_MCP_URL,
    CONF_REDIRECT_URI,
    CONF_RESOURCE,
    CONF_SCOPE,
    CONF_THINKING_LEVEL,
    CONF_TOKEN,
    CONF_TOKEN_AUTH_METHOD,
    CONF_TOKEN_URL,
    DEFAULT_GEMINI_MODEL,
    DEFAULT_MAX_TOOL_ITERATIONS,
    DEFAULT_THINKING_LEVEL,
    DOMAIN,
    THINKING_LEVELS,
)

_LOGGER = logging.getLogger(__name__)

TITLE = "Gemini MCP Assistant"

GEMINI_FIELDS = {
    vol.Required(CONF_GEMINI_API_KEY): TextSelector(
        TextSelectorConfig(type=TextSelectorType.PASSWORD)
    ),
    vol.Optional(CONF_GEMINI_MODEL, default=DEFAULT_GEMINI_MODEL): str,
}
TUNING_FIELDS = {
    vol.Optional(CONF_MAX_TOOL_ITERATIONS, default=DEFAULT_MAX_TOOL_ITERATIONS): int,
    vol.Optional(CONF_THINKING_LEVEL, default=DEFAULT_THINKING_LEVEL): vol.In(
        THINKING_LEVELS
    ),
}
STEP_USER_SCHEMA = vol.Schema(
    {
        **GEMINI_FIELDS,
        vol.Required(CONF_MCP_URL): TextSelector(
            TextSelectorConfig(type=TextSelectorType.URL)
        ),
        **TUNING_FIELDS,
    }
)
# Changing the MCP server means a new sign-in, so reconfigure leaves it alone.
STEP_RECONFIGURE_SCHEMA = vol.Schema({**GEMINI_FIELDS, **TUNING_FIELDS})

# Entry data describing the sign-in; dropped when the server needs none.
SIGN_IN_KEYS = (
    CONF_AUTH_IMPLEMENTATION,
    CONF_TOKEN,
    CONF_AUTHORIZE_URL,
    CONF_TOKEN_URL,
    CONF_RESOURCE,
    CONF_SCOPE,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_TOKEN_AUTH_METHOD,
    CONF_REDIRECT_URI,
)

# Errors shown on the form (or as abort reasons outside it), by exception.
SIGN_IN_ERRORS: dict[type[Exception], str] = {
    oauth.CannotConnect: "cannot_connect",
    oauth.DiscoveryFailed: "discovery_failed",
    oauth.RegistrationUnsupported: "registration_unsupported",
    oauth.RegistrationFailed: "registration_failed",
}


class GeminiMcpAssistantConfigFlow(AbstractOAuth2FlowHandler, domain=DOMAIN):
    """Handle a config flow for Gemini MCP Assistant."""

    DOMAIN = DOMAIN
    VERSION = 1

    def __init__(self) -> None:
        """Initialize the flow."""
        super().__init__()
        self._data: dict[str, Any] = {}

    @property
    def logger(self) -> logging.Logger:
        """Return the logger the OAuth2 helpers use."""
        return _LOGGER

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the Gemini settings and the MCP server, then sign in if needed."""
        errors: dict[str, str] = {}

        if user_input is not None:
            self._data = dict(user_input)
            try:
                challenge = await oauth.async_auth_challenge(user_input[CONF_MCP_URL])
                if challenge is not None:
                    return await self._async_sign_in(challenge)
                # The server lets us in without signing in.
                await oauth.async_validate(user_input[CONF_MCP_URL], None)
            except tuple(SIGN_IN_ERRORS) as err:
                errors["base"] = SIGN_IN_ERRORS[type(err)]
            except oauth.InvalidAuth:
                errors["base"] = "invalid_auth"
            except RuntimeError:
                # No redirect address: neither the My Home Assistant
                # integration nor a browser request to derive one from.
                return self.async_abort(reason="no_url_available")
            except Exception:
                _LOGGER.exception("Unexpected error setting up the MCP connection")
                errors["base"] = "unknown"
            else:
                return self.async_create_entry(title=TITLE, data=self._data)

        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                STEP_USER_SCHEMA, user_input or {}
            ),
            errors=errors,
        )

    async def _async_sign_in(
        self, challenge: oauth.AuthChallenge
    ) -> ConfigFlowResult:
        """Discover the authorization server, register a client, start signing in."""
        server = await oauth.async_discover(self._data[CONF_MCP_URL], challenge)
        client = await oauth.async_register_client(
            server, async_get_redirect_uri(self.hass)
        )
        for key in SIGN_IN_KEYS:
            self._data.pop(key, None)
        self._data.update(
            {
                CONF_AUTHORIZE_URL: server.authorize_url,
                CONF_TOKEN_URL: server.token_url,
                CONF_RESOURCE: server.resource,
                **client,
            }
        )
        if server.scope:
            self._data[CONF_SCOPE] = server.scope
        _LOGGER.debug(
            "Signing in at %s for resource %s (scope %s) as client %s",
            server.authorize_url,
            server.resource,
            server.scope,
            client[CONF_CLIENT_ID],
        )
        return await self._async_start_auth()

    async def _async_start_auth(self) -> ConfigFlowResult:
        """Send the user to the authorization server (the OAuth2 external step)."""
        self.flow_impl = oauth.McpOAuth2Implementation(self.hass, self._data)
        return await self.async_step_auth()

    async def async_oauth_create_entry(self, data: dict) -> ConfigFlowResult:
        """Check the new token against the MCP server, then save it."""
        self._data.update(data)
        try:
            await oauth.async_validate(
                self._data[CONF_MCP_URL], data[CONF_TOKEN]["access_token"]
            )
        except oauth.InvalidAuth:
            return self.async_abort(reason="invalid_auth")
        except oauth.CannotConnect:
            return self.async_abort(reason="cannot_connect")
        except Exception:
            _LOGGER.exception("Unexpected error checking the MCP sign-in")
            return self.async_abort(reason="unknown")

        if self.source == SOURCE_REAUTH:
            return self.async_update_reload_and_abort(
                self._get_reauth_entry(), data=self._data
            )
        return self.async_create_entry(title=TITLE, data=self._data)

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """The MCP sign-in expired or was revoked."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm, then sign in to the MCP server again."""
        if user_input is None:
            return self.async_show_form(step_id="reauth_confirm")

        self._data = dict(self._get_reauth_entry().data)
        url = self._data[CONF_MCP_URL]
        try:
            redirect_uri = async_get_redirect_uri(self.hass)
            if (
                CONF_CLIENT_ID in self._data
                and self._data.get(CONF_REDIRECT_URI) == redirect_uri
            ):
                # Same client as before: just sign in again.
                return await self._async_start_auth()
            # Never signed in (the server used to allow anonymous access), or
            # Home Assistant's redirect address changed since the client was
            # registered: discover and register again.
            challenge = await oauth.async_auth_challenge(url)
            if challenge is None:
                # It no longer asks for a sign-in at all.
                for key in SIGN_IN_KEYS:
                    self._data.pop(key, None)
                await oauth.async_validate(url, None)
                return self.async_update_reload_and_abort(
                    self._get_reauth_entry(), data=self._data
                )
            return await self._async_sign_in(challenge)
        except tuple(SIGN_IN_ERRORS) as err:
            return self.async_abort(reason=SIGN_IN_ERRORS[type(err)])
        except oauth.InvalidAuth:
            return self.async_abort(reason="invalid_auth")
        except RuntimeError:
            return self.async_abort(reason="no_url_available")
        except Exception:
            _LOGGER.exception("Unexpected error re-authenticating")
            return self.async_abort(reason="unknown")

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Edit the Gemini settings; the entry is reloaded to apply them."""
        entry = self._get_reconfigure_entry()

        if user_input is not None:
            return self.async_update_reload_and_abort(entry, data_updates=user_input)

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                STEP_RECONFIGURE_SCHEMA, entry.data
            ),
            description_placeholders={"mcp_url": entry.data[CONF_MCP_URL]},
        )
