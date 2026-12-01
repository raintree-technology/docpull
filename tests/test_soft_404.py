"""Soft-404 detection: a per-host random-path probe and near-duplicate matching."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from aiohttp import web

from docpull.core.fetcher import Fetcher
from docpull.http.protocols import HttpResponse
from docpull.models.config import DocpullConfig
from docpull.models.events import EventType, SkipReason
from docpull.pipeline.base import PageContext
from docpull.pipeline.steps.fetch import FetchStep
from docpull.pipeline.steps.soft_404 import PROBE_PREFIX, fingerprint_html, is_near_duplicate
from docpull.security.robots import RobotsChecker
from docpull.security.url_validator import UrlValidationResult, UrlValidator

BASE = "https://app.example.com"
NAV = " ".join(f"<a href='/n{i}'>Navigation item {i} for the site</a>" for i in range(60))

SHELL = (
    "<!doctype html><html><head><title>Acme</title></head><body>"
    "<header><h1>Acme Cloud</h1></header>"
    "<main><p>Welcome to Acme Cloud. Sign in to manage projects, billing and teams.</p>"
    "<p>Acme Cloud helps teams ship faster with managed infrastructure.</p></main>"
    '<script src="/static/app.js"></script></body></html>'
)


def doc_page(title: str, body: str) -> str:
    return (
        f"<html><head><title>{title}</title></head><body><nav>{NAV}</nav>"
        f"<main><h1>{title}</h1><p>{body}</p></main></body></html>"
    )


NOT_FOUND = doc_page("Not found", "Sorry, we could not find that page.")


class SiteClient:
    """Fake HttpClient. ``handler(path)`` returns ``(status, html)``."""

    def __init__(self, handler) -> None:  # type: ignore[no-untyped-def]
        self.handler = handler
        self.requests: list[str] = []

    async def get(
        self, url: str, *, timeout: float = 30.0, headers: dict[str, str] | None = None
    ) -> HttpResponse:
        path = url[len(BASE) :] or "/"
        self.requests.append(path)
        status, body, final_path = self.handler(path)
        return HttpResponse(
            status_code=status,
            content=body.encode(),
            content_type="text/html; charset=utf-8",
            headers={},
            url=BASE + final_path,
        )

    async def head(self, url: str, *, timeout: float = 10.0) -> HttpResponse:
        return await self.get(url)


class Robots:
    def __init__(self, allow_probe: bool = True) -> None:
        self.allow_probe = allow_probe
        self.checked: list[str] = []

    def is_allowed(self, url: str) -> bool:
        self.checked.append(url)
        return self.allow_probe or PROBE_PREFIX not in url


async def fetch_all(step: FetchStep, paths: list[str], tmp_path: Path) -> list[PageContext]:
    results = []
    for path in paths:
        ctx = PageContext(url=BASE + path, output_path=tmp_path / "x.md")
        results.append(await step.execute(ctx))
    return results


def probes(client: SiteClient) -> list[str]:
    return [path for path in client.requests if path.startswith(PROBE_PREFIX)]


@pytest.mark.asyncio
async def test_spa_shell_for_every_path_is_soft_404(tmp_path: Path) -> None:
    client = SiteClient(lambda path: (200, SHELL, path))
    step = FetchStep(http_client=client, robots_checker=Robots())  # type: ignore[arg-type]
    root, guide, api = await fetch_all(step, ["/", "/docs/guide", "/docs/api"], tmp_path)
    assert not root.should_skip
    assert guide.skip_code == SkipReason.SOFT_404
    assert api.skip_code == SkipReason.SOFT_404  # gitleaks:allow (enum, not a key)
    assert guide.html is None
    assert len(probes(client)) == 1
    assert step.soft_404 is not None
    assert step.soft_404.probe_counts() == {"soft_404": 1, "pages_matched": 2}
    assert step.soft_404.summary()["app.example.com"]["status"] == 200


@pytest.mark.asyncio
async def test_server_rendered_not_found_page_matches_missing_pages(tmp_path: Path) -> None:
    pages = {"/": doc_page("Home", "Start here."), "/docs/real": doc_page("Real", "Install with pip. " * 20)}
    client = SiteClient(lambda path: (200, pages.get(path, NOT_FOUND), path))
    step = FetchStep(http_client=client, robots_checker=Robots())  # type: ignore[arg-type]
    root, real, missing = await fetch_all(step, ["/", "/docs/real", "/docs/gone"], tmp_path)
    assert not root.should_skip
    assert not real.should_skip
    assert missing.skip_code == SkipReason.SOFT_404


@pytest.mark.asyncio
async def test_real_404_probe_changes_nothing(tmp_path: Path) -> None:
    def handler(path: str) -> tuple[int, str, str]:
        if path.startswith(PROBE_PREFIX):
            return 404, NOT_FOUND, path
        return 200, SHELL, path

    client = SiteClient(handler)
    step = FetchStep(http_client=client, robots_checker=Robots())  # type: ignore[arg-type]
    results = await fetch_all(step, ["/a", "/b", "/c"], tmp_path)
    assert not any(ctx.should_skip for ctx in results)
    assert len(probes(client)) == 1
    assert step.soft_404 is not None
    assert step.soft_404.probe_counts() == {"real_404": 1, "pages_matched": 0}


@pytest.mark.asyncio
async def test_distinct_pages_with_shared_layout_are_kept(tmp_path: Path) -> None:
    bodies = {
        "/docs/a": "Short page about tokens.",
        "/docs/b": "Configure the client with an API key and a region before calling it.",
        "/docs/c": "Rate limits reset every minute.",
    }
    client = SiteClient(
        lambda path: (200, doc_page(path, bodies[path]) if path in bodies else NOT_FOUND, path)
    )
    step = FetchStep(http_client=client, robots_checker=Robots())  # type: ignore[arg-type]
    results = await fetch_all(step, list(bodies), tmp_path)
    assert not any(ctx.should_skip for ctx in results)
    assert step.soft_404 is not None
    assert step.soft_404.probe_counts()["soft_404"] == 1


@pytest.mark.asyncio
async def test_single_page_never_probes(tmp_path: Path) -> None:
    client = SiteClient(lambda path: (200, SHELL, path))
    step = FetchStep(http_client=client, robots_checker=Robots())  # type: ignore[arg-type]
    [ctx] = await fetch_all(step, ["/docs/only"], tmp_path)
    assert not ctx.should_skip
    assert probes(client) == []


@pytest.mark.asyncio
async def test_probe_respects_robots(tmp_path: Path) -> None:
    client = SiteClient(lambda path: (200, SHELL, path))
    step = FetchStep(http_client=client, robots_checker=Robots(allow_probe=False))  # type: ignore[arg-type]
    results = await fetch_all(step, ["/a", "/b"], tmp_path)
    assert not any(ctx.should_skip for ctx in results)
    assert probes(client) == []
    assert step.soft_404 is not None
    assert step.soft_404.probe_counts() == {"robots_disallowed": 1, "pages_matched": 0}


@pytest.mark.asyncio
async def test_no_robots_check_means_no_probe(tmp_path: Path) -> None:
    client = SiteClient(lambda path: (200, SHELL, path))
    step = FetchStep(http_client=client)  # type: ignore[arg-type]
    results = await fetch_all(step, ["/a", "/b", "/c"], tmp_path)
    assert not any(ctx.should_skip for ctx in results)
    assert probes(client) == []


@pytest.mark.asyncio
async def test_detection_can_be_disabled(tmp_path: Path) -> None:
    client = SiteClient(lambda path: (200, SHELL, path))
    step = FetchStep(http_client=client, robots_checker=Robots(), detect_soft_404=False)  # type: ignore[arg-type]
    results = await fetch_all(step, ["/a", "/b", "/c"], tmp_path)
    assert not any(ctx.should_skip for ctx in results)
    assert probes(client) == []


@pytest.mark.asyncio
async def test_js_only_shell_is_left_to_spa_handling(tmp_path: Path) -> None:
    js_shell = (
        "<html><head><title>App</title></head><body><div id='root'></div>"
        f"<script>window.__STATE__ = {json.dumps({'k': 'v' * 3000})}</script></body></html>"
    )
    client = SiteClient(lambda path: (200, js_shell, path))
    step = FetchStep(http_client=client, robots_checker=Robots())  # type: ignore[arg-type]
    results = await fetch_all(step, ["/a", "/b", "/c"], tmp_path)
    assert not any(ctx.should_skip for ctx in results)
    assert step.soft_404 is not None
    assert step.soft_404.probe_counts()["spa_shell"] == 1


@pytest.mark.asyncio
async def test_deep_path_redirected_to_root_is_soft_404(tmp_path: Path) -> None:
    home = doc_page("Home", "Welcome home.")

    def handler(path: str) -> tuple[int, str, str]:
        if path == "/" or path.startswith("/old/"):
            return 200, home, "/"
        return 404, NOT_FOUND, path

    client = SiteClient(handler)
    step = FetchStep(http_client=client, robots_checker=Robots())  # type: ignore[arg-type]
    root, moved = await fetch_all(step, ["/", "/old/deep/page"], tmp_path)
    assert not root.should_skip
    assert moved.skip_code == SkipReason.SOFT_404


def test_near_duplicate_requires_small_difference() -> None:
    probe = fingerprint_html(NOT_FOUND.encode())
    echo = fingerprint_html(doc_page("Not found", "Sorry, we could not find that page!").encode())
    real = fingerprint_html(doc_page("Install", "Run pip install acme then import acme in Python.").encode())
    assert is_near_duplicate(probe, probe)
    assert is_near_duplicate(echo, probe)
    assert not is_near_duplicate(real, probe)


def test_soft_404_skip_reason_value() -> None:
    assert SkipReason.SOFT_404.value == "soft_404"


# --- end to end: skipped pages never reach the output ------------------------


# Enough sitemap URLs that discovery does not fall back to crawling.
SITE_PATHS = ("/", "/docs/a", "/docs/b", "/docs/c", "/docs/d", "/docs/e")


@pytest.fixture
async def spa_site(monkeypatch):
    state: dict[str, object] = {"requests": []}

    async def sitemap(_request: web.Request) -> web.Response:
        base = state["base"]
        rows = "".join(f"<url><loc>{base}{path}</loc></url>" for path in SITE_PATHS)
        body = f'<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{rows}</urlset>'
        return web.Response(text=body, content_type="application/xml")

    async def page(request: web.Request) -> web.Response:
        state["requests"].append(request.path)  # type: ignore[union-attr]
        if state.get("real_404") and request.path.startswith(PROBE_PREFIX):
            return web.Response(status=404, text="nope")
        return web.Response(text=SHELL, content_type="text/html")

    app = web.Application()
    app.router.add_get("/sitemap.xml", sitemap)
    app.router.add_get("/{tail:.*}", page)
    runner = web.AppRunner(app)
    await runner.setup()
    tcp = web.TCPSite(runner, "127.0.0.1", 0)
    await tcp.start()
    state["base"] = f"http://127.0.0.1:{tcp._server.sockets[0].getsockname()[1]}"  # type: ignore[union-attr]

    monkeypatch.setattr(UrlValidator, "validate_hostname", lambda self, host: UrlValidationResult.valid())
    original_init = UrlValidator.__init__

    def init_with_http(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        kwargs["allowed_schemes"] = {"http", "https"}
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(UrlValidator, "__init__", init_with_http)
    monkeypatch.setattr(RobotsChecker, "is_allowed", lambda self, url: True)
    monkeypatch.setattr(RobotsChecker, "get_sitemaps", lambda self, url: [])
    monkeypatch.setattr(RobotsChecker, "get_crawl_delay", lambda self, url: None)

    # Stand-in for the fetcher wiring FetchStep(robots_checker=...): until
    # core/fetcher.py passes its checker, the probe never runs in a Fetcher.
    original_fetch_init = FetchStep.__init__

    def fetch_init_with_robots(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        kwargs.setdefault("robots_checker", RobotsChecker(user_agent="docpull-test"))
        original_fetch_init(self, *args, **kwargs)

    monkeypatch.setattr(FetchStep, "__init__", fetch_init_with_robots)
    yield state
    await runner.cleanup()


@pytest.mark.parametrize("streaming", [True, False])
@pytest.mark.asyncio
async def test_fetcher_skips_soft_404_pages(spa_site, tmp_path: Path, streaming: bool) -> None:
    base = spa_site["base"]
    cfg = DocpullConfig(
        url=f"{base}/sitemap.xml",
        output={"directory": tmp_path / "out", "format": "ndjson"},
        crawl={"rate_limit": 0, "max_concurrent": 1, "streaming_discovery": streaming},
    )
    skips = []
    async with Fetcher(cfg) as fetcher:
        async for event in fetcher.run():
            if event.type == EventType.FETCH_SKIPPED:
                skips.append(event.skip_reason)
    assert skips.count(SkipReason.SOFT_404) == len(SITE_PATHS) - 1
    assert fetcher.stats.files_saved == 1
    records = [json.loads(line) for line in (tmp_path / "out" / "documents.ndjson").read_text().splitlines()]
    assert [record["url"] for record in records] == [f"{base}/"]
    assert fetcher.discovery_signals()["soft_404_checked"] is True


@pytest.mark.asyncio
async def test_fetcher_real_404_probe_keeps_pages(spa_site, tmp_path: Path) -> None:
    spa_site["real_404"] = True
    base = spa_site["base"]
    cfg = DocpullConfig(
        url=f"{base}/sitemap.xml",
        output={"directory": tmp_path / "out", "format": "ndjson"},
        crawl={"rate_limit": 0, "max_concurrent": 1},
    )
    async with Fetcher(cfg) as fetcher:
        async for _event in fetcher.run():
            pass
    assert fetcher.stats.files_saved == len(SITE_PATHS)
    assert fetcher.discovery_signals()["soft_404_checked"] is True  # a real 404 settles it
    assert len([path for path in spa_site["requests"] if str(path).startswith(PROBE_PREFIX)]) == 1


@pytest.mark.asyncio
async def test_small_client_rendered_shell_is_left_to_render(tmp_path: Path) -> None:
    """A Vite-style shell under 500 bytes is served for every path; never a soft 404."""
    vite = (
        "<!doctype html><html><head><title>Acme</title>"
        '<script type="module" src="/assets/index.js"></script></head>'
        '<body><div id="root"></div></body></html>'
    )
    client = SiteClient(lambda path: (200, vite, path))
    step = FetchStep(http_client=client, robots_checker=Robots())  # type: ignore[arg-type]
    results = await fetch_all(step, ["/docs/a", "/docs/b", "/docs/c"], tmp_path)
    assert not any(ctx.skip_code == SkipReason.SOFT_404 for ctx in results)
    assert step.soft_404 is not None
    assert step.soft_404.probe_counts()["spa_shell"] == 1


def test_one_line_of_real_text_is_not_a_soft_404() -> None:
    probe = fingerprint_html(doc_page("Not found", "Not found").encode(), "/docpull-probe-1a2b")
    stub = fingerprint_html(doc_page("Not found", "Deprecated endpoint").encode(), "/docs/v1/old")
    assert not is_near_duplicate(stub, probe)


def test_not_found_page_echoing_the_path_still_matches() -> None:
    probe_path, page_path = "/docpull-probe-1a2b", "/docs/gone-page"
    probe = fingerprint_html(doc_page("Not found", f"No page at {probe_path}.").encode(), probe_path)
    page = fingerprint_html(doc_page("Not found", f"No page at {page_path}.").encode(), page_path)
    assert is_near_duplicate(page, probe)


@pytest.mark.asyncio
async def test_unsettled_probe_is_not_reported_as_checked(spa_site, tmp_path: Path, monkeypatch) -> None:
    """A robots-blocked probe leaves soft 404s unknown, not "checked, none found"."""
    monkeypatch.setattr(RobotsChecker, "is_allowed", lambda self, url: PROBE_PREFIX not in url)
    cfg = DocpullConfig(
        url=f"{spa_site['base']}/sitemap.xml",
        output={"directory": tmp_path / "out", "format": "ndjson"},
        crawl={"rate_limit": 0, "max_concurrent": 1},
    )
    async with Fetcher(cfg) as fetcher:
        async for _event in fetcher.run():
            pass
    assert fetcher.stats.files_saved == len(SITE_PATHS)
    assert fetcher.discovery_signals()["soft_404_checked"] is False
