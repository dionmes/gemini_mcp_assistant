"""Brave Search, built in: web and news search tools for the agent.

When a Brave Search API key is configured, the agent offers Gemini two extra
functions next to the MCP server's tools: `brave_web_search` and
`brave_news_search`. They call the Brave Search API directly
(https://api-dashboard.search.brave.com/app/documentation), so no separate MCP
server has to run. Results are trimmed to what the model needs (title, URL,
snippet, age) to keep the prompt small.
"""
from __future__ import annotations

import logging
from typing import Any

import httpx2

from homeassistant.util.ssl import get_default_context

_LOGGER = logging.getLogger(__name__)

API_URL = "https://api.search.brave.com/res/v1"
WEB_SEARCH_PATH = "/web/search"
NEWS_SEARCH_PATH = "/news/search"

REQUEST_TIMEOUT_SECONDS = 15.0
DEFAULT_COUNT = 5
MAX_COUNT = 20
# Brave rejects longer queries (400 characters, 50 words).
MAX_QUERY_LENGTH = 400

WEB_SEARCH = "brave_web_search"
NEWS_SEARCH = "brave_news_search"
TOOL_NAMES = frozenset({WEB_SEARCH, NEWS_SEARCH})

_FRESHNESS = {
    "type": "string",
    "description": (
        "Only results found within this period: 'pd' (last 24 hours), 'pw' "
        "(last 7 days), 'pm' (last 31 days), 'py' (last 365 days), or a range "
        "'YYYY-MM-DDtoYYYY-MM-DD'."
    ),
}
_COMMON_PROPERTIES = {
    "query": {
        "type": "string",
        "description": "The search query, at most 400 characters.",
    },
    "count": {
        "type": "integer",
        "description": f"Number of results, 1-{MAX_COUNT} (default {DEFAULT_COUNT}).",
    },
    "country": {
        "type": "string",
        "description": (
            "Two-letter country code to take results from, e.g. 'NL' or 'US'. "
            "Leave out for no preference."
        ),
    },
    "search_lang": {
        "type": "string",
        "description": "Language code of the results, e.g. 'nl' or 'en'.",
    },
    "freshness": _FRESHNESS,
}

# Function declarations in Gemini's JSON Schema form.
TOOL_DECLARATIONS: list[dict[str, Any]] = [
    {
        "name": WEB_SEARCH,
        "description": (
            "Search the web with Brave Search. Use it for facts, current "
            "events, opening hours, prices, sports results and anything else "
            "that needs up-to-date information from the internet, not for "
            "devices in the home. Returns results with title, URL and "
            "snippets; mention the source when answering."
        ),
        "parameters_json_schema": {
            "type": "object",
            "properties": _COMMON_PROPERTIES,
            "required": ["query"],
        },
    },
    {
        "name": NEWS_SEARCH,
        "description": (
            "Search recent news articles with Brave Search. Use it for news, "
            "breaking stories and what happened recently. Returns articles with "
            "title, URL, source, age and snippets."
        ),
        "parameters_json_schema": {
            "type": "object",
            "properties": _COMMON_PROPERTIES,
            "required": ["query"],
        },
    },
]


class BraveSearchError(Exception):
    """The Brave Search API refused or failed a request."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class InvalidApiKey(BraveSearchError):
    """Brave refused the API key."""


def _http_client() -> httpx2.AsyncClient:
    # Home Assistant's preloaded SSL context: loading the CA bundle per client
    # would block the event loop.
    return httpx2.AsyncClient(
        timeout=REQUEST_TIMEOUT_SECONDS, verify=get_default_context()
    )


async def async_request(api_key: str, path: str, params: dict[str, Any]) -> dict[str, Any]:
    """GET one Brave Search API endpoint and return its JSON body."""
    async with _http_client() as client:
        try:
            response = await client.get(
                f"{API_URL}{path}",
                params=params,
                headers={
                    "Accept": "application/json",
                    "X-Subscription-Token": api_key,
                },
            )
        except httpx2.HTTPError as err:
            raise BraveSearchError(f"Could not reach Brave Search: {err}") from err
    if response.status_code in (401, 403):
        raise InvalidApiKey("Brave Search refused the API key", response.status_code)
    if response.status_code == 429:
        raise BraveSearchError(
            "Brave Search rate limit or monthly quota reached", response.status_code
        )
    if response.status_code >= 400:
        raise BraveSearchError(
            f"Brave Search answered {response.status_code}: {response.text[:300]}",
            response.status_code,
        )
    return response.json()


async def async_validate_api_key(api_key: str) -> None:
    """Run one tiny search; raise InvalidApiKey or BraveSearchError on failure."""
    await async_request(api_key, WEB_SEARCH_PATH, {"q": "home assistant", "count": 1})


def _search_params(args: dict[str, Any]) -> dict[str, Any]:
    query = str(args.get("query") or "").strip()
    if not query:
        raise BraveSearchError("A search query is required")
    try:
        count = int(args.get("count") or DEFAULT_COUNT)
    except (TypeError, ValueError):
        count = DEFAULT_COUNT
    params: dict[str, Any] = {
        "q": query[:MAX_QUERY_LENGTH],
        "count": max(1, min(MAX_COUNT, count)),
    }
    if country := str(args.get("country") or "").strip():
        params["country"] = country.upper()
    if search_lang := str(args.get("search_lang") or "").strip():
        params["search_lang"] = search_lang.lower()
    if freshness := str(args.get("freshness") or "").strip():
        params["freshness"] = freshness
    return params


def _compact(item: dict[str, Any]) -> dict[str, Any]:
    """Drop empty values so the model gets less noise."""
    return {key: value for key, value in item.items() if value not in (None, "", [], {})}


def _web_results(body: dict[str, Any]) -> dict[str, Any]:
    results = [
        _compact(
            {
                "title": item.get("title"),
                "url": item.get("url"),
                "description": item.get("description"),
                "age": item.get("age"),
                "extra_snippets": item.get("extra_snippets"),
            }
        )
        for item in (body.get("web") or {}).get("results") or []
    ]
    output: dict[str, Any] = {"results": results}
    if infobox := (body.get("infobox") or {}).get("results"):
        first = infobox[0]
        output["infobox"] = _compact(
            {
                "title": first.get("title"),
                "description": first.get("long_desc") or first.get("description"),
                "url": first.get("url"),
            }
        )
    news = [
        _compact(
            {
                "title": item.get("title"),
                "url": item.get("url"),
                "description": item.get("description"),
                "age": item.get("age"),
            }
        )
        for item in (body.get("news") or {}).get("results") or []
    ]
    if news:
        output["news"] = news[:5]
    return output


def _news_results(body: dict[str, Any]) -> dict[str, Any]:
    return {
        "results": [
            _compact(
                {
                    "title": item.get("title"),
                    "url": item.get("url"),
                    "source": (item.get("meta_url") or {}).get("hostname"),
                    "description": item.get("description"),
                    "age": item.get("age"),
                    "breaking": item.get("breaking") or None,
                    "extra_snippets": item.get("extra_snippets"),
                }
            )
            for item in body.get("results") or []
        ]
    }


async def async_call_tool(api_key: str, name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Run one built-in Brave tool; return Gemini's function response object.

    Failures come back as {"error": ...}, so the model can say what went wrong.
    """
    try:
        params = _search_params(args)
        if name == WEB_SEARCH:
            output = _web_results(await async_request(api_key, WEB_SEARCH_PATH, params))
        elif name == NEWS_SEARCH:
            output = _news_results(await async_request(api_key, NEWS_SEARCH_PATH, params))
        else:
            return {"error": f"Unknown tool: {name}"}
    except BraveSearchError as err:
        _LOGGER.warning("Brave Search tool %s failed: %s", name, err)
        return {"error": str(err)}
    if not output["results"] and not output.get("infobox"):
        return {"result": "No results found."}
    return {"result": output}
