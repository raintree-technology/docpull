"""Soft-404 detection: pages that answer 200 for content that does not exist.

Once per host, and only after a crawl has fetched a second HTML page from
that host, the detector requests a random path that cannot exist
(``/docpull-probe-<hex>``) through the same guarded HTTP client, after a
robots.txt check. A real 404/410 settles it: nothing more happens for that
host. When the probe answers 200 with HTML, later 200 pages from the host
with the same visible words and inline script data as the probe (apart from
an echoed request path) are soft 404s. A probe that is a client-rendered shell
classifies nothing, so render fallback still sees those pages.

Fingerprints never touch saved output, so content hashes stay unchanged.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from ...conversion.special_cases import looks_like_spa
from ...http.protocols import HttpClient, HttpResponse

logger = logging.getLogger(__name__)

PROBE_PREFIX = "/docpull-probe-"
# A probe page with an external script and fewer visible words than this is a
# client-rendered shell: real pages serve it too, so it says nothing about 404s.
SHELL_MAX_WORDS = 10
_MAX_FINGERPRINT_BYTES = 2 * 1024 * 1024
_WS_RE = re.compile(r"\s+")
_PUNCT_RE = re.compile(r"[^\w\s]+")
_HTML_MEDIA_TYPES = frozenset({"text/html", "application/xhtml+xml"})


@dataclass(frozen=True)
class PageFingerprint:
    """A layout-insensitive summary of one HTML response."""

    html_hash: str
    text_hash: str
    script_hash: str
    word_count: int
    external_scripts: int


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", errors="replace")).hexdigest()


def _words(text: str) -> list[str]:
    return _PUNCT_RE.sub(" ", text.casefold()).split()


def _strip_phrase(words: list[str], phrase: list[str]) -> list[str]:
    if not phrase:
        return words
    out: list[str] = []
    i = 0
    size = len(phrase)
    while i < len(words):
        if words[i : i + size] == phrase:
            i += size
        else:
            out.append(words[i])
            i += 1
    return out


def fingerprint_html(html: bytes, path: str = "") -> PageFingerprint:
    """Fingerprint HTML by its visible words, inline script data, and whole body.

    Words of ``path`` (the whole path, then its last segment) are removed from
    the text, so a not-found page that echoes the requested path still matches.
    """
    raw = html[:_MAX_FINGERPRINT_BYTES].decode("utf-8", errors="replace")
    html_hash = _sha(_WS_RE.sub(" ", raw).strip())
    soup = BeautifulSoup(raw, "html.parser")
    # Inline script payloads (__NEXT_DATA__, JSON-LD, hydration state) carry
    # the real content of many server-rendered sites, so they must match too.
    scripts = [
        _WS_RE.sub(" ", tag.get_text()).strip() for tag in soup.find_all("script") if not tag.get("src")
    ]
    external = len(soup.find_all("script", src=True))
    for tag in soup(["script", "style", "noscript", "template"]):
        tag.decompose()
    words = _words(soup.get_text(" "))
    word_count = len(words)
    segments = [part for part in path.split("/") if part]
    words = _strip_phrase(words, _words(" ".join(segments)))
    if segments:
        words = _strip_phrase(words, _words(segments[-1]))
    return PageFingerprint(
        html_hash=html_hash,
        text_hash=_sha(" ".join(words)),
        script_hash=_sha("\n".join(script for script in scripts if script)),
        word_count=word_count,
        external_scripts=external,
    )


def is_near_duplicate(page: PageFingerprint, probe: PageFingerprint) -> bool:
    """True when ``page`` is the same document as ``probe``, apart from the echoed path.

    Precision first: visible words (case and punctuation aside) and inline
    script data must match exactly. A page that differs from the not-found
    page by even one short line of text is kept.
    """
    if page.html_hash == probe.html_hash:
        return True
    return page.script_hash == probe.script_hash and page.text_hash == probe.text_hash


def _is_script_shell(fingerprint: PageFingerprint) -> bool:
    return fingerprint.external_scripts > 0 and fingerprint.word_count < SHELL_MAX_WORDS


def _is_html_200(response: HttpResponse) -> bool:
    media_type = (response.content_type or "").split(";", 1)[0].strip().casefold()
    return response.status_code == 200 and media_type in _HTML_MEDIA_TYPES


def _is_root(path: str) -> bool:
    return path in {"", "/"}


def _segments(path: str) -> int:
    return len([part for part in path.split("/") if part])


@dataclass
class HostProbe:
    """Per-host probe outcome."""

    outcome: str = "pending"
    status: int | None = None
    fingerprint: PageFingerprint | None = None
    matched: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)


class Soft404Detector:
    """Classify 200 responses that are really "not found" pages.

    Outcomes per host: ``real_404`` (probe got 404/410, nothing more is done),
    ``soft_404`` (probe got a 200 HTML page; matching pages are soft 404s),
    ``spa_shell`` (probe got a JS-only shell; left to render/SPA handling),
    ``other`` (any other status or content type), ``robots_disallowed`` and
    ``failed`` (no probe was made or it errored; nothing is classified).
    """

    def __init__(
        self,
        http_client: HttpClient,
        robots_allowed: Callable[[str], bool] | None,
        *,
        token_factory: Callable[[], str] | None = None,
    ) -> None:
        self._client = http_client
        self._robots_allowed = robots_allowed
        self._token_factory = token_factory or (lambda: secrets.token_hex(8))
        self._pages_seen: dict[str, int] = {}
        self._root_fingerprints: dict[str, PageFingerprint] = {}
        self.probes: dict[str, HostProbe] = {}

    def probe_counts(self) -> dict[str, int]:
        """Return ``{outcome: host count}`` plus ``pages_matched`` for run stats."""
        counts: dict[str, int] = {}
        for probe in self.probes.values():
            counts[probe.outcome] = counts.get(probe.outcome, 0) + 1
        counts["pages_matched"] = sum(probe.matched for probe in self.probes.values())
        return counts

    def summary(self) -> dict[str, dict[str, object]]:
        """Return the per-host probe outcomes."""
        return {
            host: {"outcome": probe.outcome, "status": probe.status, "matched": probe.matched}
            for host, probe in self.probes.items()
        }

    async def _run_probe(self, scheme: str, host: str, probe: HostProbe) -> None:
        probe_url = f"{scheme}://{host}{PROBE_PREFIX}{self._token_factory()}"
        try:
            allowed = self._robots_allowed is not None and bool(self._robots_allowed(probe_url))
        except Exception:  # noqa: BLE001 - unreadable robots never widens access
            logger.debug("robots check failed for soft-404 probe %s", probe_url, exc_info=True)
            allowed = False
        if not allowed:
            probe.outcome = "robots_disallowed"
            return
        try:
            response = await self._client.get(probe_url, timeout=30.0)
        except Exception as exc:  # noqa: BLE001 - HttpClient protocol raises unspecified errors; a failed probe only disables detection
            status = getattr(exc, "status", None)
            probe.status = status if isinstance(status, int) else None
            probe.outcome = "real_404" if probe.status in {404, 410} else "failed"
            logger.debug("soft-404 probe failed for %s: %s", host, exc)
            return
        probe.status = response.status_code
        if response.status_code in {404, 410}:
            probe.outcome = "real_404"
        elif not _is_html_200(response):
            probe.outcome = "other"
        else:
            fingerprint = fingerprint_html(response.content, urlparse(probe_url).path)
            if looks_like_spa(response.content) or _is_script_shell(fingerprint):
                probe.outcome = "spa_shell"
            else:
                probe.outcome = "soft_404"
                probe.fingerprint = fingerprint
        logger.debug("soft-404 probe for %s: %s (HTTP %s)", host, probe.outcome, probe.status)

    async def check(self, url: str, response: HttpResponse) -> str | None:
        """Return a skip message when ``response`` is a soft 404, else None."""
        if not _is_html_200(response) or self._robots_allowed is None:
            return None
        requested = urlparse(url)
        host = requested.netloc.casefold()
        if not host:
            return None
        final_url = response.url if isinstance(response.url, str) and response.url else url
        final = urlparse(final_url)
        self._pages_seen[host] = self._pages_seen.get(host, 0) + 1

        if _is_root(requested.path):
            # The site root is never a soft 404; remember it for redirect checks.
            if host not in self._root_fingerprints and final.netloc.casefold() == host:
                self._root_fingerprints[host] = fingerprint_html(response.content)
            return None

        root_fingerprint = self._root_fingerprints.get(host)
        if (
            root_fingerprint is not None
            and final.netloc.casefold() == host
            and _is_root(final.path)
            and _segments(requested.path) >= 2
            and is_near_duplicate(fingerprint_html(response.content, requested.path), root_fingerprint)
        ):
            return "Soft 404 (deep path redirected to the site root)"

        probe = self.probes.get(host)
        if probe is None:
            # One page from a host is not a crawl of it: probe on the second.
            if self._pages_seen[host] < 2:
                return None
            probe = self.probes.setdefault(host, HostProbe())
        async with probe.lock:
            if probe.outcome == "pending":
                await self._run_probe(requested.scheme or "https", requested.netloc, probe)
        if probe.outcome != "soft_404" or probe.fingerprint is None:
            return None
        if not is_near_duplicate(fingerprint_html(response.content, requested.path), probe.fingerprint):
            return None
        probe.matched += 1
        return f"Soft 404 (HTTP 200 matches the not-found page for {host})"
