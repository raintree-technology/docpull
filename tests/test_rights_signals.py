"""Rights signals: page licenses, paywall markers, RSL robots lines and HTTP 402."""

from __future__ import annotations

from pathlib import Path

import pytest
from aiohttp import web
from bs4 import BeautifulSoup

from docpull.core.fetcher import Fetcher
from docpull.models.config import DocpullConfig
from docpull.models.events import EventType, SkipReason
from docpull.pipeline.steps.metadata import rights_signals
from docpull.record_meta import annotate_record
from docpull.security.robots import RobotsChecker, _license_directives, _RobotsResponse
from docpull.security.url_validator import UrlValidator


def test_page_rights_signals() -> None:
    html = """<html><head>
    <link rel="license" href="https://creativecommons.org/licenses/by/4.0/">
    <link rel="license" type="application/rsl+xml" href="/license.xml">
    <script type="application/ld+json">
    {"@type": "NewsArticle", "hasPart": {"@type": "WebPageElement", "isAccessibleForFree": "False"}}
    </script></head><body></body></html>"""
    signals = rights_signals(BeautifulSoup(html, "html.parser"))
    assert signals == {
        "paywalled": True,
        "license_url": "https://creativecommons.org/licenses/by/4.0/",
        "rsl_license_url": "/license.xml",
    }
    assert rights_signals(BeautifulSoup("<html><head></head></html>", "html.parser")) == {}


def test_robots_license_lines(monkeypatch: pytest.MonkeyPatch) -> None:
    body = "User-agent: *\nAllow: /\nLicense: /license.xml # RSL\nlicense: https://x.example/l.xml\n"
    assert _license_directives(body) == ("/license.xml", "https://x.example/l.xml")
    checker = RobotsChecker()
    monkeypatch.setattr(
        checker, "_fetch_url", lambda url: _RobotsResponse(status_code=200, headers={}, text=body)
    )
    assert checker.get_licenses("https://public.example/docs") == [
        "https://public.example/license.xml",
        "https://x.example/l.xml",
    ]
    assert checker.is_allowed("https://public.example/docs") is True


def test_record_rights_rollup() -> None:
    record = {
        "url": "https://news.example/a",
        "metadata": {
            "rights_signals": {"paywalled": True},
            "robots_licenses": ["https://news.example/license.xml"],
            "payment_required": {"crawler_price": "USD 0.01"},
        },
    }
    rights = annotate_record(record)["metadata"]["record"]["rights"]
    assert rights == {
        "paywalled": True,
        "robots_licenses": ["https://news.example/license.xml"],
        "payment_required": True,
        "crawler_price": "USD 0.01",
    }
    bare = annotate_record({"url": "https://a.example/", "metadata": {}})
    assert "rights" not in bare["metadata"]["record"]


@pytest.fixture
async def pay_server(monkeypatch: pytest.MonkeyPatch):
    async def paid(_request: web.Request) -> web.Response:
        return web.Response(status=402, text="pay", headers={"crawler-price": "USD 0.01"})

    app = web.Application()
    app.router.add_get("/page", paid)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]

    from docpull.security.url_validator import UrlValidationResult

    monkeypatch.setattr(UrlValidator, "validate_hostname", lambda self, host: UrlValidationResult.valid())
    original_init = UrlValidator.__init__

    def init_with_http(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        kwargs["allowed_schemes"] = {"http", "https"}
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(UrlValidator, "__init__", init_with_http)
    monkeypatch.setattr(RobotsChecker, "is_allowed", lambda self, url: True)
    monkeypatch.setattr(RobotsChecker, "get_sitemaps", lambda self, url: [])
    monkeypatch.setattr(RobotsChecker, "get_crawl_delay", lambda self, url: None)
    monkeypatch.setattr(RobotsChecker, "get_licenses", lambda self, url: [])
    yield f"http://127.0.0.1:{port}/page"
    await runner.cleanup()


@pytest.mark.asyncio
async def test_http_402_is_skipped_never_paid(pay_server: str, tmp_path: Path) -> None:
    config = DocpullConfig(
        url=pay_server,
        output={"directory": tmp_path / "out"},
        crawl={"max_pages": 1, "max_depth": 1},
    )
    skipped = []
    async with Fetcher(config) as fetcher:
        async for event in fetcher.run():
            if event.type == EventType.FETCH_SKIPPED:
                skipped.append(event)
    assert [event.skip_reason for event in skipped] == [SkipReason.PAYMENT_REQUIRED]
    assert "USD 0.01" in (skipped[0].message or "")
    assert fetcher.stats.pages_fetched == 0
