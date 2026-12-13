"""Composite URL discovery combining multiple strategies."""

import logging
from collections.abc import AsyncIterator

from .agent_files import AgentFilesDiscoverer
from .crawler import LinkCrawler
from .filters import SeenUrlTracker
from .sitemap import SitemapDiscoverer

logger = logging.getLogger(__name__)


class CompositeDiscoverer:
    """
    Combines sitemap and crawling discovery strategies.

    Tries sitemap first (faster, more complete), then falls back to
    link crawling if sitemap yields insufficient results.

    Features:
    - Automatic deduplication across strategies
    - Configurable minimum URLs before fallback
    - Respects max_urls limit across all strategies

    Example:
        discoverer = CompositeDiscoverer(
            sitemap_discoverer=sitemap,
            link_crawler=crawler,
            fallback_threshold=10,
        )

        async for url in discoverer.discover("https://docs.example.com"):
            print(f"Found: {url}")
    """

    def __init__(
        self,
        sitemap_discoverer: SitemapDiscoverer,
        link_crawler: LinkCrawler | None = None,
        fallback_threshold: int = 5,
        *,
        agent_files: bool = True,
        agent_files_discoverer: AgentFilesDiscoverer | None = None,
    ):
        """
        Initialize the composite discoverer.

        Args:
            sitemap_discoverer: Sitemap-based discovery
            link_crawler: Optional crawler for fallback (if None, no fallback)
            fallback_threshold: Minimum URLs from sitemap before skipping crawl
            agent_files: Also seed from ``llms.txt`` and
                ``/.well-known/ai-catalog.json`` (``crawl.agent_files``).
            agent_files_discoverer: Explicit agent-file discoverer. When omitted
                and ``agent_files`` is on, one is built from the sitemap
                discoverer's own client, validator, robots checker and filter.
        """
        self._sitemap = sitemap_discoverer
        self._crawler = link_crawler
        self._fallback_threshold = fallback_threshold
        self._agent_files: AgentFilesDiscoverer | None = None
        if agent_files:
            self._agent_files = agent_files_discoverer or (
                sitemap_discoverer.agent_files_discoverer()
                if isinstance(sitemap_discoverer, SitemapDiscoverer)
                else None
            )
        self._seen = SeenUrlTracker()
        # URLs the sitemap phase yielded in the last run (None before a run).
        self.sitemap_url_count: int | None = None
        # True only after a run whose URL list came whole from readable sitemaps.
        self.complete = False

    @property
    def sitemap_unreadable(self) -> bool:
        """True when the last run's URL list may be short because a sitemap failed."""
        return bool(getattr(self._sitemap, "unreadable", False))

    def signals(self) -> dict[str, bool | None]:
        """What the last run learned about the site's discovery files.

        ``None`` means unknown: the phase did not run or the request failed.
        """
        sitemap: bool | None = None
        if self.sitemap_url_count is not None:
            if self.sitemap_url_count > 0 or getattr(self._sitemap, "sitemap_found", False):
                sitemap = True
            elif getattr(self._sitemap, "complete", False):
                sitemap = False  # every location answered and none was a sitemap
        agent = self._agent_files
        if agent is None:
            return {"sitemap_found": sitemap, "llms_txt": None, "ai_catalog": None}
        return {
            "sitemap_found": sitemap,
            "llms_txt": _agent_file_found(agent, "/llms.txt", "llms.txt"),
            "ai_catalog": _agent_file_found(agent, "/ai-catalog.json", "ai-catalog"),
        }

    async def discover(
        self,
        start_url: str,
        *,
        max_urls: int | None = None,
    ) -> AsyncIterator[str]:
        """
        Discover URLs using sitemap with crawl fallback.

        Strategy:
        1. Try sitemap discovery first
        2. If sitemap yields < fallback_threshold URLs, also crawl
        3. Deduplicate across both strategies

        Args:
            start_url: The URL to start discovery from
            max_urls: Maximum number of URLs to discover

        Yields:
            Discovered URLs (deduplicated)
        """
        self._seen.clear()
        self.complete = False
        self.sitemap_url_count = None
        count = 0

        # Phase 1: Sitemap discovery
        logger.debug(f"Starting sitemap discovery for {start_url}")
        sitemap_count = 0
        # Only sitemap URLs under the start URL's path count toward the crawl
        # threshold: a site sitemap listing version roots (/3.11/, /3.12/) must
        # not stop a crawl of /3/library/.
        in_scope_count = 0

        async for url in self._sitemap.discover(start_url, max_urls=max_urls):
            if not self._seen.add(url):
                continue

            yield url
            count += 1
            sitemap_count += 1
            if _under_start_path(url, start_url):
                in_scope_count += 1

            if max_urls is not None and count >= max_urls:
                self.sitemap_url_count = sitemap_count
                logger.info(f"Discovery complete: {count} URLs from sitemap")
                return

        self.sitemap_url_count = sitemap_count
        logger.debug(f"Sitemap discovery yielded {sitemap_count} URLs")
        self.complete = getattr(self._sitemap, "complete", False) and in_scope_count >= max(
            1, self._fallback_threshold
        )

        # Phase 1b: agent-file seeds (llms.txt, ai-catalog.json). Extra seeds
        # only: they never count toward the sitemap threshold, so the decision
        # to crawl is unchanged (under a page cap they do use up pages first).
        # An explicit sitemap URL is the chosen, authoritative URL source, so
        # agent files only seed site and page start URLs.
        if self._agent_files is not None and not start_url.endswith(".xml"):
            remaining = max_urls - count if max_urls is not None else None
            sitemap_found = bool(sitemap_count) or getattr(self._sitemap, "sitemap_found", False)
            async for url in self._agent_files.discover(start_url, max_urls=remaining):
                # llms.txt often links a Markdown mirror of each HTML page; when
                # the sitemap or an earlier seed has the page, the mirror would
                # only be a second copy with a different hash.
                html_form = _html_form(url)
                if html_form is not None and (sitemap_found or html_form in self._seen):
                    continue
                if not self._seen.add(url):
                    continue
                yield url
                count += 1
                if max_urls is not None and count >= max_urls:
                    self.complete = self.complete and self._agent_files.complete
                    logger.info(f"Discovery complete: {count} URLs (sitemap and agent files)")
                    return
            # A listed-but-unreadable agent file makes the URL set partial.
            self.complete = self.complete and self._agent_files.complete

        # Phase 2: Crawl fallback (if enabled and needed)
        if self._crawler is None:
            logger.info(f"Discovery complete: {count} URLs (no crawler configured)")
            return

        if in_scope_count >= self._fallback_threshold:
            logger.info(
                f"Discovery complete: {count} URLs from sitemap "
                f"(above threshold of {self._fallback_threshold})"
            )
            return

        logger.debug(
            f"Sitemap yielded {sitemap_count} URLs (below threshold "
            f"{self._fallback_threshold}), falling back to crawling"
        )

        remaining = max_urls - count if max_urls is not None else None

        async for url in self._crawler.discover(start_url, max_urls=remaining):
            if not self._seen.add(url):
                continue

            yield url
            count += 1

            if max_urls is not None and count >= max_urls:
                break

        logger.info(f"Discovery complete: {count} total URLs")


def _under_start_path(url: str, start_url: str) -> bool:
    from urllib.parse import urlparse

    start = urlparse(start_url)
    if start_url.endswith(".xml"):
        return True  # an explicit sitemap is the chosen URL source
    target = urlparse(url)
    if (target.hostname or "").removeprefix("www.") != (start.hostname or "").removeprefix("www."):
        return False
    base = start.path if start.path.endswith("/") else start.path.rsplit("/", 1)[0] + "/"
    return (target.path or "/").startswith(base or "/")


def _agent_file_found(discoverer: AgentFilesDiscoverer, suffix: str, source: str) -> bool | None:
    """True when the file was read, False on 404/410, else unknown."""
    if source in discoverer.files_found:
        return True
    statuses = [status for url, status in discoverer.file_status.items() if url.endswith(suffix)]
    if statuses and all(status in (404, 410) for status in statuses):
        return False
    return None


def _html_form(url: str) -> str | None:
    """The HTML page a Markdown mirror URL (``/x.md``, ``/x/index.md``) stands for."""
    path_end = len(url.split("?", 1)[0].split("#", 1)[0])
    base = url[:path_end]
    for suffix in ("/index.md", "/index.mdx", ".md", ".mdx"):
        if base.lower().endswith(suffix):
            return base[: -len(suffix)] or None
    return None
