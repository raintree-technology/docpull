from __future__ import annotations

from pathlib import Path

from docpull_bench.cli import main
from docpull_bench.stale_citations import MUTATIONS, build_corpus, run_stale_citation_benchmark


def test_corpus_is_deterministic_and_labelled() -> None:
    first, second = build_corpus(seed=3), build_corpus(seed=3)
    assert first["v2"] == second["v2"]
    assert {fact.mutation for fact in first["facts"]} == set(MUTATIONS)
    for citation in first["citations"]:
        record = next(r for r in first["v1"] if r["url"] == citation["url"])
        assert record["content"][citation["char_start"] : citation["char_end"]] == citation["text"]


def test_lock_catches_what_no_lock_serves(tmp_path: Path) -> None:
    report = run_stale_citation_benchmark(tmp_path, semantic=False)
    arms = report["arms"]
    assert arms["no_lock"]["false_negative"] == report["truth_changed"] > 0
    assert arms["docpull_impact"]["recall"] == 1.0
    # Passage-level checks raise fewer false alarms than whole-page hashing.
    assert arms["docpull_impact"]["false_positive"] < arms["page_hash"]["false_positive"]
    assert arms["docpull_impact_semantic"]["status"] == "unsupported"


def test_cli_writes_report(tmp_path: Path) -> None:
    assert main(["stale-citations", "--output-dir", str(tmp_path), "--no-semantic", "--seed", "7"]) == 0
    assert "Stale-citation benchmark" in (tmp_path / "REPORT.md").read_text(encoding="utf-8")
    assert (tmp_path / "report.json").is_file()
