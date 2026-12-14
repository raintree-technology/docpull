"""Search sources: lock a query's result set like discovered URLs, and report drift.

A search source pins the URLs a query returned. Sync fetches those pages
through the normal pipeline (robots, SSRF guards, rights). Rerunning the query
is explicit: ``docpull update <name> --discover`` re-pins, ``docpull outdated``
reports which results appeared or dropped out.

Paid backends need ``budget.maximum_paid_cost_usd`` in ``docpull.yaml`` and
the backend's ``DOCPULL_*_API_KEY``. Free backends (SearXNG, Marginalia, a
local discovery index) need neither.
"""

from __future__ import annotations

import asyncio
from typing import Any
from urllib.parse import quote_plus

from .accounting import current_spend
from .web_search import PAID_BACKENDS, WebSearchError, paid_search_cost, search_web

_SEARCH_PAGES = {
    "brave": "https://search.brave.com/search?q={q}",
    "exa": "https://exa.ai/search?q={q}",
    "parallel": "https://parallel.ai/search?q={q}",
    "tavily": "https://tavily.com/search?q={q}",
    "marginalia": "https://marginalia-search.com/search?query={q}",
    "searxng": "https://searxng.invalid/search?q={q}",
    "index": "https://docpull-index.invalid/search?q={q}",
}


def search_page_url(spec: dict[str, Any]) -> str:
    """A human-readable URL naming the query. Recorded as the source URL; never fetched."""
    return _SEARCH_PAGES[str(spec["backend"])].format(q=quote_plus(str(spec["query"])))


def search_source_urls(config: Any, source: Any) -> list[str]:
    from .project import ProjectError

    spec = source.search
    max_cost = None
    spend = current_spend()
    if spec.backend in PAID_BACKENDS:
        budget = config.budget.maximum_paid_cost_usd
        if not budget:
            raise ProjectError(
                f"Search source {source.name} uses the paid backend {spec.backend}; "
                "set budget.maximum_paid_cost_usd in docpull.yaml to allow it"
            )
        max_cost = round(float(budget) - spend.usd, 6)
    try:
        response = asyncio.run(
            search_web(
                spec.query,
                backend=spec.backend,
                max_results=spec.max_results,
                include_domains=spec.include_domains,
                exclude_domains=spec.exclude_domains,
                max_cost_usd=max_cost,
            )
        )
    except WebSearchError as err:
        raise ProjectError(f"Search failed for {source.name}: {err}") from err
    if spec.backend in PAID_BACKENDS:
        spend.add(paid_search_cost(spec.backend))
    return [hit.url for hit in response.hits if hit.url.startswith("https://")]


def search_drift(config: Any, source: Any) -> dict[str, Any]:
    """Rerun the query and compare with the pinned result set (no fetch, no re-pin)."""
    current = search_source_urls(config, source)
    pinned = list(source.discovered_urls)
    added = [url for url in current if url not in pinned]
    removed = [url for url in pinned if url not in current]
    return {
        "status": "outdated" if added or removed else "current",
        "mode": "search",
        "query": source.search.query,
        "backend": source.search.backend,
        "added_urls": added,
        "removed_urls": removed,
        "pinned_count": len(pinned),
        "current_count": len(current),
    }


__all__ = ["search_drift", "search_page_url", "search_source_urls"]
