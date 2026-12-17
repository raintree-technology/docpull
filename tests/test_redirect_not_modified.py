"""Incremental recrawls of sites whose sitemap URLs redirect before answering 304.

support.ramp.com lists ``/foo`` in its sitemap; ``/foo`` 307s to ``/foo/``,
which sends an ETag and answers ``If-None-Match`` with 304. An unchanged page
should cost about one ``not_modified_delay``, not two host delays.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest
from aiohttp import web

from docpull.core.fetcher import Fetcher
from docpull.http.rate_limiter import PerHostRateLimiter
from docpull.models.config import DocpullConfig
from docpull.models.events import EventType, SkipReason
from docpull.security.robots import RobotsChecker
from docpull.security.url_validator import UrlValidationResult, UrlValidator

PAGES = 10
RATE_LIMIT = 0.3
BODY = "<!doctype html><html><body><article><h1>{0}</h1><p>Text for {0}.</p></article></body></html>"


class Site:
    def __init__(self) -> None:
        self.base = ""
        # (monotonic time, path, status) for every page request, redirects included.
        self.hits: list[tuple[float, str, int]] = []

    def sitemap(self) -> str:
        rows = "".join(f"<url><loc>{self.base}/p{i}</loc></url>" for i in range(PAGES))
        return f'<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{rows}</urlset>'

    def page_span(self) -> float:
        times = [t for t, _, _ in self.hits]
        return max(times) - min(times)


@pytest.fixture
async def site(monkeypatch):
    state = Site()

    async def sitemap(_request: web.Request) -> web.Response:
        return web.Response(text=state.sitemap(), content_type="application/xml")

    async def redirect(request: web.Request) -> web.Response:
        if request.path.startswith("/docpull-probe-"):
            return web.Response(status=404)
        state.hits.append((time.monotonic(), request.path, 307))
        return web.Response(status=307, headers={"Location": f"{request.path}/"})

    async def page(request: web.Request) -> web.Response:
        etag = f'"{request.path}"'
        if request.headers.get("If-None-Match") == etag:
            state.hits.append((time.monotonic(), request.path, 304))
            return web.Response(status=304, headers={"ETag": etag})
        state.hits.append((time.monotonic(), request.path, 200))
        return web.Response(text=BODY.format(request.path), content_type="text/html", headers={"ETag": etag})

    app = web.Application()
    app.router.add_get("/sitemap.xml", sitemap)
    app.router.add_get("/{name}", redirect)
    app.router.add_get("/{name}/", page)
    runner = web.AppRunner(app)
    await runner.setup()
    tcp = web.TCPSite(runner, "127.0.0.1", 0)
    await tcp.start()
    state.base = f"http://127.0.0.1:{tcp._server.sockets[0].getsockname()[1]}"  # type: ignore[union-attr]

    monkeypatch.setattr(UrlValidator, "validate_hostname", lambda self, host: UrlValidationResult.valid())
    original_init = UrlValidator.__init__

    def init_with_http(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        kwargs["allowed_schemes"] = {"http", "https"}
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(UrlValidator, "__init__", init_with_http)
    monkeypatch.setattr(RobotsChecker, "is_allowed", lambda self, url: True)
    monkeypatch.setattr(RobotsChecker, "get_sitemaps", lambda self, url: [])
    monkeypatch.setattr(RobotsChecker, "get_crawl_delay", lambda self, url: None)
    yield state
    await runner.cleanup()


def config(site: Site, tmp_path: Path) -> DocpullConfig:
    return DocpullConfig(
        url=f"{site.base}/sitemap.xml",
        output={"directory": tmp_path / "out"},
        cache={"enabled": True, "directory": tmp_path / "cache"},
        crawl={"rate_limit": RATE_LIMIT, "per_host_concurrent": 2, "not_modified_delay": 0.01},
    )


async def run(cfg: DocpullConfig) -> list[SkipReason | None]:
    skips: list[SkipReason | None] = []
    async with Fetcher(cfg) as fetcher:
        async for event in fetcher.run():
            if event.type == EventType.FETCH_SKIPPED:
                skips.append(event.skip_reason)
    return skips


async def test_redirect_hop_does_not_pay_a_second_host_delay(site, tmp_path):
    await run(config(site, tmp_path))

    assert [status for _, _, status in site.hits].count(200) == PAGES
    # One paced request per page; the same-host redirect hop follows at once.
    # Paying the delay on both hops would take (2 * PAGES - 1) * RATE_LIMIT.
    assert site.page_span() < (PAGES + 2) * RATE_LIMIT


async def test_unchanged_redirected_pages_cost_the_not_modified_delay(site, tmp_path):
    cfg = config(site, tmp_path)
    await run(cfg)
    site.hits.clear()

    skips = await run(cfg)

    assert skips == [SkipReason.CACHE_UNCHANGED] * PAGES
    assert [status for _, _, status in site.hits].count(304) == PAGES
    # The first page request still waits out the delay since discovery; every
    # page after it should cost about not_modified_delay, not RATE_LIMIT.
    assert site.page_span() < 2 * RATE_LIMIT


async def test_not_modified_wakes_a_request_already_waiting():
    limiter = PerHostRateLimiter(default_delay=1.0, default_concurrent=2)
    async with limiter.limit("https://a.test/1"):
        pass

    started = time.monotonic()
    waiting = asyncio.create_task(_enter(limiter, "https://a.test/2"))
    await asyncio.sleep(0.05)
    limiter.shorten_next_delay("https://a.test/1", 0.1)
    await waiting

    assert time.monotonic() - started < 0.5


def test_redirect_hop_restarts_the_host_clock():
    limiter = PerHostRateLimiter(default_delay=1.0)
    limiter._last_request["a.test"] = 100.0

    limiter.restart_clock("https://A.test/1/")

    assert limiter._last_request["a.test"] > 100.0


async def _enter(limiter: PerHostRateLimiter, url: str) -> None:
    async with limiter.limit(url):
        pass
