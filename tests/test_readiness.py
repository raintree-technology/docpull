"""Tests for `docpull readiness`: AgentReady checks read from a recorded sync."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from docpull.project import add_source, init_project, sync_project
from docpull.readiness import (
    CHECKS,
    SPEC_VERSION,
    ReadinessError,
    run_readiness_cli,
    source_readiness,
)
from tests.test_project_lifecycle import _install_site


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    pages = {
        "https://a.example.com/docs": "A root",
        "https://a.example.com/docs/guide": "A guide",
        "https://b.example.com/docs": "B root",
    }
    _install_site(monkeypatch, pages)
    init_project(name="demo", root=tmp_path)
    add_source("https://a.example.com/docs", name="alpha", root=tmp_path)
    add_source("https://b.example.com/docs", name="beta", root=tmp_path)
    sync_project(root=tmp_path, run_id="run_1")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _run_dir(root: Path, run_id: str = "run_1") -> Path:
    return root / ".docpull" / "runs" / run_id


def _edit_health(root: Path, name: str, **fields: Any) -> None:
    path = _run_dir(root) / "source-health.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    for item in payload["sources"]:
        if item["source_name"] == name:
            item.update(fields)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _edit_records(root: Path, name: str, **metadata: Any) -> None:
    path = _run_dir(root) / "documents.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    for row in rows:
        if row["metadata"].get("docpull_project_source") == name:
            row["metadata"].update(metadata)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _write_errors(root: Path, errors: list[dict[str, Any]]) -> None:
    path = _run_dir(root) / "errors.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in errors), encoding="utf-8")


def _checks(payload: dict[str, Any], name: str) -> dict[str, dict[str, Any]]:
    source = next(s for s in payload["sources"] if s["source_name"] == name)
    return {check["id"]: check for check in source["checks"]}


def test_shape_and_honest_unknowns_for_a_plain_sync(project: Path) -> None:
    payload = source_readiness(project)

    assert payload["spec"] == SPEC_VERSION == "agentready-2.0"
    assert payload["run_id"] == "run_1"
    assert payload["run_origin"] == "lock"
    assert payload["local_read"] is True
    assert [s["source_name"] for s in payload["sources"]] == ["alpha", "beta"]
    source = payload["sources"][0]
    assert [c["id"] for c in source["checks"]] == [check_id for check_id, _, _ in CHECKS]
    for check in source["checks"]:
        assert set(check) == {"id", "strength", "title", "status", "evidence", "spec"}
        assert check["status"] in {"pass", "fail", "unknown"}
        assert check["spec"] == SPEC_VERSION
    assert set(source["summary"]) == {"pass", "fail", "unknown"}
    assert sum(source["summary"].values()) == len(CHECKS)

    checks = _checks(payload, "alpha")
    assert checks["AR-FIND-01"]["status"] == "pass"
    assert checks["AR-READ-01"]["status"] == "pass"
    # Nothing in a plain run records these signals, so they must not be guessed.
    for check_id in ("AR-FIND-03", "AR-FIND-04", "AR-READ-02", "AR-READ-07", "AR-READ-08", "AR-ACT-02"):
        assert checks[check_id]["status"] == "unknown", check_id
    assert "sitemap_found" in checks["AR-FIND-03"]["evidence"]
    assert source["fragile"] is False
    assert payload["summary"]["fragile_count"] == 0


def test_robots_blocks_fail_must_and_mark_fragile(project: Path) -> None:
    _edit_health(project, "alpha", robots_blocked_count=3)

    payload = source_readiness(project)

    check = _checks(payload, "alpha")["AR-FIND-01"]
    assert check["status"] == "fail"
    assert check["strength"] == "MUST"
    assert "3 page(s)" in check["evidence"]
    alpha = next(s for s in payload["sources"] if s["source_name"] == "alpha")
    assert alpha["fragile"] is True
    assert _checks(payload, "beta")["AR-FIND-01"]["status"] == "pass"


def test_js_only_pages_and_rendered_records_fail_read_01(project: Path) -> None:
    _edit_health(project, "alpha", js_required_count=2)
    _edit_records(project, "beta", rendered=True)

    payload = source_readiness(project)

    assert _checks(payload, "alpha")["AR-READ-01"]["status"] == "fail"
    assert "2 page(s) skipped as JS-only" in _checks(payload, "alpha")["AR-READ-01"]["evidence"]
    assert _checks(payload, "beta")["AR-READ-01"]["status"] == "fail"


def test_read_02_soft_404_and_retry_after(project: Path) -> None:
    _edit_health(project, "alpha", soft_404_count=1)
    _edit_health(project, "beta", soft_404_count=0)
    payload = source_readiness(project)
    assert _checks(payload, "alpha")["AR-READ-02"]["status"] == "fail"
    assert _checks(payload, "beta")["AR-READ-02"]["status"] == "pass"

    _write_errors(
        project,
        [
            {
                "source_name": "beta",
                "url": "https://b.example.com/x",
                "status_code": 429,
                "type": "fetch_failed",
            }
        ],
    )
    beta = _checks(source_readiness(project), "beta")["AR-READ-02"]
    assert beta["status"] == "fail"
    assert "without Retry-After" in beta["evidence"]

    _write_errors(
        project,
        [
            {
                "source_name": "beta",
                "url": "https://b.example.com/x",
                "status_code": 429,
                "retry_after_seconds": 30,
                "type": "fetch_failed",
            }
        ],
    )
    assert _checks(source_readiness(project), "beta")["AR-READ-02"]["status"] == "pass"

    _write_errors(project, [{"source_name": "beta", "url": "https://b.example.com/x", "error": "boom"}])
    assert _checks(source_readiness(project), "beta")["AR-READ-02"]["status"] == "unknown"


def test_soft_404_skip_reason_counts_are_read(project: Path) -> None:
    _edit_health(project, "alpha", skip_reasons={"soft_404": 2})
    assert _checks(source_readiness(project), "alpha")["AR-READ-02"]["status"] == "fail"


def test_sitemap_llms_and_catalog_signals(project: Path) -> None:
    _edit_health(
        project,
        "alpha",
        sitemap_found=True,
        llms_txt="https://a.example.com/llms.txt",
        ai_catalog=False,
    )
    _edit_health(project, "beta", discovery={"sitemap_found": False, "llms_txt": {"found": False}})

    payload = source_readiness(project)

    alpha = _checks(payload, "alpha")
    assert alpha["AR-FIND-03"]["status"] == "pass"
    assert alpha["AR-READ-07"]["status"] == "pass"
    assert "llms.txt" in alpha["AR-READ-07"]["evidence"]
    assert alpha["AR-FIND-04"]["status"] == "fail"
    assert alpha["AR-FIND-04"]["strength"] == "MAY"
    beta = _checks(payload, "beta")
    assert beta["AR-FIND-03"]["status"] == "fail"
    assert beta["AR-READ-07"]["status"] == "fail"
    assert beta["AR-FIND-04"]["status"] == "unknown"


def test_jsonld_only_facts(project: Path) -> None:
    _edit_records(project, "alpha", jsonld_only_facts=["price"])
    _edit_records(project, "beta", jsonld_only_facts=[])

    payload = source_readiness(project)

    assert _checks(payload, "alpha")["AR-READ-08"]["status"] == "fail"
    assert _checks(payload, "beta")["AR-READ-08"]["status"] == "pass"


def test_openapi_source_for_the_site_passes_act_02(project: Path) -> None:
    config_path = project / "docpull.yaml"
    text = config_path.read_text(encoding="utf-8")
    # Add a typed openapi source without syncing it: only config presence matters.
    import yaml

    raw = yaml.safe_load(text)
    raw["sources"].append({"name": "api", "url": "https://api.example.com/openapi.json", "type": "openapi"})
    config_path.write_text(yaml.safe_dump(raw), encoding="utf-8")

    payload = source_readiness(project, run_id="run_1")

    assert _checks(payload, "alpha")["AR-ACT-02"]["status"] == "pass"
    assert payload["run_origin"] == "given"


def test_carried_and_failed_sources_are_unknown(project: Path) -> None:
    _edit_health(project, "alpha", status="carried", robots_blocked_count=0)
    _edit_health(project, "beta", status="error")

    payload = source_readiness(project)

    for name in ("alpha", "beta"):
        checks = _checks(payload, name)
        for check_id in ("AR-FIND-01", "AR-READ-01", "AR-READ-02"):
            assert checks[check_id]["status"] == "unknown"
    assert "carried" in _checks(payload, "alpha")["AR-FIND-01"]["evidence"]


def test_cli_fail_on_exit_codes_and_output(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run_readiness_cli([]) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0].startswith("alpha ok pass=")
    assert "agentready-2.0" in out
    assert "not a site scan" in out

    _edit_health(project, "alpha", robots_blocked_count=1)
    _edit_health(project, "beta", sitemap_found=False)
    assert run_readiness_cli([]) == 0
    out = capsys.readouterr().out
    assert "alpha FRAGILE" in out
    assert "fails: AR-FIND-01" in out
    assert run_readiness_cli(["--fail-on", "must"]) == 1

    _edit_health(project, "alpha", robots_blocked_count=0)
    assert run_readiness_cli(["--fail-on", "must"]) == 0
    assert run_readiness_cli(["--fail-on", "should"]) == 1
    assert run_readiness_cli(["--fail-on", "none"]) == 0
    capsys.readouterr()

    assert run_readiness_cli(["--json", "--run", "run_1"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["spec"] == "agentready-2.0"
    assert payload["run_id"] == "run_1"


def test_missing_run_is_an_error(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(ReadinessError):
        source_readiness(project, run_id="nope")
    assert run_readiness_cli(["--run", "nope"]) == 1
    assert "Run does not exist" in capsys.readouterr().out


def test_sync_records_discovery_signals_in_source_health(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A crawl's discovery facts reach source-health.json, so readiness can use them."""
    from docpull import project as project_module

    _install_site(monkeypatch, {"https://a.example.com/docs": "A root"})
    signals = {"sitemap_found": True, "llms_txt": False, "ai_catalog": None, "soft_404_checked": True}
    fetcher_class = project_module.Fetcher
    monkeypatch.setattr(fetcher_class, "discovery_signals", lambda self: dict(signals), raising=False)
    init_project(name="demo", root=tmp_path)
    add_source("https://a.example.com/docs", name="alpha", root=tmp_path)
    sync_project(root=tmp_path, run_id="run_1")

    health = json.loads((_run_dir(tmp_path) / "source-health.json").read_text(encoding="utf-8"))
    item = health["sources"][0]
    assert item["sitemap_found"] is True and item["llms_txt"] is False
    assert "ai_catalog" not in item  # unknown stays out
    assert item["soft_404_count"] == 0  # detection ran and found nothing

    checks = _checks(source_readiness(tmp_path), "alpha")
    assert checks["AR-FIND-03"]["status"] == "pass"
    assert checks["AR-READ-07"]["status"] == "fail"
    assert checks["AR-FIND-04"]["status"] == "unknown"


def test_project_crawl_toggles_reach_the_fetcher(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from docpull import project as project_module
    from docpull.project import load_project_config

    _install_site(monkeypatch, {"https://a.example.com/docs": "A root"})
    seen: list[Any] = []
    original = project_module.Fetcher.__init__

    def spy(self: Any, config: Any) -> None:
        seen.append(config.crawl)
        original(self, config)

    monkeypatch.setattr(project_module.Fetcher, "__init__", spy)
    init_project(name="demo", root=tmp_path)
    add_source("https://a.example.com/docs", name="alpha", root=tmp_path)
    # Defaults stay out of docpull.yaml so existing files do not churn.
    assert "agent_files" not in (tmp_path / "docpull.yaml").read_text(encoding="utf-8")
    sync_project(root=tmp_path, run_id="run_1")
    assert seen[-1].agent_files is True and seen[-1].soft_404 is True

    config_path = tmp_path / "docpull.yaml"
    toggles = "crawl:\n  agent_files: false\n  soft_404: false\n"
    text = config_path.read_text(encoding="utf-8").replace("crawl:\n", toggles, 1)
    config_path.write_text(text, encoding="utf-8")
    assert load_project_config(tmp_path).crawl.agent_files is False
    sync_project(root=tmp_path, run_id="run_2")
    assert seen[-1].agent_files is False and seen[-1].soft_404 is False
