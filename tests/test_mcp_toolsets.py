"""MCP toolsets, the Streamable HTTP transport, and its bind/Host rules."""

from __future__ import annotations

import json
from typing import Any

import pytest

from docpull.mcp import server as mcp_server
from docpull.surface import (
    MCP_TOOL_TOOLSETS,
    PUBLIC_MCP_TOOLS,
    mcp_tools_for_toolsets,
    parse_mcp_toolsets,
)

CORE = {
    "context_query",
    "context_impact",
    "read_doc",
    "grep_docs",
    "list_indexed",
    "ensure_docs",
    "list_sources",
    "fetch_url",
    "project_status",
}
PROJECT = {"project_status", "project_outdated", "project_install", "project_sync", "project_update"}
ALL_ONLY = {
    "render_url",
    "validate_policy",
    "explain_routes",
    "serve_pack_status",
    "add_source",
    "remove_source",
}


@pytest.fixture
def fake_transports(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any]]:
    calls: list[tuple[str, Any]] = []

    async def _fake_stdio() -> int:
        calls.append(("stdio", mcp_server._enabled_toolsets))
        return 0

    async def _fake_http(host: str, port: int) -> int:
        calls.append(("http", (host, port, mcp_server._enabled_toolsets)))
        return 0

    monkeypatch.setattr(mcp_server, "_run_stdio", _fake_stdio)
    monkeypatch.setattr(mcp_server, "_run_http", _fake_http)
    monkeypatch.setattr(mcp_server, "_enabled_toolsets", frozenset({"all"}))
    monkeypatch.setattr(mcp_server, "_allow_project_writes", False)
    monkeypatch.delenv(mcp_server.TOOLSET_ENV, raising=False)
    return calls


def test_toolset_membership() -> None:
    assert set(MCP_TOOL_TOOLSETS) == set(PUBLIC_MCP_TOOLS)
    assert mcp_tools_for_toolsets({"core"}) == CORE
    assert mcp_tools_for_toolsets({"project"}) == PROJECT
    packs = mcp_tools_for_toolsets({"packs"})
    assert {"pack_score", "graph_query", "export_pack", "audit_pack", "workflow_run", "website_pack"} <= packs
    assert packs.isdisjoint(CORE | PROJECT | ALL_ONLY)
    assert {name for name, tags in MCP_TOOL_TOOLSETS.items() if not tags} == ALL_ONLY
    assert mcp_tools_for_toolsets({"all"}) == PUBLIC_MCP_TOOLS
    assert mcp_tools_for_toolsets({"core", "project"}) == CORE | PROJECT


def test_parse_toolsets() -> None:
    assert parse_mcp_toolsets([]) == {"all"}
    assert parse_mcp_toolsets([""]) == {"all"}
    assert parse_mcp_toolsets(["core,project", "packs"]) == {"core", "project", "packs"}
    assert parse_mcp_toolsets([" Core "]) == {"core"}
    with pytest.raises(ValueError, match="unknown MCP toolset 'nope'"):
        parse_mcp_toolsets(["core,nope"])


def test_cli_and_env_select_toolsets(fake_transports: list[tuple[str, Any]], monkeypatch) -> None:
    assert mcp_server.run_mcp_server([]) == 0
    assert fake_transports[-1] == ("stdio", {"all"})
    assert mcp_server.run_mcp_server(["--toolset", "core", "--toolset", "project"]) == 0
    assert fake_transports[-1] == ("stdio", {"core", "project"})
    monkeypatch.setenv(mcp_server.TOOLSET_ENV, "packs,core")
    assert mcp_server.run_mcp_server([]) == 0
    assert fake_transports[-1] == ("stdio", {"packs", "core"})
    # The flag wins over the environment.
    assert mcp_server.run_mcp_server(["--toolset=project"]) == 0
    assert fake_transports[-1] == ("stdio", {"project"})
    with pytest.raises(SystemExit) as exc:
        mcp_server.run_mcp_server(["--toolset", "bogus"])
    assert exc.value.code == 2


@pytest.mark.asyncio
async def test_disabled_tool_call_returns_clear_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp_server, "_enabled_toolsets", frozenset({"core"}))
    result = await mcp_server._dispatch_tool("pack_score", {"pack_dir": "/nonexistent"})
    assert result.is_error
    assert "pack_score is not enabled" in result.text
    assert "--toolset packs" in result.text
    unknown = await mcp_server._dispatch_tool("not_a_tool", {})
    assert unknown.is_error and "Unknown tool" in unknown.text


def test_http_bind_rules(fake_transports: list[tuple[str, Any]], capsys: pytest.CaptureFixture[str]) -> None:
    assert mcp_server.run_mcp_server(["--transport", "http"]) == 0
    assert fake_transports[-1] == ("http", ("127.0.0.1", 8765, {"all"}))
    assert mcp_server.run_mcp_server(["--transport", "http", "--host", "::1", "--port", "9000"]) == 0
    assert fake_transports[-1][1][:2] == ("::1", 9000)
    assert mcp_server.run_mcp_server(["--transport", "http", "--host", "localhost", "--toolset", "core"]) == 0
    assert fake_transports[-1] == ("http", ("localhost", 8765, {"core"}))

    calls = len(fake_transports)
    for argv in (
        ["--transport", "http", "--host", "0.0.0.0"],
        ["--transport", "http", "--host", "192.168.1.5"],
        ["--host", "127.0.0.1"],
        ["--allow-remote"],
        ["--transport", "http", "--port", "0"],
    ):
        with pytest.raises(SystemExit) as exc:
            mcp_server.run_mcp_server(argv)
        assert exc.value.code == 2, argv
    assert len(fake_transports) == calls
    assert "--allow-remote" in capsys.readouterr().err

    assert mcp_server.run_mcp_server(["--transport", "http", "--host", "0.0.0.0", "--allow-remote"]) == 0
    assert fake_transports[-1][1][0] == "0.0.0.0"
    assert "no authentication" in capsys.readouterr().err


def test_http_security_settings_cover_loopback_and_bind_host() -> None:
    pytest.importorskip("mcp")
    local = mcp_server._http_security_settings("127.0.0.1")
    assert local.enable_dns_rebinding_protection is True
    assert "127.0.0.1:*" in local.allowed_hosts and "localhost:*" in local.allowed_hosts
    assert "http://localhost:*" in local.allowed_origins
    remote = mcp_server._http_security_settings("100.64.0.7")
    assert "100.64.0.7:*" in remote.allowed_hosts
    wildcard = mcp_server._http_security_settings("0.0.0.0")
    assert not any(host.startswith("0.0.0.0") for host in wildcard.allowed_hosts)


def _sse_json(response: Any) -> dict[str, Any]:
    if response.headers.get("content-type", "").startswith("application/json"):
        return dict(response.json())
    for line in response.text.splitlines():
        if line.startswith("data:"):
            return dict(json.loads(line[5:]))
    raise AssertionError(f"no JSON-RPC payload in {response.text!r}")


@pytest.mark.asyncio
async def test_streamable_http_lists_filters_and_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("mcp.server.streamable_http_manager")
    pytest.importorskip("starlette")
    httpx = pytest.importorskip("httpx")
    monkeypatch.setattr(mcp_server, "_enabled_toolsets", frozenset({"core"}))

    server = mcp_server._create_server()
    assert server is not None
    app = mcp_server._create_http_app(server, host="127.0.0.1")
    headers = {"accept": "application/json, text/event-stream", "content-type": "application/json"}
    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as client,
    ):
        init = await client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "0"},
                },
            },
        )
        assert init.status_code == 200, init.text
        assert _sse_json(init)["result"]["serverInfo"]["name"] == "docpull"
        session = {**headers, "mcp-session-id": init.headers["mcp-session-id"]}
        protocol = _sse_json(init)["result"]["protocolVersion"]
        session["mcp-protocol-version"] = protocol
        await client.post(
            "/mcp", headers=session, json={"jsonrpc": "2.0", "method": "notifications/initialized"}
        )

        listed = await client.post(
            "/mcp", headers=session, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
        )
        names = {tool["name"] for tool in _sse_json(listed)["result"]["tools"]}
        assert names == CORE

        called = await client.post(
            "/mcp",
            headers=session,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "pack_score", "arguments": {"pack_dir": "/nonexistent"}},
            },
        )
        result = _sse_json(called)["result"]
        assert result["isError"] is True
        assert "not enabled" in result["content"][0]["text"]

        rebinding = await client.post("/mcp", headers={**headers, "host": "evil.example"}, json={})
        assert rebinding.status_code == 421
        cross_origin = await client.post(
            "/mcp", headers={**headers, "origin": "https://evil.example"}, json={}
        )
        assert cross_origin.status_code == 403


def test_server_instructions_only_name_enabled_tools() -> None:
    full = mcp_server.server_instructions()
    assert "explain_routes" in full and "reduced toolset" not in full
    core = mcp_server.server_instructions(mcp_tools_for_toolsets({"core"}))
    assert "context_query" in core and "ensure_docs" in core
    for absent in ("explain_routes", "add_source", "pack_search", "project_outdated", "project_sync"):
        assert absent not in core
    assert "--toolset all" in core
    project = mcp_server.server_instructions(mcp_tools_for_toolsets({"project"}))
    assert "project_outdated" in project and "--allow-project-writes" in project
    assert "ensure_docs" not in project
