"""Shared Gemini + MCP agent used by both the conversation and ai_task platforms.

The agent runs its own tool loop, one "step" per Gemini request:

  1. Send the conversation so far to Gemini, with the MCP server's tools
     declared as functions, and stream the reply.
  2. Stream text into Home Assistant's ChatLog as it arrives (so Assist can
     show it and voice can start speaking early), and record each tool call.
  3. If the model asked for tools, call them on the MCP session (in parallel),
     record each result in the ChatLog, send the results back, and repeat.
  4. Stop when the model answers without asking for a tool, or when the step
     limit is reached: the last allowed step runs with tools switched off, so
     the model has to answer from what it already has.

Conversation history and task instructions come from the ChatLog that Home
Assistant keeps per conversation_id. Tools come from an MCP session, normally
Home Assistant's own MCP Server integration, so HA's exposed-entity settings
still decide what is reachable. Optional extra MCP servers (for example Brave
Search for web search) add their tools to the same list; each tool call goes
to the server that offered the tool. An extra server that cannot be reached
is left out of that turn rather than failing it. With a Brave Search API key,
built-in web and news search functions (brave.py) are offered as well; they
call the Brave Search API directly, with no MCP server in between. Tool calls are recorded in the ChatLog as
"external" calls: this agent runs them over MCP, not HA's llm_api.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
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
from homeassistant.helpers import llm

from .const import (
    DEFAULT_CONVERSATION_PROMPT,
    DEFAULT_MAX_TOOL_ITERATIONS,
    MAX_STEPS_MAX,
    MAX_STEPS_MIN,
    THINKING_LEVEL_DEFAULT,
    THINKING_LEVEL_TO_BUDGET,
    THINKING_LEVELS,
)
from . import brave
from .oauth import is_unauthorized, mcp_http_client

_LOGGER = logging.getLogger(__name__)

type TokenProvider = Callable[[], Awaitable[str]]
type StreamDelta = (
    ha_conversation.AssistantContentDeltaDict | ha_conversation.ToolResultContentDeltaDict
)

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

# One MCP tool call may take at most this long; after that the model gets an
# error result for it and the turn goes on.
TOOL_TIMEOUT_SECONDS = 60.0

# An extra MCP server gets this long to connect and list its tools; after
# that the turn goes on without it. One that failed is not tried again for
# EXTRA_SERVER_RETRY_SECONDS, so a server that is down does not slow every reply.
EXTRA_SERVER_TIMEOUT_SECONDS = 5.0
EXTRA_SERVER_RETRY_SECONDS = 120.0

# MCP content with these MIME types is passed to Gemini as image data.
MEDIA_MIME_PREFIXES = ("image/",)

# Turns slower than this log where their time went at WARNING, so slow replies
# can be diagnosed from the Home Assistant log; faster ones log at DEBUG.
SLOW_TURN_SECONDS = 8.0

# Sent with the tool results before the last allowed step.
LAST_STEP_NOTE = (
    "This is the last step for this request: tools are no longer available. "
    "Answer now with the information you already have."
)

# Spoken when the step limit ends a turn without any answer text.
STEP_LIMIT_REPLY = (
    "Sorry, I couldn't finish that within {steps} steps. Please try again, "
    "or ask for less at once."
)

_NO_FUNCTION_CALLING = genai_types.ToolConfig(
    function_calling_config=genai_types.FunctionCallingConfig(
        mode=genai_types.FunctionCallingConfigMode.NONE
    )
)


def clamp_max_steps(value: Any) -> int:
    """Return `value` as a step limit within MAX_STEPS_MIN..MAX_STEPS_MAX."""
    try:
        steps = int(value)
    except (TypeError, ValueError):
        steps = DEFAULT_MAX_TOOL_ITERATIONS
    return max(MAX_STEPS_MIN, min(MAX_STEPS_MAX, steps))


@dataclass
class _StepStats:
    """Timing and size of one step (one Gemini request plus its tool calls)."""

    number: int
    gemini_seconds: float = 0.0
    first_text_seconds: float | None = None
    tools_seconds: float = 0.0
    tool_calls: list[str] = field(default_factory=list)
    usage: genai_types.GenerateContentResponseUsageMetadata | None = None


@dataclass
class _TurnStats:
    """Where one turn's time went, for the per-step and per-turn log lines."""

    max_steps: int
    started: float = field(default_factory=time.monotonic)
    connected: float | None = None
    steps: list[_StepStats] = field(default_factory=list)
    hit_limit: bool = False


class GeminiMcpAgent:
    """Runs one Gemini turn against a HA ChatLog, with tools supplied via MCP."""

    def __init__(
        self,
        api_key: str,
        model: str,
        mcp_url: str,
        token_provider: TokenProvider | None,
        max_steps: int,
        thinking_level: str = THINKING_LEVEL_DEFAULT,
        on_unauthorized: Callable[[], Any] | None = None,
        context_provider: Callable[[], str | None] | None = None,
        extra_mcp_urls: Sequence[str] = (),
        brave_api_key: str | None = None,
    ) -> None:
        self._client = genai.Client(api_key=api_key, http_options=GEMINI_HTTP_OPTIONS)
        self._model = model
        self._mcp_url = mcp_url
        # Extra MCP servers used without a sign-in, e.g. Brave Search.
        self._extra_mcp_urls = list(extra_mcp_urls)
        # Enables the built-in Brave Search tools.
        self._brave_api_key = brave_api_key or None
        # URL -> time.monotonic() before which a failed extra server is skipped.
        self._extra_down_until: dict[str, float] = {}
        self._token_provider = token_provider
        self._on_unauthorized = on_unauthorized
        # Returns extra instructions built fresh each turn (the entity overview).
        self._context_provider = context_provider
        self._max_steps = clamp_max_steps(max_steps)
        self._thinking_level = thinking_level
        self._thinking_config = _thinking_config(model, thinking_level)
        # Images in function responses need Gemini 3+; 2.x gets them as
        # separate image parts next to the function responses.
        self._multimodal_function_responses = not _is_gemini_2(model)

    async def async_generate(
        self,
        chat_log: ha_conversation.ChatLog,
        *,
        agent_id: str,
        instructions: str | None = None,
        response_schema: dict[str, Any] | None = None,
    ) -> str:
        """Run one turn, streaming it into `chat_log`; return the final reply text.

        Text, tool calls and tool results are added to `chat_log` as they
        happen, as content from `agent_id`, so Assist can show (and speak) the
        reply while the turn is still running, and the next turn's history
        includes it. `response_schema` is a JSON Schema the final reply must
        follow (sent as JSON output).

        Raises HomeAssistantError with a readable message when the MCP sign-in
        has expired or was revoked; reauth has then already been started.
        """
        try:
            headers = None
            if self._token_provider is not None:
                headers = {"Authorization": f"Bearer {await self._token_provider()}"}
            await self._async_generate(
                chat_log, agent_id, instructions, response_schema, headers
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

        last = chat_log.content[-1]
        if isinstance(last, ha_conversation.AssistantContent):
            return last.content or ""
        return ""

    async def _async_generate(
        self,
        chat_log: ha_conversation.ChatLog,
        agent_id: str,
        instructions: str | None,
        response_schema: dict[str, Any] | None,
        headers: dict[str, str] | None,
    ) -> None:
        """Run one turn over a fresh MCP session sending `headers`."""
        contents, system_instruction = _chat_log_to_genai_contents(
            chat_log, instructions or DEFAULT_CONVERSATION_PROMPT
        )
        if self._context_provider is not None and (context := self._context_provider()):
            system_instruction = f"{system_instruction}\n\n{context}"

        # Fresh MCP sessions per turn keep this simple and stateless. If
        # per-turn connection overhead becomes a problem, move the sessions
        # into __init__ / async_setup_entry and keep them open for the entry's
        # lifetime instead -- nothing else here depends on the sessions being
        # short-lived.
        stats = _TurnStats(max_steps=self._max_steps)
        async with AsyncExitStack() as stack:
            http_client = await stack.enter_async_context(mcp_http_client(headers))
            read, write = await stack.enter_async_context(
                streamable_http_client(self._mcp_url, http_client=http_client)
            )
            session = await stack.enter_async_context(GeminiSafeClientSession(read, write))
            await session.initialize()
            routes = _ToolRoutes(
                session, reserved=brave.TOOL_NAMES if self._brave_api_key else frozenset()
            )
            tools = routes.add(session, list((await session.list_tools()).tools), self._mcp_url)
            for url in self._extra_mcp_urls:
                if time.monotonic() < self._extra_down_until.get(url, 0.0):
                    continue
                if (extra := await _async_open_extra_server(stack, url)) is None:
                    self._extra_down_until[url] = (
                        time.monotonic() + EXTRA_SERVER_RETRY_SECONDS
                    )
                    continue
                self._extra_down_until.pop(url, None)
                extra_session, extra_tools = extra
                tools.extend(routes.add(extra_session, extra_tools, url))
            stats.connected = time.monotonic()

            config = genai_types.GenerateContentConfig(
                system_instruction=system_instruction,
                tools=_function_tools(
                    tools, brave.TOOL_DECLARATIONS if self._brave_api_key else []
                ),
                # This agent runs the tool loop itself.
                automatic_function_calling=genai_types.AutomaticFunctionCallingConfig(
                    disable=True
                ),
            )
            if response_schema is not None:
                config.response_mime_type = "application/json"
                config.response_json_schema = response_schema

            async for _content in chat_log.async_add_delta_content_stream(
                agent_id, self._run_steps(routes, contents, config, stats)
            ):
                pass

        _log_turn_stats(stats, routes.tool_timings())

    async def _run_steps(
        self,
        routes: _ToolRoutes,
        contents: list[genai_types.Content],
        config: genai_types.GenerateContentConfig,
        stats: _TurnStats,
    ) -> AsyncGenerator[StreamDelta]:
        """The agent loop, as a stream of ChatLog deltas.

        Each step starts a new assistant message and streams Gemini's reply
        into it: text as it arrives, and each tool call as soon as it is known
        (marked external, so the ChatLog records it without running it). The
        tool results are then streamed as tool_result messages.
        """
        for number in range(1, self._max_steps + 1):
            step = _StepStats(number=number)
            stats.steps.append(step)
            last_step = number == self._max_steps
            step_config = config
            if last_step and config.tools:
                # Out of steps: the model has to answer now.
                stats.hit_limit = True
                step_config = config.model_copy(update={"tool_config": _NO_FUNCTION_CALLING})
                _LOGGER.warning(
                    "Reached the limit of %d steps with tool calls still being "
                    "made; asking the model to answer without more tools. Raise "
                    "the step limit if this happens often",
                    self._max_steps,
                )

            yield {"role": "assistant"}
            parts: list[genai_types.Part] = []
            calls: list[tuple[genai_types.FunctionCall, llm.ToolInput]] = []
            text = ""
            finish_reason: Any = None
            request_started = time.monotonic()
            async for chunk in self._async_stream(contents, step_config):
                if chunk.usage_metadata is not None:
                    step.usage = chunk.usage_metadata
                if chunk.prompt_feedback is not None and chunk.prompt_feedback.block_reason:
                    raise HomeAssistantError(
                        "Gemini blocked the request: "
                        f"{chunk.prompt_feedback.block_reason_message or chunk.prompt_feedback.block_reason}"
                    )
                if not chunk.candidates:
                    continue
                candidate = chunk.candidates[0]
                finish_reason = candidate.finish_reason or finish_reason
                if candidate.content is None or not candidate.content.parts:
                    continue
                for part in candidate.content.parts:
                    # Keep every part as sent, thought signatures included:
                    # Gemini 3 needs them back with the function calls.
                    parts.append(part)
                    if part.text and not part.thought:
                        if step.first_text_seconds is None:
                            step.first_text_seconds = time.monotonic() - request_started
                        text += part.text
                        yield {"content": part.text}
                    if part.function_call is not None:
                        call = part.function_call
                        tool_input = _tool_input(call)
                        calls.append((call, tool_input))
                        step.tool_calls.append(tool_input.tool_name)
                        yield {"tool_calls": [tool_input]}
            step.gemini_seconds = time.monotonic() - request_started

            if parts:
                contents.append(genai_types.Content(role="model", parts=parts))

            if not calls or last_step:
                if not text.strip():
                    if stats.hit_limit:
                        yield {"content": STEP_LIMIT_REPLY.format(steps=self._max_steps)}
                    elif finish_reason not in (None, genai_types.FinishReason.STOP):
                        raise HomeAssistantError(
                            f"Gemini stopped without an answer (reason: {finish_reason})"
                        )
                _log_step(stats, step)
                return

            tools_started = time.monotonic()
            results = await asyncio.gather(
                *(self._async_call_tool(routes, tool_input) for _, tool_input in calls)
            )
            step.tools_seconds = time.monotonic() - tools_started

            response_parts: list[genai_types.Part] = []
            media_parts: list[genai_types.Part] = []
            for (call, tool_input), result in zip(calls, results, strict=True):
                yield _tool_result_delta(tool_input, result.response)
                function_response = genai_types.FunctionResponse(
                    id=call.id, name=call.name, response=result.response
                )
                if result.media:
                    if self._multimodal_function_responses:
                        # Gemini 3+: images go inside the function response.
                        function_response.parts = [
                            genai_types.FunctionResponsePart(
                                inline_data=genai_types.FunctionResponseBlob(
                                    mime_type=mime_type, data=data
                                )
                            )
                            for mime_type, data in result.media
                        ]
                    else:
                        # Older models: send them as image parts of the same message.
                        media_parts.extend(
                            genai_types.Part(
                                inline_data=genai_types.Blob(mime_type=mime_type, data=data)
                            )
                            for mime_type, data in result.media
                        )
                response_parts.append(genai_types.Part(function_response=function_response))
            response_parts.extend(media_parts)
            if number + 1 == self._max_steps:
                response_parts.append(genai_types.Part(text=LAST_STEP_NOTE))
            contents.append(genai_types.Content(role="user", parts=response_parts))
            _log_step(stats, step)

    async def _async_stream(
        self,
        contents: list[genai_types.Content],
        config: genai_types.GenerateContentConfig,
    ) -> AsyncIterator[genai_types.GenerateContentResponse]:
        """Stream one Gemini request, stepping up the thinking level if rejected.

        The request is only sent when the stream is first read, so a rejected
        thinking level shows up on the first chunk, before anything was yielded.
        """
        while True:
            stream = await self._client.aio.models.generate_content_stream(
                model=self._model,
                contents=contents,
                config=config.model_copy(update={"thinking_config": self._thinking_config}),
            )
            try:
                first = await anext(stream)
            except StopAsyncIteration:
                return
            except genai_errors.ClientError as err:
                if self._raise_thinking_level(err):
                    continue
                raise
            yield first
            async for chunk in stream:
                yield chunk
            return

    async def _async_call_tool(
        self, routes: _ToolRoutes, tool_input: llm.ToolInput
    ) -> _ToolOutcome:
        """Call one MCP tool, on the server that offered it, and return its result.

        Failures become an error result the model can read, except a refused
        sign-in on the main MCP server, which ends the turn (and starts reauth).
        """
        if self._brave_api_key and tool_input.tool_name in brave.TOOL_NAMES:
            started = time.monotonic()
            response = await brave.async_call_tool(
                self._brave_api_key, tool_input.tool_name, tool_input.tool_args
            )
            routes.builtin_timings.append(
                (tool_input.tool_name, time.monotonic() - started, len(str(response)))
            )
            return _ToolOutcome(response)
        session = routes.session_for(tool_input.tool_name)
        if session is None:
            return _ToolOutcome({"error": f"Unknown tool: {tool_input.tool_name}"})
        try:
            result = await session.call_tool(
                tool_input.tool_name,
                tool_input.tool_args,
                read_timeout_seconds=TOOL_TIMEOUT_SECONDS,
            )
        except Exception as err:
            if session is routes.main and is_unauthorized(err):
                raise
            err = _single_leaf(err)
            _LOGGER.warning("Tool %s failed: %r", tool_input.tool_name, err)
            return _ToolOutcome({"error": f"{type(err).__name__}: {err}"})
        return _convert_tool_result(result)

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


class _ToolRoutes:
    """Which MCP session offers each tool, for one turn.

    Built-in tools (`reserved`, e.g. Brave Search) come first, then the main
    server's tools; a tool name a later server repeats is left out (with a
    warning), since Gemini needs unique function names.
    """

    def __init__(
        self, main: GeminiSafeClientSession, reserved: frozenset[str] = frozenset()
    ) -> None:
        self.main = main
        self._reserved = reserved
        self._sessions: list[GeminiSafeClientSession] = []
        self._by_name: dict[str, GeminiSafeClientSession] = {}
        # (name, seconds, chars) of each built-in tool call, for the turn stats.
        self.builtin_timings: list[tuple[str, float, int]] = []

    def add(
        self, session: GeminiSafeClientSession, tools: list[Any], url: str | None = None
    ) -> list[Any]:
        """Route `tools` to `session`; return the ones that were added."""
        self._sessions.append(session)
        added = []
        for tool in tools:
            if tool.name in self._by_name or tool.name in self._reserved:
                _LOGGER.warning(
                    "MCP server %s offers tool %s, which a built-in tool or another "
                    "server already offers; leaving this one out",
                    url,
                    tool.name,
                )
                continue
            self._by_name[tool.name] = session
            added.append(tool)
        return added

    def session_for(self, tool_name: str) -> GeminiSafeClientSession | None:
        return self._by_name.get(tool_name)

    def tool_timings(self) -> list[tuple[str, float, int]]:
        return [
            *(timing for session in self._sessions for timing in session.tool_timings),
            *self.builtin_timings,
        ]


async def _async_open_extra_server(
    stack: AsyncExitStack, url: str
) -> tuple[GeminiSafeClientSession, list[Any]] | None:
    """Connect to an extra MCP server (no sign-in) and list its tools.

    On success the connection is added to `stack`, to close with the turn. On
    failure the server is logged and skipped: None.
    """
    try:
        async with AsyncExitStack() as server_stack:
            http_client = await server_stack.enter_async_context(mcp_http_client())
            read, write = await server_stack.enter_async_context(
                streamable_http_client(url, http_client=http_client)
            )
            session = await server_stack.enter_async_context(
                GeminiSafeClientSession(
                    read, write, read_timeout_seconds=EXTRA_SERVER_TIMEOUT_SECONDS
                )
            )
            await session.initialize()
            tools = list((await session.list_tools()).tools)
            # Connected: keep it open until the turn ends.
            stack.push_async_exit(server_stack.pop_all())
            return session, tools
    except Exception as err:  # noqa: BLE001 -- a broken extra server must not fail the turn
        _LOGGER.warning(
            "Extra MCP server %s is not available, continuing without its tools "
            "(trying again in %.0f s): %r",
            url,
            EXTRA_SERVER_RETRY_SECONDS,
            _single_leaf(err),
        )
        return None


def _tool_input(call: genai_types.FunctionCall) -> llm.ToolInput:
    """The ChatLog record of a Gemini function call, run by us (external)."""
    tool_input = llm.ToolInput(
        tool_name=call.name or "", tool_args=dict(call.args or {}), external=True
    )
    if call.id:
        tool_input.id = call.id
    return tool_input


def _function_tools(
    mcp_tools: list[Any], builtin: list[dict[str, Any]] | None = None
) -> list[genai_types.Tool] | None:
    """Declare the MCP tools and any built-in functions as one function-calling tool."""
    declarations = [
        *(genai_types.FunctionDeclaration(**declaration) for declaration in builtin or []),
        *(
            declaration
            for tool in _mcp_utils.mcp_to_gemini_tools(mcp_tools)
            for declaration in tool.function_declarations or []
        ),
    ]
    if not declarations:
        return None
    return [genai_types.Tool(function_declarations=declarations)]


@dataclass
class _ToolOutcome:
    """One tool call's result: the JSON object for Gemini, plus any images."""

    response: dict[str, Any]
    # (mime type, raw bytes) of each image the tool returned.
    media: list[tuple[str, bytes]] = field(default_factory=list)


def _is_gemini_2(model: str) -> bool:
    return model.removeprefix("models/").startswith("gemini-2")


def _media_item(item: Any) -> tuple[str, bytes] | None:
    """(mime type, bytes) of an MCP image content item or image blob resource."""
    source = item
    if getattr(item, "type", None) == "resource":
        source = getattr(item, "resource", None)
        data = getattr(source, "blob", None)
    elif getattr(item, "type", None) == "image":
        data = getattr(item, "data", None)
    else:
        return None
    mime_type = getattr(source, "mime_type", None) or ""
    if not data or not mime_type.startswith(MEDIA_MIME_PREFIXES):
        return None
    try:
        return mime_type, base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        _LOGGER.warning("Tool returned %s content that is not valid base64", mime_type)
        return None


def _convert_tool_result(result: Any) -> _ToolOutcome:
    """Turn an MCP CallToolResult into Gemini's JSON object and image data.

    Images (MCP image content, or image blobs in embedded resources) are
    passed to Gemini as image data; the text names each one in its place.
    Other non-text content is noted as omitted.
    """
    texts: list[str] = []
    media: list[tuple[str, bytes]] = []
    for item in getattr(result, "content", None) or []:
        text = getattr(item, "text", None)
        if text is not None:
            texts.append(text)
        elif (image := _media_item(item)) is not None:
            media.append(image)
            texts.append(f"[{image[0]} image {len(media)}, {max(1, len(image[1]) // 1024)} KB, attached]")
        else:
            texts.append(f"[{getattr(item, 'type', 'non-text')} content omitted]")
    text = "\n".join(texts)
    if getattr(result, "is_error", False):
        return _ToolOutcome({"error": text or "The tool call failed"}, media)
    response: dict[str, Any] = {"result": text}
    structured = getattr(result, "structured_content", None)
    if structured is not None:
        response["structured_content"] = structured
    return _ToolOutcome(response, media)


def _tool_result_delta(
    tool_input: llm.ToolInput, response: dict[str, Any]
) -> ha_conversation.ToolResultContentDeltaDict:
    """The ChatLog delta for one tool result (images are not stored there).

    Home Assistant 2026.10+ takes an llm.ToolResult under "result"; the plain
    "tool_result" object is deprecated there (removed in 2027.11) but is all
    older releases understand.
    """
    delta: dict[str, Any] = {
        "role": "tool_result",
        "tool_call_id": tool_input.id,
        "tool_name": tool_input.tool_name,
    }
    if (tool_result_cls := getattr(llm, "ToolResult", None)) is not None:
        delta["result"] = tool_result_cls(data=response, error="error" in response)
    else:
        delta["tool_result"] = response
    return delta  # type: ignore[return-value]


def _usage_text(usage: genai_types.GenerateContentResponseUsageMetadata | None) -> str:
    if usage is None:
        return "tokens unknown"
    return (
        f"{usage.prompt_token_count} prompt, {usage.thoughts_token_count or 0} "
        f"thinking, {usage.candidates_token_count or 0} output tokens"
    )


def _log_step(stats: _TurnStats, step: _StepStats) -> None:
    """Log one finished step at DEBUG."""
    if not _LOGGER.isEnabledFor(logging.DEBUG):
        return
    _LOGGER.debug(
        "Step %d/%d: Gemini %.1fs%s, %s; %s",
        step.number,
        stats.max_steps,
        step.gemini_seconds,
        f" (first text after {step.first_text_seconds:.1f}s)"
        if step.first_text_seconds is not None
        else "",
        _usage_text(step.usage),
        f"tools {step.tools_seconds:.1f}s [{', '.join(step.tool_calls)}]"
        if step.tool_calls
        else "final answer",
    )


def _log_turn_stats(stats: _TurnStats, tool_timings: list[tuple[str, float, int]]) -> None:
    """Log where a turn's time went: MCP setup, each tool call, Gemini, steps.

    At WARNING when the turn was slow (see SLOW_TURN_SECONDS), else DEBUG.
    """
    total = time.monotonic() - stats.started
    level = logging.WARNING if total >= SLOW_TURN_SECONDS else logging.DEBUG
    if not _LOGGER.isEnabledFor(level):
        return
    connect = (stats.connected or stats.started) - stats.started
    gemini = sum(step.gemini_seconds for step in stats.steps)
    tools = sum(step.tools_seconds for step in stats.steps)
    last_usage = stats.steps[-1].usage if stats.steps else None
    _LOGGER.log(
        level,
        "%sTurn took %.1fs over %d/%d steps%s: MCP connect %.1fs, tools %.1fs [%s], "
        "Gemini %.1fs (last request: %s)",
        "Slow reply. " if level == logging.WARNING else "",
        total,
        len(stats.steps),
        stats.max_steps,
        " (step limit reached)" if stats.hit_limit else "",
        connect,
        tools,
        ", ".join(f"{name} {seconds:.1f}s/{chars} chars" for name, seconds, chars in tool_timings)
        or "none",
        gemini,
        _usage_text(last_usage),
    )


class GeminiSafeClientSession(ClientSession):
    """MCP session whose tool schemas google-genai can convert.

    google-genai (2.25) converts MCP tool input schemas with
    `_mcp_utils._filter_to_supported_schema`, which assumes every nested schema
    is an object and crashes on JSON Schema's boolean form, e.g.
    `"additionalProperties": false` (AttributeError: 'bool' object has no
    attribute 'items'). One such tool fails the whole turn, so clean the
    schemas as they are listed, before they are converted to Gemini function
    declarations.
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


def _thinking_config(
    model: str, thinking_level: str
) -> genai_types.ThinkingConfig | None:
    """Build the ThinkingConfig for `thinking_level`, or None for the model default.

    Gemini 3+ takes a named `thinking_level`; 2.x models reject that and only
    take a token `thinking_budget`, so map the level onto a budget there.
    """
    if thinking_level == THINKING_LEVEL_DEFAULT:
        return None
    if _is_gemini_2(model):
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

    Earlier turns are replayed as text only: tool calls and results recorded
    in the ChatLog are skipped (they carry no Gemini thought signatures, and
    the reply text already says what they did). The turn in flight keeps its
    own native Gemini contents in the agent loop. Consecutive messages of the
    same role (a step's text before a tool call, then the final answer) are
    merged into one.
    """
    system_instruction = default_instructions
    contents: list[genai_types.Content] = []

    def add(role: str, text: str) -> None:
        if contents and contents[-1].role == role:
            contents[-1].parts.append(genai_types.Part(text=text))
        else:
            contents.append(genai_types.Content(role=role, parts=[genai_types.Part(text=text)]))

    for item in chat_log.content:
        if isinstance(item, ha_conversation.SystemContent):
            system_instruction = item.content or system_instruction
        elif isinstance(item, ha_conversation.UserContent):
            add("user", item.content)
        elif isinstance(item, ha_conversation.AssistantContent):
            if item.content:
                add("model", item.content)

    return contents, system_instruction
