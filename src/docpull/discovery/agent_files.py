"""Agent-facing file discovery: ``llms.txt`` and ``/.well-known/ai-catalog.json``.

Sites that follow the AgentReady recommendations publish a markdown link list
at ``<root>/llms.txt`` and a JSON manifest of agent-facing resources at
``<root>/.well-known/ai-catalog.json``. Both are read here as *extra seeds*:
sitemap discovery and crawling still run, and a site without these files
yields nothing from this module (a 404 or 410 is silent).

Every request goes through the same guarded HTTP client, URL validator,
robots checker, and include/exclude filter that sitemap discovery uses, and
only URLs on the crawl host are kept.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import AsyncIterator, Iterator, Mapping
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlparse

from ..http.protocols import HttpClient
from ..security.robots import RobotsChecker
from ..security.url_validator import UrlValidator
from .filters import DomainFilter, PatternFilter, SeenUrlTracker

logger = logging.getLogger(__name__)

LLMS_TXT_PATH = "/llms.txt"
AI_CATALOG_PATH = "/.well-known/ai-catalog.json"

MAX_LLMS_TXT_SIZE = 2 * 1024 * 1024
MAX_AI_CATALOG_SIZE = 1024 * 1024
MAX_ENTRIES = 10_000
_MAX_CATALOG_DEPTH = 8

# ``[title](url)`` with an optional ``"link title"`` and an optional
# ``: description`` tail, as used by llms.txt link lists.
_MD_LINK_RE = re.compile(r"\[([^\]\n]*)\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)(?:\s*:\s*(.*))?")

_LLMS_FILE_RE = re.compile(r"/llms(?:-[\w.-]+)?\.txt$", re.IGNORECASE)

_DOC_MEDIA_TYPES = frozenset(
    {"text/markdown", "text/x-markdown", "text/html", "application/xhtml+xml", "text/plain"}
)
_DOC_EXTENSIONS = (".md", ".mdx", ".markdown", ".html", ".htm")
_OPENAPI_HINTS = ("openapi", "swagger")
_DOC_HINTS = ("doc", "guide", "reference", "tutorial", "markdown", "llms")
_MEDIA_TYPE_KEYS = ("mediaType", "media_type", "mimeType", "mime_type", "contentType", "content_type", "type")
_KIND_KEYS = ("kind", "rel", "category", "role", "format", "type", "name")
_URL_KEYS = ("url", "href", "@id", "uri")


@dataclass(frozen=True)
class AgentFileLink:
    """One link read from an agent-facing file."""

    url: str
    source: str
    title: str | None = None
    description: str | None = None
    media_type: str | None = None


def _origin(url: str) -> str:
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}"


def _absolute_http_url(value: str, base_url: str) -> str | None:
    try:
        absolute = urljoin(base_url, value.strip())
    except ValueError:
        return None
    parsed = urlparse(absolute)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    clean = f"{parsed.scheme}://{parsed.netloc}{parsed.path or '/'}"
    if parsed.query:
        clean += f"?{parsed.query}"
    return clean


def parse_llms_txt(text: str, base_url: str) -> list[AgentFileLink]:
    """Return the markdown links of an llms.txt file, resolved against ``base_url``."""
    links: list[AgentFileLink] = []
    for line in text.splitlines():
        for match in _MD_LINK_RE.finditer(line):
            url = _absolute_http_url(match.group(2), base_url)
            if url is None:
                continue
            title = match.group(1).strip() or None
            description = (match.group(3) or "").strip() or None
            links.append(AgentFileLink(url=url, source="llms.txt", title=title, description=description))
            if len(links) >= MAX_ENTRIES:
                return links
    return links


def _base_media_type(value: object) -> str | None:
    if not isinstance(value, str) or "/" not in value:
        return None
    return value.split(";", 1)[0].strip().casefold() or None


def _entry_media_type(entry: Mapping[str, Any]) -> str | None:
    for key in _MEDIA_TYPE_KEYS:
        media_type = _base_media_type(entry.get(key))
        if media_type:
            return media_type
    return None


def _entry_hints(entry: Mapping[str, Any]) -> str:
    parts = [str(entry.get(key, "")) for key in _KIND_KEYS if isinstance(entry.get(key), str)]
    return " ".join(parts).casefold()


def _classify_catalog_entry(url: str, entry: Mapping[str, Any]) -> str | None:
    """Return ``"doc"``, ``"openapi"``, or None for one catalog entry."""
    media_type = _entry_media_type(entry)
    hints = _entry_hints(entry)
    path = urlparse(url).path.casefold()
    # A declared document type wins: an HTML page about OpenAPI is still a page.
    if media_type in _DOC_MEDIA_TYPES:
        return "doc"
    if (
        (media_type and any(hint in media_type for hint in _OPENAPI_HINTS))
        or any(hint in hints for hint in _OPENAPI_HINTS)
        or any(hint in path for hint in _OPENAPI_HINTS)
    ):
        return "openapi"
    if media_type:
        return None
    if path.endswith(_DOC_EXTENSIONS) or any(hint in hints for hint in _DOC_HINTS):
        return "doc"
    return None


def _iter_catalog_entries(node: object, depth: int = 0) -> Iterator[Mapping[str, Any]]:
    """Yield every mapping in a JSON document that names a URL."""
    if depth > _MAX_CATALOG_DEPTH:
        return
    if isinstance(node, Mapping):
        if any(isinstance(node.get(key), str) for key in _URL_KEYS):
            yield node
        for value in node.values():
            if isinstance(value, (Mapping, list)):
                yield from _iter_catalog_entries(value, depth + 1)
    elif isinstance(node, list):
        for value in node:
            yield from _iter_catalog_entries(value, depth + 1)


def parse_ai_catalog(content: bytes | str, base_url: str) -> tuple[list[AgentFileLink], list[AgentFileLink]]:
    """Parse an ai-catalog.json leniently into ``(doc_links, openapi_links)``.

    Malformed JSON yields two empty lists. Any object carrying ``url``,
    ``href``, ``uri`` or ``@id`` is an entry; its media type (``type``,
    ``mediaType``, ``contentType``, ...) decides whether it is a crawlable
    document (markdown, HTML, plain text, or docs-like without a type) or an
    OpenAPI description, which is recorded separately and never crawled.
    """
    try:
        data = json.loads(content)
    except (ValueError, TypeError, RecursionError):
        logger.debug("ai-catalog.json is not valid JSON")
        return [], []

    docs: list[AgentFileLink] = []
    openapi: list[AgentFileLink] = []
    for entry in _iter_catalog_entries(data):
        raw_url = next((entry[key] for key in _URL_KEYS if isinstance(entry.get(key), str)), None)
        if raw_url is None:
            continue
        url = _absolute_http_url(raw_url, base_url)
        if url is None:
            continue
        kind = _classify_catalog_entry(url, entry)
        if kind is None:
            continue
        title = entry.get("title") or entry.get("name")
        description = entry.get("description")
        link = AgentFileLink(
            url=url,
            source="ai-catalog",
            title=title if isinstance(title, str) else None,
            description=description if isinstance(description, str) else None,
            media_type=_entry_media_type(entry),
        )
        (openapi if kind == "openapi" else docs).append(link)
        if len(docs) + len(openapi) >= MAX_ENTRIES:
            break
    return docs, openapi


class _AlternateLinkParser(HTMLParser):
    """Collect ``<link rel="alternate" type="text/markdown" href>`` targets."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.hrefs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "link":
            return
        values = {name.casefold(): (value or "") for name, value in attrs}
        rels = values.get("rel", "").casefold().split()
        if "alternate" in rels and _base_media_type(values.get("type")) in {
            "text/markdown",
            "text/x-markdown",
        }:
            href = values.get("href", "").strip()
            if href:
                self.hrefs.append(href)

    def handle_endtag(self, tag: str) -> None:
        if tag == "head":
            raise _HeadParsedError


class _HeadParsedError(Exception):
    pass


_LINK_HEADER_PART_RE = re.compile(r"<([^>]*)>((?:\s*;\s*[^,;]+(?:=(?:\"[^\"]*\"|[^,;]*))?)*)")


def _markdown_from_link_header(value: str) -> list[str]:
    hrefs: list[str] = []
    for match in _LINK_HEADER_PART_RE.finditer(value):
        params: dict[str, str] = {}
        for part in match.group(2).split(";"):
            name, _, raw = part.partition("=")
            if name.strip():
                params[name.strip().casefold()] = raw.strip().strip('"')
        rels = params.get("rel", "").casefold().split()
        if "alternate" in rels and _base_media_type(params.get("type")) in {
            "text/markdown",
            "text/x-markdown",
        }:
            hrefs.append(match.group(1).strip())
    return hrefs


def find_markdown_mirror(
    html: bytes | str | None, headers: Mapping[str, str] | None, page_url: str
) -> str | None:
    """Return the same-host markdown mirror a page advertises, as an absolute URL.

    Reads the HTTP ``Link`` header first, then ``<link rel="alternate"
    type="text/markdown">`` in the document head. Off-host targets are
    ignored. Never fetches anything.
    """
    candidates: list[str] = []
    for name, value in (headers or {}).items():
        if name.casefold() == "link" and isinstance(value, str):
            candidates.extend(_markdown_from_link_header(value))
    if html:
        text = html.decode("utf-8", errors="replace") if isinstance(html, bytes) else html
        parser = _AlternateLinkParser()
        try:
            # The head is enough; cap the scan so huge bodies stay cheap.
            parser.feed(text[:262_144])
            parser.close()
        except _HeadParsedError:
            pass
        except Exception:  # noqa: BLE001 - malformed markup never fails a fetch
            logger.debug("markdown mirror scan failed for %s", page_url, exc_info=True)
        candidates.extend(parser.hrefs)

    page_host = urlparse(page_url).netloc.casefold()
    for candidate in candidates:
        absolute = _absolute_http_url(candidate, page_url)
        if absolute and urlparse(absolute).netloc.casefold() == page_host:
            return absolute
    return None


class AgentFilesDiscoverer:
    """Seed URLs from ``llms.txt`` and ``/.well-known/ai-catalog.json``.

    Attributes after :meth:`discover`:
        links: every in-scope document link that was yielded, with provenance.
        openapi_links: in-scope OpenAPI descriptions named by the catalog
            (recorded only, never yielded or crawled).
        file_status: HTTP status per agent file (None when the request failed).
        complete: False when an agent file exists but could not be read (a
            network error or a 5xx/429), so callers never treat a transient
            failure as "these pages were removed".
    """

    def __init__(
        self,
        http_client: HttpClient,
        url_validator: UrlValidator,
        pattern_filter: PatternFilter | None = None,
        robots_checker: RobotsChecker | None = None,
    ) -> None:
        self._client = http_client
        self._validator = url_validator
        self._filter = pattern_filter
        self._robots = robots_checker
        self._seen = SeenUrlTracker()
        self._domain_filter: DomainFilter | None = None
        self.links: list[AgentFileLink] = []
        self.openapi_links: list[AgentFileLink] = []
        self.file_status: dict[str, int | None] = {}
        # Agent files read and parsed (``"llms.txt"``, ``"ai-catalog"``), even
        # when every link they list was filtered out or already seen.
        self.files_found: set[str] = set()
        self.complete = True

    def _robots_allows(self, url: str) -> bool:
        if self._robots is None:
            return True
        try:
            return bool(self._robots.is_allowed(url))
        except Exception:  # noqa: BLE001 - an unreadable robots state never widens access
            logger.debug("robots check failed for %s", url, exc_info=True)
            return False

    def _accepts(self, url: str) -> bool:
        if self._domain_filter is not None and not self._domain_filter.should_include(url):
            return False
        if not self._validator.is_valid(url):
            return False
        if self._filter is not None and not self._filter.should_include(url):
            return False
        return self._robots_allows(url)

    async def _fetch(self, url: str, max_size: int) -> tuple[bytes, str] | None:
        if not self._validator.is_valid(url) or not self._robots_allows(url):
            self.file_status[url] = None
            return None
        try:
            # The cap goes to the client so an oversized file is refused from its
            # Content-Length or mid-stream, never buffered whole.
            response = await self._client.get(url, timeout=30.0, max_bytes=max_size)
        except ValueError as exc:
            logger.warning("agent file refused for %s: %s", url, exc)
            self.file_status[url] = None
            return None
        except Exception as exc:  # noqa: BLE001 - HttpClient protocol raises unspecified errors; discovery stays best effort
            logger.debug("agent file fetch failed for %s: %s", url, exc)
            self.file_status[url] = None
            self.complete = False
            return None
        self.file_status[url] = response.status_code
        if response.status_code != 200:
            if response.status_code >= 500 or response.status_code == 429:
                self.complete = False
            return None
        final_url = response.url if isinstance(response.url, str) and response.url else url
        if self._domain_filter is not None and not self._domain_filter.should_include(final_url):
            logger.debug("agent file %s redirected off the crawl host", url)
            return None
        if len(response.content) > max_size:
            logger.warning("agent file too large (%d bytes): %s", len(response.content), url)
            return None
        return response.content, (response.content_type or "").casefold()

    async def _llms_txt_links(self, origin: str) -> list[AgentFileLink]:
        url = origin + LLMS_TXT_PATH
        fetched = await self._fetch(url, MAX_LLMS_TXT_SIZE)
        if fetched is None:
            return []
        content, content_type = fetched
        # A site answering every path with its HTML shell is not an llms.txt.
        if "html" in content_type or content.lstrip()[:1] == b"<":
            return []
        self.files_found.add("llms.txt")
        return parse_llms_txt(content.decode("utf-8", errors="replace"), url)

    async def _catalog_links(self, origin: str) -> list[AgentFileLink]:
        url = origin + AI_CATALOG_PATH
        fetched = await self._fetch(url, MAX_AI_CATALOG_SIZE)
        if fetched is None:
            return []
        content, content_type = fetched
        if "html" in content_type:
            return []
        try:
            parsed = json.loads(content)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            self.files_found.add("ai-catalog")
        docs, openapi = parse_ai_catalog(content, url)
        for link in openapi:
            if self._domain_filter is None or self._domain_filter.should_include(link.url):
                self.openapi_links.append(link)
        return docs

    async def discover(self, start_url: str, *, max_urls: int | None = None) -> AsyncIterator[str]:
        """Yield in-scope document URLs listed by the site's agent files."""
        self._seen.clear()
        self.links = []
        self.openapi_links = []
        self.file_status = {}
        self.files_found = set()
        self.complete = True
        if max_urls is not None and max_urls <= 0:
            return
        self._domain_filter = DomainFilter(start_url, allow_subdomains=False)
        origin = _origin(start_url)
        if not urlparse(origin).netloc:
            return

        count = 0
        for loader in (self._llms_txt_links, self._catalog_links):
            for link in await loader(origin):
                # Other llms files (llms-full.txt) are bundles, not pages.
                if _LLMS_FILE_RE.search(urlparse(link.url).path):
                    continue
                if not self._accepts(link.url) or not self._seen.add(link.url):
                    continue
                self.links.append(link)
                yield link.url
                count += 1
                if max_urls is not None and count >= max_urls:
                    return
