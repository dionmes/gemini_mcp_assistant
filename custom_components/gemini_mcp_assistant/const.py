"""Constants for the Gemini MCP Assistant integration."""

DOMAIN = "gemini_mcp_assistant"

CONF_GEMINI_API_KEY = "gemini_api_key"
CONF_GEMINI_MODEL = "gemini_model"
CONF_MCP_URL = "mcp_url"
CONF_MAX_TOOL_ITERATIONS = "max_tool_iterations"
CONF_THINKING_LEVEL = "thinking_level"
# More MCP servers whose tools the assistant may use, without a sign-in (for
# example a Brave Search MCP server for web search). A list of URLs.
CONF_EXTRA_MCP_URLS = "extra_mcp_urls"
# Brave Search API key; when set, built-in web and news search tools are
# offered to the model (see brave.py).
CONF_BRAVE_API_KEY = "brave_api_key"

# MCP sign-in (OAuth), written by the config flow from the server's discovery
# metadata and its dynamic client registration. "auth_implementation" and
# "token" are the keys Home Assistant's OAuth2 helpers use themselves.
CONF_AUTH_IMPLEMENTATION = "auth_implementation"
CONF_TOKEN = "token"
CONF_AUTHORIZE_URL = "authorize_url"
CONF_TOKEN_URL = "token_url"
CONF_RESOURCE = "resource"
CONF_SCOPE = "scope"
CONF_CLIENT_ID = "client_id"
CONF_CLIENT_SECRET = "client_secret"
CONF_TOKEN_AUTH_METHOD = "token_endpoint_auth_method"
CONF_REDIRECT_URI = "redirect_uri"

# Keep this a plain config string, not a hardcoded literal used elsewhere --
# Gemini's Pro-tier naming is still moving (3.5 Pro wasn't GA as of Aug 2026),
# so whichever string is current should only need to change here / in the
# config entry, never in agent logic.
DEFAULT_GEMINI_MODEL = "gemini-2.5-pro"

# Offered in the model dropdown when the live list can't be fetched (first
# setup, before an API key is known, or the models API failing). The dropdown
# also accepts any typed model name, so this list only needs the common ones.
FALLBACK_GEMINI_MODELS = [
    "gemini-2.5-pro",
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
    "gemini-3-pro-preview",
    "gemini-3-flash-preview",
]

# The agent's step limit: how many Gemini requests one turn may use. Each step
# can call tools; the last allowed step must answer, so 2 allows one round of
# tool calls. Stored under the original "max_tool_iterations" key.
DEFAULT_MAX_TOOL_ITERATIONS = 10
MAX_STEPS_MIN = 2
MAX_STEPS_MAX = 50

# "default" sends no thinking config, leaving it to the model (dynamic
# thinking on 2.5, "high" on Gemini 3). The rest map to `thinking_level` on
# Gemini 3+ and to the budgets below on 2.x models, which only take a budget.
THINKING_LEVEL_DEFAULT = "default"
THINKING_LEVELS = [THINKING_LEVEL_DEFAULT, "minimal", "low", "medium", "high"]
DEFAULT_THINKING_LEVEL = THINKING_LEVEL_DEFAULT

# 128 is the lowest budget 2.5 Pro accepts; 24576 is the highest 2.5 Flash does.
THINKING_LEVEL_TO_BUDGET = {
    "minimal": 128,
    "low": 1024,
    "medium": 8192,
    "high": 24576,
}

DEFAULT_CONVERSATION_PROMPT = (
    "You are a Home Assistant voice assistant. Use the available tools to "
    "look up state and control devices. Keep answers short and conversational."
)
