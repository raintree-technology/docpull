"""Tests for `docpull outdated --sitemap` and the cheap typed-source probes."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from docpull import project as project_module
from docpull.cli import main
from docpull.context_packs.typed import RemoteText
from docpull.outdated_probe import probe_typed_source
from docpull.project import ProjectError, add_source, init_project, outdated_project, sync_project
from tests.test_project_lifecycle import _install_site

ROOT = "https://a.example.com/docs"
GUIDE = "https://a.example.com/docs/guide"
API = "https://a.example.com/docs/api"
FETCHED_AT = "2026-06-24T00:00:00+00:00"  # what _install_site's records carry


class _Robots:
    def is_allowed(self, _url: str) -> bool:
        return True

    def get_sitemaps(self, _url: str) -> list[str]:
        return []


class _Validator:
    def is_valid(self, _url: str) -> bool:
        return True


def _sitemap_xml(entries: dict[str, str | None]) -> bytes:
    rows = []
    for url, lastmod in entries.items():
        stamp = f"<lastmod>{lastmod}</lastmod>" if lastmod else ""
        rows.append(f"<url><loc>{url}</loc>{stamp}</url>")
    body = "".join(rows)
    return (
        '<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        + body
        + "</urlset>"
    ).encode()


def _install_sitemap_site(
    monkeypatch: pytest.MonkeyPatch,
    pages: dict[str, str],
    sitemap: dict[str, str | None],
    etags: dict[str, str],
) -> SimpleNamespace:
    """``_install_site`` plus a guarded-client stand-in serving a sitemap and 304s."""
    seen = _install_site(monkeypatch, pages)
    seen.conditional = []
    base = project_module.Fetcher

    class _Client:
        async def get(self, url: str, *, timeout: float | None = None, headers: Any = None) -> Any:
            if url.endswith("/sitemap.xml"):
                if not sitemap:
                    return SimpleNamespace(status_code=404, content=b"")
                return SimpleNamespace(status_code=200, content=_sitemap_xml(sitemap))
            if url.endswith(".xml"):
                return SimpleNamespace(status_code=404, content=b"")
            seen.conditional.append((url, dict(headers or {})))
            if url not in pages:
                return SimpleNamespace(status_code=410, content=b"")
            if (headers or {}).get("If-None-Match") == etags.get(url):
                return SimpleNamespace(status_code=304, content=b"")
            return SimpleNamespace(status_code=200, content=b"<html></html>")

    class SitemapFetcher(base):  # type: ignore[misc, valid-type]
        def __init__(self, config: Any) -> None:
            super().__init__(config)
            self._http_client = _Client()
            self._url_validator = _Validator()
            self._robots_checker = _Robots()

        async def fetch_one(self, url: str, save: bool = False) -> Any:
            if url not in pages:
                seen.urls.append(url)
                return SimpleNamespace(error=None, should_skip=True, status_code=404, skip_code="http_error")
            return await super().fetch_one(url, save=save)

    monkeypatch.setattr(project_module, "Fetcher", SitemapFetcher)
    return seen


def _project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pages: dict[str, str], **site: Any) -> Any:
    seen = _install_sitemap_site(monkeypatch, pages, site.get("sitemap", {}), site.get("etags", {}))
    init_project(name="demo", root=tmp_path)
    add_source(ROOT, name="alpha", root=tmp_path)
    sync_project(root=tmp_path, run_id="run_1")
    seen.urls.clear()
    return seen


def _write_validators(root: Path, source: str, etags: dict[str, str]) -> None:
    cache = root / ".docpull" / "cache" / source
    cache.mkdir(parents=True, exist_ok=True)
    (cache / "manifest.json").write_text(
        json.dumps({url: {"etag": etag, "checksum": "x"} for url, etag in etags.items()}), encoding="utf-8"
    )


def test_sitemap_lastmod_newer_and_older(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pages = {ROOT: "root", GUIDE: "guide"}
    sitemap: dict[str, str | None] = {ROOT: "2026-06-01", GUIDE: "2026-07-01T10:00:00Z"}
    seen = _project(tmp_path, monkeypatch, pages, sitemap=sitemap)

    payload = outdated_project(root=tmp_path, mode="sitemap")

    (entry,) = payload["sources"]
    assert payload["mode"] == "sitemap"
    assert entry["status"] == "outdated"
    assert entry["changed_urls"] == [GUIDE]
    assert entry["checked_urls"] == [ROOT, GUIDE]
    assert entry["method_counts"] == {"lastmod": 2, "conditional": 0, "refetched": 0}
    assert entry["unchecked_urls"] == 0
    assert seen.urls == []  # no page requests at all


def test_sitemap_all_lastmods_older_is_current(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pages = {ROOT: "root", GUIDE: "guide"}
    _project(tmp_path, monkeypatch, pages, sitemap={ROOT: "2026-06-01", GUIDE: "2026-06-23"})
    (entry,) = outdated_project(root=tmp_path, mode="sitemap")["sources"]
    assert entry["status"] == "current"
    assert entry["changed_urls"] == []


def test_sitemap_conditional_304_and_refetch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pages = {ROOT: "root", GUIDE: "guide", API: "api"}
    etags = {GUIDE: '"g1"', API: '"a1"'}
    seen = _project(
        tmp_path, monkeypatch, pages, sitemap={ROOT: "2026-06-01", GUIDE: None, API: None}, etags=etags
    )
    _write_validators(tmp_path, "alpha", {GUIDE: '"g1"', API: '"stale"'})
    pages[API] = "api v2"

    (entry,) = outdated_project(root=tmp_path, mode="sitemap")["sources"]

    assert entry["method_counts"] == {"lastmod": 1, "conditional": 1, "refetched": 1}
    assert entry["changed_urls"] == [API]
    assert entry["status"] == "outdated"
    assert (GUIDE, {"If-None-Match": '"g1"'}) in seen.conditional
    assert seen.urls == [API]  # only the 200 answer went through the pipeline


def test_sitemap_cap_reports_unchecked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pages = {ROOT: "root", GUIDE: "guide", API: "api"}
    _project(tmp_path, monkeypatch, pages, sitemap={ROOT: None, GUIDE: None, API: None})

    (entry,) = outdated_project(root=tmp_path, mode="sitemap", max_probes=1)["sources"]

    assert entry["method_counts"]["refetched"] == 1
    assert entry["unchecked_urls"] == 2
    assert entry["status"] == "unknown"
    assert len(entry["checked_urls"]) == 1


def test_sitemap_removed_urls_need_a_gone_answer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pages = {ROOT: "root", GUIDE: "guide", API: "api"}
    _project(tmp_path, monkeypatch, pages, sitemap={ROOT: "2026-06-01"})
    del pages[API]  # GUIDE stays live but leaves the sitemap

    (entry,) = outdated_project(root=tmp_path, mode="sitemap")["sources"]
    assert entry["removed_urls"] == [API]
    assert GUIDE not in entry["removed_urls"]
    assert entry["status"] == "outdated"

    capped = outdated_project(root=tmp_path, mode="sitemap", max_probes=0)["sources"][0]
    assert capped["removed_urls"] == []
    assert capped["possibly_removed_urls"] == [API, GUIDE]


def test_sitemap_mode_arguments(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    _project(tmp_path, monkeypatch, {ROOT: "root"}, sitemap={ROOT: "2026-06-01"})
    with pytest.raises(ProjectError):
        outdated_project(root=tmp_path, mode="sitemap", full=True)
    with pytest.raises(ProjectError):
        outdated_project(root=tmp_path, mode="bogus")
    assert outdated_project(root=tmp_path, full=True)["mode"] == "full"
    monkeypatch.chdir(tmp_path)
    assert main(["outdated", "--sitemap", "--json"]) == 0
    with pytest.raises(SystemExit):
        main(["outdated", "--sitemap", "--full"])
    capsys.readouterr()


# --------------------------------------------------------------------------- typed probes


def _npm(latest: str, *, versions: list[str] | None = None) -> RemoteText:
    payload = {
        "name": "widgets",
        "dist-tags": {"latest": latest},
        "versions": {
            v: {"license": "MIT", "dependencies": {"left-pad": "^1.3.0"}} for v in versions or [latest]
        },
    }
    url = "https://registry.npmjs.org/widgets"
    return RemoteText(text=json.dumps(payload), url=url, content_type="application/json", status_code=200)


def _package_records(version: str) -> list[dict[str, Any]]:
    return [
        {
            "url": "https://registry.npmjs.org/widgets",
            "source_type": "package_metadata",
            "content_hash": "h",
            "metadata": {"ecosystem": "npm", "name": "widgets", "latest_version": version},
        }
    ]


def test_package_probe_outdated_and_current(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("docpull.context_packs.package.read_https_text", lambda url, **_: _npm("1.3.0"))
    outdated = probe_typed_source("package", "npm:widgets", _package_records("1.2.3"))
    assert outdated["status"] == "outdated"
    assert (outdated["locked_version"], outdated["live_version"]) == ("1.2.3", "1.3.0")
    current = probe_typed_source("package", "npm:widgets", _package_records("1.3.0"))
    assert current["status"] == "current"


def test_package_probe_respects_constraint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "docpull.context_packs.package.read_https_text",
        lambda url, **_: _npm("2.0.0", versions=["1.2.3", "1.4.0", "2.0.0"]),
    )
    result = probe_typed_source("package", "npm:widgets@^1", _package_records("1.2.3"))
    assert result["live_version"] == "1.4.0"
    assert result["status"] == "outdated"


def test_package_probe_error_and_unchecked(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(url: str, **_: Any) -> RemoteText:
        raise ValueError("registry down")

    monkeypatch.setattr("docpull.context_packs.package.read_https_text", boom)
    assert probe_typed_source("package", "npm:widgets", _package_records("1.0.0"))["status"] == "error"
    assert probe_typed_source("feed", "https://x.example.com/feed.xml", [])["status"] == "unchecked"


def _repo_records(ref: str, sha: str, constraint: str | None = None) -> list[dict[str, Any]]:
    metadata: dict[str, Any] = {"resolved_ref": ref, "resolved_sha": sha}
    if constraint:
        metadata["version_constraint"] = constraint
    return [{"url": "github://acme/widgets@x/", "source_type": "github_repository", "metadata": metadata}]


def test_repo_probe_tag_moved(monkeypatch: pytest.MonkeyPatch) -> None:
    a, b, c = "a" * 40, "b" * 40, "c" * 40
    refs = {
        "refs": {"refs/tags/v1.0.0": a, "refs/tags/v1.1.0": b, "refs/tags/v1.1.0^{}": c, "HEAD": c},
        "default_branch": "main",
        "head_sha": c,
    }
    monkeypatch.setattr("docpull.context_packs.repo._read_git_upload_pack_refs", lambda url: refs)
    moved = probe_typed_source("repo", "acme/widgets@^1", _repo_records("v1.0.0", a, "^1"))
    assert moved["status"] == "outdated"
    assert (moved["locked_ref"], moved["live_ref"]) == ("v1.0.0", "v1.1.0")
    assert moved["live_commit"] == c  # peeled commit of the annotated tag
    same = probe_typed_source("repo", "acme/widgets@^1", _repo_records("v1.1.0", c, "^1"))
    assert same["status"] == "current"
    branch = probe_typed_source("repo", "acme/widgets", _repo_records("main", a))
    assert branch["status"] == "outdated"


def test_openapi_probe_hash(tmp_path: Path) -> None:
    import hashlib

    spec = tmp_path / "openapi.json"
    text = json.dumps({"openapi": "3.0.0", "paths": {}})
    spec.write_text(text, encoding="utf-8")
    digest = hashlib.sha256(text.encode()).hexdigest()
    records = [{"url": "u", "source_type": "openapi_operation", "metadata": {"source_document_hash": digest}}]
    assert probe_typed_source("openapi", str(spec), records)["status"] == "current"
    spec.write_text(text + " ", encoding="utf-8")
    changed = probe_typed_source("openapi", str(spec), records)
    assert changed["status"] == "outdated"
    assert changed["locked_spec_hash"] == digest


def test_outdated_project_probes_typed_sources(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("docpull.context_packs.package.read_https_text", lambda url, **_: _npm("1.2.3"))
    init_project(name="demo", root=tmp_path)
    add_source("npm:widgets", name="widgets", source_type="package", root=tmp_path)
    sync_project(root=tmp_path, run_id="run_1")

    (entry,) = outdated_project(root=tmp_path)["sources"]
    assert entry["status"] == "current"
    assert entry["locked_version"] == "1.2.3"

    monkeypatch.setattr("docpull.context_packs.package.read_https_text", lambda url, **_: _npm("1.3.0"))
    (entry,) = outdated_project(root=tmp_path, mode="sitemap")["sources"]
    assert entry["status"] == "outdated"
    assert entry["live_version"] == "1.3.0"
    (full_entry,) = outdated_project(root=tmp_path, full=True)["sources"]
    assert full_entry["live_version"] == "1.3.0"
