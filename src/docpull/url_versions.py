"""Infer a documentation version from a page URL or its ``<meta>`` tags.

The result feeds ``metadata.version``, which ``docpull query --version`` and the
MCP ``context_query`` tool match exactly. Inference is deliberately conservative:
a wrong version hides passages from version-filtered queries, while a missing
version only means the page is unversioned.
"""

from __future__ import annotations

import re
from urllib.parse import unquote, urlparse

__all__ = ["infer_version", "infer_version_detail"]

_META_SCAN_BYTES = 64 * 1024

# Segments that name a moving alias rather than a version. A URL carrying one is
# treated as unversioned even if another segment looks like a version.
_ALIAS_SEGMENTS = frozenset({"stable", "latest", "current", "dev", "development", "master", "main", "next"})

# Segments after which a bare number is read as a version.
_DOCS_SEGMENTS = frozenset(
    {
        "doc",
        "docs",
        "documentation",
        "manual",
        "reference",
        "ref",
        "api",
        "guide",
        "guides",
        "handbook",
    }
)

# A bare integer after these is too often a chapter or edition (``/handbook/2/``).
_INTEGER_DOCS_SEGMENTS = _DOCS_SEGMENTS - {"guide", "guides", "handbook"}
# A dotted version right after ``/version/`` or ``/versions/`` (pandas, Quarkus archives).
_VERSION_SEGMENTS = frozenset({"version", "versions"})
# Release notes, changelogs, blogs and tags describe a release; they are not docs for it.
# Segments after one of these are never read as a version.
_RELEASE_SEGMENTS = frozenset(
    {
        "announcements",
        "blog",
        "blogs",
        "changelog",
        "changelogs",
        "news",
        "release",
        "release-notes",
        "releasenotes",
        "releaselog",
        "releases",
        "relnotes",
        "tag",
        "tags",
        "whats-new",
        "whatsnew",
    }
)

_LANGUAGE_RE = re.compile(r"^[a-z]{2}(?:[-_][a-z]{2,4})?$", re.IGNORECASE)
# ``v2``, ``v2.1``, ``v1.4.x``: an explicit prefix, so it counts anywhere in the path.
_PREFIXED_RE = re.compile(r"^[vV](\d{1,3}(?:\.\d{1,4}){0,2}(?:\.[xX])?)$")
# ``3.1``, ``2.x``, ``5.0``: only near a docs or language segment.
_DOTTED_RE = re.compile(r"^(\d{1,3}(?:\.\d{1,4}){1,2}(?:\.[xX])?|\d{1,3}\.[xX])$")
# ``3``: a bare integer, the weakest signal, so at most two digits.
_INTEGER_RE = re.compile(r"^(\d{1,2})$")
# ``pkg@1.4`` or ``@scope/pkg@1.4.2``.
_AT_RE = re.compile(r"^[^@]*@[vV]?(\d{1,3}(?:\.\d{1,4}){0,2}(?:\.[xX])?)$")
_YEAR_RE = re.compile(r"^(?:19|20)\d{2}$")

_META_RE = re.compile(r"<meta\b[^>]*>", re.IGNORECASE)
_ATTR_RE = re.compile(r"""([a-zA-Z_:][-a-zA-Z0-9_:.]*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))""")
_META_VALUE_RE = re.compile(
    r"^[vV]?(\d{1,3}(?:\.\d{1,4}){0,3}(?:\.[xX])?"  # numeric core
    r"(?:[-+][0-9A-Za-z][0-9A-Za-z.-]{0,30})?)$"  # optional pre-release or build suffix
)
_DOCUSAURUS_TAG_RE = re.compile(r"^docs-[^-\s]+-(.+)$")
# Lower number wins: the Algolia DocSearch version is the most specific signal.
_META_PRIORITY = {"docsearch:version": 0, "docsearch:docusaurus_tag": 1, "version": 2}
_META_RULES = {
    "docsearch:version": "meta.docsearch_version",
    "docsearch:docusaurus_tag": "meta.docusaurus_tag",
    "version": "meta.version",
}


def infer_version(url: str, html: str | bytes | None = None) -> tuple[str, str] | None:
    """Return ``(version, source)`` for a page, or ``None`` when it is unversioned.

    ``source`` is ``"meta"`` when a version meta tag supplied it and ``"url"``
    when the URL path did. Meta wins over the URL. Only the path is inspected,
    never the query string or fragment. A leading ``v`` is dropped so ``/v2/``
    and ``<meta name="docsearch:version" content="2">`` agree.
    """
    detail = infer_version_detail(url, html)
    if detail is None:
        return None
    return detail["version"], detail["source"]


def infer_version_detail(url: str, html: str | bytes | None = None) -> dict[str, str] | None:
    """Like :func:`infer_version`, plus the ``rule`` that fired.

    Returns ``{"version", "source", "rule"}`` or ``None``. Rules are stable IDs:
    ``meta.docsearch_version``, ``meta.docusaurus_tag``, ``meta.version``,
    ``url.prefixed_v``, ``url.at_segment``, ``url.after_docs``,
    ``url.after_language``, ``url.after_version``, ``url.docs_host``,
    ``url.docs_host_product`` and ``url.docs_product``.
    """
    if html:
        found = _meta_version(html)
        if found:
            return {"version": found[0], "source": "meta", "rule": found[1]}
    found = _url_version(url)
    if found:
        return {"version": found[0], "source": "url", "rule": found[1]}
    return None


def _meta_version(html: str | bytes) -> tuple[str, str] | None:
    head = html[:_META_SCAN_BYTES]
    text = head.decode("utf-8", "replace") if isinstance(head, bytes) else head
    best: tuple[int, str, str] | None = None
    for tag in _META_RE.findall(text):
        attrs = {
            match.group(1).lower(): next(group for group in match.groups()[1:] if group is not None)
            for match in _ATTR_RE.finditer(tag)
        }
        name = (attrs.get("name") or attrs.get("property") or "").strip().lower()
        priority = _META_PRIORITY.get(name)
        if priority is None or (best is not None and best[0] <= priority):
            continue
        content = attrs.get("content", "").strip()
        if name == "docsearch:docusaurus_tag":
            match = _DOCUSAURUS_TAG_RE.match(content)
            content = match.group(1) if match else ""
        version = _clean_meta_value(content)
        if version:
            best = (priority, version, _META_RULES[name])
    return (best[1], best[2]) if best else None


def _clean_meta_value(content: str) -> str | None:
    # DocSearch allows a comma-separated list; the first concrete version wins.
    for part in content.split(","):
        value = part.strip()
        if not value or value.lower() in _ALIAS_SEGMENTS:
            continue
        match = _META_VALUE_RE.match(value)
        if match:
            return match.group(1)
    return None


def _url_version(url: str) -> tuple[str, str] | None:
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    segments = [unquote(part) for part in parsed.path.split("/") if part]
    if any(segment.lower() in _ALIAS_SEGMENTS for segment in segments):
        return None
    host = (parsed.hostname or "").lower()
    docs_host = host.startswith(("docs.", "doc.", "documentation."))
    for index, segment in enumerate(segments):
        if segment.lower() in _RELEASE_SEGMENTS:
            return None
        prefixed = _PREFIXED_RE.match(segment)
        if prefixed:
            return prefixed.group(1).lower(), "url.prefixed_v"
        at = _AT_RE.match(segment)
        if at:
            return at.group(1).lower(), "url.at_segment"
        dotted = _DOTTED_RE.match(segment)
        bare = dotted or _INTEGER_RE.match(segment)
        if not bare or _date_context(segments, index):
            continue
        rule = _near_docs(segments, index, docs_host, bool(dotted))
        if rule is None:
            continue
        value = bare.group(1).lower()
        if len(value) > 1 and value.startswith("0") and value[1].isdigit():
            continue  # ``05`` reads as a month or day, not a version
        return value, rule
    return None


def _near_docs(segments: list[str], index: int, docs_host: bool, dotted: bool) -> str | None:
    """The rule that makes a bare number at ``index`` a version, or ``None``."""
    if index == 0:
        return "url.docs_host" if docs_host else None
    previous = segments[index - 1].lower()
    if previous in (_DOCS_SEGMENTS if dotted else _INTEGER_DOCS_SEGMENTS):
        return "url.after_docs"
    # ``/en/5.0/`` only at the root or right after a docs segment: ``/users/id/12`` is an ID.
    if _LANGUAGE_RE.match(previous) and (index == 1 or segments[index - 2].lower() in _DOCS_SEGMENTS):
        return "url.after_language"
    if dotted and previous in _VERSION_SEGMENTS:
        return "url.after_version"
    # ``docs.example.com/<product>/4.15/``: one product segment on a docs host.
    if dotted and docs_host and index == 1 and not previous.isdigit():
        return "url.docs_host_product"
    # ``/docs/<product>/3.1/``: one product segment between docs and the version.
    # Only for dotted versions; ``/docs/articles/12/`` is more likely an ID.
    if dotted and index >= 2 and segments[index - 2].lower() in _DOCS_SEGMENTS and not previous.isdigit():
        return "url.docs_product"
    return None


def _date_context(segments: list[str], index: int) -> bool:
    """True when a neighbouring segment is a year, as in ``/2024/05/``."""
    neighbours = segments[max(0, index - 1) : index] + segments[index + 1 : index + 2]
    return any(_YEAR_RE.match(neighbour) for neighbour in neighbours)
