"""Caching, durable crawl frontier, and streaming deduplication."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .._lazy import lazy_exports

_LAZY_EXPORTS = {
    **{name: (".frontier", name) for name in ("FrontierEntry", "FrontierState", "FrontierStore")},
    **{
        name: (".manager", name)
        for name in ("DEFAULT_TTL_DAYS", "CacheManager", "CacheState", "ManifestEntry")
    },
    "StreamingDeduplicator": (".streaming_dedup", "StreamingDeduplicator"),
}

__all__ = [
    "CacheManager",
    "CacheState",
    "ManifestEntry",
    "FrontierEntry",
    "FrontierState",
    "FrontierStore",
    "StreamingDeduplicator",
    "DEFAULT_TTL_DAYS",
]


__getattr__, __dir__ = lazy_exports(__name__, globals(), _LAZY_EXPORTS, __all__)


if TYPE_CHECKING:
    from .frontier import FrontierEntry, FrontierState, FrontierStore
    from .manager import DEFAULT_TTL_DAYS, CacheManager, CacheState, ManifestEntry
    from .streaming_dedup import StreamingDeduplicator


assert set(_LAZY_EXPORTS) == set(__all__)
