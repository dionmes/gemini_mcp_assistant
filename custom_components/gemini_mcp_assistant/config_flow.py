"""Config flow for the Gemini MCP Assistant integration.

Setup asks for the Gemini settings and the MCP server URL. If the MCP server
requires a sign-in, the flow discovers its authorization server, registers
this integration as a client there, and sends the user to sign in (OAuth
authorization code + PKCE) before the entry is created. Reauth repeats the
sign-in with the same client when the session expires.
"""
from __future__ import annotations

from collections.abc import Mapping
from functools import partial
import logging
from typing import Any

from google import genai
import voluptuous as vol

from homeassistant.config_entries import SOURCE_REAUTH, ConfigFlowResult
from homeassistant.helpers.config_entry_oauth2_flow import (
    AbstractOAuth2FlowHandler,
    async_get_redirect_uri,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from . import brave, oauth
from .const import (
    CONF_AUTH_IMPLEMENTATION,
    CONF_AUTHORIZE_URL,
    CONF_BRAVE_API_KEY,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_EXTRA_MCP_URLS,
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
    FALLBACK_GEMINI_MODELS,
    MAX_STEPS_MAX,
    MAX_STEPS_MIN,
    THINKING_LEVELS,
)

_LOGGER = logging.getLogger(__name__)

TITLE = "Gemini MCP Assistant"

MODELS_TIMEOUT_MS = 10_000

# Models that answer generateContent but can't hold a tool-using conversation.
_UNSUITABLE_MODEL_MARKERS = (
    "tts",
    "image",
    "vision",
    "embedding",
    "live",
    "audio",
    "robotics",
    "computer-use",
)

BRAVE_FIELDS = {
    # Optional: enables the built-in Brave Search web and news search tools.
    vol.Optional(CONF_BRAVE_API_KEY, default=""): TextSelector(
        TextSelectorConfig(type=TextSelectorType.PASSWORD)
    ),
}

EXTRA_SERVER_FIELDS = {
    # Optional MCP servers used without a sign-in, e.g. Brave Search.
    vol.Optional(CONF_EXTRA_MCP_URLS, default=[]): TextSelector(
        TextSelectorConfig(type=TextSelectorType.URL, multiple=True)
    ),
}

TUNING_FIELDS = {
    # The agent's step limit (Gemini requests per turn).
    vol.Optional(CONF_MAX_TOOL_ITERATIONS, default=DEFAULT_MAX_TOOL_ITERATIONS): vol.All(
        NumberSelector(
            NumberSelectorConfig(
                min=MAX_STEPS_MIN, max=MAX_STEPS_MAX, step=1, mode=NumberSelectorMode.BOX
            )
        ),
        vol.Coerce(int),
    ),
    vol.Optional(CONF_THINKING_LEVEL, default=DEFAULT_THINKING_LEVEL): vol.In(
        THINKING_LEVELS
    ),
}


def _gemini_fields(models: list[SelectOptionDict]) -> dict:
    """API key and a model dropdown that also takes a typed model name."""
    return {
        vol.Required(CONF_GEMINI_API_KEY): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD)
        ),
        vol.Optional(CONF_GEMINI_MODEL, default=DEFAULT_GEMINI_MODEL): SelectSelector(
            SelectSelectorConfig(
                options=models,
                mode=SelectSelectorMode.DROPDOWN,
                custom_value=True,
                sort=False,
            )
        ),
    }


def _user_schema(models: list[SelectOptionDict]) -> vol.Schema:
    return vol.Schema(
        {
            **_gemini_fields(models),
            vol.Required(CONF_MCP_URL): TextSelector(
                TextSelectorConfig(type=TextSelectorType.URL)
            ),
            **BRAVE_FIELDS,
            **EXTRA_SERVER_FIELDS,
            **TUNING_FIELDS,
        }
    )


def _reconfigure_schema(models: list[SelectOptionDict]) -> vol.Schema:
    # Changing the MCP server means a new sign-in, so reconfigure leaves it
    # alone; the extra servers need none, so they can change here.
    return vol.Schema(
        {**_gemini_fields(models), **BRAVE_FIELDS, **EXTRA_SERVER_FIELDS, **TUNING_FIELDS}
    )


def _clean_extra_urls(urls: Any, main_url: str | None) -> list[str]:
    """The extra MCP server URLs without blanks, repeats or the main server."""
    if isinstance(urls, str):
        urls = [urls]
    cleaned: list[str] = []
    for url in urls or []:
        url = str(url).strip()
        if url and url != main_url and url not in cleaned:
            cleaned.append(url)
    return cleaned


async def _async_check_brave_key(data: dict[str, Any]) -> dict[str, str]:
    """Clean the Brave Search API key and try it; return form errors if it fails."""
    api_key = str(data.get(CONF_BRAVE_API_KEY) or "").strip()
    data[CONF_BRAVE_API_KEY] = api_key
    if not api_key:
        return {}
    try:
        await brave.async_validate_api_key(api_key)
    except brave.InvalidApiKey:
        return {CONF_BRAVE_API_KEY: "brave_invalid_key"}
    except brave.BraveSearchError as err:
        _LOGGER.info("Could not check the Brave Search API key: %s", err)
        return {CONF_BRAVE_API_KEY: "brave_cannot_connect"}
    return {}


async def _async_check_extra_servers(urls: list[str]) -> dict[str, str]:
    """Connect to each extra MCP server; return form errors for any that fail."""
    for url in urls:
        try:
            await oauth.async_validate(url, None)
        except oauth.InvalidAuth:
            _LOGGER.info("Extra MCP server %s asks for a sign-in", url)
            return {CONF_EXTRA_MCP_URLS: "extra_server_auth"}
        except oauth.CannotConnect:
            return {CONF_EXTRA_MCP_URLS: "extra_server_cannot_connect"}
    return {}


async def async_list_models(hass: HomeAssistant, api_key: str) -> list[SelectOptionDict]:
    """Ask Gemini which chat models this API key can use, newest first."""
    # genai.Client() loads SSL certificates from disk; keep that off the loop.
    client = await hass.async_add_executor_job(partial(genai.Client, api_key=api_key))
    try:
        pager = await client.aio.models.list(
            config={"http_options": {"timeout": MODELS_TIMEOUT_MS}, "query_base": True}
        )
        api_models = [model async for model in pager]
    finally:
        if (aclose := getattr(client.aio, "aclose", None)) is not None:
            await aclose()

    models: dict[str, SelectOptionDict] = {}
    for api_model in api_models:
        name = (api_model.name or "").removeprefix("models/")
        if (
            not name.startswith("gemini-")
            or any(marker in name for marker in _UNSUITABLE_MODEL_MARKERS)
            or "generateContent" not in (api_model.supported_actions or [])
        ):
            continue
        label = name
        if api_model.display_name and api_model.display_name != name:
            label = f"{api_model.display_name} ({name})"
        models[name] = SelectOptionDict(value=name, label=label)
    return [models[name] for name in sorted(models, reverse=True)]


def _with_current(
    models: list[SelectOptionDict], current: str | None
) -> list[SelectOptionDict]:
    """Make sure the model in use is in the list, even if Gemini no longer lists it."""
    if current and all(option["value"] != current for option in models):
        return [SelectOptionDict(value=current, label=current), *models]
    return models


FALLBACK_MODEL_OPTIONS = [
    SelectOptionDict(value=name, label=name) for name in FALLBACK_GEMINI_MODELS
]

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
    # 1.2: max_tool_iterations is the agent's step limit, 2-50 (see __init__.py).
    MINOR_VERSION = 2

    def __init__(self) -> None:
        """Initialize the flow."""
        super().__init__()
        self._data: dict[str, Any] = {}
        self._models: dict[str, list[SelectOptionDict]] = {}

    async def _async_model_options(
        self, api_key: str | None, current: str | None
    ) -> list[SelectOptionDict]:
        """The live model list for this API key, or the fallback list."""
        models = FALLBACK_MODEL_OPTIONS
        if api_key:
            if api_key not in self._models:
                try:
                    self._models[api_key] = await async_list_models(self.hass, api_key)
                except Exception as err:  # noqa: BLE001 - any failure: use the fallback
                    _LOGGER.debug("Could not list Gemini models: %s", err)
                    self._models[api_key] = []
            models = self._models[api_key] or FALLBACK_MODEL_OPTIONS
        return _with_current(models, current)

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
            self._data[CONF_EXTRA_MCP_URLS] = _clean_extra_urls(
                user_input.get(CONF_EXTRA_MCP_URLS), user_input[CONF_MCP_URL]
            )
            errors = await _async_check_brave_key(self._data)
            errors.update(await _async_check_extra_servers(self._data[CONF_EXTRA_MCP_URLS]))
        if user_input is not None and not errors:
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

        # Before the first submit there is no API key yet, so the dropdown
        # shows the fallback list; after an error it lists the key's models.
        user_input = user_input or {}
        models = await self._async_model_options(
            user_input.get(CONF_GEMINI_API_KEY), user_input.get(CONF_GEMINI_MODEL)
        )
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                _user_schema(models), user_input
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

        errors: dict[str, str] = {}

        if user_input is not None:
            user_input = dict(user_input)
            user_input[CONF_EXTRA_MCP_URLS] = _clean_extra_urls(
                user_input.get(CONF_EXTRA_MCP_URLS), entry.data[CONF_MCP_URL]
            )
            errors = await _async_check_brave_key(user_input)
            errors.update(await _async_check_extra_servers(user_input[CONF_EXTRA_MCP_URLS]))
            if not errors:
                return self.async_update_reload_and_abort(entry, data_updates=user_input)

        values = user_input if user_input is not None else entry.data
        models = await self._async_model_options(
            values.get(CONF_GEMINI_API_KEY),
            values.get(CONF_GEMINI_MODEL, DEFAULT_GEMINI_MODEL),
        )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                _reconfigure_schema(models), values
            ),
            errors=errors,
            description_placeholders={"mcp_url": entry.data[CONF_MCP_URL]},
        )
