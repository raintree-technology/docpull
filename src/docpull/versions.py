"""Version constraints for package, repo-tag, and registry references.

A small, dependency-free matcher over dotted numeric versions, with the npm
spellings people already write: ``^2``, ``~1.4``, ``>=2,<3``, ``2.x``,
``1.2 || ^3``, ``*``, and ``latest``. Pre-releases (``2.0.0-rc.1``, ``2.0.0b1``)
match only when the constraint names a pre-release itself. Versions that do not
parse are ignored, never matched.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

_VERSION_RE = re.compile(r"^[vV=]?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:\.(\d+))?(?:[-.]?([0-9A-Za-z.\-]*))?$")
_CONSTRAINT_HINT_RE = re.compile(r"[\^~<>=*|,]|(?:^|\.)[xX*](?:\.|$)")

Release = tuple[int, int, int, int]
Key = tuple[Release, bool]


class VersionConstraintError(ValueError):
    """The constraint text is not understood."""


def is_constraint(text: str) -> bool:
    """True when ``text`` reads as a range rather than an exact version or ref."""
    text = text.strip()
    return text in {"*", "latest"} or bool(_CONSTRAINT_HINT_RE.search(text))


def parse_version(text: str) -> Key | None:
    """``(release, is_prerelease)``; build metadata after ``+`` is ignored."""
    match = _VERSION_RE.match(text.strip().split("+", 1)[0])
    if not match:
        return None
    major, minor, patch, extra = (int(part) if part else 0 for part in match.groups()[:4])
    suffix = (match.group(5) or "").lower()
    # PEP 440 post-releases (``1.2.post1``) are final releases, not pre-releases.
    return (major, minor, patch, extra), bool(suffix) and not suffix.startswith("post")


def _release_key(text: str) -> Release | None:
    parsed = parse_version(text)
    return parsed[0] if parsed else None


def _bounds(op: str, raw: str) -> list[tuple[str, Release]]:
    """Turn one clause into ``(comparator, version)`` bounds."""
    text = raw.strip().lstrip("vV")
    pieces = text.split(".")
    wildcard_at = next((i for i, piece in enumerate(pieces) if piece in {"x", "X", "*"}), None)
    if wildcard_at is not None:
        pieces = pieces[:wildcard_at]
        op = op or "~wild"
    given = len([piece for piece in pieces if piece])
    base = _release_key(".".join(pieces) or "0")
    if base is None:
        raise VersionConstraintError(f"Not a version: {raw!r}")
    major, minor, patch, _ = base
    if op in {"", "=", "=="} and given < 3 and wildcard_at is None:
        op = "~wild"  # "2" or "2.1" means that whole release line
    if op == "~wild":
        if given == 0:
            return []
        upper = (major + 1, 0, 0, 0) if given == 1 else (major, minor + 1, 0, 0)
        return [(">=", base), ("<", upper)]
    if op == "^":
        if major > 0 or given == 1:
            upper = (major + 1, 0, 0, 0)
        elif minor > 0 or given == 2:
            upper = (0, minor + 1, 0, 0)
        else:
            upper = (0, 0, patch + 1, 0)
        return [(">=", base), ("<", upper)]
    if op == "~":
        upper = (major + 1, 0, 0, 0) if given == 1 else (major, minor + 1, 0, 0)
        return [(">=", base), ("<", upper)]
    if op == "~=":  # PEP 440 compatible release: drop the last given part
        if given < 2:
            raise VersionConstraintError("~= needs at least two version parts")
        padded = [major, minor, patch, 0][: given - 1] + [0, 0, 0, 0]
        padded[given - 2] += 1
        upper = (padded[0], padded[1], padded[2], padded[3])
        return [(">=", base), ("<", upper)]
    if op in {"", "=", "=="}:
        return [("==", base)]
    return [(op, base)]


_CLAUSE_RE = re.compile(r"(\^|~=|~|>=|<=|>|<|==|=|!=)?\s*([^\s,^~<>=!]+)")


def _names_prerelease(constraint: str) -> bool:
    """True when a clause spells out a pre-release version (``^2.0.0-rc.1``); ``2.x`` does not."""
    for _, raw in _CLAUSE_RE.findall(constraint.replace("||", " ")):
        if any(piece in {"x", "X", "*"} for piece in raw.lstrip("vV").split(".")):
            continue
        parsed = parse_version(raw)
        if parsed is not None and parsed[1]:
            return True
    return False


def _compile(constraint: str) -> list[list[tuple[str, Release]]]:
    text = constraint.strip()
    if not text or text in {"*", "latest"}:
        return [[]]
    alternatives: list[list[tuple[str, Release]]] = []
    for alternative in text.split("||"):
        bounds: list[tuple[str, Release]] = []
        # npm separates AND clauses with spaces, PEP 440 with commas.
        tokens = _CLAUSE_RE.findall(alternative)
        if not tokens:
            raise VersionConstraintError(f"Empty constraint clause in {constraint!r}")
        for op, raw in tokens:
            bounds.extend(_bounds(op, raw))
        alternatives.append(bounds)
    return alternatives


def _satisfies(key: Release, bounds: list[tuple[str, Release]]) -> bool:
    checks = {
        ">=": key.__ge__,
        "<=": key.__le__,
        ">": key.__gt__,
        "<": key.__lt__,
        "==": key.__eq__,
        "!=": key.__ne__,
    }
    return all(checks[op](bound) for op, bound in bounds)


def matches(constraint: str, version: str) -> bool:
    parsed = parse_version(version)
    if parsed is None:
        return False
    key, is_pre = parsed
    if is_pre and not _names_prerelease(constraint):
        return False
    return any(_satisfies(key, bounds) for bounds in _compile(constraint))


def best_match(constraint: str, versions: Iterable[str]) -> str | None:
    """Highest version in ``versions`` that satisfies ``constraint``."""
    versions = list(versions)
    if not is_constraint(constraint):
        wanted = constraint.strip().lstrip("vV")
        exact = [v for v in versions if v.strip().lstrip("vV") == wanted]
        if exact:
            return exact[0]
    _compile(constraint)  # raise on bad syntax even when nothing matches
    ranked: list[tuple[Release, bool, str]] = []
    for version in versions:
        parsed = parse_version(version)
        if parsed is not None and matches(constraint, version):
            ranked.append((parsed[0], not parsed[1], version))
    return max(ranked)[2] if ranked else None


__all__ = ["VersionConstraintError", "best_match", "is_constraint", "matches", "parse_version"]
