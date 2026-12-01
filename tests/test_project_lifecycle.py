"""Tests for `docpull remove`, `update`, and `outdated`."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from docpull import project as project_module
from docpull.cli import main
from docpull.models.events import EventType
from docpull.project import (
    ProjectError,
    add_source,
    init_project,
    install_project,
    outdated_project,
    remove_sources,
    sync_project,
    update_project,
)


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _record(url: str, content: str) -> dict[str, Any]:
    return {
        "document_id": "doc_" + _hash(url)[:8],
        "url": url,
        "title": url.rsplit("/", 1)[-1],
        "content": content,
        "content_hash": _hash(content),
        "source_type": "test",
        "fetched_at": "2026-06-24T00:00:00+00:00",
        "metadata": {},
        "extraction": {},
    }


def _install_site(monkeypatch: pytest.MonkeyPatch, pages: dict[str, str]) -> SimpleNamespace:
    """Fake Fetcher serving ``pages`` (mutable) for crawl and single-URL fetches."""

    seen = SimpleNamespace(urls=[])

    class FakeFetcher:
        def __init__(self, config: Any) -> None:
            self.config = config
            self.stats = SimpleNamespace(pages_fetched=1, pages_failed=0, pages_skipped=0)

        async def __aenter__(self) -> FakeFetcher:
            return self

        async def __aexit__(self, *_exc: object) -> None:
            return None

        def _write(self, url: str) -> None:
            seen.urls.append(url)
            output_dir = self.config.output.directory
            output_dir.mkdir(parents=True, exist_ok=True)
            with (output_dir / "documents.ndjson").open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(_record(url, pages[url])) + "\n")

        async def run(self):  # type: ignore[no-untyped-def]
            root = str(self.config.url)
            for url in sorted(pages):
                if url.startswith(root):
                    self._write(url)
            yield SimpleNamespace(type=EventType.COMPLETED, message="done")

        async def fetch_one(self, url: str, save: bool = False) -> Any:
            self._write(url)
            return SimpleNamespace(error=None, should_skip=False)

    monkeypatch.setattr(project_module, "Fetcher", FakeFetcher)
    return seen


@pytest.fixture
def two_source_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, dict[str, str], Any]:
    pages = {
        "https://a.example.com/docs": "A root v1",
        "https://a.example.com/docs/guide": "A guide v1",
        "https://b.example.com/docs": "B root v1",
    }
    seen = _install_site(monkeypatch, pages)
    init_project(name="demo", root=tmp_path)
    add_source("https://a.example.com/docs", name="alpha", root=tmp_path)
    add_source("https://b.example.com/docs", name="beta", root=tmp_path)
    sync_project(root=tmp_path, run_id="run_1")
    return tmp_path, pages, seen


def _lock(root: Path) -> dict[str, Any]:
    return json.loads((root / ".docpull" / "context.lock.json").read_text(encoding="utf-8"))


def _run_urls(root: Path, run_id: str) -> dict[str, str]:
    path = root / ".docpull" / "runs" / run_id / "documents.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return {row["url"]: row["content"] for row in rows}


def test_update_refetches_named_source_and_carries_the_rest(two_source_project) -> None:
    root, pages, seen = two_source_project
    pages["https://a.example.com/docs"] = "A root v2"
    pages["https://b.example.com/docs"] = "B root v2"
    seen.urls.clear()

    payload = update_project(["alpha"], root=root, run_id="run_2")

    assert payload["status"] == "success"
    assert payload["complete"] is True
    assert all(url.startswith("https://a.example.com") for url in seen.urls)
    contents = _run_urls(root, "run_2")
    assert contents["https://a.example.com/docs"] == "A root v2"
    assert contents["https://b.example.com/docs"] == "B root v1"
    assert _lock(root)["run_id"] == "run_2"
    health = json.loads((root / ".docpull/runs/run_2/source-health.json").read_text(encoding="utf-8"))
    by_name = {item["source_name"]: item for item in health["sources"]}
    assert by_name["beta"]["status"] == "carried"
    assert by_name["beta"]["document_count"] == 1
    install_project(root=root)  # lock still validates against docpull.yaml


def test_scoped_sync_still_keeps_the_previous_lock(two_source_project) -> None:
    root, _pages, _seen = two_source_project
    sync_project(root=root, source_name="alpha", run_id="run_2")
    assert _lock(root)["run_id"] == "run_1"


def test_update_without_lock_or_unknown_name_fails(tmp_path: Path, monkeypatch) -> None:
    _install_site(monkeypatch, {"https://a.example.com/docs": "A"})
    init_project(name="demo", root=tmp_path)
    add_source("https://a.example.com/docs", name="alpha", root=tmp_path)
    add_source("https://c.example.com/docs", name="gamma", root=tmp_path)
    with pytest.raises(ProjectError, match="No locked run"):
        update_project(["alpha"], root=tmp_path)
    with pytest.raises(ProjectError, match="Unknown source: nope"):
        update_project(["nope"], root=tmp_path)


def test_remove_repins_lock_without_fetching(two_source_project) -> None:
    root, _pages, seen = two_source_project
    seen.urls.clear()
    cache_dir = root / ".docpull" / "cache" / "beta"
    cache_dir.mkdir(parents=True, exist_ok=True)

    payload = remove_sources(["beta"], purge_cache=True, root=root)

    assert payload["removed"] == ["beta"]
    assert payload["cache_purged"] == ["beta"]
    assert not cache_dir.exists()
    assert seen.urls == []
    lock = _lock(root)
    assert lock["run_id"] == payload["run_id"]
    assert [source["name"] for source in lock["sources"]] == ["alpha"]
    assert set(_run_urls(root, payload["run_id"])) == {
        "https://a.example.com/docs",
        "https://a.example.com/docs/guide",
    }
    install_project(root=root)


def test_remove_rejects_unknown_names_without_changes(two_source_project) -> None:
    root, _pages, _seen = two_source_project
    before = (root / "docpull.yaml").read_text(encoding="utf-8")
    with pytest.raises(ProjectError, match="Unknown source"):
        remove_sources(["missing"], root=root)
    assert (root / "docpull.yaml").read_text(encoding="utf-8") == before


def test_outdated_probe_compares_entry_pages(two_source_project) -> None:
    root, pages, seen = two_source_project
    pages["https://b.example.com/docs"] = "B root v2"
    pages["https://a.example.com/docs/guide"] = "A guide v2"  # not probed
    seen.urls.clear()
    lock_before = _lock(root)

    payload = outdated_project(root=root)

    by_name = {item["source_name"]: item for item in payload["sources"]}
    assert by_name["alpha"]["status"] == "current"
    assert by_name["beta"]["status"] == "outdated"
    assert by_name["beta"]["changed_urls"] == ["https://b.example.com/docs"]
    assert sorted(seen.urls) == ["https://a.example.com/docs", "https://b.example.com/docs"]
    assert _lock(root) == lock_before


def test_outdated_full_reports_added_changed_and_removed(two_source_project) -> None:
    root, pages, _seen = two_source_project
    pages["https://a.example.com/docs/guide"] = "A guide v2"
    pages["https://a.example.com/docs/new"] = "A new page"

    payload = outdated_project(["alpha"], full=True, root=root)

    (entry,) = payload["sources"]
    assert entry["status"] == "outdated"
    assert entry["changed_urls"] == ["https://a.example.com/docs/guide"]
    assert entry["added_urls"] == ["https://a.example.com/docs/new"]


def test_outdated_and_update_cli_exit_codes(two_source_project, monkeypatch, capsys) -> None:
    root, pages, _seen = two_source_project
    monkeypatch.chdir(root)
    assert main(["outdated", "--json"]) == 0
    pages["https://a.example.com/docs"] = "A root v3"
    assert main(["outdated"]) == 1
    assert main(["update", "alpha", "--json"]) == 0
    assert main(["outdated", "alpha"]) == 0
    assert main(["remove", "beta"]) == 0
    capsys.readouterr()


def test_dedupe_keeps_fragment_addressed_typed_records() -> None:
    from docpull.project import ProjectConfig, _dedupe_project_records

    config = ProjectConfig.model_validate({"name": "demo", "sources": []})
    base = "https://registry.npmjs.org/widgets"
    records = [
        {"url": f"{base}#metadata", "content": "meta", "content_hash": "a", "canonical_url": base},
        {"url": f"{base}#version-2.0.0", "content": "v2", "content_hash": "b", "canonical_url": base},
        {"url": f"{base}#version-2.0.0", "content": "v2", "content_hash": "b"},
        {"url": "https://example.com/docs/", "content": "page", "content_hash": "c"},
        {"url": "https://example.com/docs", "content": "page again", "content_hash": "d"},
    ]
    kept = _dedupe_project_records(records, config=config)
    urls = [r["url"].rstrip("/") for r in kept]
    assert urls == [f"{base}#metadata", f"{base}#version-2.0.0", "https://example.com/docs"]
