"""Offline, budgeted passage retrieval from verified project lock snapshots."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import sqlite3
import sys
import tempfile
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing
from pathlib import Path
from typing import Any

from ._fileutil import file_lock
from ._jsonutil import read_ndjson
from .frozen import FrozenArtifactError, _digest, stage_run_artifact
from .headings import heading_index
from .pack_tools import _search_score, _term_count
from .project import (
    ProjectError,
    _content_hash_summary,
    _context_lock_hash,
    _read_context_lock,
    _read_json,
    _safe_run_id,
    _validate_context_lock,
    find_project_root,
    load_project_config,
    project_paths,
)
from .query_conflicts import find_conflicts
from .security.injection import withhold_patterns

_STOPWORDS = frozenset(
    [
        "a",
        "an",
        "the",
        "how",
        "to",
        "do",
        "does",
        "is",
        "are",
        "of",
        "for",
        "in",
        "on",
        "and",
        "with",
        "what",
        "i",
        "can",
    ]
)


class ContextQueryError(ValueError):
    """Invalid query input or unverifiable locked evidence."""


def serialize_query_result(payload: dict[str, Any]) -> str:
    """Return the canonical JSON representation covered by the token budget."""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _measure(payload: dict[str, Any]) -> int:
    # One UTF-8 byte per budget token is a conservative bound for byte tokenizers.
    # Unlike optional tokenizer initialization, this cannot download model data.
    while True:
        size = len(serialize_query_result(payload).encode("utf-8"))
        if payload["budget"]["used_tokens"] == size:
            return size
        payload["budget"]["used_tokens"] = size


def _token_counter(tokenizer: str) -> Callable[[str], int]:
    """Return a counter for ``tiktoken[:<encoding>]``; the optional ``tokens`` extra."""
    name, _, encoding = tokenizer.partition(":")
    if name != "tiktoken":
        raise ContextQueryError("tokenizer must be 'utf8' or 'tiktoken[:<encoding>]'")
    try:
        import tiktoken
    except ImportError as err:
        raise ContextQueryError("tokenizer 'tiktoken' needs `pip install 'docpull[tokens]'`") from err
    try:
        encoder = tiktoken.get_encoding(encoding or "cl100k_base")
    except Exception as err:
        raise ContextQueryError(
            f"Could not load tiktoken encoding {encoding or 'cl100k_base'}: {err}"
        ) from err
    return lambda text: len(encoder.encode(text, disallowed_special=()))


def _measure_tokens(payload: dict[str, Any], count: Callable[[str], int]) -> int:
    # used_tokens is part of the counted text, so settle it; take the high value if it flickers.
    seen: set[int] = set()
    while True:
        size = count(serialize_query_result(payload))
        if payload["budget"]["used_tokens"] == size:
            return size
        if size in seen:
            payload["budget"]["used_tokens"] = max(seen | {size})
            return count(serialize_query_result(payload))
        seen.add(size)
        payload["budget"]["used_tokens"] = size


def _fill_with_tokenizer(
    payload: dict[str, Any],
    ranked: list[dict[str, Any]],
    *,
    limit: int,
    max_tokens: int,
    count: Callable[[str], int],
    conflicts: bool = True,
) -> None:
    deferred: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    for group in ranked:
        if len(payload["results"]) >= limit:
            break
        citations = sorted(group["citations"].values(), key=lambda c: c["id"])
        result = _result(group, citations)
        payload["results"].append(result)
        payload["omitted_passages"] -= 1
        if _measure_tokens(payload, count) > max_tokens:
            payload["results"].pop()
            payload["omitted_passages"] += 1
        else:
            deferred.append((result, citations[1:]))
    if conflicts:
        _attach_conflicts(payload, lambda: _measure_tokens(payload, count) <= max_tokens)
    for result, citations in deferred:
        for citation in citations:
            result["citations"].append(citation)
            result["omitted_citations"] -= 1
            if _measure_tokens(payload, count) > max_tokens:
                result["citations"].pop()
                result["omitted_citations"] += 1


def _result(group: dict[str, Any], citations: list[dict[str, Any]]) -> dict[str, Any]:
    result = {"text": group["text"], "citations": citations[:1], "omitted_citations": len(citations) - 1}
    if group.get("injection_flags"):
        result["injection_flags"] = group["injection_flags"]
    return result


def _empty_reason(ranked: list[dict[str, Any]], payload: dict[str, Any]) -> str:
    if ranked:
        return "budget_exhausted"
    return "withheld" if payload.get("withheld") else "no_matches"


def _screen_ranked(
    ranked: list[dict[str, Any]], payload: dict[str, Any], *, include_flagged: bool
) -> list[dict[str, Any]]:
    """Withhold passages with high-confidence injection payloads, or mark them when kept."""
    kept: list[dict[str, Any]] = []
    withheld: dict[str, int] = {}
    for group in ranked:
        flags = withhold_patterns(group["text"])
        if not flags:
            kept.append(group)
        elif include_flagged:
            kept.append({**group, "injection_flags": flags})
        else:
            for flag in flags:
                withheld[flag] = withheld.get(flag, 0) + 1
    if withheld:
        payload["withheld"] = {
            "reason": "prompt_injection",
            "passages": len(ranked) - len(kept),
            "patterns": dict(sorted(withheld.items())),
        }
    return kept


def _attach_conflicts(payload: dict[str, Any], fits: Callable[[], bool]) -> None:
    """Add conflict flags for the selected passages, or a count when they do not fit."""
    conflicts = find_conflicts(payload["results"])
    if not conflicts:
        return
    payload["conflicts"] = conflicts
    if fits():
        return
    del payload["conflicts"]
    payload["conflicts_omitted"] = len(conflicts)
    if not fits():
        # The budget is the hard contract; drop the flag rather than exceed it.
        del payload["conflicts_omitted"]


def _settle(size_without_used: int, used: int) -> int:
    # Integer mirror of _measure, including its dependence on the starting used_tokens.
    while True:
        size = size_without_used + len(str(used))
        if size == used:
            return size
        used = size


def _spans(content: str) -> Iterator[tuple[int, int]]:
    """Keep paragraphs and fenced code blocks whole, with exact character offsets."""
    start = offset = 0
    fence = ""
    for line in content.splitlines(keepends=True):
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if fence:
            if re.fullmatch(r" {0,3}" + re.escape(fence[0]) + "{" + str(len(fence)) + r",}\s*", line):
                fence = ""
                yield start, offset + len(line)
                start = offset + len(line)
        elif marker:
            if start < offset:
                yield start, offset
            start = offset
            fence = marker.group(1)
        elif not line.strip():
            if start < offset:
                yield start, offset
            start = offset + len(line)
        offset += len(line)
    if start < offset:
        yield start, offset


def _filters(values: list[str] | None, name: str) -> set[str]:
    if values is None:
        return set()
    if not isinstance(values, list) or not all(isinstance(v, str) and v.strip() for v in values):
        raise ContextQueryError(f"{name} must be a list of non-empty strings")
    return {v.strip() for v in values}


# 2: passages carry heading_path (JSON text).
_INDEX_SCHEMA = 2
_PASSAGE_KEYS = (
    "record_index",
    "char_start",
    "char_end",
    "line_start",
    "line_end",
    "title",
    "url",
    "document_id",
    "content_hash",
    "source",
    "version",
    "text",
    "heading_path",
)
_log = logging.getLogger(__name__)


def _verified_lock(root: Path, pack_versions: set[str]) -> tuple[dict[str, Any], Path, bool] | None:
    """Return the validated lock, project state dir and whether ``query.conflicts`` is on.

    ``None`` when the run is filtered out.
    """
    config = load_project_config(root)
    paths = project_paths(root)
    lock = _read_context_lock(paths.context_lock)
    if not lock:
        raise ContextQueryError(f"No context lockfile in {root}; run `docpull sync` first")
    _validate_context_lock(config, lock)
    if lock.get("lock_hash") != _context_lock_hash(lock) or lock.get("project") != config.name:
        raise ContextQueryError(f"Invalid context lockfile in {root}")
    if not isinstance(lock.get("run_id"), str):
        raise ContextQueryError(f"No run pinned in {root}; run `docpull sync` first")
    run_id = _safe_run_id(lock["run_id"])
    if pack_versions and run_id not in pack_versions:
        return None
    artifact = lock.get("artifact")
    if not isinstance(artifact, dict) or not re.fullmatch(r"[0-9a-f]{64}", str(artifact.get("sha256"))):
        raise ContextQueryError(f"No frozen artifact pinned in {root}; run `docpull sync` first")
    return lock, paths.state, config.query is None or config.query.conflicts


def _artifact_records(lock: dict[str, Any], store: Path) -> list[tuple[int, dict[str, Any]]]:
    """Unpack the pinned artifact and verify every record against the lock."""
    with tempfile.TemporaryDirectory(prefix="docpull-query-") as temporary:
        staged = Path(temporary)
        stage_run_artifact(lock["artifact"], store, staged)
        run = _read_json(staged / "run.json")
        if (
            not isinstance(run, dict)
            or run.get("run_id") != lock["run_id"]
            or run.get("project") != lock["project"]
        ):
            raise ContextQueryError("Frozen artifact does not match the locked run")
        records = read_ndjson(staged / "documents.ndjson", error=ProjectError)
    if sorted(str(row["content_hash"]) for row in records if row.get("content_hash")) != lock.get(
        "content_hashes"
    ) or _content_hash_summary(records) != lock.get("content_hash_summary"):
        raise ContextQueryError("Frozen artifact content does not match the lockfile")
    for index, record in enumerate(records, 1):
        if not isinstance(record.get("url"), str) or not record["url"].strip():
            raise ContextQueryError(f"Missing source URL in locked record {index}")
        content = record.get("content")
        if not isinstance(content, str) or hashlib.sha256(content.encode("utf-8")).hexdigest() != record.get(
            "content_hash"
        ):
            raise ContextQueryError(f"Invalid content hash in locked record {index}")
    return list(enumerate(records, 1))


def _record_passages(record_index: int, record: dict[str, Any]) -> Iterator[dict[str, Any]]:
    metadata = record.get("metadata") or {}
    version = metadata.get("version") if isinstance(metadata, dict) else None
    source = metadata.get("docpull_project_source") if isinstance(metadata, dict) else None
    content = record["content"]
    headings = heading_index(content)
    for start, end in _spans(content):
        # Trim outside whitespace only; never rewrite captured passage text.
        raw = content[start:end]
        start += len(raw) - len(raw.lstrip())
        end -= len(raw) - len(raw.rstrip())
        text = content[start:end]
        if not text:
            continue
        yield {
            "record_index": record_index,
            "char_start": start,
            "char_end": end,
            "line_start": content.count("\n", 0, start) + 1,
            "line_end": content.count("\n", 0, end - 1) + 1,
            "title": str(record.get("title") or ""),
            "url": record["url"],
            "document_id": record.get("document_id"),
            "content_hash": record["content_hash"],
            "source": source if isinstance(source, str) else None,
            "version": version if isinstance(version, str) else None,
            "text": text,
            "heading_path": headings.path_at(start),
        }


def _index_path(state: Path, digest: str) -> Path:
    return state / "search" / f"{digest}.sqlite"


def _index_key(lock: dict[str, Any]) -> str:
    """Lock facts the scan path verifies against the artifact; the index must match them too."""
    fields = ("artifact", "run_id", "project", "content_hashes", "content_hash_summary")
    return json.dumps({field: lock.get(field) for field in fields}, sort_keys=True)


def build_query_index(state: Path, lock: dict[str, Any]) -> bool:
    """Index a pinned artifact's passages for ``query_context``; best effort, never required.

    The index is content-addressed by artifact digest and built from the same verified
    records and passages as the scan path, so queries return identical results.
    """
    try:
        target = _index_path(state, lock["artifact"]["sha256"])
        if _index_current(target):
            return True
        target.parent.mkdir(parents=True, exist_ok=True)
        # Cold agents serialize on a per-artifact lock; whoever waits re-checks and
        # reuses the index the first builder published instead of rebuilding it.
        with file_lock(target.with_name(target.name + ".lock")):
            if _index_current(target):
                return True
            _write_query_index(target, lock, state)
    except (
        ContextQueryError,
        FrozenArtifactError,
        ProjectError,
        KeyError,
        OSError,
        UnicodeError,
        sqlite3.Error,
    ) as err:
        _log.warning("Skipped query index for %s: %s", state, err)
        return False
    return True


_INDEX_BATCH_SIZE = 1000


def _index_current(target: Path) -> bool:
    """True when an index exists with this schema; older or unreadable ones are rebuilt."""
    if not target.is_file():
        return False
    try:
        with closing(sqlite3.connect(f"{target.as_uri()}?mode=ro", uri=True)) as conn:
            return bool(conn.execute("PRAGMA user_version").fetchone()[0] == _INDEX_SCHEMA)
    except sqlite3.Error:
        return False


def _write_query_index(target: Path, lock: dict[str, Any], state: Path) -> None:
    rows = (
        tuple(
            json.dumps(passage[key], ensure_ascii=False) if key == "heading_path" else passage[key]
            for key in _PASSAGE_KEYS
        )
        for index, record in _artifact_records(lock, state / "artifacts")
        for passage in _record_passages(index, record)
    )
    with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".tmp", delete=False) as handle:
        temporary = Path(handle.name)
    try:
        with closing(sqlite3.connect(temporary)) as conn, conn:
            conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            conn.execute(f"CREATE TABLE passages ({', '.join(_PASSAGE_KEYS)})")
            conn.execute(
                "CREATE VIRTUAL TABLE passages_fts USING fts5(text, content='passages', "
                "content_rowid='rowid', tokenize='unicode61 remove_diacritics 2')"
            )
            conn.execute("INSERT INTO meta VALUES ('lock', ?)", (_index_key(lock),))
            insert = f"INSERT INTO passages VALUES ({', '.join('?' for _ in _PASSAGE_KEYS)})"
            # Stream passages in bounded batches instead of materializing every row.
            batch: list[tuple[Any, ...]] = []
            for row in rows:
                batch.append(row)
                if len(batch) >= _INDEX_BATCH_SIZE:
                    conn.executemany(insert, batch)
                    batch.clear()
            if batch:
                conn.executemany(insert, batch)
            conn.execute("INSERT INTO passages_fts(passages_fts) VALUES ('rebuild')")
            conn.execute(f"PRAGMA user_version = {_INDEX_SCHEMA}")
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def _indexed_passages(
    path: Path, lock: dict[str, Any], terms: list[str] | None
) -> list[dict[str, Any]] | None:
    """Return passages matching any term (all with ``terms=None``), or None to scan the artifact."""
    if not path.is_file():
        return None
    # ponytail: FTS only prefilters candidates; query_context still applies exact \b
    # matching and scoring. unicode61 splits on every non-alphanumeric and folds
    # diacritics, so it over-matches the term regex. Rare Unicode combining-mark
    # spellings could differ; delete the index to force the scan path if one does.
    match = " OR ".join(f'"{term}"' for term in terms or [])
    try:
        # immutable=1 keeps queries read-only: no journal, lock, or WAL files.
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            stored = conn.execute("SELECT value FROM meta WHERE key = 'lock'").fetchone()
            if (
                conn.execute("PRAGMA user_version").fetchone()[0] != _INDEX_SCHEMA
                or stored is None
                or stored[0] != _index_key(lock)
            ):
                return None
            if terms is None:
                rows = conn.execute("SELECT * FROM passages ORDER BY rowid").fetchall()
            else:
                rows = conn.execute(
                    "SELECT p.* FROM passages_fts JOIN passages p ON p.rowid = passages_fts.rowid "
                    "WHERE passages_fts MATCH ?",
                    (match,),
                ).fetchall()
    except sqlite3.Error as err:
        _log.debug("Query index %s unreadable; scanning the artifact: %s", path, err)
        return None
    passages = [dict(row) for row in rows]
    for passage in passages:
        try:
            path = json.loads(passage["heading_path"])
        except (TypeError, ValueError):
            return None
        if not isinstance(path, list) or not all(isinstance(title, str) for title in path):
            return None
        passage["heading_path"] = path
    return passages


def _archive_matches(archive: Path, digest: str) -> bool:
    try:
        with archive.open("rb") as stream:
            return _digest(stream) == digest
    except OSError:
        return False


def _passages(
    lock: dict[str, Any],
    state: Path,
    artifact_dirs: list[Path],
    terms: list[str] | None,
    *,
    index_all: bool = False,
) -> Iterator[dict[str, Any]]:
    """Yield locked passages; ``terms=None`` yields all of them (hybrid retrieval).

    ``index_all`` lets ``terms=None`` read every passage from a current index
    instead of unpacking the archive (hybrid retrieval over a verified sidecar).
    """
    digest = lock["artifact"]["sha256"]
    stores = [state / "artifacts", *artifact_dirs]
    store = next((p for p in stores if (p / f"{digest}.zip").is_file()), stores[0])
    # Hash the pinned archive on every query so a missing or tampered artifact still
    # fails closed; the index only saves unpacking, parsing, and passage splitting.
    if (terms is not None or index_all) and _archive_matches(store / f"{digest}.zip", digest):
        indexed = _indexed_passages(_index_path(state, digest), lock, terms)
        if indexed is not None:
            yield from indexed
            return
    for index, record in _artifact_records(lock, store):
        yield from _record_passages(index, record)


def _sidecar_target(state: Path, digest: str, model: str) -> Path:
    from .vectors import sidecar_path

    return sidecar_path(state / "search", digest, model)


def build_vector_sidecar(state: Path, lock: dict[str, Any], model: str | None) -> dict[str, Any]:
    """Embed a pinned artifact's passages into a sidecar for ``lock``; never raises.

    Returns ``{"status": "built", "lock": {model, dim, count, sha256}}`` or
    ``{"status": "skipped", "warning": ...}``. Writes only under ``state``.
    """
    from .vectors import VectorSearchError, build_sidecar, resolve_model

    try:
        resolved = resolve_model(model)
        digest = lock["artifact"]["sha256"]
        build_query_index(state, lock)
        passages = (
            ((p["record_index"], p["char_start"], p["char_end"]), p["text"])
            for p in _passages(lock, state, [], None, index_all=True)
        )
        cache = state / "cache"
        entry = build_sidecar(
            _sidecar_target(state, digest, resolved),
            passages,
            model=resolved,
            cache_path=cache / "vectors.sqlite",
            model_cache_dir=cache / "models",
        )
    except (
        VectorSearchError,
        ContextQueryError,
        FrozenArtifactError,
        ProjectError,
        KeyError,
        TypeError,
        ValueError,
        OSError,
        sqlite3.Error,
    ) as err:
        _log.warning("Skipped vector sidecar for %s: %s", state, err)
        return {"status": "skipped", "warning": f"Vector sidecar skipped: {err}"}
    if entry is None:
        return {"status": "skipped", "warning": "Vector sidecar skipped: no passages to embed"}
    return {"status": "built", "lock": entry}


def _locked_sidecar(lock: dict[str, Any], state: Path, requested: str | None) -> tuple[Path, str] | None:
    """Return the verified sidecar and its model, or None to embed at query time."""
    from .vectors import EMBED_MODEL_ENV, sidecar_matches

    entry = lock.get("vectors")
    if not isinstance(entry, dict) or not isinstance(entry.get("model"), str):
        return None
    wanted = requested or os.environ.get(EMBED_MODEL_ENV)
    if wanted and wanted != entry["model"]:
        return None
    path = _sidecar_target(state, lock["artifact"]["sha256"], entry["model"])
    return (path, entry["model"]) if sidecar_matches(path, entry) else None


def query_context(
    query: str,
    *,
    project_roots: Sequence[Path | str] | None = None,
    max_tokens: int = 4000,
    versions: list[str] | None = None,
    pack_versions: list[str] | None = None,
    sources: list[str] | None = None,
    limit: int = 10,
    artifact_dirs: Sequence[Path | str] | None = None,
    tokenizer: str = "utf8",
    retrieval: str = "lexical",
    embedding_model: str | None = None,
    include_flagged: bool = False,
) -> dict[str, Any]:
    """Retrieve cited passages from locked archives without acquiring or changing sources.

    ``retrieval="hybrid"`` (``docpull[vectors]``) fuses the lexical ranking with a
    local embedding ranking by reciprocal rank fusion, so paraphrases can match.
    It caches passage embeddings under ``.docpull/cache`` and may download the
    embedding model on first use; the default ``lexical`` path does neither.
    When the lock pins a ``vectors`` sidecar (``query.vectors`` or ``sync --vectors``)
    whose canonical digest verifies and whose model matches, hybrid ranks over it and
    embeds only the query (``retrieval.source == "sidecar"``); otherwise it embeds
    passages at query time (``"query_time"``). Query never writes the sidecar.

    ``tokenizer`` picks the budget unit: ``utf8`` (default) bounds tokens by UTF-8
    bytes, which is safe for any byte-level tokenizer and needs nothing installed;
    ``tiktoken[:<encoding>]`` counts real tokens so more evidence fits. tiktoken may
    fetch its encoding file on first use unless it is already cached.

    Passages that match a high-confidence prompt-injection pattern (for example
    "ignore previous instructions", chat-template markers, hidden zero-width text)
    are withheld and counted under ``withheld``. ``include_flagged=True`` keeps them
    and marks each with ``injection_flags``.

    ``versions`` matches explicit document ``metadata.version`` values; unknown
    versions never match. ``pack_versions`` matches exact locked run IDs.
    The complete canonical JSON result fits ``max_tokens`` using a conservative
    UTF-8 byte bound, including citations and budget metadata. Oversized passages
    are omitted whole, so code blocks and source offsets remain intact.
    """
    if not isinstance(query, str) or not query.strip():
        raise ContextQueryError("query must be a non-empty string")
    if type(max_tokens) is not int or max_tokens < 256:
        raise ContextQueryError("max_tokens must be an integer of at least 256")
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ContextQueryError("limit must be an integer between 1 and 100")
    count = None if tokenizer == "utf8" else _token_counter(tokenizer)
    if retrieval not in {"lexical", "hybrid"}:
        raise ContextQueryError("retrieval must be 'lexical' or 'hybrid'")
    if not isinstance(include_flagged, bool):
        raise ContextQueryError("include_flagged must be a boolean")
    hybrid = retrieval == "hybrid"
    for values, name in ((project_roots, "project_roots"), (artifact_dirs, "artifact_dirs")):
        if values is not None and (
            isinstance(values, (str, bytes))
            or not isinstance(values, Sequence)
            or not all(isinstance(p, (str, Path)) and str(p).strip() for p in values)
        ):
            raise ContextQueryError(f"{name} must be a sequence of non-empty paths")
    source_versions = _filters(versions, "versions")
    runs = _filters(pack_versions, "pack_versions")
    source_names = _filters(sources, "sources")
    terms = sorted(set(re.findall(r"[^\W_]+(?:[_-][^\W_]+)*", query.casefold())) - _STOPWORDS)
    if not terms:
        raise ContextQueryError("query must contain a searchable term")
    groups: dict[str, dict[str, Any]] = {}
    vector_roots: dict[str, Path] = {}
    # Per locked root: verified sidecar (or None) and the candidate passages it may rank.
    sidecars: list[tuple[tuple[Path, str] | None, dict[tuple[int, int, int], str]]] = []
    # ``query.conflicts: false`` in any queried project turns conflict flags off.
    detect_conflicts = True
    try:
        roots = project_roots if project_roots is not None else [find_project_root(Path.cwd())]
        if not roots:
            raise ContextQueryError("project_roots must contain at least one project")
        stores = [Path(p).expanduser().resolve() for p in artifact_dirs or []]
        for root in sorted({Path(p).expanduser().resolve() for p in roots}):
            found = _verified_lock(root, runs)
            if found is None:
                continue
            lock, state, conflicts_enabled = found
            detect_conflicts = detect_conflicts and conflicts_enabled
            sidecar = _locked_sidecar(lock, state, embedding_model) if hybrid else None
            candidates: dict[tuple[int, int, int], str] = {}
            if hybrid:
                sidecars.append((sidecar, candidates))
            for passage in _passages(
                lock, state, stores, None if hybrid else terms, index_all=sidecar is not None
            ):
                if source_versions and passage["version"] not in source_versions:
                    continue
                if source_names and passage["source"] not in source_names:
                    continue
                text = passage["text"]
                lexical = any(_term_count(text, term) for term in terms)
                if not lexical and not hybrid:
                    continue
                score = 0.0
                if lexical:
                    score, _ = _search_score(
                        query_terms=terms,
                        phrase=query.strip().lower(),
                        title=passage["title"],
                        heading=passage["heading_path"][-1] if passage["heading_path"] else "",
                        url=passage["url"],
                        content=text,
                    )
                if hybrid:
                    vector_roots.setdefault(text, root)
                    candidates[(passage["record_index"], passage["char_start"], passage["char_end"])] = text
                digest = lock["artifact"]["sha256"]
                identity = f"{digest}:{passage['record_index']}:{passage['char_start']}:{passage['char_end']}"
                citation = {
                    "id": "ctx_" + hashlib.sha256(identity.encode()).hexdigest()[:24],
                    "pack": lock["project"],
                    "pack_version": lock["run_id"],
                    "artifact_sha256": digest,
                    "source": passage["source"],
                    "version": passage["version"],
                    "url": passage["url"],
                    "document_id": passage["document_id"],
                    "record_index": passage["record_index"],
                    "content_hash": passage["content_hash"],
                    "char_start": passage["char_start"],
                    "char_end": passage["char_end"],
                    "line_start": passage["line_start"],
                    "line_end": passage["line_end"],
                    "heading_path": passage["heading_path"],
                }
                group = groups.setdefault(text, {"score": score, "text": text, "citations": {}})
                group["score"] = max(group["score"], score)
                group["citations"][citation["id"]] = citation
    except (ProjectError, FrozenArtifactError, OSError, UnicodeError) as err:
        raise ContextQueryError(str(err)) from err
    payload: dict[str, Any] = {
        "schema_version": 1,
        "status": "ok",
        "reason": None,
        "budget": {"max_tokens": max_tokens, "used_tokens": 0, "method": "utf8_bytes_upper_bound"},
        "results": [],
        "omitted_passages": 0,
    }
    ranked = sorted(groups.values(), key=lambda g: (-g["score"], g["text"]))
    if hybrid:
        ranked = _hybrid_rank(
            query,
            ranked,
            vector_roots,
            limit=limit,
            model=embedding_model,
            payload=payload,
            sidecars=sidecars,
        )
    ranked = _screen_ranked(ranked, payload, include_flagged=include_flagged)
    if count is not None:
        payload["budget"]["method"] = tokenizer if ":" in tokenizer else "tiktoken:cl100k_base"
        payload["omitted_passages"] = len(ranked)
        _fill_with_tokenizer(
            payload,
            ranked,
            limit=limit,
            max_tokens=max_tokens,
            count=count,
            conflicts=detect_conflicts,
        )
        if not payload["results"]:
            payload["status"] = "insufficient_evidence"
            payload["reason"] = _empty_reason(ranked, payload)
        if _measure_tokens(payload, count) > max_tokens:
            raise ContextQueryError("max_tokens is too small for response metadata")
        return payload
    deferred: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    payload["omitted_passages"] = len(ranked)
    used = payload["budget"]
    rest = len(serialize_query_result(payload).encode("utf-8")) - len(str(used["used_tokens"]))
    for group in ranked:
        citations = sorted(group["citations"].values(), key=lambda c: c["id"])
        result = _result(group, citations)
        if len(payload["results"]) >= limit:
            break
        # Predict the exact size without re-serializing the payload; _measure confirms fits.
        omitted = payload["omitted_passages"]
        candidate = (
            rest
            + len(serialize_query_result(result).encode("utf-8"))
            + (1 if payload["results"] else 0)
            + len(str(omitted - 1))
            - len(str(omitted))
        )
        predicted = _settle(candidate, used["used_tokens"])
        if predicted > max_tokens:
            used["used_tokens"] = predicted  # the value a rejected _measure leaves behind
            continue
        payload["results"].append(result)
        payload["omitted_passages"] -= 1
        size = _measure(payload)
        if size > max_tokens:
            payload["results"].pop()
            payload["omitted_passages"] += 1
        else:
            rest = size - len(str(size))
            deferred.append((result, citations[1:]))
    if detect_conflicts:
        _attach_conflicts(payload, lambda: _measure(payload) <= max_tokens)
    # Spend remaining space on duplicate provenance after selecting distinct passages.
    for result, citations in deferred:
        for citation in citations:
            result["citations"].append(citation)
            result["omitted_citations"] -= 1
            if _measure(payload) > max_tokens:
                result["citations"].pop()
                result["omitted_citations"] += 1
    if not payload["results"]:
        payload["status"] = "insufficient_evidence"
        payload["reason"] = _empty_reason(ranked, payload)
    if _measure(payload) > max_tokens:
        raise ContextQueryError("max_tokens is too small for response metadata")
    return payload


def _hybrid_rank(
    query: str,
    lexical_ranked: list[dict[str, Any]],
    roots: dict[str, Path],
    *,
    limit: int,
    model: str | None,
    payload: dict[str, Any],
    sidecars: Sequence[tuple[tuple[Path, str] | None, dict[tuple[int, int, int], str]]] = (),
) -> list[dict[str, Any]]:
    from .vectors import (
        RRF_K,
        VectorSearchError,
        reciprocal_rank_fusion,
        sidecar_ranking,
        vector_ranking,
    )

    lexical = [group["text"] for group in lexical_ranked if group["score"] > 0]
    # One cache per project; passages from several projects share the first root's.
    first_root = min(roots.values(), default=None)
    cache_dir = project_paths(first_root).cache if first_root else None
    model_cache_dir = cache_dir / "models" if cache_dir else None
    # Sidecars rank only when every locked root has a verified one for the same model.
    models = {found[1] for found, _ in sidecars if found is not None}
    use_sidecars = bool(sidecars) and all(found is not None for found, _ in sidecars) and len(models) == 1
    try:
        if use_sidecars:
            resolved = models.pop()
            semantic = sidecar_ranking(
                query,
                [(found[0], candidates) for found, candidates in sidecars if found is not None],
                model=resolved,
                model_cache_dir=model_cache_dir,
                limit=max(50, limit * 5),
            )
        else:
            semantic, resolved = vector_ranking(
                query,
                [group["text"] for group in lexical_ranked],
                cache_path=cache_dir / "vectors.sqlite" if cache_dir else None,
                model_cache_dir=model_cache_dir,
                model=model,
                limit=max(50, limit * 5),
            )
    except VectorSearchError as err:
        raise ContextQueryError(str(err)) from err
    fused = reciprocal_rank_fusion([lexical, semantic])
    by_text = {group["text"]: group for group in lexical_ranked}
    payload["retrieval"] = {
        "method": "hybrid_rrf",
        "model": resolved,
        "rrf_k": RRF_K,
        "source": "sidecar" if use_sidecars else "query_time",
    }
    ranked = [{**by_text[text], "score": score} for text, score in fused.items()]
    return sorted(ranked, key=lambda g: (-g["score"], g["text"]))


def run_query_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="docpull query", description="Query verified locked context offline"
    )
    parser.add_argument("query")
    parser.add_argument("--project", action="append", type=Path, dest="project_roots")
    parser.add_argument("--max-tokens", type=int, default=4000)
    parser.add_argument("--version", action="append", dest="versions", help="Exact metadata.version filter")
    parser.add_argument("--pack-version", action="append", dest="pack_versions", help="Exact locked run ID")
    parser.add_argument("--source", action="append", dest="sources", help="Configured source name")
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--artifact-dir", action="append", type=Path, dest="artifact_dirs")
    parser.add_argument(
        "--tokenizer",
        default="utf8",
        help="Budget unit: utf8 (byte upper bound, default) or tiktoken[:<encoding>] (docpull[tokens])",
    )
    parser.add_argument(
        "--retrieval",
        choices=["lexical", "hybrid"],
        default="lexical",
        help="hybrid: fuse lexical and local embedding rankings (docpull[vectors]; downloads the model once)",
    )
    parser.add_argument("--embedding-model", help="fastembed model for --retrieval hybrid")
    parser.add_argument(
        "--include-flagged",
        action="store_true",
        help="Keep passages that match prompt-injection patterns (marked with injection_flags)",
    )
    args = parser.parse_args(argv)
    try:
        payload = query_context(**vars(args))
    except ContextQueryError as err:
        print(f"Context query error: {err}", file=sys.stderr)
        return 1
    print(serialize_query_result(payload))
    return 0
