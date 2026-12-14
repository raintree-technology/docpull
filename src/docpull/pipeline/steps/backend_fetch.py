"""Pipeline step that fetches a page through an opted-in BYOK backend."""

from __future__ import annotations

import logging

import aiohttp

from ...accounting import current_spend
from ...fetch_backends import FetchBackendError, fetch_page, page_cost
from ...models.events import EventType, FetchEvent
from ..base import EventEmitter, PageContext

logger = logging.getLogger(__name__)


# Refused before the vendor did any work: bad key, no credit, rate limit.
_UNBILLED_STATUS_CODES = {401, 402, 403, 429}


class BackendFetchStep:
    """Replaces ``FetchStep`` for sources with ``fetch_backend`` set.

    Runs after ``ValidateStep``, so URL validation and robots.txt are checked
    locally before any vendor call. Spend is metered per page against the budget,
    which all sources of a project run share.
    """

    name = "fetch"

    def __init__(self, *, backend: str, budget_usd: float | None) -> None:
        self.backend = backend
        self.budget_usd = budget_usd
        self.spend = current_spend()
        self.pages = 0

    async def execute(self, ctx: PageContext, emit: EventEmitter | None = None) -> PageContext:
        if ctx.should_skip or ctx.error:
            return ctx
        cost = page_cost(self.backend)
        if cost and (self.budget_usd is None or self.spend.usd + cost > self.budget_usd + 1e-9):
            ctx.mark_failed(f"budget_exhausted: {self.backend} would exceed ${self.budget_usd}")
            if emit:
                emit(FetchEvent(type=EventType.FETCH_FAILED, url=ctx.url, error=ctx.error))
            return ctx
        # Counted before the call, so pages fetched in parallel cannot overspend.
        self.spend.add(cost)
        try:
            page = await fetch_page(self.backend, ctx.url)
        except FetchBackendError as err:
            if err.status_code in _UNBILLED_STATUS_CODES or isinstance(
                err.__cause__, aiohttp.ClientConnectorError
            ):
                self.spend.refund(cost)
            ctx.status_code = err.status_code
            ctx.retry_after_seconds = err.retry_after
            ctx.mark_failed(str(err))
            if emit:
                emit(FetchEvent(type=EventType.FETCH_FAILED, url=ctx.url, error=ctx.error))
            return ctx
        self.pages += 1
        ctx.status_code = 200
        ctx.metadata["fetch_backend"] = {"name": self.backend, "estimated_cost_usd": cost}
        if page.published:
            ctx.metadata.setdefault("published_date", page.published)
        if page.html:
            ctx.html = page.html.encode("utf-8")
            ctx.content_type = "text/html; charset=utf-8"
            ctx.bytes_downloaded = len(page.html.encode("utf-8"))
        elif page.markdown:
            ctx.prefetched_markdown = page.markdown
            ctx.html = b"<html><head></head><body></body></html>"
            ctx.content_type = "text/markdown; charset=utf-8"
            ctx.bytes_downloaded = len(page.markdown.encode("utf-8"))
        else:
            ctx.mark_failed(f"{self.backend} returned no content")
        if page.title:
            ctx.title = ctx.title or page.title
        return ctx
