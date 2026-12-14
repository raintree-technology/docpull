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
