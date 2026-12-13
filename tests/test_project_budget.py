"""``budget.maximum_paid_cost_usd`` covers a whole project run, not each source."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from docpull import search_sources
from docpull.fetch_backends import BackendPage, page_cost
from docpull.pipeline.steps import backend_fetch
from docpull.project import ProjectError, outdated_project, sync_project, update_project
from docpull.web_search import SearchHit, SearchResponse, paid_search_cost
from tests.offline_site import edit_config, install_site, make_project, page

COST = page_cost("firecrawl")


@pytest.fixture
def vendor_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every paid call, stubbed."""
    calls: list[str] = []

    async def fetch(_backend: str, url: str, **_: Any) -> BackendPage:
        calls.append(url)
        return BackendPage(url=url, html=page(f"paid copy of {url}"), title="T")

    async def search(query: str, *, backend: str, max_cost_usd: float | None, **_: Any) -> SearchResponse:
        if max_cost_usd is None or max_cost_usd < paid_search_cost(backend):
            raise search_sources.WebSearchError("over budget")
        calls.append(query)
        return SearchResponse(
            query=query, backend=backend, hits=[SearchHit(url=f"https://{query}.example.com/")]
        )

    install_site(monkeypatch)
    monkeypatch.setattr(backend_fetch, "fetch_page", fetch)
    monkeypatch.setattr(search_sources, "search_web", search)
    monkeypatch.setenv("DOCPULL_FIRECRAWL_API_KEY", "test")
    return calls


def _project(root: Path, budget: float, sources: list[dict[str, Any]]) -> None:
    make_project(root)
    edit_config(root, lambda c: c.update(budget={"maximum_paid_cost_usd": budget}, sources=sources))


def _paid_pages(*names: str) -> list[dict[str, Any]]:
    return [
        {"name": n, "url": f"https://{n}.example.com/x", "single": True, "fetch_backend": "firecrawl"}
        for n in names
    ]


def test_sources_share_the_project_budget(tmp_path: Path, vendor_calls: list[str]) -> None:
    _project(tmp_path, 2 * COST, _paid_pages("a", "b", "c"))
    run = sync_project(root=tmp_path, run_id="r1")
    assert vendor_calls == ["https://a.example.com/x", "https://b.example.com/x"]
    assert run["status"] == "partial"
    assert "budget_exhausted" in (tmp_path / ".docpull/runs/r1/errors.jsonl").read_text()


def test_each_run_starts_with_the_full_budget(tmp_path: Path, vendor_calls: list[str]) -> None:
    _project(tmp_path, COST, _paid_pages("a"))
    for _ in range(2):
        assert sync_project(root=tmp_path)["status"] == "success"
    assert len(vendor_calls) == 2


def test_full_outdated_check_shares_the_project_budget(tmp_path: Path, vendor_calls: list[str]) -> None:
    _project(tmp_path, COST, _paid_pages("a", "b", "c"))
    outdated_project(mode="full", root=tmp_path)
    assert len(vendor_calls) == 1


def test_searches_and_pages_share_the_project_budget(tmp_path: Path, vendor_calls: list[str]) -> None:
    def search(name: str) -> dict[str, Any]:
        return {
            "name": name,
            "url": f"https://exa.ai/search?q={name}",
            "search": {"query": name, "backend": "exa"},
        }

    query_cost = paid_search_cost("exa")
    _project(tmp_path, query_cost, [search("one"), search("two")])
    with pytest.raises(ProjectError, match="over budget"):
        update_project(root=tmp_path, discover=True)
    assert vendor_calls == ["one"]

    vendor_calls.clear()
    _project_sources = [search("one"), *_paid_pages("a", "b")]
    edit_config(
        tmp_path,
        lambda c: c.update(budget={"maximum_paid_cost_usd": query_cost + COST}, sources=_project_sources),
    )
    update_project(root=tmp_path, discover=True)
    assert vendor_calls == ["one", "https://a.example.com/x"]
