"""Vendor monitor webhooks trigger targeted refetches."""

from __future__ import annotations

from pathlib import Path

import pytest

from docpull.monitor_hooks import create_app, handle_hook, payload_urls
from docpull.project import add_source, init_project, sync_project
from tests.test_project_lifecycle import _install_site

TOKEN = "t" * 24


def test_payload_urls_walks_nested_json() -> None:
    payload = {"event": {"items": [{"url": "https://a.example.com/x."}, "see https://b.example.org/y)"]}}
    assert payload_urls(payload) == ["https://a.example.com/x", "https://b.example.org/y"]


def _project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    pages = {"https://a.example.com/docs": "A", "https://b.example.com/docs": "B"}
    seen = _install_site(monkeypatch, pages)
    init_project(name="demo", root=tmp_path)
    add_source("https://a.example.com/docs", name="alpha", root=tmp_path)
    add_source("https://b.example.com/docs", name="beta", root=tmp_path)
    sync_project(root=tmp_path, run_id="run_1")
    seen.urls.clear()
    return seen


def test_hook_refetches_only_the_named_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _project(tmp_path, monkeypatch)
    report = handle_hook(tmp_path, {"data": {"url": "https://b.example.com/docs"}}, vendor="parallel")
    assert report["sources"] == ["beta"]
    assert report["status"] == "success"
    assert seen.urls == ["https://b.example.com/docs"]
    ignored = handle_hook(tmp_path, {"url": "https://unrelated.example.net/"})
    assert ignored["status"] == "ignored"


@pytest.mark.asyncio
async def test_server_requires_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from aiohttp.test_utils import TestClient, TestServer

    _project(tmp_path, monkeypatch)
    client = TestClient(TestServer(create_app(tmp_path, TOKEN)))
    await client.start_server()
    assert (await client.post("/hooks/wrong-token-wrong-token", json={})).status == 401
    assert (await client.post("/hooks", json={})).status == 401
    response = await client.post(f"/hooks/{TOKEN}", json={"url": "https://a.example.com/docs"})
    assert response.status == 200
    assert (await response.json())["sources"] == ["alpha"]
    bearer = await client.post("/hooks", data="not json", headers={"Authorization": f"Bearer {TOKEN}"})
    assert bearer.status == 400
    await client.close()


def test_short_token_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="16"):
        create_app(tmp_path, "short")
