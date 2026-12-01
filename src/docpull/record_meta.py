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
THIRD_PARTY_SOURCE_TYPES = frozenset({"feed", "wiki", "paper", "dataset", "transcript", "relationship"})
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
    return record


def record_meta(record: dict[str, Any]) -> dict[str, Any]:
    metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
    value = metadata.get("record") if isinstance(metadata, dict) else None
    return value if isinstance(value, dict) else {}


__all__ = ["annotate_record", "infer_first_party", "infer_kind", "record_meta"]
