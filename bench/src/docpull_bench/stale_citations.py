"""Stale-citation benchmark: how often saved agent citations go stale unnoticed.

An agent answers from context captured at version 1 of a documentation set and
saves its citations. The documentation then changes (version 2) in labelled ways.
The question is how many of those saved citations now point at facts that are no
longer true, and how many of them each approach catches:

- ``no_lock``: the agent keeps serving its saved answers. Nothing is checked.
- ``page_hash``: refetch each cited page and flag the citation when the page's
  hash changed or the page is gone (a typical cache-invalidation check).
- ``docpull_impact``: ``docpull impact`` against the new corpus (default tier:
  word overlap, numbers, claims and the same-facts check; no model).
- ``docpull_impact_semantic``: the same with ``semantic=True`` (needs
  ``docpull[vectors]``; skipped when unavailable, never scored as a loss).

The corpus is generated deterministically from the templates below, so every
number in the report is reproducible from the seed and the DocPull version.
The benchmark measures stale-citation detection on a controlled corpus. It does
not measure live agents, retrieval quality, or any other product.
"""

from __future__ import annotations

import hashlib
import json
import random
from dataclasses import dataclass
from pathlib import Path
from typing import Any

BENCHMARK_ID = "docpull-stale-citations"
BENCHMARK_VERSION = "1.0.0"

# Mutation classes. ``truth_changed`` marks the ones where the cited fact is no
# longer true in version 2, so a citation to it should be flagged.
MUTATIONS: dict[str, bool] = {
    "unchanged_page": False,
    "unchanged_on_edited_page": False,
    "reworded_same_values": False,
    "moved_within_page": False,
    "value_changed": True,
    "removed": True,
    "page_removed": True,
}

# (topic, unit, values, original template, reworded template). Each topic has its
# own vocabulary, as separate paragraphs in real documentation do.
_TOPICS = (
    (
        "rate limit",
        "requests per minute",
        (60, 100, 300, 600, 1000),
        "{S} accepts up to {v} requests per minute per API key; extra requests get HTTP 429.",
        "Each API key may send {v} requests per minute to {S}. Requests over the limit receive HTTP 429.",
    ),
    (
        "token expiry",
        "minutes",
        (15, 30, 60, 90, 120),
        "Access tokens issued by {S} expire after {v} minutes and must be refreshed.",
        "Refresh access tokens from {S} before they expire; they are valid for {v} minutes.",
    ),
    (
        "webhook retries",
        "attempts",
        (3, 5, 8, 10, 12),
        "{S} retries failed webhook deliveries up to {v} attempts with exponential backoff.",
        "Failed webhook deliveries from {S} are retried with exponential backoff, up to {v} attempts.",
    ),
    (
        "upload size",
        "MB",
        (10, 25, 50, 100, 250),
        "Files uploaded to {S} can be at most {v} MB each.",
        "The maximum size of each file uploaded to {S} is {v} MB.",
    ),
    (
        "request timeout",
        "seconds",
        (10, 30, 60, 90, 120),
        "{S} closes requests that run longer than {v} seconds with a timeout error.",
        "Requests to {S} that take more than {v} seconds fail with a timeout error.",
    ),
    (
        "batch size",
        "items",
        (50, 100, 250, 500, 1000),
        "Batch endpoints in {S} accept up to {v} items per call.",
        "A single batch call to {S} can include at most {v} items.",
    ),
    (
        "log retention",
        "days",
        (7, 14, 30, 90, 365),
        "{S} keeps request logs for {v} days before deleting them.",
        "Request logs in {S} are deleted after {v} days of retention.",
    ),
    (
        "session length",
        "hours",
        (1, 4, 8, 12, 24),
        "Dashboard sessions for {S} sign out after {v} hours of inactivity.",
        "After {v} hours of inactivity, dashboard sessions for {S} are signed out.",
    ),
)
_SUBJECTS = (
    "the Payments API",
    "the Search API",
    "the Files API",
    "the Events API",
    "the Admin API",
    "the Reports API",
    "the Billing API",
    "the Identity API",
    "the Messaging API",
    "the Storage API",
)
_FILLER = (
    "This section describes behaviour for production accounts.",
    "Sandbox accounts follow the same rules unless stated otherwise.",
    "See the changelog for the history of this page.",
)


@dataclass(frozen=True)
class Fact:
    fact_id: str
    page: int
    topic_index: int
    old_value: int
    new_value: int
    mutation: str

    def sentence(self, value: int, subject: str) -> str:
        return _fill(_TOPICS[self.topic_index][3], value, subject)

    def reworded(self, value: int, subject: str) -> str:
        return _fill(_TOPICS[self.topic_index][4], value, subject)


def _fill(template: str, value: int, subject: str) -> str:
    text = template.replace("{v}", str(value)).replace("{S}", subject)
    return text[0].upper() + text[1:]


def _plan(seed: int, pages: int, facts_per_page: int) -> list[Fact]:
    """Assign one mutation per fact. Pages 0-2 stay untouched; the last page is removed."""
    rng = random.Random(seed)
    edited_mutations = [
        "unchanged_on_edited_page",
        "reworded_same_values",
        "moved_within_page",
        "value_changed",
        "removed",
    ]
    facts: list[Fact] = []
    for page in range(pages):
        topics = rng.sample(range(len(_TOPICS)), facts_per_page)
        for slot, topic_index in enumerate(topics):
            old_value, new_value = rng.sample(_TOPICS[topic_index][2], 2)
            if page < 3:
                mutation = "unchanged_page"
            elif page == pages - 1:
                mutation = "page_removed"
            else:
                mutation = edited_mutations[(page + slot) % len(edited_mutations)]
            facts.append(
                Fact(
                    fact_id=f"p{page:02d}f{slot}",
                    page=page,
                    topic_index=topic_index,
                    old_value=old_value,
                    new_value=new_value if mutation == "value_changed" else old_value,
                    mutation=mutation,
                )
            )
    return facts


def _page_url(page: int) -> str:
    return f"https://docs.bench.example/api/{page:02d}"


def _render(page: int, facts: list[Fact], version: int) -> str | None:
    subject = _SUBJECTS[page % len(_SUBJECTS)]
    if version == 2 and any(f.mutation == "page_removed" for f in facts):
        return None
    paragraphs = [f"# {subject.removeprefix('the ')} limits", _FILLER[page % len(_FILLER)]]
    body: list[str] = []
    moved: list[str] = []
    for fact in facts:
        if version == 1:
            body.append(fact.sentence(fact.old_value, subject))
            continue
        if fact.mutation == "removed":
            continue
        if fact.mutation == "reworded_same_values":
            body.append(fact.reworded(fact.old_value, subject))
        elif fact.mutation == "moved_within_page":
            moved.append(fact.sentence(fact.old_value, subject))
        else:
            body.append(fact.sentence(fact.new_value, subject))
    paragraphs.extend(body)
    if version == 2 and any(f.mutation != "unchanged_page" for f in facts):
        paragraphs.append("## Notes")
        paragraphs.append("Limits were reviewed this quarter.")
    paragraphs.extend(moved)
    return "\n\n".join(paragraphs) + "\n"


def build_corpus(seed: int = 7, pages: int = 10, facts_per_page: int = 5) -> dict[str, Any]:
    """Return both corpus versions, the labelled facts, and v1 citations to every fact."""
    facts = _plan(seed, pages, facts_per_page)
    by_page: dict[int, list[Fact]] = {}
    for fact in facts:
        by_page.setdefault(fact.page, []).append(fact)
    versions: dict[int, list[dict[str, Any]]] = {1: [], 2: []}
    for version in (1, 2):
        for page, page_facts in sorted(by_page.items()):
            content = _render(page, page_facts, version)
            if content is None:
                continue
            versions[version].append(
                {
                    "url": _page_url(page),
                    "title": f"API {page:02d}",
                    "content": content,
                    "content_hash": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                }
            )
    v1_by_url = {record["url"]: record for record in versions[1]}
    citations = []
    for fact in facts:
        record = v1_by_url[_page_url(fact.page)]
        text = fact.sentence(fact.old_value, _SUBJECTS[fact.page % len(_SUBJECTS)])
        start = record["content"].index(text)
        citations.append(
            {
                "id": fact.fact_id,
                "url": record["url"],
                "content_hash": record["content_hash"],
                "char_start": start,
                "char_end": start + len(text),
                "text": text,
            }
        )
    return {"facts": facts, "v1": versions[1], "v2": versions[2], "citations": citations}


def _write_pack(directory: Path, records: list[dict[str, Any]]) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "documents.ndjson").open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, sort_keys=True) + "\n")
    return directory


def _score(flagged: set[str], facts: list[Fact]) -> dict[str, Any]:
    changed = {f.fact_id for f in facts if MUTATIONS[f.mutation]}
    unchanged = {f.fact_id for f in facts} - changed
    tp, fp = len(flagged & changed), len(flagged & unchanged)
    fn = len(changed - flagged)
    by_mutation: dict[str, dict[str, int]] = {}
    for fact in facts:
        row = by_mutation.setdefault(fact.mutation, {"citations": 0, "flagged": 0})
        row["citations"] += 1
        row["flagged"] += fact.fact_id in flagged
    return {
        "flagged": len(flagged),
        "true_positive": tp,
        "false_positive": fp,
        "false_negative": fn,
        "precision": round(tp / (tp + fp), 4) if tp + fp else None,
        "recall": round(tp / len(changed), 4) if changed else None,
        "stale_served_rate": round(fn / len(facts), 4),
        "false_alarm_rate": round(fp / len(unchanged), 4) if unchanged else None,
        "by_mutation": dict(sorted(by_mutation.items())),
    }


def run_stale_citation_benchmark(
    work_dir: Path, *, seed: int = 7, pages: int = 10, facts_per_page: int = 5, semantic: bool = True
) -> dict[str, Any]:
    from docpull import __version__ as docpull_version
    from docpull.impact import citation_impact, vectors_available

    corpus = build_corpus(seed, pages, facts_per_page)
    facts: list[Fact] = corpus["facts"]
    v2_pack = _write_pack(work_dir / "v2", corpus["v2"])
    v2_hash = {record["url"]: record["content_hash"] for record in corpus["v2"]}

    arms: dict[str, Any] = {"no_lock": _score(set(), facts)}
    arms["page_hash"] = _score(
        {c["id"] for c in corpus["citations"] if v2_hash.get(c["url"]) != c["content_hash"]}, facts
    )
    bad = {"stale", "contradicted", "broken"}
    lexical = citation_impact(items=corpus["citations"], pack_dir=v2_pack)
    arms["docpull_impact"] = _score({i["id"] for i in lexical["items"] if i["status"] in bad}, facts)
    if semantic and vectors_available():
        semantic_payload = citation_impact(items=corpus["citations"], pack_dir=v2_pack, semantic=True)
        arms["docpull_impact_semantic"] = _score(
            {i["id"] for i in semantic_payload["items"] if i["status"] in bad}, facts
        )
    else:
        arms["docpull_impact_semantic"] = {
            "status": "unsupported",
            "reason": "docpull[vectors] not installed",
        }

    corpus_digest = hashlib.sha256(
        json.dumps({"v1": corpus["v1"], "v2": corpus["v2"]}, sort_keys=True).encode("utf-8")
    ).hexdigest()
    mutation_counts: dict[str, int] = {}
    for fact in facts:
        mutation_counts[fact.mutation] = mutation_counts.get(fact.mutation, 0) + 1
    return {
        "benchmark": BENCHMARK_ID,
        "benchmark_version": BENCHMARK_VERSION,
        "docpull_version": docpull_version,
        "seed": seed,
        "corpus_sha256": corpus_digest,
        "citations": len(facts),
        "truth_changed": sum(MUTATIONS[f.mutation] for f in facts),
        "mutations": dict(sorted(mutation_counts.items())),
        "arms": arms,
        "limitations": [
            "Synthetic, controlled corpus of numeric limit statements; real doc changes are messier.",
            "Citations are saved query passages; the benchmark does not run an LLM agent.",
            "Reworded passages count as unchanged truth, so flagging them is a false alarm.",
            "Changed values keep their wording, so recall on messier real edits is not measured here.",
            "The model-free same-facts threshold was chosen while looking at this corpus; "
            "its precision here is optimistic.",
        ],
    }


def stale_citation_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# Stale-citation benchmark",
        "",
        f"DocPull {report['docpull_version']} · benchmark {report['benchmark_version']}"
        f" · seed {report['seed']} · corpus `{report['corpus_sha256'][:12]}`",
        "",
        f"{report['citations']} saved citations; the cited fact changed or disappeared for "
        f"{report['truth_changed']} of them.",
        "",
        "| Approach | Stale served | Recall | Precision | False alarms |",
        "| --- | --- | --- | --- | --- |",
    ]

    def pct(value: float | None) -> str:
        return "n/a" if value is None else f"{value * 100:.0f}%"

    for name, arm in report["arms"].items():
        if arm.get("status") == "unsupported":
            lines.append(f"| `{name}` | unsupported | | | |")
            continue
        lines.append(
            f"| `{name}` | {arm['false_negative']} ({pct(arm['stale_served_rate'])}) | {pct(arm['recall'])} "
            f"| {pct(arm['precision'])} | {arm['false_positive']} ({pct(arm['false_alarm_rate'])}) |"
        )
    lines += ["", "Flagged citations by change type:", ""]
    arms = [n for n, a in report["arms"].items() if a.get("status") != "unsupported"]
    lines.append("| Change | Citations | " + " | ".join(f"`{n}`" for n in arms) + " |")
    lines.append("| --- | --- | " + " | ".join("---" for _ in arms) + " |")
    for mutation, count in report["mutations"].items():
        label = f"{mutation} ({'truth changed' if MUTATIONS[mutation] else 'truth unchanged'})"
        cells = [str(report["arms"][n]["by_mutation"].get(mutation, {}).get("flagged", 0)) for n in arms]
        lines.append(f"| {label} | {count} | " + " | ".join(cells) + " |")
    lines += ["", "Limitations:", ""] + [f"- {item}" for item in report["limitations"]]
    return "\n".join(lines) + "\n"


__all__ = [
    "BENCHMARK_ID",
    "MUTATIONS",
    "build_corpus",
    "run_stale_citation_benchmark",
    "stale_citation_markdown",
]
