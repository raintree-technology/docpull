"""Shared JSON file and value helpers for internal modules.

The one way to persist JSON state: :func:`write_json` and :func:`write_ndjson`
write atomically (unique temp file, fsync, replace), so a crash or a payload
that fails to serialize leaves the previous file intact. The one way to read
NDJSON: :func:`iter_ndjson`, :func:`read_ndjson` and :func:`iter_ndjson_text`
split only on ``\\n``; ``str.splitlines`` also breaks on U+2028 and other
separators that are legal inside JSON strings. ``scripts/check_patterns.py``
enforces both.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from ._fileutil import atomic_open, atomic_write_text

logger = logging.getLogger(__name__)

_SLUG_RE = re.compile(r"[^a-zA-Z0-9]+")


def read_json(path: Path, *, error: type[Exception], required: bool = True, default: Any = None) -> Any:
    """Load JSON from ``path``; a missing optional file returns ``default``."""
    if not path.exists():
        if required:
            raise error(f"Missing required file: {path}")
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as err:
        raise error(f"Invalid JSON in {path}: {err}") from err


def write_json(
    path: Path,
    payload: Any,
    *,
    sort_keys: bool = False,
    indent: int | None = 2,
    ensure_ascii: bool = False,
) -> None:
    """Serialize ``payload`` fully, then replace ``path`` atomically; ends with a newline."""
    text = json.dumps(payload, indent=indent, ensure_ascii=ensure_ascii, sort_keys=sort_keys)
    atomic_write_text(path, text + "\n")


def write_ndjson(
    path: Path,
    records: Iterable[Any],
    *,
    sort_keys: bool = False,
    ensure_ascii: bool = False,
) -> int:
    """Write one JSON value per line, atomically; returns the number of records.

    Records stream into the temp file, so if one fails to serialize the old
    ``path`` is left untouched.
    """
    count = 0
    with atomic_open(path, "w") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=ensure_ascii, sort_keys=sort_keys) + "\n")
            count += 1
    return count


def dict_value(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def list_value(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def string_list(value: Any) -> list[str]:
    """Return the non-blank, stripped items of a list; anything else is empty."""
    if not isinstance(value, list):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


def slugify(value: str, *, fallback: str) -> str:
    slug = _SLUG_RE.sub("-", value).strip("-").lower()
    return slug[:80].strip("-") or fallback


def _parse_ndjson_lines(
    lines: Iterable[str],
    *,
    source: str,
    error: type[Exception],
    lenient: bool,
    objects_only: bool,
    skip_log_level: int,
) -> Iterator[tuple[int, Any]]:
    for index, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError as err:
            if lenient:  # lenient readers skip unparseable lines by contract, and say so
                logger.log(skip_log_level, "Skipping invalid NDJSON in %s line %d: %s", source, index, err)
                continue
            raise error(f"Invalid NDJSON in {source} line {index}: {err}") from err
        if objects_only and not isinstance(value, dict):
            if lenient:
                logger.log(skip_log_level, "Skipping non-object NDJSON in %s line %d", source, index)
                continue
            raise error(f"Invalid NDJSON in {source} line {index}: expected object")
        yield index, value


def iter_ndjson_text(
    text: str,
    *,
    source: str = "<ndjson>",
    error: type[Exception] = ValueError,
    lenient: bool = False,
    objects_only: bool = True,
    skip_log_level: int = logging.DEBUG,
) -> Iterator[Any]:
    """Yield the values of NDJSON ``text``, splitting only on ``\\n``.

    Strict by default: a bad line raises ``error`` naming ``source`` and the
    line number. ``lenient=True`` skips bad lines (and non-objects when
    ``objects_only``), logging each at ``skip_log_level``. Blank lines are
    always skipped.
    """
    for _, value in _parse_ndjson_lines(
        text.split("\n"),
        source=source,
        error=error,
        lenient=lenient,
        objects_only=objects_only,
        skip_log_level=skip_log_level,
    ):
        yield value


def iter_ndjson_numbered(
    path: Path,
    *,
    error: type[Exception] = ValueError,
    lenient: bool = False,
    objects_only: bool = True,
    skip_log_level: int = logging.DEBUG,
) -> Iterator[tuple[int, Any]]:
    """Stream ``(line_number, value)`` pairs from the NDJSON file at ``path``.

    A missing file raises ``error``. Lines are split only on ``\\n``; see
    :func:`iter_ndjson_text` for the strict and lenient rules.
    """
    if not path.exists():
        raise error(f"Missing required file: {path}")
    with path.open(encoding="utf-8", newline="\n") as handle:
        yield from _parse_ndjson_lines(
            handle,
            source=str(path),
            error=error,
            lenient=lenient,
            objects_only=objects_only,
            skip_log_level=skip_log_level,
        )


def iter_ndjson(
    path: Path,
    *,
    error: type[Exception] = ValueError,
    lenient: bool = False,
    objects_only: bool = True,
    skip_log_level: int = logging.DEBUG,
) -> Iterator[Any]:
    """Stream the values of the NDJSON file at ``path``; see :func:`iter_ndjson_numbered`."""
    for _, value in iter_ndjson_numbered(
        path, error=error, lenient=lenient, objects_only=objects_only, skip_log_level=skip_log_level
    ):
        yield value


def read_ndjson(
    path: Path,
    *,
    error: type[Exception] = ValueError,
    lenient: bool = False,
    objects_only: bool = True,
    skip_log_level: int = logging.DEBUG,
) -> list[Any]:
    """Load an NDJSON file into a list; strict by default (see :func:`iter_ndjson`)."""
    return list(
        iter_ndjson(
            path, error=error, lenient=lenient, objects_only=objects_only, skip_log_level=skip_log_level
        )
    )


def stable_id(prefix: str, *parts: str) -> str:
    digest = hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()
    return f"{prefix}_{digest[:24]}"


def first_string(*values: Any) -> str | None:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def optional_int(value: Any) -> int | None:
    """Return ``value`` when it is a real int (not bool), else ``None``."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def decode_body(body: bytes, content_type: str) -> str:
    """Decode with the Content-Type charset, falling back to UTF-8 with replacement."""
    encoding = "utf-8"
    for part in content_type.split(";"):
        stripped = part.strip()
        if stripped.lower().startswith("charset="):
            encoding = stripped.split("=", 1)[1].strip().strip("\"'") or encoding
            break
    try:
        return body.decode(encoding)
    except (LookupError, UnicodeDecodeError):
        return body.decode("utf-8", errors="replace")


def truncate(value: str, max_chars: int) -> str:
    text = value.strip()
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 3].rstrip() + "..."


def read_pack_records(pack_dir: Path, *, error: type[Exception]) -> list[dict[str, Any]]:
    """Read ``documents.ndjson``, falling back to the full pack loader for other layouts."""
    ndjson = pack_dir / "documents.ndjson"
    if ndjson.exists():
        return read_ndjson(ndjson, error=error)
    try:
        from .pack_reader import load_pack

        pack = load_pack(pack_dir)
    except Exception as err:
        raise error(f"Unable to load pack records from {pack_dir}: {err}") from err
    return [record.model_dump(mode="json", exclude_none=True) for record in pack.documents]
