"""Markdown heading paths for character offsets.

Shared by ``docpull query`` (``heading_path`` on citations and ranking) and
``docpull impact`` (which section a stale citation sat in). ATX headings only
(``#`` to ``######``); lines inside fenced code blocks are never headings.
"""

from __future__ import annotations

import bisect
import re
from dataclasses import dataclass

_HEADING_RE = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$")
_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


@dataclass(frozen=True)
class HeadingIndex:
    """Heading offsets of one document, for repeated ``path_at`` lookups."""

    offsets: tuple[int, ...]
    paths: tuple[tuple[str, ...], ...]

    def path_at(self, offset: int) -> list[str]:
        """Headings enclosing ``offset``, outermost first (a heading line encloses itself)."""
        position = bisect.bisect_right(self.offsets, offset) - 1
        return list(self.paths[position]) if position >= 0 else []


def heading_index(content: str) -> HeadingIndex:
    offsets: list[int] = []
    paths: list[tuple[str, ...]] = []
    stack: list[tuple[int, str]] = []
    fence = ""
    offset = 0
    for line in content.splitlines(keepends=True):
        stripped = line.rstrip("\r\n")
        marker = _FENCE_RE.match(stripped)
        if fence:
            if marker and marker.group(1)[0] == fence[0] and len(marker.group(1)) >= len(fence):
                fence = ""
        elif marker:
            fence = marker.group(1)
        else:
            match = _HEADING_RE.match(stripped)
            if match:
                level = len(match.group(1))
                while stack and stack[-1][0] >= level:
                    stack.pop()
                stack.append((level, match.group(2).strip()))
                offsets.append(offset)
                paths.append(tuple(title for _, title in stack))
        offset += len(line)
    return HeadingIndex(tuple(offsets), tuple(paths))


def heading_path_at(content: str, offset: int) -> list[str]:
    """One-off lookup; build a ``heading_index`` when resolving many offsets."""
    return heading_index(content).path_at(offset)


__all__ = ["HeadingIndex", "heading_index", "heading_path_at"]
