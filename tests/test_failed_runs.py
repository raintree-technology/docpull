"""A failed sync holds no documents, so diff, watch and gc must look past it."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from docpull.gc import collect_garbage
from docpull.project import diff_project, run_watch_cli, sync_project, watch_project
from tests.offline_site import install_site, make_project, page

A = "https://a.example.com/"


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    return install_site(monkeypatch)


@pytest.fixture
def after_outage(tmp_path: Path, site: dict[str, Any]) -> Path:
    """Two good runs, then three syncs while the site was down."""
    make_project(tmp_path, a=A)
    for run_id, body in [("r1", page("version one")), ("r2", page("limits doubled"))]:
        site[A] = body
        sync_project(root=tmp_path, run_id=run_id)
    site[A] = 503
    for run_id in ("r3", "r4", "r5"):
        assert sync_project(root=tmp_path, run_id=run_id)["status"] == "failed"
    return tmp_path


def test_default_diff_compares_runs_that_have_documents(after_outage: Path, site: dict[str, Any]) -> None:
    diff = diff_project(root=after_outage)
    assert (diff["from_run_id"], diff["to_run_id"]) == ("r1", "r2")

    site[A] = page("limits halved")
    sync_project(root=after_outage, run_id="r6")
    diff = diff_project(root=after_outage)
    assert (diff["from_run_id"], diff["to_run_id"]) == ("r2", "r6")
    assert (diff["summary"]["added_count"], diff["summary"]["changed_count"]) == (0, 1)


def test_diff_to_a_named_failed_run_still_works(after_outage: Path) -> None:
    assert diff_project(to_run_id="r5", root=after_outage)["from_run_id"] == "r2"


def test_gc_does_not_count_failed_runs_toward_keep(after_outage: Path) -> None:
    result = collect_garbage(after_outage, keep=2, dry_run=False)
    assert result["kept_runs"] == ["r2", "r1"]
    assert result["deleted_runs"] == ["r3", "r4", "r5"]


def test_watch_during_an_outage_reports_no_change_and_exports_nothing(
    tmp_path: Path, site: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    site[A] = page("version one")
    first = watch_project(A, export_target="claude", root=tmp_path)
    assert first["export"]["document_count"] == 1
    site[A] = 503
    down = watch_project(A, export_target="claude", root=tmp_path)
    assert down["sync"]["status"] == "failed"
    assert (down["changed"], down["diff"], down["export"]) == (0, None, None)

    monkeypatch.chdir(tmp_path)
    assert run_watch_cli([A, "--export", "claude"]) == 1
    assert "sync failed" in capsys.readouterr().out
