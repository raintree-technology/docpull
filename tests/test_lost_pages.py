"""A sync that loses pages must say so and must not move the lock off them."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest

from docpull import project as project_module
from docpull.project import ProjectError, sync_project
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


SITEMAP = A + "sitemap.xml"


def _sitemap(*paths: int) -> str:
    urls = "".join(f"<url><loc>{A}{path}</loc></url>" for path in paths)
    return f'<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>'


def _discovered(root: Path) -> set[str]:
    return set(project_module.load_project_config(root).sources[0].discovered_urls)


@pytest.mark.parametrize("outage", [503, 403, "<not xml"])
def test_sitemap_outage_keeps_discovered_pages(
    tmp_path: Path, site: dict[str, Any], outage: int | str
) -> None:
    site.update({A: page("index page without links"), SITEMAP: _sitemap(*range(1, 6))})
    site.update({f"{A}{i}": page(f"unique page number {i} topic{i}", f"T{i}") for i in range(1, 7)})
    make_project(tmp_path)
    project_module.add_source(A, name="a", discover=True, root=tmp_path)
    sync_project(root=tmp_path, run_id="r1")
    pages = _discovered(tmp_path)
    assert len(pages) == 5

    site[SITEMAP] = outage
    assert sync_project(root=tmp_path, run_id="r2")["status"] == "success"
    assert pages <= _discovered(tmp_path)
    assert lock(tmp_path)["run_id"] == "r2"
    assert len(run_urls(tmp_path, "r2")) == 6

    # A sitemap that can be read again still removes the pages it no longer lists.
    site[SITEMAP] = _sitemap(1, 2, 3, 4, 6)
    sync_project(root=tmp_path, run_id="r3")
    assert _discovered(tmp_path) == {f"{A}{i}" for i in (1, 2, 3, 4, 6)}


B = "https://b.example.com/d"


@pytest.mark.parametrize("command", ["update", "remove"])
def test_fresh_clone_without_the_locked_run_is_refused(
    tmp_path: Path, site: dict[str, Any], command: str
) -> None:
    site.update({A: page("alpha docs"), B: page("beta docs", "B")})
    make_project(tmp_path, a=A, b=B)
    sync_project(root=tmp_path, run_id="r1")
    # Teams commit docpull.yaml and the lock, and ignore the runs.
    shutil.rmtree(tmp_path / ".docpull/runs")
    before = (lock(tmp_path), (tmp_path / "docpull.yaml").read_text())

    with pytest.raises(ProjectError, match="r1.*docpull sync"):
        if command == "update":
            project_module.update_project(["a"], root=tmp_path)
        else:
            project_module.remove_sources(["a"], root=tmp_path)
    assert (lock(tmp_path), (tmp_path / "docpull.yaml").read_text()) == before
