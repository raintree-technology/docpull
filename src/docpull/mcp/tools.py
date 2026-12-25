"""Tool implementations for the docpull MCP server.

Each function returns a ``ToolResult`` with a human-readable ``text`` and
an optional structured ``data`` dict. The server wraps both into an MCP
``CallToolResult`` (with ``structuredContent`` validated against the
tool's ``outputSchema``).

Tools share state via module-level caches (source config, cache dir); the
server wires them up at startup.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import time
import uuid
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import regex
import yaml

from .._fileutil import atomic_write_text, file_lock
from .._jsonutil import read_json
from ..accounting import default_route_steps
from ..models.config import ContentFilterConfig, CrawlConfig, DocpullConfig, OutputConfig, ProfileName
from ..models.schema import MCP_META_SCHEMA_VERSION
from ..security.url_validator import UrlValidator
from ..time_utils import utc_now_iso
from .sources import (
    _URL_SCHEME_RE,
    BUILTIN_SOURCES,
    all_sources,
    default_config_dir,
    default_docs_dir,
    is_safe_library_name,
    resolve_source,
    sources_config_path,
)

logger = logging.getLogger(__name__)

CACHE_TTL_SECONDS = 7 * 24 * 60 * 60  # 7 days
MAX_GREP_PATTERN_LEN = 1000
GREP_TIMEOUT_SECONDS = 10.0
GREP_LINE_TIMEOUT_SECONDS = 0.05
MAX_READ_DOC_BYTES = 1_000_000

# Opt-in token-efficient responses: when enabled, grep_docs returns a short
# text summary (full hits in structuredContent) and fetch_url/read_doc drop
# their decorative headers. Document content always stays in text because
# many hosts render only the text content. Default OFF.
COMPACT_TEXT_ENV_VAR = "DOCPULL_MCP_COMPACT_TEXT"

# Provider key names surfaced by explain_routes. Names and set/unset status
# only — values must never appear in any tool output.
PROVIDER_KEY_ENV_VARS: tuple[str, ...] = ("PARALLEL_API_KEY", "TAVILY_API_KEY", "EXA_API_KEY")

_ROUTE_UNLOCK_HINTS: dict[str, str] = {
    "cache": "Always on: reuses fresh local artifacts at $0.",
    "direct_http": "Always on: fetches public HTTPS pages directly at $0.",
    "sitemap_link_discovery": "Always on: walks sitemap and static links at $0.",
    "embedded_data_extraction": "Always on: reads framework/static page data at $0.",
    "archive_fallback": "Always on: replays Wayback CDX and Common Crawl snapshots at $0.",
    "local_render": "Opt in via render_url runtime=local (requires agent-browser); treated as local/$0.",
    "byok_provider": (
        "Set PARALLEL_API_KEY, TAVILY_API_KEY, or EXA_API_KEY and opt in explicitly; blocked when budget=0."
    ),
    "hosted_cloud": (
        "Call render_url with runtime=vercel or e2b and a budget above 0; blocked when budget=0."
    ),
}

_FETCH_URL_VALIDATOR = UrlValidator(allowed_schemes={"https"})


def _compact_text_enabled() -> bool:
    value = os.environ.get(COMPACT_TEXT_ENV_VAR, "")
    return value.strip().lower() in {"1", "true", "yes", "on"}


def __getattr__(name: str) -> Any:
    """Preserve the historical patchable Fetcher attribute without eager imports."""
    if name == "Fetcher":
        from ..core.fetcher import Fetcher

        return Fetcher
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _fetcher_class() -> Any:
    override = globals().get("Fetcher")
    if override is not None:
        return override
    from ..core.fetcher import Fetcher

    return Fetcher


@dataclass
class ToolResult:
    """Tool return value.

    ``text`` is the human-readable rendering — always present, always shown.
    ``data`` is the optional machine-parseable payload for clients that
    consume ``structuredContent``. ``is_error`` flips the MCP ``isError``
    flag and suppresses ``data`` (errors don't need to validate against
    ``outputSchema``).
    """

    text: str
    is_error: bool = False
    data: dict[str, Any] | None = None


def _meta_path(docs_dir: Path, source: str) -> Path:
    return docs_dir / f".{source}.meta.json"


def _source_dir(docs_dir: Path, source: str) -> Path:
    return docs_dir / source


def _cache_fresh(
    meta_path: Path,
    *,
    expected_url: str | None = None,
    expected_profile: str | None = None,
    expected_max_pages: int | None = None,
) -> bool:
    try:
        data = read_json(meta_path, error=ValueError, required=False)
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    fetched_at = data.get("fetched_at_epoch")
    if not isinstance(fetched_at, (int, float)):
        return False
    if data.get("partial") is True:
        return False
    if data.get("schema_version") != MCP_META_SCHEMA_VERSION:
        return False
    if expected_url is not None and data.get("url") != expected_url:
        return False
    if expected_profile is not None and data.get("profile") != expected_profile:
        return False
    if data.get("max_pages") != expected_max_pages:
        return False
    return (time.time() - fetched_at) < CACHE_TTL_SECONDS


def _write_meta(
    meta_path: Path,
    source: str,
    url: str,
    pages: int,
    *,
    profile: str,
    max_pages: int | None,
    partial: bool = False,
) -> None:
    """Atomic meta write via a unique per-writer temp file + ``os.replace``,
    so concurrent writers never share a temp name and a crash mid-write
    never leaves a half-parsed JSON behind."""
    payload: dict[str, Any] = {
        "source": source,
        "url": url,
        "schema_version": MCP_META_SCHEMA_VERSION,
        "profile": profile,
        "max_pages": max_pages,
        "fetched_at_epoch": time.time(),
        "fetched_at": utc_now_iso(),
        "page_count": pages,
    }
    if partial:
        payload["partial"] = True
    atomic_write_text(meta_path, json.dumps(payload, indent=2))


def _write_partial_meta(
    meta_path: Path,
    source: str,
    url: str,
    pages: int,
    *,
    profile: str,
    max_pages: int | None,
) -> None:
    """Mark a fetch as partial. ``_cache_fresh`` treats partial as stale."""
    _write_meta(meta_path, source, url, pages, profile=profile, max_pages=max_pages, partial=True)


# Single-flight for ensure_docs: one asyncio lock per source in this process,
# plus an advisory file lock so separate processes also crawl a source once.
_SOURCE_LOCKS: dict[str, asyncio.Lock] = {}


def _source_lock(source: str) -> asyncio.Lock:
    lock = _SOURCE_LOCKS.get(source)
    if lock is None:
        lock = asyncio.Lock()
        _SOURCE_LOCKS[source] = lock
    return lock


def _lock_path(docs_dir: Path, source: str) -> Path:
    return docs_dir / f".{source}.lock"


def _swap_in_staging(staging: Path, target_dir: Path) -> None:
    """Replace ``target_dir`` with ``staging`` so pages removed upstream
    don't survive a refresh. The old tree is renamed aside first, so the
    window with no ``target_dir`` is two renames long. ``_undo_killed_swap``
    repairs a process killed inside it."""
    old: Path | None = None
    if target_dir.exists():
        old = target_dir.with_name(f".{target_dir.name}.old-{uuid.uuid4().hex}")
        os.replace(target_dir, old)
    try:
        os.replace(staging, target_dir)
    except BaseException:
        if old is not None:
            os.replace(old, target_dir)
        raise
    if old is not None:
        shutil.rmtree(old, ignore_errors=True)


def _undo_killed_swap(target_dir: Path) -> None:
    """Put back docs that a killed swap left renamed aside, and delete what
    killed crawls left behind. Call with the source's file lock held."""
    leftover = re.compile(rf"\.{re.escape(target_dir.name)}\.(old|staging)-[0-9a-f]{{32}}")
    for path in list(target_dir.parent.iterdir()):
        match = leftover.fullmatch(path.name)
        if match and match[1] == "old" and not target_dir.exists():
            os.replace(path, target_dir)
        elif match:
            shutil.rmtree(path, ignore_errors=True)


# Profiles the MCP server exposes. CUSTOM is intentionally excluded — it is
# the marker for "ad-hoc config", not something an agent should opt into.
_AGENT_PROFILES: tuple[ProfileName, ...] = (
    ProfileName.RAG,
    ProfileName.MIRROR,
    ProfileName.QUICK,
    ProfileName.LLM,
)


def _resolve_profile(profile: str | None) -> ProfileName:
    if profile is None:
        return ProfileName.RAG
    name = profile.strip().lower()
    try:
        resolved = ProfileName(name)
    except ValueError:
        valid = ", ".join(p.value for p in _AGENT_PROFILES)
        raise ValueError(f"Unknown profile '{profile}'. Valid: {valid}") from None
    if resolved not in _AGENT_PROFILES:
        valid = ", ".join(p.value for p in _AGENT_PROFILES)
        raise ValueError(f"Profile '{profile}' is not exposed to agents. Valid: {valid}")
    return resolved


async def ensure_docs(
    source: str,
    *,
    force: bool = False,
    profile: str | None = None,
    docs_dir: Path | None = None,
    on_progress: Callable[[int, int | None], Awaitable[None]] | None = None,
) -> ToolResult:
    """Fetch Markdown for a configured alias; use cached content if fresh.

    Args:
        source: alias name from sources.yaml.
        force: re-fetch even if a fresh cached copy exists.
        profile: docpull profile name (rag/mirror/quick/llm). Defaults
            to rag — the right answer for most agent loops, but mirror
            or llm may be preferable for specific use cases.
        on_progress: optional async callback ``(pages_done, max_pages)``
            invoked once per FETCH_COMPLETED event. Used by the MCP
            server to forward progress notifications to clients.
    """
    docs_dir = docs_dir or default_docs_dir()
    resolved = resolve_source(source)
    if resolved is None:
        if _URL_SCHEME_RE.match(source):
            return ToolResult(
                f"Direct URLs are disabled. Add an alias in {sources_config_path()} "
                "and call ensure_docs with that name.",
                is_error=True,
            )
        if not is_safe_library_name(source):
            return ToolResult(
                f"Invalid source name '{source}'. Use names from list_sources.",
                is_error=True,
            )
        available = ", ".join(sorted(all_sources().keys()))
        return ToolResult(
            f"Unknown source '{source}'. Available: {available}",
            is_error=True,
        )
    try:
        profile_enum = _resolve_profile(profile)
    except ValueError as err:
        return ToolResult(str(err), is_error=True)

    target_dir = _source_dir(docs_dir, source)
    meta_path = _meta_path(docs_dir, source)
    profile_name = profile_enum.value

    def cached_result() -> ToolResult | None:
        files = list(target_dir.rglob("*.md")) if target_dir.exists() else []
        if files and _cache_fresh(
            meta_path,
            expected_url=resolved.url,
            expected_profile=profile_name,
            expected_max_pages=resolved.max_pages,
        ):
            return ToolResult(
                f"Cached: {source} ({len(files)} files at {target_dir}). Call with force=true to refresh.",
                data={
                    "source": source,
                    "cached": True,
                    "file_count": len(files),
                    "target_dir": str(target_dir),
                },
            )
        return None

    if not force:
        hit = cached_result()
        if hit is not None:
            return hit

    # Record the pre-lock meta mtime: if another caller refreshes while we
    # wait, a forced call can reuse that fresh result instead of re-crawling.
    def meta_mtime() -> float | None:
        try:
            return meta_path.stat().st_mtime_ns
        except OSError:
            return None

    mtime_before = meta_mtime()
    async with _source_lock(source):
        docs_dir.mkdir(parents=True, exist_ok=True)
        flock = file_lock(_lock_path(docs_dir, source))
        acquire = asyncio.ensure_future(asyncio.to_thread(flock.__enter__))
        try:
            await asyncio.shield(acquire)
        except BaseException:
            # Cancelled while waiting: release once the thread gets the lock.
            def _release(fut: asyncio.Future[None]) -> None:
                if not fut.cancelled() and fut.exception() is None:
                    flock.__exit__(None, None, None)

            acquire.add_done_callback(_release)
            raise
        try:
            _undo_killed_swap(target_dir)
            if not force or meta_mtime() != mtime_before:
                hit = cached_result()
                if hit is not None:
                    return hit
            return await _crawl_source(
                source,
                resolved_url=resolved.url,
                max_pages=resolved.max_pages,
                profile_enum=profile_enum,
                docs_dir=docs_dir,
                target_dir=target_dir,
                meta_path=meta_path,
                on_progress=on_progress,
            )
        finally:
            flock.__exit__(None, None, None)


async def _crawl_source(
    source: str,
    *,
    resolved_url: str,
    max_pages: int | None,
    profile_enum: ProfileName,
    docs_dir: Path,
    target_dir: Path,
    meta_path: Path,
    on_progress: Callable[[int, int | None], Awaitable[None]] | None,
) -> ToolResult:
    """Crawl into a private staging dir, then swap it over ``target_dir``.

    Staging means a refresh drops pages deleted upstream and readers never
    see a half-written tree. Any interruption (exception, cancellation,
    KeyboardInterrupt) keeps the previous tree and writes a partial meta so
    the cache is treated as stale. So does a refresh that lost pages to an
    outage: more than a tenth failed or were refused, and fewer remain.
    """
    profile_name = profile_enum.value
    staging = docs_dir / f".{source}.staging-{uuid.uuid4().hex}"
    config = DocpullConfig(
        url=resolved_url,
        profile=profile_enum,
        crawl=CrawlConfig(max_pages=max_pages) if max_pages else CrawlConfig(),
        output=OutputConfig(directory=staging),
    )
    fetched = 0
    refused = 0
    completed = False
    try:
        async with _fetcher_class()(config) as fetcher:
            async for event in fetcher.run():
                if event.type.value == "fetch_completed":
                    fetched += 1
                    if on_progress is not None:
                        await on_progress(fetched, max_pages)
                elif event.type.value == "fetch_skipped":
                    status_code = getattr(event, "status_code", None) or 0
                    # 404 and 410 mean the page is gone, not that the site is in trouble.
                    refused += 400 <= status_code < 500 and status_code not in (404, 410)
            stats = fetcher.stats
        staging.mkdir(parents=True, exist_ok=True)
        before, after = (sum(1 for _ in tree.rglob("*.md")) for tree in (target_dir, staging))
        failed = stats.pages_failed + refused
        if after < before and (not after or failed * 10 > after + failed):
            return ToolResult(
                f"Kept the previous {before} files of {source} at {target_dir}: the refresh got only "
                f"{after} ({stats.pages_skipped} skipped, {stats.pages_failed} failed). Try again later.",
                data={
                    "source": source,
                    "cached": True,
                    "pages_fetched": stats.pages_fetched,
                    "pages_skipped": stats.pages_skipped,
                    "pages_failed": stats.pages_failed,
                    "target_dir": str(target_dir),
                },
            )
        _swap_in_staging(staging, target_dir)
        page_count = sum(1 for _ in target_dir.rglob("*.md"))
        _write_meta(
            meta_path,
            source,
            resolved_url,
            page_count,
            profile=profile_name,
            max_pages=max_pages,
        )
        completed = True
    finally:
        if not completed:
            shutil.rmtree(staging, ignore_errors=True)
            # Mark the cache stale so future ensure_docs calls re-fetch
            # instead of trusting an interrupted crawl. page_count reflects
            # the (previous) tree still on disk.
            on_disk = sum(1 for _ in target_dir.rglob("*.md")) if target_dir.exists() else 0
            try:
                _write_partial_meta(
                    meta_path,
                    source,
                    resolved_url,
                    on_disk,
                    profile=profile_name,
                    max_pages=max_pages,
                )
            except OSError:
                logger.exception("Could not write partial meta for %s", source)

    return ToolResult(
        f"Fetched {source}: {stats.pages_fetched} pages saved to {target_dir} "
        f"({stats.pages_skipped} skipped, {stats.pages_failed} failed).",
        data={
            "source": source,
            "cached": False,
            "pages_fetched": stats.pages_fetched,
            "pages_skipped": stats.pages_skipped,
            "pages_failed": stats.pages_failed,
            "target_dir": str(target_dir),
        },
    )


async def fetch_url(
    url: str,
    *,
    max_tokens: int | None = None,
    remote_documents: Literal["off", "pdf"] = "off",
    remote_document_backend: Literal["auto", "pypdf", "pdfplumber", "markitdown", "unstructured"] = "auto",
    remote_document_timeout_seconds: int = 60,
    remote_document_memory_mib: int = 1024,
) -> ToolResult:
    """Fetch a single arbitrary URL and return its Markdown.

    This is the agent-friendly tool: no discovery, no crawling, just one page.
    Validates URL upfront against the same SSRF rules the crawler uses
    (HTTPS only, no private IPs, no localhost, no link-local) so a confused
    agent can't aim it at cloud-metadata or internal services.
    """
    validation = _FETCH_URL_VALIDATOR.validate(url)
    if not validation.is_valid:
        return ToolResult(f"URL rejected: {validation.rejection_reason}", is_error=True)

    output_cfg = OutputConfig(max_tokens_per_file=max_tokens) if max_tokens else OutputConfig()
    config = DocpullConfig(
        url=url,
        profile=ProfileName.CUSTOM,
        output=output_cfg,
        content_filter=ContentFilterConfig(
            remote_documents=remote_documents,
            remote_document_backend=remote_document_backend,
            remote_document_timeout_seconds=remote_document_timeout_seconds,
            remote_document_memory_mib=remote_document_memory_mib,
        ),
    )
    async with _fetcher_class()(config) as fetcher:
        ctx = await fetcher.fetch_one(url, save=False)

    if ctx.error:
        return ToolResult(f"Failed: {ctx.error}", is_error=True)
    if ctx.should_skip:
        return ToolResult(f"Skipped: {ctx.skip_reason}", is_error=True)
    body = ctx.markdown or ""
    if ctx.chunks:
        parts = [
            f"## Chunk {getattr(c, 'index', 0)} "
            f"(tokens={getattr(c, 'token_count', '?')})\n\n{getattr(c, 'text', '')}"
            for c in ctx.chunks
        ]
        body = "\n\n".join(parts)
    chunks_meta = f" _chunks: {len(ctx.chunks)}_" if ctx.chunks else ""
    header = f"# {ctx.title or url}\n_source: {url}_ _type: {ctx.source_type or 'generic'}_{chunks_meta}\n\n"
    full = header + body
    if _compact_text_enabled():
        # Text-only hosts never see structuredContent, so the content itself
        # must stay in text even in compact mode.
        return ToolResult(
            full,
            data={
                "url": url,
                "title": ctx.title or url,
                "source_type": ctx.source_type or "generic",
                "chunk_count": len(ctx.chunks) if ctx.chunks else 0,
                "markdown": full,
            },
        )
    return ToolResult(full)


def explain_routes(url: str | None = None) -> ToolResult:
    """Explain the cost-ordered route ladder without touching the network.

    Returns the standard escalation ladder from ``default_route_steps()``
    (route, status, cost_class), budget semantics (``budget=0`` blocks every
    paid-capable route before any spend), which provider API keys are set
    (names and boolean status only — never values), and a one-line unlock
    hint per route. With ``url``, also lists the local discovery sources
    that would be attempted for that URL. Purely local; no probing.
    """
    parsed = urlsplit(url) if url is not None else None
    if url is not None and (parsed is None or parsed.scheme != "https" or not parsed.netloc):
        return ToolResult(f"'url' must be an HTTPS URL, got '{url}'.", is_error=True)

    provider_keys: list[dict[str, Any]] = [
        {"name": name, "configured": bool(os.environ.get(name))} for name in PROVIDER_KEY_ENV_VARS
    ]
    providers_configured = any(entry["configured"] for entry in provider_keys)
    steps = default_route_steps(include_provider=providers_configured)
    route_steps: list[dict[str, Any]] = []
    for step in steps:
        payload = step.to_dict()
        payload["unlock"] = _ROUTE_UNLOCK_HINTS.get(step.name, "")
        route_steps.append(payload)
    paid_routes = [step.name for step in steps if step.cost_class == "paid-capable"]

    data: dict[str, Any] = {
        "route_steps": route_steps,
        "budget_semantics": {
            "paid_capable_routes": paid_routes,
            "budget_zero_blocks_paid_routes": True,
            "description": (
                "budget=0 blocks every paid-capable action before any spend and returns a structured "
                "blocked_by_budget payload with the cost estimate. Local routes always run at $0. "
                "Paid-capable routes additionally require explicit opt-in (provider keys or a cloud "
                "runtime); omitting budget never silently enables them."
            ),
        },
        "provider_keys": provider_keys,
    }

    lines = ["Route ladder (cheapest first):"]
    for payload in route_steps:
        detail = f" — {payload['detail']}" if payload.get("detail") else ""
        lines.append(f"- {payload['name']} [{payload['status']}, {payload['cost_class']}]{detail}")
    configured_names = [str(entry["name"]) for entry in provider_keys if entry["configured"]]
    lines.append("Provider keys configured: " + (", ".join(configured_names) if configured_names else "none"))
    lines.append(f"budget=0 blocks paid-capable routes ({', '.join(paid_routes)}) before any spend.")

    if url is not None and parsed is not None:
        origin = f"https://{parsed.netloc}"
        discovery_sources: list[dict[str, Any]] = [
            {"source": "cache", "target": url, "cost_class": "local"},
            {"source": "direct_http", "target": url, "cost_class": "local"},
            {
                "source": "sitemap_link_discovery",
                "target": f"{origin}/sitemap.xml",
                "cost_class": "local",
            },
            {"source": "embedded_data_extraction", "target": url, "cost_class": "local"},
            {
                "source": "archive_fallback",
                "target": url,
                "cost_class": "local",
                "detail": "Wayback CDX and Common Crawl index snapshot lookups",
            },
        ]
        data["url"] = url
        data["discovery_sources"] = discovery_sources
        lines.append(
            f"Discovery sources for {url}: " + ", ".join(str(item["source"]) for item in discovery_sources)
        )

    return ToolResult("\n".join(lines), data=data)


def list_sources(category: str | None = None) -> ToolResult:
    """List all configured sources, optionally filtered by category."""
    sources = all_sources()
    rows: list[str] = []
    payload: list[dict[str, Any]] = []
    for name, cfg in sorted(sources.items()):
        if category and cfg.category != category:
            continue
        rows.append(f"- **{name}** ({cfg.category}) — {cfg.description} → {cfg.url}")
        entry: dict[str, Any] = {
            "name": name,
            "url": cfg.url,
            "description": cfg.description,
            "category": cfg.category,
        }
        if cfg.max_pages is not None:
            entry["max_pages"] = cfg.max_pages
        payload.append(entry)
    if not rows:
        return ToolResult(
            f"No sources found for category '{category}'.",
            data={"sources": []},
        )
    header = f"Sources ({len(rows)}):\n\n"
    return ToolResult(header + "\n".join(rows), data={"sources": payload})


def _read_cache_metadata(meta_path: Path) -> dict[str, Any]:
    """Return parsed cache metadata, or an empty dict on error."""
    try:
        data = read_json(meta_path, error=ValueError, required=False, default={})
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _humanize_age(seconds: float) -> str:
    """Compact human-readable age string."""
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{int(seconds / 60)}m ago"
    if seconds < 86400:
        return f"{int(seconds / 3600)}h ago"
    return f"{int(seconds / 86400)}d ago"


def list_indexed(docs_dir: Path | None = None) -> ToolResult:
    """List sources that have local fetched Markdown, with last-fetched age."""
    docs_dir = docs_dir or default_docs_dir()
    if not docs_dir.exists():
        return ToolResult("No sources fetched yet.", data={"libraries": []})
    rows: list[str] = []
    payload: list[dict[str, Any]] = []
    now = time.time()
    for sub in sorted(docs_dir.iterdir()):
        if not sub.is_dir() or sub.name.startswith("."):
            continue
        files = list(sub.rglob("*.md"))
        meta = _meta_path(docs_dir, sub.name)
        meta_data = _read_cache_metadata(meta)
        epoch = meta_data.get("fetched_at_epoch")
        iso = meta_data.get("fetched_at")
        epoch = epoch if isinstance(epoch, (int, float)) else None
        iso = iso if isinstance(iso, str) else None
        if epoch is None:
            age_str = "unknown age"
            fresh = "stale"
        else:
            age_str = _humanize_age(now - epoch)
            expected_url = meta_data.get("url")
            expected_profile = meta_data.get("profile")
            expected_max_pages = meta_data.get("max_pages")
            fresh = (
                "fresh"
                if _cache_fresh(
                    meta,
                    expected_url=expected_url if isinstance(expected_url, str) else None,
                    expected_profile=expected_profile if isinstance(expected_profile, str) else None,
                    expected_max_pages=expected_max_pages if isinstance(expected_max_pages, int) else None,
                )
                else "stale"
            )
        when = f" — fetched {age_str}" if iso else ""
        rows.append(f"- **{sub.name}**: {len(files)} files ({fresh}){when}")
        entry: dict[str, Any] = {
            "name": sub.name,
            "file_count": len(files),
            "fresh": fresh == "fresh",
        }
        if iso is not None:
            entry["fetched_at"] = iso
        if epoch is not None:
            entry["age_seconds"] = int(now - epoch)
        payload.append(entry)
    if not rows:
        return ToolResult(f"No fetched sources under {docs_dir}.", data={"libraries": []})
    return ToolResult(
        f"Fetched sources at {docs_dir}:\n\n" + "\n".join(rows),
        data={"libraries": payload},
    )


@dataclass
class _FileHits:
    """Matches collected from a single file before ranking.

    Each match is ``(lineno, before_lines, hit_line, after_lines)`` where
    ``before_lines`` / ``after_lines`` are 0..context lines of context.

    ``library`` and ``path`` are split so that ``path`` is relative to the
    library root and can be passed straight into ``read_doc`` alongside
    ``library``. Human-readable rendering still uses ``library/path``.
    """

    library: str
    path: str
    matches: list[tuple[int, list[str], str, list[str]]]


def grep_docs(
    pattern: str,
    *,
    library: str | None = None,
    limit: int = 20,
    docs_dir: Path | None = None,
    case_sensitive: bool = False,
    context: int = 1,
) -> ToolResult:
    """Grep through fetched Markdown and return ranked matches with context.

    Files are ranked by match density (matches per file) so the highest-
    signal results appear first. Each match is rendered with ``context``
    lines of surrounding context above and below (default 1, max 3).

    Hardened against (a) path traversal via ``library`` (rejected by
    ``is_safe_library_name``) and (b) catastrophic regex via a pattern
    length cap, a total wall-clock budget, and a per-line regex timeout.
    """
    docs_dir = docs_dir or default_docs_dir()
    if not docs_dir.exists():
        return ToolResult("No docs fetched yet. Run ensure_docs first.", is_error=True)

    if len(pattern) > MAX_GREP_PATTERN_LEN:
        return ToolResult(
            f"Pattern too long ({len(pattern)} > {MAX_GREP_PATTERN_LEN} chars).",
            is_error=True,
        )
    if library is not None and not is_safe_library_name(library):
        return ToolResult(
            f"Invalid library name '{library}'. Use the names from list_indexed.",
            is_error=True,
        )
    context = max(0, min(context, 3))

    try:
        flags = 0 if case_sensitive else regex.IGNORECASE
        compiled = regex.compile(pattern, flags)
    except regex.error as err:
        return ToolResult(f"Invalid pattern: {err}", is_error=True)

    roots = (
        [docs_dir / library]
        if library
        else [p for p in docs_dir.iterdir() if p.is_dir() and not p.name.startswith(".")]
    )

    deadline = time.monotonic() + GREP_TIMEOUT_SECONDS
    file_hits: list[_FileHits] = []
    total = 0
    timed_out = False
    for root in roots:
        if not root.exists() or not root.is_dir():
            continue
        resolved_root = root.resolve()
        for file in root.rglob("*.md"):
            if time.monotonic() > deadline:
                timed_out = True
                break
            if file.is_symlink():
                logger.debug("skip symlinked doc file: %s", file)
                continue
            resolved_file = file.resolve()
            try:
                resolved_file.relative_to(resolved_root)
            except ValueError:
                logger.debug("skip doc file outside library root: %s", file)
                continue
            try:
                lines = resolved_file.read_text(errors="replace").split("\n")
            except OSError as err:
                logger.debug("skip %s: %s", file, err)
                continue
            if lines[-1] == "":
                lines.pop()  # the newline that ends the file starts no line
            matches: list[tuple[int, list[str], str, list[str]]] = []
            for idx, line in enumerate(lines):
                try:
                    matched = compiled.search(line, timeout=GREP_LINE_TIMEOUT_SECONDS) is not None
                except TimeoutError:
                    timed_out = True
                    break
                if matched:
                    before = [lines[i].rstrip() for i in range(max(0, idx - context), idx)] if context else []
                    after = (
                        [lines[i].rstrip() for i in range(idx + 1, min(len(lines), idx + 1 + context))]
                        if context
                        else []
                    )
                    matches.append((idx + 1, before, line.rstrip(), after))
            if matches:
                file_hits.append(
                    _FileHits(
                        library=root.name,
                        path=str(file.relative_to(root)),
                        matches=matches,
                    )
                )
                total += len(matches)
            if timed_out:
                break
        if timed_out:
            break

    if not file_hits:
        suffix = " (search timed out)" if timed_out else ""
        return ToolResult(
            f"No matches for '{pattern}'{suffix}.",
            data={
                "pattern": pattern,
                "total_matches": 0,
                "files": [],
                "truncated": False,
                "timed_out": timed_out,
            },
        )

    # Rank by raw count; tie-break alphabetically so output is stable.
    file_hits.sort(key=lambda fh: (-len(fh.matches), fh.library, fh.path))

    blocks: list[str] = []
    files_payload: list[dict[str, Any]] = []
    rendered = 0
    for fh in file_hits:
        if rendered >= limit:
            break
        qualified = f"{fh.library}/{fh.path}"
        block_lines = [f"## {qualified} ({len(fh.matches)} matches)"]
        rendered_matches: list[dict[str, Any]] = []
        for lineno, before, hit, after in fh.matches:
            if rendered >= limit:
                break
            chunk = []
            for off, line in enumerate(before):
                chunk.append(f"  {lineno - len(before) + off:>4}- {line}")
            chunk.append(f"> {lineno:>4}  {hit}")
            for off, line in enumerate(after, start=1):
                chunk.append(f"  {lineno + off:>4}- {line}")
            block_lines.append("\n".join(chunk))
            rendered_matches.append({"lineno": lineno, "before": before, "line": hit, "after": after})
            rendered += 1
        blocks.append("\n\n".join(block_lines))
        files_payload.append(
            {
                "library": fh.library,
                "path": fh.path,
                "match_count": len(fh.matches),
                "matches": rendered_matches,
            }
        )

    truncated = total > rendered
    data = {
        "pattern": pattern,
        "total_matches": total,
        "files": files_payload,
        "truncated": truncated,
        "timed_out": timed_out,
    }
    if _compact_text_enabled():
        compact_notes = ""
        if truncated:
            compact_notes += f" {total - rendered} more match(es) hidden — increase limit to see them."
        if timed_out:
            compact_notes += " Search timed out before all libraries were scanned."
        return ToolResult(
            f"{total} match(es) for '{pattern}' across {len(file_hits)} file(s); "
            f"matches are in structuredContent.files.{compact_notes}",
            data=data,
        )
    truncated_note = (
        f"\n\n_({total - rendered} more match(es) hidden — increase `limit` to see them.)_"
        if truncated
        else ""
    )
    timeout_note = "\n\n_(search timed out before all libraries were scanned)_" if timed_out else ""
    header = f"{total} match(es) for '{pattern}' across {len(file_hits)} file(s):\n\n"
    return ToolResult(
        header + "\n\n---\n\n".join(blocks) + truncated_note + timeout_note,
        data=data,
    )


def read_doc(
    library: str,
    path: str,
    *,
    docs_dir: Path | None = None,
    line_start: int | None = None,
    line_end: int | None = None,
) -> ToolResult:
    """Read a Markdown file from a fetched library, optionally line-sliced.

    The natural follow-up to ``grep_docs``: each grep result returns
    ``library`` and ``path`` (path relative to the library root), so
    ``read_doc(library=..., path=..., line_start=N-20, line_end=N+20)``
    pulls the surrounding context. Path is validated against
    ``docs_dir / library`` to block traversal.
    """
    docs_dir = docs_dir or default_docs_dir()
    if not is_safe_library_name(library):
        return ToolResult(
            f"Invalid library name '{library}'. Use names from list_indexed.",
            is_error=True,
        )
    library_root = (docs_dir / library).resolve()
    if not library_root.exists() or not library_root.is_dir():
        return ToolResult(
            f"Library '{library}' not found. Run ensure_docs first.",
            is_error=True,
        )
    target = (library_root / path).resolve()
    try:
        target.relative_to(library_root)
    except ValueError:
        return ToolResult(f"Path '{path}' escapes library '{library}'.", is_error=True)
    if not target.exists() or not target.is_file():
        return ToolResult(f"File not found: {library}/{path}", is_error=True)
    file_size = target.stat().st_size
    if file_size > MAX_READ_DOC_BYTES and line_start is None and line_end is None:
        return ToolResult(
            f"File too large ({file_size} bytes > {MAX_READ_DOC_BYTES}). Use line_start/line_end to slice.",
            is_error=True,
        )
    if line_start is None and line_end is None:
        text = target.read_text(errors="replace")
        total_lines = text.count("\n") + 1 if text else 0
        # Compact drops only the heading; content stays in text for hosts
        # that render text content only.
        rendered_text = text if _compact_text_enabled() else f"# {library}/{path}\n\n{text}"
        return ToolResult(
            rendered_text,
            data={
                "library": library,
                "path": path,
                "line_start": 1,
                "line_end": total_lines,
                "total_lines": total_lines,
                "text": text,
            },
        )
    start = max(1, line_start or 1)
    if file_size > MAX_READ_DOC_BYTES and line_end is None:
        return ToolResult(
            f"File too large ({file_size} bytes > {MAX_READ_DOC_BYTES}). "
            "Provide line_end to bound the slice.",
            is_error=True,
        )
    if line_end is not None and start > line_end:
        return ToolResult(
            f"Empty slice: line_start={line_start} > line_end={line_end}.",
            is_error=True,
        )
    lines: list[str] = []
    slice_size = 0
    total_lines = 0
    with target.open(encoding="utf-8", errors="replace") as handle:
        for total_lines, raw_line in enumerate(handle, start=1):
            if total_lines < start:
                continue
            if line_end is not None and total_lines > line_end:
                continue
            line = raw_line.rstrip("\n")
            slice_size += len(line) + 1
            if slice_size > MAX_READ_DOC_BYTES:
                return ToolResult(
                    f"Requested slice is too large (> {MAX_READ_DOC_BYTES} bytes). "
                    "Use a narrower line_start/line_end range.",
                    is_error=True,
                )
            lines.append(line)
    end = min(total_lines, line_end or total_lines)
    if start > end:
        return ToolResult(
            f"Empty slice: line_start={line_start} > line_end={line_end}.",
            is_error=True,
        )
    sliced = "\n".join(lines)
    if _compact_text_enabled():
        rendered_slice = sliced
    else:
        rendered_slice = f"# {library}/{path} (lines {start}–{end} of {total_lines})\n\n" + sliced
    return ToolResult(
        rendered_slice,
        data={
            "library": library,
            "path": path,
            "line_start": start,
            "line_end": end,
            "total_lines": total_lines,
            "text": sliced,
        },
    )


# --- Write tools: extending / shrinking the source registry ----------

MAX_DESCRIPTION_LEN = 500
ALLOWED_USER_CATEGORIES = {"frontend", "backend", "ai", "database", "user"}
_ADD_SOURCE_VALIDATOR = UrlValidator(allowed_schemes={"https"})


def _user_sources_path(config_dir: Path | None = None) -> Path:
    """Where the writable user sources.yaml lives."""
    return (config_dir or default_config_dir()) / "sources.yaml"


def _write_user_sources(path: Path, entries: dict[str, dict[str, Any]]) -> None:
    """Atomic write of the user sources.yaml. Hold ``_user_sources_lock`` from
    the read on: every MCP client runs its own server against this file."""
    atomic_write_text(path, yaml.safe_dump({"sources": entries}, sort_keys=True))


def _user_sources_lock(path: Path) -> AbstractContextManager[None]:
    return file_lock(path.with_name(f".{path.name}.lock"))


def _read_user_sources_raw(path: Path) -> dict[str, dict[str, Any]]:
    """Load the user sources.yaml as raw dicts (not SourceConfig).

    We need the raw dicts because we round-trip the file on every write,
    and ``load_user_sources`` lossily coerces to SourceConfig. For the same
    reason this raises ``ValueError`` on anything the write would drop.
    """
    if not path.exists():
        return {}
    try:
        raw = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError as err:
        raise ValueError(f"{path} is not valid YAML; fix it first: {err}") from err
    entries = (raw.get("sources") or {}) if isinstance(raw, dict) else None
    if not isinstance(entries, dict):
        raise ValueError(f"{path} must map 'sources' to named entries; fix it first")
    out: dict[str, dict[str, Any]] = {}
    for name, cfg in entries.items():
        if not isinstance(cfg, dict) or not isinstance(cfg.get("url"), str):
            raise ValueError(f"{path} has no url for source '{name}'; fix it first")
        out[str(name)] = dict(cfg)
    return out


def add_source(
    name: str,
    url: str,
    *,
    description: str | None = None,
    category: str | None = None,
    max_pages: int | None = None,
    force: bool = False,
    config_dir: Path | None = None,
) -> ToolResult:
    """Add or update a user source alias in ``sources.yaml``.

    Refuses to shadow a builtin alias unless ``force=True`` (the agent is
    explicitly choosing to override it). URL is validated with the same
    SSRF rules ``fetch_url`` uses.
    """
    if not is_safe_library_name(name):
        return ToolResult(
            f"Invalid source name '{name}'. Use alnum + ``_ . -``, max 128 chars.",
            is_error=True,
        )
    validation = _ADD_SOURCE_VALIDATOR.validate(url)
    if not validation.is_valid:
        return ToolResult(f"URL rejected: {validation.rejection_reason}", is_error=True)
    if description is not None and len(description) > MAX_DESCRIPTION_LEN:
        return ToolResult(f"Description too long (>{MAX_DESCRIPTION_LEN} chars).", is_error=True)
    if category is not None and category not in ALLOWED_USER_CATEGORIES:
        valid = ", ".join(sorted(ALLOWED_USER_CATEGORIES))
        return ToolResult(f"Unknown category '{category}'. Valid: {valid}", is_error=True)
    if max_pages is not None and (max_pages < 1 or max_pages > 100_000):
        return ToolResult("max_pages must be between 1 and 100000.", is_error=True)

    is_builtin = name in BUILTIN_SOURCES
    if is_builtin and not force:
        return ToolResult(
            f"'{name}' is a builtin source. Pass force=true to shadow it with a user override.",
            is_error=True,
        )

    entry: dict[str, Any] = {"url": url}
    if description is not None:
        entry["description"] = description
    if category is not None:
        entry["category"] = category
    if max_pages is not None:
        entry["max_pages"] = max_pages

    path = _user_sources_path(config_dir)
    with _user_sources_lock(path):
        try:
            existing = _read_user_sources_raw(path)
        except ValueError as err:
            return ToolResult(str(err), is_error=True)
        replaced = name in existing
        existing[name] = entry
        _write_user_sources(path, existing)

    verb = "Updated" if replaced else "Added"
    note = " (overrides builtin)" if is_builtin else ""
    return ToolResult(
        f"{verb} source '{name}' → {url}{note}.",
        data={
            "name": name,
            "url": url,
            "replaced": replaced,
            "shadowed_builtin": is_builtin,
            "config_path": str(path),
        },
    )


def remove_source(
    name: str,
    *,
    delete_cache: bool = False,
    config_dir: Path | None = None,
    docs_dir: Path | None = None,
) -> ToolResult:
    """Remove a user source alias. Optionally delete its cached Markdown.

    Cannot remove a builtin (no force flag — builtins are part of the
    package, not the user's config). To stop using a builtin, shadow it
    via ``add_source(force=True)`` or just don't call ``ensure_docs`` on it.
    """
    if not is_safe_library_name(name):
        return ToolResult(
            f"Invalid source name '{name}'. Use alnum + ``_ . -``, max 128 chars.",
            is_error=True,
        )
    if name in BUILTIN_SOURCES:
        return ToolResult(
            f"'{name}' is a builtin source and cannot be removed. To stop using "
            "it, just don't call ensure_docs on it.",
            is_error=True,
        )

    path = _user_sources_path(config_dir)
    with _user_sources_lock(path):
        try:
            existing = _read_user_sources_raw(path)
        except ValueError as err:
            return ToolResult(str(err), is_error=True)
        removed = name in existing
        if removed:
            del existing[name]
            _write_user_sources(path, existing)

    cache_deleted = False
    cache_dir = (docs_dir or default_docs_dir()) / name
    meta_file = _meta_path(docs_dir or default_docs_dir(), name)
    if delete_cache:
        if cache_dir.exists() and cache_dir.is_dir():
            # Defense in depth: confirm the resolved path is still under docs_dir
            # before rmtree-ing — is_safe_library_name should already have
            # blocked traversal, but a belt is cheap.
            base = (docs_dir or default_docs_dir()).resolve()
            try:
                cache_dir.resolve().relative_to(base)
            except ValueError:
                return ToolResult(
                    f"Refusing to delete '{cache_dir}' — outside docs_dir.",
                    is_error=True,
                )
            shutil.rmtree(cache_dir)
            cache_deleted = True
        if meta_file.exists():
            meta_file.unlink()

    if not removed and not cache_deleted:
        return ToolResult(
            f"No user source '{name}' to remove and no cache to delete.",
            data={"name": name, "removed": False, "cache_deleted": False},
        )

    parts = []
    if removed:
        parts.append(f"removed '{name}' from {path}")
    if cache_deleted:
        parts.append(f"deleted cached Markdown at {cache_dir}")
    return ToolResult(
        "Done: " + " and ".join(parts) + ".",
        data={
            "name": name,
            "removed": removed,
            "cache_deleted": cache_deleted,
            "config_path": str(path),
        },
    )
