"""Shared JSON file and value helpers for internal modules."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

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


def write_json(path: Path, payload: Any, *, sort_keys: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=sort_keys)
    path.write_text(text + "\n", encoding="utf-8")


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


def read_ndjson(path: Path, *, error: type[Exception]) -> list[dict[str, Any]]:
    """Load an NDJSON file of objects, raising ``error`` on missing files or bad lines."""
    if not path.exists():
        raise error(f"Missing required file: {path}")
    records: list[dict[str, Any]] = []
    for index, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError as err:
            raise error(f"Invalid NDJSON in {path} line {index}: {err}") from err
        if not isinstance(value, dict):
            raise error(f"Invalid NDJSON in {path} line {index}: expected object")
        records.append(value)
    return records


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
    except Exception as err:  # noqa: BLE001
        raise error(f"Unable to load pack records from {pack_dir}: {err}") from err
    return [record.model_dump(mode="json", exclude_none=True) for record in pack.documents]
