"""Stale citations on real page histories, from Internet Archive snapshots.

For each public page in ``CASES`` the harness takes an older and a newer
Wayback Machine snapshot, cites every paragraph of the older one that states a
number (as an agent would save a passage it relied on), and checks those
citations against the newer snapshot with each approach:

- ``page_hash``: flag when the page bytes changed.
- ``docpull_impact``: ``docpull impact``'s default tier (no model).
- ``docpull_impact_semantic``: the same with ``semantic=True`` when
  ``docpull[vectors]`` is installed.

Real histories have no built-in answer key. Without labels the report gives
flag rates and how often the approaches agree. With a labels file
(``{"<citation id>": true|false}``, true when the cited fact no longer holds)
it adds precision and recall. ``review.jsonl`` in the work directory pairs each
citation with its closest new passage for labelling.

Only aggregate numbers go in the report. Fetched page text, citations and the
review sheet stay in the work directory, which is not committed.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

BENCHMARK_ID = "docpull-stale-citations-wayback"
BENCHMARK_VERSION = "1.0.0"
USER_AGENT = "docpull-bench (+https://github.com/raintree-technology/docpull)"
CDX = "https://web.archive.org/cdx/search/cdx"
MAX_CITATIONS_PER_PAGE = 40
REQUEST_DELAY_SECONDS = 1.5

# Public pages whose numbers change: prices, limits, quotas, retention.
CASES: tuple[str, ...] = (
    "https://stripe.com/pricing",
    "https://vercel.com/pricing",
    "https://www.cloudflare.com/plans/",
    "https://supabase.com/pricing",
    "https://www.netlify.com/pricing/",
    "https://render.com/pricing",
    "https://fly.io/docs/about/pricing/",
    "https://www.twilio.com/en-us/sms/pricing/us",
    "https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api",
    "https://docs.github.com/en/actions/administering-github-actions/usage-limits-billing-and-administration",
    "https://developers.cloudflare.com/workers/platform/limits/",
    "https://vercel.com/docs/limits",
    "https://supabase.com/docs/guides/platform/compute-and-disk",
    "https://docs.anthropic.com/en/api/rate-limits",
    "https://platform.openai.com/docs/guides/rate-limits",
    "https://docs.stripe.com/rate-limits",
)


def _get(url: str, *, timeout: float = 60.0) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return bytes(response.read())


def snapshot_pair(url: str, old_window: str, new_window: str) -> tuple[str, str] | None:
    """Earliest 200 snapshot in ``old_window`` and latest in ``new_window`` (``YYYYMM`` prefixes)."""

    def pick(window: str, last: bool) -> str | None:
        query = urllib.parse.urlencode(
            {
                "url": url,
                "output": "json",
                "from": window,
                "to": window,
                "filter": "statuscode:200",
                "fl": "timestamp",
            }
        )
        rows = json.loads(_get(f"{CDX}?{query}") or b"[]")
        stamps = [str(row[0]) for row in rows[1:]]
        if not stamps:
            return None
        return stamps[-1] if last else stamps[0]

    old = pick(old_window, last=False)
    time.sleep(REQUEST_DELAY_SECONDS)
    new = pick(new_window, last=True)
    return (old, new) if old and new else None


def strip_frontmatter(markdown: str) -> str:
    """Drop the converter's YAML header: it names the archive URL and crawl time, not the page."""
    if markdown.startswith("---\n"):
        end = markdown.find("\n---", 4)
        if end != -1:
            return markdown[end + 4 :].lstrip("\n")
    return markdown


def snapshot_markdown(url: str, timestamp: str, cache_dir: Path) -> str:
    """Page markdown of one snapshot through DocPull's converter; cached on disk."""
    return strip_frontmatter(_snapshot_raw(url, timestamp, cache_dir))


def _snapshot_raw(url: str, timestamp: str, cache_dir: Path) -> str:
    key = hashlib.sha256(f"{timestamp} {url}".encode()).hexdigest()[:24]
    path = cache_dir / f"{key}.md"
    if path.exists():
        return path.read_text(encoding="utf-8")
    from docpull import fetch_one

    # ``id_`` serves the archived bytes without the Wayback toolbar. The archive
    # is slow; one retry after a pause covers most timeouts.
    markdown = ""
    for attempt in range(2):
        result = fetch_one(f"https://web.archive.org/web/{timestamp}id_/{url}")
        markdown = str(getattr(result, "markdown", None) or getattr(result, "content", "") or "")
        if markdown.strip():
            break
        time.sleep(REQUEST_DELAY_SECONDS * 10 * (attempt + 1))
    if not markdown.strip():
        return ""
    cache_dir.mkdir(parents=True, exist_ok=True)
    path.write_text(markdown, encoding="utf-8")
    time.sleep(REQUEST_DELAY_SECONDS)
    return markdown


def _content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def numeric_citations(url: str, content: str) -> list[dict[str, Any]]:
    """Every paragraph that states a number, as a saved citation."""
    from docpull.impact import extract_values

    citations = []
    seen: set[str] = set()
    offset = 0
    for paragraph in content.split("\n\n"):
        start = content.find(paragraph, offset)
        offset = start + len(paragraph)
        text = paragraph.strip()
        if len(text) < 20 or len(text) > 600 or text.startswith(("|", "![", "[!")):
            continue
        if not extract_values(text):
            continue
        begin = content.find(text, start)
        citation_id = "c_" + hashlib.sha256(f"{url}\n{text}".encode()).hexdigest()[:16]
        if citation_id in seen:
            continue  # a paragraph repeated on the page is one citation
        seen.add(citation_id)
        citations.append(
            {
                "id": citation_id,
                "url": url,
                "content_hash": _content_hash(content),
                "char_start": begin,
                "char_end": begin + len(text),
                "text": text,
            }
        )
        if len(citations) >= MAX_CITATIONS_PER_PAGE:
            break
    return citations


def _flagged(payload: dict[str, Any]) -> set[str]:
    return {item["id"] for item in payload["items"] if item["status"] in {"stale", "contradicted", "broken"}}


def _score(
    flagged: set[str], ids: set[str], labels: dict[str, bool], strata: dict[str, str] | None = None
) -> dict[str, Any]:
    """Flag rate, plus precision and recall when labels exist.

    Labels are a sample drawn per default-tier verdict (stratum), so counts are
    weighted by stratum size: each labelled citation stands for
    ``stratum size / labelled in stratum`` citations.
    """
    row: dict[str, Any] = {
        "flagged": len(flagged),
        "flag_rate": round(len(flagged) / len(ids), 4) if ids else None,
    }
    labelled = {cid for cid in ids if cid in labels}
    if not labelled:
        return row
    groups = strata or dict.fromkeys(ids, "all")
    size: dict[str, int] = {}
    sampled: dict[str, int] = {}
    for cid in ids:
        size[groups.get(cid, "all")] = size.get(groups.get(cid, "all"), 0) + 1
    for cid in labelled:
        sampled[groups.get(cid, "all")] = sampled.get(groups.get(cid, "all"), 0) + 1
    tp = fp = fn = 0.0
    for cid in labelled:
        stratum = groups.get(cid, "all")
        weight = size[stratum] / sampled[stratum]
        if cid in flagged and labels[cid]:
            tp += weight
        elif cid in flagged:
            fp += weight
        elif labels[cid]:
            fn += weight
    row.update(
        {
            "labelled": len(labelled),
            "precision": round(tp / (tp + fp), 4) if tp + fp else None,
            "recall": round(tp / (tp + fn), 4) if tp + fn else None,
        }
    )
    return row


def run_wayback_benchmark(
    work_dir: Path,
    *,
    old_window: str = "202501",
    new_window: str = "202510",
    cases: tuple[str, ...] = CASES,
    labels_path: Path | None = None,
    semantic: bool = True,
) -> dict[str, Any]:
    from docpull import __version__ as docpull_version
    from docpull.impact import citation_impact, vectors_available

    cache_dir = work_dir / "snapshots"
    label_file: dict[str, Any] = (
        json.loads(labels_path.read_text(encoding="utf-8")) if labels_path and labels_path.exists() else {}
    )
    # Either {"labels": {id: bool}, "labeller": ...} or a bare {id: bool}.
    labels: dict[str, bool] = label_file.get("labels", label_file) if isinstance(label_file, dict) else {}
    labeller = label_file.get("labeller") if isinstance(label_file.get("labels"), dict) else None
    citations: list[dict[str, Any]] = []
    new_records: list[dict[str, Any]] = []
    pages = {"requested": len(cases), "compared": 0, "unchanged": 0, "no_snapshots": 0, "failed": 0}
    for url in cases:
        try:
            pair = snapshot_pair(url, old_window, new_window)
            if pair is None:
                pages["no_snapshots"] += 1
                continue
            old_md = snapshot_markdown(url, pair[0], cache_dir)
            new_md = snapshot_markdown(url, pair[1], cache_dir)
        except Exception as err:  # noqa: BLE001 - one bad page must not sink the run
            logger.warning("Wayback comparison failed for %s: %s", url, err)
            pages["failed"] += 1
            continue
        if not old_md.strip() or not new_md.strip():
            pages["failed"] += 1
            continue
        pages["compared"] += 1
        pages["unchanged"] += old_md == new_md
        citations.extend(numeric_citations(url, old_md))
        new_records.append({"url": url, "content": new_md, "content_hash": _content_hash(new_md)})

    pack = work_dir / "new-pack"
    pack.mkdir(parents=True, exist_ok=True)
    with (pack / "documents.ndjson").open("w", encoding="utf-8") as handle:
        for record in new_records:
            handle.write(json.dumps(record, sort_keys=True) + "\n")

    ids = {c["id"] for c in citations}
    new_hash = {r["url"]: r["content_hash"] for r in new_records}
    default = citation_impact(items=citations, pack_dir=pack) if citations else {"items": []}
    strata = {item["id"]: str(item["status"]) for item in default["items"]}
    arms: dict[str, Any] = {
        "page_hash": _score(
            {c["id"] for c in citations if new_hash.get(c["url"]) != c["content_hash"]}, ids, labels, strata
        )
    }
    arms["docpull_impact"] = _score(_flagged(default), ids, labels, strata)
    semantic_payload = None
    if semantic and vectors_available() and citations:
        semantic_payload = citation_impact(items=citations, pack_dir=pack, semantic=True)
        arms["docpull_impact_semantic"] = _score(_flagged(semantic_payload), ids, labels, strata)
    else:
        arms["docpull_impact_semantic"] = {
            "status": "unsupported",
            "reason": "docpull[vectors] not installed",
        }

    statuses: dict[str, int] = {}
    rules: dict[str, int] = {}
    for item in default["items"]:
        statuses[item["status"]] = statuses.get(item["status"], 0) + 1
        if item.get("rule"):
            rules[item["rule"]] = rules.get(item["rule"], 0) + 1

    # Review sheet for labelling; stays in the work directory.
    by_id = {item["id"]: item for item in default["items"]}
    with (work_dir / "review.jsonl").open("w", encoding="utf-8") as handle:
        for citation in citations:
            item = by_id.get(citation["id"], {})
            handle.write(
                json.dumps(
                    {
                        "id": citation["id"],
                        "url": citation["url"],
                        "old": citation["text"],
                        "new": (item.get("candidate") or {}).get("text"),
                        "status": item.get("status"),
                        "label": labels.get(citation["id"]),
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )

    return {
        "benchmark": BENCHMARK_ID,
        "benchmark_version": BENCHMARK_VERSION,
        "docpull_version": docpull_version,
        "old_window": old_window,
        "new_window": new_window,
        "pages": pages,
        "citations": len(citations),
        "labelled": sum(1 for cid in ids if cid in labels),
        "labeller": labeller,
        "default_tier_statuses": dict(sorted(statuses.items())),
        "default_tier_rules": dict(sorted(rules.items())),
        "arms": arms,
        "limitations": [
            "Citations are every numeric paragraph of the older snapshot, not passages a live agent chose.",
            (
                "Labels are a stratified sample per default-tier verdict, weighted back to the full set;"
                " small strata make the estimates rough."
                if labels
                else "Without labels there is no answer key: flag rates show how noisy each approach is,"
                " not who is right."
            ),
            "Archived pages can differ from what the live site served (missing scripts, A/B variants).",
            "A page set this small says little about the web at large.",
        ],
    }


def wayback_markdown(report: dict[str, Any]) -> str:
    pages = report["pages"]
    lines = [
        "# Stale citations on real page histories",
        "",
        f"DocPull {report['docpull_version']} · benchmark {report['benchmark_version']}"
        f" · snapshots {report['old_window']} vs {report['new_window']}",
        "",
        f"{pages['compared']} of {pages['requested']} pages compared ({pages['unchanged']} unchanged,"
        f" {pages['no_snapshots']} without snapshots, {pages['failed']} failed);"
        f" {report['citations']} numeric passages cited; {report['labelled']} labelled.",
        "",
    ]
    if report.get("labeller"):
        lines += [f"Labelled by: {report['labeller']}.", ""]
    lines += [
        "| Approach | Flagged | Flag rate | Precision | Recall |",
        "| --- | --- | --- | --- | --- |",
    ]
    for name, arm in report["arms"].items():
        if arm.get("status") == "unsupported":
            lines.append(f"| `{name}` | n/a | n/a | n/a | n/a |")
            continue

        def pct(value: Any) -> str:
            return "n/a" if value is None else f"{value:.0%}"

        lines.append(
            f"| `{name}` | {arm['flagged']} | {pct(arm['flag_rate'])} | {pct(arm.get('precision'))}"
            f" | {pct(arm.get('recall'))} |"
        )
    lines += ["", "Default-tier verdicts:", ""]
    lines += [f"- `{status}`: {count}" for status, count in report["default_tier_statuses"].items()]
    if report["default_tier_rules"]:
        lines += ["", "Rules that fired:", ""]
        lines += [f"- `{rule}`: {count}" for rule, count in report["default_tier_rules"].items()]
    lines += ["", "Limitations:", ""] + [f"- {item}" for item in report["limitations"]]
    return "\n".join(lines) + "\n"
