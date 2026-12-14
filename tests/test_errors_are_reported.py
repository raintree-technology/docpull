"""Failures reach the caller instead of only a log line, or nothing."""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from docpull import hub
from docpull.cli import main
from docpull.compat_api import CompatASGIApp, Page
from docpull.monitor import init_monitor, list_monitors
from docpull.project import sync_project
from tests.offline_site import edit_config, install_site, make_project, page
from tests.pack_fixtures import write_context_pack
from tests.test_compat_api import _post

A = "https://a.example.com/"


def test_the_index_says_why_a_page_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    site = install_site(monkeypatch)
    site.update({A: page("index"), A + "1": page("one")})
    make_project(tmp_path, a=A)
    edit_config(tmp_path, lambda c: c["sources"][0].update(discovered_urls=[A + "1", A + "2"]))
    site[A + "2"] = page("two")
    sync_project(root=tmp_path, run_id="r1")
    site.update({A + "1": 403, A + "2": 503})
    sync_project(root=tmp_path, run_id="r2")
    conn = sqlite3.connect(tmp_path / ".docpull/index.sqlite")
    try:
        rows = conn.execute("SELECT url, reason, code FROM errors WHERE run_id = 'r2'").fetchall()
    finally:
        conn.close()
    assert sorted(rows) == [(A + "1", "http_error", "403"), (A + "2", "fetch_failed", "503")]


async def _crawl_status(failing: int, total: int) -> dict[str, Any]:
    async def crawl(url: str, *_args: Any) -> int:
        on_page = _args[-1]
        for number in range(total):
            bad = number < failing
            on_page(
                Page(
                    url=f"{url}{number}",
                    markdown="" if bad else "# Hi",
                    status_code=503 if bad else 200,
                    error="HTTP 503" if bad else None,
                )
            )
        return total

    app = CompatASGIApp(crawl=crawl)
    _, created = await _post(app, "/v2/crawl", {"url": A})
    for job in app.jobs._jobs.values():
        await job.done.wait()
    _, status = await _post(app, f"/v2/crawl/{created['id']}", {}, method="GET")
    return status


@pytest.mark.asyncio
async def test_a_crawl_that_got_no_page_is_failed() -> None:
    status = await _crawl_status(failing=2, total=2)
    assert (status["success"], status["status"], status["completed"]) == (False, "failed", 0)
    assert "HTTP 503" in status["error"]


@pytest.mark.asyncio
async def test_a_crawl_that_lost_a_page_names_it() -> None:
    status = await _crawl_status(failing=1, total=2)
    assert (status["success"], status["status"], status["completed"]) == (True, "completed", 1)
    assert status["errors"] == [{"url": A + "0", "error": "HTTP 503", "statusCode": 503}]
    assert "errors" not in await _crawl_status(failing=0, total=2)


@pytest.mark.parametrize("content", ["{bad", "[]"])
def test_a_monitor_with_an_unreadable_config_is_listed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], content: str
) -> None:
    write_context_pack(tmp_path / "pack")
    for name in ("good", "broken"):
        init_monitor(name, tmp_path / "pack", state_dir=tmp_path / "state")
    (tmp_path / "state/broken/monitor.json").write_text(content)

    broken, good = list_monitors(state_dir=tmp_path / "state")["monitors"]
    assert (broken["name"], good["name"]) == ("broken", "good")
    assert broken["error"] and "error" not in good
    assert main(["monitor", "--state-dir", str(tmp_path / "state"), "list"]) == 0
    assert "broken: unreadable" in capsys.readouterr().out


def test_hub_publish_without_the_locked_run_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_site(monkeypatch)[A] = page("alpha")
    project = tmp_path / "project"
    project.mkdir()
    make_project(project, a=A)
    sync_project(root=project, run_id="r1")
    shutil.rmtree(project / ".docpull/runs/r1")
    with pytest.raises(hub.HubError, match="install --frozen"):
        hub.publish(project, tmp_path / "hub")
    assert not (tmp_path / "hub").exists()


def test_a_skill_that_cannot_be_written_fails_the_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_site(monkeypatch)[A] = (page("alpha"), {"ETag": '"1"'})
    (tmp_path / "out/demo/SKILL.md").mkdir(parents=True)  # a folder where the file belongs
    command = [A, "--no-soft-404", "--rate-limit", "0", "--skill", "demo"]
    command += ["--output-dir", str(tmp_path / "out")]
    assert main([*command, "--cache", "--cache-dir", str(tmp_path / "cache")]) == 1
    assert "skill export" in capsys.readouterr().out
    assert A in (tmp_path / "cache/manifest.json").read_text()
