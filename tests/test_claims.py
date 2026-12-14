"""Claims v1: rules-only extraction, precision floors, diff, agreement, needs."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from docpull.claims import (
    EXTRACTOR_VERSION,
    RULE_CONFIDENCE,
    agreement,
    diff_claims,
    entity_id,
    extract_claims,
    parse_date,
    registrable_domain,
)
from docpull.context_needs import check_needs
from docpull.record_meta import annotate_record, infer_first_party, infer_kind

FIXTURES = Path(__file__).parent / "fixtures" / "claims" / "rules.jsonl"


def _record(text: str, url: str = "https://example.com/pricing", **meta: Any) -> dict[str, Any]:
    return {
        "url": url,
        "title": "Doc",
        "content": text,
        "content_hash": hashlib.sha256(text.encode()).hexdigest(),
        "metadata": {"record": meta} if meta else {},
    }


def _key(claim: dict[str, Any]) -> tuple[str, str, Any]:
    value = None if claim["attribute"] in {"clause_text", "accepted_answer"} else claim["value"]
    return claim["extractor"]["rule"], claim["attribute"], value


def test_each_rule_meets_its_precision_floor_on_labeled_cases() -> None:
    true_pos: Counter[str] = Counter()
    false_pos: Counter[str] = Counter()
    misses = []
    for line in FIXTURES.read_text(encoding="utf-8").splitlines():
        case = json.loads(line)
        meta = {"kind": case["kind"]} if case.get("kind") else {}
        claims = extract_claims(_record(case["text"], case.get("url", "https://example.com/pricing"), **meta))
        got = [_key(c) for c in claims]
        if "unit" in case:
            assert [c["unit"] for c in claims] == [case["unit"]], case["text"]
        if "entity" in case:
            assert [c["entity"]["name"] for c in claims] == [case["entity"]], case["text"]
        expected = [tuple(item) for item in case["expect"]]
        for item in got:
            if item in expected:
                expected.remove(item)
                true_pos[item[0]] += 1
            else:
                false_pos[item[0]] += 1
        misses.extend(expected)
    for rule, floor in RULE_CONFIDENCE.items():
        total = true_pos[rule] + false_pos[rule]
        assert total, f"no labeled cases exercise {rule}"
        assert true_pos[rule] / total >= floor, (rule, true_pos[rule], false_pos[rule])
    assert not misses


def test_claim_carries_span_entity_scope_and_valid_time() -> None:
    text = "# Pricing\n\n## Pro\n\nEffective January 15, 2027, Pro costs $20 per month."
    claims = extract_claims(_record(text))
    price = next(c for c in claims if c["attribute"] == "price")
    assert price["entity"]["name"] == "Pro"
    assert price["scope"] == {"per": "month"}
    assert price["valid"] == {"from": "2027-01-15"}
    assert text[price["span"]["char_start"] : price["span"]["char_end"]] == "$20 per month"
    assert price["span"]["content_hash"] == hashlib.sha256(text.encode()).hexdigest()
    assert price["extractor"] == {"rule": "price.amount_per", "confidence": 0.9, "version": EXTRACTOR_VERSION}


def test_claim_id_is_stable_across_value_changes_and_value_key_is_not() -> None:
    old = extract_claims(_record("## Pro\n\nPro costs $20 per month."))[0]
    new = extract_claims(_record("## Pro\n\nThe Pro plan now costs $25 per month."))[0]
    assert old["claim_id"] == new["claim_id"]
    assert old["value_key"] != new["value_key"]


def test_conflicting_values_in_one_document_produce_no_claim() -> None:
    text = (
        "## Limits\n\nThe rate limit is 100 requests per minute.\n\n"
        "The rate limit is 500 requests per minute."
    )
    assert [c for c in extract_claims(_record(text)) if c["attribute"].endswith("rate limit")] == []


def test_min_confidence_drops_rules_below_the_floor() -> None:
    text = "## Pro\n\nPro costs $20 per month. Cards cost 2.9% + 30¢."
    rules = {c["extractor"]["rule"] for c in extract_claims(_record(text), min_confidence=0.95)}
    assert rules == {"price.percent_fee"}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2027-03-01", "2027-03-01"),
        ("March 1, 2027", "2027-03-01"),
        ("1st March 2027", "2027-03-01"),
        ("Sept. 9, 2026", "2026-09-09"),
        ("June 2027", "2027-06"),
        ("Smarch 1, 2027", None),
    ],
)
def test_parse_date(text: str, expected: str | None) -> None:
    assert parse_date(text) == expected


def test_entity_ids_share_a_domain_across_subdomains() -> None:
    assert registrable_domain("https://docs.stripe.com/x") == "stripe.com"
    assert registrable_domain("https://api.example.co.uk/x") == "example.co.uk"
    assert entity_id("docs.stripe.com", "Pro plan") == entity_id("stripe.com", "pro  PLAN")


def _claim(url: str, value: int, *, first_party: bool | None = None) -> dict[str, Any]:
    record = _record(f"## Pro\n\nPro costs ${value} per month.", url)
    record["metadata"] = {"record": {"first_party": first_party}}
    return extract_claims(record)[0]


def test_diff_levels() -> None:
    url = "https://example.com/pricing"
    base = [_claim(url, 20)]
    assert diff_claims(base, base)["level"] == "none"
    assert diff_claims(base, base, changed_urls=[url])["level"] == "patch"
    extra = extract_claims(_record("## Pro\n\nPro costs $20 per month. Cards cost 2.9% + 30¢.", url))
    assert diff_claims(base, extra)["level"] == "minor"
    changed = diff_claims(base, [_claim(url, 25)])
    assert changed["level"] == "breaking"
    assert changed["changed"][0]["old"]["value"] == 20
    assert changed["changed"][0]["new"]["value"] == 25
    assert diff_claims(base, [])["summary"]["removed"] == 1


def test_agreement_reports_disputes_first_party_first() -> None:
    claims = [
        _claim("https://blog.other.org/review", 18, first_party=False),
        _claim("https://example.com/pricing", 20, first_party=True),
        _claim("https://example.com/plans", 20, first_party=True),
    ]
    # Entity ids are per domain, but agreement groups by entity name across sources.
    payload = agreement(claims)
    assert payload["summary"]["disagree"] == 1
    group = payload["groups"][0]
    assert group["values"][0]["value"] == 20
    assert group["values"][0]["first_party"] is True
    assert group["preferred"] == 20
    assert agreement(claims[1:])["summary"] == {"agree": 1, "disagree": 0, "single_source": 0, "groups": 1}


def test_needs_covered_disputed_uncovered() -> None:
    claims = [_claim("https://example.com/pricing", 20), _claim("https://other.org/pro", 22)]
    report = check_needs(
        [
            {"id": "pro", "entity": "Pro", "attribute": "price", "scope": {"per": "month"}},
            {"id": "pro-year", "entity": "Pro", "attribute": "price", "scope": {"per": "year"}},
        ],
        claims[:1],
    )
    assert [row["status"] for row in report["needs"]] == ["covered", "uncovered"]
    disputed = check_needs([{"id": "pro", "entity": "pro", "attribute": "price"}], claims)
    assert disputed["needs"][0]["status"] == "disputed"


def test_record_meta_kind_and_first_party() -> None:
    assert infer_kind("https://stripe.com/pricing", None) == ("pricing", "url_path")
    assert infer_kind("https://x.com/a", "feed") == ("feed", "source_type:feed")
    assert infer_kind("https://docs.x.dev/start", None) == ("docs", "url_host")
    assert infer_first_party("https://docs.stripe.com/a", "https://stripe.com/docs", None) == (
        True,
        "own_site",
    )
    assert infer_first_party("https://en.wikipedia.org/wiki/Stripe", None, None)[0] is False
    record = annotate_record(
        {"url": "https://example.com/terms", "metadata": {"site_name": "Example"}}, first_party=True
    )
    meta = record["metadata"]["record"]
    assert meta["kind"] == "policy"
    assert meta["publisher"] == "Example"
    assert (meta["first_party"], meta["first_party_rule"]) == (True, "source_config")


def test_project_sync_writes_claims_and_diff_classifies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from docpull.cli import main
    from docpull.project import add_source, diff_project, init_project, sync_project, update_project
    from tests.test_project_lifecycle import _install_site

    pages = {"https://a.example.com/pricing": "# Pricing\n\n## Pro\n\nPro costs $20 per month."}
    _install_site(monkeypatch, pages)
    init_project(name="demo", root=tmp_path)
    add_source("https://a.example.com/pricing", name="alpha", root=tmp_path)
    sync_project(root=tmp_path, run_id="run_1")
    run_dir = tmp_path / ".docpull" / "runs" / "run_1"
    rows = [json.loads(line) for line in (run_dir / "claims.jsonl").read_text().splitlines()]
    assert [(r["attribute"], r["value"]) for r in rows] == [("price", 20)]
    record = json.loads((run_dir / "documents.jsonl").read_text().splitlines()[0])
    assert record["metadata"]["record"]["kind"] == "pricing"
    assert record["metadata"]["record"]["first_party"] is True

    pages["https://a.example.com/pricing"] = "# Pricing\n\n## Pro\n\nPro costs $25 per month."
    update_project(root=tmp_path, run_id="run_2")
    payload = diff_project(root=tmp_path, from_run_id="run_1", to_run_id="run_2", claims=True)
    assert payload["claims"]["level"] == "breaking"

    monkeypatch.chdir(tmp_path)
    assert main(["claims", "--json"]) == 0
    assert main(["claims", "--agreement"]) == 0
    assert main(["claims", "--needs"]) == 0


def test_ci_needs_and_disputed_gates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import yaml

    from docpull.context_ci import run_context_ci
    from docpull.project import add_source, init_project, sync_project
    from tests.test_project_lifecycle import _install_site

    pages = {
        "https://a.example.com/pricing": "# Pricing\n\n## Pro\n\nPro costs $20 per month.",
        "https://b.example.org/review": "# Review\n\n## Pro\n\nPro costs $18 per month.",
    }
    _install_site(monkeypatch, pages)
    init_project(name="demo", root=tmp_path)
    add_source("https://a.example.com/pricing", name="alpha", root=tmp_path)
    add_source("https://b.example.org/review", name="beta", root=tmp_path)
    sync_project(root=tmp_path, run_id="run_1")
    config_path = tmp_path / "docpull.yaml"
    config = yaml.safe_load(config_path.read_text())
    config["needs"] = [
        {"id": "pro", "entity": "Pro", "attribute": "price"},
        {"id": "sla", "attribute": "uptime"},
    ]
    config["ci"]["max_disputed_claims"] = 0
    config_path.write_text(yaml.safe_dump(config, sort_keys=False))

    payload = run_context_ci(path=tmp_path)
    gates = {gate["name"]: gate for gate in payload["gates"]}
    assert gates["disputed_claims"]["status"] == "fail"
    assert gates["disputed_claims"]["value"] == 1
    assert gates["context_needs"]["status"] == "fail"
    assert gates["context_needs"]["details"]["needs"] == [
        {"id": "pro", "status": "disputed"},
        {"id": "sla", "status": "uncovered"},
    ]

    # A later scoped run is not what the lock pins, so it cannot hide the dispute.
    sync_project(root=tmp_path, run_id="run_2", source_name="alpha")
    gates = {gate["name"]: gate for gate in run_context_ci(path=tmp_path)["gates"]}
    assert gates["disputed_claims"]["value"] == 1


def test_ci_skips_claim_gates_by_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from docpull.context_ci import run_context_ci
    from docpull.project import add_source, init_project, sync_project
    from tests.test_project_lifecycle import _install_site

    _install_site(monkeypatch, {"https://a.example.com/pricing": "## Pro\n\nPro costs $20 per month."})
    init_project(name="demo", root=tmp_path)
    add_source("https://a.example.com/pricing", name="alpha", root=tmp_path)
    sync_project(root=tmp_path, run_id="run_1")
    names = {gate["name"] for gate in run_context_ci(path=tmp_path)["gates"]}
    assert not names & {"disputed_claims", "context_needs"}


def test_reliance_index_names_outputs_affected_by_a_claim_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from docpull.project import add_source, diff_project, init_project, sync_project, update_project
    from docpull.reliance import build_reliance
    from tests.test_project_lifecycle import _install_site

    url = "https://a.example.com/pricing"
    pages = {url: "# Pricing\n\n## Pro\n\nPro costs $20 per month."}
    _install_site(monkeypatch, pages)
    init_project(name="demo", root=tmp_path)
    add_source(url, name="alpha", root=tmp_path)
    sync_project(root=tmp_path, run_id="run_1")
    record = json.loads((tmp_path / ".docpull/runs/run_1/documents.jsonl").read_text().splitlines()[0])
    start = record["content"].index("Pro costs")
    answer = tmp_path / "answers" / "pricing.json"
    answer.parent.mkdir()
    answer.write_text(
        json.dumps(
            {
                "citations": [
                    {
                        "id": "c1",
                        "url": url,
                        "pack_version": "run_1",
                        "char_start": start,
                        "char_end": start + 25,
                    }
                ]
            }
        )
    )
    payload = build_reliance(root=tmp_path, paths=[answer])
    (claim_id,) = payload["claims"]
    assert payload["claims"][claim_id][0]["file"] == "answers/pricing.json"

    pages[url] = "# Pricing\n\n## Pro\n\nPro costs $25 per month."
    update_project(root=tmp_path, run_id="run_2")
    diff = diff_project(root=tmp_path, from_run_id="run_1", to_run_id="run_2", claims=True)["claims"]
    assert diff["summary"]["affected_outputs"] == 1
    assert diff["changed"][0]["relied_on_by"][0]["citation"] == "c1"


def test_syndication_groups_copies_across_sites_earliest_first() -> None:
    from docpull.record_meta import annotate_syndication

    body = " ".join(f"word{i} appears in the syndicated article body" for i in range(60))
    records = [
        {
            "url": "https://news.example.org/a",
            "content": body + " extra tail",
            "metadata": {"dates": {"published_at": "2026-05-02"}},
        },
        {
            "url": "https://origin.example.com/post",
            "content": body,
            "metadata": {"dates": {"published_at": "2026-05-01"}},
        },
        {"url": "https://origin.example.com/other", "content": "unrelated " * 200, "metadata": {}},
        {"url": "https://mirror.example.net/b", "content": "short text", "metadata": {}},
    ]
    assert annotate_syndication(records) == 1
    copy = records[0]["metadata"]["record"]["syndication"]
    original = records[1]["metadata"]["record"]["syndication"]
    assert copy["role"] == "copy" and original["role"] == "original"
    assert copy["original"] == "https://origin.example.com/post" == original["original"]
    assert "syndication" not in records[2]["metadata"].get("record", {})


def test_transcript_claims_keep_segment_time() -> None:
    text = (
        "# Transcript segment 3 (00:01:05.000-00:01:20.000)\n\n- Source: x\n- Segment: s3\n"
        "- Start: 00:01:05.000\n- End: 00:01:20.000\n\nThe rate limit is 100 requests per minute."
    )
    claims = extract_claims(_record(text, "https://talks.example/keynote.vtt#segment-3", kind="transcript"))
    assert claims and all(c["span"]["at"] == "00:01:05.000" for c in claims)


@pytest.mark.parametrize("stored", ['{"extractor": {"version": 4}}\n', ""])
def test_claims_of_an_older_extractor_are_extracted_again(tmp_path: Path, stored: str) -> None:
    """An older extractor that found nothing left an empty file, which carries no version."""
    from docpull.claims import run_claims

    record = {
        "document_id": "d",
        "url": "https://a.example.com/pricing",
        "title": "Pricing",
        "content": "# Pricing\n\nThe Pro plan costs $20 per month.",
        "content_hash": "h",
    }
    (tmp_path / "documents.jsonl").write_text(json.dumps(record) + "\n")
    (tmp_path / "claims.jsonl").write_text(stored)
    assert [claim["value"] for claim in run_claims(tmp_path)] == [20]
