"""Tests for `docpull impact` and the citation_impact CI gate."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from docpull.cli import main
from docpull.context_ci import run_context_ci
from docpull.impact import ImpactError, citation_impact
from docpull.project import add_source, init_project, sync_project, update_project
from tests.test_project_lifecycle import _install_site


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, dict[str, str]]:
    pages = {
        "https://a.example.com/docs": "Intro paragraph.\n\nThe limit is 100 requests per minute.",
        "https://a.example.com/docs/guide": "Guide body stays the same.",
        "https://b.example.com/docs": "B root says tokens expire after 1 hour.",
    }
    _install_site(monkeypatch, pages)
    init_project(name="demo", root=tmp_path)
    add_source("https://a.example.com/docs", name="alpha", root=tmp_path)
    add_source("https://b.example.com/docs", name="beta", root=tmp_path)
    sync_project(root=tmp_path, run_id="run_1")
    return tmp_path, pages


def _records(root: Path, run_id: str) -> dict[str, dict[str, Any]]:
    path = root / ".docpull" / "runs" / run_id / "documents.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return {row["url"]: row for row in rows}


def _citation(record: dict[str, Any], passage: str, run_id: str = "run_1") -> dict[str, Any]:
    start = record["content"].index(passage)
    return {
        "id": f"cite_{record['url'].rsplit('/', 1)[-1]}_{start}",
        "pack_version": run_id,
        "url": record["url"],
        "content_hash": record["content_hash"],
        "char_start": start,
        "char_end": start + len(passage),
    }


def _save_citations(root: Path) -> Path:
    records = _records(root, "run_1")
    citations = [
        _citation(records["https://a.example.com/docs"], "The limit is 100 requests per minute."),
        _citation(records["https://a.example.com/docs/guide"], "Guide body stays the same."),
        _citation(records["https://b.example.com/docs"], "tokens expire after 1 hour"),
    ]
    path = root / "citations.json"
    path.write_text(json.dumps({"citations": citations}), encoding="utf-8")
    return path


def test_unchanged_corpus_keeps_every_citation_valid(project) -> None:
    root, _pages = project
    payload = citation_impact([_save_citations(root)], root=root)
    assert payload["summary"] == {
        "valid": 3,
        "stale": 0,
        "contradicted": 0,
        "reworded": 0,
        "broken": 0,
        "total": 3,
    }
    assert {item["reason"] for item in payload["items"]} == {"document unchanged"}


def test_changed_passage_is_stale_and_moved_passage_is_relocated(project) -> None:
    root, pages = project
    saved = _save_citations(root)
    pages["https://a.example.com/docs"] = "New intro.\n\nThe limit is 100 requests per minute."
    pages["https://b.example.com/docs"] = "B root says tokens expire after 24 hours."
    update_project(root=root, run_id="run_2")

    payload = citation_impact([saved], root=root)

    by_url = {item["url"]: item for item in payload["items"]}
    assert by_url["https://a.example.com/docs"]["status"] == "valid"
    assert by_url["https://a.example.com/docs"]["relocated"] is True
    assert by_url["https://a.example.com/docs/guide"]["reason"] == "document unchanged"
    # "1 hour" became "24 hours" in the same sentence: a contradiction, not a removal.
    assert by_url["https://b.example.com/docs"]["status"] == "contradicted"
    assert by_url["https://b.example.com/docs"]["old_values"] == {"hour": ["1"]}
    assert by_url["https://b.example.com/docs"]["new_values"] == {"hour": ["24"]}
    assert payload["target"]["run_id"] == "run_2"


def test_removed_url_is_broken_and_query_results_are_accepted(project) -> None:
    root, _pages = project
    query = {
        "results": [
            {
                "text": "Nothing like this exists",
                "citations": [{"id": "c1", "url": "https://gone.example.com/page", "content_hash": "x"}],
            }
        ]
    }
    path = root / "query.json"
    path.write_text(json.dumps(query), encoding="utf-8")
    payload = citation_impact([path], root=root)
    assert payload["items"][0]["status"] == "broken"


def test_basis_records_check_excerpts(project) -> None:
    root, pages = project
    basis = [
        {
            "basis_id": "b1",
            "claim_path": "limits.rate",
            "source_urls": ["https://a.example.com/docs"],
            "excerpts": [{"source_url": "https://a.example.com/docs", "text": "100 requests per minute"}],
        },
        {
            "basis_id": "b2",
            "claim_path": "auth.ttl",
            "source_urls": ["https://b.example.com/docs"],
            "excerpts": [{"source_url": "https://b.example.com/docs", "text": "expire after 1 hour"}],
        },
    ]
    path = root / "basis.ndjson"
    path.write_text("\n".join(json.dumps(item) for item in basis) + "\n", encoding="utf-8")
    pages["https://b.example.com/docs"] = "B root says tokens expire after 24 hours."
    update_project(root=root, run_id="run_2")

    payload = citation_impact([path], root=root)

    by_id = {item["id"]: item for item in payload["items"]}
    assert by_id["b1"]["status"] == "valid"
    assert by_id["b2"]["status"] == "stale"
    assert by_id["b2"]["stale_excerpts"] == ["expire after 1 hour"]


def test_pack_target_and_input_errors(project, tmp_path: Path) -> None:
    root, _pages = project
    saved = _save_citations(root)
    payload = citation_impact([saved], pack_dir=root / ".docpull" / "runs" / "run_1")
    assert payload["summary"]["valid"] == 3
    with pytest.raises(ImpactError, match="Invalid JSON"):
        bad = tmp_path / "bad.json"
        bad.write_text("{", encoding="utf-8")
        citation_impact([bad], root=root)
    with pytest.raises(ImpactError, match="mutually exclusive"):
        citation_impact([saved], root=root, run_id="run_1", pack_dir=root)


def test_impact_cli_exit_codes(project, monkeypatch, capsys) -> None:
    root, pages = project
    saved = _save_citations(root)
    monkeypatch.chdir(root)
    assert main(["impact", str(saved), "--output", "impact.json"]) == 0
    assert json.loads((root / "impact.json").read_text(encoding="utf-8"))["summary"]["valid"] == 3
    pages["https://b.example.com/docs"] = "changed"
    update_project(root=root, run_id="run_2")
    assert main(["impact", str(saved)]) == 1
    assert main(["impact", str(saved), "--fail-on", "broken"]) == 0
    assert main(["impact", str(saved), "--fail-on", "none", "--json"]) == 0
    assert main(["impact", "missing.json"]) == 2
    capsys.readouterr()


def test_ci_citation_gate_reads_project_config(project) -> None:
    root, pages = project
    _save_citations(root)
    config = (root / "docpull.yaml").read_text(encoding="utf-8")
    (root / "docpull.yaml").write_text(config + "ci:\n  citations:\n    - citations.json\n", encoding="utf-8")

    gates = {gate["name"]: gate for gate in run_context_ci(path=root)["gates"]}
    assert gates["citation_impact"]["status"] == "pass"

    pages["https://b.example.com/docs"] = "changed"
    update_project(root=root, run_id="run_2")
    gates = {gate["name"]: gate for gate in run_context_ci(path=root)["gates"]}
    assert gates["citation_impact"]["status"] == "fail"
    assert gates["citation_impact"]["value"] == 1
    assert (root / ".docpull" / "runs" / "run_2" / "impact.json").exists()

    gates = {
        gate["name"]: gate
        for gate in run_context_ci(path=root, cli_thresholds={"max_stale_citations": 1})["gates"]
    }
    assert gates["citation_impact"]["status"] == "pass"


def test_ci_citation_gate_skips_without_config(project) -> None:
    root, _pages = project
    gates = {gate["name"]: gate for gate in run_context_ci(path=root)["gates"]}
    assert gates["citation_impact"]["status"] == "skip"


@pytest.mark.asyncio
async def test_mcp_context_impact_takes_inline_citations(project) -> None:
    pytest.importorskip("mcp")
    from docpull.mcp import server as mcp_server

    root, _pages = project
    citations = json.loads(_save_citations(root).read_text(encoding="utf-8"))["citations"]
    ok = await mcp_server._dispatch_tool(
        "context_impact", {"citations": citations, "project_root": str(root)}
    )
    assert ok.is_error is False
    assert ok.data is not None
    assert ok.data["summary"]["valid"] == 3
    bad = await mcp_server._dispatch_tool("context_impact", {"citations": []})
    assert bad.is_error is True


def test_whitespace_only_change_counts_as_relocated_and_bad_results_are_skipped() -> None:
    from docpull.impact import _collect, _passage_in

    assert _passage_in("limit is  100\nrequests", "The limit is 100 requests.") == -1
    assert _passage_in("limit is 100", "The limit is 100 requests.") == 4
    citations: list[dict[str, Any]] = []
    _collect({"results": ["junk", {"citations": ["junk", {"url": "u"}]}]}, citations, [])
    assert citations == [{"url": "u", "text": None}]


DOC = "https://d.example.com/docs"
OLD_DOC = (
    "# API\n\n## Rate limits\n\nThe limit is 100 requests per minute for each key.\n\n"
    "## Auth\n\nTokens expire after 1 hour unless refreshed.\n"
)


@pytest.fixture
def headed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, dict[str, str], Path]:
    pages = {DOC: OLD_DOC}
    _install_site(monkeypatch, pages)
    init_project(name="headed", root=tmp_path)
    add_source(DOC, name="delta", root=tmp_path)
    sync_project(root=tmp_path, run_id="run_1")
    record = _records(tmp_path, "run_1")[DOC]
    citations = [
        _citation(record, "The limit is 100 requests per minute for each key."),
        _citation(record, "Tokens expire after 1 hour unless refreshed."),
    ]
    saved = tmp_path / "citations.json"
    saved.write_text(json.dumps({"citations": citations}), encoding="utf-8")
    return tmp_path, pages, saved


def _items(payload: dict[str, Any]) -> list[dict[str, Any]]:
    return sorted(payload["items"], key=lambda item: int(str(item["id"]).rsplit("_", 1)[-1]))


def test_number_change_is_contradicted_with_values_candidate_and_section(headed) -> None:
    root, pages, saved = headed
    pages[DOC] = OLD_DOC.replace("100 requests", "1000 requests")
    update_project(root=root, run_id="run_2")

    payload = citation_impact([saved], root=root)

    limit, auth = _items(payload)
    assert limit["status"] == "contradicted"
    assert limit["old_values"] == {"request": ["100"]}
    assert limit["new_values"] == {"request": ["1000"]}
    assert limit["section"] == ["API", "Rate limits"]
    new_content = pages[DOC]
    candidate = limit["candidate"]
    assert candidate["text"] == "The limit is 1000 requests per minute for each key."
    assert new_content[candidate["char_start"] : candidate["char_end"]] == candidate["text"]
    assert auth["status"] == "valid"
    assert payload["summary"]["contradicted"] == 1
    assert payload["summary"]["reworded"] == 0


def test_same_claims_different_wording_is_reworded(headed) -> None:
    root, pages, saved = headed
    pages[DOC] = OLD_DOC.replace(
        "The limit is 100 requests per minute for each key.",
        "The limit for each key is 100 requests per minute.",
    )
    update_project(root=root, run_id="run_2")

    limit, _auth = _items(citation_impact([saved], root=root))
    assert limit["status"] == "reworded"
    assert limit["change"] == "reworded"
    assert limit["rule"] == "claims.unchanged"
    assert limit["claims"]
    assert "old_values" not in limit


def test_same_numbers_without_claims_stays_stale_reworded(headed) -> None:
    root, pages, saved = headed
    pages[DOC] = OLD_DOC.replace(
        "The limit is 100 requests per minute for each key.",
        "The limit for each key is 100 requests per minute.",
    )
    update_project(root=root, run_id="run_2")

    limit, _auth = _items(citation_impact([saved], root=root, values=False))
    assert limit["status"] == "stale"
    assert limit["change"] == "reworded"


def test_removed_passage_is_stale_removed(headed) -> None:
    root, pages, saved = headed
    pages[DOC] = (
        "# API\n\n## Rate limits\n\nSee the dashboard.\n\n"
        "## Auth\n\nTokens expire after 1 hour unless refreshed.\n"
    )
    update_project(root=root, run_id="run_2")

    limit, auth = _items(citation_impact([saved], root=root))
    assert limit["status"] == "stale"
    assert limit["change"] == "removed"
    assert limit["section"] == ["API", "Rate limits"]
    assert auth["status"] == "valid"


def test_candidate_prefers_the_same_heading_section(headed) -> None:
    root, pages, saved = headed
    pages[DOC] = (
        "# API\n\n## Rate limits\n\nEach key may send 100 requests per minute.\n\n"
        "## Legacy\n\nThe limit is 5 requests per minute for each key.\n\n"
        "## Auth\n\nTokens expire after 1 hour unless refreshed.\n"
    )
    update_project(root=root, run_id="run_2")

    limit, _auth = _items(citation_impact([saved], root=root))
    assert limit["candidate"]["text"] == "Each key may send 100 requests per minute."
    # Same number, unit and bound in other words: reworded without a model.
    assert (limit["status"], limit["rule"]) == ("reworded", "overlap.same_facts")


def test_extract_values_ignores_versions_and_dates() -> None:
    from docpull.impact import extract_values

    assert extract_values("Wait 30s, then 1 hour; upload 50 MB for $10 at 1.5x.") == {
        "second": ["30"],
        "hour": ["1"],
        "mb": ["50"],
        "$": ["10"],
        "x": ["1.5"],
    }
    assert extract_values("Use v2.1 or 1.2.3 since 2024-01-05 and Jan 5, 2024.") == {}
    assert extract_values("Up to 1,000 requests") == {"request": ["1000"]}


def _fake_embedder(similar: bool) -> Any:
    def factory(_model: str, _cache: Path) -> Any:
        def embed(texts: list[str]) -> list[list[float]]:
            if similar:
                return [[1.0, 0.0] for _ in texts]
            return [[1.0, 0.0], [0.0, 1.0]][: len(texts)]

        return embed

    return factory


def test_semantic_tier_marks_paraphrase_reworded(headed, monkeypatch: pytest.MonkeyPatch) -> None:
    from docpull import vectors

    root, pages, saved = headed
    pages[DOC] = OLD_DOC.replace(
        "Tokens expire after 1 hour unless refreshed.", "Unrefreshed credentials lapse in 1 hour."
    )
    update_project(root=root, run_id="run_2")

    lexical = _items(citation_impact([saved], root=root))[1]
    assert lexical["status"] == "stale"
    assert lexical["change"] == "removed"

    monkeypatch.setattr(vectors, "embedder_factory", _fake_embedder(similar=True))
    payload = citation_impact([saved], root=root, semantic=True)
    auth = _items(payload)[1]
    assert auth["status"] == "reworded"
    assert auth["semantic_similarity"] == 1.0
    assert payload["semantic"] is True
    assert payload["summary"]["reworded"] == 1

    monkeypatch.setattr(vectors, "embedder_factory", _fake_embedder(similar=False))
    auth = _items(citation_impact([saved], root=root, semantic=True))[1]
    assert auth["status"] == "stale"
    assert auth["semantic_similarity"] == 0.0


def test_semantic_tier_number_change_wins(headed, monkeypatch: pytest.MonkeyPatch) -> None:
    from docpull import vectors

    root, pages, saved = headed
    pages[DOC] = OLD_DOC.replace(
        "Tokens expire after 1 hour unless refreshed.", "Unrefreshed credentials lapse in 2 hours."
    )
    update_project(root=root, run_id="run_2")
    monkeypatch.setattr(vectors, "embedder_factory", _fake_embedder(similar=True))

    auth = _items(citation_impact([saved], root=root, semantic=True))[1]
    assert auth["status"] == "contradicted"
    assert auth["old_values"] == {"hour": ["1"]}
    assert auth["new_values"] == {"hour": ["2"]}


def test_semantic_without_vectors_raises_install_hint(headed, monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib.util

    from docpull import vectors

    root, _pages, saved = headed
    monkeypatch.setattr(vectors, "embedder_factory", vectors.fastembed_embedder)
    real_find_spec = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name, *a: None if name == "fastembed" else real_find_spec(name, *a),
    )
    with pytest.raises(ImpactError, match=r"docpull\[vectors\]"):
        citation_impact([saved], root=root, semantic=True)


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("stale", {"stale": True, "contradicted": False, "broken": False, "none": False}),
        ("contradicted", {"stale": True, "contradicted": True, "broken": False, "none": False}),
        ("broken", {"stale": True, "contradicted": True, "broken": True, "none": False}),
        ("reworded", {"stale": False, "contradicted": False, "broken": False, "none": False}),
        ("valid", {"stale": False, "contradicted": False, "broken": False, "none": False}),
    ],
)
def test_fail_on_matrix(status: str, expected: dict[str, bool]) -> None:
    from docpull.impact import IMPACT_STATUSES, impact_fails

    summary = {**dict.fromkeys(IMPACT_STATUSES, 0), status: 1, "total": 1}
    assert {level: impact_fails(summary, level) for level in expected} == expected


def test_impact_cli_fail_on_contradicted(headed, monkeypatch, capsys) -> None:
    root, pages, saved = headed
    monkeypatch.chdir(root)
    pages[DOC] = OLD_DOC.replace("100 requests", "1000 requests")
    update_project(root=root, run_id="run_2")
    assert main(["impact", str(saved)]) == 1
    assert main(["impact", str(saved), "--fail-on", "contradicted"]) == 1
    assert main(["impact", str(saved), "--fail-on", "broken"]) == 0
    out = capsys.readouterr().out
    assert "contradicted=1" in out

    pages[DOC] = OLD_DOC.replace(
        "The limit is 100 requests per minute for each key.",
        "The limit for each key is 100 requests per minute.",
    )
    update_project(root=root, run_id="run_3")
    assert main(["impact", str(saved), "--fail-on", "contradicted"]) == 0
    # Every fact in the passage is unchanged, so the rewording is not a failure.
    assert main(["impact", str(saved)]) == 0
    assert main(["impact", str(saved), "--no-values"]) == 1


def test_ci_gate_counts_contradicted_but_not_reworded(headed, monkeypatch: pytest.MonkeyPatch) -> None:
    from docpull import vectors

    root, pages, saved = headed
    pages[DOC] = OLD_DOC.replace("100 requests", "1000 requests").replace(
        "Tokens expire after 1 hour unless refreshed.", "Unrefreshed credentials lapse in 1 hour."
    )
    update_project(root=root, run_id="run_2")
    monkeypatch.setattr(vectors, "embedder_factory", _fake_embedder(similar=True))

    payload = run_context_ci(
        path=root, cli_thresholds={"citations": (str(saved),), "citation_semantic": True}
    )
    gate = {gate["name"]: gate for gate in payload["gates"]}["citation_impact"]
    assert gate["status"] == "fail"
    assert gate["value"] == 1
    assert gate["details"] == {
        "valid": 0,
        "stale": 0,
        "contradicted": 1,
        "reworded": 1,
        "broken": 0,
        "total": 2,
    }
    assert payload["thresholds"]["citation_semantic"] is True

    payload = run_context_ci(path=root, cli_thresholds={"citations": (str(saved),)})
    gate = {gate["name"]: gate for gate in payload["gates"]}["citation_impact"]
    assert gate["value"] == 2
    assert gate["details"]["stale"] == 1


def test_ci_cli_accepts_citation_semantic_flag(headed, monkeypatch: pytest.MonkeyPatch) -> None:
    from docpull import context_ci

    root, _pages, saved = headed
    seen: dict[str, Any] = {}

    def fake_run(**kwargs: Any) -> dict[str, Any]:
        seen.update(kwargs["cli_thresholds"])
        raise context_ci.ContextCIError("stop")

    monkeypatch.setattr(context_ci, "run_context_ci", fake_run)
    assert context_ci.run_context_ci_cli([str(root), "--citations", str(saved), "--citation-semantic"]) == 1
    assert seen["citation_semantic"] is True


def test_contradicted_and_reworded_items_name_their_rule(headed) -> None:
    root, pages, saved = headed
    pages[DOC] = OLD_DOC.replace("100 requests", "1000 requests").replace(
        "Tokens expire after 1 hour unless refreshed.", "Unless refreshed, tokens expire after 1 hour."
    )
    update_project(root=root, run_id="run_2")

    payload = citation_impact([saved], root=root)
    limit, auth = _items(payload)
    assert (limit["status"], limit["rule"]) == ("contradicted", "values.changed_same_unit")
    assert (auth["status"], auth["change"], auth["rule"]) == ("reworded", "reworded", "claims.unchanged")
    assert payload["values"] is True


def test_no_values_turns_contradicted_into_stale_reworded(headed, monkeypatch, capsys) -> None:
    root, pages, saved = headed
    pages[DOC] = OLD_DOC.replace("100 requests", "1000 requests")
    update_project(root=root, run_id="run_2")

    payload = citation_impact([saved], root=root, values=False)
    limit, _auth = _items(payload)
    assert (limit["status"], limit["change"], limit["rule"]) == (
        "stale",
        "reworded",
        "overlap.values_unchecked",
    )
    assert "old_values" not in limit
    assert payload["values"] is False and payload["summary"]["contradicted"] == 0

    monkeypatch.chdir(root)
    assert main(["impact", str(saved), "--no-values", "--fail-on", "contradicted"]) == 0
    assert main(["impact", str(saved), "--fail-on", "contradicted"]) == 1
    capsys.readouterr()


def test_labels_code_and_added_values_are_not_contradictions() -> None:
    from docpull.impact import _value_change, extract_values

    assert extract_values("Step 3: see section 4.2 and table 2.") == {}
    assert extract_values("Set `amount=2000` in the request.") == {}
    assert (
        _value_change("Tokens expire after 1 hour.", "Tokens expire after 1 hour, or 24 hours offline.")
        is None
    )
    assert _value_change("Tokens expire after 1 hour.", "Tokens expire after 2 hours.") is not None


def test_ci_comment_out_leads_with_changed_citations(project, monkeypatch: pytest.MonkeyPatch) -> None:
    from docpull.context_ci import PR_COMMENT_MARKER

    root, pages = project
    _save_citations(root)
    config = (root / "docpull.yaml").read_text(encoding="utf-8")
    (root / "docpull.yaml").write_text(config + "ci:\n  citations:\n    - citations.json\n", encoding="utf-8")
    pages["https://b.example.com/docs"] = "changed"
    update_project(root=root, run_id="run_2")

    comment = root / "out" / "comment.md"
    monkeypatch.chdir(root)
    assert main(["ci", str(root), "--comment-out", str(comment)]) == 1
    text = comment.read_text(encoding="utf-8")
    assert text.startswith(PR_COMMENT_MARKER)
    assert "1 cited claim changed upstream" in text
    assert "https://b.example.com/docs" in text
    assert "| stale |" in text or "| broken |" in text


@pytest.mark.parametrize(
    ("passage", "candidate", "same"),
    [
        ("Files can be at most 50 MB each.", "The maximum size of each file is 50 MB.", True),
        ("Files can be at most 50 MB each.", "Files must be at least 50 MB each.", False),
        ("Failed requests are retried 3 times.", "Failed requests are not retried 3 times.", False),
        ("Files can be at most 50 MB each.", "Files can be at most 50 GB each.", False),
        ("Use the sandbox for testing.", "Use the sandbox for testing only.", False),
        ("Logs are kept for 30 days.", "Billing runs every 30 days for each account.", False),
    ],
)
def test_same_facts_guards(passage: str, candidate: str, same: bool) -> None:
    from docpull.impact import extract_values, same_facts

    assert (bool(extract_values(passage)) and same_facts(passage, candidate)) is same
