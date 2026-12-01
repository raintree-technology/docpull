"""Tests for the ai-catalog.json written next to llms.txt by agent publishing."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from docpull.agent_publish import (
    _llms_full,
    _llms_index,
    _mcp_snippets,
    build_ai_catalog,
    publish_agent_docs,
)
from docpull.pack_reader import load_pack
from docpull.pack_tools import build_citation_map
from docpull.project import add_source, init_project, sync_project
from tests.test_project_lifecycle import _install_site


@pytest.fixture
def run_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _install_site(monkeypatch, {"https://a.example.com/docs": "A root"})
    init_project(name="demo", root=tmp_path)
    add_source("https://a.example.com/docs", name="alpha", root=tmp_path)
    sync_project(root=tmp_path, run_id="run_1")
    return tmp_path / ".docpull" / "runs" / "run_1"


def test_sync_publish_writes_ai_catalog(run_dir: Path) -> None:
    catalog = json.loads((run_dir / "ai-catalog.json").read_text(encoding="utf-8"))

    assert catalog["spec"] == "agentready-2.0"
    assert catalog["schema_version"] == 1
    urls = [item["url"] for item in catalog["resources"]]
    assert urls == ["llms.txt", "llms-full.txt", "MCP_SNIPPETS.md"]
    for item in catalog["resources"]:
        assert set(item) == {"url", "type", "title", "description"}
        assert (run_dir / item["url"]).is_file()
        assert not item["url"].startswith("/")
    by_url = {item["url"]: item for item in catalog["resources"]}
    assert by_url["llms.txt"]["type"] == "text/plain"
    assert by_url["MCP_SNIPPETS.md"]["type"] == "text/markdown"

    publish = json.loads((run_dir / "agent.publish.json").read_text(encoding="utf-8"))
    assert publish["artifacts"]["ai_catalog"] == "ai-catalog.json"
    assert "`ai_catalog`: `ai-catalog.json`" in (run_dir / "AGENT_CONTEXT.md").read_text(encoding="utf-8")


def test_existing_publish_files_are_unchanged(run_dir: Path) -> None:
    pack = load_pack(run_dir)
    citations = build_citation_map(run_dir)
    root = run_dir.resolve()

    assert (run_dir / "llms.txt").read_text(encoding="utf-8") == _llms_index(citations)
    assert (run_dir / "llms-full.txt").read_text(encoding="utf-8") == _llms_full(pack)
    assert (run_dir / "MCP_SNIPPETS.md").read_text(encoding="utf-8") == _mcp_snippets(root)
    assert (run_dir / "llms.txt").read_text(encoding="utf-8").startswith("# DocPull Context Pack\n")
    assert "Source: https://a.example.com/docs" in (run_dir / "llms-full.txt").read_text(encoding="utf-8")

    before = {
        name: (run_dir / name).read_bytes()
        for name in ("llms.txt", "llms-full.txt", "MCP_SNIPPETS.md", "INSTALL.md", "SOURCE_INDEX.md")
    }
    catalog_before = (run_dir / "ai-catalog.json").read_bytes()
    publish_agent_docs(run_dir)
    for name, content in before.items():
        assert (run_dir / name).read_bytes() == content, name
    assert (run_dir / "ai-catalog.json").read_bytes() == catalog_before


def test_catalog_lists_captured_openapi_specs(run_dir: Path) -> None:
    spec_dir = run_dir / "_fetch" / "api"
    spec_dir.mkdir(parents=True)
    (spec_dir / "openapi.spec.json").write_text(
        json.dumps({"openapi": "3.1.0", "info": {"title": "Pets API", "version": "1"}}),
        encoding="utf-8",
    )

    catalog = build_ai_catalog(run_dir)

    entry = next(item for item in catalog["resources"] if item["url"] == "_fetch/api/openapi.spec.json")
    assert entry["type"] == "application/vnd.oai.openapi+json"
    assert entry["title"] == "Pets API"
