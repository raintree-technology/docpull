"""Rewriting a file keeps the permissions its owner gave it."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from docpull._fileutil import atomic_write_text
from docpull.project import add_source, sync_project
from tests.offline_site import install_site, make_project, page

A, B = "https://a.example.com/", "https://b.example.com/"

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.mark.parametrize("mode", [0o644, 0o664, 0o600])
def test_project_files_keep_their_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: int) -> None:
    install_site(monkeypatch).update({A: page("alpha"), B: page("beta")})
    make_project(tmp_path, a=A)
    sync_project(root=tmp_path)
    files = [tmp_path / "docpull.yaml", tmp_path / ".docpull/context.lock.json", tmp_path / "notes.txt"]
    files[2].write_text("old")
    for path in files:
        path.chmod(mode)

    add_source(B, name="b", root=tmp_path)
    sync_project(root=tmp_path)
    atomic_write_text(files[2], "new")

    assert [_mode(path) for path in files] == [mode] * 3


def test_a_new_file_stays_private(tmp_path: Path) -> None:
    atomic_write_text(tmp_path / "new.txt", "text")
    assert _mode(tmp_path / "new.txt") == 0o600
