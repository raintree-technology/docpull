"""``docpull hub``: shared lock summaries across projects."""

from __future__ import annotations

import json
import shutil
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
