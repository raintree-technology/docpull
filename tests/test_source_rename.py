"""Editing source names and URLs in docpull.yaml must not collide with the old index rows."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from docpull import project as project_module
from tests.offline_site import edit_config, install_site, make_project, page

A, B = "https://a.example.com/", "https://b.example.com/"


@pytest.mark.parametrize(
    ("names", "urls"),
    [
        (("docs", "b"), (A, B)),
        (("a", "b"), (B, A)),
    ],
    ids=["rename", "swap-urls"],
)
def test_commands_work_after_a_source_is_renamed_or_urls_are_swapped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, names: tuple[str, str], urls: tuple[str, str]
) -> None:
    site = install_site(monkeypatch)
    site.update({A: page("alpha"), B: page("beta", "B")})
    make_project(tmp_path, a=A, b=B)
    project_module.sync_project(root=tmp_path, run_id="r1")

    def edit(config: dict) -> None:  # type: ignore[type-arg]
        for source, name, url in zip(config["sources"], names, urls, strict=True):
            source.update(name=name, url=url)

    edit_config(tmp_path, edit)
    project_module.project_status(root=tmp_path)
    assert project_module.sync_project(root=tmp_path, run_id="r2")["status"] == "success"
    project_module.diff_project(root=tmp_path)
    assert len(project_module.project_history(root=tmp_path)["runs"]) == 2
    with sqlite3.connect(tmp_path / ".docpull/index.sqlite") as conn:
        rows = dict(conn.execute("SELECT source_name, url FROM sources").fetchall())
    assert rows == dict(zip(names, urls, strict=True))
