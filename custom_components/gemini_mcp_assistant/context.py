"""A compact, current overview of the entities exposed to Assist.

Added to Gemini's instructions each turn, so the model can act on a command
in its first request (it already knows the entity ID) and answer simple state
questions without a tool call. Without it every command costs an extra Gemini
round trip just to look the entity up over MCP.

Only entities exposed to Assist (Settings > Voice assistants > Expose) are
listed, the same choice that governs Home Assistant's own assistants. What the
model may actually do is still decided by the MCP server.
"""
from __future__ import annotations

from homeassistant.components.homeassistant.exposed_entities import async_should_expose
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

ASSISTANT = "conversation"

OVERVIEW_HEADER = (
    "Entities in this home exposed to you, one per line as "
    "entity_id | name | area | current state (current as of this message). "
    "To act on one of these, call the tool for it straight away with its "
    "entity_id; there is no need to search for it first. Answer questions about "
    "a listed state directly. Use the search and list tools only for things not "
    "listed here or details not shown here."
)


@callback
def async_entity_overview(hass: HomeAssistant) -> str | None:
    """Return the overview text, or None when nothing is exposed to Assist."""
    entities = er.async_get(hass)
    devices = dr.async_get(hass)
    areas = ar.async_get(hass)

    lines: list[str] = []
    for state in sorted(hass.states.async_all(), key=lambda s: s.entity_id):
        if not async_should_expose(hass, ASSISTANT, state.entity_id):
            continue
        entry = entities.async_get(state.entity_id)
        area_id = entry.area_id if entry else None
        if area_id is None and entry is not None and entry.device_id:
            device = devices.async_get(entry.device_id)
            area_id = device.area_id if device else None
        area = areas.async_get_area(area_id) if area_id else None

        name = state.name
        if entry is not None:
            aliases = [alias for alias in entry.aliases if isinstance(alias, str)]
            if aliases:
                name = f"{name} (also: {', '.join(aliases)})"

        value = state.state
        if unit := state.attributes.get("unit_of_measurement"):
            value = f"{value} {unit}"
        lines.append(" | ".join((state.entity_id, name, area.name if area else "", value)))

    if not lines:
        return None
    return "\n".join([OVERVIEW_HEADER, *lines])
