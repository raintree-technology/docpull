"""Claims: the facts a page asserts, each tied to its exact evidence span.

DocPull's lock pins page bytes. Agents depend on facts. A claim is one fact a
page states, extracted locally by deterministic rules::

    {entity, attribute, value, unit, scope, valid, stated_at, observed_at,
     source, span, extractor{rule, confidence}}

Rules are narrow on purpose. A wrong claim is worse than a plain passage, so
each rule carries the precision it measured on the labeled cases in
``tests/fixtures/claims/`` (``RULE_CONFIDENCE``), and claims below the
configured floor are dropped. A value stated twice with different numbers in
one document is ambiguous (tiers, examples) and produces no claim.

Identity: ``claim_id`` hashes the entity, attribute and scope, never the value,
so the same fact keeps its id across runs and a changed value is a change to
that claim. ``value_key`` hashes the normalized value.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlparse

from .headings import heading_index
from .query_conflicts import fact_spans

CLAIMS_SCHEMA_VERSION = 1
EXTRACTOR_VERSION = 5
DEFAULT_MIN_CONFIDENCE = 0.85

# Precision measured on tests/fixtures/claims/*.jsonl (see scripts/eval_heuristics.py).
# A test fails when a rule's measured precision drops below its value here.
RULE_CONFIDENCE: dict[str, float] = {
    "fact.limit": 0.95,
    "price.amount_per": 0.9,
    "price.percent_fee": 0.95,
    "price.table": 0.9,
    "date.deprecation": 0.95,
    "date.effective": 0.9,
    "version.current": 0.95,
    "changelog.entry": 0.95,
    "policy.clause": 0.95,
    "product.price": 0.9,
    "article.byline": 0.9,
    "forum.accepted_answer": 0.9,
    "paper.metadata": 0.95,
    "dataset.shape": 0.95,
}

_MONTHS = (
    "january|february|march|april|may|june|july|august|september|october|november|december"
    "|jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec"
)
_MONTH_NUM = {
    name: index
    for index, names in enumerate(
        (
            ("january", "jan"),
            ("february", "feb"),
            ("march", "mar"),
            ("april", "apr"),
            ("may",),
            ("june", "jun"),
            ("july", "jul"),
            ("august", "aug"),
            ("september", "sep", "sept"),
            ("october", "oct"),
            ("november", "nov"),
            ("december", "dec"),
        ),
        start=1,
    )
    for name in names
}
DATE_PATTERN = (
    r"(?P<date>\d{4}-\d{2}-\d{2}"
    rf"|(?:{_MONTHS})\.?\s+\d{{1,2}}(?:st|nd|rd|th)?,?\s+\d{{4}}"
    rf"|\d{{1,2}}(?:st|nd|rd|th)?\s+(?:{_MONTHS})\.?,?\s+\d{{4}}"
    rf"|(?:{_MONTHS})\.?\s+\d{{4}})"
)
_DATE_RE = re.compile(DATE_PATTERN, re.IGNORECASE)

_DEPRECATION_RE = re.compile(
    r"\b(?P<verb>deprecated|will\s+be\s+(?:removed|retired|deprecated|shut\s+down|sunset)|end[- ]of[- ]life"
    r"|sunset(?:s|ting)?|retire[sd]?|retiring|shut(?:s|ting)?\s+down)\b"
    rf"[^.\n]{{0,60}}?\b(?:on|by|after|as\s+of|in|from|effective)?\s*{DATE_PATTERN}",
    re.IGNORECASE,
)
_EFFECTIVE_RE = re.compile(
    rf"\b(?P<verb>effective|starting|beginning|takes\s+effect|as\s+of)\s+(?:on\s+)?{DATE_PATTERN}",
    re.IGNORECASE,
)
_CURRENCY = r"(?P<cur>[$€£])\s?(?P<amount>\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)"
_PER_PRICE_RE = re.compile(
    _CURRENCY
    + r"[ \t]*(?:/|per|a|an|each)[ \t]*(?P<per>month|mo|year|yr|annum|user|seat|member|request|hour|hr|"
    r"day|week|gb|tb|million(?:[ \t]+\w+)?|thousand(?:[ \t]+\w+)?|1(?:[,.]?000)+(?:[ \t]+\w+)?|1m[ \t]+\w+"
    r"|transaction|call)\b",
    re.IGNORECASE,
)
_PERCENT_FEE_RE = re.compile(
    r"(?<![\w.])(?P<pct>\d+(?:\.\d+)?)\s?%\s*\+\s*(?:(?P<cents>\d+)\s?¢|[$€£]\s?(?P<fixed>\d+(?:\.\d+)?))",
)
_VERSION_RE = re.compile(
    r"\b(?:latest|current|newest)\s+(?:stable\s+|lts\s+)?(?:version|release)\s+"
    r"(?:is\s+|of\s+[\w .-]{1,30}?\s+is\s+)?"
    r"v?(?P<version>\d+\.\d+(?:\.\d+)?(?:[-.](?:alpha|beta|rc)\.?\d*)?)\b",
    re.IGNORECASE,
)
_TABLE_ROW_RE = re.compile(r"^\s*\|(.+)\|\s*$")
_TABLE_RULE_RE = re.compile(r"^\s*\|?\s*:?-{3,}")
_CLAUSE_HEAD_RE = re.compile(
    r"^(?:#{1,6}\s+)?(?P<num>\d{1,3}(?:\.\d{1,3}){0,3})\.?\s+(?P<title>\S[^\n]{0,120})$"
)
_PERIOD_LABEL = {"mo": "month", "yr": "year", "annum": "year", "hr": "hour", "member": "user", "seat": "user"}


def parse_date(text: str) -> str | None:
    """Normalize a matched date to ``YYYY-MM-DD`` (or ``YYYY-MM`` for month-only dates)."""
    value = text.strip().lower().replace(",", " ")
    value = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", value)
    value = re.sub(r"\s+", " ", value).replace(".", "")
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return value
    parts = value.split(" ")
    try:
        if len(parts) == 3 and parts[0] in _MONTH_NUM:
            return f"{int(parts[2]):04d}-{_MONTH_NUM[parts[0]]:02d}-{int(parts[1]):02d}"
        if len(parts) == 3 and parts[1] in _MONTH_NUM:
            return f"{int(parts[2]):04d}-{_MONTH_NUM[parts[1]]:02d}-{int(parts[0]):02d}"
        if len(parts) == 2 and parts[0] in _MONTH_NUM:
            return f"{int(parts[1]):04d}-{_MONTH_NUM[parts[0]]:02d}"
    except ValueError:
        return None
    return None


def normalize_name(text: str) -> str:
    """Lowercase words only: the cross-source key for an entity name."""
    cleaned = re.sub(r"[`*_#\[\]()]", " ", text.lower())
    return " ".join(re.findall(r"[^\W_]+", cleaned))


def clean_entity_name(text: str) -> str:
    """Heading text as an entity name: markdown links and table residue removed, at most 80 chars."""
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = text.split("|", 1)[0]
    text = re.sub(r"[`*_#]+", "", text)
    return " ".join(text.split())[:80].strip()


def registrable_domain(url_or_host: str) -> str:
    host = (urlparse(url_or_host).hostname if "//" in url_or_host else url_or_host) or ""
    parts = host.lower().removeprefix("www.").split(".")
    if len(parts) >= 3 and len(parts[-2]) <= 3 and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _digest(*parts: Any) -> str:
    return hashlib.sha256("\x1f".join(str(part) for part in parts).encode("utf-8")).hexdigest()


def entity_id(host: str, name: str) -> str:
    return "ent_" + _digest(registrable_domain(host), normalize_name(name))[:16]


def _sentence_bounds(text: str, start: int, end: int) -> tuple[int, int]:
    left = max(text.rfind(mark, 0, start) for mark in (". ", "\n", "! ", "? ")) + 1
    right_candidates = [i for i in (text.find(mark, end) for mark in (". ", "\n")) if i >= 0]
    right = min(right_candidates) if right_candidates else len(text)
    return left, right


class _Builder:
    """Collects claims for one record and drops ambiguous ones."""

    def __init__(self, record: dict[str, Any]) -> None:
        self.record = record
        self.content: str = str(record.get("content") or "")
        self.url = str(record.get("url") or "")
        self.host = urlparse(self.url).hostname or ""
        self.headings = heading_index(self.content)
        raw_metadata = record.get("metadata")
        metadata: dict[str, Any] = raw_metadata if isinstance(raw_metadata, dict) else {}
        self.metadata = metadata
        raw_dates = metadata.get("dates")
        dates: dict[str, Any] = raw_dates if isinstance(raw_dates, dict) else {}
        self.stated_at = dates.get("updated_at") or dates.get("published_at")
        self.observed_at = dates.get("observed_at") or record.get("fetched_at")
        self.title = str(record.get("title") or "")
        meta = metadata.get("record")
        self.meta: dict[str, Any] = meta if isinstance(meta, dict) else {}
        kind = self.meta.get("kind")
        if not kind:
            from .record_meta import infer_kind

            kind = infer_kind(self.url, None)[0]
        self.kind = str(kind)
        self.claims: list[dict[str, Any]] = []

    def section_start(self, start: int) -> int:
        """Offset where the section holding ``start`` begins (after its heading line)."""
        found = max(self.content.rfind("\n#", 0, start), -1)
        if found < 0:
            return 0
        end = self.content.find("\n", found + 1)
        return end + 1 if 0 <= end < start else found + 1

    def entity_name(self, start: int) -> str:
        path = self.headings.path_at(start)
        return clean_entity_name(path[-1] if path else (self.title or self.host)) or self.host

    def add(
        self,
        *,
        rule: str,
        start: int,
        end: int,
        attribute: str,
        value: Any,
        unit: str | None = None,
        scope: dict[str, str] | None = None,
        entity: str | None = None,
        valid: dict[str, str] | None = None,
        normalized: Any = None,
    ) -> None:
        name = entity or self.entity_name(start)
        scope = {k: v for k, v in (scope or {}).items() if v}
        ent = entity_id(self.host, name)
        key = _digest(ent, attribute, sorted(scope.items()))
        self.claims.append(
            {
                "schema_version": CLAIMS_SCHEMA_VERSION,
                "claim_id": "clm_" + key[:20],
                "entity": {"id": ent, "name": name, "key": normalize_name(name)},
                "attribute": attribute,
                "value": value,
                "unit": unit,
                "value_key": _digest(normalized if normalized is not None else value, unit)[:16],
                "scope": scope,
                "valid": valid or {},
                "stated_at": self.stated_at,
                "observed_at": self.observed_at,
                "source": {
                    "url": self.url,
                    "host": self.host,
                    "domain": registrable_domain(self.host) if self.host else "",
                    "source_name": self.metadata.get("docpull_project_source"),
                    "kind": self.kind,
                    "publisher": self.meta.get("publisher"),
                    "first_party": self.meta.get("first_party"),
                },
                "span": {
                    "content_hash": self.record.get("content_hash"),
                    "char_start": start,
                    "char_end": end,
                    "text": self.content[start:end],
                },
                "extractor": {
                    "rule": rule,
                    "confidence": RULE_CONFIDENCE[rule],
                    "version": EXTRACTOR_VERSION,
                },
            }
        )

    def finish(self, min_confidence: float) -> list[dict[str, Any]]:
        by_id: dict[str, list[dict[str, Any]]] = {}
        for claim in self.claims:
            by_id.setdefault(claim["claim_id"], []).append(claim)
        kept = []
        for group in by_id.values():
            if len({claim["value_key"] for claim in group}) > 1:
                continue  # ambiguous inside one document: tiers, examples, history
            claim = min(group, key=lambda c: c["span"]["char_start"])
            if claim["extractor"]["confidence"] >= min_confidence:
                kept.append(claim)
        return sorted(kept, key=lambda c: (c["span"]["char_start"], c["claim_id"]))


def _limit_claims(builder: _Builder) -> None:
    for fact in fact_spans(builder.content):
        if fact["name"] == "price":
            continue  # prices come from the price rules, which keep periods
        builder.add(
            rule="fact.limit",
            start=fact["start"],
            end=fact["end"],
            attribute=fact["term"],
            value=fact["value"],
            unit=fact["unit"],
            scope={"dimension": fact["dimension"]},
            normalized=fact["normalized"],
        )


_LABEL_SKIP = re.compile(
    r"^(?:custom|add-on|free|paid|included|n/?a|contact\s+(?:us|sales)|unlimited|yes|no|[-—–]+)$", re.I
)


def _item_label(text: str, start: int, heading_start: int) -> str | None:
    """Pricing pages list items as ``Label`` then value lines. Walk back up to 4 short lines for the label."""
    line_start = text.rfind("\n", 0, start) + 1
    lines = text[heading_start : max(heading_start, line_start)].split("\n")
    seen = 0
    for line in reversed(lines):
        line = clean_entity_name(line.strip())
        if not line:
            continue
        seen += 1
        if seen > 4 or line.startswith("#"):
            return None
        if _LABEL_SKIP.match(line) or re.search(r"[\d$€£%]", line) or len(line) > 60:
            continue
        return line
    return None


def _price_claims(builder: _Builder) -> None:
    text = builder.content
    for match in _PER_PRICE_RE.finditer(text):
        per = match.group("per").lower()
        per = re.sub(r"^1[,.]?000[,.]?000\b", "million", per)
        per = _PERIOD_LABEL.get(per, per)
        amount = float(match.group("amount").replace(",", ""))
        line_start = text.rfind("\n", 0, match.start()) + 1
        if text[line_start : match.start()].lstrip().startswith("|"):
            continue  # table cells are claimed by the table rule, which knows the plan
        left, _ = _sentence_bounds(text, match.start(), match.end())
        # "was $20", "previously $20", "from $20": history and ranges are not current prices.
        if re.search(
            r"\b(?:was|were|previously|formerly|from|starting\s+at|up\s+to|save)\s*$",
            text[left : match.start()],
            re.I,
        ):
            continue
        own_line = text[line_start : match.start()].strip()
        label = None if own_line else _item_label(text, match.start(), builder.section_start(match.start()))
        heading = builder.entity_name(match.start())
        builder.add(
            rule="price.amount_per",
            start=match.start(),
            end=match.end(),
            attribute="price",
            value=_display(amount),
            unit=f"{match.group('cur')} per {per}",
            scope={"per": per},
            entity=f"{heading} / {label}" if label and label != heading else None,
            normalized=amount,
        )
    for match in _PERCENT_FEE_RE.finditer(text):
        fixed = match.group("cents")
        fixed_value = float(fixed) / 100 if fixed else float(match.group("fixed"))
        value = f"{match.group('pct')}% + {fixed_value:.2f}"
        builder.add(
            rule="price.percent_fee",
            start=match.start(),
            end=match.end(),
            attribute="fee",
            value=value,
            unit="percent + fixed",
        )


def _table_claims(builder: _Builder) -> None:
    """Pricing tables: header row names plans, first column names the row; currency cells are claims."""
    text = builder.content
    lines = text.splitlines(keepends=True)
    offset = 0
    header: list[str] | None = None
    for index, line in enumerate(lines):
        row = _TABLE_ROW_RE.match(line)
        if not row:
            header = None
            offset += len(line)
            continue
        cells = [cell.strip() for cell in row.group(1).split("|")]
        next_line = lines[index + 1] if index + 1 < len(lines) else ""
        if header is None and _TABLE_RULE_RE.match(next_line):
            header = cells
        elif _TABLE_RULE_RE.match(line):
            pass
        elif header is not None and len(cells) == len(header):
            label = cells[0]
            cursor = offset + line.index("|") + 1
            for column, cell in enumerate(cells):
                cell_start = line.find(cell, cursor - offset) + offset if cell else cursor
                cursor = cell_start + len(cell)
                if column == 0 or not cell:
                    continue
                price = re.fullmatch(
                    r"[$€£]\s?(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)(?:\s*(?:/|per)\s*(\w+))?", cell
                )
                if price and label and header[column]:
                    amount = float(price.group(1).replace(",", ""))
                    per = _PERIOD_LABEL.get((price.group(2) or "").lower(), (price.group(2) or "").lower())
                    builder.add(
                        rule="price.table",
                        start=cell_start,
                        end=cell_start + len(cell),
                        attribute=normalize_name(label) or "price",
                        value=_display(amount),
                        unit=cell[0] + (f" per {per}" if per else ""),
                        scope={"plan": normalize_name(header[column])},
                        entity=builder.entity_name(offset),
                        normalized=amount,
                    )
        offset += len(line)


def _date_claims(builder: _Builder) -> None:
    text = builder.content
    for match in _DEPRECATION_RE.finditer(text):
        date = parse_date(match.group("date"))
        if not date:
            continue
        left, _ = _sentence_bounds(text, match.start(), match.end())
        subject = text[left : match.start()].strip(" -*:") or builder.entity_name(match.start())
        subject = re.sub(r"\s+(?:is|are|was|will|has|have|been|be)\s*$", "", subject, flags=re.I)[
            -80:
        ].strip()
        builder.add(
            rule="date.deprecation",
            start=match.start(),
            end=match.end(),
            attribute="deprecation_date",
            value=date,
            scope={"subject": normalize_name(subject)},
            valid={"until": date},
        )
    for match in _EFFECTIVE_RE.finditer(text):
        date = parse_date(match.group("date"))
        if not date:
            continue
        left, _ = _sentence_bounds(text, match.start(), match.end())
        lead = text[left : match.start()].strip(" -*:>")
        if lead and not lead.endswith(",") and builder.kind not in {"policy", "pricing", "changelog"}:
            continue  # "... and as of May 2024 the CA is X": a dated aside, not an effective date
        builder.add(
            rule="date.effective",
            start=match.start(),
            end=match.end(),
            attribute="effective_date",
            value=date,
            valid={"from": date},
        )


def _version_claims(builder: _Builder) -> None:
    for match in _VERSION_RE.finditer(builder.content):
        builder.add(
            rule="version.current",
            start=match.start(),
            end=match.end(),
            attribute="current_version",
            value=match.group("version"),
        )


def _changelog_claims(builder: _Builder) -> None:
    """Dated changelog headings: each entry is a claim that it shipped on that date."""
    if builder.kind != "changelog":
        return
    text = builder.content
    for match in re.finditer(r"^#{1,6}\s+(?P<head>[^\n]+)$", text, re.MULTILINE):
        head = match.group("head")
        found = _DATE_RE.search(head)
        if not found:
            continue
        date = parse_date(found.group("date"))
        title = normalize_name(_DATE_RE.sub(" ", head)) or "entry"
        if date:
            builder.add(
                rule="changelog.entry",
                start=match.start(),
                end=match.end(),
                attribute="released_on",
                value=date,
                scope={"entry": title},
                entity=builder.title or builder.host,
            )


def _policy_clause_claims(builder: _Builder) -> None:
    """Numbered policy clauses: the value is the clause text hash, so edits show up per clause."""
    if builder.kind != "policy":
        return
    text = builder.content
    heads = [
        m for m in re.finditer(r"^[^\n]+$", text, re.MULTILINE) if _CLAUSE_HEAD_RE.match(m.group(0).strip())
    ]
    for index, head in enumerate(heads):
        parsed = _CLAUSE_HEAD_RE.match(head.group(0).strip())
        if parsed is None:
            continue
        end = heads[index + 1].start() if index + 1 < len(heads) else len(text)
        body = " ".join(text[head.end() : end].split())
        if not body:
            continue
        builder.add(
            rule="policy.clause",
            start=head.start(),
            end=end,
            attribute="clause_text",
            value=_digest(body)[:16],
            scope={"clause": parsed.group("num")},
            entity=builder.title or builder.host,
        )
        builder.claims[-1]["clause_title"] = parsed.group("title").strip(" #*")


# --- per-kind rules ----------------------------------------------------------
# Each fires only on its page kind (``metadata.record.kind``), so a byline-shaped
# line on a docs page or a lone price on a blog post claims nothing.

_LONE_PRICE_RE = re.compile(
    r"^[ \t]*(?:\*\*)?(?:(?P<label>price|our price|sale price|list price|now)\s*:?\s*)?(?:\*\*)?\s*"
    r"(?P<cur>[$€£])\s?(?P<amount>\d{1,3}(?:,\d{3})+(?:\.\d{2})?|\d+(?:\.\d{2})?)"
    r"(?:\s*(?P<code>USD|EUR|GBP))?\s*(?:\*\*)?[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)


def _product_claims(builder: _Builder) -> None:
    """A product page's price: a line that states one price and nothing else."""
    if builder.kind != "product":
        return
    for match in _LONE_PRICE_RE.finditer(builder.content):
        line_start = builder.content.rfind("\n", 0, match.start()) + 1
        if "~~" in builder.content[line_start : match.end()]:
            continue  # struck-through "was" price
        amount = float(match.group("amount").replace(",", ""))
        unit = match.group("cur")
        builder.add(
            rule="product.price",
            start=match.start("cur"),
            end=match.end("amount"),
            attribute="price",
            value=_display(amount),
            unit=unit,
            entity=clean_entity_name(builder.title) or builder.host,
            normalized=round(amount, 6),
        )


_BYLINE_RE = re.compile(
    r"^[ \t>*_]*(?:[Bb]y|[Ww]ritten by|[Aa]uthor:)[ \t]+(?:\[)?"
    r"(?P<name>[A-Z][\w'’.-]+(?:[ \t]+[A-Z][\w'’.-]+){0,3})"
    r"(?:\]\([^)]*\))?[ \t]*(?:[,|·•–-].*)?$",
    re.MULTILINE,
)
_ARTICLE_DATE_RE = re.compile(
    rf"^[ \t>*_]*(?P<which>published|posted|updated|last updated)(?:[ \t]+on)?[ \t]*:?[ \t]*{DATE_PATTERN}",
    re.IGNORECASE | re.MULTILINE,
)
_AUTHOR_LINK_RE = re.compile(
    r"\[(?P<name>[A-Z][^\]\n]{1,58})\]\((?:https?://[^)\s]*)?/(?:author|authors|people|profile)/[^)\s]+"
    r"(?:[ \t]+\"[^\"]*\")?\)"
)
_LONE_DATE_RE = re.compile(rf"^[ \t*_]*{DATE_PATTERN}[ \t*_]*$", re.IGNORECASE | re.MULTILINE)
_HEAD_CHARS = 1500


def _article_claims(builder: _Builder) -> None:
    """Author and publication dates from the byline block at the top of an article."""
    if builder.kind != "article":
        return
    head = builder.content[:_HEAD_CHARS]
    entity = clean_entity_name(builder.title) or builder.host
    for match in _BYLINE_RE.finditer(head):
        builder.add(
            rule="article.byline",
            start=match.start("name"),
            end=match.end("name"),
            attribute="author",
            value=match.group("name").strip(),
            entity=entity,
        )
    for match in _AUTHOR_LINK_RE.finditer(head):
        builder.add(
            rule="article.byline",
            start=match.start("name"),
            end=match.end("name"),
            attribute="author",
            value=match.group("name").strip(),
            entity=entity,
        )
    lone = _LONE_DATE_RE.search(head)
    if lone and not _ARTICLE_DATE_RE.search(head):
        date = parse_date(lone.group("date"))
        if date:
            builder.add(
                rule="article.byline",
                start=lone.start("date"),
                end=lone.end("date"),
                attribute="published_on",
                value=date,
                entity=entity,
            )
    for match in _ARTICLE_DATE_RE.finditer(head):
        date = parse_date(match.group("date"))
        if not date:
            continue
        which = match.group("which").casefold()
        builder.add(
            rule="article.byline",
            start=match.start(),
            end=match.end(),
            attribute="updated_on" if "updated" in which else "published_on",
            value=date,
            entity=entity,
        )


_ACCEPTED_RE = re.compile(
    r"^[ \t]*(?:#{1,6}[ \t]+)?(?:[✓✔☑][ \t]*)?(?:\*\*)?"
    r"(?:accepted answer|accepted solution|marked as (?:the )?(?:answer|solution)|solution)"
    r"(?:\*\*)?[ \t]*:?[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)


def _forum_claims(builder: _Builder) -> None:
    """The accepted answer on a forum thread; the value is the answer text hash."""
    if builder.kind != "forum":
        return
    text = builder.content
    for match in _ACCEPTED_RE.finditer(text):
        body_start = match.end()
        stop = re.search(r"\n#{1,6}[ \t]|\n\n\n", text[body_start:])
        body_end = body_start + stop.start() if stop else len(text)
        body = " ".join(text[body_start:body_end].split())
        if len(body) < 20:
            continue
        builder.add(
            rule="forum.accepted_answer",
            start=match.start(),
            end=body_end,
            attribute="accepted_answer",
            value=_digest(body)[:16],
            entity=clean_entity_name(builder.title) or builder.host,
        )


_FIELD_LINE_RE = re.compile(r"^- (?P<field>[A-Z][A-Za-z ]+):[ \t]+(?P<value>.+?)[ \t]*$", re.MULTILINE)
_PAPER_FIELDS = {"Published": "published_on", "DOI": "doi", "Identifier": "identifier"}


def _paper_claims(builder: _Builder) -> None:
    """Identifier, DOI and publication date from a paper record's field list."""
    if builder.kind != "paper":
        return
    entity = clean_entity_name(builder.title) or builder.host
    for match in _FIELD_LINE_RE.finditer(builder.content[:_HEAD_CHARS]):
        attribute = _PAPER_FIELDS.get(match.group("field"))
        raw = match.group("value").strip("` ")
        if not attribute or not raw or raw.casefold() in {"unknown", "none"}:
            continue
        value = parse_date(raw) if attribute == "published_on" else raw
        if value:
            builder.add(
                rule="paper.metadata",
                start=match.start("value"),
                end=match.end("value"),
                attribute=attribute,
                value=value,
                entity=entity,
            )


_COLUMN_LINE_RE = re.compile(r"^- `(?P<name>[^`\n]+)`: types=(?P<types>[^;\n]*);", re.MULTILINE)


def _dataset_claims(builder: _Builder) -> None:
    """Row and column counts and per-column types from a dataset summary."""
    if builder.kind != "dataset":
        return
    entity = clean_entity_name(re.sub(r"^Dataset:\s*", "", builder.title)) or builder.host
    for match in _FIELD_LINE_RE.finditer(builder.content):
        field = match.group("field")
        if field not in {"Rows", "Columns"} or not match.group("value").isdigit():
            continue
        builder.add(
            rule="dataset.shape",
            start=match.start("value"),
            end=match.end("value"),
            attribute="row_count" if field == "Rows" else "column_count",
            value=int(match.group("value")),
            entity=entity,
        )
    for match in _COLUMN_LINE_RE.finditer(builder.content):
        builder.add(
            rule="dataset.shape",
            start=match.start("types"),
            end=match.end("types"),
            attribute="column_type",
            value=match.group("types").strip(),
            scope={"column": match.group("name")},
            entity=entity,
        )


_SEGMENT_START_RE = re.compile(r"^- Start:[ \t]+(?P<at>\d[\d:.,]*)[ \t]*$", re.MULTILINE)


def _mark_transcript_time(claims: list[dict[str, Any]], builder: _Builder) -> None:
    """Transcript claims keep the segment's start time, so a citation can seek to it."""
    if builder.kind != "transcript":
        return
    found = _SEGMENT_START_RE.search(builder.content[:_HEAD_CHARS])
    if found:
        for claim in claims:
            claim["span"]["at"] = found.group("at")


def _display(value: float) -> int | float:
    return int(value) if value == int(value) else value


def _apply_valid_time(claims: list[dict[str, Any]], content: str) -> None:
    """An effective date in a paragraph sets ``valid.from`` for the other claims in that paragraph."""
    effective = [c for c in claims if c["attribute"] == "effective_date"]
    for claim in claims:
        if claim["attribute"] == "effective_date" or claim["valid"].get("from"):
            continue
        start = claim["span"]["char_start"]
        para_start = content.rfind("\n\n", 0, start) + 1
        para_end = content.find("\n\n", start)
        para_end = len(content) if para_end < 0 else para_end
        for marker in effective:
            if para_start <= marker["span"]["char_start"] < para_end:
                claim["valid"]["from"] = marker["value"]
                break


def extract_claims(
    record: dict[str, Any], *, min_confidence: float = DEFAULT_MIN_CONFIDENCE
) -> list[dict[str, Any]]:
    """Extract claims from one locked record. Deterministic; no network, no model."""
    builder = _Builder(record)
    if not builder.content:
        return []
    for rule in (
        _limit_claims,
        _price_claims,
        _table_claims,
        _date_claims,
        _version_claims,
        _changelog_claims,
        _policy_clause_claims,
        _product_claims,
        _article_claims,
        _forum_claims,
        _paper_claims,
        _dataset_claims,
    ):
        rule(builder)
    claims = builder.finish(min_confidence)
    _apply_valid_time(claims, builder.content)
    _mark_transcript_time(claims, builder)
    return claims


def extract_all(
    records: Iterable[dict[str, Any]], *, min_confidence: float = DEFAULT_MIN_CONFIDENCE
) -> list[dict[str, Any]]:
    claims: list[dict[str, Any]] = []
    for record in records:
        claims.extend(extract_claims(record, min_confidence=min_confidence))
    return claims


def claims_in_span(claims: list[dict[str, Any]], url: str, start: int, end: int) -> list[dict[str, Any]]:
    """Claims from ``url`` whose evidence lies inside ``[start, end)``."""
    return [
        c
        for c in claims
        if c["source"]["url"] == url and c["span"]["char_start"] >= start and c["span"]["char_end"] <= end
    ]


# --- claim-level diff -------------------------------------------------------

DIFF_LEVELS = ("none", "patch", "minor", "breaking")


def _claim_key(claim: dict[str, Any]) -> tuple[str, str]:
    return str(claim["source"]["url"]), str(claim["claim_id"])


def _brief(claim: dict[str, Any]) -> dict[str, Any]:
    return {
        "claim_id": claim["claim_id"],
        "url": claim["source"]["url"],
        "entity": claim["entity"]["name"],
        "attribute": claim["attribute"],
        "scope": claim["scope"],
        "value": claim["value"],
        "unit": claim["unit"],
        "valid": claim["valid"],
        "span": {"char_start": claim["span"]["char_start"], "char_end": claim["span"]["char_end"]},
    }


def diff_claims(
    old_claims: list[dict[str, Any]],
    new_claims: list[dict[str, Any]],
    *,
    changed_urls: Iterable[str] = (),
) -> dict[str, Any]:
    """Classify a lock update by what changed in meaning.

    ``breaking``: a claim's value or validity changed, or a claim disappeared.
    ``minor``: new claims only. ``patch``: pages changed but no claim did.
    """
    old = {_claim_key(c): c for c in old_claims}
    new = {_claim_key(c): c for c in new_claims}
    changed: list[dict[str, Any]] = []
    validity: list[dict[str, Any]] = []
    added: list[dict[str, Any]] = []
    for key, claim in new.items():
        before = old.get(key)
        if before is None:
            added.append(_brief(claim))
        elif before["value_key"] != claim["value_key"]:
            changed.append({"old": _brief(before), "new": _brief(claim), "change": "value"})
        elif before["valid"] != claim["valid"]:
            validity.append({"old": _brief(before), "new": _brief(claim), "change": "validity"})
    removed = [_brief(claim) for key, claim in old.items() if key not in new]
    claim_urls = {key[0] for key in old} | {key[0] for key in new}
    touched = {item["new"]["url"] for item in changed + validity} | {c["url"] for c in added + removed}
    patch_urls = sorted(url for url in set(changed_urls) if url not in touched)
    if changed or validity or removed:
        level = "breaking"
    elif added:
        level = "minor"
    elif patch_urls:
        level = "patch"
    else:
        level = "none"
    return {
        "level": level,
        "summary": {
            "changed": len(changed),
            "validity_changed": len(validity),
            "added": len(added),
            "removed": len(removed),
            "patch_only_urls": len(patch_urls),
            "unchanged": sum(
                1 for key in new if key in old and old[key]["value_key"] == new[key]["value_key"]
            ),
            "urls_with_claims": len(claim_urls),
        },
        "changed": changed,
        "validity_changed": validity,
        "added": added,
        "removed": removed,
        "patch_only_urls": patch_urls,
    }


# --- agreement ---------------------------------------------------------------

AGREEMENT_STATUSES = ("agree", "disagree", "single_source")


def _agreement_key(claim: dict[str, Any]) -> tuple[str, str, tuple[tuple[str, str], ...]]:
    return claim["entity"]["key"], claim["attribute"], tuple(sorted(claim["scope"].items()))


def agreement(claims: list[dict[str, Any]]) -> dict[str, Any]:
    """Group claims about the same entity, attribute and scope across pages and sources.

    Disagreement is reported, never resolved: groups list every value with its
    sources, first-party sources first. ``preferred`` is set only when exactly one
    value has first-party support.
    """
    groups: dict[tuple[str, str, tuple[tuple[str, str], ...]], list[dict[str, Any]]] = {}
    for claim in claims:
        groups.setdefault(_agreement_key(claim), []).append(claim)
    rows = []
    counts = dict.fromkeys(AGREEMENT_STATUSES, 0)
    for (entity_key, attribute, scope), members in sorted(groups.items()):
        urls = {c["source"]["url"] for c in members}
        if len(urls) < 2:
            status = "single_source"
        elif len({c["value_key"] for c in members}) == 1:
            status = "agree"
        else:
            status = "disagree"
        counts[status] += 1
        if status == "single_source":
            continue
        values: dict[str, dict[str, Any]] = {}
        for claim in sorted(
            members, key=lambda c: (c["source"].get("first_party") is not True, c["source"]["url"])
        ):
            entry = values.setdefault(
                claim["value_key"],
                {"value": claim["value"], "unit": claim["unit"], "first_party": False, "sources": []},
            )
            entry["first_party"] = entry["first_party"] or claim["source"].get("first_party") is True
            entry["sources"].append(
                {
                    "url": claim["source"]["url"],
                    "claim_id": claim["claim_id"],
                    "first_party": claim["source"].get("first_party"),
                    "stated_at": claim.get("stated_at"),
                    "observed_at": claim.get("observed_at"),
                }
            )
        ordered = sorted(values.values(), key=lambda v: (not v["first_party"], -len(v["sources"])))
        first_party_values = [v for v in ordered if v["first_party"]]
        rows.append(
            {
                "status": status,
                "entity": members[0]["entity"]["name"],
                "entity_key": entity_key,
                "attribute": attribute,
                "scope": dict(scope),
                "values": ordered,
                "preferred": first_party_values[0]["value"] if len(first_party_values) == 1 else None,
            }
        )
    return {"summary": {**counts, "groups": len(groups)}, "groups": rows}


# --- run artifacts -------------------------------------------------------------

CLAIMS_FILENAME = "claims.jsonl"


def write_run_claims(run_dir: Any, records: list[dict[str, Any]]) -> int:
    from .project import _write_jsonl

    claims = extract_all(records)
    _write_jsonl(run_dir / CLAIMS_FILENAME, claims)
    return len(claims)


def run_claims(run_dir: Any) -> list[dict[str, Any]]:
    """Claims for a run: ``claims.jsonl`` when present and current, else extracted from its documents."""
    import json

    path = run_dir / CLAIMS_FILENAME
    if path.exists():
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").split("\n") if line.strip()]
        # An empty file does not say which extractor found nothing.
        if rows and all(row.get("extractor", {}).get("version") == EXTRACTOR_VERSION for row in rows):
            return rows
    documents = run_dir / "documents.jsonl"
    if not documents.exists():
        return []
    records = [json.loads(line) for line in documents.read_text(encoding="utf-8").split("\n") if line.strip()]
    return extract_all(records)


def _project_run(root: Any, run_id: str | None) -> tuple[Any, str]:
    from pathlib import Path

    from .project import ProjectError, _read_context_lock, _run_dir_for_id, find_project_root, project_paths

    project_root = find_project_root(Path(root) if root else Path.cwd())
    paths = project_paths(project_root)
    if run_id is None:
        lock = _read_context_lock(paths.context_lock)
        run_id = str(lock["run_id"]) if lock and lock.get("run_id") else None
    if not run_id:
        raise ProjectError("No locked run. Run `docpull sync` or pass --run.")
    selected, run_dir = _run_dir_for_id(paths, run_id)
    if not run_dir.exists():
        raise ProjectError(f"Run {selected} does not exist")
    return run_dir, selected


def project_claims(
    *,
    root: Any = None,
    run_id: str | None = None,
    url: str | None = None,
    entity: str | None = None,
    attribute: str | None = None,
) -> dict[str, Any]:
    run_dir, selected = _project_run(root, run_id)
    claims = run_claims(run_dir)
    if url:
        claims = [c for c in claims if c["source"]["url"] == url]
    if entity:
        key = normalize_name(entity)
        claims = [c for c in claims if key in c["entity"]["key"]]
    if attribute:
        claims = [c for c in claims if c["attribute"] == attribute]
    return {
        "schema_version": CLAIMS_SCHEMA_VERSION,
        "run_id": selected,
        "count": len(claims),
        "claims": claims,
    }


def project_needs(*, root: Any = None, run_id: str | None = None) -> dict[str, Any]:
    from pathlib import Path

    from .context_needs import check_needs
    from .project import find_project_root, load_project_config

    project_root = find_project_root(Path(root) if root else Path.cwd())
    config = load_project_config(project_root)
    run_dir, selected = _project_run(project_root, run_id)
    needs = [need.model_dump() for need in config.needs or []]
    return {"run_id": selected, **check_needs(needs, run_claims(run_dir))}


def _needs_cli(run_id: str | None, json_output: bool) -> int:
    import json
    import sys

    from .project import ProjectError

    try:
        payload = project_needs(run_id=run_id)
    except ProjectError as err:
        print(f"docpull claims: {err}", file=sys.stderr)
        return 1
    if json_output:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        summary = payload["summary"]
        if not summary["total"]:
            print("No `needs` in docpull.yaml.")
            return 0
        print(
            f"Run {payload['run_id']}: {summary['covered']} covered, {summary['disputed']} disputed, "
            f"{summary['uncovered']} uncovered"
        )
        for row in payload["needs"]:
            values = "; ".join(f"{v['value']}{' ' + v['unit'] if v['unit'] else ''}" for v in row["values"])
            print(f"- {row['id']}: {row['status']}" + (f" ({values})" if values else ""))
    return 0 if payload["summary"]["covered"] == payload["summary"]["total"] else 1


def run_claims_cli(argv: list[str] | None = None) -> int:
    import argparse
    import json
    import sys

    from .project import ProjectError

    parser = argparse.ArgumentParser(
        prog="docpull claims",
        description="List the facts locked pages state (prices, limits, dates, versions) with spans.",
    )
    parser.add_argument("--run", dest="run_id", help="Run to read (default: locked run)")
    parser.add_argument("--url", help="Only claims from this URL")
    parser.add_argument("--entity", help="Only claims whose entity name contains this")
    parser.add_argument("--attribute", help="Only this attribute (price, timeout, deprecation_date, ...)")
    parser.add_argument(
        "--agreement",
        action="store_true",
        help="Group claims across pages and sources: agree, disagree, single source",
    )
    parser.add_argument(
        "--needs",
        action="store_true",
        help="Check the `needs` in docpull.yaml: covered, disputed or uncovered by locked claims",
    )
    parser.add_argument("--json", action="store_true", dest="json_output")
    args = parser.parse_args(argv)
    if args.needs:
        return _needs_cli(args.run_id, args.json_output)
    try:
        payload = project_claims(
            run_id=args.run_id, url=args.url, entity=args.entity, attribute=args.attribute
        )
    except ProjectError as err:
        print(f"docpull claims: {err}", file=sys.stderr)
        return 1
    if args.agreement:
        payload = {"run_id": payload["run_id"], **agreement(payload["claims"])}
    if args.json_output:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0
    if args.agreement:
        summary = payload["summary"]
        print(
            f"Run {payload['run_id']}: {summary['agree']} agree, {summary['disagree']} disagree, "
            f"{summary['single_source']} single source"
        )
        for group in payload["groups"]:
            if group["status"] != "disagree":
                continue
            scope = ", ".join(f"{k}={v}" for k, v in group["scope"].items())
            print(f"- {group['entity']} / {group['attribute']}" + (f" ({scope})" if scope else ""))
            for value in group["values"]:
                mark = " [first-party]" if value["first_party"] else ""
                unit = f" {value['unit']}" if value["unit"] else ""
                print(f"    {value['value']}{unit}{mark}: " + ", ".join(s["url"] for s in value["sources"]))
        return 0
    print(f"Run {payload['run_id']}: {payload['count']} claims")
    for claim in payload["claims"]:
        unit = f" {claim['unit']}" if claim["unit"] else ""
        scope = ", ".join(f"{k}={v}" for k, v in claim["scope"].items())
        print(
            f"- {claim['entity']['name']} / {claim['attribute']} = {claim['value']}{unit}"
            + (f" ({scope})" if scope else "")
            + f"  [{claim['extractor']['rule']}] {claim['source']['url']}#{claim['span']['char_start']}"
        )
    return 0


__all__ = [
    "AGREEMENT_STATUSES",
    "CLAIMS_FILENAME",
    "CLAIMS_SCHEMA_VERSION",
    "DIFF_LEVELS",
    "DEFAULT_MIN_CONFIDENCE",
    "RULE_CONFIDENCE",
    "agreement",
    "claims_in_span",
    "diff_claims",
    "entity_id",
    "extract_all",
    "extract_claims",
    "normalize_name",
    "parse_date",
    "project_claims",
    "project_needs",
    "run_claims",
    "run_claims_cli",
    "registrable_domain",
    "write_run_claims",
]
