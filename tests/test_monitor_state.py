"""Overlapping commands on one monitor, and commands run again, keep its state."""

from __future__ import annotations

import json
import threading
import time
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from docpull import local_workflows
from docpull import monitor as monitor_module
from docpull.monitor import init_monitor, run_monitor_once, scheduler_snippet, set_monitor_paused
from tests.pack_fixtures import write_context_pack

URL = "https://docs.example.com/pricing"
HOOK = "https://hooks.example.com/x"


@pytest.fixture
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """State folder of monitor ``w``, whose page changed once after the pack was built."""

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
    init_monitor("w", tmp_path / "pack", state_dir=tmp_path / "state")
    return tmp_path / "state"


def _config(state: Path) -> dict[str, Any]:
    config: dict[str, Any] = json.loads((state / "w/monitor.json").read_text())
    return config


def test_overlapping_runs_alert_once(state: Path) -> None:
    sent: list[str] = []

    def post(_url: str, body: dict[str, Any]) -> int:
        time.sleep(0.5)
        sent.append(body["text"])
        return 200

    def run() -> None:
        run_monitor_once("w", state_dir=state, slack_webhook=HOOK, slack_post=post)

    threads = [threading.Thread(target=run, daemon=True) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert len(list(state.glob("w/runs/*/monitor.report.json"))) == 2
    assert len(sent) == 1


def test_pause_during_a_run_stays(state: Path) -> None:
    def post(_url: str, _body: dict[str, Any]) -> int:
        set_monitor_paused("w", True, state_dir=state)
        return 200

    run_monitor_once("w", state_dir=state, slack_webhook=HOOK, slack_post=post)
    assert _config(state)["paused"] is True
    assert "last_reported_fingerprint" in _config(state)


def test_init_again_keeps_the_baseline_and_the_pause(state: Path, tmp_path: Path) -> None:
    run_monitor_once("w", state_dir=state)
    set_monitor_paused("w", True, state_dir=state)
    before = _config(state)

    again = init_monitor("w", tmp_path / "pack", state_dir=state, schedule="0 6 * * *")

    kept = ("paused", "baseline_pack_dir", "last_checked_at", "last_reported_fingerprint")
    assert {key: _config(state).get(key) for key in kept} == {key: before[key] for key in kept}
    assert again["paused"] is True and _config(state)["schedule"] == "0 6 * * *"
    set_monitor_paused("w", False, state_dir=state)
    assert run_monitor_once("w", state_dir=state)["summary"]["status"] == "unchanged"


def test_init_with_another_pack_starts_from_that_pack(state: Path, tmp_path: Path) -> None:
    run_monitor_once("w", state_dir=state)
    set_monitor_paused("w", True, state_dir=state)
    write_context_pack(tmp_path / "other", records=[])
    init_monitor("w", tmp_path / "other", state_dir=state)
    assert _config(state)["paused"] is True
    assert "baseline_pack_dir" not in _config(state)


def test_init_repairs_an_unreadable_config(state: Path, tmp_path: Path) -> None:
    (state / "w/monitor.json").write_text("{bad")
    init_monitor("w", tmp_path / "pack", state_dir=state)
    assert _config(state)["paused"] is False


def test_cron_snippet_of_a_default_monitor_is_hourly(state: Path) -> None:
    line = scheduler_snippet("w", state_dir=state)["snippet"].splitlines()[1]
    assert line.startswith("0 * * * * docpull monitor ")
