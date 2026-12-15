"""Citation impact: which saved citations a source change made stale or broken.

Inputs are citations an agent kept from ``docpull query`` (or ``context_query``)
and evidence ``basis.ndjson`` records. Each is checked against a target corpus,
by default the project's locked run:

* ``valid``: the cited document is unchanged, or the cited passage still appears
  in the new document (``relocated`` is set when it moved).
* ``stale``: the document still exists but the cited passage is gone or cannot
  be verified. ``change`` says whether the closest new passage looks
  ``reworded`` (same numbers) or the passage was ``removed``.
* ``contradicted``: the closest new passage says the same thing with a different
  number (``old_values`` / ``new_values``), for example a rate limit change.
* ``reworded``: the closest new passage says the same in other words. Without a
  model: the same claims (``claims.unchanged``), or the same numbers, units,
  negation and bounds with most content words shared (``overlap.same_facts``).
  With ``semantic=True``: embedding cosine >= 0.9 and no number changed.
* ``broken``: the cited URL is no longer in the corpus.

Matching is passage-level, so an edit elsewhere on a page does not invalidate a
citation. When the passage is gone, the most similar paragraph of the new
document (by word overlap, within the same heading section when possible) is
reported as ``candidate``. Everything is local; nothing is fetched. The
semantic tier needs ``docpull[vectors]`` and loads a local embedding model.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import logging
import math
import os
import re
from collections.abc import Callable, Iterable, Iterator, Sequence
from pathlib import Path
from typing import Any, Literal

from rich.console import Console
from rich.markup import escape

from ._jsonutil import write_json
from .time_utils import utc_now_iso

logger = logging.getLogger(__name__)

ImpactStatus = Literal["valid", "stale", "contradicted", "reworded", "broken"]
FailOn = Literal["stale", "contradicted", "broken", "none"]
IMPACT_SCHEMA_VERSION = 1
IMPACT_STATUSES: tuple[str, ...] = ("valid", "stale", "contradicted", "reworded", "broken")
# Statuses each ``--fail-on`` level fails on. ``reworded`` never fails.
FAIL_ON_STATUSES: dict[str, frozenset[str]] = {
    "stale": frozenset({"stale", "contradicted", "broken"}),
    "contradicted": frozenset({"contradicted", "broken"}),
    "broken": frozenset({"broken"}),
    "none": frozenset(),
}
LEXICAL_MATCH_THRESHOLD = 0.5
SEMANTIC_MATCH_THRESHOLD = 0.9
VECTORS_INSTALL_HINT = "Semantic citation impact needs `pip install 'docpull[vectors]'`"
_WS_RE = re.compile(r"\s+")
_EXCERPT_LIMIT = 1000
_CANDIDATE_LIMIT = 300
_SEMANTIC_POOL = 50
SemanticScorer = Callable[[str, list[str]], list[float]]
_WORD_RE = re.compile(r"[a-z0-9]+(?:['.][a-z0-9]+)*")
_NUMERIC_WORD_RE = re.compile(r"[0-9][0-9.,']*")
# Dates and versions are not "values": a changelog date or SDK version moving is not a contradiction.
# Nor are labels (``Step 3``, ``section 4.2``) or numbers in inline code, which are usually examples.
_IGNORED_NUMBER_RE = re.compile(
    r"`[^`\n]*`"
    r"|\b(?:step|section|chapter|figure|fig|table|example|part|appendix|lesson|exercise|footnote|note|item)"
    r"\.?\s+\d+(?:\.\d+)*\b"
    r"|\b\d{4}-\d{1,2}-\d{1,2}(?:[T ]\d{1,2}:\d{2}(?::\d{2})?Z?)?\b"
    r"|\b\d{1,2}/\d{1,2}/\d{2,4}\b"
    r"|\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4}\b"
    r"|\b\d{1,2}(?:st|nd|rd|th)?\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?,?\s+\d{4}\b"
    r"|\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s+\d{4}\b"
    r"|(?<![\w.])v\d+(?:\.\d+)*\w*"
    r"|\b\d+\.\d+\.\d+(?:[.-]\w+)*\b",
    re.IGNORECASE,
)
_NUMBER_RE = re.compile(
    r"(?<![\w.])(?P<currency>[$\u20ac\u00a3])?\s?(?P<value>\d+(?:,\d{3})*(?:\.\d+)?)"
    r"(?:\s?(?P<unit>%|[a-zA-Z]+))?"
)
_UNIT_ALIASES = {
    "s": "second",
    "sec": "second",
    "secs": "second",
    "seconds": "second",
    "ms": "millisecond",
    "milliseconds": "millisecond",
    "m": "minute",
    "min": "minute",
    "mins": "minute",
    "minutes": "minute",
    "h": "hour",
    "hr": "hour",
    "hrs": "hour",
    "hours": "hour",
    "d": "day",
    "days": "day",
    "wk": "week",
    "weeks": "week",
    "kb": "kb",
    "mb": "mb",
    "gb": "gb",
    "tb": "tb",
    "k": "k",
    "percent": "%",
    "rpm": "rpm",
    "rps": "rps",
}


class ImpactError(RuntimeError):
    """Raised when impact inputs or the target corpus cannot be read."""


def citation_impact(
    inputs: Iterable[Path] = (),
    *,
    items: list[Any] | None = None,
    root: Path | None = None,
    run_id: str | None = None,
    pack_dir: Path | None = None,
    semantic: bool = False,
    values: bool = True,
) -> dict[str, Any]:
    """Classify saved citations and basis records against a target corpus.

    ``inputs`` are files; ``items`` are already-parsed citations, basis records, or
    query results (as an agent would hold them). ``semantic=True`` adds the
    embedding tier (needs ``docpull[vectors]``), which can mark a changed passage
    ``reworded`` instead of ``stale``. ``values=False`` turns off the numeric
    ``contradicted`` check: a close passage whose numbers changed is reported as
    ``stale`` (or ``reworded``) instead.
    """
    if semantic and not vectors_available():
        raise ImpactError(VECTORS_INSTALL_HINT)
    citations, basis_records = _load_inputs(list(inputs), items or [])
    target_label, target_records, history = _target_corpus(root=root, run_id=run_id, pack_dir=pack_dir)
    by_url = {str(record.get("url") or ""): record for record in target_records}
    similarity: SemanticScorer | None = None
    if semantic:
        project_root = target_label.get("project_root")
        similarity = _semantic_scorer(
            Path(project_root) / ".docpull" / "cache" / "models" if project_root else None
        )
    items = [_citation_item(c, by_url, history, similarity, values=values) for c in citations]
    items.extend(_basis_item(b, by_url) for b in basis_records)
    summary = dict.fromkeys(IMPACT_STATUSES, 0)
    for item in items:
        summary[item["status"]] += 1
    extra: dict[str, int] = {}
    # Additive and only present when non-zero, so existing summary consumers are unchanged.
    aged = (
        _mark_aged(items, by_url, Path(target_label["project_root"]))
        if target_label.get("project_root")
        else 0
    )
    if aged:
        extra["aged"] = aged
    return {
        "schema_version": IMPACT_SCHEMA_VERSION,
        "generated_at": utc_now_iso(),
        "target": target_label,
        "semantic": semantic,
        "values": values,
        "summary": {**summary, "total": len(items), **extra},
        "items": items,
    }


def _mark_aged(items: list[dict[str, Any]], by_url: dict[str, dict[str, Any]], project_root: Path) -> int:
    """Flag citations that still hold but are past the source's freshness policy.

    ``aged`` is a flag, not a status: the passage is unchanged in the lock, but the
    lock is older than ``stale_after``, or the page's own date is older than
    ``max_content_age`` (``old_content: true``).
    """
    from .freshness import _metadata, is_aged, is_content_old
    from .project import ProjectError, load_project_config

    try:
        config = load_project_config(project_root)
    except ProjectError as err:
        logger.warning("Cannot check staleness without the project config: %s", err)
        return 0
    policies = {source.name: config.source_stale_after(source)[0] for source in config.sources}
    content_policies = {source.name: config.source_max_content_age(source) for source in config.sources}
    count = 0
    for item in items:
        if item.get("status") not in {"valid", "reworded"}:
            continue
        record = by_url.get(str(item.get("url") or ""))
        if record is None:
            continue
        source_name = str(_metadata(record).get("docpull_project_source") or "")
        stale_after = policies.get(source_name)
        max_content_age = content_policies.get(source_name)
        lock_aged = bool(is_aged(record, stale_after))
        content_old = bool(is_content_old(record, max_content_age))
        if lock_aged:
            item["stale_after"] = stale_after
        if content_old:
            item["old_content"] = True
            item["max_content_age"] = max_content_age
        if lock_aged or content_old:
            item["aged"] = True
            count += 1
    return count


def impact_fails(summary: dict[str, Any], fail_on: str = "stale") -> bool:
    """Whether an impact ``summary`` fails at ``fail_on`` (stale, contradicted, broken, none)."""
    if fail_on not in FAIL_ON_STATUSES:
        raise ImpactError(f"Unknown fail-on level {fail_on!r}")
    return any(int(summary.get(status) or 0) for status in FAIL_ON_STATUSES[fail_on])


def vectors_available() -> bool:
    """True when an embedder can be built: ``docpull[vectors]`` is installed or one was swapped in."""
    from . import vectors

    if vectors.embedder_factory is not vectors.fastembed_embedder:
        return True
    return importlib.util.find_spec("fastembed") is not None


def cosine_similarity(left: Sequence[float], right: Sequence[float]) -> float:
    dot = sum(a * b for a, b in zip(left, right, strict=False))
    norm = math.sqrt(sum(a * a for a in left)) * math.sqrt(sum(b * b for b in right))
    return dot / norm if norm else 0.0


def semantic_similarity(
    left: str, right: str, *, model: str | None = None, model_cache_dir: Path | None = None
) -> float:
    """Cosine similarity of two texts under the local embedding model (``docpull[vectors]``)."""
    return _semantic_scorer(model_cache_dir, model=model)(left, [right])[0]


def _semantic_scorer(model_cache_dir: Path | None, *, model: str | None = None) -> SemanticScorer:
    """Return a scorer (``passage`` vs each of ``texts``) that builds the embedder once, on first use."""
    from . import vectors

    resolved = vectors.resolve_model(model)
    embedder: vectors.Embedder | None = None

    def score(passage: str, texts: list[str]) -> list[float]:
        nonlocal embedder
        try:
            if embedder is None:
                env_cache = os.environ.get(vectors.EMBED_CACHE_ENV)
                cache = (
                    Path(env_cache)
                    if env_cache
                    else model_cache_dir or Path.home() / ".cache" / "docpull" / "models"
                )
                embedder = vectors.embedder_factory(resolved, cache)
            embedded = embedder([passage, *texts])
        except vectors.VectorSearchError as err:
            raise ImpactError(str(err)) from err
        if len(embedded) != len(texts) + 1:
            raise ImpactError("Embedding model returned the wrong number of vectors")
        return [cosine_similarity(embedded[0], vector) for vector in embedded[1:]]

    return score


def _words(text: str) -> set[str]:
    """Lowercase non-numeric words (plural ``s`` dropped), so a changed number does not lower overlap."""
    return {
        w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w
        for w in _WORD_RE.findall(text.lower())
        if not _NUMERIC_WORD_RE.fullmatch(w)
    }


def _jaccard(left: str, right: str) -> float:
    a, b = _words(left), _words(right)
    return len(a & b) / len(a | b) if a or b else 0.0


_NOT_UNITS = frozenset(
    {"a", "an", "and", "are", "at", "by", "for", "in", "is", "of", "on", "or", "per", "the", "to"}
)


def _unit_key(unit: str) -> str:
    lowered = unit.lower()
    if lowered in _NOT_UNITS:
        return ""
    if lowered in _UNIT_ALIASES:
        return _UNIT_ALIASES[lowered]
    if len(lowered) > 3 and lowered.endswith("s") and not lowered.endswith("ss"):
        return lowered[:-1]
    return lowered


def extract_values(text: str) -> dict[str, list[str]]:
    """Numbers in ``text`` keyed by unit or currency (``"request"``, ``"hour"``, ``"mb"``, ``"$"``).

    Dates and version-looking tokens (``v2.1``, ``1.2.3``) are ignored. A number
    with no unit is keyed by ``""``.
    """
    cleaned = _IGNORED_NUMBER_RE.sub(" ", text)
    values: dict[str, list[str]] = {}
    for match in _NUMBER_RE.finditer(cleaned):
        value = match.group("value").replace(",", "")
        if "." in value:
            value = value.rstrip("0").rstrip(".") or "0"
        currency, unit = match.group("currency"), match.group("unit") or ""
        key = currency or _unit_key(unit)
        values.setdefault(key, []).append(value)
    return {key: sorted(found) for key, found in values.items()}


def _value_change(old: str, new: str) -> tuple[dict[str, list[str]], dict[str, list[str]]] | None:
    """Values that differ under a key (unit) both passages share, or ``None`` when none do.

    A key counts only when an old value is gone: a passage that keeps its value
    and adds another ("1 hour, or 24 hours offline") is not contradicted.
    """
    old_values, new_values = extract_values(old), extract_values(new)
    shared = sorted(
        key
        for key in old_values.keys() & new_values.keys()
        if old_values[key] != new_values[key] and not set(old_values[key]) <= set(new_values[key])
    )
    if not shared:
        return None
    return {k: old_values[k] for k in shared}, {k: new_values[k] for k in shared}


def _paragraph_spans(content: str) -> Iterator[tuple[int, int]]:
    """Paragraph spans, skipping blank ones and lone heading lines (never a cited passage's match)."""
    from .context_query import _spans
    from .headings import _HEADING_RE

    for start, end in _spans(content):
        text = content[start:end].strip()
        if text and not (len(text.splitlines()) == 1 and _HEADING_RE.match(text)):
            yield start, end


def _best_candidate(
    passage: str,
    content: str,
    section: list[str] | None,
    similarity: SemanticScorer | None,
) -> tuple[int, int, float, float | None] | None:
    """Closest paragraph of ``content`` as ``(start, end, word overlap, cosine or None)``.

    Paragraphs in the cited heading section are preferred. Word overlap picks the
    candidate; with the semantic tier, a paraphrase with little word overlap can
    still win on embedding similarity.
    """
    from .headings import heading_index

    spans = list(_paragraph_spans(content))
    if not spans:
        return None
    if section:
        index = heading_index(content)
        in_section = [span for span in spans if index.path_at(span[0]) == section]
        if in_section:
            spans = in_section
    ranked = sorted(spans, key=lambda span: (-_jaccard(passage, content[span[0] : span[1]]), span[0]))
    start, end = ranked[0]
    lexical = _jaccard(passage, content[start:end])
    if similarity is None:
        return start, end, lexical, None
    pool = ranked[:_SEMANTIC_POOL] if lexical < LEXICAL_MATCH_THRESHOLD else ranked[:1]
    scores = similarity(passage, [content[a:b].strip() for a, b in pool])
    best = max(range(len(pool)), key=lambda i: (scores[i], -i))
    start, end = pool[best]
    return start, end, _jaccard(passage, content[start:end]), scores[best]


def _classify_change(
    passage: str,
    content: str,
    section: list[str] | None,
    similarity: SemanticScorer | None,
    *,
    values: bool = True,
) -> dict[str, Any]:
    """Status and evidence for a cited passage that no longer appears verbatim.

    Contradicted and reworded results carry the ``rule`` that fired:
    ``values.changed_same_unit`` (word overlap match, a number under a shared
    unit changed), ``semantic.values_changed`` (embedding match only),
    ``semantic.high_similarity`` and ``overlap.same_numbers``. With
    ``values=False`` the reworded rules end in ``values_unchecked`` instead.
    """
    found = _best_candidate(passage, content, section, similarity)
    result: dict[str, Any] = {}
    if section:
        result["section"] = section
    if found is None:
        return {
            **result,
            "status": "stale",
            "change": "removed",
            "reason": "cited passage no longer appears in the document",
        }
    start, end, lexical, semantic_score = found
    candidate = content[start:end].strip()
    offset = content.index(candidate, start) if candidate else start
    result["candidate"] = {
        "text": candidate[:_CANDIDATE_LIMIT],
        "char_start": offset,
        "char_end": offset + len(candidate),
    }
    result["similarity"] = round(lexical, 4)
    if semantic_score is not None:
        result["semantic_similarity"] = round(semantic_score, 4)
    matched = lexical >= LEXICAL_MATCH_THRESHOLD or (
        semantic_score is not None and semantic_score >= SEMANTIC_MATCH_THRESHOLD
    )
    change = _value_change(passage, candidate) if matched and values else None
    if change is not None:
        old_values, new_values = change
        return {
            **result,
            "status": "contradicted",
            "change": "values_changed",
            "old_values": old_values,
            "new_values": new_values,
            "rule": "values.changed_same_unit"
            if lexical >= LEXICAL_MATCH_THRESHOLD
            else "semantic.values_changed",
            "reason": "the closest new passage states a different value",
        }
    same_values = not values or extract_values(passage) == extract_values(candidate)
    if semantic_score is not None and semantic_score >= SEMANTIC_MATCH_THRESHOLD and same_values:
        return {
            **result,
            "status": "reworded",
            "change": "reworded",
            "rule": "semantic.high_similarity" if values else "semantic.values_unchecked",
            "reason": "cited passage was reworded; meaning and values unchanged"
            if values
            else "cited passage was reworded; values not checked",
        }
    if values and same_values and extract_values(passage) and same_facts(passage, candidate):
        result["content_overlap"] = round(_content_overlap(passage, candidate), 4)
        return {
            **result,
            "status": "reworded",
            "change": "reworded",
            "rule": "overlap.same_facts",
            "reason": "cited passage was reworded; same numbers, units, negation and bounds",
        }
    if lexical >= LEXICAL_MATCH_THRESHOLD and same_values:
        return {
            **result,
            "status": "stale",
            "change": "reworded",
            "rule": "overlap.same_numbers" if values else "overlap.values_unchecked",
            "reason": "cited passage was reworded; values unchanged"
            if values
            else "cited passage was reworded; values not checked",
        }
    return {
        **result,
        "status": "stale",
        "change": "removed",
        "reason": "cited passage no longer appears in the document",
    }


# --- model-free "same facts" check ---------------------------------------------
# A reworded passage keeps its meaning when it states the same numbers with the
# same units, negates the same way, bounds them the same way ("up to" vs "at
# least"), and shares most of its content words. Only passages that state a
# number qualify: prose with no values stays with the stale verdict.

CONTENT_OVERLAP_THRESHOLD = 0.55
_STOPWORDS = frozenset(
    [
        "a",
        "an",
        "the",
        "and",
        "or",
        "of",
        "to",
        "for",
        "in",
        "on",
        "at",
        "by",
        "with",
        "from",
        "as",
        "is",
        "are",
        "be",
        "been",
        "was",
        "were",
        "it",
        "its",
        "this",
        "that",
        "these",
        "those",
        "each",
        "per",
        "may",
        "can",
        "will",
        "must",
        "up",
        "any",
        "all",
        "after",
        "before",
        "than",
        "more",
        "most",
        "over",
        "under",
        "into",
        "via",
        "your",
        "you",
        "we",
        "our",
        "their",
        "they",
        "them",
    ]
)
_NEGATIONS = frozenset(
    {"not", "no", "never", "cannot", "can't", "don't", "doesn't", "won't", "without", "none"}
)
_UPPER_BOUND = (
    "up to",
    "at most",
    "maximum",
    "max",
    "no more than",
    "fewer than",
    "less than",
    "within",
    "below",
)
_LOWER_BOUND = ("at least", "minimum", "min", "more than", "longer than", "greater than", "above", "exceeds")


def _stem(word: str) -> str:
    """Light English stemming: plurals, -ed, -ing, -ly."""
    if len(word) <= 3:
        return word
    if word.endswith(("ies", "ied")):
        return word[:-3] + "y"
    if word.endswith(("sses", "xes", "ches", "shes")):
        return word[:-2]
    for suffix in ("ing", "ed", "ly"):
        if len(word) > len(suffix) + 3 and word.endswith(suffix):
            return word[: -len(suffix)]
    if word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def _content_words(text: str) -> set[str]:
    return {_stem(word) for word in _WORD_RE.findall(text.lower()) if word not in _STOPWORDS}


def _content_overlap(left: str, right: str) -> float:
    a, b = _content_words(left), _content_words(right)
    return len(a & b) / max(1, len(a | b))


def _negations(text: str) -> set[str]:
    words = set(re.findall(r"[a-z']+", text.lower()))
    found = {word for word in words if word in _NEGATIONS or word.endswith("n't")}
    return {"neg"} if found else set()


def _bounds(text: str) -> set[str]:
    lowered = f" {' '.join(text.lower().split())} "
    found = set()
    if any(f" {phrase} " in lowered for phrase in _UPPER_BOUND):
        found.add("upper")
    if any(f" {phrase} " in lowered for phrase in _LOWER_BOUND):
        found.add("lower")
    return found


def same_facts(passage: str, candidate: str) -> bool:
    """True when ``candidate`` restates ``passage`` without changing a fact it states."""
    if extract_values(passage) != extract_values(candidate):
        return False
    if _negations(passage) != _negations(candidate):
        return False
    left, right = _bounds(passage), _bounds(candidate)
    if left and right and left.isdisjoint(right):
        return False
    return _content_overlap(passage, candidate) >= CONTENT_OVERLAP_THRESHOLD


def _normalize(text: str) -> str:
    return _WS_RE.sub(" ", text).strip()


def _passage_in(passage: str, content: str) -> int | None:
    """Character offset of ``passage`` in ``content``; ``-1`` for a whitespace-normalized match."""
    if not passage.strip():
        return None
    index = content.find(passage)
    if index >= 0:
        return index
    normalized = _normalize(passage)
    return -1 if normalized and normalized in _normalize(content) else None


def _citation_item(
    citation: dict[str, Any],
    by_url: dict[str, dict[str, Any]],
    history: dict[str, dict[str, dict[str, Any]]],
    similarity: SemanticScorer | None = None,
    *,
    values: bool = True,
) -> dict[str, Any]:
    url = str(citation.get("url") or "")
    item: dict[str, Any] = {
        "kind": "citation",
        "id": citation.get("id"),
        "url": url,
        "pack_version": citation.get("pack_version"),
    }
    current = by_url.get(url)
    if current is None:
        return {**item, "status": "broken", "reason": "cited URL is not in the target corpus"}
    if citation.get("content_hash") and citation.get("content_hash") == current.get("content_hash"):
        return {**item, "status": "valid", "reason": "document unchanged"}
    passage = str(citation.get("text") or "")
    old = history.get(str(citation.get("pack_version") or ""), {}).get(url)
    old_content = str(old.get("content") or "") if old is not None else ""
    start, end = citation.get("char_start"), citation.get("char_end")
    if not passage and old_content and isinstance(start, int) and isinstance(end, int):
        passage = old_content[start:end]
    if not passage:
        return {**item, "status": "stale", "reason": "document changed; cited passage unavailable to verify"}
    content = str(current.get("content") or "")
    offset = _passage_in(passage, content)
    if offset is None:
        result = _classify_change(
            passage, content, _old_section(old_content, passage, start), similarity, values=values
        )
        if old is not None and values:
            result = _claims_tier(result, passage, old, current, start)
        return {**item, **result}
    relocated = offset != citation.get("char_start")
    return {**item, "status": "valid", "reason": "cited passage still present", "relocated": relocated}


def _claims_tier(
    result: dict[str, Any],
    passage: str,
    old: dict[str, Any],
    current: dict[str, Any],
    start: Any,
) -> dict[str, Any]:
    """Refine a changed-passage verdict with the facts the passage states.

    Claims are extracted from the whole old and new documents, so a claim keeps
    its entity and scope from the surrounding headings. When every claim in the
    cited passage still holds with the same value, a reworded passage is
    ``reworded`` (rule ``claims.unchanged``). When one of them now has a different
    value, the citation is ``contradicted`` (rule ``claims.value_changed``).
    Passages with no claims keep the lexical verdict.
    """
    from .claims import claims_in_span, extract_claims

    old_content = str(old.get("content") or "")
    if not (isinstance(start, int) and old_content[start : start + len(passage)] == passage):
        start = old_content.find(passage)
    if start < 0:
        return result
    url = str(old.get("url") or "")
    cited = claims_in_span(extract_claims(old), url, start, start + len(passage))
    if not cited:
        return result
    now = {claim["claim_id"]: claim for claim in extract_claims(current)}
    changed = [
        (claim, now[claim["claim_id"]])
        for claim in cited
        if claim["claim_id"] in now and now[claim["claim_id"]]["value_key"] != claim["value_key"]
    ]
    if changed and result.get("status") != "contradicted":
        return {
            **{k: v for k, v in result.items() if k not in {"rule", "reason", "change"}},
            "status": "contradicted",
            "change": "values_changed",
            "rule": "claims.value_changed",
            "claims": [
                {
                    "claim_id": before["claim_id"],
                    "attribute": before["attribute"],
                    "old_value": before["value"],
                    "new_value": after["value"],
                    "unit": after["unit"],
                    "new_span": {
                        "char_start": after["span"]["char_start"],
                        "char_end": after["span"]["char_end"],
                    },
                }
                for before, after in changed
            ],
            "reason": "a fact the cited passage states now has a different value",
        }
    unchanged = all(
        claim["claim_id"] in now and now[claim["claim_id"]]["value_key"] == claim["value_key"]
        for claim in cited
    )
    overlap_only = result.get("status") == "stale" or result.get("rule") == "overlap.same_facts"
    if unchanged and overlap_only and result.get("change") == "reworded":
        return {
            **result,
            "status": "reworded",
            "rule": "claims.unchanged",
            "claims": [{"claim_id": claim["claim_id"], "attribute": claim["attribute"]} for claim in cited],
            "reason": "cited passage was reworded; every fact it states is unchanged",
        }
    return result


def _old_section(old_content: str, passage: str, start: Any) -> list[str] | None:
    """Heading path of the cited passage in the old document, when it can be located."""
    if not old_content:
        return None
    from .headings import heading_index

    if not (isinstance(start, int) and 0 <= start < len(old_content)):
        found = old_content.find(passage)
        if found < 0:
            return None
        start = found
    return heading_index(old_content).path_at(start) or None


def _basis_item(record: dict[str, Any], by_url: dict[str, dict[str, Any]]) -> dict[str, Any]:
    item: dict[str, Any] = {
        "kind": "basis",
        "id": record.get("basis_id"),
        "claim_path": record.get("claim_path"),
    }
    urls = [str(url) for url in record.get("source_urls") or [] if url]
    excerpts = [e for e in record.get("excerpts") or [] if isinstance(e, dict) and e.get("text")]
    missing = sorted({url for url in urls if url not in by_url})
    stale: list[str] = []
    for excerpt in excerpts:
        text = str(excerpt["text"])
        if len(text) >= _EXCERPT_LIMIT and text.endswith("..."):
            text = text[:-3]
        source_url = str(excerpt.get("source_url") or "")
        candidates = (
            [by_url[source_url]] if source_url in by_url else [by_url[u] for u in urls if u in by_url]
        )
        if source_url and source_url not in by_url:
            continue  # reported through ``missing_urls``
        if not any(_passage_in(text, str(c.get("content") or "")) is not None for c in candidates):
            stale.append(text[:120])
    item["missing_urls"] = missing
    item["stale_excerpts"] = stale
    if urls and len(missing) == len(urls):
        return {**item, "status": "broken", "reason": "no cited source URL is in the target corpus"}
    if missing or stale:
        return {**item, "status": "stale", "reason": "some cited sources or excerpts changed"}
    return {**item, "status": "valid", "reason": "cited sources and excerpts still present"}


def _load_inputs(paths: list[Path], items: list[Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if not paths and not items:
        raise ImpactError("At least one citation, basis record, or input file is required")
    citations: list[dict[str, Any]] = []
    basis: list[dict[str, Any]] = []
    _collect(items, citations, basis)
    for path in paths:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as err:
            raise ImpactError(f"Cannot read {path}: {err}") from err
        try:
            values = (
                [json.loads(line) for line in text.split("\n") if line.strip()]
                if path.suffix in {".jsonl", ".ndjson"}
                else [json.loads(text)]
            )
        except json.JSONDecodeError as err:
            raise ImpactError(f"Invalid JSON in {path}: {err}") from err
        for value in values:
            _collect(value, citations, basis)
    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    for citation in citations:
        key = str(citation.get("id") or json.dumps(citation, sort_keys=True))
        if key not in seen:
            seen.add(key)
            unique.append(citation)
    return unique, basis


def _collect(value: Any, citations: list[dict[str, Any]], basis: list[dict[str, Any]]) -> None:
    if isinstance(value, list):
        for item in value:
            _collect(item, citations, basis)
    elif isinstance(value, dict):
        if "basis_id" in value or "excerpts" in value:
            basis.append(value)
        elif "results" in value:  # a saved ``docpull query`` result
            for result in value.get("results") or []:
                if not isinstance(result, dict):
                    continue
                for citation in result.get("citations") or []:
                    if isinstance(citation, dict):
                        citations.append({**citation, "text": result.get("text")})
        elif "citations" in value:
            _collect(value["citations"], citations, basis)
        elif value.get("url"):
            citations.append(value)


def _target_corpus(
    *, root: Path | None, run_id: str | None, pack_dir: Path | None
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, dict[str, dict[str, Any]]]]:
    """Return the target records plus older runs' records by URL (for passage lookup)."""
    if pack_dir is not None:
        if run_id is not None:
            raise ImpactError("--pack and --run are mutually exclusive")
        records = _read_records(pack_dir / "documents.ndjson")
        return {"pack_dir": str(pack_dir)}, records, {}
    from .project import (
        ProjectError,
        _read_context_lock,
        _read_run_records_for_lock,
        _run_ids,
        find_project_root,
        project_paths,
    )

    try:
        project_root = find_project_root(root or Path.cwd())
    except ProjectError as err:
        raise ImpactError(str(err)) from err
    lock = _read_context_lock(project_paths(project_root).context_lock)
    target_run = run_id or (str(lock["run_id"]) if lock and lock.get("run_id") else None)
    if not target_run:
        raise ImpactError("No locked run to check against. Run `docpull sync` or pass --run.")
    records = _read_run_records_for_lock(project_root, target_run)
    if not records:
        raise ImpactError(f"Run {target_run} has no documents")
    history: dict[str, dict[str, dict[str, Any]]] = {}
    for other in _run_ids(project_root):
        if other != target_run:
            history[other] = {
                str(r.get("url") or ""): r for r in _read_run_records_for_lock(project_root, other)
            }
    return {"project_root": str(project_root), "run_id": target_run}, records, history


def _read_records(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        raise ImpactError(f"Missing {path}")
    return [json.loads(line) for line in path.read_text(encoding="utf-8").split("\n") if line.strip()]


def run_impact_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="docpull impact",
        description="Report which saved citations or basis records a source change made stale",
    )
    parser.add_argument(
        "inputs", nargs="+", type=Path, help="Saved query results, citations, or basis.ndjson"
    )
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--run", dest="run_id", help="Project run to check against (default: locked run)")
    target.add_argument("--pack", dest="pack_dir", type=Path, help="Check against a pack directory instead")
    parser.add_argument("--output", "-o", type=Path, help="Write impact.json here")
    parser.add_argument(
        "--fail-on",
        choices=list(FAIL_ON_STATUSES),
        default="stale",
        help=(
            "Exit non-zero on stale, contradicted or broken items (default), contradicted or broken, "
            "broken only, or never. Reworded items never fail."
        ),
    )
    parser.add_argument(
        "--semantic",
        action="store_true",
        help="Also compare changed passages with a local embedding model (needs docpull[vectors])",
    )
    parser.add_argument(
        "--no-values",
        action="store_false",
        dest="values",
        help="Skip the numeric contradicted check; changed numbers report as stale or reworded",
    )
    parser.add_argument("--json", action="store_true", dest="json_output")
    args = parser.parse_args(argv)
    console = Console()
    try:
        payload = citation_impact(
            args.inputs,
            run_id=args.run_id,
            pack_dir=args.pack_dir,
            semantic=args.semantic,
            values=args.values,
        )
    except ImpactError as err:
        console.print("[red]Impact error:[/red] " + escape(str(err)))
        return 2
    if args.output:
        write_json(args.output, payload)
    if args.json_output:
        console.print_json(data=payload)
    else:
        summary = payload["summary"]
        console.print(
            "Citation impact: " + " ".join(f"{status}={summary[status]}" for status in IMPACT_STATUSES)
        )
        for item in payload["items"]:
            if item["status"] != "valid":
                label = item.get("url") or item.get("claim_path") or item.get("id")
                console.print(f"- {item['status']}: {escape(str(label))} ({escape(item['reason'])})")
                if item["status"] == "contradicted":
                    console.print(
                        f"  was {escape(json.dumps(item['old_values']))}, "
                        f"now {escape(json.dumps(item['new_values']))}"
                    )
    return 1 if impact_fails(payload["summary"], args.fail_on) else 0


__all__ = [
    "FAIL_ON_STATUSES",
    "IMPACT_SCHEMA_VERSION",
    "IMPACT_STATUSES",
    "ImpactError",
    "citation_impact",
    "cosine_similarity",
    "extract_values",
    "impact_fails",
    "run_impact_cli",
    "semantic_similarity",
    "vectors_available",
]
