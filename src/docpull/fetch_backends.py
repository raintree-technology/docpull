"""Bring-your-own-key fetch backends: Crawl4AI, Firecrawl, Jina Reader, Context.dev,
Parallel Extract and Tavily Extract.

Never on by default. A source opts in with ``fetch_backend: <name>`` in
``docpull.yaml``. DocPull still validates the URL and checks robots.txt locally
before any vendor call, and still runs metadata, AI opt-out, conversion and
injection screening on what comes back. Backends that return HTML (Crawl4AI,
Firecrawl, Jina, Context.dev) go through the same converter as native fetches;
Parallel and Tavily return Markdown only, so page-level meta robots cannot be
checked for them.

Every call is metered against ``budget.maximum_paid_cost_usd`` with the
per-page estimates below. A run stops calling the vendor once the next page
would exceed the budget. Self-hosted Crawl4AI and keyless Jina cost nothing
and need no budget.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import aiohttp

from . import __version__

FETCH_BACKENDS = ("crawl4ai", "firecrawl", "jina", "context-dev", "parallel", "tavily")
KEY_ENV = {
    "crawl4ai": None,
    "firecrawl": "DOCPULL_FIRECRAWL_API_KEY",
    "jina": "DOCPULL_JINA_API_KEY",
    "context-dev": "DOCPULL_CONTEXT_DEV_API_KEY",
    "parallel": "DOCPULL_PARALLEL_API_KEY",
    "tavily": "DOCPULL_TAVILY_API_KEY",
}
KEY_REQUIRED = {"firecrawl", "context-dev", "parallel", "tavily"}
CRAWL4AI_URL_ENV = "DOCPULL_CRAWL4AI_URL"
# Conservative list-price estimates per page (USD).
COST_PER_PAGE_USD = {
    "crawl4ai": 0.0,
    "firecrawl": 0.002,
    "jina": 0.002,
    "context-dev": 0.002,
    "parallel": 0.002,
    "tavily": 0.002,
}
ENDPOINTS = {
    "firecrawl": "https://api.firecrawl.dev/v2/scrape",
    "jina": "https://r.jina.ai/",
    "context-dev": "https://api.context.dev/v1/web/scrape",
    "parallel": "https://api.parallel.ai/v1/extract",
    "tavily": "https://api.tavily.com/extract",
}
_TIMEOUT = aiohttp.ClientTimeout(total=90)


class FetchBackendError(RuntimeError):
    """The backend is unconfigured, over budget, or returned an error."""

    def __init__(self, message: str, *, status_code: int | None = None, retry_after: float | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after


@dataclass(frozen=True)
class BackendPage:
    url: str
    html: str | None = None
    markdown: str | None = None
    title: str | None = None
    published: str | None = None


def page_cost(backend: str) -> float:
    if backend == "jina" and not os.environ.get(KEY_ENV["jina"] or ""):
        return 0.0
    return COST_PER_PAGE_USD[backend]


def check_backend_ready(backend: str, budget_usd: float | None) -> None:
    """Fail before the first page when the backend cannot run at all."""
    if backend not in FETCH_BACKENDS:
        raise FetchBackendError(f"fetch_backend must be one of: {', '.join(FETCH_BACKENDS)}")
    env = KEY_ENV[backend]
    if backend in KEY_REQUIRED and not (env and os.environ.get(env)):
        raise FetchBackendError(f"{backend} needs an API key in {env}")
    if backend == "crawl4ai" and not os.environ.get(CRAWL4AI_URL_ENV):
        raise FetchBackendError(f"crawl4ai needs your server URL in {CRAWL4AI_URL_ENV}")
    cost = page_cost(backend)
    if cost and not budget_usd:
        raise FetchBackendError(
            f"{backend} is a paid backend (about ${cost} per page); set budget.maximum_paid_cost_usd"
        )


async def fetch_page(backend: str, url: str, *, session: aiohttp.ClientSession | None = None) -> BackendPage:
    own = session is None
    session = session or aiohttp.ClientSession(
        timeout=_TIMEOUT,
        headers={"User-Agent": f"docpull/{__version__} (+https://github.com/raintree-technology/docpull)"},
    )
    try:
        return await _fetch(backend, url, session)
    finally:
        if own:
            await session.close()


async def _fetch(backend: str, url: str, session: aiohttp.ClientSession) -> BackendPage:
    env = KEY_ENV[backend]
    key = os.environ.get(env) if env else None
    if backend == "crawl4ai":
        base = os.environ.get(CRAWL4AI_URL_ENV, "").rstrip("/")
        headers = (
            {"Authorization": f"Bearer {os.environ['DOCPULL_CRAWL4AI_TOKEN']}"}
            if os.environ.get("DOCPULL_CRAWL4AI_TOKEN")
            else {}
        )
        payload = await _json(
            session, "POST", f"{base}/html", backend, json_body={"url": url}, headers=headers
        )
        return BackendPage(url=url, html=_str(payload.get("html")))
    if backend == "firecrawl":
        payload = await _json(
            session,
            "POST",
            ENDPOINTS["firecrawl"],
            backend,
            json_body={"url": url, "formats": ["rawHtml"], "onlyMainContent": False},
            headers={"Authorization": f"Bearer {key}"},
        )
        data = _dict(payload.get("data"))
        meta = _dict(data.get("metadata"))
        return BackendPage(
            url=url, html=_str(data.get("rawHtml") or data.get("html")), title=_str(meta.get("title"))
        )
    if backend == "jina":
        headers = {"Accept": "application/json", "X-Respond-With": "html"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        payload = await _json(
            session, "GET", ENDPOINTS["jina"] + quote(url, safe=":/?&=%#"), backend, headers=headers
        )
        data = _dict(payload.get("data")) or payload
        return BackendPage(
            url=url, html=_str(data.get("html") or data.get("content")), title=_str(data.get("title"))
        )
    if backend == "context-dev":
        payload = await _json(
            session,
            "POST",
            ENDPOINTS["context-dev"],
            backend,
            json_body={"url": url, "formats": {"html": True}},
            headers={"Authorization": f"Bearer {key}"},
        )
        html = _dict(payload.get("html"))
        if html.get("success") is False:
            raise FetchBackendError(
                f"context-dev could not scrape the page: {html.get('error_code') or 'error'}"
            )
        meta = _dict(payload.get("metadata"))
        return BackendPage(url=url, html=_str(html.get("data")), title=_str(meta.get("title")))
    if backend == "parallel":
        payload = await _json(
            session,
            "POST",
            ENDPOINTS["parallel"],
            backend,
            json_body={"urls": [url], "advanced_settings": {"full_content": True}},
            headers={"x-api-key": key or ""},
        )
        result = _first(payload.get("results"))
        if not result:
            raise FetchBackendError("parallel returned no content for this URL")
        return BackendPage(
            url=url,
            markdown=_str(result.get("full_content")) or "\n\n".join(result.get("excerpts") or []),
            title=_str(result.get("title")),
            published=_str(result.get("publish_date")),
        )
    payload = await _json(
        session,
        "POST",
        ENDPOINTS["tavily"],
        backend,
        json_body={"urls": [url], "format": "markdown", "include_published_date": True},
        headers={"Authorization": f"Bearer {key}"},
    )
    result = _first(payload.get("results"))
    if not result:
        failed = _first(payload.get("failed_results")) or {}
        raise FetchBackendError(f"tavily could not extract the page: {failed.get('error') or 'no result'}")
    return BackendPage(
        url=url, markdown=_str(result.get("raw_content")), published=_str(result.get("published_date"))
    )


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _first(value: Any) -> dict[str, Any] | None:
    if isinstance(value, list) and value and isinstance(value[0], dict):
        return value[0]
    return None


def _str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


async def _json(
    session: aiohttp.ClientSession,
    method: str,
    url: str,
    backend: str,
    *,
    headers: dict[str, str],
    json_body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    try:
        async with session.request(method, url, json=json_body, headers=headers) as response:
            if response.status >= 400:
                retry = response.headers.get("Retry-After")
                retry_after = float(retry) if retry and retry.replace(".", "", 1).isdigit() else None
                reason = {
                    401: "rejected the API key",
                    402: "reports the account is out of credit",
                    403: "rejected the API key",
                    429: "is rate limiting this key",
                }.get(response.status)
                raise FetchBackendError(
                    f"{backend} {reason or 'returned an error'} (HTTP {response.status})",
                    status_code=response.status,
                    retry_after=retry_after,
                )
            payload = await response.json(content_type=None)
    except (aiohttp.ClientError, TimeoutError) as err:
        raise FetchBackendError(f"{backend} request failed: {type(err).__name__}") from err
    except ValueError as err:
        raise FetchBackendError(f"{backend} returned invalid JSON") from err
    if not isinstance(payload, dict):
        raise FetchBackendError(f"{backend} returned an unexpected response")
    return payload


__all__ = [
    "COST_PER_PAGE_USD",
    "FETCH_BACKENDS",
    "BackendPage",
    "FetchBackendError",
    "check_backend_ready",
    "fetch_page",
    "page_cost",
]
