"""Pipeline step for metadata extraction."""

import json
import logging
import re
from typing import Any

from bs4 import BeautifulSoup, NavigableString, Tag

from ...metadata_extractor import RichMetadataExtractor
from ...models.events import EventType, FetchEvent
from ..base import EventEmitter, PageContext

logger = logging.getLogger(__name__)

_PRICE_KEYS = frozenset({"price", "lowprice", "highprice", "minprice", "maxprice"})
_PRICE_SPEC_KEYS = _PRICE_KEYS | {"value", "maxvalue", "minvalue"}
_LIMIT_KEY_RE = re.compile(r"limit|quota|max_?value|min_?value|maximum|minimum", re.IGNORECASE)
_NUMERIC_RE = re.compile(r"^\s*-?\d[\d,]*(?:\.\d+)?\s*$")
_HIDDEN_TAGS = frozenset({"script", "style", "noscript", "template"})
_MAX_FACTS = 50


def _visible_text(soup: BeautifulSoup) -> str:
    """Text a reader sees: every string outside script/style/template tags."""
    parts: list[str] = []
    for string in soup.find_all(string=True):
        if not isinstance(string, NavigableString) or type(string) is not NavigableString:
            continue
        if any(parent.name in _HIDDEN_TAGS for parent in string.parents if isinstance(parent, Tag)):
            continue
        parts.append(str(string))
    return " ".join(" ".join(parts).split()).casefold()


def _jsonld_documents(soup: BeautifulSoup) -> list[Any]:
    documents: list[Any] = []
    for tag in soup.find_all("script"):
        script_type = str(tag.get("type") or "").casefold()
        if "ld+json" not in script_type:
            continue
        try:
            documents.append(json.loads(tag.get_text()))
        except (ValueError, RecursionError):
            continue
    return documents


def _fact_candidates(node: Any, path: tuple[str, ...], out: list[tuple[str, str]], depth: int = 0) -> None:
    if depth > 12 or len(out) >= _MAX_FACTS * 4:
        return
    if isinstance(node, list):
        for item in node:
            _fact_candidates(item, path, out, depth + 1)
        return
    if not isinstance(node, dict):
        return
    for key, value in node.items():
        if not isinstance(key, str):
            continue
        child = path if key == "@graph" else (*path, key)
        if isinstance(value, (dict, list)):
            _fact_candidates(value, child, out, depth + 1)
            continue
        if key.startswith("@") or isinstance(value, bool):
            continue
        if isinstance(value, (int, float)):
            text = str(value)
        elif isinstance(value, str) and _NUMERIC_RE.match(value):
            text = value.strip()
        else:
            continue
        lowered = key.casefold()
        in_price_spec = any("pricespecification" in part.casefold() for part in path)
        if (
            lowered in _PRICE_KEYS
            or (in_price_spec and lowered in _PRICE_SPEC_KEYS)
            or _LIMIT_KEY_RE.search(key)
        ):
            out.append((".".join(child), text))


def _number_variants(value: str) -> set[str]:
    variants = {value.casefold()}
    try:
        number = float(value.replace(",", ""))
    except ValueError:
        return variants
    variants.add(f"{number:g}")
    if round(number, 2) == number:
        variants.update({f"{number:.2f}", f"{number:,.2f}"})
    if number.is_integer():
        variants.update({str(int(number)), f"{int(number):,}"})
    return variants


def _appears(value: str, text: str) -> bool:
    return any(
        re.search(rf"(?<![\d.,]){re.escape(variant)}(?!\d)", text) for variant in _number_variants(value)
    )


def jsonld_only_facts(soup: BeautifulSoup) -> list[dict[str, str]]:
    """Price- and limit-like JSON-LD values that the visible page text never states.

    Covers ``offers.price``-style prices, ``priceSpecification`` values, and
    numeric fields named like limit, quota, or maxValue. Agents reading only
    the rendered text would miss these facts.
    """
    candidates: list[tuple[str, str]] = []
    for document in _jsonld_documents(soup):
        _fact_candidates(document, (), candidates)
    if not candidates:
        return []
    text = _visible_text(soup)
    facts: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for path, value in candidates:
        if (path, value) in seen or _appears(value, text):
            continue
        seen.add((path, value))
        facts.append({"path": path, "value": value})
        if len(facts) >= _MAX_FACTS:
            break
    return facts


def _paywalled(node: Any, depth: int = 0) -> bool:
    if depth > 8:
        return False
    if isinstance(node, list):
        return any(_paywalled(item, depth + 1) for item in node)
    if isinstance(node, dict):
        value = node.get("isAccessibleForFree")
        if value is False or (isinstance(value, str) and value.strip().casefold() == "false"):
            return True
        return any(_paywalled(item, depth + 1) for item in node.values() if isinstance(item, dict | list))
    return False


def rights_signals(soup: BeautifulSoup) -> dict[str, Any]:
    """License and access signals a page declares about itself.

    ``paywalled``: JSON-LD ``isAccessibleForFree: false``. ``license_url``: a
    ``<link rel="license">``. ``rsl_license_url``: a license link with type
    ``application/rsl+xml`` (Really Simple Licensing). Absent keys mean the page
    declared nothing, not that use is allowed.
    """
    signals: dict[str, Any] = {}
    if any(_paywalled(document) for document in _jsonld_documents(soup)):
        signals["paywalled"] = True
    for link in soup.find_all("link"):
        rel = link.get("rel") or []
        rels = {str(item).casefold() for item in (rel if isinstance(rel, list) else [rel])}
        if "license" not in rels:
            continue
        href = str(link.get("href") or "").strip()
        if not href:
            continue
        if "rsl" in str(link.get("type") or "").casefold():
            signals.setdefault("rsl_license_url", href)
        else:
            signals.setdefault("license_url", href)
    return signals


class MetadataStep:
    """
    Pipeline step that extracts metadata from HTML.

    Extracts title, description, and optionally rich metadata
    (Open Graph, JSON-LD, microdata).

    Example:
        step = MetadataStep(extract_rich=True)
        ctx = await step.execute(ctx, emit=callback)
        # ctx.title, ctx.metadata now populated
    """

    name = "metadata"

    def __init__(
        self,
        extract_rich: bool = False,
    ):
        """
        Initialize the metadata step.

        Args:
            extract_rich: Whether to extract rich metadata (OG, JSON-LD, etc.)
        """
        self._extract_rich = extract_rich
        self._rich_extractor = RichMetadataExtractor() if extract_rich else None

    def _extract_title(self, soup: BeautifulSoup) -> str | None:
        """Extract page title from HTML."""
        # Try og:title first
        og_title = soup.find("meta", property="og:title")
        if isinstance(og_title, Tag) and og_title.get("content"):
            return str(og_title["content"]).strip()

        # Then standard title tag
        title_tag = soup.find("title")
        if isinstance(title_tag, Tag) and title_tag.string:
            return title_tag.string.strip()

        # Finally h1
        h1 = soup.find("h1")
        if isinstance(h1, Tag):
            return h1.get_text(strip=True)

        return None

    def _extract_description(self, soup: BeautifulSoup) -> str | None:
        """Extract page description from HTML."""
        # Try og:description first
        og_desc = soup.find("meta", property="og:description")
        if isinstance(og_desc, Tag) and og_desc.get("content"):
            return str(og_desc["content"]).strip()

        # Then meta description
        meta_desc = soup.find("meta", attrs={"name": "description"})
        if isinstance(meta_desc, Tag) and meta_desc.get("content"):
            return str(meta_desc["content"]).strip()

        return None

    async def execute(
        self,
        ctx: PageContext,
        emit: EventEmitter | None = None,
    ) -> PageContext:
        """
        Extract metadata from HTML content.

        Reads from ctx.html, populates ctx.title, ctx.metadata.

        Args:
            ctx: Page context with HTML content
            emit: Optional event emitter

        Returns:
            Updated context with metadata
        """
        if ctx.should_skip or ctx.error:
            return ctx

        if ctx.html is None:
            # No HTML, can't extract metadata
            return ctx

        media_type = (ctx.content_type or "").split(";", 1)[0].strip().casefold()
        if media_type and media_type not in {"text/html", "application/xhtml+xml"}:
            return ctx

        try:
            soup = BeautifulSoup(ctx.html, "html.parser")
            ctx.parsed_html = soup

            ctx.title = self._extract_title(soup)
            description = self._extract_description(soup)

            if ctx.metadata is None:
                ctx.metadata = {}

            if description:
                ctx.metadata["description"] = description
            rights = rights_signals(soup)
            if rights:
                ctx.metadata["rights_signals"] = rights

            if self._extract_rich and self._rich_extractor:
                rich_meta = self._rich_extractor.extract(ctx.html, ctx.url)
                ctx.metadata.update(self._rich_extractor.merge_with_fallback(rich_meta, ctx.title))
                if not ctx.title and ctx.metadata.get("title"):
                    ctx.title = ctx.metadata["title"]
                # Out of frontmatter by design (convert whitelists its keys).
                # Pages with JSON-LD always record the list, empty when every
                # fact is also visible, so readiness can tell checked from unknown.
                if _jsonld_documents(soup):
                    ctx.metadata["jsonld_only_facts"] = jsonld_only_facts(soup)

            if emit:
                emit(
                    FetchEvent(
                        type=EventType.METADATA_EXTRACTED,
                        url=ctx.url,
                        message=f"Extracted metadata: title='{ctx.title or 'None'}'",
                    )
                )

            logger.debug(f"Extracted metadata for {ctx.url}: title='{ctx.title}'")
            return ctx

        except Exception as e:  # noqa: BLE001 - metadata (bs4, extruct, JSON-LD) on hostile pages is non-fatal
            logger.warning(f"Failed to extract metadata from {ctx.url}: {e}")
            # Non-fatal, continue pipeline
            return ctx
