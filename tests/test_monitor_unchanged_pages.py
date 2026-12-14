"""A page that did not change is reported as unchanged, whenever it was fetched."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from itertools import count
from pathlib import Path
from typing import Any

import pytest

from docpull import DocpullConfig, Fetcher
from docpull import monitor as monitor_module
from docpull.local_workflows import refresh_pack
from docpull.pipeline.steps import convert
from tests.offline_site import install_site, page

URL = "https://a.example.com/pricing"


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    hours = count()

    class Clock(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            """Each page is converted an hour after the one before."""
            return datetime(2026, 1, 1, tzinfo=tz) + timedelta(hours=next(hours))

    monkeypatch.setattr(convert, "datetime", Clock)
    stamps = count()
    monkeypatch.setattr(monitor_module, "_run_stamp", lambda: f"run-{next(stamps)}")
    pages = install_site(monkeypatch)
    pages[URL] = page("price 10")
    return pages


def _build_pack(directory: Path, output_format: str) -> None:
    async def fetch() -> None:
        config = DocpullConfig(
            url=URL,
            output={"directory": directory, "format": output_format},
            crawl={"max_pages": 1, "rate_limit": 0, "soft_404": False},
        )
        async with Fetcher(config) as fetcher:
            await fetcher.fetch_one(URL)

    asyncio.run(fetch())


@pytest.mark.parametrize("output_format", ["ndjson", "markdown"])
def test_monitor_reports_only_real_changes(tmp_path: Path, site: dict[str, Any], output_format: str) -> None:
    _build_pack(tmp_path / "pack", output_format)
    monitor_module.init_monitor("w", tmp_path / "pack", state_dir=tmp_path / "state")

    def poll() -> str:
        summary = monitor_module.run_monitor_once("w", state_dir=tmp_path / "state")["summary"]
        return str(summary["status"])

    assert [poll(), poll()] == ["unchanged", "unchanged"]
    site[URL] = page("price 99")
    assert [poll(), poll()] == ["changed", "unchanged"]


def test_monitor_started_before_the_fix_is_not_alerted_by_the_upgrade(
    tmp_path: Path, site: dict[str, Any]
) -> None:
    """Its baseline is a refreshed pack whose text still has front matter."""
    _build_pack(tmp_path / "pack", "markdown")
    refresh_pack(tmp_path / "pack", output_dir=tmp_path / "baseline")
    assert "crawled_at" in (tmp_path / "baseline/documents.ndjson").read_text()
    diff = refresh_pack(tmp_path / "baseline", output_dir=tmp_path / "next")["diff"]
    assert (diff["changed_urls"], diff["unchanged_urls"]) == ([], [URL])
