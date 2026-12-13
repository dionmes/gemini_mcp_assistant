# Architecture

This document describes how the Gemini MCP Assistant integration is structured and how a request flows through it. For installation and configuration, see the [README](../README.md).

## Design idea

The agent is intentionally thin ("deliberately dumb", in the code's words):

- **History** comes from Home Assistant's `ChatLog`, which Home Assistant already keeps per `conversation_id`.
- **Tools** come from an MCP `ClientSession` that is handed directly to the `google-genai` SDK as a tool. The SDK's automatic function calling lists the MCP tools, calls them and feeds results back to Gemini.
- **Access control** stays where it already is. When the MCP server is Home Assistant's own MCP Server integration, its exposed-entity settings decide what the model can reach.

So the integration's own code is mostly glue: converting the chat log, building the Gemini config, handling auth, and handling errors.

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
              (google-genai SDK, AFC)              e.g. Home Assistant's MCP Server integration
```

All integration files are in `custom_components/gemini_mcp_assistant/`.

| File | Role |
|---|---|
| `manifest.json` | Integration metadata: domain `gemini_mcp_assistant`, `config_flow: true`, requirements `google-genai>=1.51.0`, `mcp>=2.3.0` and `httpx2>=2.10.0` (used directly by `oauth.py`), version `0.6.0`, code owner `@dionmes`. |
| `const.py` | Config keys, defaults (`gemini-2.5-pro`, 6 tool iterations, `default` thinking), thinking levels and their 2.x token budgets, the default system prompt. |
| `__init__.py` | Entry setup and unload. Builds the token provider (if signed in), builds one `GeminiMcpAgent` (with the entity overview as its context provider) in the executor, stores it in `hass.data[DOMAIN][entry_id]`, and forwards to the `conversation` and `ai_task` platforms. |
| `context.py` | `async_entity_overview`: one line per entity exposed to Assist (`entity_id | name | area | state`), appended to the system instruction each turn. |
| `agent.py` | `GeminiMcpAgent`, the shared core. Also `GeminiSafeClientSession` (schema cleanup), `gemini_safe_schema`, thinking config mapping, chat log conversion, turn stats (WARNING when a turn takes 8 s or more, with per-tool timings), the Gemini HTTP options (60 s timeout, one retry), and an SDK performance patch. |
| `conversation.py` | `GeminiConversationEntity`: a `ConversationEntity` with the `CONTROL` feature, all languages. Calls the agent and wraps the reply (or the error) in an `IntentResponse`. |
| `ai_task.py` | `GeminiAITaskEntity`: an `AITaskEntity` with `GENERATE_DATA`. Converts the task's optional `structure` to JSON Schema (`structure_to_json_schema`), passes it with the instructions to the agent, and parses the JSON reply. |
| `config_flow.py` | `GeminiMcpAssistantConfigFlow`, built on Home Assistant's `AbstractOAuth2FlowHandler`. Steps: `user`, `auth` (OAuth external step), `reauth_confirm`, `reconfigure`. |
| `oauth.py` | MCP authorization: probe for `401`, discovery, dynamic client registration, session validation, `McpOAuth2Implementation` (PKCE), shared HTTP client, `401` detection. |
| `strings.json`, `translations/en.json` | UI text for the config flow (the two files are identical). |

## Request flow (one conversation turn)

1. Assist calls `GeminiConversationEntity._async_handle_message(user_input, chat_log)`, which calls the agent with `agent_id=self.entity_id`. The entity deliberately does **not** set `chat_log.llm_api`, so Home Assistant's own tool wiring is not used.
2. `GeminiMcpAgent.async_generate(chat_log)`:
   1. If the entry has a sign-in, gets a valid access token from the token provider (refreshing it under a lock only when close to expiry) and builds an `Authorization: Bearer …` header.
   2. `_chat_log_to_genai_contents` turns the chat log into Gemini `contents`. `SystemContent` becomes the system instruction (falling back to the default prompt), `UserContent` becomes `role="user"`, and `AssistantContent` with text becomes `role="model"`.
   3. Opens a **new** MCP session for this turn: `mcp_http_client(headers)` → `streamable_http_client(url)` → `GeminiSafeClientSession` → `initialize()`.
   4. Builds the Gemini config **as a dict** (the SDK deep-copies config objects, which fails on a live MCP session): system instruction, `tools=[session]`, `AutomaticFunctionCallingConfig(maximum_remote_calls=max_tool_iterations)`, optional `response_mime_type`/`response_json_schema`, and `thinking_config`.
   5. Calls `client.aio.models.generate_content`. The SDK runs the tool loop: Gemini asks for a tool, the SDK calls it on the MCP session, sends the result back, and repeats.
   6. If a `400` says the thinking level is unsupported, `_raise_thinking_level` moves to the next level up, keeps it for later turns, and retries.
   7. If the response still has unrun `function_calls` (the cap was hit), `_answer_without_tools` replies to each call with an error result and makes one last request with function calling set to `NONE`.
   8. Closes the MCP session and logs turn stats at debug level.
   9. Adds the reply to the chat log as `AssistantContent(agent_id=…)` with `async_add_assistant_content_without_tools`, so the next turn's history includes it, and returns the text. Nothing is added when the turn fails.
3. The entity puts the text in an `IntentResponse` as speech and returns a `ConversationResult` with the same `conversation_id`.

The AI Task path is the same from step 2. Before calling the agent, `ai_task.py` converts `task.structure` to JSON Schema with `probatio.to_openapi` (Home Assistant 2026.9+) or `voluptuous_openapi.convert` (older), using `llm.selector_serializer` so selectors become plain types. Without a structure, `GenDataTaskResult.data` is the reply text. With one, the reply is parsed with `json_loads` and `data` is the object. Invalid JSON raises a `HomeAssistantError` and logs the raw reply.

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
| `gemini_api_key`, `gemini_model`, `mcp_url`, `max_tool_iterations`, `thinking_level` | user / reconfigure | Gemini and tuning settings, MCP endpoint. |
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

- **`GeminiSafeClientSession` / `gemini_safe_schema`.** `google-genai` (2.25 per the comment) crashes when converting MCP tool schemas that use JSON Schema boolean sub-schemas, such as `"additionalProperties": false`. The session overrides `list_tools` to remove `false` sub-schemas and turn `true` into `{}`.
- **`cache_mcp_version_lookup`.** The SDK reads the installed `mcp` version from disk on every `generate_content` call with an MCP session, which blocks the event loop. At setup this wraps that lookup in `functools.cache` and warms it in the executor.
- **Agent built in the executor.** `genai.Client()` loads SSL certificates from disk.
- **`mcp_http_client` uses Home Assistant's SSL context** (`get_default_context()`) for the same reason. Timeouts match the MCP SDK defaults: 30 s, and 300 s for reads because the server may hold the stream open.
- **Config passed as a dict**, not `GenerateContentConfig`, so the SDK does not try to deep-copy the live MCP session.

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
- **Tests.** There are none yet. `gemini_safe_schema`, `_thinking_config`, `_chat_log_to_genai_contents`, `is_unauthorized` and the discovery helpers are pure or near-pure and are good places to start.
