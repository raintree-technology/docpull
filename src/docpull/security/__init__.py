"""Security validation, robots policy, and safe download controls."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .._lazy import lazy_exports

_LAZY_EXPORTS = {
    **{name: (".download_policy", name) for name in ("SafeDownloadPolicy", "UnsafeDownloadError")},
    **{name: (".injection", name) for name in ("InjectionScreenResult", "InjectionSpan", "screen_text")},
    **{
        name: (".optout", name)
        for name in ("OptOutDecision", "evaluate_optout", "parse_robots_meta", "parse_x_robots_tag")
    },
    "RobotsChecker": (".robots", "RobotsChecker"),
    **{name: (".url_validator", name) for name in ("UrlValidationResult", "UrlValidator")},
}
__all__ = [
    "InjectionScreenResult",
    "InjectionSpan",
    "OptOutDecision",
    "RobotsChecker",
    "SafeDownloadPolicy",
    "UnsafeDownloadError",
    "UrlValidationResult",
    "UrlValidator",
    "evaluate_optout",
    "parse_robots_meta",
    "parse_x_robots_tag",
    "screen_text",
]


__getattr__, __dir__ = lazy_exports(__name__, globals(), _LAZY_EXPORTS, __all__)


if TYPE_CHECKING:
    from .download_policy import SafeDownloadPolicy, UnsafeDownloadError
    from .injection import InjectionScreenResult, InjectionSpan, screen_text
    from .optout import OptOutDecision, evaluate_optout, parse_robots_meta, parse_x_robots_tag
    from .robots import RobotsChecker
    from .url_validator import UrlValidationResult, UrlValidator


assert set(_LAZY_EXPORTS) == set(__all__)
