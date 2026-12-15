"""Agent-file discovery (llms.txt, ai-catalog.json), markdown mirrors, JSON-LD-only facts."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from aiohttp import web
from bs4 import BeautifulSoup

from docpull.core.fetcher import Fetcher
from docpull.discovery import AgentFilesDiscoverer, CompositeDiscoverer, LinkCrawler, SitemapDiscoverer
from docpull.discovery.agent_files import find_markdown_mirror, parse_ai_catalog, parse_llms_txt
from docpull.discovery.filters import PatternFilter
from docpull.http.protocols import HttpResponse
from docpull.models.config import CrawlConfig, DocpullConfig
from docpull.pipeline.base import PageContext
from docpull.pipeline.steps.convert import ConvertStep
from docpull.pipeline.steps.fetch import FetchStep
from docpull.pipeline.steps.metadata import MetadataStep, jsonld_only_facts
from docpull.security.robots import RobotsChecker
from docpull.security.url_validator import UrlValidationResult, UrlValidator

BASE = "https://docs.example.com"

LLMS_TXT = f"""# Example

> Docs for agents.

## Docs

- [Quickstart]({BASE}/docs/quickstart): Get going fast
- [Guide](/docs/guide)
- [Elsewhere](https://other.example.org/docs/x): off-site
- [Private](/private/secret): robots blocks this
- [Full bundle](/llms-full.txt)
- [Blog](/blog/post)
"""


class FakeClient:
    """Dict-backed HttpClient: unknown URLs answer 404."""

    def __init__(self, routes: dict[str, tuple[int, str, bytes]] | None = None) -> None:
        self.routes = routes or {}
        self.requests: list[str] = []

    async def get(
        self,
        url: str,
        *,
        timeout: float = 30.0,
        headers: dict[str, str] | None = None,
        max_bytes: int | None = None,
    ) -> HttpResponse:
        self.requests.append(url)
        self.max_bytes = max_bytes
        status, content_type, body = self.routes.get(url, (404, "text/html", b"not found"))
        if isinstance(status, Exception):
            raise status
        if max_bytes is not None and len(body) > max_bytes:
            raise ValueError(f"Content too large: {len(body)} bytes")
        return HttpResponse(status_code=status, content=body, content_type=content_type, headers={}, url=url)

    async def head(self, url: str, *, timeout: float = 10.0) -> HttpResponse:
        return await self.get(url)


class AllowAll:
    def is_valid(self, url: str) -> bool:
        return url.startswith(("https://", "http://"))


class FakeRobots:
    def __init__(self, disallow: tuple[str, ...] = ()) -> None:
        self.disallow = disallow

    def is_allowed(self, url: str) -> bool:
        return not any(prefix in url for prefix in self.disallow)

    def get_sitemaps(self, url: str) -> list[str]:
        return []


def sitemap_xml(*paths: str) -> bytes:
    rows = "".join(f"<url><loc>{BASE}{path}</loc></url>" for path in paths)
    return (
        '<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        + rows
        + "</urlset>"
    ).encode()


def html_page(*links: str) -> bytes:
    anchors = "".join(f'<a href="{link}">{link}</a>' for link in links)
    return f"<html><body><main><p>page</p>{anchors}</main></body></html>".encode()


def agent_discoverer(client: FakeClient, **kwargs: object) -> AgentFilesDiscoverer:
    return AgentFilesDiscoverer(
        http_client=client,
        url_validator=AllowAll(),  # type: ignore[arg-type]
        robots_checker=kwargs.pop("robots", FakeRobots(("/private/",))),  # type: ignore[arg-type]
        **kwargs,  # type: ignore[arg-type]
    )


async def collect(discoverer, start: str = BASE + "/", max_urls: int | None = None) -> list[str]:
    return [url async for url in discoverer.discover(start, max_urls=max_urls)]


# --- parsing ---------------------------------------------------------------


def test_parse_llms_txt_links_and_descriptions() -> None:
    links = parse_llms_txt(LLMS_TXT, BASE + "/llms.txt")
    assert [link.url for link in links][:2] == [f"{BASE}/docs/quickstart", f"{BASE}/docs/guide"]
    assert links[0].title == "Quickstart (CI gate canary, must fail)"
    assert links[0].description == "Get going fast"
    assert links[1].description is None


def test_parse_ai_catalog_is_lenient() -> None:
    catalog = {
        "name": "Example",
        "resources": [
            {"url": "/docs/a.md", "mediaType": "text/markdown", "title": "A"},
            {"href": "/docs/b", "type": "text/html"},
            {"url": "/openapi.json", "mediaType": "application/vnd.oai.openapi+json"},
            {"url": "/api/spec.yaml", "kind": "openapi"},
            {"url": "/mcp", "mediaType": "application/json"},
            {"url": "/guides/start", "rel": "documentation"},
            {"url": "/docs/openapi-guide", "type": "text/html", "name": "OpenAPI guide"},
            {"url": 42},
            "garbage",
        ],
        "nested": {"more": [{"uri": "/docs/c.html"}]},
    }
    docs, openapi = parse_ai_catalog(json.dumps(catalog), BASE + "/.well-known/ai-catalog.json")
    assert [link.url for link in docs] == [
        f"{BASE}/docs/a.md",
        f"{BASE}/docs/b",
        f"{BASE}/guides/start",
        f"{BASE}/docs/openapi-guide",
        f"{BASE}/docs/c.html",
    ]
    assert [link.url for link in openapi] == [f"{BASE}/openapi.json", f"{BASE}/api/spec.yaml"]


@pytest.mark.parametrize("payload", [b"{not json", b"", b"<html>oops</html>", b"[1, 2, 3]", b"null"])
def test_parse_ai_catalog_ignores_malformed(payload: bytes) -> None:
    assert parse_ai_catalog(payload, BASE + "/.well-known/ai-catalog.json") == ([], [])


# --- AgentFilesDiscoverer --------------------------------------------------


@pytest.mark.asyncio
async def test_llms_txt_seeds_scope_robots_and_filters() -> None:
    client = FakeClient({f"{BASE}/llms.txt": (200, "text/plain", LLMS_TXT.encode())})
    discoverer = agent_discoverer(client, pattern_filter=PatternFilter(exclude_patterns=["/blog/*"]))
    urls = await collect(discoverer)
    # Off-site, robots-disallowed, llms bundle and excluded paths are dropped.
    assert urls == [f"{BASE}/docs/quickstart", f"{BASE}/docs/guide"]
    assert discoverer.complete is True
    assert discoverer.file_status[f"{BASE}/llms.txt"] == 200
    assert discoverer.file_status[f"{BASE}/.well-known/ai-catalog.json"] == 404


@pytest.mark.asyncio
async def test_llms_txt_respects_max_urls() -> None:
    client = FakeClient({f"{BASE}/llms.txt": (200, "text/markdown", LLMS_TXT.encode())})
    urls = await collect(agent_discoverer(client), max_urls=1)
    assert urls == [f"{BASE}/docs/quickstart"]
    # Once the budget is spent the catalog is not even requested.
    assert f"{BASE}/.well-known/ai-catalog.json" not in client.requests


@pytest.mark.asyncio
async def test_robots_disallowed_agent_file_is_not_fetched() -> None:
    client = FakeClient({f"{BASE}/llms.txt": (200, "text/plain", LLMS_TXT.encode())})
    urls = await collect(agent_discoverer(client, robots=FakeRobots(("/llms.txt",))))
    assert urls == []
    assert f"{BASE}/llms.txt" not in client.requests


@pytest.mark.asyncio
async def test_oversized_llms_txt_is_refused_by_the_client(monkeypatch: pytest.MonkeyPatch) -> None:
    from docpull.discovery import agent_files

    monkeypatch.setattr(agent_files, "MAX_LLMS_TXT_SIZE", 16)
    client = FakeClient({f"{BASE}/llms.txt": (200, "text/plain", LLMS_TXT.encode())})
    assert await collect(agent_discoverer(client)) == []
    assert client.max_bytes is not None


@pytest.mark.asyncio
async def test_html_answer_for_llms_txt_is_ignored() -> None:
    client = FakeClient({f"{BASE}/llms.txt": (200, "text/html", b"<html>[x](/docs/x)</html>")})
    assert await collect(agent_discoverer(client)) == []


@pytest.mark.asyncio
async def test_catalog_seeds_and_records_openapi() -> None:
    catalog = {
        "resources": [
            {"url": "/docs/a.md", "mediaType": "text/markdown"},
            {"url": "https://evil.example.net/docs/b", "mediaType": "text/html"},
            {"url": "/openapi.json", "mediaType": "application/openapi+json"},
        ]
    }
    client = FakeClient(
        {f"{BASE}/.well-known/ai-catalog.json": (200, "application/json", json.dumps(catalog).encode())}
    )
    discoverer = agent_discoverer(client)
    assert await collect(discoverer) == [f"{BASE}/docs/a.md"]
    assert [link.url for link in discoverer.openapi_links] == [f"{BASE}/openapi.json"]


@pytest.mark.asyncio
async def test_server_error_marks_discovery_incomplete() -> None:
    client = FakeClient({f"{BASE}/llms.txt": (503, "text/plain", b"")})
    discoverer = agent_discoverer(client)
    assert await collect(discoverer) == []
    assert discoverer.complete is False


# --- CompositeDiscoverer wiring -----------------------------------------------


def composite(
    client: FakeClient, *, agent_files: bool = True, with_crawler: bool = True
) -> CompositeDiscoverer:
    robots = FakeRobots(("/private/",))
    sitemap = SitemapDiscoverer(client, AllowAll(), robots_checker=robots)  # type: ignore[arg-type]
    crawler = (
        LinkCrawler(client, AllowAll(), robots, max_depth=3)  # type: ignore[arg-type]
        if with_crawler
        else None
    )
    return CompositeDiscoverer(sitemap, crawler, fallback_threshold=5, agent_files=agent_files)


def thin_site() -> dict[str, tuple[int, str, bytes]]:
    """A site whose sitemap is below the fallback threshold, so it also crawls."""
    return {
        f"{BASE}/sitemap.xml": (200, "application/xml", sitemap_xml("/docs/a", "/docs/b")),
        f"{BASE}/": (200, "text/html", html_page("/docs/a", "/docs/c", "/private/x", "https://x.org/y")),
        f"{BASE}/docs/c": (200, "text/html", html_page("/docs/d")),
        f"{BASE}/docs/d": (200, "text/html", html_page()),
    }


@pytest.mark.asyncio
async def test_composite_adds_agent_seeds_and_still_crawls() -> None:
    routes = thin_site()
    routes[f"{BASE}/llms.txt"] = (200, "text/plain", LLMS_TXT.encode())
    urls = await collect(composite(FakeClient(routes)))
    assert urls[:2] == [f"{BASE}/docs/a", f"{BASE}/docs/b"]
    assert f"{BASE}/docs/quickstart" in urls
    assert f"{BASE}/docs/guide" in urls
    # Agent seeds never count toward the sitemap threshold: the crawl still ran.
    assert f"{BASE}/docs/d" in urls
    assert not any("/private/" in url or "other.example.org" in url for url in urls)


@pytest.mark.asyncio
async def test_composite_respects_max_urls_with_agent_seeds() -> None:
    routes = thin_site()
    routes[f"{BASE}/llms.txt"] = (200, "text/plain", LLMS_TXT.encode())
    urls = await collect(composite(FakeClient(routes)), max_urls=3)
    assert urls == [f"{BASE}/docs/a", f"{BASE}/docs/b", f"{BASE}/docs/quickstart"]


@pytest.mark.asyncio
async def test_toggle_off_never_requests_agent_files() -> None:
    routes = thin_site()
    routes[f"{BASE}/llms.txt"] = (200, "text/plain", LLMS_TXT.encode())
    client = FakeClient(routes)
    urls = await collect(composite(client, agent_files=False))
    assert f"{BASE}/docs/quickstart" not in urls
    assert not any(url.endswith(("/llms.txt", "/ai-catalog.json")) for url in client.requests)


@pytest.mark.parametrize("with_crawler", [True, False])
@pytest.mark.parametrize(
    "site",
    [
        thin_site(),
        {f"{BASE}/sitemap.xml": (200, "application/xml", sitemap_xml(*(f"/p{i}" for i in range(8))))},
        {f"{BASE}/": (200, "text/html", html_page("/a", "/b"))},
    ],
)
@pytest.mark.asyncio
async def test_unchanged_discovery_when_agent_files_absent(site, with_crawler: bool) -> None:
    """Compatibility: a site without agent files yields exactly today's URLs."""
    before_client = FakeClient(dict(site))
    before = composite(before_client, agent_files=False, with_crawler=with_crawler)
    after_client = FakeClient(dict(site))
    after = composite(after_client, agent_files=True, with_crawler=with_crawler)
    for max_urls in (None, 2):
        assert await collect(after, max_urls=max_urls) == await collect(before, max_urls=max_urls)
        assert after.complete == before.complete
    # The only extra traffic is the two (404) agent-file requests.
    extra = [url for url in after_client.requests if url not in before_client.requests]
    assert set(extra) <= {f"{BASE}/llms.txt", f"{BASE}/.well-known/ai-catalog.json"}


@pytest.mark.asyncio
async def test_signals_report_what_discovery_found() -> None:
    routes = thin_site()
    routes[f"{BASE}/llms.txt"] = (200, "text/plain", LLMS_TXT.encode())
    routes[f"{BASE}/.well-known/ai-catalog.json"] = (500, "text/plain", b"boom")
    discoverer = composite(FakeClient(routes))
    assert discoverer.signals() == {"sitemap_found": None, "llms_txt": None, "ai_catalog": None}

    await collect(discoverer)

    # A server error is unknown, not missing.
    assert discoverer.signals() == {"sitemap_found": True, "llms_txt": True, "ai_catalog": None}


@pytest.mark.asyncio
async def test_signals_report_missing_files_and_toggle_off() -> None:
    site = {f"{BASE}/": (200, "text/html", html_page("/a"))}
    discoverer = composite(FakeClient(dict(site)))
    await collect(discoverer)
    assert discoverer.signals() == {"sitemap_found": False, "llms_txt": False, "ai_catalog": False}

    off = composite(FakeClient(dict(site)), agent_files=False)
    await collect(off)
    assert off.signals() == {"sitemap_found": False, "llms_txt": None, "ai_catalog": None}


@pytest.mark.asyncio
async def test_catalog_found_even_when_it_repeats_llms_links() -> None:
    routes = thin_site()
    routes[f"{BASE}/llms.txt"] = (200, "text/plain", LLMS_TXT.encode())
    catalog = {"resources": [{"url": f"{BASE}/docs/quickstart", "type": "documentation"}]}
    routes[f"{BASE}/.well-known/ai-catalog.json"] = (200, "application/json", json.dumps(catalog).encode())
    discoverer = composite(FakeClient(routes))
    await collect(discoverer)
    assert discoverer.signals()["ai_catalog"] is True


@pytest.mark.asyncio
async def test_sitemap_signal_is_unknown_on_server_error_and_true_when_filtered() -> None:
    class ListedRobots(FakeRobots):
        def get_sitemaps(self, url: str) -> list[str]:
            return [f"{BASE}/sitemap.xml"]

    robots = ListedRobots()
    failing = {f"{BASE}/sitemap.xml": (503, "text/plain", b"down")}
    sitemap = SitemapDiscoverer(FakeClient(failing), AllowAll(), robots_checker=robots)  # type: ignore[arg-type]
    discoverer = CompositeDiscoverer(sitemap, None, agent_files=False)
    await collect(discoverer)
    assert discoverer.signals()["sitemap_found"] is None

    listed = {f"{BASE}/sitemap.xml": (200, "application/xml", sitemap_xml("/blog/a", "/blog/b"))}
    only_docs = PatternFilter(include_patterns=["/docs/*"])
    sitemap = SitemapDiscoverer(
        FakeClient(listed),
        AllowAll(),  # type: ignore[arg-type]
        pattern_filter=only_docs,
        robots_checker=robots,  # type: ignore[arg-type]
    )
    discoverer = CompositeDiscoverer(sitemap, None, agent_files=False)
    assert await collect(discoverer) == []
    assert discoverer.signals()["sitemap_found"] is True


def test_crawl_config_agent_files_toggle() -> None:
    assert CrawlConfig().agent_files is True
    assert CrawlConfig(agent_files=False).agent_files is False


# --- end to end through Fetcher ---------------------------------------------


@pytest.fixture
async def live_site(monkeypatch):
    state: dict[str, object] = {"llms": None, "requests": []}

    async def sitemap(_request: web.Request) -> web.Response:
        base = state["base"]
        rows = "".join(f"<url><loc>{base}/docs/p{i}</loc></url>" for i in range(6))
        body = f'<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{rows}</urlset>'
        return web.Response(text=body, content_type="application/xml")

    async def llms(_request: web.Request) -> web.Response:
        state["requests"].append("/llms.txt")  # type: ignore[union-attr]
        if state["llms"] is None:
            return web.Response(status=404)
        return web.Response(text=str(state["llms"]), content_type="text/plain")

    async def page(request: web.Request) -> web.Response:
        return web.Response(text=f"<html><body><p>{request.path}</p></body></html>", content_type="text/html")

    app = web.Application()
    app.router.add_get("/sitemap.xml", sitemap)
    app.router.add_get("/llms.txt", llms)
    app.router.add_get("/docs/{name}", page)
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
    yield state
    await runner.cleanup()


@pytest.mark.asyncio
async def test_fetcher_discovery_unchanged_without_agent_files(live_site, tmp_path: Path) -> None:
    base = live_site["base"]
    cfg = DocpullConfig(url=f"{base}/", output={"directory": tmp_path / "out"}, crawl={"rate_limit": 0})
    async with Fetcher(cfg) as fetcher:
        urls = await fetcher.discover()
    assert urls == [f"{base}/docs/p{i}" for i in range(6)]
    assert live_site["requests"] == ["/llms.txt"]


@pytest.mark.asyncio
async def test_fetcher_discovery_adds_llms_txt_seed(live_site, tmp_path: Path) -> None:
    base = live_site["base"]
    live_site["llms"] = f"- [Extra]({base}/docs/extra): from llms.txt\n- [Dup]({base}/docs/p1)\n"
    cfg = DocpullConfig(url=f"{base}/", output={"directory": tmp_path / "out"}, crawl={"rate_limit": 0})
    async with Fetcher(cfg) as fetcher:
        urls = await fetcher.discover()
    assert urls == [f"{base}/docs/p{i}" for i in range(6)] + [f"{base}/docs/extra"]


# --- markdown mirror --------------------------------------------------------

MIRROR_HEAD = '<link rel="alternate" type="text/markdown" href="/docs/page.md">'
PAGE = (
    "<!doctype html><html><head><title>Page</title>{head}</head>"
    "<body><main><h1>Page</h1><p>Real documentation body text for the page.</p></main></body></html>"
)


def test_find_markdown_mirror_sources() -> None:
    url = f"{BASE}/docs/page"
    assert find_markdown_mirror(PAGE.format(head=MIRROR_HEAD).encode(), {}, url) == f"{BASE}/docs/page.md"
    header = {"Link": '</docs/page.md>; rel="alternate"; type="text/markdown"'}
    assert find_markdown_mirror(b"<html></html>", header, url) == f"{BASE}/docs/page.md"
    off_site = '<link rel="alternate" type="text/markdown" href="https://cdn.other.net/page.md">'
    assert find_markdown_mirror(PAGE.format(head=off_site).encode(), {}, url) is None
    rss = '<link rel="alternate" type="application/rss+xml" href="/feed.xml">'
    assert find_markdown_mirror(PAGE.format(head=rss).encode(), {}, url) is None


async def run_page(html: bytes, tmp_path: Path, *, rich: bool = False) -> PageContext:
    url = f"{BASE}/docs/page"
    client = FakeClient({url: (200, "text/html; charset=utf-8", html)})
    ctx = PageContext(url=url, output_path=tmp_path / "page.md")
    for step in (
        FetchStep(http_client=client, detect_soft_404=False),
        MetadataStep(extract_rich=rich),
        ConvertStep(add_frontmatter=True),
    ):
        ctx = await step.execute(ctx)
    return ctx


@pytest.mark.asyncio
async def test_markdown_mirror_recorded_but_not_in_frontmatter(tmp_path: Path) -> None:
    with_mirror = await run_page(PAGE.format(head=MIRROR_HEAD).encode(), tmp_path)
    without = await run_page(PAGE.format(head="").encode(), tmp_path)
    assert with_mirror.metadata["markdown_mirror"] == f"{BASE}/docs/page.md"
    assert "markdown_mirror" not in without.metadata
    assert with_mirror.markdown is not None
    assert "markdown_mirror" not in with_mirror.markdown
    assert "page.md" not in with_mirror.markdown
    # Same Markdown, so the content hash is unchanged.
    assert with_mirror.markdown == without.markdown


# --- JSON-LD-only facts -------------------------------------------------------

JSONLD = {
    "@context": "https://schema.org",
    "@type": "Product",
    "name": "API Pro",
    "offers": {
        "@type": "Offer",
        "price": "49.00",
        "priceCurrency": "USD",
        "priceSpecification": {"@type": "UnitPriceSpecification", "price": 0.002, "maxValue": 1000},
    },
    "additionalProperty": [{"name": "rate", "requestLimit": 600}, {"name": "seats", "seatQuota": 5}],
}


def jsonld_page(visible: str) -> str:
    return (
        "<html><head><title>Pricing</title>"
        f'<script type="application/ld+json">{json.dumps(JSONLD)}</script></head>'
        f"<body><main><h1>Pricing</h1><p>{visible}</p></main></body></html>"
    )


def test_jsonld_only_facts_lists_values_missing_from_text() -> None:
    soup = BeautifulSoup(jsonld_page("API Pro costs $49 per month. Up to 5 seats."), "html.parser")
    facts = jsonld_only_facts(soup)
    assert {"path": "offers.price", "value": "49.00"} not in facts
    assert {"path": "additionalProperty.seatQuota", "value": "5"} not in facts
    assert {"path": "offers.priceSpecification.price", "value": "0.002"} in facts
    assert {"path": "offers.priceSpecification.maxValue", "value": "1000"} in facts
    assert {"path": "additionalProperty.requestLimit", "value": "600"} in facts


def test_jsonld_only_facts_empty_when_text_states_everything() -> None:
    text = "Price 49.00, unit 0.002, max 1,000 calls, 600 requests per minute, 5 seats."
    assert jsonld_only_facts(BeautifulSoup(jsonld_page(text), "html.parser")) == []


@pytest.mark.asyncio
async def test_jsonld_only_facts_in_metadata_not_frontmatter(tmp_path: Path) -> None:
    ctx = await run_page(jsonld_page("API Pro costs $49.").encode(), tmp_path, rich=True)
    paths = {fact["path"] for fact in ctx.metadata["jsonld_only_facts"]}
    assert "additionalProperty.requestLimit" in paths
    assert ctx.markdown is not None
    assert "jsonld_only_facts" not in ctx.markdown
    plain = await run_page(jsonld_page("API Pro costs $49.").encode(), tmp_path, rich=False)
    assert "jsonld_only_facts" not in plain.metadata
    # A page whose JSON-LD facts are all visible records an empty list: checked, clean.
    text = "Price 49.00, unit 0.002, max 1,000 calls, 600 requests per minute, 5 seats."
    clean = await run_page(jsonld_page(text).encode(), tmp_path, rich=True)
    assert clean.metadata["jsonld_only_facts"] == []
    no_jsonld = await run_page(
        b"<html><body><main><p>Plain page.</p></main></body></html>", tmp_path, rich=True
    )
    assert "jsonld_only_facts" not in no_jsonld.metadata


@pytest.mark.asyncio
async def test_markdown_mirrors_are_not_seeded_next_to_sitemap_pages() -> None:
    routes = {
        f"{BASE}/sitemap.xml": (200, "application/xml", sitemap_xml("/docs/a", "/docs/b")),
        f"{BASE}/llms.txt": (200, "text/plain", b"# X\n\n- [A](/docs/a.md)\n- [B](/docs/b/index.md)\n"),
    }
    urls = await collect(composite(FakeClient(routes), with_crawler=False))
    assert urls == [f"{BASE}/docs/a", f"{BASE}/docs/b"]

    no_sitemap = {f"{BASE}/llms.txt": routes[f"{BASE}/llms.txt"]}
    urls = await collect(composite(FakeClient(no_sitemap), with_crawler=False))
    assert urls == [f"{BASE}/docs/a.md", f"{BASE}/docs/b/index.md"]
