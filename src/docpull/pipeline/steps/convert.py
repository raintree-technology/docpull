"""Pipeline step for HTML to Markdown conversion."""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from bs4 import BeautifulSoup

from ...conversion.article_cleanup import clean_article_markdown
from ...conversion.extractor import MainContentExtractor
from ...conversion.filings import clean_inline_xbrl_html
from ...conversion.markdown import FrontmatterBuilder, HtmlToMarkdown
from ...conversion.special_cases import (
    DEFAULT_CHAIN,
    RawTextExtractor,
    SpecialCaseExtractor,
    _split_markdown_frontmatter,
    detect_source_type,
    looks_like_spa,
    looks_like_spa_output,
)
from ...metadata_extractor import extract_language_metadata
from ...models.events import EventType, FetchEvent, SkipReason
from ...security.optout import (
    USER_AGENT_TOKEN,
    OptOutDecision,
    evaluate_optout,
    parse_robots_meta,
)
from ...url_versions import infer_version_detail
from ..base import EventEmitter, PageContext

if TYPE_CHECKING:
    from ...conversion.ensemble import ExtractorEnsemble
    from ...conversion.trafilatura_extractor import TrafilaturaExtractor

logger = logging.getLogger(__name__)

# Metadata keys we surface in frontmatter when MetadataStep populated them.
# Limited to fields that have stable consumer semantics — everything else
# stays in ctx.metadata for callers to inspect programmatically but does
# not pollute the YAML output.
_FRONTMATTER_METADATA_KEYS: tuple[str, ...] = (
    "author",
    "published_time",
    "modified_time",
    "section",
    "tags",
    "keywords",
    "canonical_url",
    "site_name",
    "framework",
)

# Markdown headings, anchored at line start. Skipped lines starting with
# `> ` so block-quoted headings inside fenced examples don't pollute the
# outline. Code fences are also excluded — see _extract_headings below.
_HEADING_LINE_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")

_ACCESS_WALL_MARKERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("bot_challenge", ("client challenge", "verify you are human", "checking your browser", "captcha")),
    ("auth_wall", ("sign in to continue", "log in to continue", "authentication required")),
    ("paywall", ("subscribe to continue", "subscription required", "purchase a subscription")),
)


def detect_access_wall(value: bytes | str) -> str | None:
    """Return a stable category for a short challenge, login, or paywall response."""
    text = value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value
    normalized = re.sub(r"\s+", " ", text).casefold()
    if len(normalized) > 50_000:
        return None
    for category, markers in _ACCESS_WALL_MARKERS:
        if any(marker in normalized for marker in markers):
            return category
    if "enable javascript" in normalized and any(
        marker in normalized for marker in ("proceed", "continue", "challenge", "access")
    ):
        return "bot_challenge"
    return None


def _extract_headings(markdown: str, max_level: int = 2, limit: int = 12) -> list[str]:
    """Pull a flat list of top-level headings from converted Markdown.

    Skips text inside fenced code blocks (``` / ~~~). Returns at most
    ``limit`` entries at level ``<= max_level`` so the YAML stays small.
    """
    out: list[str] = []
    in_fence = False
    fence_marker = ""
    for raw_line in markdown.splitlines():
        line = raw_line.strip()
        if line.startswith("```") or line.startswith("~~~"):
            marker = line[:3]
            if not in_fence:
                in_fence = True
                fence_marker = marker
            elif line.startswith(fence_marker):
                in_fence = False
                fence_marker = ""
            continue
        if in_fence:
            continue
        match = _HEADING_LINE_RE.match(raw_line)
        if not match:
            continue
        level = len(match.group(1))
        if level > max_level:
            continue
        text = match.group(2).strip()
        if text:
            out.append(text)
            if len(out) >= limit:
                break
    return out


def _heading_summary(markdown: str) -> tuple[list[str], int]:
    """Collect the frontmatter outline and bounded total in one pass."""
    outline: list[str] = []
    heading_count = 0
    in_fence = False
    fence_marker = ""
    for raw_line in markdown.splitlines():
        line = raw_line.strip()
        if line.startswith("```") or line.startswith("~~~"):
            marker = line[:3]
            if not in_fence:
                in_fence = True
                fence_marker = marker
            elif line.startswith(fence_marker):
                in_fence = False
                fence_marker = ""
            continue
        if in_fence:
            continue
        match = _HEADING_LINE_RE.match(raw_line)
        if not match:
            continue
        level = len(match.group(1))
        text = match.group(2).strip()
        if not text:
            continue
        if level <= 6 and heading_count < 1000:
            heading_count += 1
        if level <= 2 and len(outline) < 12:
            outline.append(text)
    return outline, heading_count


def _apply_version_metadata(ctx: PageContext) -> None:
    """Record the page version for ``query --version``; never part of frontmatter."""
    if ctx.metadata.get("version"):
        ctx.metadata.setdefault("version_source", "declared")
        return
    detail = infer_version_detail(ctx.url, ctx.html)
    if detail is not None:
        ctx.metadata.update(
            version=detail["version"], version_source=detail["source"], version_rule=detail["rule"]
        )


def _whitelist_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    """Return only the metadata keys we want to surface in frontmatter."""
    return {key: metadata[key] for key in _FRONTMATTER_METADATA_KEYS if metadata.get(key)}


class ConvertStep:
    """Convert HTML (or structured JSON feeds) to Markdown.

    Runs a chain of framework-specific fast extractors first (Next.js
    ``__NEXT_DATA__``, OpenAPI JSON, Mintlify, etc.) and falls back to the
    generic CSS-heuristic extractor + html2text. Optionally detects SPA pages
    that would otherwise produce empty Markdown and fails loud.
    """

    name = "convert"

    def __init__(
        self,
        extractor: MainContentExtractor | None = None,
        converter: HtmlToMarkdown | None = None,
        add_frontmatter: bool = True,
        special_cases: list[SpecialCaseExtractor] | None = None,
        enable_special_cases: bool = True,
        use_trafilatura: bool = False,
        use_ensemble: bool = False,
        strict_js_required: bool = False,
        clean_inline_xbrl: bool = False,
        remote_documents: str = "off",
        remote_document_backend: str = "auto",
        remote_document_timeout_seconds: int = 60,
        remote_document_memory_mib: int = 1024,
        respect_ai_optout: bool = True,
        respect_noindex: bool = False,
    ):
        """Initialize the convert step.

        Args:
            extractor: Content extractor (defaults to ``MainContentExtractor``).
            converter: Markdown converter (defaults to ``HtmlToMarkdown``).
            add_frontmatter: Whether to prepend YAML frontmatter.
            special_cases: Custom extractor chain (defaults to ``DEFAULT_CHAIN``).
            enable_special_cases: Run framework-specific extractors first.
            use_trafilatura: Use the optional trafilatura extractor instead
                of the default one. Requires ``pip install docpull[trafilatura]``.
            use_ensemble: Run available generic/trafilatura candidates and
                choose the best-scoring Markdown output.
            strict_js_required: If True, a page that appears to be a JS-only
                SPA and produces empty content raises (ctx.error) instead of
                silently skipping.
            clean_inline_xbrl: Remove hidden Inline XBRL blocks and unwrap
                visible ``ix:*`` tags before extraction.
            respect_ai_optout: Honor HTML ``<meta name="robots">`` AI/TDM
                opt-out directives (``noai``, ``noimageai``) by skipping the
                page before conversion.
            respect_noindex: Also treat ``noindex`` / ``none`` as opt-outs
                (stricter than the default; those directives govern search
                indexing, not reuse).
        """
        self._add_frontmatter = add_frontmatter
        self._frontmatter_builder = FrontmatterBuilder() if add_frontmatter else None
        self._enable_special_cases = enable_special_cases
        self._special_cases = special_cases if special_cases is not None else list(DEFAULT_CHAIN)
        self._strict_js_required = strict_js_required
        self._clean_inline_xbrl = clean_inline_xbrl
        self._remote_documents = remote_documents
        self._remote_document_backend = remote_document_backend
        self._remote_document_timeout_seconds = remote_document_timeout_seconds
        self._remote_document_memory_mib = remote_document_memory_mib
        self._respect_ai_optout = respect_ai_optout
        self._respect_noindex = respect_noindex

        # Exactly one route is active: trafilatura, ensemble, or generic.
        self._trafilatura: TrafilaturaExtractor | None = None
        self._ensemble: ExtractorEnsemble | None = None
        self._extractor: MainContentExtractor | None = None
        self._converter: HtmlToMarkdown | None = None
        if use_ensemble:
            from ...conversion.ensemble import ExtractorEnsemble

            self._ensemble = ExtractorEnsemble(
                extractor=extractor,
                converter=converter,
            )
        elif use_trafilatura:
            from ...conversion.trafilatura_extractor import TrafilaturaExtractor

            self._trafilatura = TrafilaturaExtractor()
        else:
            self._extractor = extractor or MainContentExtractor()
            self._converter = converter or HtmlToMarkdown()

    async def execute(
        self,
        ctx: PageContext,
        emit: EventEmitter | None = None,
    ) -> PageContext:
        if ctx.should_skip or ctx.error:
            return ctx

        if ctx.html is None:
            ctx.mark_failed("No HTML content to convert")
            if emit:
                emit(FetchEvent(type=EventType.FETCH_FAILED, url=ctx.url, error=ctx.error))
            return ctx

        try:
            access_wall = detect_access_wall(ctx.html)
            if access_wall is not None:
                ctx.mark_failed(f"access_wall:{access_wall}")
                if emit:
                    emit(FetchEvent(type=EventType.FETCH_FAILED, url=ctx.url, error=ctx.error))
                return ctx

            optout = self._check_meta_robots(ctx)
            if optout is not None:
                reason = f"AI/TDM opt-out (meta robots: {', '.join(optout.matched)})"
                ctx.mark_skipped(reason, SkipReason.AI_OPTOUT)
                logger.info("Skipping %s: %s", ctx.url, reason)
                if emit:
                    emit(
                        FetchEvent(
                            type=EventType.FETCH_SKIPPED,
                            url=ctx.url,
                            message=f"Skipped: {reason}",
                            skip_reason=SkipReason.AI_OPTOUT,
                        )
                    )
                return ctx

            remote_markdown = ctx.prefetched_markdown or await self._try_remote_document(ctx)
            if ctx.prefetched_markdown:
                markdown = ctx.prefetched_markdown
                ctx.extraction_info["method"] = "fetch_backend"
            elif remote_markdown is not None:
                markdown = remote_markdown
                ctx.extraction_info["method"] = "remote_document"
            elif self._clean_inline_xbrl:
                ctx.html, cleanup_stats = clean_inline_xbrl_html(ctx.html)
                # Metadata parsed the pre-cleanup document; force conversion
                # to parse the rewritten bytes so XBRL removal still applies.
                ctx.parsed_html = None
                ctx.extraction_info["inline_xbrl_cleanup"] = cleanup_stats
            if remote_markdown is None:
                ctx.source_type = detect_source_type(ctx.html, ctx.url)
                ctx.extraction_info["detected_source_type"] = ctx.source_type
                for key, value in extract_language_metadata(ctx.html).items():
                    ctx.metadata.setdefault(key, value)
                _apply_version_metadata(ctx)

                special_markdown = self._try_special_cases(ctx)
                if special_markdown is not None:
                    markdown = special_markdown
                    ctx.extraction_info["method"] = "special_case"
                elif self._trafilatura is not None:
                    markdown = self._trafilatura.extract(ctx.html, ctx.url)
                    ctx.extraction_info["method"] = "trafilatura"
                elif self._ensemble is not None:
                    markdown, ensemble_payload = self._ensemble.extract(ctx.html, ctx.url)
                    ctx.extraction_info["method"] = "ensemble"
                    ctx.extraction_info["ensemble"] = ensemble_payload
                else:
                    if self._extractor is None or self._converter is None:
                        raise RuntimeError("Generic HTML converter is not initialized.")
                    if (
                        isinstance(ctx.parsed_html, BeautifulSoup)
                        and type(self._extractor) is MainContentExtractor
                    ):
                        extracted_html = self._extractor.extract_parsed(ctx.parsed_html, ctx.url)
                    else:
                        extracted_html = self._extractor.extract(ctx.html, ctx.url)
                    ctx.extraction_info["method"] = "generic"
                    ctx.extraction_info["extracted_html_bytes"] = len(extracted_html.encode("utf-8"))
                    if not extracted_html.strip():
                        return self._handle_empty_content(ctx, emit)
                    markdown = self._converter.convert(extracted_html, ctx.url)

            if not markdown or not markdown.strip():
                return self._handle_empty_content(ctx, emit)

            # Post-conversion SPA check: the extractor may have produced a
            # "Loading..." shell. Treat as empty if so.
            if looks_like_spa_output(markdown):
                return self._handle_empty_content(ctx, emit)

            access_wall = detect_access_wall(markdown)
            if access_wall is not None:
                ctx.mark_failed(f"access_wall:{access_wall}")
                if emit:
                    emit(FetchEvent(type=EventType.FETCH_FAILED, url=ctx.url, error=ctx.error))
                return ctx

            markdown = clean_article_markdown(markdown, url=ctx.url, metadata=ctx.metadata)
            headings, heading_count = _heading_summary(markdown)

            if self._add_frontmatter and self._frontmatter_builder:
                if ctx.source_type in {"raw_text", "llms_txt"}:
                    frontmatter, body = _split_markdown_frontmatter(markdown)
                    if frontmatter is not None:
                        markdown = body.lstrip()
                        if markdown:
                            markdown = markdown.rstrip() + "\n"
                extra: dict[str, Any] = {}
                if ctx.source_type and ctx.source_type != "generic":
                    extra["source_type"] = ctx.source_type
                # Surface a whitelisted slice of OG / JSON-LD / microdata
                # collected by MetadataStep. Without this the rich metadata
                # extraction cost is paid but the result never reaches the
                # output file.
                extra.update(_whitelist_metadata(ctx.metadata))
                # Heading outline lets RAG indexers and skill loaders pick
                # the right chunk without re-parsing the body.
                if headings:
                    extra["headings"] = headings
                # ISO 8601 UTC timestamp so re-runs can be diffed by date.
                extra["crawled_at"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
                frontmatter = self._frontmatter_builder.build(
                    title=ctx.title,
                    url=ctx.url,
                    description=ctx.metadata.get("description"),
                    **extra,
                )
                markdown = frontmatter + markdown

            ctx.markdown = markdown
            ctx.extraction_info["markdown_bytes"] = len(markdown.encode("utf-8"))
            ctx.extraction_info["heading_count"] = heading_count
            ctx.extraction_info["confidence"] = self._confidence(ctx)

            if emit:
                emit(
                    FetchEvent(
                        type=EventType.PAGE_CONVERTED,
                        url=ctx.url,
                        message=f"Converted to {len(markdown)} bytes of Markdown",
                    )
                )
            logger.debug("Converted %s to %d bytes of Markdown", ctx.url, len(markdown))
            return ctx

        except Exception as e:  # noqa: BLE001 - step boundary: converters raise arbitrary errors on hostile HTML; page is marked failed
            logger.error("Conversion failed for %s: %s", ctx.url, e)
            ctx.mark_failed(f"Conversion failed: {e}")
            if emit:
                emit(FetchEvent(type=EventType.FETCH_FAILED, url=ctx.url, error=ctx.error))
            return ctx
        finally:
            # Do not retain a full duplicate DOM after conversion. This also
            # bounds peak memory when several fetch workers finish together.
            ctx.parsed_html = None

    def _check_meta_robots(self, ctx: PageContext) -> OptOutDecision | None:
        """Return a blocking opt-out decision from HTML robots meta tags.

        Reuses ``ctx.parsed_html`` when MetadataStep already parsed the
        document; otherwise parses HTML-typed content directly. Returns None
        when enforcement is off, the content is not HTML, or no blocking
        directive applies.
        """
        if not (self._respect_ai_optout or self._respect_noindex):
            return None
        if ctx.html is None:
            return None
        media_type = (ctx.content_type or "").split(";", 1)[0].strip().casefold()
        if media_type and media_type not in {"text/html", "application/xhtml+xml"}:
            return None
        soup = (
            ctx.parsed_html
            if isinstance(ctx.parsed_html, BeautifulSoup)
            else BeautifulSoup(ctx.html, "html.parser")
        )
        directives: set[str] = set()
        for tag in soup.find_all("meta"):
            name = str(tag.get("name") or "").strip().casefold()
            if name not in {"robots", USER_AGENT_TOKEN}:
                continue
            content = tag.get("content")
            if content:
                directives |= parse_robots_meta(str(content))
        if not directives:
            return None
        decision = evaluate_optout(
            directives,
            respect_noai=self._respect_ai_optout,
            respect_noindex=self._respect_noindex,
            source="meta-robots",
        )
        return decision if decision.blocked else None

    async def _try_remote_document(self, ctx: PageContext) -> str | None:
        media_type = (ctx.content_type or "").split(";", 1)[0].strip().casefold()
        looks_like_pdf = bool(ctx.html and ctx.html.startswith(b"%PDF-"))
        if self._remote_documents != "pdf" or (media_type != "application/pdf" and not looks_like_pdf):
            return None
        from ...document_parse import parse_remote_document_bytes_async

        parsed = await parse_remote_document_bytes_async(
            ctx.html or b"",
            source_url=ctx.url,
            content_type="application/pdf",
            backend=self._remote_document_backend,  # type: ignore[arg-type]
            timeout_seconds=self._remote_document_timeout_seconds,
            memory_mib=self._remote_document_memory_mib,
        )
        ctx.content_type = "application/pdf"
        ctx.title = parsed.title
        ctx.source_type = "remote_pdf"
        ctx.metadata.update(parsed.metadata)
        ctx.extraction_info.update(
            {
                "detected_source_type": ctx.source_type,
                "parser": parsed.backend,
                "source_mime_type": parsed.source_mime_type,
                "source_sha256": parsed.metadata.get("source_sha256"),
                "remote_source_retained": False,
            }
        )
        return parsed.content

    def _try_special_cases(self, ctx: PageContext) -> str | None:
        if not self._enable_special_cases or ctx.html is None:
            return None
        for extractor in self._special_cases:
            try:
                if isinstance(extractor, RawTextExtractor):
                    result = extractor.try_extract(
                        ctx.html,
                        ctx.url,
                        content_type=ctx.content_type,
                    )
                else:
                    result = extractor.try_extract(ctx.html, ctx.url)
            except Exception as err:  # noqa: BLE001 - special-case extractors are optional; generic conversion still runs
                logger.debug("Special-case extractor %s raised for %s: %s", extractor.name, ctx.url, err)
                continue
            if result is None:
                continue
            ctx.source_type = result.source_type
            if result.title and not ctx.title:
                ctx.title = result.title
            if result.extra:
                for k, v in result.extra.items():
                    ctx.metadata.setdefault(k, v)
            logger.debug("Special-case %s matched for %s", extractor.name, ctx.url)
            ctx.extraction_info["special_case"] = extractor.name
            return result.markdown
        return None

    def _handle_empty_content(self, ctx: PageContext, emit: EventEmitter | None) -> PageContext:
        is_spa = ctx.html is not None and looks_like_spa(ctx.html)
        ctx.extraction_info["confidence"] = 0.0
        ctx.extraction_info["empty_reason"] = "js_only_spa" if is_spa else "no_content_extracted"
        if self._strict_js_required and is_spa:
            ctx.mark_failed(
                "Page appears to be a JavaScript-only SPA; rendered content was empty. "
                "docpull does not execute JavaScript. Either disable --strict-js-required "
                "or fetch a server-rendered mirror."
            )
            if emit:
                emit(FetchEvent(type=EventType.FETCH_FAILED, url=ctx.url, error=ctx.error))
            return ctx
        ctx.mark_skipped(
            "JS-only SPA: no content without JS render" if is_spa else "No content extracted",
            SkipReason.JS_ONLY_SPA if is_spa else SkipReason.NO_CONTENT_EXTRACTED,
        )
        if is_spa:
            logger.warning("Likely JS-only SPA at %s (no server-rendered content)", ctx.url)
        else:
            logger.warning("No content extracted from %s", ctx.url)
        if emit:
            emit(
                FetchEvent(
                    type=EventType.FETCH_SKIPPED,
                    url=ctx.url,
                    message=ctx.skip_reason,
                    skip_reason=ctx.skip_code,
                )
            )
        return ctx

    @staticmethod
    def _confidence(ctx: PageContext) -> float:
        """Cheap extraction quality signal for downstream consumers."""
        markdown = ctx.markdown or ""
        if not markdown.strip():
            return 0.0
        score = 0.35
        if ctx.extraction_info.get("method") == "special_case":
            score += 0.35
        elif ctx.extraction_info.get("method") == "ensemble":
            score += 0.28
        elif ctx.extraction_info.get("method") == "trafilatura":
            score += 0.25
        elif len(markdown) > 500:
            score += 0.15
        if ctx.extraction_info.get("heading_count", 0):
            score += 0.15
        if ctx.source_type and ctx.source_type != "generic":
            score += 0.1
        return min(1.0, round(score, 2))
