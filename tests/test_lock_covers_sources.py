"""Every source named in the lock has pages in the run the lock pins."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from docpull import project as project_module
from docpull.project import ProjectError, sync_project
from tests.offline_site import install_site, lock, make_project, page

A, B = "https://a.example.com/d", "https://b.example.com/d"


@pytest.fixture(autouse=True)
def site(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    pages = install_site(monkeypatch)
    pages.update({A: page("alpha docs"), B: page("beta docs", "B")})
    return pages


def test_export_after_add_does_not_lock_the_unsynced_source(tmp_path: Path) -> None:
    make_project(tmp_path, a=A)
    sync_project(root=tmp_path, run_id="r1")
    before = lock(tmp_path)
    project_module.add_source(B, name="b", root=tmp_path)

    project_module.export_context_pack(target="claude", root=tmp_path)

    after = lock(tmp_path)
    assert [export["target"] for export in after["exports"]] == ["claude"]
    volatile = {"exports", "generated_at", "lock_hash"}
    assert {k: v for k, v in after.items() if k not in volatile} == {
        k: v for k, v in before.items() if k not in volatile
    }
    assert after["lock_hash"] == project_module._context_lock_hash(after)
    with pytest.raises(ProjectError, match="diverges"):
        project_module.install_project(root=tmp_path, frozen=True)


def test_install_without_a_lock_pins_a_run_that_has_every_source(tmp_path: Path) -> None:
    make_project(tmp_path, a=A, b=B)
    sync_project(root=tmp_path, run_id="full")
    sync_project(root=tmp_path, run_id="scoped", source_name="b")
    (tmp_path / ".docpull/context.lock.json").unlink()

    project_module.install_project(root=tmp_path)

    assert lock(tmp_path)["run_id"] == "full"


def test_install_without_a_lock_refuses_when_no_run_has_every_source(
    tmp_path: Path, site: dict[str, Any]
) -> None:
    make_project(tmp_path, a=A, b=B)
    sync_project(root=tmp_path, run_id="scoped", source_name="b")
    assert not (tmp_path / ".docpull/context.lock.json").exists()

    with pytest.raises(ProjectError, match="docpull sync"):
        project_module.install_project(root=tmp_path)
    assert not (tmp_path / ".docpull/context.lock.json").exists()

    # `install --sync` syncs first, so it still works.
    project_module.install_project(root=tmp_path, sync=True)
    assert lock(tmp_path)["content_hash_summary"]["record_count"] == 2


def test_install_accepts_a_source_that_synced_with_no_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_project(tmp_path, a=A, b=B)
    fetch = project_module._sync_source

    async def empty_b(**kwargs: Any) -> Any:
        result = await fetch(**kwargs)
        return {**result, "records": []} if kwargs["source"].name == "b" else result

    monkeypatch.setattr(project_module, "_sync_source", empty_b)
    sync_project(root=tmp_path, run_id="r1")
    (tmp_path / ".docpull/context.lock.json").unlink()
    project_module.install_project(root=tmp_path)
    assert lock(tmp_path)["run_id"] == "r1"


def test_lock_that_pins_a_one_source_run_is_not_complete(tmp_path: Path) -> None:
    make_project(tmp_path, a=A, b=B)
    sync_project(root=tmp_path, run_id="full")
    sync_project(root=tmp_path, run_id="scoped", source_name="a")
    config = project_module.load_project_config(tmp_path)
    assert project_module.context_dependency_status(root=tmp_path)["lock_status"] == "locked"
    # DocPull 6.0 to 6.8 locked every run, including `sync --source a`.
    project_module._write_context_lock(project_root=tmp_path, config=config, run_id="scoped")
    before = lock(tmp_path)

    assert project_module.context_dependency_status(root=tmp_path)["lock_status"] == "drifted"
    with pytest.raises(ProjectError, match="no pages for: b.*docpull sync"):
        project_module.update_project(["a"], root=tmp_path)
    assert lock(tmp_path) == before

    sync_project(root=tmp_path, run_id="repaired")
    assert project_module.context_dependency_status(root=tmp_path)["lock_status"] == "locked"
    assert project_module.update_project(["a"], root=tmp_path)["status"] == "success"
