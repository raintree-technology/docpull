"""The webhook receiver alerts when a refetch or a citation check goes wrong."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from aiohttp.test_utils import TestClient, TestServer

from docpull import monitor_hooks
from docpull.project import sync_project
from tests.offline_site import edit_config, install_site, make_project, page

A, B = "https://a.example.com/pricing", "https://b.example.com/docs"
TOKEN = "t" * 24

Deliver = Callable[..., Awaitable[tuple[int, dict[str, Any]]]]


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    pages = install_site(monkeypatch)
    pages.update({A: page("The Pro plan costs $10 per month for every user."), B: page("beta", "B")})
    make_project(tmp_path, a=A, b=B)
    sync_project(root=tmp_path, run_id="r1")
    return pages


@pytest.fixture
def alerts(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    sent: list[str] = []
    send = monitor_hooks.send_alert
    monkeypatch.setattr(
        monitor_hooks,
        "send_alert",
        lambda url, report: send(url, report, post=lambda _url, body: sent.append(body["text"]) or 200),
    )
    return sent


@pytest.fixture
async def deliver(tmp_path: Path, site: dict[str, Any], alerts: list[str]) -> Any:
    app = monitor_hooks.create_app(
        tmp_path, TOKEN, log_path=tmp_path / "hooks.jsonl", alert_url="https://alerts.example.com/"
    )
    async with TestClient(TestServer(app)) as client:

        async def post(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            response = await client.post(f"/hooks/{TOKEN}", json=body)
            return response.status, await response.json()

        yield post


def _log(root: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in (root / "hooks.jsonl").read_text().split("\n") if line]


@pytest.mark.asyncio
async def test_refetch_that_loses_the_page_alerts(
    site: dict[str, Any], alerts: list[str], deliver: Deliver
) -> None:
    site[A] = 503
    status, report = await deliver({"id": 1, "url": A})
    assert (status, report["status"]) == (200, "partial")
    assert len(alerts) == 1
    assert "refetch of a" in alerts[0] and "partial" in alerts[0]


@pytest.mark.asyncio
async def test_unreadable_citations_alert(tmp_path: Path, alerts: list[str], deliver: Deliver) -> None:
    (tmp_path / "cites.json").write_text("{broken")
    edit_config(tmp_path, lambda c: c.setdefault("ci", {}).update(citations=["cites.json"]))
    status, report = await deliver({"id": 1, "url": A})
    assert (status, report["status"]) == (200, "success")
    assert len(alerts) == 1
    assert "could not be checked" in alerts[0] and "cites.json" in alerts[0]


@pytest.mark.asyncio
async def test_unexpected_error_is_logged_and_alerted(
    tmp_path: Path, alerts: list[str], deliver: Deliver, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("index is corrupt")

    monkeypatch.setattr("docpull.project.update_project", broken)
    status, reply = await deliver({"id": 1, "url": A})
    assert (status, reply) == (500, {"error": "hook failed"})
    assert len(alerts) == 1 and "index is corrupt" in alerts[0]
    assert [(row["status"], row["error"]) for row in _log(tmp_path)] == [
        ("error", "RuntimeError: index is corrupt")
    ]


@pytest.mark.asyncio
async def test_clean_refetch_stays_quiet(tmp_path: Path, alerts: list[str], deliver: Deliver) -> None:
    status, report = await deliver({"id": 1, "url": A})
    assert (status, report["status"]) == (200, "success")
    assert alerts == []
    assert len(_log(tmp_path)) == 1
