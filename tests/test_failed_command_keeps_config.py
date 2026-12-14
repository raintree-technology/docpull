"""A command that failed can be run again."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from docpull import project as project_module
from docpull import registry as registry_module
from docpull.project import (
    ProjectError,
    add_source,
    add_sources,
    install_project,
    load_project_config,
    release_context_pack,
    remove_sources,
    sync_project,
)
from docpull.registry import Recipe, RecipeSource, RegistryError, install_recipe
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


def test_failed_recipe_install_can_be_retried(
    tmp_path: Path, site: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    make_project(tmp_path, a=A)
    sync_project(root=tmp_path, run_id="r1")
    source = RecipeSource(name="b", url=B, discovered_urls=[B])
    recipe = Recipe(schema_version=1, name="pack", version="1.0.0", sources=[source], expected={"b": {}})

    def network_down(**_kwargs: Any) -> Any:
        raise ProjectError("network down")

    with monkeypatch.context() as patch:
        patch.setattr(registry_module, "sync_project", network_down)
        with pytest.raises(RegistryError, match="network down"):
            install_recipe(recipe, tmp_path)

    assert install_recipe(recipe, tmp_path)["sources"]["b"]["new"] == 1
    assert [item["name"] for item in lock(tmp_path)["sources"]] == ["a", "b"]
    with pytest.raises(RegistryError, match="already has sources"):
        install_recipe(recipe, tmp_path)


def test_failed_add_of_two_sources_adds_neither(tmp_path: Path, site: dict[str, Any]) -> None:
    make_project(tmp_path)
    for bad in ("not-an-alias", A):  # unknown, and the same URL twice
        with pytest.raises(ProjectError, match="Unknown context alias|already exists"):
            add_sources([A, bad], root=tmp_path)
        assert load_project_config(tmp_path).sources == []
    added = add_sources([A, "react", B], root=tmp_path)["sources"]
    assert [source["url"] for source in added] == [s.url for s in load_project_config(tmp_path).sources]


def test_failed_release_leaves_its_tag_free(
    tmp_path: Path, site: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    make_project(tmp_path, a=A)
    sync_project(root=tmp_path, run_id="r1")
    with pytest.raises(ProjectError, match="Run does not exist: typo"):
        release_context_pack(target="claude", run_id="typo", tag="v1", root=tmp_path)
    assert not (tmp_path / ".docpull/releases/v1").exists()

    def killed(**_kwargs: Any) -> Any:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(project_module, "review_project_run", killed)
        with pytest.raises(KeyboardInterrupt):  # after the export, before release.json
            release_context_pack(target="cursor", run_id="r1", tag="v1", root=tmp_path)

    release = release_context_pack(target="claude", run_id="r1", tag="v1", root=tmp_path)
    pack = Path(release["release_dir"]) / "context-pack"
    assert (pack / "context.md").is_file() and not list(pack.glob("*.mdc"))
    with pytest.raises(ProjectError, match="Release already exists: v1"):
        release_context_pack(target="claude", run_id="r1", tag="v1", root=tmp_path)
