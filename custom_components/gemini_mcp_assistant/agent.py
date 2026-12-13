"""Shared Gemini + MCP agent used by both the conversation and ai_task platforms.

Design intent: this is deliberately "dumb". It doesn't implement its own
tool-calling loop or maintain its own memory. Instead:

  - Conversation history / task instructions come in via HA's ChatLog
    (already tracked by Home Assistant per conversation_id).
  - Tool access comes from handing an active MCP `ClientSession` straight to
    the google-genai SDK as a `tool`. The SDK lists the MCP server's tools
    and calls them itself (its "automatic function calling" support), which
    is what lets this stay a thin wrapper instead of a hand-rolled agent loop.

That MCP session should point at Home Assistant's own MCP Server integration
(the same endpoint you're already using elsewhere, e.g. via mcp-proxy in
streamable-http mode). HA's own exposed-entity list still governs what's
reachable -- this only changes *how* those tools are fetched/called (over
MCP) instead of HA's built-in llm_api tool wiring.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
import functools
import logging
import time
from typing import Any

from google import genai
from google.genai import _mcp_utils
from google.genai import errors as genai_errors
from google.genai import types as genai_types
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from homeassistant.components import conversation as ha_conversation
from homeassistant.exceptions import HomeAssistantError, OAuth2TokenRequestReauthError

from .const import (
    DEFAULT_CONVERSATION_PROMPT,
    THINKING_LEVEL_DEFAULT,
    THINKING_LEVEL_TO_BUDGET,
    THINKING_LEVELS,
)
from .oauth import is_unauthorized, mcp_http_client

_LOGGER = logging.getLogger(__name__)

type TokenProvider = Callable[[], Awaitable[str]]

SIGN_IN_EXPIRED = (
    "The sign-in to the MCP server has expired or was revoked. Re-authenticate "
    "Gemini MCP Assistant under Settings > Devices & services."
)

# google-genai sets no timeout and makes no retries by default, so one stalled
# Gemini request would hold the reply indefinitely. Bound each request, and
# retry once, shortly, on 408/429/5xx and connection errors.
GEMINI_HTTP_OPTIONS = genai_types.HttpOptions(
    timeout=60_000,  # milliseconds, per request
    retry_options=genai_types.HttpRetryOptions(attempts=2, initial_delay=1.0, max_delay=4.0),
)

# Turns slower than this log where their time went at WARNING, so slow replies
# can be diagnosed from the Home Assistant log; faster ones log at DEBUG.
SLOW_TURN_SECONDS = 8.0


class GeminiMcpAgent:
    """Runs one Gemini turn against a HA ChatLog, with tools supplied via MCP."""

    def __init__(
        self,
        api_key: str,
        model: str,
        mcp_url: str,
        token_provider: TokenProvider | None,
        max_tool_iterations: int,
        thinking_level: str = THINKING_LEVEL_DEFAULT,
        on_unauthorized: Callable[[], Any] | None = None,
        context_provider: Callable[[], str | None] | None = None,
    ) -> None:
        self._client = genai.Client(api_key=api_key, http_options=GEMINI_HTTP_OPTIONS)
        self._model = model
        self._mcp_url = mcp_url
        self._token_provider = token_provider
        self._on_unauthorized = on_unauthorized
        # Returns extra instructions built fresh each turn (the entity overview).
        self._context_provider = context_provider
        self._max_tool_iterations = max_tool_iterations
        self._thinking_level = thinking_level
        self._thinking_config = _thinking_config(model, thinking_level)

    async def async_generate(
        self,
        chat_log: ha_conversation.ChatLog,
        *,
        agent_id: str,
        instructions: str | None = None,
        response_schema: dict[str, Any] | None = None,
    ) -> str:
        """Send the chat log to Gemini with MCP tools attached; return reply text.

        The reply is also added to `chat_log` as assistant content from
        `agent_id`, so the next turn's history includes it. `response_schema`
        is a JSON Schema the reply must follow (sent as JSON output).

        Raises HomeAssistantError with a readable message when the MCP sign-in
        has expired or was revoked; reauth has then already been started.
        """
        try:
            headers = None
            if self._token_provider is not None:
                headers = {"Authorization": f"Bearer {await self._token_provider()}"}
            reply_text = await self._async_generate(
                chat_log, instructions, response_schema, headers
            )
        except OAuth2TokenRequestReauthError as err:
            # The refresh token was refused; OAuth2Session started reauth.
            raise HomeAssistantError(SIGN_IN_EXPIRED) from err
        except Exception as err:
            if is_unauthorized(err):
                # The server refused the access token (revoked session, or a
                # server that now requires signing in).
                if self._on_unauthorized is not None:
                    self._on_unauthorized()
                raise HomeAssistantError(SIGN_IN_EXPIRED) from err
            # Anything failing inside the MCP session's task group arrives
            # wrapped as "unhandled errors in a TaskGroup"; raise what failed.
            if (leaf := _single_leaf(err)) is not err:
                raise leaf from err
            raise

        chat_log.async_add_assistant_content_without_tools(
            ha_conversation.AssistantContent(agent_id=agent_id, content=reply_text)
        )
        return reply_text

    async def _async_generate(
        self,
        chat_log: ha_conversation.ChatLog,
        instructions: str | None,
        response_schema: dict[str, Any] | None,
        headers: dict[str, str] | None,
    ) -> str:
        """Run one turn over a fresh MCP session sending `headers`."""
        contents, system_instruction = _chat_log_to_genai_contents(
            chat_log, instructions or DEFAULT_CONVERSATION_PROMPT
        )
        if self._context_provider is not None and (context := self._context_provider()):
            system_instruction = f"{system_instruction}\n\n{context}"

        # A fresh MCP session per turn keeps this simple and stateless. If
        # per-turn connection overhead becomes a problem, move this session
        # into __init__ / async_setup_entry and keep it open for the entry's
        # lifetime instead -- nothing else here depends on the session being
        # short-lived.
        started = time.monotonic()
        async with (
            mcp_http_client(headers) as http_client,
            streamable_http_client(self._mcp_url, http_client=http_client) as (
                read,
                write,
            ),
        ):
            async with GeminiSafeClientSession(read, write) as session:
                await session.initialize()
                connected = time.monotonic()

                # Pass the config as a dict, not a GenerateContentConfig: the
                # SDK deep-copies config objects, which fails on the live MCP
                # session ("cannot pickle '_asyncio.Future' object"). A dict is
                # turned into a fresh config without copying the session.
                config: dict[str, Any] = {
                    "system_instruction": system_instruction,
                    "tools": [session],  # MCP tools; SDK lists + calls them itself
                    "automatic_function_calling": genai_types.AutomaticFunctionCallingConfig(
                        maximum_remote_calls=self._max_tool_iterations
                    ),
                }
                if response_schema is not None:
                    config["response_mime_type"] = "application/json"
                    config["response_json_schema"] = response_schema

                while True:
                    config["thinking_config"] = self._thinking_config
                    try:
                        response = await self._client.aio.models.generate_content(
                            model=self._model,
                            contents=contents,
                            config=config,
                        )
                        break
                    except genai_errors.ClientError as err:
                        if not self._raise_thinking_level(err):
                            raise

                if response.function_calls:
                    response = await self._answer_without_tools(
                        contents, config, response
                    )

        _log_turn_stats(response, started, connected, session.tool_timings)

        # async_generate adds this to the chat log for the next turn's history.
        return response.text or ""

    async def _answer_without_tools(
        self,
        contents: list[genai_types.Content],
        config: dict[str, Any],
        response: genai_types.GenerateContentResponse,
    ) -> genai_types.GenerateContentResponse:
        """Get a text answer after the tool-call limit cut the model off.

        `maximum_remote_calls` caps requests to Gemini, not tool calls. When the
        model still asks for a tool on the last allowed request, the SDK returns
        that unrun call instead of an answer. Reply to the call with an error and
        make one more request with function calling off, so the model answers
        from the tool results it already has.
        """
        _LOGGER.warning(
            "Hit the limit of %s Gemini requests per turn with tool calls still "
            "pending; asking the model to answer without more tools. Raise "
            "\"Max tool-call round trips per turn\" if this happens often",
            self._max_tool_iterations,
        )
        history = list(response.automatic_function_calling_history or contents)
        history.append(response.candidates[0].content)
        history.append(
            genai_types.Content(
                role="user",
                parts=[
                    genai_types.Part(
                        function_response=genai_types.FunctionResponse(
                            id=call.id,
                            name=call.name,
                            response={
                                "error": "Tool-call limit reached. Answer with "
                                "the information you already have."
                            },
                        )
                    )
                    for call in response.function_calls
                ],
            )
        )
        final_config = {
            **config,
            "automatic_function_calling": genai_types.AutomaticFunctionCallingConfig(
                disable=True
            ),
            "tool_config": genai_types.ToolConfig(
                function_calling_config=genai_types.FunctionCallingConfig(
                    mode=genai_types.FunctionCallingConfigMode.NONE
                )
            ),
        }
        final = await self._client.aio.models.generate_content(
            model=self._model, contents=history, config=final_config
        )
        # Keep the tool rounds on the result, for the debug turn stats.
        final.automatic_function_calling_history = history
        return final

    def _raise_thinking_level(self, err: genai_errors.ClientError) -> bool:
        """Step up to the next thinking level if `err` rejected the current one.

        Which levels a model accepts varies (some Gemini 3 models reject
        "minimal"), so rather than hardcoding that per model, retry with the
        next level up and keep it for later turns. Returns False if `err` is
        some other error or there is no higher level to try.
        """
        if err.code != 400 or "thinking level" not in (err.message or "").lower():
            return False
        if self._thinking_level == THINKING_LEVEL_DEFAULT:
            return False
        index = THINKING_LEVELS.index(self._thinking_level)
        if index + 1 >= len(THINKING_LEVELS):
            return False

        new_level = THINKING_LEVELS[index + 1]
        _LOGGER.warning(
            "Model %s does not support thinking level %r, using %r instead",
            self._model,
            self._thinking_level,
            new_level,
        )
        self._thinking_level = new_level
        self._thinking_config = _thinking_config(self._model, new_level)
        return True


def _log_turn_stats(
    response: genai_types.GenerateContentResponse,
    started: float,
    connected: float,
    tool_timings: list[tuple[str, float, int]],
) -> None:
    """Log where a turn's time went: MCP setup, each tool call, Gemini, tokens.

    At WARNING when the turn was slow (see SLOW_TURN_SECONDS), else DEBUG.
    """
    total = time.monotonic() - started
    level = logging.WARNING if total >= SLOW_TURN_SECONDS else logging.DEBUG
    if not _LOGGER.isEnabledFor(level):
        return
    tools_time = sum(seconds for _, seconds, _ in tool_timings)
    # Each model turn in the AFC history was one Gemini request; plus the final one.
    requests = 1 + sum(
        1 for content in response.automatic_function_calling_history or [] if content.role == "model"
    )
    usage = response.usage_metadata
    _LOGGER.log(
        level,
        "%sTurn took %.1fs: MCP connect %.1fs, tools %.1fs [%s], Gemini %.1fs over "
        "%d requests (last request: %s prompt, %s thinking, %s output tokens)",
        "Slow reply. " if level == logging.WARNING else "",
        total,
        connected - started,
        tools_time,
        ", ".join(f"{name} {seconds:.1f}s/{chars} chars" for name, seconds, chars in tool_timings)
        or "none",
        max(total - (connected - started) - tools_time, 0.0),
        requests,
        usage.prompt_token_count if usage else "?",
        usage.thoughts_token_count if usage else "?",
        usage.candidates_token_count if usage else "?",
    )


class GeminiSafeClientSession(ClientSession):
    """MCP session whose tool schemas google-genai can convert.

    google-genai (2.25) converts MCP tool input schemas with
    `_mcp_utils._filter_to_supported_schema`, which assumes every nested schema
    is an object and crashes on JSON Schema's boolean form, e.g.
    `"additionalProperties": false` (AttributeError: 'bool' object has no
    attribute 'items'). One such tool fails the whole turn, so clean the
    schemas before the SDK lists them.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Initialize; also records each tool call's duration for the turn stats."""
        super().__init__(*args, **kwargs)
        self.tool_timings: list[tuple[str, float, int]] = []

    async def list_tools(self, *args: Any, **kwargs: Any) -> Any:
        """List the server's tools with Gemini-safe input schemas."""
        result = await super().list_tools(*args, **kwargs)
        result.tools = [
            tool.model_copy(update={"input_schema": gemini_safe_schema(tool.input_schema)})
            for tool in result.tools
        ]
        return result

    async def call_tool(self, name: str, *args: Any, **kwargs: Any) -> Any:
        """Call a tool, recording how long it took and how much it returned."""
        started = time.monotonic()
        chars = 0
        try:
            result = await super().call_tool(name, *args, **kwargs)
            chars = sum(len(getattr(item, "text", "") or "") for item in result.content)
            return result
        finally:
            self.tool_timings.append((name, time.monotonic() - started, chars))


# JSON Schema keywords whose value is a schema, a list of schemas, or a map of
# names to schemas -- the places a boolean schema can appear.
_SUBSCHEMA_KEYS = frozenset(
    {
        "items",
        "additionalProperties",
        "additional_properties",
        "not",
        "contains",
        "propertyNames",
        "if",
        "then",
        "else",
        "unevaluatedItems",
        "unevaluatedProperties",
    }
)
_SUBSCHEMA_LIST_KEYS = frozenset(
    {"anyOf", "any_of", "oneOf", "one_of", "allOf", "all_of", "prefixItems"}
)
_SUBSCHEMA_MAP_KEYS = frozenset(
    {"properties", "patternProperties", "$defs", "defs", "definitions"}
)


def gemini_safe_schema(schema: Any) -> dict[str, Any]:
    """Return a copy of `schema` without JSON Schema boolean sub-schemas.

    `true` means "anything" and `false` "nothing". Gemini function
    declarations cannot express "nothing" (e.g. no extra properties), so such
    keys are dropped, which only loosens a constraint the model sees; `true`
    becomes an empty schema, or is dropped where it is the default anyway.
    """
    if not isinstance(schema, dict):
        return {}
    safe: dict[str, Any] = {}
    for key, value in schema.items():
        if key in _SUBSCHEMA_KEYS:
            if isinstance(value, dict):
                safe[key] = gemini_safe_schema(value)
            elif key == "items" and value is True:
                safe[key] = {}
        elif key in _SUBSCHEMA_LIST_KEYS and isinstance(value, list):
            safe[key] = [gemini_safe_schema(item) for item in value if item is not False]
        elif key in _SUBSCHEMA_MAP_KEYS and isinstance(value, dict):
            safe[key] = {
                name: gemini_safe_schema(item)
                for name, item in value.items()
                if item is not False
            }
        else:
            safe[key] = value
    return safe


def _single_leaf(err: BaseException) -> BaseException:
    """Unwrap exception groups holding exactly one exception; else return `err`."""
    while isinstance(err, BaseExceptionGroup) and len(err.exceptions) == 1:
        err = err.exceptions[0]
    return err


def cache_mcp_version_lookup() -> None:
    """Make the SDK's per-request `importlib.metadata.version("mcp")` lookup cached.

    google-genai reads the installed mcp version from disk on every
    generate_content call with an MCP session (to tag its API client header),
    which blocks the event loop. Run this once in the executor at setup: it
    caches the lookup and warms the cache there.
    """
    lookup = getattr(_mcp_utils, "version", None)
    if lookup is None or hasattr(lookup, "cache_info"):
        return
    _mcp_utils.version = functools.cache(lookup)
    _mcp_utils.set_mcp_usage_header({})


def _thinking_config(
    model: str, thinking_level: str
) -> genai_types.ThinkingConfig | None:
    """Build the ThinkingConfig for `thinking_level`, or None for the model default.

    Gemini 3+ takes a named `thinking_level`; 2.x models reject that and only
    take a token `thinking_budget`, so map the level onto a budget there.
    """
    if thinking_level == THINKING_LEVEL_DEFAULT:
        return None
    if model.removeprefix("models/").startswith("gemini-2"):
        return genai_types.ThinkingConfig(
            thinking_budget=THINKING_LEVEL_TO_BUDGET[thinking_level]
        )
    return genai_types.ThinkingConfig(
        thinking_level=genai_types.ThinkingLevel(thinking_level.upper())
    )


def _chat_log_to_genai_contents(
    chat_log: ha_conversation.ChatLog, default_instructions: str
) -> tuple[list[genai_types.Content], str]:
    """Convert a HA ChatLog into Gemini `contents` plus a system instruction.

    NOTE: the concrete content-item types (SystemContent / UserContent /
    AssistantContent / ToolResultContent) and their field names have shifted
    across recent HA core releases as ChatLog/AI Task stabilized through
    2025 -- double-check these against homeassistant/components/conversation/
    chat_log.py for the core version you're targeting.

    Tool calls/results from *this* turn are intentionally not replayed here:
    because the MCP ClientSession is handed to Gemini directly as a tool, the
    SDK's automatic function-calling loop owns tool calls/results for the
    turn currently in flight.
    """
    system_instruction = default_instructions
    contents: list[genai_types.Content] = []

    for item in chat_log.content:
        if isinstance(item, ha_conversation.SystemContent):
            system_instruction = item.content or system_instruction
        elif isinstance(item, ha_conversation.UserContent):
            contents.append(
                genai_types.Content(role="user", parts=[genai_types.Part(text=item.content)])
            )
        elif isinstance(item, ha_conversation.AssistantContent):
            if item.content:
                contents.append(
                    genai_types.Content(
                        role="model", parts=[genai_types.Part(text=item.content)]
                    )
                )

    return contents, system_instruction
