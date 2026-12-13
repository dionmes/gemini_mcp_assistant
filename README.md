# Gemini MCP Assistant for Home Assistant

A Home Assistant custom integration that uses **Google Gemini** as the language model and an **MCP (Model Context Protocol) server** as the source of tools. It creates two entities from one config entry:

- a **conversation agent** you can select in an Assist voice pipeline, and
- an **AI Task** entity you can call with `ai_task.generate_data` from automations and scripts.

It does not use Home Assistant's built-in LLM API (`llm_api`) for tools. Every tool the model sees comes from the MCP server you point it at. Usually that is Home Assistant's own **MCP Server** integration, so the set of exposed entities is still controlled in Home Assistant, but the tools reach Gemini over MCP.

- Domain: `gemini_mcp_assistant`
- Version: `0.6.0`
- Requirements: `google-genai>=1.51.0`, `mcp>=2.3.0`, `httpx2>=2.10.0`
- Integration type: `service`, IoT class `cloud_polling`

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for how the code is put together.

## Features

- **Gemini with automatic function calling.** The live MCP session is passed straight to the `google-genai` SDK as a tool. The SDK lists the server's tools and calls them itself, so there is no hand-written agent loop.
- **Any streamable-HTTP MCP server.** Works with or without authentication.
- **OAuth sign-in done for you.** When the MCP server answers `401`, the setup flow follows the MCP authorization spec: protected resource metadata (RFC 9728), authorization server discovery (RFC 8414 / OpenID Connect), dynamic client registration (RFC 7591), and authorization code + PKCE. Tokens are refreshed automatically and Home Assistant asks you to sign in again if they are revoked.
- **Thinking level control.** `default`, `minimal`, `low`, `medium`, `high`. Mapped to `thinking_level` on Gemini 3+ and to a token `thinking_budget` on Gemini 2.x. If a model rejects a level, the integration steps up to the next one and remembers it.
- **Tool-call cap with a graceful finish.** When the cap is reached with tool calls still pending, the model is asked once more, with tools turned off, to answer from what it already has.
- **Structured output for AI Tasks.** When a task provides a `structure`, it is converted to JSON Schema and sent to Gemini as `response_json_schema`. The reply is parsed, so the task result is a real object.
- **Entity overview in every turn.** The entities exposed to Assist (Settings > Voice assistants > Expose) are listed with their area and current state in Gemini's instructions, so a command can be acted on in the first request and simple state questions need no tool call. What the model may actually do is still decided by the MCP server.
- **Bounded Gemini requests.** Each Gemini request times out after 60 seconds and is retried once on 408/429/5xx and connection errors.
- **Slow-turn logging.** A turn taking 8 seconds or more logs a warning showing where the time went (MCP connect, each tool call, Gemini); faster turns log the same at debug level.
- **Conversation history.** Each reply is written back to Home Assistant's chat log, so follow-up questions in the same conversation see earlier answers.

## Installation

The integration lives in `custom_components/gemini_mcp_assistant/` in this repository.

### Manually

Copy that folder into your Home Assistant config directory, so you end up with:

```
<config>/custom_components/gemini_mcp_assistant/
├── __init__.py
├── agent.py
├── ai_task.py
├── config_flow.py
├── const.py
├── conversation.py
├── manifest.json
├── oauth.py
├── strings.json
└── translations/en.json
```

Then restart Home Assistant. The Python requirements in `manifest.json` are installed by Home Assistant on first load.

### With HACS

The repository has a `hacs.json`, so it can be added in HACS as a custom repository (category **Integration**). HACS can only add public repositories.

## Configuration

Go to **Settings > Devices & services > Add integration > Gemini MCP Assistant**.

| Field | Required | Default | Notes |
|---|---|---|---|
| Gemini API key | yes | | From Google AI Studio. Stored in the config entry. |
| Gemini model | no | `gemini-2.5-pro` | Dropdown. On reconfigure (or after a failed first submit) it lists the chat models your API key can use, from the Gemini models API; on first setup it shows a short built-in list. You can also type any Gemini model ID. |
| MCP server URL | yes | | Streamable-HTTP endpoint, for example `https://home.example.com/api/mcp`. |
| Max tool-call round trips per turn | no | `6` | Caps the number of Gemini requests per turn (the SDK's `maximum_remote_calls`). |
| Thinking level | no | `default` | `default` sends no thinking config and leaves it to the model. |

What happens when you submit:

1. The integration sends an unauthenticated MCP `initialize` request to the URL.
2. **If the server lets it in**, it opens a real MCP session, lists the tools to check it works, and creates the entry.
3. **If the server answers `401`**, it discovers the authorization server, registers itself as a public OAuth client, and opens a sign-in window. After you sign in, the token is checked against the MCP server and saved with the entry.

The OAuth redirect uses Home Assistant's standard redirect address (`async_get_redirect_uri`), so either the My Home Assistant integration must be set up or you must be using Home Assistant from a browser with a reachable URL. Otherwise setup aborts with `no_url_available`.

### Reconfigure

**Reconfigure** on the entry lets you change the API key, model, tool-call cap and thinking level. The MCP server URL cannot be changed there, because a new server means a new sign-in. Remove the entry and add it again instead.

### Re-authentication

If the refresh token is refused, or the MCP server starts refusing the access token, Home Assistant shows a re-authentication prompt. The integration reuses the registered client when Home Assistant's redirect address is unchanged, and registers a new one otherwise. If the server no longer requires sign-in, the stored credentials are dropped.

## Usage

### As a voice / chat assistant

Under **Settings > Voice assistants**, pick **Gemini MCP Assistant** as the conversation agent of a pipeline. The entity declares the `CONTROL` feature, so Assist treats it as able to control the home. It accepts any language (`"*"`).

The system prompt is the one Home Assistant puts in the chat log, or this default:

> You are a Home Assistant voice assistant. Use the available tools to look up state and control devices. Keep answers short and conversational.

### As an AI Task

```yaml
action: ai_task.generate_data
data:
  entity_id: ai_task.gemini_mcp_assistant
  task_name: living room summary
  instructions: Which lights are on in the living room?
```

With `structure`, the result's `data` is a parsed object that follows the structure:

```yaml
action: ai_task.generate_data
data:
  entity_id: ai_task.gemini_mcp_assistant
  task_name: lights on
  instructions: Which lights are on, and how many?
  structure:
    count:
      selector:
        number:
    names:
      selector:
        text:
          multiple: true
response_variable: result
```

If Gemini returns text that is not valid JSON, the action fails with an error and the raw reply is logged.

## Debugging

Enable debug logging to get a per-turn timing line (MCP connect time, Gemini and tool time, which tools were called, token counts):

```yaml
logger:
  logs:
    custom_components.gemini_mcp_assistant: debug
```

A warning is logged when the tool-call cap is hit, and when a thinking level is rejected and raised.

## Known limitations

These are taken from the code and its own comments.

- **Tool calls from earlier turns are not replayed.** Only system, user and assistant text are converted to Gemini contents.
- **A fresh MCP session per turn.** Simple and stateless, but every turn pays the connection setup cost. The code notes where to move it for a long-lived session.
- **Some boolean JSON Schema constraints are dropped from MCP tool schemas.** `GeminiSafeClientSession` removes sub-schemas like `"additionalProperties": false` because the `google-genai` schema converter crashes on them. This only loosens what the model sees.
- **Home Assistant version.** Chat log writes use `ChatLog.async_add_assistant_content_without_tools`. AI Task structures are converted with `probatio.to_openapi` on Home Assistant 2026.9 and later, and with `voluptuous_openapi.convert` on older releases.
