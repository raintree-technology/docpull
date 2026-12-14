"""``install --frozen`` on a project that already has the locked run."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from docpull.context_ci import run_context_ci
from docpull.project import ProjectError, diff_project, install_project, review_project_run, sync_project
from tests.offline_site import install_site, make_project, page

A, B = "https://a.example.com/", "https://b.example.com/"


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    return install_site(monkeypatch)


def _rows(root: Path, query: str) -> list[tuple[Any, ...]]:
    conn = sqlite3.connect(root / ".docpull/index.sqlite")
    try:
        return conn.execute(query).fetchall()
    finally:
        conn.close()


def test_reinstall_does_not_repeat_errors_or_drop_change_counts(tmp_path: Path, site: dict[str, Any]) -> None:
    site.update({A: page("alpha"), B: 503})
    make_project(tmp_path, a=A, b=B)
    sync_project(root=tmp_path, run_id="r1")
    site[A] = page("alpha changed")
    sync_project(root=tmp_path, run_id="r2")
    changes = "SELECT changed_count, added_count, removed_count FROM runs WHERE run_id = 'r2'"
    errors = "SELECT url, error FROM errors WHERE run_id = 'r2'"
    with sqlite3.connect(tmp_path / ".docpull/index.sqlite") as conn:
        conn.execute("UPDATE runs SET changed_count = 7, added_count = 2, removed_count = 1")
    before = _rows(tmp_path, errors)
    assert len(before) == 1

    for _ in range(2):
        install_project(root=tmp_path, frozen=True)

    assert _rows(tmp_path, errors) == before
    assert _rows(tmp_path, changes) == [(7, 2, 1)]


@pytest.mark.parametrize(
    "command",
    [
        lambda root: diff_project(root=root),
        lambda root: review_project_run(root=root),
        lambda root: run_context_ci(path=root),
        lambda root: run_context_ci(path=root, prepare=True),
    ],
    ids=["diff", "review", "ci", "ci --prepare"],
)
def test_reports_in_the_run_folder_do_not_block_a_reinstall(
    tmp_path: Path, site: dict[str, Any], command: Callable[[Path], Any]
) -> None:
    make_project(tmp_path, a=A)
    for run_id in ("r1", "r2"):
        site[A] = page(f"version {run_id}")
        sync_project(root=tmp_path, run_id=run_id)
    command(tmp_path)

    assert install_project(root=tmp_path, frozen=True)["run_id"] == "r2"

    run_dir = tmp_path / ".docpull/runs/r2"
    for damage in (lambda: (run_dir / "chunks.jsonl").write_text(""), (run_dir / "chunks.jsonl").unlink):
        damage()
        with pytest.raises(ProjectError, match="Existing run differs"):
            install_project(root=tmp_path, frozen=True)
