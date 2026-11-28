"""Web search providers the gateway can ask, and what each one's answer looks like.

One small adapter per kind turns a query into that provider's request and its
answer into ``SearchResult`` rows. A failure is raised as
``SearchProviderError`` with a ``kind`` the pool acts on: ``rate_limit``
(back off for long), ``config`` (wrong key or address: back off, an admin has
to fix it) or ``transient`` (try again soon).
"""

from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Optional

import httpx


@dataclass(frozen=True)
class SearchResult:
    title: str
    url: str
    snippet: str


@dataclass(frozen=True)
class ProviderConfig:
    """What an adapter needs to call a provider."""

    id: int
    name: str
    kind: str
    base_url: str
    api_key: Optional[str] = None


class SearchProviderError(Exception):
    """A provider could not answer. ``kind``: ``rate_limit`` | ``config`` | ``transient``."""

    def __init__(self, kind: str, message: str):
        self.kind = kind
        super().__init__(message)


# Where a provider is reached when the admin leaves the address empty.
DEFAULT_BASE_URLS: Dict[str, str] = {
    "ollama": "https://ollama.com/api/web_search",
    "brave": "https://api.search.brave.com/res/v1/web/search",
}


def error_kind_for_status(status: int) -> str:
    """How a provider's HTTP error is treated."""
    if status == 429:
        return "rate_limit"
    if status in (401, 402, 403, 404):
        return "config"
    return "transient"


def _rows(items: Any, snippet_key: str) -> List[SearchResult]:
    rows: List[SearchResult] = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict) or not item.get("url"):
            continue
        rows.append(SearchResult(
            title=str(item.get("title") or ""), url=str(item["url"]), snippet=str(item.get(snippet_key) or ""),
        ))
    return rows


async def _send(request: Awaitable[httpx.Response], name: str) -> Any:
    try:
        response = await request
    except httpx.HTTPError as exc:
        raise SearchProviderError("transient", f"{name}: {type(exc).__name__}: {exc}")
    if response.status_code != 200:
        raise SearchProviderError(
            error_kind_for_status(response.status_code), f"{name}: HTTP {response.status_code}")
    try:
        return response.json()
    except ValueError:
        raise SearchProviderError("transient", f"{name}: the answer was not JSON")


async def search_ollama(config: ProviderConfig, query: str, count: int, client: httpx.AsyncClient) -> List[SearchResult]:
    """Ollama's hosted web search: ``POST {query, max_results}`` with a bearer key."""
    if not config.api_key:
        raise SearchProviderError("config", f"{config.name}: an API key is required")
    data = await _send(client.post(
        config.base_url or DEFAULT_BASE_URLS["ollama"],
        json={"query": query, "max_results": count},
        headers={"Authorization": f"Bearer {config.api_key}"},
    ), config.name)
    return _rows(data.get("results") if isinstance(data, dict) else None, "content")[:count]


async def search_searxng(config: ProviderConfig, query: str, count: int, client: httpx.AsyncClient) -> List[SearchResult]:
    """A SearXNG instance: ``GET /search?q=...&format=json`` (the instance must allow the json format)."""
    if not config.base_url:
        raise SearchProviderError("config", f"{config.name}: the instance address is required")
    url = config.base_url.rstrip("/")
    if not url.endswith("/search"):
        url += "/search"
    headers = {"Authorization": f"Bearer {config.api_key}"} if config.api_key else {}
    data = await _send(client.get(url, params={"q": query, "format": "json"}, headers=headers), config.name)
    return _rows(data.get("results") if isinstance(data, dict) else None, "content")[:count]


async def search_brave(config: ProviderConfig, query: str, count: int, client: httpx.AsyncClient) -> List[SearchResult]:
    """Brave Search API: ``GET ?q=...&count=...`` with the key in ``X-Subscription-Token``."""
    if not config.api_key:
        raise SearchProviderError("config", f"{config.name}: an API key is required")
    data = await _send(client.get(
        config.base_url or DEFAULT_BASE_URLS["brave"],
        params={"q": query, "count": count},
        headers={"X-Subscription-Token": config.api_key, "Accept": "application/json"},
    ), config.name)
    web = data.get("web") if isinstance(data, dict) else None
    return _rows(web.get("results") if isinstance(web, dict) else None, "description")[:count]


Adapter = Callable[[ProviderConfig, str, int, httpx.AsyncClient], Awaitable[List[SearchResult]]]

ADAPTERS: Dict[str, Adapter] = {"ollama": search_ollama, "searxng": search_searxng, "brave": search_brave}
SUPPORTED_KINDS = tuple(ADAPTERS)
