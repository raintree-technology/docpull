"""Record dates, stale_after policy, outdated --by-age, and aged citations."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from docpull.cli import main
from docpull.freshness import (
    FreshnessError,
    age_report,
    parse_duration,
    record_dates,
    stale_after_for,
)
from docpull.impact import citation_impact
from docpull.project import (
    ProjectError,
    add_source,
    init_project,
    load_project_config,
    outdated_by_age,
    sync_project,
)
from tests.test_project_lifecycle import _install_site


def test_parse_duration() -> None:
    assert parse_duration("12h") == timedelta(hours=12)
    assert parse_duration("30d") == timedelta(days=30)
    assert parse_duration("2w") == timedelta(weeks=2)
    assert parse_duration("7") == timedelta(days=7)
    for bad in ("0d", "soon", "-3d", "3y"):
        with pytest.raises(FreshnessError):
            parse_duration(bad)


def test_record_dates_names_the_rule_for_each_field() -> None:
    dates = record_dates(
        {
            "fetched_at": "2026-11-01T00:00:00+00:00",
            "metadata": {
                "published_time": "2025-01-02",
                "http_last_modified": "Tue, 01 Sep 2026 10:00:00 GMT",
            },
        }
    )
    assert dates["published_at"] == "2025-01-02T00:00:00+00:00"
    assert dates["updated_at"] == "2026-09-01T10:00:00+00:00"
    assert dates["observed_at"] == "2026-11-01T00:00:00+00:00"
    assert dates["valid_as_of"] == dates["observed_at"]
    assert dates["rules"] == {
        "published_at": "page_metadata",
        "updated_at": "http_last_modified",
        "observed_at": "fetched_at",
        "valid_as_of": "observed_at",
    }


def test_record_dates_clamps_future_metadata_and_falls_back_without_observation() -> None:
    clamped = record_dates(
        {"fetched_at": "2026-01-01T00:00:00Z", "metadata": {"modified_time": "2030-01-01T00:00:00Z"}}
    )
    assert clamped["updated_at"] == "2026-01-01T00:00:00+00:00"
    unobserved = record_dates({"metadata": {"sitemap_lastmod": "2026-03-04"}})
    assert unobserved["observed_at"] is None
    assert unobserved["valid_as_of"] == "2026-03-04T00:00:00+00:00"
    assert unobserved["rules"]["valid_as_of"] == "updated_at"
    assert record_dates({})["rules"] == {}


def test_stale_after_resolution_order() -> None:
    assert stale_after_for("3d", "feed", "60d") == ("3d", "source")
    assert stale_after_for(None, "feed", "60d") == ("60d", "project")
    assert stale_after_for(None, "feed", None) == ("7d", "default:feed")
    assert stale_after_for(None, "auto", None) == (None, None)


def test_age_report_statuses() -> None:
    now = datetime(2026, 11, 30, tzinfo=UTC)
    records = [
        {
            "url": "https://a/1",
            "fetched_at": "2026-11-29T00:00:00Z",
            "metadata": {"docpull_project_source": "a"},
        },
        {
            "url": "https://a/2",
            "fetched_at": "2026-10-01T00:00:00Z",
            "metadata": {"docpull_project_source": "a"},
        },
        {
            "url": "https://b/1",
            "fetched_at": "2026-11-29T00:00:00Z",
            "metadata": {"docpull_project_source": "b"},
        },
    ]
    sources = [
        {"name": "a", "type": "auto", "stale_after": "30d", "stale_after_rule": "source"},
        {"name": "b", "type": "auto", "stale_after": "30d", "stale_after_rule": "source"},
        {"name": "c", "type": "auto", "stale_after": None, "stale_after_rule": None},
    ]
    report = {item["source_name"]: item for item in age_report(sources, records, now=now)}
    assert report["a"]["status"] == "aged"
    assert report["a"]["aged_urls"] == ["https://a/2"]
    assert report["b"]["status"] == "fresh"
    assert report["c"]["status"] == "no_policy"


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _install_site(monkeypatch, {"https://a.example.com/docs": "The limit is 100 requests per minute."})
    init_project(name="fresh", root=tmp_path)
    add_source("https://a.example.com/docs", name="alpha", root=tmp_path, stale_after="30d")
    sync_project(root=tmp_path, run_id="run_1")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _locked_record(root: Path) -> dict[str, Any]:
    line = (
        (root / ".docpull" / "runs" / "run_1" / "documents.jsonl").read_text(encoding="utf-8").splitlines()[0]
    )
    return json.loads(line)


def test_sync_writes_record_dates_and_config_round_trips(project: Path) -> None:
    record = _locked_record(project)
    assert record["metadata"]["dates"]["observed_at"]
    assert record["metadata"]["dates"]["rules"]["valid_as_of"] == "observed_at"
    config = yaml.safe_load((project / "docpull.yaml").read_text(encoding="utf-8"))
    assert config["sources"][0]["stale_after"] == "30d"
    assert "freshness" not in config
    assert load_project_config(project).sources[0].stale_after == "30d"
    with pytest.raises(ProjectError):
        add_source("https://b.example.com/docs", name="beta", root=project, stale_after="soon")


def test_outdated_by_age_and_aged_citations(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    record = _locked_record(project)
    observed = datetime.fromisoformat(record["metadata"]["dates"]["observed_at"])

    fresh = outdated_by_age(root=project, now=observed + timedelta(days=1))
    assert fresh["sources"][0]["status"] == "fresh"
    aged = outdated_by_age(root=project, now=observed + timedelta(days=31))
    assert aged["sources"][0]["status"] == "aged"
    assert aged["summary"] == {"aged": 1}

    start = record["content"].index("The limit")
    citation = {
        "id": "c1",
        "url": record["url"],
        "content_hash": record["content_hash"],
        "char_start": start,
        "char_end": start + len("The limit is 100 requests per minute."),
    }
    saved = project / "citations.json"
    saved.write_text(json.dumps({"citations": [citation]}), encoding="utf-8")
    payload = citation_impact([saved], root=project)
    # The fake fetcher stamps a fixed past fetched_at, so the unchanged passage is aged.
    assert payload["items"][0]["status"] == "valid"
    assert payload["items"][0]["aged"] is True
    assert payload["summary"]["aged"] == 1

    assert main(["outdated", "--by-age", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["mode"] == "age"


def test_max_content_age_flags_old_pages() -> None:
    now = datetime(2026, 11, 30, tzinfo=UTC)
    records = [
        {
            "url": "https://n/old",
            "fetched_at": "2026-11-29T00:00:00Z",
            "metadata": {"docpull_project_source": "news", "published_time": "2024-01-01"},
        },
        {
            "url": "https://n/new",
            "fetched_at": "2026-11-29T00:00:00Z",
            "metadata": {"docpull_project_source": "news", "modified_time": "2026-11-01"},
        },
        {
            "url": "https://n/undated",
            "fetched_at": "2026-11-29T00:00:00Z",
            "metadata": {"docpull_project_source": "news"},
        },
    ]
    sources = [{"name": "news", "type": "auto", "stale_after": None, "max_content_age": "365d"}]
    (item,) = age_report(sources, records, now=now)
    assert item["status"] == "aged"
    assert item["old_content_urls"] == ["https://n/old"]
    assert item["aged_urls"] == []
    assert item["undated_count"] == 1


def test_max_content_age_config_and_impact_flag(project: Path) -> None:
    config = yaml.safe_load((project / "docpull.yaml").read_text(encoding="utf-8"))
    config["freshness"] = {"max_content_age": "30d"}
    (project / "docpull.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    loaded = load_project_config(project)
    assert loaded.source_max_content_age(loaded.sources[0]) == "30d"
    # The fixture pages carry no page date, so content age is undated, not aged.
    report = outdated_by_age(root=project)
    assert report["sources"][0]["undated_count"] == 1
    assert report["sources"][0]["old_content_urls"] == []
