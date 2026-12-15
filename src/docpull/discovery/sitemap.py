"""Sitemap-based URL discovery."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

from ..http.protocols import HttpClient
from ..security.robots import RobotsChecker
from ..security.url_validator import UrlValidator
from .filters import DomainFilter, PatternFilter, SeenUrlTracker

if TYPE_CHECKING:
    from .agent_files import AgentFilesDiscoverer

logger = logging.getLogger(__name__)

# Sitemap XML namespace
SITEMAP_NS = {"ns": "http://www.sitemaps.org/schemas/sitemap/0.9"}


def normalize_lastmod(value: str | None) -> str | None:
    """Return a sitemap ``<lastmod>`` as a UTC ISO string, or None if unusable."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).isoformat()


class SitemapDiscoverer:
    """
    Discovers URLs from sitemap.xml and sitemap index files.

    Features:
    - Parses standard sitemap.xml format
    - Handles sitemap index files (recursive discovery)
    - XXE protection via defusedxml
    - Size limits to prevent DoS
    - URL validation and filtering

    Example:
        http_client = AsyncHttpClient(rate_limiter)
        discoverer = SitemapDiscoverer(http_client, url_validator)

        async for url in discoverer.discover("https://example.com"):
            print(f"Found: {url}")
    """

    MAX_SITEMAP_SIZE = 50 * 1024 * 1024  # 50 MB
    MAX_SITEMAP_DEPTH = 5  # Maximum nesting for sitemap indexes

    def __init__(
        self,
        http_client: HttpClient,
        url_validator: UrlValidator,
        pattern_filter: PatternFilter | None = None,
        robots_checker: RobotsChecker | None = None,
        lastmods: dict[str, str] | None = None,
    ):
        """
        Initialize the sitemap discoverer.

        Args:
            http_client: HTTP client for fetching sitemaps
            url_validator: URL validator for security checks
            pattern_filter: Optional pattern filter for URLs
            robots_checker: Optional robots.txt checker for sitemap discovery
            lastmods: Optional dict filled with each URL's normalized ``<lastmod>``
        """
        self._client = http_client
        self._validator = url_validator
        self._filter = pattern_filter
        self._robots = robots_checker
        self._seen = SeenUrlTracker()
        self._seen_sitemaps = SeenUrlTracker()
        self._domain_filter: DomainFilter | None = None
        self.lastmods: dict[str, str] = lastmods if lastmods is not None else {}
        # False once a sitemap we were told about could not be read, so callers
        # never read a partial listing as "these pages were removed".
        self.complete = True
        self.sitemap_found = False
        # True once a sitemap location answered with anything but "not here".
        self._fetch_failed = False
        self._required_sitemaps: set[str] = set()

    def agent_files_discoverer(self) -> AgentFilesDiscoverer:
        """Build an llms.txt / ai-catalog discoverer sharing this one's guards.

        It uses the same HTTP client, URL validator, robots checker and
        include/exclude filter, so agent files never widen what may be fetched.
        """
        from .agent_files import AgentFilesDiscoverer

        return AgentFilesDiscoverer(
            http_client=self._client,
            url_validator=self._validator,
            pattern_filter=self._filter,
            robots_checker=self._robots,
        )

    @property
    def unreadable(self) -> bool:
        """True when the site may have a sitemap that this run could not read."""
        return not self.complete or (self._fetch_failed and not self.sitemap_found)

    def _is_in_scope(self, url: str) -> bool:
        """Keep sitemap discovery aligned with the crawl origin."""
        return self._domain_filter is None or self._domain_filter.should_include(url)

    def _get_sitemaps_from_robots(self, base_url: str) -> list[str]:
        """Get sitemap URLs from robots.txt."""
        if self._robots is None:
            return []

        try:
            sitemaps = self._robots.get_sitemaps(base_url)
            if sitemaps:
                logger.debug(f"Found {len(sitemaps)} sitemaps in robots.txt for {base_url}")
            return sitemaps
        except (OSError, ValueError) as e:
            logger.debug(f"Failed to get sitemaps from robots.txt: {e}")
            return []

    def _guess_sitemap_urls(self, base_url: str) -> list[str]:
        """Guess possible sitemap locations for a URL."""
        parsed = urlparse(base_url)
        base = f"{parsed.scheme}://{parsed.netloc}"

        return [
            f"{base}/sitemap.xml",
            f"{base}/sitemap_index.xml",
            f"{base}/sitemap/sitemap.xml",
            f"{base}/sitemaps/sitemap.xml",
        ]

    async def _fetch_sitemap(self, url: str) -> bytes | None:
        """Fetch sitemap content with size validation."""
        if not self._is_in_scope(url):
            logger.debug(f"Sitemap URL outside crawl scope: {url}")
            return None

        if not self._validator.is_valid(url):
            logger.debug(f"Sitemap URL validation failed: {url}")
            return None

        try:
            response = await self._client.get(url, timeout=30.0)

            if response.status_code != 200:
                logger.debug(f"Sitemap returned status {response.status_code}: {url}")
                self._fetch_failed = self._fetch_failed or response.status_code not in (404, 410)
                return None

            if len(response.content) > self.MAX_SITEMAP_SIZE:
                logger.warning(f"Sitemap too large ({len(response.content)} bytes): {url}")
                self._fetch_failed = True
                return None

            return response.content

        except Exception as e:  # noqa: BLE001 - HttpClient protocol raises unspecified errors; marks the sitemap unreadable
            logger.debug(f"Failed to fetch sitemap {url}: {e}")
            self._fetch_failed = True
            return None

    def _parse_sitemap(self, content: bytes) -> tuple[list[str], list[str]]:
        """Parse sitemap XML content."""
        page_urls: list[str] = []
        sitemap_urls: list[str] = []

        try:
            root = ElementTree.fromstring(content)
        except (ElementTree.ParseError, DefusedXmlException) as e:
            logger.warning(f"Failed to parse sitemap XML: {e}")
            return page_urls, sitemap_urls

        # Try with namespace first, then without
        for use_ns in [True, False]:
            ns = SITEMAP_NS if use_ns else {}
            prefix = "ns:" if use_ns else ""

            for url_elem in root.findall(f".//{prefix}url", ns):
                loc = url_elem.find(f"{prefix}loc", ns)
                if loc is None or not loc.text:
                    continue
                page_url = loc.text.strip()
                page_urls.append(page_url)
                lastmod_elem = url_elem.find(f"{prefix}lastmod", ns)
                lastmod = normalize_lastmod(lastmod_elem.text if lastmod_elem is not None else None)
                if lastmod:
                    self.lastmods[page_url] = lastmod

            for sitemap_elem in root.findall(f".//{prefix}sitemap/{prefix}loc", ns):
                if sitemap_elem.text:
                    sitemap_urls.append(sitemap_elem.text.strip())

            if page_urls or sitemap_urls:
                break

        return page_urls, sitemap_urls

    async def _discover_from_sitemap(
        self,
        sitemap_url: str,
        depth: int = 0,
        max_urls: int | None = None,
    ) -> AsyncIterator[str]:
        """Recursively discover URLs from a sitemap."""
        if depth > self.MAX_SITEMAP_DEPTH:
            logger.warning(f"Max sitemap depth exceeded at {sitemap_url}")
            return

        # A sitemap index may point back at itself or at siblings; fetch each sitemap once.
        if not self._seen_sitemaps.add(sitemap_url):
            return

        required = depth > 0 or sitemap_url in self._required_sitemaps
        content = await self._fetch_sitemap(sitemap_url)
        if content is None:
            if required:
                self.complete = False
            return

        page_urls, nested_sitemaps = self._parse_sitemap(content)
        if not page_urls and not nested_sitemaps:
            self.complete = False
        else:
            self.sitemap_found = True

        logger.debug(f"Sitemap {sitemap_url}: {len(page_urls)} URLs, {len(nested_sitemaps)} nested sitemaps")

        count = 0
        for url in page_urls:
            if max_urls is not None and count >= max_urls:
                return

            if not self._validator.is_valid(url):
                continue

            if not self._is_in_scope(url):
                logger.debug(f"Ignoring off-origin sitemap URL: {url}")
                continue

            if self._filter and not self._filter.should_include(url):
                continue

            if not self._seen.add(url):
                continue

            yield url
            count += 1

        remaining = max_urls - count if max_urls is not None else None
        for nested_url in nested_sitemaps:
            if remaining is not None and remaining <= 0:
                return

            if not self._is_in_scope(nested_url):
                logger.debug(f"Ignoring off-origin nested sitemap: {nested_url}")
                continue

            async for url in self._discover_from_sitemap(nested_url, depth + 1, remaining):
                yield url
                if remaining is not None:
                    remaining -= 1
                    if remaining <= 0:
                        return

    async def discover(
        self,
        start_url: str,
        *,
        max_urls: int | None = None,
    ) -> AsyncIterator[str]:
        """
        Discover URLs from sitemap for a website.

        Tries common sitemap locations if not provided directly.

        Args:
            start_url: The base URL or direct sitemap URL
            max_urls: Maximum number of URLs to discover

        Yields:
            Discovered URLs
        """
        self._seen.clear()
        self._seen_sitemaps.clear()
        self._domain_filter = DomainFilter(start_url, allow_subdomains=False)
        self.lastmods.clear()
        self.complete = True
        # A readable sitemap listed URLs or child sitemaps, even if filters dropped them all.
        self.sitemap_found = False
        self._fetch_failed = False
        self._required_sitemaps = set()

        # If URL looks like a sitemap, use it directly
        if start_url.endswith(".xml"):
            self._required_sitemaps = {start_url}
            async for url in self._discover_from_sitemap(start_url, max_urls=max_urls):
                yield url
            return

        # Try robots.txt first (authoritative source)
        sitemap_urls = self._get_sitemaps_from_robots(start_url)
        self._required_sitemaps = set(sitemap_urls)

        # Fall back to guessing common locations
        if not sitemap_urls:
            sitemap_urls = self._guess_sitemap_urls(start_url)

        count = 0
        for sitemap_url in sitemap_urls:
            remaining = max_urls - count if max_urls is not None else None

            async for url in self._discover_from_sitemap(sitemap_url, max_urls=remaining):
                yield url
                count += 1

                if max_urls is not None and count >= max_urls:
                    return

        if count == 0:
            logger.info(f"No sitemap found for {start_url}")
