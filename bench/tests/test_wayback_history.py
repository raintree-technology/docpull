from __future__ import annotations

from docpull_bench.wayback_history import _score, numeric_citations, strip_frontmatter


def test_frontmatter_is_not_cited() -> None:
    page = (
        '---\ntitle: "Pricing"\ncrawled_at: "2026-12-01T03:16:04Z"\n---\n\n'
        "The Pro plan costs $20 per month.\n"
    )
    body = strip_frontmatter(page)
    assert body.startswith("The Pro plan")
    [citation] = numeric_citations("https://example.com/pricing", body)
    assert citation["text"] == "The Pro plan costs $20 per month."
    assert body[citation["char_start"] : citation["char_end"]] == citation["text"]


def test_stratified_labels_are_weighted_by_stratum_size() -> None:
    # 10 citations: 8 in "valid" (2 labelled, unchanged), 2 in "stale" (both labelled, changed).
    ids = {f"v{i}" for i in range(8)} | {"s0", "s1"}
    strata = {cid: ("stale" if cid.startswith("s") else "valid") for cid in ids}
    labels = {"v0": False, "v1": False, "s0": True, "s1": False}
    everything = _score(set(ids), ids, labels, strata)
    # Weighted: stale contributes 1 changed of 2; valid 8 unchanged. Precision 1/10.
    assert everything["precision"] == 0.1
    assert everything["recall"] == 1.0
    assert _score({"s0", "s1"}, ids, labels, strata)["precision"] == 0.5
