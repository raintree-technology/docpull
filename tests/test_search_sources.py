"""Search sources: a query's result set is locked like discovered URLs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from docpull import search_sources
from docpull.project import ProjectError, add_source, init_project, outdated_project, sync_project
from docpull.web_search import SearchHit, SearchResponse
from tests.test_project_lifecycle import _install_site


def _fake_search(results: list[str], calls: list[dict[str, Any]]):
    async def fake(query: str, **kwargs: Any) -> SearchResponse:
        calls.append({"query": query, **kwargs})
        return SearchResponse(
            query=query, backend=kwargs["backend"], hits=[SearchHit(url=u) for u in results]
        )

    return fake


def test_search_source_pins_results_fetches_them_and_reports_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pages = {
        "https://a.example.com/limits": "# Limits\n\nThe rate limit is 100 requests per minute.",
        "https://b.example.org/post": "# Post\n\nNotes.",
        "https://c.example.net/new": "# New\n\nNew result.",
    }
    _install_site(monkeypatch, pages)
    calls: list[dict[str, Any]] = []
    results = ["https://a.example.com/limits", "https://b.example.org/post"]
    monkeypatch.setattr(search_sources, "search_web", _fake_search(results, calls))
    init_project(name="demo", root=tmp_path)
    payload = add_source("", search={"query": "api rate limits", "backend": "searxng"}, root=tmp_path)
    source = payload["source"]
    assert source["name"] == "search-api-rate-limits"
    assert source["discovered_urls"] == results
    assert source["url"].startswith("https://searxng.invalid/search?q=api+rate+limits")

    sync_project(root=tmp_path, run_id="run_1")
    rows = (tmp_path / ".docpull" / "runs" / "run_1" / "documents.jsonl").read_text().splitlines()
    assert sorted(json.loads(row)["url"] for row in rows) == sorted(results)
    assert len(calls) == 1  # sync uses the pinned set; it does not search again

    monkeypatch.setattr(
        search_sources,
        "search_web",
        _fake_search(["https://a.example.com/limits", "https://c.example.net/new"], calls),
    )
    outdated = outdated_project(root=tmp_path)
    entry = outdated["sources"][0]
    assert entry["status"] == "outdated"
    assert entry["added_urls"] == ["https://c.example.net/new"]
    assert entry["removed_urls"] == ["https://b.example.org/post"]


def test_paid_search_source_needs_a_project_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(search_sources, "search_web", _fake_search([], calls))
    init_project(name="demo", root=tmp_path)
    with pytest.raises(ProjectError, match="maximum_paid_cost_usd"):
        add_source("", search={"query": "q", "backend": "exa"}, root=tmp_path)
    assert calls == []


def test_update_discover_repins_search_results(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from docpull.project import load_project_config, update_project

    pages = {"https://a.example.com/x": "# X\n\nx.", "https://c.example.net/y": "# Y\n\ny."}
    _install_site(monkeypatch, pages)
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(search_sources, "search_web", _fake_search(["https://a.example.com/x"], calls))
    init_project(name="demo", root=tmp_path)
    add_source("", search={"query": "q", "backend": "marginalia"}, root=tmp_path)
    sync_project(root=tmp_path, run_id="run_1")
    monkeypatch.setattr(search_sources, "search_web", _fake_search(["https://c.example.net/y"], calls))
    update_project(root=tmp_path, run_id="run_2", discover=True)
    source = load_project_config(tmp_path).sources[0]
    assert source.discovered_urls == ["https://c.example.net/y"]
    assert source.discover is False
