"""The Gemini MCP Assistant integration.

Provides both a `conversation` entity and an `ai_task` entity backed by a
single, shared, deliberately basic agent (see agent.py): Gemini as the LLM,
an MCP server as the tool source. When the MCP server requires a sign-in,
the config flow stored an OAuth token; it is refreshed here as needed.
"""
from __future__ import annotations

from functools import partial
from typing import cast

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.config_entry_oauth2_flow import OAuth2Session

from .agent import GeminiMcpAgent, TokenProvider, cache_mcp_version_lookup
from .const import (
    CONF_AUTH_IMPLEMENTATION,
    CONF_GEMINI_API_KEY,
    CONF_GEMINI_MODEL,
    CONF_MAX_TOOL_ITERATIONS,
    CONF_MCP_URL,
    CONF_THINKING_LEVEL,
    DEFAULT_GEMINI_MODEL,
    DEFAULT_MAX_TOOL_ITERATIONS,
    DEFAULT_THINKING_LEVEL,
    DOMAIN,
)
from .context import async_entity_overview
from .oauth import McpOAuth2Implementation

PLATFORMS = ["conversation", "ai_task"]


async def _async_token_provider(
    hass: HomeAssistant, entry: ConfigEntry
) -> TokenProvider | None:
    """Return a callable giving a valid MCP access token, or None without sign-in.

    Checks the token once now: a refresh the server rejects raises
    OAuth2TokenRequestReauthError (a ConfigEntryAuthFailed, so Home Assistant
    asks the user to sign in again); a server that cannot be reached raises a
    ConfigEntryNotReady subclass, so setup is retried.
    """
    if CONF_AUTH_IMPLEMENTATION not in entry.data:
        return None

    session = OAuth2Session(hass, entry, McpOAuth2Implementation(hass, entry.data))
    await session.async_ensure_token_valid()

    async def token_provider() -> str:
        # Refreshes (under a lock) only when the token is about to expire.
        await session.async_ensure_token_valid()
        return cast(str, session.token["access_token"])

    return token_provider


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Gemini MCP Assistant from a config entry."""
    token_provider = await _async_token_provider(hass, entry)

    # Built in the executor: genai.Client() loads SSL certificates from disk,
    # which would otherwise block the event loop.
    agent = await hass.async_add_executor_job(
        partial(
            GeminiMcpAgent,
            api_key=entry.data[CONF_GEMINI_API_KEY],
            model=entry.data.get(CONF_GEMINI_MODEL, DEFAULT_GEMINI_MODEL),
            mcp_url=entry.data[CONF_MCP_URL],
            token_provider=token_provider,
            on_unauthorized=partial(entry.async_start_reauth, hass),
            context_provider=partial(async_entity_overview, hass),
            max_tool_iterations=entry.data.get(
                CONF_MAX_TOOL_ITERATIONS, DEFAULT_MAX_TOOL_ITERATIONS
            ),
            thinking_level=entry.data.get(CONF_THINKING_LEVEL, DEFAULT_THINKING_LEVEL),
        )
    )
    await hass.async_add_executor_job(cache_mcp_version_lookup)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = agent

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        hass.data[DOMAIN].pop(entry.entry_id)
    return unloaded
