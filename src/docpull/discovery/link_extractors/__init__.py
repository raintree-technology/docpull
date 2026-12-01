"""Link extraction strategies for URL discovery."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..._lazy import lazy_exports

_LAZY_EXPORTS = {
    "EnhancedLinkExtractor": (".enhanced", "EnhancedLinkExtractor"),
    "LinkExtractor": (".protocols", "LinkExtractor"),
    "StaticLinkExtractor": (".static", "StaticLinkExtractor"),
}
__all__ = ["LinkExtractor", "StaticLinkExtractor", "EnhancedLinkExtractor"]


__getattr__, __dir__ = lazy_exports(__name__, globals(), _LAZY_EXPORTS, __all__)


if TYPE_CHECKING:
    from .enhanced import EnhancedLinkExtractor
    from .protocols import LinkExtractor
    from .static import StaticLinkExtractor


assert set(_LAZY_EXPORTS) == set(__all__)
