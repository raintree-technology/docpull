"""A sync that loses pages must say so and must not move the lock off them."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from docpull import project as project_module
from docpull.project import sync_project
from tests.offline_site import edit_config, install_site, lock, make_project, page, run_urls

A = "https://a.example.com/"


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    return install_site(monkeypatch)


@pytest.mark.parametrize(
    ("outage", "status"),
    [
        ({A + "2": 503}, "partial"),
        ({A: 403, A + "1": 403, A + "2": 403}, "failed"),
        ({A: 503, A + "1": 503, A + "2": 503}, "failed"),
    ],
)
def test_sync_that_loses_locked_pages_is_not_success_and_keeps_lock(
    tmp_path: Path,
    site: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    outage: dict[str, int],
    status: str,
) -> None:
    site.update({A: page("index"), A + "1": page("one refunds"), A + "2": page("two pricing", "B")})
    make_project(tmp_path, a=A)
    edit_config(tmp_path, lambda c: c["sources"][0].update(discovered_urls=[A + "1", A + "2"]))
    sync_project(root=tmp_path, run_id="r1")
    before = lock(tmp_path)
    site.update(outage)

    monkeypatch.chdir(tmp_path)
    assert project_module.run_sync_cli(["--run-id", "r2"]) == 1

    run = project_module._read_json(tmp_path / ".docpull/runs/r2/run.json", default={})
    assert (run["status"], run["complete"]) == (status, False)
    assert lock(tmp_path) == before
    assert len(run_urls(tmp_path, lock(tmp_path)["run_id"])) == 3


def test_sync_refused_by_every_page_fails_without_an_earlier_lock(
    tmp_path: Path, site: dict[str, Any]
) -> None:
    site[A] = 403
    make_project(tmp_path, a=A)
    assert sync_project(root=tmp_path, run_id="r1")["status"] == "failed"
    assert not (tmp_path / ".docpull/context.lock.json").exists()


def test_page_that_was_never_locked_does_not_hold_the_lock_back(tmp_path: Path, site: dict[str, Any]) -> None:
    site.update({A: page("index"), A + "1": 503})
    make_project(tmp_path, a=A)
    edit_config(tmp_path, lambda c: c["sources"][0].update(discovered_urls=[A + "1"]))
    for run_id in ("r1", "r2"):
        assert sync_project(root=tmp_path, run_id=run_id)["status"] == "partial"
        assert lock(tmp_path)["run_id"] == run_id
