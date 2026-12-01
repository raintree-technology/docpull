"""MCP project lifecycle tools: status, outdated, install, sync, update."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from docpull.mcp import server as mcp_server
from docpull.project import add_source, init_project, sync_project
from tests.test_project_lifecycle import _install_site


def _lock(root: Path) -> dict[str, Any]:
    return json.loads((root / ".docpull" / "context.lock.json").read_text(encoding="utf-8"))


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, dict[str, str], Any]:
    monkeypatch.delenv(mcp_server.PROJECT_WRITES_ENV, raising=False)
    monkeypatch.setattr(mcp_server, "_allow_project_writes", False)
    pages = {
        "https://a.example.com/docs": "A root v1",
        "https://b.example.com/docs": "B root v1",
    }
    seen = _install_site(monkeypatch, pages)
    init_project(name="demo", root=tmp_path)
    add_source("https://a.example.com/docs", name="alpha", root=tmp_path)
    add_source("https://b.example.com/docs", name="beta", root=tmp_path)
    sync_project(root=tmp_path, run_id="run_1")
    return tmp_path, pages, seen


async def test_project_status_reports_lock_and_last_run(project) -> None:
    root, _pages, seen = project
    seen.urls.clear()

    result = await mcp_server._dispatch_tool("project_status", {"project_root": str(root)})

    assert not result.is_error, result.text
    assert result.data is not None
    assert result.data["project"] == "demo"
    assert result.data["last_run_id"] == "run_1"
    assert result.data["source_count"] == 2
    assert result.data["lock"]["lock_status"]
    assert seen.urls == []


async def test_project_outdated_flags_changed_source_without_moving_lock(project) -> None:
    root, pages, _seen = project
    pages["https://b.example.com/docs"] = "B root v2"
    lock_before = _lock(root)

    result = await mcp_server._dispatch_tool("project_outdated", {"project_root": str(root)})

    assert not result.is_error, result.text
    assert result.data is not None
    by_name = {item["source_name"]: item["status"] for item in result.data["sources"]}
    assert by_name == {"alpha": "current", "beta": "outdated"}
    assert _lock(root) == lock_before

    scoped = await mcp_server._dispatch_tool(
        "project_outdated", {"project_root": str(root), "sources": ["alpha"], "full": True}
    )
    assert not scoped.is_error, scoped.text
    assert scoped.data is not None
    assert [item["source_name"] for item in scoped.data["sources"]] == ["alpha"]


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("project_sync", {}),
        ("project_update", {"sources": ["alpha"]}),
        ("project_install", {}),
    ],
)
async def test_project_writes_refused_without_opt_in(project, tool: str, arguments: dict[str, Any]) -> None:
    root, pages, seen = project
    pages["https://a.example.com/docs"] = "A root v2"
    seen.urls.clear()
    lock_before = _lock(root)

    result = await mcp_server._dispatch_tool(tool, {"project_root": str(root), **arguments})

    assert result.is_error
    assert "--allow-project-writes" in result.text
    assert mcp_server.PROJECT_WRITES_ENV in result.text
    assert seen.urls == []
    assert _lock(root) == lock_before


async def test_project_update_with_flag_opt_in_moves_lock(project, monkeypatch) -> None:
    root, pages, seen = project
    monkeypatch.setattr(mcp_server, "_allow_project_writes", True)
    pages["https://a.example.com/docs"] = "A root v2"
    seen.urls.clear()

    result = await mcp_server._dispatch_tool(
        "project_update", {"project_root": str(root), "sources": ["alpha"], "run_id": "run_2"}
    )

    assert not result.is_error, result.text
    assert result.data is not None
    assert result.data["status"] == "success"
    assert result.data["run_id"] == "run_2"
    assert all(url.startswith("https://a.example.com") for url in seen.urls)
    assert _lock(root)["run_id"] == "run_2"


async def test_project_sync_and_install_with_env_opt_in(project, monkeypatch) -> None:
    root, _pages, _seen = project
    monkeypatch.setenv(mcp_server.PROJECT_WRITES_ENV, "1")

    synced = await mcp_server._dispatch_tool("project_sync", {"project_root": str(root), "run_id": "run_3"})
    assert not synced.is_error, synced.text
    assert synced.data is not None
    assert synced.data["run_id"] == "run_3"
    assert _lock(root)["run_id"] == "run_3"

    installed = await mcp_server._dispatch_tool("project_install", {"project_root": str(root)})
    assert not installed.is_error, installed.text
    assert installed.data is not None
    assert installed.data["validated_existing_lock"] is True
    assert installed.data["run_id"] == "run_3"


def test_run_mcp_server_parses_allow_project_writes(monkeypatch) -> None:
    async def _fake_stdio() -> int:
        return 0

    monkeypatch.setattr(mcp_server, "_allow_project_writes", False)
    monkeypatch.setattr(mcp_server, "_run_stdio", _fake_stdio)

    assert mcp_server.run_mcp_server(["--allow-project-writes"]) == 0
    assert mcp_server._allow_project_writes is True
    assert mcp_server.run_mcp_server([]) == 0
    assert mcp_server._allow_project_writes is False


@pytest.mark.parametrize(
    ("tool", "arguments", "message"),
    [
        ("project_status", {"project_root": 3}, "'project_root' must be a string"),
        ("project_status", {"project_root": " "}, "'project_root' must be a non-empty path string"),
        ("project_outdated", {"sources": "alpha"}, "'sources' must be a list of non-empty strings"),
        ("project_outdated", {"full": "yes"}, "'full' must be a boolean"),
        ("project_install", {"mode": "fast"}, "'mode' must be validate, sync, or frozen"),
        ("project_sync", {"sources": [""]}, "'sources' must be a list of non-empty strings"),
        ("project_update", {"dry_run": 1}, "'dry_run' must be a boolean"),
        ("project_sync", {"run_id": 5}, "'run_id' must be a string"),
    ],
)
async def test_project_tools_reject_bad_inputs(
    project, monkeypatch, tool: str, arguments: dict[str, Any], message: str
) -> None:
    root, _pages, seen = project
    monkeypatch.setattr(mcp_server, "_allow_project_writes", True)
    seen.urls.clear()
    if "project_root" not in arguments:
        arguments = {"project_root": str(root), **arguments}

    result = await mcp_server._dispatch_tool(tool, arguments)

    assert result.is_error
    assert message in result.text
    assert seen.urls == []


@pytest.mark.parametrize("tool", ["project_outdated", "project_sync", "project_update"])
async def test_project_tools_report_unknown_sources_cleanly(project, monkeypatch, tool: str) -> None:
    root, _pages, _seen = project
    monkeypatch.setattr(mcp_server, "_allow_project_writes", True)
    lock_before = _lock(root)

    result = await mcp_server._dispatch_tool(tool, {"project_root": str(root), "sources": ["nope"]})

    assert result.is_error
    assert result.text == "Project error: Unknown source: nope"
    assert _lock(root) == lock_before


async def test_project_status_outside_a_project_is_a_clean_error(tmp_path: Path) -> None:
    result = await mcp_server._dispatch_tool("project_status", {"project_root": str(tmp_path)})

    assert result.is_error
    assert result.text.startswith("Project error:")
