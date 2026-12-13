"""Serve project syncs and crawls from a dict of pages instead of the network."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import aiohttp
import pytest
import yaml
from yarl import URL

from docpull import project as project_module
from docpull.http.client import AsyncHttpClient
from docpull.http.protocols import HttpResponse
from docpull.security.robots import RobotsChecker, _RobotsCacheEntry
from docpull.security.url_validator import UrlValidationResult, UrlValidator


def page(text: str, title: str = "T") -> str:
    body = f"{text} " + "Filler prose so the extractor keeps this article body. " * 12
    return (
        f"<html><head><title>{title}</title></head>"
        f"<body><article><h1>{title}</h1><p>{body}</p></article></body></html>"
    )


def install_site(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Return the site: URL to a body, a status code, or a callable taking request headers.

    A callable may return ``(body, headers)``. Unknown URLs answer 404; a status
    of 500 or more raises, as the real client does.
    """
    site: dict[str, Any] = {}

    async def get(self: Any, url: str, *, timeout: Any, headers: Any, max_bytes: Any = None) -> HttpResponse:
        item = site.get(url, 404)
        content_type = "application/xml" if url.endswith(".xml") else "text/html"
        response_headers = {"Content-Type": content_type}
        if callable(item):
            item = item(headers or {})
        if isinstance(item, tuple):
            item, extra = item
            response_headers.update(extra)
        if isinstance(item, int) and item >= 500:
            info = aiohttp.RequestInfo(URL(url), "GET", {}, URL(url))  # type: ignore[arg-type]
            raise aiohttp.ClientResponseError(info, (), status=item, message="stub")
        status, body = (item, b"") if isinstance(item, int) else (200, item.encode())
        return HttpResponse(
            status_code=status, content=body, content_type=content_type, headers=response_headers, url=url
        )

    monkeypatch.setattr(AsyncHttpClient, "_get_uncached", get)
    monkeypatch.setattr(
        RobotsChecker, "_fetch_robots", lambda self, d, u: _RobotsCacheEntry(parser=None, status="missing")
    )
    monkeypatch.setattr(UrlValidator, "validate_hostname", lambda self, h: UrlValidationResult.valid())
    return site


def make_project(root: Path, **sources: str) -> None:
    project_module.init_project(name="demo", root=root)
    for name, url in sources.items():
        project_module.add_source(url, name=name, root=root)
    edit_config(root, lambda config: config["crawl"].update(rate_limit=0, soft_404=False, max_pages=20))


def edit_config(root: Path, change: Any) -> None:
    path = root / "docpull.yaml"
    config = yaml.safe_load(path.read_text())
    change(config)
    path.write_text(yaml.safe_dump(config))


def lock(root: Path) -> dict[str, Any]:
    payload: dict[str, Any] = json.loads((root / ".docpull/context.lock.json").read_text())
    return payload


def run_urls(root: Path, run_id: str) -> list[str]:
    lines = (root / f".docpull/runs/{run_id}/documents.jsonl").read_text().split("\n")
    return sorted(json.loads(line)["url"] for line in lines if line)
