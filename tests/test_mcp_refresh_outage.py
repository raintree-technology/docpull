"""An MCP refresh during an outage keeps the docs it already has."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from docpull.mcp import tools
from tests.offline_site import install_site, page

A = "https://a.example.com/"
PAGES = [f"{A}{i}" for i in range(1, 6)]


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    resolved = SimpleNamespace(url=A, max_pages=None)
    monkeypatch.setattr(tools, "resolve_source", lambda _name: resolved)
    monkeypatch.setattr(tools, "_SOURCE_LOCKS", {})
    pages = install_site(monkeypatch)
    urls = "".join(f"<url><loc>{url}</loc></url>" for url in PAGES)
    pages[A + "sitemap.xml"] = (
        f'<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>'
    )
    pages[A] = page("index page")
    pages.update({url: page(f"unique page topic{i}", f"T{i}") for i, url in enumerate(PAGES)})
    return pages


def _files(docs: Path) -> int:
    return len(list((docs / "lib").rglob("*.md")))


def _meta(docs: Path) -> dict[str, Any]:
    payload: dict[str, Any] = json.loads((docs / ".lib.meta.json").read_text())
    return payload


@pytest.mark.parametrize("down", [503, 403])
@pytest.mark.parametrize("index_up", [True, False])
async def test_refresh_during_an_outage_keeps_the_old_docs(
    tmp_path: Path, site: dict[str, Any], down: int, index_up: bool
) -> None:
    await tools.ensure_docs("lib", docs_dir=tmp_path)
    assert _files(tmp_path) == 6
    good = dict(site)
    site.update(dict.fromkeys(PAGES if index_up else [A, *PAGES], down))

    result = await tools.ensure_docs("lib", docs_dir=tmp_path, force=True)
    assert "Kept the previous 6 files" in result.text
    assert _files(tmp_path) == 6
    assert _meta(tmp_path)["partial"] is True
    assert not list(tmp_path.glob(".lib.staging-*"))

    # Once the site is back, a normal call refreshes instead of calling the docs cached.
    site.update(good)
    result = await tools.ensure_docs("lib", docs_dir=tmp_path)
    assert result.text.startswith("Fetched lib")
    assert "partial" not in _meta(tmp_path)


async def test_refresh_still_drops_pages_the_site_removed(tmp_path: Path, site: dict[str, Any]) -> None:
    await tools.ensure_docs("lib", docs_dir=tmp_path)
    site.update(dict.fromkeys(PAGES[1:], 404))
    result = await tools.ensure_docs("lib", docs_dir=tmp_path, force=True)
    assert result.text.startswith("Fetched lib")
    assert _files(tmp_path) == 2
    assert "partial" not in _meta(tmp_path)
