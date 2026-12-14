"""A command that fails leaves docpull.yaml as it was, so the same command can be retried."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from docpull import project as project_module
from docpull.project import ProjectError, add_source, install_project, remove_sources, sync_project
from tests.offline_site import install_site, lock, make_project, page

A, B = "https://a.example.com/", "https://b.example.com/"


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    site = install_site(monkeypatch)
    site.update({A: page("alpha"), B: page("beta", "B")})
    return site


def _disk_full(*_args: Any) -> Any:
    raise OSError(28, "No space left on device")


def test_failed_sync_keeps_the_old_urls(
    tmp_path: Path, site: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    site.update({A: page("root <a href='/one'>one</a>"), A + "one": page("one")})
    make_project(tmp_path)
    add_source(A, name="a", discover=True, root=tmp_path)
    sync_project(root=tmp_path, run_id="r1")
    before = (tmp_path / "docpull.yaml").read_bytes()
    site.update({A: page("root <a href='/one'>one</a><a href='/two'>two</a>"), A + "two": page("two")})

    with monkeypatch.context() as patch:
        patch.setattr(project_module, "create_run_artifact", _disk_full)
        with pytest.raises(ProjectError, match="No space left"):
            sync_project(root=tmp_path, run_id="r2")

    assert (tmp_path / "docpull.yaml").read_bytes() == before
    assert install_project(root=tmp_path)["run_id"] == "r1"
    assert install_project(root=tmp_path, frozen=True)["run_id"] == "r1"
    sync_project(root=tmp_path, run_id="r3")
    assert A + "two" in lock(tmp_path)["sources"][0]["discovered_urls"]
    assert install_project(root=tmp_path, frozen=True)["run_id"] == "r3"


def test_failed_remove_can_be_retried(
    tmp_path: Path, site: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    make_project(tmp_path, a=A, b=B)
    sync_project(root=tmp_path, run_id="r1")
    before = (tmp_path / "docpull.yaml").read_bytes()

    with monkeypatch.context() as patch:
        patch.setattr(project_module, "create_run_artifact", _disk_full)
        with pytest.raises(ProjectError, match="No space left"):
            remove_sources(["b"], root=tmp_path)

    assert (tmp_path / "docpull.yaml").read_bytes() == before
    assert install_project(root=tmp_path)["run_id"] == "r1"
    assert remove_sources(["b"], root=tmp_path)["removed"] == ["b"]
    assert [source["name"] for source in lock(tmp_path)["sources"]] == ["a"]
    assert install_project(root=tmp_path, frozen=True)["source_count"] == 1
