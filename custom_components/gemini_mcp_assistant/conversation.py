"""Conversation platform for the Gemini MCP Assistant integration."""
from __future__ import annotations

import logging

from homeassistant.components import conversation
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import intent
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .agent import GeminiMcpAgent
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up the conversation entity for this config entry."""
    agent: GeminiMcpAgent = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([GeminiConversationEntity(entry, agent)])


class GeminiConversationEntity(conversation.ConversationEntity):
    """Conversation agent whose tool access goes through MCP, not HA's llm_api."""

    _attr_has_entity_name = True
    _attr_name = "Gemini MCP Assistant"
    # CONTROL tells HA this agent can act on the home (it can, via the MCP
    # tools); without it Assist shows "This assistant cannot control your home."
    _attr_supported_features = conversation.ConversationEntityFeature.CONTROL
    # The agent streams its reply into the ChatLog, so Assist can show text
    # and tool calls as they happen and voice can start speaking early.
    _attr_supports_streaming = True

    def __init__(self, entry: ConfigEntry, agent: GeminiMcpAgent) -> None:
        self._entry = entry
        self._agent = agent
        self._attr_unique_id = f"{entry.entry_id}-conversation"

    @property
    def supported_languages(self) -> list[str] | str:
        return "*"

    async def _async_handle_message(
        self,
        user_input: conversation.ConversationInput,
        chat_log: conversation.ChatLog,
    ) -> conversation.ConversationResult:
        # Deliberately NOT calling anything like chat_log.async_update_llm_data()
        # / setting chat_log.llm_api here -- tool access is via the MCP session
        # inside GeminiMcpAgent, not HA's built-in exposed-entity tool wiring.
        try:
            reply_text = await self._agent.async_generate(
                chat_log, agent_id=self.entity_id
            )
        except Exception as err:  # noqa: BLE001 -- surface any failure as a spoken error
            if isinstance(err, HomeAssistantError):
                # Expected, readable failures (e.g. the MCP sign-in expired).
                _LOGGER.warning("Gemini MCP Assistant failed: %s", err)
            else:
                _LOGGER.exception("Gemini MCP Assistant failed")
            response = intent.IntentResponse(language=user_input.language)
            response.async_set_error(
                intent.IntentResponseErrorCode.UNKNOWN,
                f"Gemini MCP Assistant failed: {err}",
            )
            return conversation.ConversationResult(
                response=response, conversation_id=chat_log.conversation_id
            )

        response = intent.IntentResponse(language=user_input.language)
        response.async_set_speech(reply_text)
        return conversation.ConversationResult(
            response=response,
            conversation_id=chat_log.conversation_id,
            continue_conversation=getattr(chat_log, "continue_conversation", False),
        )
