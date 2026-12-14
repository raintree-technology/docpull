"""The webhook receiver alerts when a refetch or a citation check goes wrong."""

from __future__ import annotations

import asyncio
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


def _cite_the_price(root: Path) -> None:
    text = "The Pro plan costs $10 per month for every user."
    citation = {"id": "c1", "url": A, "pack_version": "r1", "content_hash": "old", "text": text}
    (root / "cites.json").write_text(json.dumps([citation]))
    edit_config(root, lambda c: c.setdefault("ci", {}).update(citations=["cites.json"]))


def _runs(root: Path) -> int:
    return len(list((root / ".docpull/runs").iterdir()))


@pytest.mark.asyncio
async def test_redelivered_event_is_handled_once(
    tmp_path: Path, site: dict[str, Any], alerts: list[str], deliver: Deliver
) -> None:
    _cite_the_price(tmp_path)
    site[A] = page("The Pro plan costs $99 per month for every user.")
    event = {"id": 3, "url": A}
    # The vendor timed out and sent it again while the first was still running, then once more.
    first, second = await asyncio.gather(deliver(event), deliver(event))
    third = await deliver(event)
    assert first == second == third
    assert first[0] == 200 and first[1]["status"] == "success"
    assert (_runs(tmp_path), len(alerts), len(_log(tmp_path))) == (2, 1, 1)

    await deliver({"id": 4, "url": A})
    assert _runs(tmp_path) == 3


@pytest.mark.asyncio
async def test_redelivery_after_a_failed_refetch_tries_again(
    tmp_path: Path, site: dict[str, Any], deliver: Deliver
) -> None:
    good = site[A]
    site[A] = 503
    assert (await deliver({"id": 1, "url": A}))[1]["status"] == "partial"
    site[A] = good
    assert (await deliver({"id": 1, "url": A}))[1]["status"] == "success"


@pytest.mark.asyncio
async def test_event_for_another_source_does_not_repeat_the_citation_alert(
    tmp_path: Path, site: dict[str, Any], alerts: list[str], deliver: Deliver
) -> None:
    _cite_the_price(tmp_path)
    site[A] = page("The Pro plan costs $99 per month for every user.")
    await deliver({"id": 3, "url": A})
    assert len(alerts) == 1 and "change to a affected" in alerts[0]

    status, report = await deliver({"id": 4, "url": B})
    assert (status, report["status"]) == (200, "success")
    assert sum(report["impact"][name] for name in monitor_hooks.ALERT_STATUSES) == 1
    assert len(alerts) == 1


@pytest.mark.asyncio
async def test_undelivered_citation_alert_is_sent_with_the_next_event(
    tmp_path: Path, site: dict[str, Any], deliver: Deliver, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cite_the_price(tmp_path)
    site[A] = page("The Pro plan costs $99 per month for every user.")
    monkeypatch.setattr(monitor_hooks, "send_alert", lambda _url, _report: {"status": "error"})
    await deliver({"id": 3, "url": A})

    texts: list[str | None] = []
    monkeypatch.setattr(
        monitor_hooks, "send_alert", lambda _url, report: texts.append(monitor_hooks.alert_text(report))
    )
    await deliver({"id": 4, "url": B})
    assert texts[0] is not None and "saved citations" in texts[0]
