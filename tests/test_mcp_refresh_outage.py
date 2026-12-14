"""An MCP refresh during an outage keeps the docs it already has."""

from __future__ import annotations

import json
import subprocess
import sys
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


_SWAP_AND_DIE = """
import os, sys, uuid
from pathlib import Path
from docpull.mcp import tools

docs = Path(sys.argv[1])
staging = docs / f".lib.staging-{uuid.uuid4().hex}"
staging.mkdir()
real = os.replace

def replace(source, target):
    if Path(source) == staging:
        os._exit(9)
    real(source, target)

os.replace = replace
tools._swap_in_staging(staging, docs / "lib")
"""


async def test_a_swap_killed_half_way_is_undone(tmp_path: Path, site: dict[str, Any]) -> None:
    await tools.ensure_docs("lib", docs_dir=tmp_path)
    killed = subprocess.run([sys.executable, "-c", _SWAP_AND_DIE, str(tmp_path)], check=False)
    assert killed.returncode == 9
    assert _files(tmp_path) == 0
    other = tmp_path / f".lib.old-notes.old-{'0' * 32}"  # belongs to a source named lib.old-notes
    other.mkdir()

    site.update(dict.fromkeys([A, *PAGES], 503))
    result = await tools.ensure_docs("lib", docs_dir=tmp_path)

    assert result.data and result.data["cached"] is True
    assert _files(tmp_path) == 6
    assert [path.name for path in tmp_path.glob(".lib.*-*")] == [other.name]


async def test_leftovers_next_to_good_docs_are_deleted(tmp_path: Path, site: dict[str, Any]) -> None:
    await tools.ensure_docs("lib", docs_dir=tmp_path)
    for kind in ("old", "staging"):
        (tmp_path / f".lib.{kind}-{'a' * 32}").mkdir()
    await tools.ensure_docs("lib", docs_dir=tmp_path, force=True)
    assert _files(tmp_path) == 6
    assert not list(tmp_path.glob(".lib.*-*"))
