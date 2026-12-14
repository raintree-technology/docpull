"""Tests for `docpull gc`."""

from __future__ import annotations

import json
import shutil
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from docpull import gc as gc_module
from docpull.gc import GCError, collect_garbage, run_gc_cli
from docpull.project import (
    ProjectError,
    add_source,
    diff_project,
    init_project,
    project_history,
    project_paths,
    sync_project,
)
from tests.test_project_lifecycle import _install_site

URL = "https://a.example.com/docs"


def _state(root: Path) -> Path:
    return root / ".docpull"


def _lock(root: Path) -> dict[str, Any]:
    return json.loads((_state(root) / "context.lock.json").read_text(encoding="utf-8"))


def _archives(root: Path) -> set[str]:
    return {path.stem for path in (_state(root) / "artifacts").glob("*.zip")}


def _run_dirs(root: Path) -> set[str]:
    return {path.name for path in (_state(root) / "runs").iterdir() if path.is_dir()}


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, dict[str, str]]:
    """Five locked runs, each with its own archive and query index."""
    pages = {URL: "v1", URL + "/guide": "guide v1"}
    _install_site(monkeypatch, pages)
    init_project(name="demo", root=tmp_path)
    add_source(URL, name="alpha", root=tmp_path)
    digests: dict[str, str] = {}
    for number in range(1, 6):
        pages[URL] = f"root v{number}"
        sync_project(root=tmp_path, run_id=f"run_{number}")
        digests[f"run_{number}"] = _lock(tmp_path)["artifact"]["sha256"]
        # Each lock writes a query index; make sure every archive has one.
        index = _state(tmp_path) / "search" / f"{digests[f'run_{number}']}.sqlite"
        index.parent.mkdir(parents=True, exist_ok=True)
        if not index.exists():
            index.write_bytes(b"index")
    monkeypatch.chdir(tmp_path)
    return tmp_path, digests


def _cite(root: Path, run_id: str) -> None:
    saved = {"results": [{"text": "root", "citations": [{"url": URL, "pack_version": run_id}]}]}
    (root / "citations.json").write_text(json.dumps(saved), encoding="utf-8")
    config = (root / "docpull.yaml").read_text(encoding="utf-8")
    (root / "docpull.yaml").write_text(config + "ci:\n  citations:\n    - citations.json\n", encoding="utf-8")


def test_dry_run_deletes_nothing(project) -> None:
    root, digests = project
    before_runs, before_archives = _run_dirs(root), _archives(root)
    before_indexes = set((_state(root) / "search").iterdir())

    payload = collect_garbage(root, keep=2)

    assert payload["dry_run"] is True
    assert payload["deleted_runs"] == ["run_1", "run_2", "run_3"]
    assert set(payload["deleted_artifacts"]) == {digests["run_1"], digests["run_2"], digests["run_3"]}
    assert payload["bytes_freed"] > 0
    assert _run_dirs(root) == before_runs
    assert _archives(root) == before_archives
    assert set((_state(root) / "search").iterdir()) == before_indexes


def test_yes_keeps_locked_newest_and_cited_runs(project) -> None:
    root, digests = project
    _cite(root, "run_1")

    payload = collect_garbage(root, keep=2, dry_run=False)

    assert payload["schema_version"] == 1
    assert payload["dry_run"] is False
    assert payload["protected"]["run_5"] == "context_lock"
    assert payload["protected"]["run_1"] == "citation:citations.json"
    assert payload["deleted_runs"] == ["run_2", "run_3"]
    assert payload["kept_runs"] == ["run_5", "run_4", "run_1"]
    assert payload["bytes_freed"] > 0
    assert _run_dirs(root) == {"run_1", "run_4", "run_5"}
    assert _archives(root) == {digests["run_1"], digests["run_4"], digests["run_5"]}
    search = {path.name for path in (_state(root) / "search").glob("*.sqlite")}
    assert f"{digests['run_2']}.sqlite" not in search
    assert f"{digests['run_3']}.sqlite" not in search
    assert f"{digests['run_5']}.sqlite" in search
    assert set(payload["deleted_indexes"]) >= {f"{digests['run_2']}.sqlite", f"{digests['run_3']}.sqlite"}
    history = {row["run_id"] for row in project_history(root=root)["runs"]}
    assert history == {"run_1", "run_4", "run_5"}

    again = collect_garbage(root, keep=2, dry_run=False)
    assert again["deleted_runs"] == [] and again["bytes_freed"] == 0


def test_release_runs_are_protected(project) -> None:
    root, _ = project
    release = _state(root) / "releases" / "v1"
    release.mkdir(parents=True)
    (release / "release.json").write_text(json.dumps({"tag": "v1", "run_id": "run_2"}), encoding="utf-8")

    payload = collect_garbage(root, keep=1, dry_run=False)

    assert payload["protected"]["run_2"] == "release:v1"
    assert _run_dirs(root) == {"run_2", "run_5"}


def test_older_than_spares_recent_runs(project) -> None:
    root, _ = project
    payload = collect_garbage(root, keep=1, older_than_days=30, dry_run=False)
    assert payload["deleted_runs"] == []
    assert len(_run_dirs(root)) == 5


def test_symlinked_and_invalid_run_entries_are_never_followed(project, tmp_path_factory) -> None:
    root, _ = project
    outside = tmp_path_factory.mktemp("outside")
    (outside / "keep.txt").write_text("precious", encoding="utf-8")
    (_state(root) / "runs" / "run_0").symlink_to(outside, target_is_directory=True)
    (_state(root) / "runs" / "bad name").mkdir()

    payload = collect_garbage(root, keep=1, dry_run=False)

    assert "run_0" not in payload["deleted_runs"]
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "precious"
    assert (_state(root) / "runs" / "bad name").is_dir()


def test_targets_outside_state_are_refused(project) -> None:
    root, _ = project
    state = _state(root)
    for target in (state / ".." / "docpull.yaml", state, state / "runs" / ".." / ".."):
        with pytest.raises(GCError):
            gc_module._safe_target(target, state)
    assert gc_module._safe_target(state / "runs" / "run_1", state) == (state / "runs" / "run_1").resolve()


def test_keep_must_be_positive(project) -> None:
    root, _ = project
    with pytest.raises(GCError):
        collect_garbage(root, keep=0)
    with pytest.raises(SystemExit):
        run_gc_cli(["--keep", "0"])


def test_cli_dry_run_and_yes(project, capsys) -> None:
    root, _ = project
    assert run_gc_cli(["--keep", "3", "--json"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["dry_run"] is True and plan["deleted_runs"] == ["run_1", "run_2"]
    assert len(_run_dirs(root)) == 5

    assert run_gc_cli(["--keep", "3"]) == 0
    assert "Re-run with --yes" in capsys.readouterr().out

    assert run_gc_cli(["--keep", "3", "--yes"]) == 0
    assert "Deleted 2 run(s)" in capsys.readouterr().out
    assert _run_dirs(root) == {"run_3", "run_4", "run_5"}


def test_vector_sidecars_follow_their_archive(project) -> None:
    root, digests = project
    search = _state(root) / "search"
    for run_id in ("run_2", "run_5"):
        (search / f"{digests[run_id]}.vectors-bge-small-en-v1.5.sqlite").write_bytes(b"vectors")
    (search / "notes.vectors-x.sqlite").write_bytes(b"not ours")

    payload = collect_garbage(root, keep=2, dry_run=False)

    names = {path.name for path in search.iterdir()}
    assert f"{digests['run_2']}.vectors-bge-small-en-v1.5.sqlite" in payload["deleted_indexes"]
    assert f"{digests['run_2']}.vectors-bge-small-en-v1.5.sqlite" not in names
    assert f"{digests['run_5']}.vectors-bge-small-en-v1.5.sqlite" in names
    assert "notes.vectors-x.sqlite" in names


def test_held_runs_survive_gc_until_released(project, capsys) -> None:
    from docpull.gc import run_hold_cli

    root, digests = project
    assert run_hold_cli(["add", "run_1", "--reason", "matter 42"]) == 0
    assert run_gc_cli(["--keep", "1", "--yes"]) == 0
    capsys.readouterr()
    assert "run_1" in _run_dirs(root)
    assert f"{digests['run_1']}.zip" in {p.name for p in (_state(root) / "artifacts").iterdir()}
    assert run_hold_cli(["list"]) == 0
    assert "matter 42" in capsys.readouterr().out
    assert run_hold_cli(["release", "run_1"]) == 0
    assert run_gc_cli(["--keep", "1", "--yes"]) == 0
    assert "run_1" not in _run_dirs(root)


def test_hold_rejects_unknown_runs(project, capsys) -> None:
    from docpull.gc import run_hold_cli

    assert run_hold_cli(["add", "run_99", "--reason", "x"]) == 1
    assert "No run run_99" in capsys.readouterr().err


def test_unreadable_holds_file_fails_closed(project) -> None:
    root, _ = project
    (_state(root) / "holds.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(GCError, match="holds.json"):
        collect_garbage(keep=1, dry_run=False)
    assert len(_run_dirs(root)) == 5


def test_retention_config_sets_gc_defaults(project, capsys) -> None:
    root, _ = project
    config = (root / "docpull.yaml").read_text(encoding="utf-8")
    (root / "docpull.yaml").write_text(config + "retention:\n  keep_runs: 2\n", encoding="utf-8")
    assert run_gc_cli(["--json"]) == 0
    assert json.loads(capsys.readouterr().out)["deleted_runs"] == ["run_1", "run_2", "run_3"]


def test_hold_waiting_for_gc_is_refused_when_gc_deleted_the_run(
    project, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _digests = project
    remove, deleting = gc_module._remove, threading.Event()

    def slow(*args: Any) -> None:
        deleting.set()
        time.sleep(0.2)
        remove(*args)

    monkeypatch.setattr(gc_module, "_remove", slow)
    sweep = threading.Thread(target=collect_garbage, args=(root,), kwargs={"keep": 1, "dry_run": False})
    sweep.start()
    try:
        assert deleting.wait(10)
        with pytest.raises(GCError, match="No run run_1"):
            gc_module.add_hold("run_1", reason="matter 42", root=root)
    finally:
        sweep.join(30)
    assert "run_1" not in _run_dirs(root)
    assert gc_module.load_holds(project_paths(root)) == {}


@pytest.mark.parametrize(
    "content",
    [
        {"run_1": {"reason": "matter 42"}},
        {"holds": ["run_1"]},
        {"holds": {"run_1": "matter 42"}},
        ["run_1"],
    ],
)
def test_gc_refuses_a_holds_file_with_the_wrong_shape(project, content: Any) -> None:
    root, _digests = project
    (_state(root) / "holds.json").write_text(json.dumps(content), encoding="utf-8")
    with pytest.raises(GCError, match="holds.json"):
        collect_garbage(root, keep=1, dry_run=False)
    assert "run_1" in _run_dirs(root)


def _indexed(root: Path) -> set[str]:
    return {str(run["run_id"]) for run in project_history(root=root)["runs"]}


@pytest.mark.parametrize("step", ["_remove", "_delete_index_rows"])
def test_gc_after_an_interrupted_gc_finishes_the_job(
    project, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    root, _ = project
    real, calls = getattr(gc_module, step), []

    def killed(*args: Any) -> None:
        calls.append(args)
        if step == "_remove" and len(calls) == 1:
            return real(*args)  # one run folder is already gone
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(gc_module, step, killed)
        with pytest.raises(KeyboardInterrupt):
            collect_garbage(root, keep=2, dry_run=False)
    # No row names a run whose folder is gone, even before the next gc.
    assert _indexed(root) <= _run_dirs(root)

    collect_garbage(root, keep=2, dry_run=False)
    assert _run_dirs(root) == _indexed(root) == {"run_4", "run_5"}
    diff_project(root=root)


def test_gc_drops_rows_an_older_version_left_behind(project) -> None:
    root, _ = project
    shutil.rmtree(_state(root) / "runs/run_4")
    with pytest.raises(ProjectError, match="Both diff runs must exist"):
        diff_project(root=root)
    collect_garbage(root, keep=5, dry_run=True)
    assert "run_4" in _indexed(root)
    collect_garbage(root, keep=5, dry_run=False)
    assert _indexed(root) == {"run_1", "run_2", "run_3", "run_5"}
    diff_project(root=root)


def test_gc_keeps_the_rows_of_a_protected_run_without_its_folder(project) -> None:
    """The locked run can be restored with ``install --frozen``."""
    root, _ = project
    shutil.rmtree(_state(root) / "runs/run_5")
    collect_garbage(root, keep=5, dry_run=False)
    assert "run_5" in _indexed(root)
