"""Record v2 fields: what kind of page this is, who published it, and whether it is first-party.

Set on ``metadata.record`` at sync time, each with the rule that set it::

    {"kind": "pricing", "kind_rule": "url_path",
     "publisher": "Stripe", "publisher_rule": "og:site_name",
     "author": null,
     "first_party": true, "first_party_rule": "own_site"}

``first_party`` is the authority signal for claim agreement: a vendor's own page
about its own product outranks a third-party restatement. Set it per source in
``docpull.yaml`` (``first_party: true|false``) to override the inference.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

from .claims import registrable_domain

RECORD_META_VERSION = 2

# Source types whose pages are about something else, written by someone else.
THIRD_PARTY_SOURCE_TYPES = frozenset(
    {"feed", "wiki", "paper", "dataset", "transcript", "relationship", "social"}
)
# Hosts that publish other people's content: never first-party by inference.
THIRD_PARTY_HOSTS = frozenset(
    {
        "wikipedia.org",
        "reddit.com",
        "stackoverflow.com",
        "stackexchange.com",
        "medium.com",
        "ycombinator.com",
        "dev.to",
        "substack.com",
        "quora.com",
        "x.com",
        "twitter.com",
        "youtube.com",
        "linkedin.com",
        "arxiv.org",
    }
)
_KIND_BY_SOURCE_TYPE = {
    "openapi": "openapi",
    "feed": "feed",
    "paper": "paper",
    "repo": "repo",
    "package": "package",
    "standards": "standard",
    "dataset": "dataset",
    "transcript": "transcript",
    "transcript_segment": "transcript",
    "social": "forum",
    "wiki": "article",
    "product": "product",
    "policy": "policy",
    "pdf": "document",
}
_KIND_BY_PATH = (
    ("pricing", re.compile(r"/(?:pricing|plans|prices)(?:/|$|\.)", re.I)),
    (
        "changelog",
        re.compile(r"/(?:changelog|change-log|release-notes|releases|whats-new|updates)(?:/|$|\.)", re.I),
    ),
    (
        "policy",
        re.compile(
            r"/(?:terms|tos|legal|privacy|policies|policy|acceptable-use|aup|dpa|sla)(?:[-/]|$|\.)", re.I
        ),
    ),
    ("article", re.compile(r"/(?:blog|news|posts?|articles?|press)(?:/|$)", re.I)),
    ("forum", re.compile(r"/(?:forum|community|discussions?|questions|t)/", re.I)),
    (
        "docs",
        re.compile(r"/(?:docs?|documentation|guides?|reference|api|manual|learn|tutorials?)(?:/|$|\.)", re.I),
    ),
    ("product", re.compile(r"/(?:products?|shop|store|item|dp)/[^/]+", re.I)),
)


def infer_kind(url: str, source_type: str | None) -> tuple[str, str]:
    if source_type and source_type in _KIND_BY_SOURCE_TYPE:
        return _KIND_BY_SOURCE_TYPE[source_type], f"source_type:{source_type}"
    path = urlparse(url).path or "/"
    host = urlparse(url).hostname or ""
    for kind, pattern in _KIND_BY_PATH:
        if pattern.search(path):
            return kind, "url_path"
    if host.startswith(("docs.", "developer.", "developers.")):
        return "docs", "url_host"
    if host.startswith(("blog.", "news.")) or host.endswith(".blog"):
        return "article", "url_host"
    return "page", "default"


def infer_first_party(url: str, source_url: str | None, source_type: str | None) -> tuple[bool | None, str]:
    domain = registrable_domain(url)
    if domain in THIRD_PARTY_HOSTS:
        return False, "third_party_host"
    if source_type in THIRD_PARTY_SOURCE_TYPES:
        return False, f"source_type:{source_type}"
    if source_url and registrable_domain(source_url) == domain:
        return True, "own_site"
    return None, "unknown"


def annotate_record(
    record: dict[str, Any],
    *,
    source_url: str | None = None,
    source_type: str | None = None,
    first_party: bool | None = None,
) -> dict[str, Any]:
    """Set ``metadata.record`` in place and return the record."""
    metadata = record.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}
        record["metadata"] = metadata
    url = str(record.get("url") or "")
    kind, kind_rule = infer_kind(url, source_type)
    site_name = metadata.get("site_name") or metadata.get("og_site_name")
    publisher: str | None
    if isinstance(site_name, str) and site_name.strip():
        publisher, publisher_rule = site_name.strip()[:120], "og:site_name"
    else:
        publisher, publisher_rule = (registrable_domain(url) or None), "domain"
    author = metadata.get("author")
    if first_party is None:
        resolved, first_party_rule = infer_first_party(url, source_url, source_type)
    else:
        resolved, first_party_rule = first_party, "source_config"
    metadata["record"] = {
        "version": RECORD_META_VERSION,
        "kind": kind,
        "kind_rule": kind_rule,
        "publisher": publisher,
        "publisher_rule": publisher_rule,
        "author": author.strip()[:200] if isinstance(author, str) and author.strip() else None,
        "first_party": resolved,
        "first_party_rule": first_party_rule,
    }
    rights = record_rights(metadata)
    if rights:
        metadata["record"]["rights"] = rights
    return record


def record_rights(metadata: dict[str, Any]) -> dict[str, Any]:
    """What the page and its site declared about use: licenses, paywall, pay-per-crawl.

    Declarations only. DocPull records them; it never pays, bypasses a paywall,
    or decides whether a use is allowed.
    """
    rights: dict[str, Any] = {}
    signals = metadata.get("rights_signals")
    if isinstance(signals, dict):
        for key in ("license_url", "rsl_license_url", "paywalled"):
            if signals.get(key):
                rights[key] = signals[key]
    robots = metadata.get("robots_licenses")
    if isinstance(robots, list) and robots:
        rights["robots_licenses"] = [str(item) for item in robots][:8]
    payment = metadata.get("payment_required")
    if isinstance(payment, dict):
        rights["payment_required"] = True
        if payment.get("crawler_price"):
            rights["crawler_price"] = str(payment["crawler_price"])[:200]
    return rights


def record_meta(record: dict[str, Any]) -> dict[str, Any]:
    metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
    value = metadata.get("record") if isinstance(metadata, dict) else None
    return value if isinstance(value, dict) else {}


__all__ = [
    "annotate_record",
    "annotate_syndication",
    "infer_first_party",
    "infer_kind",
    "record_meta",
    "record_rights",
]


# --- syndication -------------------------------------------------------------

_SHINGLE = 5
_HASHES = 32
_BANDS = 8
SYNDICATION_THRESHOLD = 0.8


def _shingles(text: str) -> set[int]:
    import hashlib

    words = re.findall(r"[^\W_]+", text.lower())[:4000]
    if len(words) < _SHINGLE * 4:
        return set()  # too short to call two pages the same article
    hashes = (
        int.from_bytes(
            hashlib.blake2b(" ".join(words[i : i + _SHINGLE]).encode(), digest_size=8).digest(), "big"
        )
        for i in range(len(words) - _SHINGLE + 1)
    )
    # A fixed 1-in-4 sample of shingles: Jaccard on the sample estimates the full one.
    return {value for value in hashes if value % 4 == 0}


def _signature(shingles: set[int]) -> tuple[int, ...]:
    mask = (1 << 64) - 1
    return tuple(
        min(((s ^ (seed * 0x9E3779B97F4A7C15)) * 0xBF58476D1CE4E5B9) & mask for s in shingles)
        for seed in range(1, _HASHES + 1)
    )


def annotate_syndication(records: list[dict[str, Any]]) -> int:
    """Group near-identical pages published on different sites.

    Sets ``metadata.record.syndication = {group, original, role}`` on members of
    a group; the earliest dated page (``published_at``, else ``updated_at``) is
    the ``original``, the rest are ``copy``. Returns the number of groups.
    """
    from .freshness import record_dates

    if len({registrable_domain(str(r.get("url") or "")) for r in records}) < 2:
        return 0  # copies only count across sites
    items = []
    for index, record in enumerate(records):
        shingles = _shingles(str(record.get("content") or ""))
        if shingles:
            items.append((index, shingles, _signature(shingles)))
    rows = _HASHES // _BANDS
    buckets: dict[tuple[int, tuple[int, ...]], list[int]] = {}
    for position, (_, _, signature) in enumerate(items):
        for band in range(_BANDS):
            buckets.setdefault((band, signature[band * rows : (band + 1) * rows]), []).append(position)
    parent = list(range(len(items)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for members in buckets.values():
        for a, b in zip(members, members[1:], strict=False):
            left, right = items[a], items[b]
            domain_a = registrable_domain(str(records[left[0]].get("url") or ""))
            domain_b = registrable_domain(str(records[right[0]].get("url") or ""))
            if domain_a == domain_b:
                continue
            overlap = len(left[1] & right[1]) / max(1, len(left[1] | right[1]))
            if overlap >= SYNDICATION_THRESHOLD:
                parent[find(a)] = find(b)
    groups: dict[int, list[int]] = {}
    for position in range(len(items)):
        groups.setdefault(find(position), []).append(position)
    count = 0
    for members in groups.values():
        indices = [items[m][0] for m in members]
        if len({registrable_domain(str(records[i].get("url") or "")) for i in indices}) < 2:
            continue
        count += 1

        def sort_key(i: int) -> tuple[str, str]:
            meta_dates = (records[i].get("metadata") or {}).get("dates")
            dates = meta_dates if isinstance(meta_dates, dict) and meta_dates else record_dates(records[i])
            return (
                str(dates.get("published_at") or dates.get("updated_at") or "9999"),
                str(records[i].get("url")),
            )

        ordered = sorted(indices, key=sort_key)
        original = str(records[ordered[0]].get("url") or "")
        group_id = "syn_" + hashlib_sha(original)[:12]
        for i in ordered:
            meta = records[i].setdefault("metadata", {}).setdefault("record", {})
            meta["syndication"] = {
                "group": group_id,
                "original": original,
                "role": "original" if i == ordered[0] else "copy",
                "rule": "shingle_jaccard>=0.8",
            }
    return count


def hashlib_sha(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode("utf-8")).hexdigest()
