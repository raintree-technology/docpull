"""Heading paths on query citations and cheap cross-source conflict flags."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from docpull import context_query, query_context
from docpull.context_query import build_query_index, serialize_query_result
from docpull.project import _read_context_lock, project_paths
from docpull.query_conflicts import find_conflicts
from tests.test_context_query import _files, _project

NESTED = (
    "# Guide\n\nIntro text.\n\n"
    "## Retries\n\nRetry with backoff.\n\n"
    "### Limits\n\n```bash\n# not a heading retry\necho retry\n```\n\n"
    "## Other\n\nRetry elsewhere.\n"
)


def _paths(result: dict[str, Any]) -> dict[str, list[str]]:
    return {item["text"]: item["citations"][0]["heading_path"] for item in result["results"]}


def test_heading_path_on_citations_nested_and_fence_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _project(tmp_path, monkeypatch, "nested", [(NESTED, "1.0")])
    result = query_context("retry", project_roots=[root], max_tokens=10000)
    paths = _paths(result)
    assert paths["Retry with backoff."] == ["Guide", "Retries"]
    assert paths["```bash\n# not a heading retry\necho retry\n```"] == ["Guide", "Retries", "Limits"]
    assert paths["Retry elsewhere."] == ["Guide", "Other"]
    for item in result["results"]:
        citation = item["citations"][0]
        assert NESTED[citation["char_start"] : citation["char_end"]] == item["text"]


def test_passage_under_matching_heading_ranks_first(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    content = "# Guide\n\n## Billing\n\nCall retry once.\n\n## Webhooks\n\nCall retry twice.\n"
    root = _project(tmp_path, monkeypatch, "rank", [(content, None)])
    texts = [item["text"] for item in query_context("retry webhooks", project_roots=[root])["results"]]
    assert texts.index("Call retry twice.") < texts.index("Call retry once.")


def _index(root: Path) -> Path:
    return next((root / ".docpull/search").glob("*.sqlite"))


def test_index_stores_heading_paths_and_old_schema_rebuilds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _project(tmp_path, monkeypatch, "idx", [(NESTED, "1.0")])
    index = _index(root)
    with sqlite3.connect(index) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == context_query._INDEX_SCHEMA
    indexed = query_context("retry", project_roots=[root], max_tokens=10000)
    index.rename(index.with_suffix(".off"))
    scanned = query_context("retry", project_roots=[root], max_tokens=10000)
    index.with_suffix(".off").rename(index)
    assert indexed == scanned

    # An index from the previous schema has no heading_path column.
    with sqlite3.connect(index) as conn:
        conn.execute("ALTER TABLE passages DROP COLUMN heading_path")
        conn.execute("PRAGMA user_version = 1")
    before = _files(root)
    assert query_context("retry", project_roots=[root], max_tokens=10000) == scanned
    assert _files(root) == before  # queries stay read-only and fall back to the scan

    lock = _read_context_lock(project_paths(root).context_lock)
    assert build_query_index(project_paths(root).state, lock)
    with sqlite3.connect(index) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == context_query._INDEX_SCHEMA

    def no_stage(*args: Any, **kwargs: Any) -> None:
        pytest.fail("Indexed query unpacked the artifact")

    monkeypatch.setattr(context_query, "stage_run_artifact", no_stage)
    assert query_context("retry", project_roots=[root], max_tokens=10000) == scanned


def _deep_doc(i: int) -> str:
    return (
        f"# Section {i} with a long heading title\n\n## Retry subsection {i} also titled at length\n\n"
        f"Retry backoff note {i}: {'wait ' * (i * 13 % 40)}\n"
    )


def test_budget_holds_with_heading_paths_utf8(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _project(tmp_path, monkeypatch, "deep", [(_deep_doc(i), None) for i in range(60)])
    for max_tokens in (256, 700, 1500, 3000):
        result = query_context("retry backoff", project_roots=[root], max_tokens=max_tokens, limit=100)
        size = len(serialize_query_result(result).encode("utf-8"))
        assert size == result["budget"]["used_tokens"] <= max_tokens
    assert all(item["citations"][0]["heading_path"] for item in result["results"])


def test_budget_holds_with_heading_paths_tiktoken(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tiktoken = pytest.importorskip("tiktoken")
    encoder = tiktoken.get_encoding("cl100k_base")
    root = _project(tmp_path, monkeypatch, "deeptok", [(_deep_doc(i), None) for i in range(60)])
    for max_tokens in (256, 700, 1500):
        result = query_context(
            "retry backoff", project_roots=[root], max_tokens=max_tokens, limit=100, tokenizer="tiktoken"
        )
        used = len(encoder.encode(serialize_query_result(result)))
        assert used <= max_tokens and result["budget"]["used_tokens"] >= used
        # 256 tokens may not fit one cited passage, depending on run-specific citation fields.
        if max_tokens >= 700:
            assert result["results"]


def _result(text: str, cid: str, url: str, version: str | None = None) -> dict[str, Any]:
    return {"text": text, "citations": [{"id": cid, "url": url, "version": version}], "omitted_citations": 0}


@pytest.mark.parametrize(
    ("left", "right", "term"),
    [
        (
            "The rate limit is 100 requests per minute.",
            "The rate limit is 50 requests per minute.",
            "rate limit",
        ),
        ("Access tokens expire after 1 hour.", "Access tokens expire after 30 minutes.", "tokens expiry"),
        ("Uploads: max 50 MB.", "Uploads: max 1 GB.", "max"),
        ("The default timeout is 30 seconds.", "The default timeout is 60s.", "default timeout"),
        ("Log retention is 30 days.", "Log retention is 90 days.", "log retention"),
    ],
)
def test_conflict_across_documents(left: str, right: str, term: str) -> None:
    conflicts = find_conflicts([_result(left, "c1", "https://a/1"), _result(right, "c2", "https://b/1")])
    assert [c["term"] for c in conflicts] == [term]
    assert [v["citation_id"] for v in conflicts[0]["values"]] == ["c1", "c2"]
    assert set(conflicts[0]["values"][0]) == {"value", "unit", "citation_id", "url", "version"}
    assert "different values" in conflicts[0]["reason"]


def test_conflict_across_versions_of_one_url() -> None:
    conflicts = find_conflicts(
        [
            _result("Request timeout: 30 seconds.", "c1", "https://a/1", "1.0"),
            _result("Request timeout: 2 minutes.", "c2", "https://a/1", "2.0"),
        ]
    )
    assert conflicts[0]["term"] == "request timeout"
    assert [(v["value"], v["unit"], v["version"]) for v in conflicts[0]["values"]] == [
        (30, "seconds", "1.0"),
        (2, "minutes", "2.0"),
    ]


@pytest.mark.parametrize(
    "pair",
    [
        # Same document, two passages.
        [("The timeout is 30 seconds.", "https://a/1"), ("The timeout is 60 seconds.", "https://a/1")],
        # Equal after unit normalization.
        [("The timeout is 60 seconds.", "https://a/1"), ("The timeout is 1 min.", "https://b/1")],
        [
            ("The rate limit is 60 requests per minute.", "https://a/1"),
            ("The rate limit is 1 req/s.", "https://b"),
        ],
        # Different key terms or qualifiers.
        [("Read timeout is 30 seconds.", "https://a/1"), ("Write timeout is 60 seconds.", "https://b/1")],
        [("The timeout is 30 seconds.", "https://a/1"), ("Tokens expire after 60 seconds.", "https://b/1")],
        # Different unit dimensions.
        [("The limit is 10 MB.", "https://a/1"), ("The limit is 10 seconds.", "https://b/1")],
        # Number in an unrelated sentence.
        [
            ("The timeout is configurable. Wait 30 seconds.", "https://a/1"),
            ("The timeout is 60 seconds.", "https://b"),
        ],
        # Version numbers are not values.
        [
            ("Timeout changed in v2.1 seconds ago.", "https://a/1"),
            ("Timeout changed in v3.0 seconds ago.", "https://b"),
        ],
        # Plans and tiers state several legitimate values.
        [
            ("Free plan rate limit is 10 requests per second.", "https://a"),
            ("Pro plan rate limit is 50 rps.", "https://b"),
        ],
        # Different scope after the unit.
        [("Uploads: max 5 MB per file.", "https://a/1"), ("Uploads: max 50 MB per request.", "https://b/1")],
        # One passage stating two values for the key is ambiguous.
        [
            ("Tokens expire after 1 hour. Tokens expire after 30 days.", "https://a"),
            ("Tokens expire after 2 hours.", "b"),
        ],
    ],
)
def test_no_false_conflicts(pair: list[tuple[str, str]]) -> None:
    results = [_result(text, f"c{i}", url) for i, (text, url) in enumerate(pair)]
    assert find_conflicts(results) == []


def test_query_adds_conflicts_only_when_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    a = _project(tmp_path, monkeypatch, "a", [("The default timeout is 30 seconds.", "1.0")])
    b = _project(tmp_path, monkeypatch, "b", [("The default timeout is 60 seconds.", "2.0")])
    result = query_context("timeout", project_roots=[a, b], max_tokens=4000)
    assert [c["term"] for c in result["conflicts"]] == ["default timeout"]
    ids = {item["citations"][0]["id"] for item in result["results"]}
    assert {v["citation_id"] for v in result["conflicts"][0]["values"]} == ids
    assert "conflicts" not in query_context("timeout", project_roots=[a], max_tokens=4000)

    sizes = set()
    for max_tokens in range(256, 2000, 3):
        payload = query_context("timeout", project_roots=[a, b], max_tokens=max_tokens)
        assert len(serialize_query_result(payload).encode("utf-8")) <= max_tokens
        assert not ("conflicts" in payload and "conflicts_omitted" in payload)
        if len(payload["results"]) == 2:
            sizes.add(("conflicts" in payload, payload.get("conflicts_omitted")))
    # Tight budgets keep both passages and count the flags they could not fit.
    assert {(True, None), (False, 1)} <= sizes


def test_conflicts_name_the_rule_that_fired() -> None:
    conflicts = find_conflicts(
        [
            _result("The rate limit is 100 requests per minute.", "c1", "https://a/1"),
            _result("The rate limit is 50 requests per minute.", "c2", "https://b/1"),
            _result("The default timeout is 30 seconds.", "c3", "https://a/1"),
            _result("The default timeout is 60 seconds.", "c4", "https://b/1"),
        ]
    )
    assert {c["term"]: c["rule"] for c in conflicts} == {
        "default timeout": "conflict.timeout",
        "rate limit": "conflict.rate_limit",
    }


@pytest.mark.parametrize(
    "pair",
    [
        [
            ("Before v2, the timeout was 30 seconds.", "https://a"),
            ("The timeout is 60 seconds.", "https://b"),
        ],
        [
            ("For example, set the timeout to 5 seconds.", "https://a"),
            ("The timeout is 30 seconds.", "https://b"),
        ],
        [("We recommend a timeout of 10 seconds.", "https://a"), ("The timeout is 30 seconds.", "https://b")],
        [
            ("Rate limit (Starter): 10 requests per second.", "https://a"),
            ("Rate limit (Scale): 100 requests per second.", "https://b"),
        ],
        [
            ("The timeout for uploads is 60 seconds.", "https://a"),
            ("The timeout for downloads is 30 seconds.", "https://b"),
        ],
    ],
)
def test_history_examples_tiers_and_gap_scopes_are_not_conflicts(pair: list[tuple[str, str]]) -> None:
    results = [_result(text, f"c{i}", url) for i, (text, url) in enumerate(pair)]
    assert find_conflicts(results) == []


def test_query_conflicts_off_switch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from docpull.project import ProjectQueryConfig, load_project_config, save_project_config

    a = _project(tmp_path, monkeypatch, "a", [("The default timeout is 30 seconds.", "1.0")])
    b = _project(tmp_path, monkeypatch, "b", [("The default timeout is 60 seconds.", "2.0")])
    assert "conflicts" in query_context("timeout", project_roots=[a, b], max_tokens=4000)

    config = load_project_config(b)
    save_project_config(b, config.model_copy(update={"query": ProjectQueryConfig(conflicts=False)}))
    for tokenizer in ("utf8", "tiktoken"):
        if tokenizer == "tiktoken":
            pytest.importorskip("tiktoken")
        payload = query_context("timeout", project_roots=[a, b], max_tokens=4000, tokenizer=tokenizer)
        assert len(payload["results"]) == 2
        assert "conflicts" not in payload and "conflicts_omitted" not in payload
