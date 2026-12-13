"""``org_policy`` CI gate: the locked run against a shared policy file."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from docpull.context_ci import run_context_ci
from docpull.project import add_source, init_project, sync_project
from tests.offline_site import edit_config, install_site, make_project, page
from tests.test_project_lifecycle import _install_site


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _install_site(
        monkeypatch,
        {
            "https://a.example.com/pricing": "# Pricing\n\nPro costs $20 per month.",
            "https://news.example.org/post": "# Post\n\nA story.",
        },
    )
    init_project(name="demo", root=tmp_path)
    add_source("https://a.example.com/pricing", name="alpha", root=tmp_path)
    add_source("https://news.example.org/post", name="beta", root=tmp_path)
    sync_project(root=tmp_path, run_id="run_1")
    return tmp_path


def _gates(root: Path, **kwargs: object) -> dict[str, dict]:
    return {gate["name"]: gate for gate in run_context_ci(path=root, **kwargs)["gates"]}


def test_gate_is_skipped_without_a_policy(project: Path) -> None:
    assert "org_policy" not in _gates(project)


def test_domain_and_license_rules_fail_the_gate(project: Path) -> None:
    (project / "org-policy.yaml").write_text(
        yaml.safe_dump({"allowed_domains": ["example.com"], "rights": {"require_license": True}}),
        encoding="utf-8",
    )
    config = yaml.safe_load((project / "docpull.yaml").read_text(encoding="utf-8"))
    config["ci"]["policy"] = "org-policy.yaml"
    (project / "docpull.yaml").write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")

    gate = _gates(project)["org_policy"]
    assert gate["status"] == "fail"
    rules = sorted((v.get("url"), v["rule"]) for v in gate["details"]["violations"])
    assert rules == [
        ("https://a.example.com/pricing", "no_declared_license"),
        ("https://news.example.org/post", "domain_not_allowed"),
        ("https://news.example.org/post", "no_declared_license"),
    ]


def test_cli_policy_flag_passes_a_satisfied_policy(project: Path) -> None:
    policy = project / "ok.yaml"
    policy.write_text(yaml.safe_dump({"denied_domains": ["evil.example"]}), encoding="utf-8")
    gate = _gates(project, cli_thresholds={"policy": str(policy)})["org_policy"]
    assert gate["status"] == "pass"


def test_budget_above_policy_fails(project: Path) -> None:
    policy = project / "budget.yaml"
    policy.write_text(yaml.safe_dump({"budget": {"maximum_paid_cost_usd": 1}}), encoding="utf-8")
    config = yaml.safe_load((project / "docpull.yaml").read_text(encoding="utf-8"))
    config["budget"] = {"maximum_paid_cost_usd": 5}
    (project / "docpull.yaml").write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    gate = _gates(project, cli_thresholds={"policy": str(policy)})["org_policy"]
    assert gate["status"] == "fail"
    assert gate["details"]["violations"][-1]["rule"] == "budget_above_policy"


@pytest.fixture
def denied_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, dict[str, Any]]:
    """A lock that pins one page from a domain the policy denies."""
    site = install_site(monkeypatch)
    a, b = "https://a.example.com/", "https://b.example.com/"
    site.update({a: page("index <a href='/privacy'>Privacy</a>"), a + "privacy": page("privacy policy")})
    site[b] = page("beta docs", "B")
    make_project(tmp_path, b=b)
    add_source(a, name="a", source_type="policy", root=tmp_path)
    (tmp_path / "policy.yml").write_text("schema_version: 1\ndenied_domains: [a.example.com]\n")
    edit_config(tmp_path, lambda config: config.update(ci={"policy": "policy.yml"}))
    sync_project(root=tmp_path, run_id="full")
    return tmp_path, site


def test_policy_gate_checks_the_locked_run_after_a_scoped_sync(
    denied_lock: tuple[Path, dict[str, Any]],
) -> None:
    root, _ = denied_lock
    sync_project(root=root, run_id="scoped", source_name="b")
    gate = _gates(root)["org_policy"]
    assert gate["status"] == "fail"
    assert "in 2 locked pages" in gate["message"]


def test_policy_gate_fails_when_the_locked_pages_are_missing(
    denied_lock: tuple[Path, dict[str, Any]],
) -> None:
    root, _ = denied_lock
    sync_project(root=root, run_id="scoped", source_name="b")
    (root / ".docpull/runs/full/documents.jsonl").unlink()
    assert _gates(root)["org_policy"]["status"] == "fail"


def test_ci_sync_that_loses_a_source_fails(denied_lock: tuple[Path, dict[str, Any]]) -> None:
    root, site = denied_lock
    site.update({url: 503 for url in site if "a.example" in url})
    gates = _gates(root, sync=True)
    assert gates["org_policy"]["status"] == "fail"
    assert gates["project_sync"]["status"] == "fail"
