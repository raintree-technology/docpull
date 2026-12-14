"""``docpull hub``: shared lock summaries across projects."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from docpull.hub import hub_report, load_hub, publish, run_hub_cli

FIXTURE = Path(__file__).parents[1] / "sdk/js/test-fixtures/project"


def _project(tmp_path: Path, name: str) -> Path:
    root = tmp_path / name
    shutil.copytree(FIXTURE, root)
    (root / "docpull.yaml").write_text(f"name: {name}\nsources: []\n", encoding="utf-8")
    return root


def test_publish_writes_digests_only(tmp_path: Path) -> None:
    root = _project(tmp_path, "agent-a")
    target = publish(root, tmp_path / "hub", name="agent-a")
    summary = json.loads(target.read_text(encoding="utf-8"))
    assert summary["project"] == "agent-a"
    assert summary["pages"] and all(len(h) == 64 for h in summary["pages"].values())
    run = root / ".docpull" / "runs" / summary["run_id"]
    texts = [
        json.loads(line)["content"] for line in (run / "documents.jsonl").read_text().splitlines() if line
    ]
    raw = target.read_text(encoding="utf-8")
    assert not any(text[:40] in raw for text in texts if len(text) >= 40)


def test_report_finds_drift_between_projects(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hub = tmp_path / "hub"
    publish(_project(tmp_path, "agent-a"), hub, name="agent-a")
    publish(_project(tmp_path, "agent-b"), hub, name="agent-b")
    report = hub_report(load_hub(hub))
    assert report["shared_pages"] > 0 and report["page_drift"] == []

    # agent-b locked an older copy of one page.
    path = hub / "projects" / "agent-b.json"
    summary = json.loads(path.read_text(encoding="utf-8"))
    url = next(iter(summary["pages"]))
    summary["pages"][url] = "0" * 64
    path.write_text(json.dumps(summary), encoding="utf-8")
    report = hub_report(load_hub(hub))
    assert [item["url"] for item in report["page_drift"]] == [url]
    assert run_hub_cli(["report", str(hub), "--fail-on-drift"]) == 1
    assert run_hub_cli(["report", str(hub), "--json"]) == 0


def test_bad_hub_file_is_an_error(tmp_path: Path) -> None:
    (tmp_path / "projects").mkdir()
    (tmp_path / "projects" / "x.json").write_text("{}", encoding="utf-8")
    assert run_hub_cli(["report", str(tmp_path)]) == 2


def _clone(tmp_path: Path, folder: str, remote: str, subdir: str = ".") -> Path:
    """A git checkout of ``remote`` holding a DocPull project that is named ``demo`` everywhere."""
    repo = tmp_path / folder
    root = repo / subdir
    shutil.copytree(FIXTURE, root)
    (root / "docpull.yaml").write_text("name: demo\nsources: []\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", remote], check=True)
    return root


def test_another_repo_cannot_replace_a_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    hub = tmp_path / "hub"
    target = publish(_clone(tmp_path, "one", "https://github.com/acme/one.git"), hub)
    before = target.read_bytes()
    others = [
        _clone(tmp_path, "two", "https://github.com/acme/two.git"),
        _clone(tmp_path, "mono", "https://github.com/acme/one.git", subdir="packages/b"),
        _project(tmp_path, "no-git"),
    ]
    for other in others:
        monkeypatch.chdir(other)
        assert run_hub_cli(["publish", str(hub), "--name", json.loads(before)["project"]]) == 2
        assert "--name" in capsys.readouterr().err
    assert target.read_bytes() == before
    monkeypatch.chdir(others[0])
    assert run_hub_cli(["publish", str(hub), "--name", "two"]) == 0
    assert len(load_hub(hub)) == 2


def test_every_checkout_of_one_repo_can_publish(tmp_path: Path) -> None:
    hub = tmp_path / "hub"
    remotes = [
        "https://github.com/acme/one.git",
        "https://user:token@github.com/acme/one",
        "git@github.com:acme/one.git",
        "ssh://git@github.com/acme/one.git",
    ]
    for number, remote in enumerate(remotes):
        target = publish(_clone(tmp_path, f"clone-{number}", remote), hub)
        assert "acme" not in target.read_text(encoding="utf-8")
    plain = _project(tmp_path, "plain")
    for _ in range(2):
        publish(plain, hub, name="plain")
    assert len(load_hub(hub)) == 2
