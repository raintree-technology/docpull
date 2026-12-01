"""Record dates and freshness policy for locked context.

Every locked record gets ``metadata.dates``: when the page says it was
published and updated, when DocPull observed it, and ``valid_as_of`` (the
latest of those the record can vouch for). Each field names the rule that set
it, so a reader can see whether a date came from the page, the server, the
sitemap, or the fetch itself.

Freshness is a per-source ``stale_after`` duration (``12h``, ``30d``, ``2w``).
A record is ``aged`` when DocPull last observed it longer ago than that. The
policy is resolved per source, then the project default, then a built-in
default for fast-moving source types. Plain websites have no built-in default.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any

from .time_utils import utc_now

DATES_SCHEMA_VERSION = 1

# Built-in freshness for source types that change on a known cadence.
DEFAULT_STALE_AFTER: dict[str, str] = {
    "feed": "7d",
    "product": "14d",
    "package": "30d",
    "repo": "30d",
    "openapi": "30d",
    "policy": "30d",
}

_DURATION = re.compile(r"^\s*(\d+)\s*([hdw]?)\s*$", re.IGNORECASE)
_UNITS = {"h": "hours", "d": "days", "w": "weeks", "": "days"}

# (metadata key, rule name), in priority order.
_PUBLISHED_RULES = (
    ("published_time", "page_metadata"),
    ("filing_date", "filing_metadata"),
    ("published_at", "source_metadata"),
)
_UPDATED_RULES = (
    ("modified_time", "page_metadata"),
    ("updated_at", "source_metadata"),
    ("http_last_modified", "http_last_modified"),
    ("sitemap_lastmod", "sitemap_lastmod"),
)


def _metadata(record: dict[str, Any]) -> dict[str, Any]:
    value = record.get("metadata")
    return value if isinstance(value, dict) else {}


class FreshnessError(ValueError):
    """Invalid freshness configuration."""


def parse_duration(value: str) -> timedelta:
    """Parse ``12h``, ``30d``, ``2w`` or a bare number of days."""
    match = _DURATION.match(str(value))
    if not match or int(match.group(1)) <= 0:
        raise FreshnessError(f"invalid duration {value!r}; use a positive number with h, d, or w (e.g. 30d)")
    return timedelta(**{_UNITS[match.group(2).lower()]: int(match.group(1))})


def validate_duration(value: str | None) -> str | None:
    if value is None:
        return None
    parse_duration(value)
    return str(value).strip()


def parse_date(value: Any) -> datetime | None:
    """Parse ISO-8601 dates and timestamps or HTTP dates as aware UTC datetimes."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    iso = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(iso)
    except ValueError:
        try:
            parsed = parsedate_to_datetime(text)
        except (TypeError, ValueError, IndexError):
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _first(
    metadata: dict[str, Any], rules: tuple[tuple[str, str], ...]
) -> tuple[datetime | None, str | None]:
    for key, rule in rules:
        parsed = parse_date(metadata.get(key))
        if parsed is not None:
            return parsed, rule
    return None, None


def record_dates(record: dict[str, Any]) -> dict[str, Any]:
    """Derive ``published_at``, ``updated_at``, ``observed_at`` and ``valid_as_of`` for a record."""
    metadata = _metadata(record)
    published, published_rule = _first(metadata, _PUBLISHED_RULES)
    updated, updated_rule = _first(metadata, _UPDATED_RULES)
    observed, observed_rule = None, None
    for value, rule in (
        (record.get("fetched_at"), "fetched_at"),
        (metadata.get("fetched_at"), "fetched_at"),
        (record.get("retrieved_at"), "retrieved_at"),
        (metadata.get("crawled_at"), "crawled_at"),
    ):
        observed = parse_date(value)
        if observed is not None:
            observed_rule = rule
            break
    # Future-dated page metadata is clamped to the observation time.
    if observed is not None:
        published = min(published, observed) if published else None
        updated = min(updated, observed) if updated else None
    # The locked content is vouched for as of the observation; without one, as of
    # the latest date the page itself claims.
    valid, valid_rule = observed, "observed_at" if observed else None
    if valid is None and (updated or published):
        valid, valid_rule = (updated, "updated_at") if updated else (published, "published_at")
    rules = {
        key: rule
        for key, rule in (
            ("published_at", published_rule),
            ("updated_at", updated_rule),
            ("observed_at", observed_rule),
            ("valid_as_of", valid_rule),
        )
        if rule
    }

    def iso(value: datetime | None) -> str | None:
        return value.isoformat() if value else None

    return {
        "schema_version": DATES_SCHEMA_VERSION,
        "published_at": iso(published),
        "updated_at": iso(updated),
        "observed_at": iso(observed),
        "valid_as_of": iso(valid),
        "rules": rules,
    }


def annotate_record_dates(record: dict[str, Any]) -> dict[str, Any]:
    """Set ``metadata.dates`` on a record in place and return it."""
    metadata = record.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}
        record["metadata"] = metadata
    metadata["dates"] = record_dates(record)
    return record


def stale_after_for(
    source_stale_after: str | None,
    source_type: str | None,
    project_stale_after: str | None,
) -> tuple[str | None, str | None]:
    """Resolve the ``stale_after`` duration for a source and the rule that set it."""
    if source_stale_after:
        return source_stale_after, "source"
    if project_stale_after:
        return project_stale_after, "project"
    default = DEFAULT_STALE_AFTER.get(source_type or "")
    if default:
        return default, f"default:{source_type}"
    return None, None


def record_observed_at(record: dict[str, Any]) -> datetime | None:
    metadata = _metadata(record)
    dates = metadata.get("dates") if isinstance(metadata.get("dates"), dict) else None
    if dates and parse_date(dates.get("observed_at")):
        return parse_date(dates.get("observed_at"))
    return parse_date(record_dates(record).get("observed_at"))


def is_aged(record: dict[str, Any], stale_after: str | None, now: datetime | None = None) -> bool | None:
    """True when the record was observed longer ago than ``stale_after``; None when unknown."""
    if not stale_after:
        return None
    observed = record_observed_at(record)
    if observed is None:
        return None
    return (now or utc_now()) - observed > parse_duration(stale_after)


def record_content_date(record: dict[str, Any]) -> datetime | None:
    """When the page says its content dates from: ``updated_at``, else ``published_at``."""
    metadata = _metadata(record)
    stored = metadata.get("dates")
    dates: dict[str, Any] = stored if isinstance(stored, dict) else record_dates(record)
    return parse_date(dates.get("updated_at")) or parse_date(dates.get("published_at"))


def is_content_old(
    record: dict[str, Any], max_content_age: str | None, now: datetime | None = None
) -> bool | None:
    """True when the page's own date is older than ``max_content_age``; None when unknown."""
    if not max_content_age:
        return None
    dated = record_content_date(record)
    if dated is None:
        return None
    return (now or utc_now()) - dated > parse_duration(max_content_age)


def age_report(
    sources: list[dict[str, Any]],
    records: list[dict[str, Any]],
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Report each source's freshness from locked records, without network access.

    ``sources`` items carry ``name``, ``type``, ``stale_after`` (resolved),
    ``stale_after_rule`` and optionally ``max_content_age``. Status is ``fresh``,
    ``aged`` (a record was observed too long ago, or its page date is older than
    ``max_content_age``), ``unknown`` (no observation time) or ``no_policy``.
    """
    moment = now or utc_now()
    by_source: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        metadata = _metadata(record)
        by_source.setdefault(str(metadata.get("docpull_project_source") or ""), []).append(record)
    report = []
    for source in sources:
        rows = by_source.get(source["name"], [])
        observed = [d for d in (record_observed_at(r) for r in rows) if d is not None]
        oldest = min(observed) if observed else None
        stale_after = source.get("stale_after")
        max_content_age = source.get("max_content_age")
        aged_urls = sorted(
            str(r.get("url")) for r in rows if stale_after and is_aged(r, stale_after, moment) is True
        )
        old_content_urls = sorted(
            str(r.get("url")) for r in rows if is_content_old(r, max_content_age, moment) is True
        )
        undated = sum(1 for r in rows if max_content_age and record_content_date(r) is None)
        if not stale_after and not max_content_age:
            status = "no_policy"
        elif aged_urls or old_content_urls:
            status = "aged"
        elif stale_after and oldest is None:
            status = "unknown"
        else:
            status = "fresh"
        item: dict[str, Any] = {
            "source_name": source["name"],
            "type": source.get("type"),
            "status": status,
            "stale_after": stale_after,
            "stale_after_rule": source.get("stale_after_rule"),
            "document_count": len(rows),
            "oldest_observed_at": oldest.isoformat() if oldest else None,
            "age_days": round((moment - oldest).total_seconds() / 86400, 2) if oldest else None,
            "aged_urls": aged_urls,
        }
        if max_content_age:
            item["max_content_age"] = max_content_age
            item["old_content_urls"] = old_content_urls
            item["undated_count"] = undated
        report.append(item)
    return report


__all__ = [
    "DEFAULT_STALE_AFTER",
    "FreshnessError",
    "age_report",
    "annotate_record_dates",
    "is_aged",
    "is_content_old",
    "record_content_date",
    "parse_date",
    "parse_duration",
    "record_dates",
    "stale_after_for",
    "validate_duration",
]
