"""Cheap upstream checks behind ``docpull outdated``.

Two kinds of checks live here:

* Crawl sources in ``--sitemap`` mode: read the site's sitemap through the
  fetcher's own HTTP client, URL validator and robots checker, compare each
  locked page's ``<lastmod>`` with the time it was fetched, and for pages
  without a usable date send a conditional request with the validators the
  project fetch cache holds. Anything still undecided is refetched through the
  normal fetch pipeline (``Fetcher.fetch_one``) so its content hash can be
  compared.
* Typed sources (package, repo, openapi): ask the registry, the Git ref
  advertisement or the spec URL for the live version and compare it with what
  the locked run recorded.

Nothing here writes to the project: callers run it against a scratch output
directory and keep docpull.yaml, runs, and the lock untouched.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import re
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from urllib.parse import urldefrag

from ._jsonutil import dict_value as _dict_value
from ._jsonutil import read_json

logger = logging.getLogger(__name__)

_SHA_RE = re.compile(r"[0-9a-fA-F]{40}")
GONE_STATUS_CODES = frozenset({404, 410})


# --------------------------------------------------------------------------- helpers


def url_key(url: str) -> str:
    """Match sitemap ``<loc>`` values against locked URLs despite a trailing slash or fragment."""
    return urldefrag(url.strip())[0].rstrip("/")


def parse_time(value: Any) -> datetime | None:
    """Parse an ISO timestamp (sitemap date or record ``fetched_at``) as an aware UTC datetime."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def record_fetched_at(record: dict[str, Any]) -> datetime | None:
    """When a locked record was fetched: ``fetched_at``, else the metadata's fetch or crawl time."""
    metadata = _dict_value(record.get("metadata"))
    for value in (
        record.get("fetched_at"),
        metadata.get("fetched_at"),
        metadata.get("crawled_at"),
        record.get("crawled_at"),
    ):
        parsed = parse_time(value)
        if parsed is not None:
            return parsed
    return None


def read_cache_validators(cache_dir: Path) -> dict[str, dict[str, str]]:
    """Read ETag / Last-Modified per URL from a project fetch cache manifest, read-only."""
    manifest = cache_dir / "manifest.json"
    try:
        data = read_json(manifest, error=ValueError, required=False)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    validators: dict[str, dict[str, str]] = {}
    for url, entry in data.items():
        if not isinstance(url, str) or not isinstance(entry, dict):
            continue
        picked = {
            key: value
            for key in ("etag", "last_modified")
            if isinstance(value := entry.get(key), str) and value.strip()
        }
        if picked:
            validators[url] = picked
    return validators


# --------------------------------------------------------------------------- sitemap mode


@dataclass
class LockedPage:
    url: str
    content_hash: str
    fetched_at: datetime | None


@dataclass
class SitemapListing:
    urls: set[str] = field(default_factory=set)
    lastmods: dict[str, str] = field(default_factory=dict)
    complete: bool = False
    found: bool = False


@dataclass
class SitemapCheck:
    """What a sitemap pass decided before the refetched pages are hashed."""

    sitemap_found: bool = False
    sitemap_complete: bool = False
    current: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    refetched: list[str] = field(default_factory=list)
    unchecked: list[str] = field(default_factory=list)
    unlisted: set[str] = field(default_factory=set)
    errors: list[dict[str, Any]] = field(default_factory=list)
    method_counts: dict[str, int] = field(
        default_factory=lambda: {"lastmod": 0, "conditional": 0, "refetched": 0}
    )


async def read_sitemap_listing(fetcher: Any, start_url: str, wanted: set[str]) -> SitemapListing:
    """List sitemap URLs and ``<lastmod>`` dates with the fetcher's guarded HTTP stack.

    Stops as soon as every wanted URL was seen, so a large sitemap index is only
    read as far as the locked pages need.
    """
    from .discovery.sitemap import SitemapDiscoverer

    client = getattr(fetcher, "_http_client", None)
    validator = getattr(fetcher, "_url_validator", None)
    if client is None or validator is None:
        return SitemapListing()
    discoverer = SitemapDiscoverer(
        http_client=client,
        url_validator=validator,
        robots_checker=getattr(fetcher, "_robots_checker", None),
    )
    remaining = {url_key(url) for url in wanted}
    listed: set[str] = set()
    stopped_early = False
    stream = cast("AsyncGenerator[str, None]", discoverer.discover(start_url))
    async with contextlib.aclosing(stream):
        async for url in stream:
            listed.add(url)
            remaining.discard(url_key(url))
            if not remaining:
                stopped_early = True
                break
    return SitemapListing(
        urls=listed,
        lastmods=dict(discoverer.lastmods),
        complete=stopped_early or discoverer.complete,
        found=bool(listed),
    )


async def conditional_request(fetcher: Any, url: str, validators: dict[str, str] | None) -> str:
    """Send ``If-None-Match`` / ``If-Modified-Since`` through the fetcher's HTTP client.

    Returns ``not_modified`` (304), ``gone`` (404/410), ``modified`` (any other
    answer, which the caller confirms through the fetch pipeline), ``skipped``
    (no validators or no guarded client) or ``blocked`` (robots or URL policy).
    The body of a non-304 answer is never used as page content.
    """
    from .pipeline.steps.fetch import FetchStep

    if not validators:
        return "skipped"
    etag = FetchStep._sanitize_validator(validators.get("etag"))
    last_modified = FetchStep._sanitize_validator(validators.get("last_modified"))
    headers: dict[str, str] = {}
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified
    client = getattr(fetcher, "_http_client", None)
    validator = getattr(fetcher, "_url_validator", None)
    robots = getattr(fetcher, "_robots_checker", None)
    if not headers or client is None or validator is None or robots is None:
        return "skipped"
    if not validator.is_valid(url) or not robots.is_allowed(url):
        return "blocked"
    import aiohttp

    try:
        response = await client.get(url, headers=headers)
    except (aiohttp.ClientError, OSError, ValueError, RuntimeError) as err:
        # Inconclusive probe: "modified" sends the URL through the full fetch pipeline.
        logger.debug("Conditional request for %s failed: %s", url, err)
        return "modified"
    status = int(getattr(response, "status_code", 0) or 0)
    if status == 304:
        return "not_modified"
    if status in GONE_STATUS_CODES:
        return "gone"
    return "modified"


async def sitemap_check(
    fetcher: Any,
    *,
    start_url: str,
    locked: dict[str, LockedPage],
    validators: dict[str, dict[str, str]],
    max_checks: int | None,
    max_probes: int,
) -> SitemapCheck:
    """Decide what it can from the sitemap and validators; refetch the rest via ``fetch_one``.

    Refetched pages land in the fetcher's (scratch) output; the caller hashes
    them with :func:`finish_sitemap_check` once the fetcher has closed.
    """
    check = SitemapCheck()
    listing = await read_sitemap_listing(fetcher, start_url, set(locked))
    check.sitemap_found = listing.found
    check.sitemap_complete = listing.complete
    lastmods = {url_key(url): value for url, value in listing.lastmods.items()}
    listed = {url_key(url) for url in listing.urls}
    ordered = sorted(locked)
    considered = ordered if max_checks is None else ordered[: max(0, max_checks)]
    check.unchecked.extend(ordered[len(considered) :])
    if listing.found and listing.complete:
        check.unlisted = {url for url in ordered if url_key(url) not in listed}
    probes = 0
    for url in considered:
        page = locked[url]
        lastmod = parse_time(lastmods.get(url_key(url)))
        if lastmod is not None and page.fetched_at is not None:
            check.method_counts["lastmod"] += 1
            (check.changed if lastmod > page.fetched_at else check.current).append(url)
            continue
        if probes >= max_probes:
            check.unchecked.append(url)
            continue
        probes += 1
        outcome = await conditional_request(fetcher, url, validators.get(url))
        if outcome == "not_modified":
            check.method_counts["conditional"] += 1
            check.current.append(url)
            continue
        if outcome == "gone":
            check.method_counts["conditional"] += 1
            check.removed.append(url)
            continue
        if outcome == "blocked":
            check.errors.append({"url": url, "error": "blocked by robots or URL policy"})
            continue
        ctx = await fetcher.fetch_one(url, save=True)
        status = getattr(ctx, "status_code", None)
        if status in GONE_STATUS_CODES:
            check.method_counts["refetched"] += 1
            check.removed.append(url)
        elif getattr(ctx, "error", None):
            check.errors.append({"url": url, "error": str(ctx.error)})
        elif getattr(ctx, "should_skip", False):
            reason = getattr(ctx, "skip_code", None) or getattr(ctx, "skip_reason", None) or "skipped"
            check.errors.append({"url": url, "error": f"skipped: {getattr(reason, 'value', reason)}"})
        else:
            check.method_counts["refetched"] += 1
            check.refetched.append(url)
    return check


def finish_sitemap_check(
    check: SitemapCheck, locked: dict[str, LockedPage], live_hashes: dict[str, str]
) -> dict[str, Any]:
    """Fold refetched hashes into the result fields ``outdated`` reports per source."""
    current = list(check.current)
    changed = list(check.changed)
    errors = list(check.errors)
    for url in check.refetched:
        live = live_hashes.get(url) or live_hashes.get(url_key(url))
        if live is None:
            errors.append({"url": url, "error": "refetch produced no record"})
        elif live == locked[url].content_hash:
            current.append(url)
        else:
            changed.append(url)
    removed = sorted(set(check.removed))
    decided = set(current) | set(changed) | set(removed)
    possibly_removed = sorted(url for url in check.unlisted if url not in decided)
    checked = sorted(decided)
    if changed or removed:
        status = "outdated"
    elif not checked:
        status = "error" if errors else "unknown"
    elif check.unchecked or errors:
        status = "unknown"
    else:
        status = "current"
    return {
        "status": status,
        "checked_urls": checked,
        "changed_urls": sorted(set(changed)),
        "added_urls": [],
        "removed_urls": removed,
        "possibly_removed_urls": possibly_removed,
        "unchecked_urls": len(check.unchecked),
        "method_counts": dict(check.method_counts),
        "sitemap_found": check.sitemap_found,
        "sitemap_complete": check.sitemap_complete,
        "url_errors": errors,
    }


# --------------------------------------------------------------------------- typed sources

TYPED_PROBE_TYPES = frozenset({"package", "repo", "openapi"})


def _first(records: list[dict[str, Any]], *source_types: str) -> dict[str, Any] | None:
    for record in records:
        if str(record.get("source_type") or "") in source_types:
            return _dict_value(record.get("metadata"))
    return None


def typed_record_state(source_type: str, records: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The version facts a typed source's records carry (locked or freshly built)."""
    if source_type == "package":
        # Project dedupe can keep only one of a package's items (they share a
        # registry URL), so read the version from whichever item survived.
        found = _first(records, "package_metadata")
        version_meta = _first(records, "package_version") or {}
        other = _first(records, "package_document", "package_releases") or {}
        if found is None and not version_meta and not other:
            return None
        meta = found or {}
        version = (
            meta.get("resolved_version")
            or meta.get("latest_version")
            or version_meta.get("version")
            or other.get("latest_version")
        )
        if not version:
            return None
        state: dict[str, Any] = {
            "ecosystem": meta.get("ecosystem") or version_meta.get("ecosystem") or other.get("ecosystem"),
            "name": meta.get("name") or version_meta.get("package") or other.get("package"),
            "version": version,
            "version_constraint": meta.get("version_constraint"),
            "license": meta.get("license"),
        }
        if isinstance(version_meta.get("dependencies"), dict):
            state["dependencies"] = version_meta["dependencies"]
        for key in ("deprecated", "requires_python"):
            if meta.get(key) is not None:
                state[key] = meta.get(key)
        return state
    if source_type == "repo":
        repo_meta = _first(records, "github_repository")
        if repo_meta is None:
            return None
        return {
            "ref": repo_meta.get("resolved_ref"),
            "requested_ref": repo_meta.get("requested_ref"),
            "commit": repo_meta.get("resolved_sha"),
            "version_constraint": repo_meta.get("version_constraint"),
        }
    if source_type == "openapi":
        for record in records:
            if str(record.get("source_type") or "").startswith("openapi_"):
                digest = _dict_value(record.get("metadata")).get("source_document_hash")
                if digest:
                    return {"spec_hash": str(digest)}
        return None
    return None


def typed_state_fields(
    source_type: str, locked: dict[str, Any] | None, live: dict[str, Any] | None
) -> dict[str, Any]:
    """``locked_*`` / ``live_*`` payload fields for a typed source."""
    keys = {"package": ("version",), "repo": ("ref", "commit"), "openapi": ("spec_hash",)}.get(
        source_type, ()
    )
    fields: dict[str, Any] = {}
    for key in keys:
        fields[f"locked_{key}"] = (locked or {}).get(key)
        fields[f"live_{key}"] = (live or {}).get(key)
    return fields


def _live_package_state(spec: str) -> dict[str, Any]:
    from .context_packs import package as package_pack

    ecosystem, name, constraint = package_pack._parse_package_source(spec)
    # The pack's own item builders do the registry request and version
    # selection, so outdated resolves ranges exactly the way sync does.
    if ecosystem == "npm":
        _items, metadata = package_pack._npm_items(name, max_items=1, constraint=constraint)
    else:
        _items, metadata = package_pack._pypi_items(name, max_items=1, constraint=constraint)
    return {
        "ecosystem": ecosystem,
        "name": metadata.get("name") or name,
        "version": metadata.get("resolved_version") or metadata.get("latest_version"),
        "version_constraint": constraint,
        "license": metadata.get("license"),
    }


def _live_repo_state(spec: str) -> dict[str, Any]:
    from .context_packs import repo as repo_pack
    from .context_packs.common import ContextPackError
    from .versions import VersionConstraintError, best_match

    owner, repo, ref = repo_pack._parse_github_source(spec)
    if ref and _SHA_RE.fullmatch(ref):
        return {"ref": ref, "commit": ref, "accepted_commits": [ref], "pinned": True}
    refs_payload = repo_pack._read_git_upload_pack_refs(
        f"https://github.com/{owner}/{repo}.git/info/refs?service=git-upload-pack"
    )
    refs: dict[str, str] = refs_payload["refs"]
    if ref and (ref[0] in "^~<>=" or "||" in ref):
        # Same tag set and matcher as ``repo._resolve_tag_constraint``, from one ref read.
        tags = sorted(
            {
                name.removeprefix("refs/tags/").removesuffix("^{}")
                for name in refs
                if name.startswith("refs/tags/")
            }
        )
        try:
            chosen = best_match(ref, tags)
        except VersionConstraintError as err:
            raise ContextPackError(f"Invalid tag range for {owner}/{repo}: {err}") from err
        if chosen is None:
            raise ContextPackError(f"No tag of {owner}/{repo} matches {ref!r}")
        names = [f"refs/tags/{chosen}"]
        live_ref = chosen
    elif ref:
        names = [ref, f"refs/heads/{ref}", f"refs/tags/{ref}"]
        live_ref = ref
    else:
        live_ref = refs_payload.get("default_branch") or "main"
        names = ["HEAD", f"refs/heads/{live_ref}"]
    accepted: list[str] = []
    for name in names:
        for candidate in (refs.get(name + "^{}"), refs.get(name)):
            if candidate and candidate not in accepted:
                accepted.append(candidate)
    if not accepted:
        raise ContextPackError(f"Could not resolve GitHub ref {owner}/{repo}@{live_ref} through Git HTTP.")
    # Annotated tags advertise a tag object and a peeled commit; the commit comes first.
    return {"ref": live_ref, "commit": accepted[0], "accepted_commits": accepted}


def _live_openapi_state(spec: str) -> dict[str, Any]:
    from .context_packs import openapi as openapi_pack

    text, _source_url, _kind = openapi_pack._read_source(spec)
    return {"spec_hash": hashlib.sha256(text.encode("utf-8")).hexdigest()}


def probe_typed_source(source_type: str, spec: str, locked_records: list[dict[str, Any]]) -> dict[str, Any]:
    """Compare a typed source's live version with its locked records.

    Returns ``status`` (current/outdated/new/error/unchecked), ``method`` and
    ``locked_*`` / ``live_*`` fields (version, ref and commit, or spec hash).
    """
    if source_type not in TYPED_PROBE_TYPES:
        return {
            "status": "unchecked",
            "reason": f"{source_type} sources have no cheap upstream check; use --full",
        }
    method = {"package": "registry", "repo": "git_refs", "openapi": "spec_hash"}[source_type]
    locked = typed_record_state(source_type, locked_records)
    try:
        if source_type == "package":
            live = _live_package_state(spec)
        elif source_type == "repo":
            live = _live_repo_state(spec)
        else:
            live = _live_openapi_state(spec)
    except Exception as err:  # noqa: BLE001 - registry, git and spec reads fail many ways; each becomes this source's error status
        return {
            "status": "error",
            "method": method,
            "error": str(err),
            **typed_state_fields(source_type, locked, None),
        }
    fields = typed_state_fields(source_type, locked, live)
    if not locked_records:
        return {"status": "new", "method": method, **fields}
    if locked is None:
        return {
            "status": "unknown",
            "method": method,
            "reason": "locked records carry no version facts",
            **fields,
        }
    if source_type == "package":
        outdated = str(locked.get("version") or "") != str(live.get("version") or "")
    elif source_type == "repo":
        if live.get("pinned"):
            outdated = str(locked.get("commit") or "") != str(live.get("commit") or "")
        else:
            outdated = str(locked.get("commit") or "") not in set(live.get("accepted_commits") or [])
            if locked.get("version_constraint") and locked.get("ref") != live.get("ref"):
                outdated = True
    else:
        outdated = locked.get("spec_hash") != live.get("spec_hash")
    return {"status": "outdated" if outdated else "current", "method": method, **fields}


__all__ = [
    "LockedPage",
    "SitemapCheck",
    "SitemapListing",
    "conditional_request",
    "finish_sitemap_check",
    "parse_time",
    "probe_typed_source",
    "read_cache_validators",
    "read_sitemap_listing",
    "record_fetched_at",
    "sitemap_check",
    "typed_record_state",
    "typed_state_fields",
    "url_key",
]
