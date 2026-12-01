"""Cheap conflict flags for ``docpull query`` results.

Finds "key term + number + unit" facts (for example "timeout is 30 seconds") and
flags a term when different documents or versions state different values for it.
No model is involved and nothing is resolved: the flags only point at citations
worth reading side by side. The patterns are deliberately narrow; a missed
conflict is better than a false one.
"""

from __future__ import annotations

import re
from typing import Any

# Curated key terms: canonical name -> pattern. Order matters: longer phrases first.
_TERMS: tuple[tuple[str, str], ...] = (
    ("rate limit", r"rate[ -]limit(?:s|ed|ing)?"),
    ("max size", r"max(?:imum)?\.?\s+(?:file\s+|upload\s+|request\s+|payload\s+|body\s+|message\s+)?size"),
    ("max", r"max(?:imum)?\.?"),
    ("timeout", r"time[ -]?outs?"),
    ("expiry", r"expir(?:es|e|ed|y|ation)|ttl"),
    ("retention", r"retention|retained|retains?"),
    ("quota", r"quotas?"),
    ("price", r"price[sd]?|pricing|costs?"),
    ("limit", r"limit(?:s|ed)?"),
)
_TERM_RE = re.compile(
    r"\b(?:" + "|".join(f"(?P<t{i}>{pattern})" for i, (_, pattern) in enumerate(_TERMS)) + r")\b",
    re.IGNORECASE,
)


def _number_re(group: str) -> str:
    # Not part of a word or version ("v2.1"), and never a prefix of a longer number.
    return rf"(?<![\w.,])(?P<{group}>\d{{1,3}}(?:,\d{{3}})+|\d+(?:\.\d+)?)(?![.,]?\d)"


# Short gap after the term: no digits, no sentence end, no comparison words.
_GAP_RE = re.compile(r"[^\d.;!?\n]{0,40}")
_BAD_GAP_RE = re.compile(r"\b(?:least|than|min|minimum|between|from|over|under|or|and)\b", re.IGNORECASE)
# Sentences about tiers, history, examples or advice state values that are not the current default.
_SKIP_SENTENCE_RE = re.compile(
    r"\b(?:plans?|tiers?|enterprise|premium|previously|formerly|before|prior|legacy|deprecated"
    r"|was|were|used\s+to|example|recommend(?:s|ed)?|suggest(?:s|ed)?)\b",
    re.IGNORECASE,
)
# A scope named between the term and the value: "timeout for uploads is 60 seconds".
_GAP_SCOPE_RE = re.compile(
    r"\b(?:per|for|on|of|each|when|with|in)\s+(?:an?\s+|the\s+|each\s+|every\s+)?([^\W\d_]+)",
    re.IGNORECASE,
)

_DURATION: dict[str, tuple[str, float]] = {
    "ms": ("milliseconds", 0.001),
    "millisecond": ("milliseconds", 0.001),
    "milliseconds": ("milliseconds", 0.001),
    "s": ("seconds", 1),
    "sec": ("seconds", 1),
    "secs": ("seconds", 1),
    "second": ("seconds", 1),
    "seconds": ("seconds", 1),
    "min": ("minutes", 60),
    "mins": ("minutes", 60),
    "minute": ("minutes", 60),
    "minutes": ("minutes", 60),
    "h": ("hours", 3600),
    "hr": ("hours", 3600),
    "hrs": ("hours", 3600),
    "hour": ("hours", 3600),
    "hours": ("hours", 3600),
    "day": ("days", 86400),
    "days": ("days", 86400),
}
_SIZE: dict[str, tuple[str, float]] = {
    "b": ("bytes", 1),
    "byte": ("bytes", 1),
    "bytes": ("bytes", 1),
    "kb": ("KB", 1024),
    "kib": ("KB", 1024),
    "mb": ("MB", 1024**2),
    "mib": ("MB", 1024**2),
    "gb": ("GB", 1024**3),
    "gib": ("GB", 1024**3),
    "tb": ("TB", 1024**4),
    "tib": ("TB", 1024**4),
}
_PER = {
    "second": 1,
    "sec": 1,
    "s": 1,
    "minute": 60,
    "min": 60,
    "hour": 3600,
    "hr": 3600,
    "h": 3600,
    "day": 86400,
}
_PER_LABEL = {1: "second", 60: "minute", 3600: "hour", 86400: "day"}

_DURATION_UNIT = "|".join(sorted(_DURATION, key=len, reverse=True))
_SIZE_UNIT = "|".join(sorted(_SIZE, key=len, reverse=True))
_PER_UNIT = "|".join(sorted(_PER, key=len, reverse=True))
_VALUE_RE = re.compile(
    r"(?:"
    rf"(?<![\w.,])(?P<cur>[$€£])\s?(?P<num>\d{{1,3}}(?:,\d{{3}})+|\d+(?:\.\d+)?)(?![.,]?\d)"
    rf"|{_number_re('rnum')}\s*(?:requests?|reqs?|calls?)\s*(?:per|/|an?|each)\s*(?P<per>{_PER_UNIT})\b"
    rf"|{_number_re('snum')}\s*(?P<size>{_SIZE_UNIT})\b"
    rf"|{_number_re('dnum')}[\s-]*(?P<dur>{_DURATION_UNIT})\b"
    r")",
    re.IGNORECASE,
)
_SCOPE_RE = re.compile(
    r"\s+(?:per|for|on|of|each)\s+(?:an?\s+|the\s+|each\s+|every\s+)?([^\W\d_]+)", re.IGNORECASE
)
_QUALIFIER_RE = re.compile(r"(?<![^\W\d_])([^\W\d_]+)[ \t-]+$")
_QUALIFIER_SKIP = frozenset(
    [
        "a",
        "an",
        "the",
        "this",
        "that",
        "its",
        "your",
        "our",
        "their",
        "and",
        "or",
        "to",
        "of",
        "for",
        "with",
        "is",
        "are",
        "was",
        "be",
        "by",
        "set",
        "sets",
        "has",
        "have",
        "per",
        "in",
        "on",
        "at",
        "no",
        "any",
        "each",
        "every",
    ]
)


def _number(text: str) -> float:
    return float(text.replace(",", ""))


def _display(value: float) -> int | float:
    return int(value) if value == int(value) else value


def _facts(text: str) -> list[tuple[str, str, float, int | float, str, str]]:
    """Return ``(term, dimension, normalized, value, unit, canonical term)`` facts in ``text``."""
    return [
        (f["term"], f["dimension"], f["normalized"], f["value"], f["unit"], f["name"])
        for f in fact_spans(text)
    ]


def fact_spans(text: str) -> list[dict[str, Any]]:
    """Facts in ``text`` with the character span from the key term to the value."""
    facts: list[dict[str, Any]] = []
    for term_match in _TERM_RE.finditer(text):
        name = next(_TERMS[int(key[1:])][0] for key, value in term_match.groupdict().items() if value)
        gap = _GAP_RE.match(text, term_match.end())
        if gap is None:
            continue
        found = None
        # Shortest gap first, so the nearest number after the term wins.
        for end in range(term_match.end(), gap.end() + 1):
            candidate = _VALUE_RE.match(text, end)
            if candidate:
                found = candidate
                break
        between = text[term_match.end() : found.start()] if found else ""
        # A parenthetical in the gap names a tier or case: "Rate limit (Starter): 10 rps".
        if found is None or _BAD_GAP_RE.search(between) or "(" in between or ")" in between:
            continue
        sentence_start = max(text.rfind(mark, 0, term_match.start()) for mark in ".!?\n") + 1
        if _SKIP_SENTENCE_RE.search(text, sentence_start, found.end()):
            continue
        groups = found.groupdict()
        if groups["cur"]:
            if name != "price":
                continue
            value = _number(groups["num"])
            unit, dimension, normalized = groups["cur"], "price:" + groups["cur"], value
        elif groups["per"]:
            value = _number(groups["rnum"])
            seconds = _PER[groups["per"].lower()]
            unit = f"requests per {_PER_LABEL[seconds]}"
            dimension, normalized = "rate", value / seconds
        elif groups["size"]:
            value = _number(groups["snum"])
            unit, factor = _SIZE[groups["size"].lower()]
            dimension, normalized = "size", value * factor
        else:
            value = _number(groups["dnum"])
            unit, factor = _DURATION[groups["dur"].lower()]
            dimension, normalized = "duration", value * factor
        if name == "price" and not groups["cur"]:
            continue
        gap_scope = _GAP_SCOPE_RE.search(between)
        if gap_scope:
            dimension += ":" + gap_scope.group(1).lower()
        scope = _SCOPE_RE.match(text, found.end())
        if scope:
            dimension += ":" + scope.group(1).lower()
        qualifier = _QUALIFIER_RE.search(
            text, max(sentence_start, term_match.start() - 40), term_match.start()
        )
        label = name
        if qualifier and qualifier.group(1).lower() not in _QUALIFIER_SKIP:
            label = f"{qualifier.group(1).lower()} {name}"
        facts.append(
            {
                "term": label,
                "dimension": dimension,
                "normalized": round(normalized, 9),
                "value": _display(value),
                "unit": unit,
                "name": name,
                "start": term_match.start(),
                "end": found.end(),
            }
        )
    return facts


def find_conflicts(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Flag terms whose stated values differ across documents or versions.

    Each result's first citation identifies its document. A key stated with two
    values inside one passage or one document is ambiguous (tiers, cases) and is
    never flagged. Each conflict's ``rule`` names the key term that fired, for
    example ``conflict.rate_limit`` or ``conflict.timeout``.
    """
    by_key: dict[tuple[str, str], dict[tuple[str, str], dict[float, dict[str, Any]]]] = {}
    ambiguous: set[tuple[str, str]] = set()
    canonical: dict[tuple[str, str], str] = {}
    for result in results:
        citations = result.get("citations") or []
        if not citations or not isinstance(result.get("text"), str):
            continue
        citation = citations[0]
        document = (str(citation.get("url")), str(citation.get("version")))
        seen: dict[tuple[str, str], float] = {}
        for term, dimension, normalized, value, unit, name in _facts(result["text"]):
            key = (term, dimension)
            canonical.setdefault(key, name)
            if seen.setdefault(key, normalized) != normalized:
                ambiguous.add(key)
            values = by_key.setdefault(key, {}).setdefault(document, {})
            values.setdefault(
                normalized,
                {
                    "value": value,
                    "unit": unit,
                    "citation_id": citation.get("id"),
                    "url": citation.get("url"),
                    "version": citation.get("version"),
                },
            )
    conflicts = []
    for key in sorted(by_key):
        documents = by_key[key]
        if key in ambiguous or any(len(values) > 1 for values in documents.values()):
            continue
        distinct = {normalized for values in documents.values() for normalized in values}
        if len(documents) < 2 or len(distinct) < 2:
            continue
        entries = sorted(
            (entry for values in documents.values() for entry in values.values()),
            key=lambda e: (str(e["url"]), str(e["version"]), str(e["citation_id"])),
        )
        stated = sorted({f"{entry['value']} {entry['unit']}" for entry in entries})
        conflicts.append(
            {
                "term": key[0],
                "values": entries,
                "rule": "conflict." + canonical[key].replace(" ", "_"),
                "reason": f"{len(documents)} documents or versions state different values for "
                f"{key[0]}: {', '.join(stated)}",
            }
        )
    return conflicts


__all__ = ["fact_spans", "find_conflicts"]
