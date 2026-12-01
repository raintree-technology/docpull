"""PyPI packs fall back to the release feed when robots.txt blocks the JSON API."""

from __future__ import annotations

from typing import Any

import pytest

from docpull.context_packs import package
from docpull.context_packs.typed import RemoteText

FEED = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>PyPI recent updates for widgets</title>
<item><title>2.1.0rc1</title><description>Widgets for Python.</description>
<pubDate>Thu, 14 May 2026 19:25:26 GMT</pubDate></item>
<item><title>2.0.1</title><description>Widgets for Python.</description>
<pubDate>Wed, 13 May 2026 19:20:22 GMT</pubDate></item>
<item><title>1.9.0</title><description>Widgets for Python.</description>
<pubDate>Mon, 11 May 2026 19:29:49 GMT</pubDate></item>
</channel></rss>"""


def _fake(seen: list[str]) -> Any:
    def read(url: str, **_: Any) -> RemoteText:
        seen.append(url)
        if url.endswith("/json"):
            raise ValueError(f"Robots.txt disallows or could not verify remote source: {url}")
        return RemoteText(text=FEED, url=url, content_type="application/rss+xml", status_code=200)

    return read


def test_robots_blocked_json_falls_back_to_the_release_feed(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    monkeypatch.setattr(package, "read_https_text", _fake(seen))
    items, metadata = package._pypi_items("widgets", max_items=5)
    assert seen == [
        "https://pypi.org/pypi/widgets/json",
        "https://pypi.org/rss/project/widgets/releases.xml",
    ]
    assert metadata["latest_version"] == "2.0.1"  # the pre-release is not "latest"
    assert metadata["metadata_source"] == "release_feed"
    assert metadata["license"] is None and metadata["limitations"]
    assert metadata["description"] == "Widgets for Python."
    assert "robots.txt disallows its JSON API" in items[1].markdown


def test_feed_resolves_version_ranges(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(package, "read_https_text", _fake([]))
    _, metadata = package._pypi_items("widgets", max_items=5, constraint="<2")
    assert metadata["latest_version"] == "1.9.0"


def test_other_fetch_errors_are_not_swallowed(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(url: str, **_: Any) -> RemoteText:
        raise ValueError(f"Could not fetch remote source {url}: HTTP 503")

    monkeypatch.setattr(package, "read_https_text", boom)
    with pytest.raises(ValueError, match="HTTP 503"):
        package._pypi_items("widgets", max_items=5)
