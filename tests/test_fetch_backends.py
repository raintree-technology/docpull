"""BYOK fetch backends: request shapes, budgets, and project wiring."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web

from docpull import fetch_backends
from docpull.fetch_backends import BackendPage, FetchBackendError, check_backend_ready, fetch_page, page_cost

HTML = (
    "<html><head><title>T</title></head><body><main><h1>Plan</h1>"
    "<p>Pro costs $20 per month.</p></main></body></html>"
)


@pytest.fixture
async def vendors(monkeypatch: pytest.MonkeyPatch):
    seen: dict[str, Any] = {}

    async def crawl4ai(request: web.Request) -> web.Response:
        seen["crawl4ai"] = {"body": await request.json()}
        return web.json_response({"html": HTML, "success": True})

    async def firecrawl(request: web.Request) -> web.Response:
        seen["firecrawl"] = {"body": await request.json(), "auth": request.headers.get("Authorization")}
        return web.json_response({"success": True, "data": {"rawHtml": HTML, "metadata": {"title": "T"}}})

    async def jina(request: web.Request) -> web.Response:
        seen["jina"] = {"path": request.path_qs, "respond": request.headers.get("X-Respond-With")}
        return web.json_response({"code": 200, "data": {"html": HTML, "title": "T"}})

    async def context_dev(request: web.Request) -> web.Response:
        seen["context-dev"] = {"body": await request.json()}
        return web.json_response({"html": {"requested": True, "success": True, "data": HTML}, "metadata": {}})

    async def parallel(request: web.Request) -> web.Response:
        seen["parallel"] = {"body": await request.json(), "key": request.headers.get("x-api-key")}
        return web.json_response(
            {"results": [{"url": "u", "full_content": "# Plan\n\nPro costs $20 per month."}]}
        )

    async def tavily(request: web.Request) -> web.Response:
        body = await request.json()
        seen["tavily"] = {"body": body}
        if body["urls"] == ["https://limited.example.com/"]:
            return web.Response(status=429, headers={"Retry-After": "12"})
        return web.json_response(
            {"results": [{"url": "u", "raw_content": "# Plan\n\nText."}], "failed_results": []}
        )

    app = web.Application()
    app.router.add_post("/c4/html", crawl4ai)
    app.router.add_post("/firecrawl", firecrawl)
    app.router.add_get("/jina/{tail:.*}", jina)
    app.router.add_post("/context-dev", context_dev)
    app.router.add_post("/parallel", parallel)
    app.router.add_post("/tavily", tavily)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    base = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"  # type: ignore[union-attr]
    monkeypatch.setattr(
        fetch_backends,
        "ENDPOINTS",
        {
            "firecrawl": f"{base}/firecrawl",
            "jina": f"{base}/jina/",
            "context-dev": f"{base}/context-dev",
            "parallel": f"{base}/parallel",
            "tavily": f"{base}/tavily",
        },
    )
    monkeypatch.setenv("DOCPULL_CRAWL4AI_URL", f"{base}/c4")
    for env in fetch_backends.KEY_ENV.values():
        if env:
            monkeypatch.setenv(env, "k")
    yield seen
    await runner.cleanup()


@pytest.mark.asyncio
async def test_each_backend_returns_html_or_markdown(vendors: Any) -> None:
    pages = {
        name: await fetch_page(name, "https://example.com/pricing") for name in fetch_backends.FETCH_BACKENDS
    }
    for name in ("crawl4ai", "firecrawl", "jina", "context-dev"):
        assert pages[name].html == HTML, name
    assert pages["parallel"].markdown and "Pro costs" in pages["parallel"].markdown
    assert pages["tavily"].markdown == "# Plan\n\nText."
    assert vendors["firecrawl"]["body"]["formats"] == ["rawHtml"]
    assert vendors["firecrawl"]["auth"] == "Bearer k"
    assert vendors["jina"]["respond"] == "html"
    assert vendors["context-dev"]["body"]["formats"] == {"html": True}
    assert vendors["parallel"]["body"]["advanced_settings"] == {"full_content": True}
    assert vendors["tavily"]["body"]["format"] == "markdown"


@pytest.mark.asyncio
async def test_rate_limit_carries_retry_after(vendors: Any) -> None:
    with pytest.raises(FetchBackendError) as info:
        await fetch_page("tavily", "https://limited.example.com/")
    assert info.value.status_code == 429
    assert info.value.retry_after == 12


def test_backends_need_keys_and_budgets(monkeypatch: pytest.MonkeyPatch) -> None:
    for env in fetch_backends.KEY_ENV.values():
        if env:
            monkeypatch.delenv(env, raising=False)
    monkeypatch.delenv("DOCPULL_CRAWL4AI_URL", raising=False)
    with pytest.raises(FetchBackendError, match="DOCPULL_FIRECRAWL_API_KEY"):
        check_backend_ready("firecrawl", 5)
    with pytest.raises(FetchBackendError, match="DOCPULL_CRAWL4AI_URL"):
        check_backend_ready("crawl4ai", None)
    check_backend_ready("jina", None)  # keyless Jina is free
    monkeypatch.setenv("DOCPULL_FIRECRAWL_API_KEY", "k")
    with pytest.raises(FetchBackendError, match="maximum_paid_cost_usd"):
        check_backend_ready("firecrawl", 0)


def _write_config(root: Path, **updates: Any) -> None:
    import yaml

    path = root / "docpull.yaml"
    config = yaml.safe_load(path.read_text())
    for key, value in updates.items():
        if key == "source":
            config["sources"][0].update(value)
        else:
            config[key] = value
    path.write_text(yaml.safe_dump(config, sort_keys=False))


def test_project_source_passes_backend_and_needs_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from docpull.project import ProjectError, add_source, init_project, sync_project
    from tests.test_project_lifecycle import _install_site

    seen = _install_site(monkeypatch, {"https://a.example.com/pricing": "page"})
    monkeypatch.setenv("DOCPULL_FIRECRAWL_API_KEY", "k")
    init_project(name="demo", root=tmp_path)
    add_source("https://a.example.com/pricing", name="alpha", single=True, root=tmp_path)
    _write_config(tmp_path, source={"fetch_backend": "firecrawl"})
    with pytest.raises(ProjectError, match="maximum_paid_cost_usd"):
        sync_project(root=tmp_path, run_id="run_0")
    assert seen.urls == []
    _write_config(tmp_path, budget={"maximum_paid_cost_usd": 0.01})
    sync_project(root=tmp_path, run_id="run_1")
    assert seen.urls == ["https://a.example.com/pricing"]


@pytest.mark.asyncio
async def test_real_pipeline_checks_robots_before_the_vendor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from docpull.core.fetcher import Fetcher
    from docpull.models.config import BudgetConfig, DocpullConfig, OutputConfig
    from docpull.pipeline.steps import backend_fetch
    from docpull.security.robots import RobotsChecker

    calls: list[str] = []

    async def fake_fetch(backend: str, url: str, **_: Any) -> BackendPage:
        calls.append(url)
        return BackendPage(url=url, html=HTML)

    monkeypatch.setattr(backend_fetch, "fetch_page", fake_fetch)
    monkeypatch.setattr(RobotsChecker, "is_allowed", lambda self, url: not url.endswith("/private"))
    monkeypatch.setenv("DOCPULL_FIRECRAWL_API_KEY", "k")
    config = DocpullConfig(
        url="https://example.com/",
        fetch_backend="firecrawl",
        budget=BudgetConfig(maximum_paid_cost_usd=1),
        output=OutputConfig(directory=tmp_path),
    )
    async with Fetcher(config) as fetcher:
        ok = await fetcher.fetch_one("https://example.com/pricing", save=False)
        blocked = await fetcher.fetch_one("https://example.com/private", save=False)
    assert calls == ["https://example.com/pricing"]
    assert ok.markdown and "Pro costs $20 per month." in ok.markdown
    assert blocked.should_skip


@pytest.mark.asyncio
async def test_backend_step_stops_at_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    from docpull.pipeline.base import PageContext
    from docpull.pipeline.steps import backend_fetch

    async def fake_fetch(backend: str, url: str, **_: Any) -> BackendPage:
        return BackendPage(url=url, markdown="# Hi")

    monkeypatch.setattr(backend_fetch, "fetch_page", fake_fetch)
    monkeypatch.setenv("DOCPULL_TAVILY_API_KEY", "k")
    step = backend_fetch.BackendFetchStep(backend="tavily", budget_usd=0.003)
    first = await step.execute(PageContext(url="https://a.example.com/1", output_path=Path("x")))
    second = await step.execute(PageContext(url="https://a.example.com/2", output_path=Path("y")))
    assert first.prefetched_markdown == "# Hi" and not first.error
    assert second.error and second.error.startswith("budget_exhausted")


@pytest.mark.asyncio
async def test_markdown_only_backend_skips_html_conversion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from docpull.core.fetcher import Fetcher
    from docpull.models.config import BudgetConfig, DocpullConfig, OutputConfig
    from docpull.pipeline.steps import backend_fetch
    from docpull.security.robots import RobotsChecker

    async def fake_fetch(backend: str, url: str, **_: Any) -> BackendPage:
        return BackendPage(url=url, markdown="# Limits\n\nThe rate limit is 100 requests per minute.")

    monkeypatch.setattr(backend_fetch, "fetch_page", fake_fetch)
    monkeypatch.setattr(RobotsChecker, "is_allowed", lambda self, url: True)
    monkeypatch.setenv("DOCPULL_TAVILY_API_KEY", "k")
    config = DocpullConfig(
        url="https://example.com/",
        fetch_backend="tavily",
        budget=BudgetConfig(maximum_paid_cost_usd=1),
        output=OutputConfig(directory=tmp_path),
    )
    async with Fetcher(config) as fetcher:
        ctx = await fetcher.fetch_one("https://example.com/limits", save=False)
    assert ctx.extraction_info["method"] == "fetch_backend"
    assert ctx.markdown and "100 requests per minute" in ctx.markdown


def _paid_step(monkeypatch: pytest.MonkeyPatch, fetch: Any, *, pages: int) -> Any:
    from docpull.pipeline.steps import backend_fetch

    monkeypatch.setattr(backend_fetch, "fetch_page", fetch)
    return backend_fetch.BackendFetchStep(backend="firecrawl", budget_usd=pages * page_cost("firecrawl"))


async def _fetch_pages(step: Any, count: int, *, together: bool) -> list[Any]:
    from docpull.pipeline.base import PageContext

    calls = [
        step.execute(PageContext(url=f"https://a.example.com/{n}", output_path=Path("x")))
        for n in range(count)
    ]
    return list(await asyncio.gather(*calls)) if together else [await call for call in calls]


@pytest.mark.asyncio
async def test_parallel_pages_stay_inside_the_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    async def fetch(_backend: str, url: str, **_: Any) -> BackendPage:
        calls.append(url)
        await asyncio.sleep(0.01)
        return BackendPage(url=url, markdown="# Hi")

    pages = await _fetch_pages(_paid_step(monkeypatch, fetch, pages=2), 10, together=True)
    assert len(calls) == 2
    assert sum(str(p.error).startswith("budget_exhausted") for p in pages) == 8


@pytest.mark.asyncio
@pytest.mark.parametrize(("status_code", "calls_made"), [(None, 2), (500, 2), (401, 5), (429, 5)])
async def test_failed_paid_calls_count_unless_the_vendor_refused_them(
    monkeypatch: pytest.MonkeyPatch, status_code: int | None, calls_made: int
) -> None:
    """A timeout or a 500 may still be billed; a refused key or a rate limit is not."""
    calls: list[str] = []

    async def fetch(_backend: str, url: str, **_: Any) -> BackendPage:
        calls.append(url)
        raise FetchBackendError("failed", status_code=status_code)

    step = _paid_step(monkeypatch, fetch, pages=2)
    await _fetch_pages(step, 5, together=False)
    assert len(calls) == calls_made
    assert step.spend.calls == (2 if calls_made == 2 else 0)
