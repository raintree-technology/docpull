"""Language metadata, per-source language filters, and per-source render fallback."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from docpull import project as project_module
from docpull.metadata_extractor import extract_language_metadata, language_matches, normalize_language
from docpull.project import ProjectError, add_source, init_project, install_project, sync_project
from tests.test_project_lifecycle import _record


def test_extract_language_metadata() -> None:
    html = (
        '<!doctype html><html class="x" lang="en_us"><head>'
        '<link rel="alternate" hreflang="de" href="https://ex.com/de/">'
        "<link href='https://ex.com/' rel='alternate' hreflang='x-default'>"
        '<link rel="stylesheet" href="/a.css">'
        "</head><body>Hi</body></html>"
    )
    assert extract_language_metadata(html) == {
        "language": "en-US",
        "alternate_languages": {"de": "https://ex.com/de/", "x-default": "https://ex.com/"},
    }
    assert extract_language_metadata(b"<html><body>none</body></html>") == {}
    assert normalize_language("PT_br") == "pt-BR"
    assert language_matches("en-GB", ["en"]) and not language_matches("de", ["en"])
    assert language_matches(None, ["en"]) and language_matches("fr", [])
    assert not language_matches("eng", ["en"])


def _fake_sync(monkeypatch: pytest.MonkeyPatch, pages: dict[str, tuple[str, str | None]]) -> None:
    async def fetch(**kwargs: Any) -> dict[str, Any]:
        records = []
        for url, (content, lang) in pages.items():
            record = _record(url, content)
            if lang:
                record["metadata"]["language"] = lang
            records.append(record)
        skips = [{"source_name": kwargs["source"].name, "url": "https://ex.com/app", "reason": "js_only_spa"}]
        return {"records": records, "errors": [], "skips": skips, "stats": {}}

    monkeypatch.setattr(project_module, "_sync_source", fetch)


def test_language_filter_and_js_required_reporting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_sync(
        monkeypatch,
        {
            "https://ex.com/en": ("English", "en-US"),
            "https://ex.com/de": ("Deutsch", "de"),
            "https://ex.com/plain": ("No lang", None),
        },
    )
    init_project(name="demo", root=tmp_path)
    add_source("https://ex.com/", name="site", languages=["EN"], render="fallback", root=tmp_path)
    payload = sync_project(root=tmp_path, run_id="run_1")
    run_dir = tmp_path / ".docpull" / "runs" / "run_1"
    urls = {json.loads(line)["url"] for line in (run_dir / "documents.jsonl").read_text().splitlines()}
    assert urls == {"https://ex.com/en", "https://ex.com/plain"}
    (health,) = json.loads((run_dir / "source-health.json").read_text())["sources"]
    assert health["language_filtered_count"] == 1
    assert health["js_required_count"] == 1
    assert payload["status"] == "success"
    lock = json.loads((tmp_path / ".docpull" / "context.lock.json").read_text())
    assert lock["sources"][0]["fetch"] == {"languages": ["en"], "render": "fallback"}
    install_project(root=tmp_path)
    with pytest.raises(ProjectError, match="BCP 47"):
        add_source("https://other.example/", languages=["english!"], root=tmp_path)


def test_render_fallback_reaches_fetch_config(tmp_path: Path) -> None:
    init_project(name="demo", root=tmp_path)
    add_source("https://ex.com/", name="site", render="fallback", root=tmp_path)
    add_source("https://plain.example/", name="plain", root=tmp_path)
    config = project_module.load_project_config(tmp_path)
    site, plain = config.sources
    rendered = project_module._fetch_config(tmp_path, config, site, tmp_path / "out")
    assert rendered.render.mode == "fallback"
    assert rendered.render.backend == "agent-browser"
    assert project_module._fetch_config(tmp_path, config, plain, tmp_path / "out").render.mode == "off"
