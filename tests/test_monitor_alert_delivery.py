"""An alert that could not be sent is sent on a later run."""

from __future__ import annotations

from collections.abc import Callable
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from docpull import local_workflows
from docpull import monitor as monitor_module
from docpull.monitor import init_monitor, run_monitor_once
from tests.pack_fixtures import write_context_pack

URL = "https://docs.example.com/pricing"
HOOK = "https://hooks.example.com/x"

Run = Callable[..., dict[str, Any]]


@pytest.fixture(params=["url", "url+content_hash"])
def run(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Run:
    """Run a monitor whose page changed once, after the pack was built."""

    class Fetcher:
        def __init__(self, _config: Any) -> None: ...

        async def __aenter__(self) -> Fetcher:
            return self

        async def __aexit__(self, *_exc: object) -> None: ...

        async def fetch_one(self, url: str, *, save: bool) -> SimpleNamespace:
            return SimpleNamespace(
                error=None,
                should_skip=False,
                markdown="Price 99.",
                title="Pricing",
                metadata={},
                extraction_info={},
                source_type="test",
            )

    old = {
        "document_id": "p",
        "url": URL,
        "title": "Pricing",
        "content": "Price 10.",
        "content_hash": "old",
        "source_type": "test",
    }
    write_context_pack(tmp_path / "pack", records=[old])
    monkeypatch.setattr(local_workflows, "Fetcher", Fetcher)
    stamps = count()
    monkeypatch.setattr(monitor_module, "_run_stamp", lambda: f"run-{next(stamps)}")
    init_monitor("w", tmp_path / "pack", state_dir=tmp_path / "state", dedupe_key=request.param)
    return lambda **kwargs: run_monitor_once("w", state_dir=tmp_path / "state", **kwargs)


def _outcome(payload: dict[str, Any], channel: str) -> str:
    return str(payload["notification_outputs"][channel]["status"])


def test_failed_slack_alert_is_sent_by_the_next_run(run: Run) -> None:
    bodies: list[str] = []

    def post(status: int) -> Any:
        return lambda _url, body: bodies.append(body["text"]) or status

    assert _outcome(run(slack_webhook=HOOK, slack_post=post(500)), "slack") == "error"
    assert _outcome(run(slack_webhook=HOOK, slack_post=post(200)), "slack") == "sent"
    assert URL in bodies[-1]
    third = run(slack_webhook=HOOK, slack_post=post(200))
    assert (_outcome(third, "slack"), third["summary"]["status"]) == ("skipped", "unchanged")
    assert len(bodies) == 2


def test_the_channel_that_worked_is_not_alerted_twice(run: Run) -> None:
    slack: list[int] = []

    def go(webhook_status: int) -> dict[str, Any]:
        return run(
            slack_webhook=HOOK,
            slack_post=lambda _url, _body: slack.append(1) or 200,
            webhook=HOOK,
            webhook_post=lambda _url, _body, _headers: webhook_status,
        )

    assert _outcome(go(503), "webhook") == "error"
    assert _outcome(go(503), "webhook") == "error"
    assert _outcome(go(200), "webhook") == "sent"
    assert len(slack) == 1
    assert go(200)["summary"]["status"] == "unchanged"
