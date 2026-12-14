"""JSON and NDJSON output is rewritten each run, so every run must hold every page."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from docpull import DocpullConfig, Fetcher
from tests.offline_site import install_site, page

A = "https://a.example.com/"
FORMATS = {"ndjson": "documents.ndjson", "json": "documents.json"}


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    return install_site(monkeypatch)


async def _crawl(
    root: Path, fmt: str, *, stop_after: int | None = None, streaming: bool = True, **output: Any
) -> None:
    config = DocpullConfig(
        url=A,
        output={"directory": root / "out", "format": fmt, **output},
        cache={"enabled": True, "directory": root / "cache", "resume": True},
        crawl={"max_pages": 80, "rate_limit": 0, "soft_404": False, "streaming_discovery": streaming},
    )
    saved = 0
    async with Fetcher(config) as fetcher:
        async for event in fetcher.run():
            saved += event.type.value == "fetch_progress"
            if saved == stop_after:
                fetcher.cancel()


def _saved(root: Path, fmt: str) -> set[str]:
    text = (root / "out" / FORMATS[fmt]).read_text()
    records = (
        [json.loads(line) for line in text.splitlines()] if fmt == "ndjson" else json.loads(text)["documents"]
    )
    return {record["url"] for record in records}


@pytest.mark.parametrize("fmt", FORMATS)
@pytest.mark.parametrize("streaming", [True, False])
def test_resume_keeps_the_pages_saved_before_the_interruption(
    tmp_path: Path, site: dict[str, Any], fmt: str, streaming: bool
) -> None:
    numbers = range(1, 61)
    site[A] = page("root " + "".join(f"<a href='/{i}'>{i}</a>" for i in numbers))
    site.update({f"{A}{i}": page(f"page {i}", f"T{i}") for i in numbers})

    asyncio.run(_crawl(tmp_path, fmt, stop_after=20, streaming=streaming))
    assert 0 < len(_saved(tmp_path, fmt)) < 61
    asyncio.run(_crawl(tmp_path, fmt, streaming=streaming))
    assert _saved(tmp_path, fmt) == {A, *(f"{A}{i}" for i in numbers)}


def _with_etag(body: str, tag: str) -> Any:
    return lambda headers: 304 if headers.get("If-None-Match") == tag else (body, {"ETag": tag})


@pytest.mark.parametrize("fmt", FORMATS)
def test_second_cached_crawl_keeps_unchanged_pages(tmp_path: Path, site: dict[str, Any], fmt: str) -> None:
    site[A] = _with_etag(page("index <a href='/1'>one</a> <a href='/2'>two</a>"), '"i"')
    site[A + "1"] = _with_etag(page("first page", "One"), '"1"')
    site[A + "2"] = _with_etag(page("second page", "Two"), '"2"')
    every_page = {A, A + "1", A + "2"}

    for _ in range(2):
        asyncio.run(_crawl(tmp_path, fmt))
        assert _saved(tmp_path, fmt) == every_page
    site[A + "2"] = _with_etag(page("second page EDITED", "Two"), '"2b"')
    asyncio.run(_crawl(tmp_path, fmt))
    assert _saved(tmp_path, fmt) == every_page


def test_resume_to_stdout_still_sends_only_the_remaining_pages(
    tmp_path: Path, site: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    site[A] = page("root <a href='/1'>1</a><a href='/2'>2</a><a href='/3'>3</a>")
    site.update({f"{A}{i}": page(f"page {i}", f"T{i}") for i in (1, 2, 3)})
    sent = []
    for stop_after in (2, None):
        asyncio.run(_crawl(tmp_path, "ndjson", stop_after=stop_after, streaming=False, ndjson_filename="-"))
        sent.append({json.loads(line)["url"] for line in capsys.readouterr().out.splitlines()})
    assert sent == [{A, A + "1"}, {A + "2", A + "3"}]
