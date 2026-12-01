"""HTTP client protocols, transport, and rate limiting."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .._lazy import lazy_exports

_LAZY_EXPORTS = {
    "AsyncHttpClient": (".client", "AsyncHttpClient"),
    "HttpClient": (".protocols", "HttpClient"),
    "HttpResponse": (".protocols", "HttpResponse"),
    "AdaptiveRateLimiter": (".rate_limiter", "AdaptiveRateLimiter"),
    "PerHostRateLimiter": (".rate_limiter", "PerHostRateLimiter"),
}

__all__ = [
    "AdaptiveRateLimiter",
    "AsyncHttpClient",
    "HttpClient",
    "HttpResponse",
    "PerHostRateLimiter",
]


__getattr__, __dir__ = lazy_exports(__name__, globals(), _LAZY_EXPORTS, __all__)


if TYPE_CHECKING:
    from .client import AsyncHttpClient
    from .protocols import HttpClient, HttpResponse
    from .rate_limiter import AdaptiveRateLimiter, PerHostRateLimiter


assert set(_LAZY_EXPORTS) == set(__all__)
