"""AI Task platform for the Gemini MCP Assistant integration."""
from __future__ import annotations

from json import JSONDecodeError
import logging
from typing import Any

from homeassistant.components import conversation
from homeassistant.components.ai_task import (
    AITaskEntity,
    AITaskEntityFeature,
    GenDataTask,
    GenDataTaskResult,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import llm
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util.json import json_loads

from .agent import GeminiMcpAgent
from .const import DOMAIN

try:  # Home Assistant 2026.9+ validates with probatio.
    from probatio import to_openapi as _schema_to_openapi
except ImportError:  # Older releases use voluptuous.
    from voluptuous_openapi import convert as _schema_to_openapi

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up the AI Task entity for this config entry."""
    agent: GeminiMcpAgent = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([GeminiAITaskEntity(entry, agent)])


def structure_to_json_schema(structure: Any) -> dict[str, Any]:
    """Convert an AI Task `structure` (a validation schema) to a JSON Schema.

    Uses the same converter and selector serializer Home Assistant uses for
    LLM tool parameters, so selectors in the structure become plain types.
    """
    return _schema_to_openapi(structure, custom_serializer=llm.selector_serializer)


class GeminiAITaskEntity(AITaskEntity):
    """Handles ai_task.generate_data, tool access via MCP (same agent as conversation)."""

    _attr_has_entity_name = True
    _attr_name = "Gemini MCP Assistant"
    _attr_supported_features = AITaskEntityFeature.GENERATE_DATA

    def __init__(self, entry: ConfigEntry, agent: GeminiMcpAgent) -> None:
        self._entry = entry
        self._agent = agent
        self._attr_unique_id = f"{entry.entry_id}-ai_task"

    async def _async_generate_data(
        self, task: GenDataTask, chat_log: conversation.ChatLog
    ) -> GenDataTaskResult:
        """Run the task; with a `structure`, return the parsed JSON object."""
        schema = (
            structure_to_json_schema(task.structure) if task.structure else None
        )

        result_text = await self._agent.async_generate(
            chat_log,
            agent_id=self.entity_id,
            instructions=task.instructions,
            response_schema=schema,
        )

        if schema is None:
            return GenDataTaskResult(
                conversation_id=chat_log.conversation_id, data=result_text
            )

        try:
            data = json_loads(result_text)
        except JSONDecodeError as err:
            _LOGGER.error(
                "Gemini returned invalid JSON for a structured task: %s. Response: %s",
                err,
                result_text,
            )
            raise HomeAssistantError(
                "Gemini did not return valid JSON for the requested structure"
            ) from err

        return GenDataTaskResult(conversation_id=chat_log.conversation_id, data=data)
