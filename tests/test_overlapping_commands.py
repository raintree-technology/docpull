"""Two commands that edit one project at the same time must both take effect."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from docpull import project as project_module
from docpull import registry as registry_module
from docpull.project import add_source, add_sources, load_project_config, remove_sources, sync_project
from docpull.registry import Recipe, RecipeSource, install_recipe
from tests.offline_site import install_site, lock, make_project, page

A, B, C = (f"https://{name}.example.com/" for name in "abc")


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    install_site(monkeypatch).update({A: page("alpha"), B: page("beta", "B"), C: page("gamma", "C")})
    make_project(tmp_path)
    return tmp_path


def _run_together(*commands: Callable[[], Any]) -> None:
    errors: list[BaseException] = []

    def run(command: Callable[[], Any]) -> None:
        try:
            command()
        except BaseException as err:  # noqa: BLE001 - collected for the main-thread assert; pytest outcomes are BaseException
            errors.append(err)

    threads = [threading.Thread(target=run, args=(command,), daemon=True) for command in commands]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert not errors
    assert not any(thread.is_alive() for thread in threads)


def _pause_after_load(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every command hold the config it read long enough to overlap the other one."""
    load = project_module.load_project_config

    def slow(root: Path) -> Any:
        config = load(root)
        time.sleep(0.2)
        return config

    monkeypatch.setattr(project_module, "load_project_config", slow)
    monkeypatch.setattr(registry_module, "load_project_config", slow)


def _names(root: Path) -> set[str]:
    return {source.name for source in load_project_config(root).sources}


def test_two_adds_both_stay(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as patch:
        _pause_after_load(patch)
        _run_together(lambda: add_source(A, name="a", root=root), lambda: add_source(B, name="b", root=root))
    assert _names(root) == {"a", "b"}


def test_add_and_remove_both_take_effect(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    add_source(A, name="a", root=root)
    with monkeypatch.context() as patch:
        _pause_after_load(patch)
        _run_together(lambda: remove_sources(["a"], root=root), lambda: add_source(B, name="b", root=root))
    assert _names(root) == {"b"}


def test_recipe_install_and_add_both_stay(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = RecipeSource(name="a", url=A, discovered_urls=[A])
    recipe = Recipe(schema_version=1, name="pack", version="2026.1.1", sources=[source], expected={"a": {}})
    with monkeypatch.context() as patch:
        _pause_after_load(patch)
        _run_together(lambda: install_recipe(recipe, root), lambda: add_source(B, name="b", root=root))
    assert _names(root) == {"a", "b"}


def test_alias_add_and_plain_add_both_stay(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as patch:
        _pause_after_load(patch)
        _run_together(lambda: add_sources(["stripe"], root=root), lambda: add_source(B, name="b", root=root))
    assert len(_names(root)) == 2


def test_add_during_a_sync_with_discovery_stays(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    add_source(A, name="a", discover=True, root=root)
    fetch, started = project_module._sync_source, threading.Event()

    async def slow(**kwargs: Any) -> Any:
        started.set()
        await asyncio.sleep(0.3)
        return await fetch(**kwargs)

    monkeypatch.setattr(project_module, "_sync_source", slow)

    def add_after_start() -> None:
        assert started.wait(10)
        add_source(C, name="c", root=root)

    _run_together(lambda: sync_project(root=root), add_after_start)
    assert _names(root) == {"a", "c"}


def test_second_add_of_the_same_url_is_still_refused(root: Path) -> None:
    add_source(A, name="a", root=root)
    with pytest.raises(project_module.ProjectError, match="URL already exists"):
        add_source(A, name="other", root=root)


def test_export_does_not_undo_a_sync_that_ran_meanwhile(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    add_source(A, name="a", root=root)
    sync_project(root=root, run_id="r1")
    write_lock, exporting = project_module._write_context_lock, threading.Event()

    def slow(**kwargs: Any) -> Any:
        if kwargs.get("export"):  # export has read which run is pinned
            exporting.set()
            time.sleep(0.5)
        return write_lock(**kwargs)

    monkeypatch.setattr(project_module, "_write_context_lock", slow)

    def sync_meanwhile() -> None:
        assert exporting.wait(10)
        sync_project(root=root, run_id="r2")

    _run_together(
        lambda: project_module.export_context_pack(target="claude", run_id="r1", root=root), sync_meanwhile
    )
    assert lock(root)["run_id"] == "r2"
    assert [item["run_id"] for item in lock(root)["exports"]] == ["r1"]


def test_install_does_not_undo_a_sync_that_ran_meanwhile(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    add_source(A, name="a", root=root)
    sync_project(root=root, run_id="r1")
    (root / ".docpull/context.lock.json").unlink()
    write_lock, installing = project_module._write_context_lock, threading.Event()

    def slow(**kwargs: Any) -> Any:
        if kwargs["run_id"] == "r1":  # install has chosen the run to pin
            installing.set()
            time.sleep(0.5)
        return write_lock(**kwargs)

    monkeypatch.setattr(project_module, "_write_context_lock", slow)

    def sync_meanwhile() -> None:
        assert installing.wait(10)
        sync_project(root=root, run_id="r2")

    _run_together(lambda: project_module.install_project(root=root), sync_meanwhile)
    assert lock(root)["run_id"] == "r2"
