# Architecture

This document describes how the Gemini MCP Assistant integration is structured and how a request flows through it. For installation and configuration, see the [README](../README.md).

## Design idea

The agent keeps as little state as it can, but runs its own tool loop:

- **History** comes from Home Assistant's `ChatLog`, which Home Assistant already keeps per `conversation_id`.
- **Tools** come from an MCP `ClientSession`. The agent lists the MCP tools, declares them to Gemini as functions, and runs the loop itself: one Gemini request per step, tool calls run on the MCP session, results sent back, until the model answers or the step limit is reached. (Up to 0.7.0 this was left to the SDK's automatic function calling, which could not stream and gave no hook for per-step logging.)
- **Streaming.** The loop is written as a stream of `ChatLog` deltas, fed to `ChatLog.async_add_delta_content_stream`, the same mechanism Home Assistant's own Google Gemini integration uses. Text reaches Assist as it arrives and tool calls and results are recorded as they happen, so a voice pipeline can start text-to-speech early.
- **Access control** stays where it already is. When the MCP server is Home Assistant's own MCP Server integration, its exposed-entity settings decide what the model can reach. Tool calls are recorded in the chat log as `external`, so Home Assistant does not try to run them through its own LLM API.

## Components

```
                      ┌────────────────────────── Home Assistant ──────────────────────────┐
                      │                                                                     │
  Assist / voice ───► │  conversation.py            ai_task.py            ◄── ai_task.generate_data
                      │  GeminiConversationEntity   GeminiAITaskEntity                       │
                      │            │                       │                                 │
                      │            └──────────┬────────────┘                                 │
                      │                       ▼                                              │
                      │                 agent.py  GeminiMcpAgent  (one per config entry)     │
                      │                       │                                              │
                      │   __init__.py ── token_provider (OAuth2Session) ◄── oauth.py         │
                      │   config_flow.py ── setup / reauth / reconfigure ──► oauth.py        │
                      └───────────────────────┼──────────────────────────────────────────────┘
                                              │
                        ┌─────────────────────┴─────────────────────┐
                        ▼                                           ▼
                Google Gemini API                         MCP server (streamable HTTP)
        (google-genai SDK, streaming)              e.g. Home Assistant's MCP Server integration
```

All integration files are in `custom_components/gemini_mcp_assistant/`.

| File | Role |
|---|---|
| `manifest.json` | Integration metadata: domain `gemini_mcp_assistant`, `config_flow: true`, requirements `google-genai>=1.51.0`, `mcp>=2.3.0` and `httpx2>=2.10.0` (used directly by `oauth.py`), version `0.9.0`, code owner `@dionmes`. |
| `const.py` | Config keys, defaults (`gemini-2.5-pro`, step limit 10 within 2-50, `default` thinking), thinking levels and their 2.x token budgets, the default system prompt. |
| `__init__.py` | Entry setup and unload. Builds the token provider (if signed in), builds one `GeminiMcpAgent` (with the entity overview as its context provider) in the executor, stores it in `hass.data[DOMAIN][entry_id]`, and forwards to the `conversation` and `ai_task` platforms. `async_migrate_entry` moves entries to config version 1.2 (step limit clamped to 2-50). |
| `context.py` | `async_entity_overview`: one line per entity exposed to Assist (`entity_id | name | area | state`), appended to the system instruction each turn. |
| `brave.py` | Built-in Brave Search tools: the `brave_web_search` and `brave_news_search` function declarations, calls to the Brave Search API (`X-Subscription-Token`, 15 s timeout, Home Assistant's SSL context), trimming the results to title, URL, snippet and age, and the API key check used by the config flow. Errors (bad key, 429 quota, other HTTP errors) become `{"error": …}` for the model. |
| `agent.py` | `GeminiMcpAgent`, the shared core and its agent loop (`_run_steps`). Also `GeminiSafeClientSession` (schema cleanup, per-tool timings), `gemini_safe_schema`, MCP tool and result conversion, thinking config mapping, chat log conversion, per-step and per-turn stats (WARNING when a turn takes 8 s or more), and the Gemini HTTP options (60 s timeout, one retry). |
| `conversation.py` | `GeminiConversationEntity`: a `ConversationEntity` with the `CONTROL` feature, all languages and `supports_streaming`. Calls the agent and wraps the final reply (or the error) in an `IntentResponse`. |
| `ai_task.py` | `GeminiAITaskEntity`: an `AITaskEntity` with `GENERATE_DATA`. Converts the task's optional `structure` to JSON Schema (`structure_to_json_schema`), passes it with the instructions to the agent, and parses the JSON reply. |
| `config_flow.py` | `GeminiMcpAssistantConfigFlow`, built on Home Assistant's `AbstractOAuth2FlowHandler`. Steps: `user`, `auth` (OAuth external step), `reauth_confirm`, `reconfigure`. |
| `oauth.py` | MCP authorization: probe for `401`, discovery, dynamic client registration, session validation, `McpOAuth2Implementation` (PKCE), shared HTTP client, `401` detection. |
| `strings.json`, `translations/en.json` | UI text for the config flow (the two files are identical). |

## Request flow (one conversation turn)

1. Assist calls `GeminiConversationEntity._async_handle_message(user_input, chat_log)`, which calls the agent with `agent_id=self.entity_id`. The entity deliberately does **not** set `chat_log.llm_api`, so Home Assistant's own tool wiring is not used. Because the entity sets `supports_streaming`, the Assist pipeline listens to the chat log's deltas while the turn runs.
2. `GeminiMcpAgent.async_generate(chat_log)`:
   1. If the entry has a sign-in, gets a valid access token from the token provider (refreshing it under a lock only when close to expiry) and builds an `Authorization: Bearer …` header.
   2. `_chat_log_to_genai_contents` turns the chat log into Gemini `contents`. `SystemContent` becomes the system instruction (falling back to the default prompt), `UserContent` becomes `role="user"`, and `AssistantContent` with text becomes `role="model"`. Tool calls and results from earlier turns are skipped, and consecutive messages of one role are merged.
   3. Opens a **new** MCP session for this turn: `mcp_http_client(headers)` → `streamable_http_client(url)` → `GeminiSafeClientSession` → `initialize()` → `list_tools()`. Then, in order, a session to each **extra MCP server** (`_async_open_extra_server`: no auth header, 5 s to initialize and list tools). An extra server that fails is logged, left out of the turn and skipped for the next 120 s; it never fails the turn. `_ToolRoutes` records which session offers each tool: the main server's tools first, and a name an extra server repeats is dropped with a warning. All the tools become one Gemini `Tool` with a function declaration each (`_function_tools`, via the SDK's `mcp_to_gemini_tools`). With a Brave Search API key, the built-in `brave_web_search` and `brave_news_search` declarations (`brave.py`) are added first, and their names are reserved, so an MCP tool with the same name is dropped. The sessions are held in one `AsyncExitStack` and closed together at the end of the turn.
   4. Builds a `GenerateContentConfig`: system instruction, the function declarations, automatic function calling **disabled**, optional `response_mime_type`/`response_json_schema`.
   5. Feeds `_run_steps(...)` to `chat_log.async_add_delta_content_stream(agent_id, …)`. Each step:
      1. Yields `{"role": "assistant"}` to start a new assistant message, then streams one request with `generate_content_stream`.
      2. Yields each text part as `{"content": …}` as it arrives, and each function call as `{"tool_calls": [ToolInput(…, external=True)]}`. Every part is also kept as-is (with its thought signature, which Gemini 3 needs back) in the turn's own `contents`.
      3. If there were no function calls, the turn ends. Otherwise all calls run in parallel: built-in Brave calls go to the Brave Search API, the rest each to the session that offered the tool (`_async_call_tool`, 60 s timeout each). A failing call becomes `{"error": …}` for the model; a `401` from the main server ends the turn (a `401` from an extra server is just an error result). Results become `{"result": text, "structured_content": …}` (`_convert_tool_result`). Images (MCP image content, or image blobs in embedded resources) are decoded and passed to Gemini as image data: as `FunctionResponse.parts` on Gemini 3+, and as separate `inline_data` parts after the function responses on Gemini 2.x, which does not take images inside a function response. The text keeps a placeholder for each image.
      4. Yields each result as `{"role": "tool_result", …}` (with `result=llm.ToolResult(data, error)` on Home Assistant 2026.10+, the plain `tool_result` object before; images are not stored in the chat log), and appends the matching `FunctionResponse` parts to `contents`. Before the last allowed step, a text part tells the model it must answer now.
      5. Logs the step at debug level (Gemini time, time to first text, tokens, tools).
   6. **Step limit.** The last allowed step is sent with `FunctionCallingConfig(mode=NONE)`, so the model has to answer from what it has, and a warning is logged. If it still gives no text, the reply is "Sorry, I couldn't finish that within N steps…". A step that ends with neither text nor tool calls for a reason other than `STOP` raises an error with the finish reason.
   7. If a `400` says the thinking level is unsupported (seen on the first chunk, since the request is sent when the stream is first read), `_raise_thinking_level` moves to the next level up, keeps it for later turns, and retries that step.
   8. Closes the MCP session and logs turn stats: at WARNING when the turn took 8 s or more, else at debug.
   9. Returns the text of the last `AssistantContent` in the chat log. Everything, including intermediate text and tool exchanges, is already in the chat log. When a turn fails part-way, what was streamed so far stays there.
3. The entity puts the final text in an `IntentResponse` as speech and returns a `ConversationResult` with the same `conversation_id` and the chat log's `continue_conversation`.

The AI Task path is the same from step 2. Before calling the agent, `ai_task.py` converts `task.structure` to JSON Schema with `probatio.to_openapi` (Home Assistant 2026.9+) or `voluptuous_openapi.convert` (older), using `llm.selector_serializer` so selectors become plain types. Without a structure, `GenDataTaskResult.data` is the reply text. With one, the reply is parsed with `json_loads` and `data` is the object. Invalid JSON raises a `HomeAssistantError` and logs the raw reply. The JSON is streamed into the task's chat log like any other reply; only the final step's text is parsed.

## Setup flow (config flow)

```
 user step: API key, model (dropdown), MCP URL, tuning
        │
        ▼
 oauth.async_auth_challenge(url)  ── unauthenticated MCP "initialize" POST
        │
   ┌────┴─────────────────────────┐
   │ 2xx                           │ 401 (WWW-Authenticate)
   ▼                               ▼
 async_validate(url, None)      async_discover(url, challenge)
   │                               1. Protected resource metadata (RFC 9728):
   ▼                                  header's resource_metadata URL, then
 create entry                         /.well-known/oauth-protected-resource{path},
                                      then the host-wide one. Must name this
                                      exact resource, else it is skipped.
                                   2. No match → treat the MCP origin as its own
                                      authorization server (MCP 2025-03-26 style).
                                   3. Authorization server metadata (RFC 8414 /
                                      OpenID Connect discovery locations).
                                   4. Scope: challenge's scope, else the resource's
                                      scopes_supported, else none.
                                       │
                                       ▼
                                async_register_client (RFC 7591)
                                   public client, token_endpoint_auth_method "none",
                                   grant types authorization_code + refresh_token,
                                   redirect URI = HA's redirect address
                                       │
                                       ▼
                                McpOAuth2Implementation → async_step_auth
                                   authorization code + PKCE, with scope and the
                                   RFC 8707 "resource" parameter
                                       │
                                       ▼
                                async_oauth_create_entry
                                   validates the token with a real MCP session,
                                   then creates (or, on reauth, updates) the entry
```

Errors map to form errors or abort reasons: `cannot_connect`, `invalid_auth`, `discovery_failed`, `registration_unsupported`, `registration_failed`, `no_url_available`, `unknown`.

## Config entry data

| Key | Set by | Meaning |
|---|---|---|
| `gemini_api_key`, `gemini_model`, `mcp_url`, `max_tool_iterations`, `thinking_level` | user / reconfigure | Gemini and tuning settings, MCP endpoint. `max_tool_iterations` is the agent's step limit (Gemini requests per turn), 2-50; the key name is kept from earlier versions. |
| `brave_api_key` | user / reconfigure | Brave Search API key; empty or missing means no built-in search tools. Checked with one search before saving. |
| `extra_mcp_urls` | user / reconfigure | List of extra MCP server URLs (for example Brave Search), used without sign-in. Cleaned of blanks, repeats and the main URL, and each checked with a real MCP session before saving. Missing on older entries, which means none. |
| `auth_implementation`, `token` | Home Assistant's OAuth2 helpers | Which OAuth implementation to use and the current token (with refresh token). Present only when signed in. |
| `authorize_url`, `token_url`, `resource`, `scope` | discovery | Where and for what to sign in. |
| `client_id`, `client_secret`, `token_endpoint_auth_method`, `redirect_uri` | client registration | The registered OAuth client. `client_secret` only if the server issued one. |

`McpOAuth2Implementation` is rebuilt from this data on every startup, so token refresh keeps working across restarts without registering the implementation globally.

## Error handling

- **Refresh token refused** → `OAuth2TokenRequestReauthError`. At setup it fails the entry so Home Assistant asks for reauth; during a turn it becomes a readable `HomeAssistantError`.
- **Token endpoint not there yet** → Home Assistant's helper maps every 4xx from a refresh to reauth, but only `400`/`401` mean the refresh token was refused (RFC 6749 §5.2). `McpOAuth2Implementation._async_refresh_token` turns any other 4xx (such as the `404` an authorization server running inside Home Assistant answers until it has loaded) into `OAuth2TokenRequestTransientError`, so setup is retried instead of asking for a new sign-in after every restart.
- **MCP server returns `401` during a turn** → `is_unauthorized` walks the exception, its causes and any exception groups to find an `httpx2` 401. The agent then starts reauth (`entry.async_start_reauth`) and raises the same readable error.
- **Other failures inside the MCP task group** arrive as an `ExceptionGroup` with one member. `_single_leaf` unwraps it so the real error is raised.
- **The conversation entity** catches everything and turns it into a spoken error (`"Gemini MCP Assistant failed: …"`). Expected `HomeAssistantError`s log a warning; anything else logs a full traceback.
- **The HTTP client** raises for error statuses on POSTs only, because a `405` on the optional MCP GET event stream is normal.

## Workarounds in the code

These exist because of specific library behaviour and are worth keeping in mind when upgrading dependencies.

- **`GeminiSafeClientSession` / `gemini_safe_schema`.** `google-genai`'s MCP schema converter (`mcp_to_gemini_tools`, used to build the function declarations) crashes on JSON Schema boolean sub-schemas, such as `"additionalProperties": false`. The session overrides `list_tools` to remove `false` sub-schemas and turn `true` into `{}`.
- **Agent built in the executor.** `genai.Client()` loads SSL certificates from disk.
- **`mcp_http_client` uses Home Assistant's SSL context** (`get_default_context()`) for the same reason. Timeouts match the MCP SDK defaults: 30 s, and 300 s for reads because the server may hold the stream open.
- **Thinking-level fallback on the first chunk.** `generate_content_stream` only sends the request when the stream is first read, so `_async_stream` reads the first chunk inside the retry.

## Thinking configuration

| Level | Gemini 3+ | Gemini 2.x (`thinking_budget`) |
|---|---|---|
| `default` | no thinking config (model default) | no thinking config (dynamic) |
| `minimal` | `MINIMAL` | 128 |
| `low` | `LOW` | 1024 |
| `medium` | `MEDIUM` | 8192 |
| `high` | `HIGH` | 24576 |

A model counts as 2.x when its ID (without `models/`) starts with `gemini-2`.

## Extending

- **Keep a long-lived MCP session.** Move the session from `_async_generate` into setup and keep it for the entry's lifetime. The code notes nothing else depends on it being per turn.
- **Tests.** There are none yet. `gemini_safe_schema`, `_thinking_config`, `_chat_log_to_genai_contents`, `_convert_tool_result`, `clamp_max_steps`, `is_unauthorized` and the discovery helpers are pure or near-pure and are good places to start. `_run_steps` can be driven with a fake Gemini stream and a fake MCP session against a real `ChatLog`.
- **Replay earlier tool calls.** Store the Gemini parts (with thought signatures) in `AssistantContent.native` and convert them back in `_chat_log_to_genai_contents`, as the built-in Google integration does.
