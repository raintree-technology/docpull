"""URL discovery, filtering, and crawling."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .._lazy import lazy_exports

_LAZY_EXPORTS = {
    "AgentFilesDiscoverer": (".agent_files", "AgentFilesDiscoverer"),
    "CompositeDiscoverer": (".composite", "CompositeDiscoverer"),
    "LinkCrawler": (".crawler", "LinkCrawler"),
    **{
        name: (".filters", name)
        for name in ("CompositeFilter", "DomainFilter", "PatternFilter", "SeenUrlTracker", "normalize_url")
    },
    **{
        name: (".link_extractors", name)
        for name in ("EnhancedLinkExtractor", "LinkExtractor", "StaticLinkExtractor")
    },
    **{name: (".protocols", name) for name in ("UrlDiscoverer", "UrlFilter")},
    "SitemapDiscoverer": (".sitemap", "SitemapDiscoverer"),
}

__all__ = [
    "AgentFilesDiscoverer",
    "UrlDiscoverer",
    "UrlFilter",
    "LinkExtractor",
    "CompositeDiscoverer",
    "LinkCrawler",
    "SitemapDiscoverer",
    "StaticLinkExtractor",
    "EnhancedLinkExtractor",
    "CompositeFilter",
    "DomainFilter",
    "PatternFilter",
    "SeenUrlTracker",
    "normalize_url",
]


__getattr__, __dir__ = lazy_exports(__name__, globals(), _LAZY_EXPORTS, __all__)


if TYPE_CHECKING:
    from .agent_files import AgentFilesDiscoverer
    from .composite import CompositeDiscoverer
    from .crawler import LinkCrawler
    from .filters import CompositeFilter, DomainFilter, PatternFilter, SeenUrlTracker, normalize_url
    from .link_extractors import EnhancedLinkExtractor, LinkExtractor, StaticLinkExtractor
    from .protocols import UrlDiscoverer, UrlFilter
    from .sitemap import SitemapDiscoverer


assert set(_LAZY_EXPORTS) == set(__all__)
