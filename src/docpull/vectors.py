"""Optional embedding retrieval for ``docpull query --retrieval hybrid``.

Needs ``pip install 'docpull[vectors]'`` (sqlite-vec plus fastembed's local ONNX
models). Nothing here runs unless hybrid retrieval is asked for. Embeddings are
computed locally; the model files are downloaded once from Hugging Face on first
use unless they are already in the cache directory (``DOCPULL_EMBED_CACHE`` or
``<project>/.docpull/cache/models``). Passage embeddings are cached in
``<project>/.docpull/cache/vectors.sqlite`` keyed by model and passage hash, so a
passage is embedded once across queries and runs.

Lexical and vector rankings are fused with reciprocal rank fusion (RRF), so a
passage that matches the query words still ranks on top while near-synonyms and
paraphrases can surface too.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import tempfile
from collections.abc import Callable, Hashable, Iterable, Sequence
from contextlib import closing
from pathlib import Path
from typing import Any, TypeVar

DEFAULT_EMBEDDING_MODEL = "BAAI/bge-small-en-v1.5"
EMBED_CACHE_ENV = "DOCPULL_EMBED_CACHE"
EMBED_MODEL_ENV = "DOCPULL_EMBED_MODEL"
RRF_K = 60
_BATCH = 64

Embedder = Callable[[list[str]], list[list[float]]]
K = TypeVar("K", bound=Hashable)

logger = logging.getLogger(__name__)


class VectorSearchError(RuntimeError):
    """Hybrid retrieval is unavailable or failed."""


def _require_sqlite_vec() -> Any:
    try:
        import sqlite_vec
    except ImportError as err:
        raise VectorSearchError("Hybrid retrieval needs `pip install 'docpull[vectors]'`") from err
    return sqlite_vec


def resolve_model(model: str | None) -> str:
    return model or os.environ.get(EMBED_MODEL_ENV) or DEFAULT_EMBEDDING_MODEL


def fastembed_embedder(model: str, cache_dir: Path) -> Embedder:
    """Local ONNX embedder; downloads the model into ``cache_dir`` on first use."""
    try:
        from fastembed import TextEmbedding
    except ImportError as err:
        raise VectorSearchError("Hybrid retrieval needs `pip install 'docpull[vectors]'`") from err
    try:
        engine = TextEmbedding(model_name=model, cache_dir=str(cache_dir))
    except Exception as err:
        raise VectorSearchError(f"Could not load embedding model {model}: {err}") from err
    return lambda texts: [[float(x) for x in vector] for vector in engine.embed(texts, batch_size=_BATCH)]


# Tests and embedding callers can swap this to avoid loading a real model.
embedder_factory: Callable[[str, Path], Embedder] = fastembed_embedder


def _connect(path: Path | None) -> sqlite3.Connection:
    sqlite_vec = _require_sqlite_vec()
    conn: sqlite3.Connection | None = None
    if path is not None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(path)
        except (OSError, sqlite3.Error):
            conn = None  # read-only project: fall back to an in-memory cache
    conn = conn or sqlite3.connect(":memory:")
    try:
        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        conn.enable_load_extension(False)
    except (AttributeError, sqlite3.Error) as err:
        conn.close()
        raise VectorSearchError(f"This Python's sqlite3 cannot load sqlite-vec: {err}") from err
    conn.execute(
        "CREATE TABLE IF NOT EXISTS embeddings ("
        "model TEXT NOT NULL, text_hash TEXT NOT NULL, dim INTEGER NOT NULL, vector BLOB NOT NULL, "
        "PRIMARY KEY (model, text_hash))"
    )
    return conn


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _embedder_cache(model_cache_dir: Path | None) -> Path:
    env_cache = os.environ.get(EMBED_CACHE_ENV)
    if env_cache:
        return Path(env_cache)
    return model_cache_dir or Path.home() / ".cache" / "docpull" / "models"


def _lazy_embed(resolved: str, model_cache_dir: Path | None) -> Embedder:
    """Load the model on first call only, so cached-only work never touches it."""
    embedder: Embedder | None = None

    def embed(batch: list[str]) -> list[list[float]]:
        nonlocal embedder
        if embedder is None:
            embedder = embedder_factory(resolved, _embedder_cache(model_cache_dir))
        vectors = embedder(batch)
        if len(vectors) != len(batch):
            raise VectorSearchError("Embedding model returned the wrong number of vectors")
        return vectors

    return embed


def _ensure_embeddings(
    conn: sqlite3.Connection, by_hash: dict[str, str], resolved: str, embed: Embedder
) -> None:
    """Embed only the texts missing from the shared cache."""
    sqlite_vec = _require_sqlite_vec()
    have = {
        row[0]
        for row in conn.execute("SELECT text_hash FROM embeddings WHERE model = ?", (resolved,))
        if row[0] in by_hash
    }
    missing = [h for h in by_hash if h not in have]
    for start in range(0, len(missing), _BATCH):
        hashes = missing[start : start + _BATCH]
        vectors = embed([by_hash[h] for h in hashes])
        conn.executemany(
            "INSERT OR REPLACE INTO embeddings (model, text_hash, dim, vector) VALUES (?, ?, ?, ?)",
            [
                (resolved, h, len(v), sqlite_vec.serialize_float32(v))
                for h, v in zip(hashes, vectors, strict=True)
            ],
        )
    conn.commit()


def vector_ranking(
    query: str,
    texts: Sequence[str],
    *,
    cache_path: Path | None,
    model: str | None = None,
    model_cache_dir: Path | None = None,
    limit: int = 50,
) -> tuple[list[str], str]:
    """Return ``texts`` (best first, at most ``limit``) ranked by cosine distance to ``query``."""
    resolved = resolve_model(model)
    sqlite_vec = _require_sqlite_vec()
    by_hash = {text_hash(text): text for text in texts}
    if not by_hash:
        return [], resolved
    embed = _lazy_embed(resolved, model_cache_dir)
    with closing(_connect(cache_path)) as conn:
        _ensure_embeddings(conn, by_hash, resolved, embed)
        (query_vector,) = embed([query])
        conn.execute("CREATE TEMP TABLE candidates (text_hash TEXT PRIMARY KEY)")
        conn.executemany("INSERT INTO candidates VALUES (?)", [(h,) for h in by_hash])
        rows = conn.execute(
            "SELECT e.text_hash FROM embeddings e JOIN candidates c ON c.text_hash = e.text_hash "
            "WHERE e.model = ? AND e.dim = ? "
            "ORDER BY vec_distance_cosine(e.vector, ?), e.text_hash LIMIT ?",
            (resolved, len(query_vector), sqlite_vec.serialize_float32(query_vector), limit),
        ).fetchall()
    return [by_hash[row[0]] for row in rows], resolved


# Sync-time sidecar: one row per locked passage, pinned in the lock by a canonical
# digest over its rows (SQLite file bytes are not deterministic, the rows are).
SIDECAR_SCHEMA = 1
PassageKey = tuple[int, int, int]


def model_slug(model: str) -> str:
    """Filesystem-safe, collision-resistant name for an embedding model."""
    readable = re.sub(r"[^a-z0-9]+", "-", model.lower()).strip("-")[:48] or "model"
    return f"{readable}-{hashlib.sha256(model.encode('utf-8')).hexdigest()[:8]}"


def sidecar_path(search_dir: Path, digest: str, model: str) -> Path:
    """``<search_dir>/<archive digest>.vectors-<model slug>.sqlite``."""
    return search_dir / f"{digest}.vectors-{model_slug(model)}.sqlite"


def _sidecar_rows(conn: sqlite3.Connection) -> Iterable[tuple[Any, ...]]:
    return conn.execute(
        "SELECT record_index, char_start, char_end, text_hash, model, dim, vector FROM vectors "
        "ORDER BY record_index, char_start, char_end"
    )


def sidecar_digest(rows: Iterable[tuple[Any, ...]]) -> tuple[str, int]:
    """sha256 over rows sorted by identity, one compact JSON array per line.

    Each line is ``[record_index,char_start,char_end,text_hash,model,dim,vector_hex]``
    followed by a newline. Returns ``(hexdigest, row_count)``.
    """
    digest = hashlib.sha256()
    count = 0
    for record_index, char_start, char_end, hash_, model, dim, vector in sorted(
        rows, key=lambda row: (int(row[0]), int(row[1]), int(row[2]))
    ):
        line = [int(record_index), int(char_start), int(char_end), str(hash_), str(model), int(dim)]
        line.append(bytes(vector).hex())
        digest.update(json.dumps(line, separators=(",", ":")).encode("utf-8") + b"\n")
        count += 1
    return digest.hexdigest(), count


def build_sidecar(
    target: Path,
    passages: Iterable[tuple[PassageKey, str]],
    *,
    model: str | None,
    cache_path: Path,
    model_cache_dir: Path | None,
) -> dict[str, Any] | None:
    """Write the sidecar for ``passages``; return the lock entry, or None with no passages.

    Passages already in the shared ``vectors.sqlite`` cache are copied, not re-embedded.
    """
    resolved = resolve_model(model)
    items = sorted(passages)
    if not items:
        return None
    by_hash = {text_hash(text): text for _, text in items}
    with closing(_connect(cache_path)) as conn:
        _ensure_embeddings(conn, by_hash, resolved, _lazy_embed(resolved, model_cache_dir))
        stored: dict[str, tuple[int, bytes]] = {}
        for hash_, dim, vector in conn.execute(
            "SELECT text_hash, dim, vector FROM embeddings WHERE model = ?", (resolved,)
        ):
            if hash_ in by_hash:
                stored[hash_] = (int(dim), bytes(vector))
    rows = []
    for (record_index, char_start, char_end), text in items:
        hash_ = text_hash(text)
        if hash_ not in stored:
            raise VectorSearchError("Embedding cache is missing a passage vector")
        dim, vector = stored[hash_]
        rows.append((record_index, char_start, char_end, hash_, resolved, dim, vector))
    dims = {row[5] for row in rows}
    if len(dims) != 1:
        raise VectorSearchError("Embedding model returned vectors of different sizes")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".tmp", delete=False) as handle:
        temporary = Path(handle.name)
    try:
        with closing(sqlite3.connect(temporary)) as out, out:
            out.execute(
                "CREATE TABLE vectors (record_index INTEGER NOT NULL, char_start INTEGER NOT NULL, "
                "char_end INTEGER NOT NULL, text_hash TEXT NOT NULL, model TEXT NOT NULL, "
                "dim INTEGER NOT NULL, vector BLOB NOT NULL, "
                "PRIMARY KEY (record_index, char_start, char_end))"
            )
            out.executemany("INSERT INTO vectors VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
            out.execute(f"PRAGMA user_version = {SIDECAR_SCHEMA}")
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    sha, count = sidecar_digest(rows)
    return {"model": resolved, "dim": dims.pop(), "count": count, "sha256": sha}


def _open_sidecar(path: Path, *, load_vec: bool) -> sqlite3.Connection:
    # immutable=1 keeps queries read-only: no journal, lock, or WAL files.
    conn = sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)
    if load_vec:
        sqlite_vec = _require_sqlite_vec()
        try:
            conn.enable_load_extension(True)
            sqlite_vec.load(conn)
            conn.enable_load_extension(False)
        except (AttributeError, sqlite3.Error) as err:
            conn.close()
            raise VectorSearchError(f"This Python's sqlite3 cannot load sqlite-vec: {err}") from err
    return conn


def sidecar_matches(path: Path, entry: dict[str, Any]) -> bool:
    """True when the sidecar's schema and canonical row digest match its lock entry."""
    if not path.is_file():
        return False
    try:
        with closing(_open_sidecar(path, load_vec=False)) as conn:
            if conn.execute("PRAGMA user_version").fetchone()[0] != SIDECAR_SCHEMA:
                return False
            rows = list(_sidecar_rows(conn))
    except sqlite3.Error as err:
        logger.debug("Vector sidecar %s is unreadable; treating it as stale: %s", path, err)
        return False
    sha, count = sidecar_digest(rows)
    return (
        sha == entry.get("sha256")
        and count == entry.get("count")
        and all(row[4] == entry.get("model") and row[5] == entry.get("dim") for row in rows)
    )


def sidecar_ranking(
    query: str,
    sidecars: Sequence[tuple[Path, dict[PassageKey, str]]],
    *,
    model: str,
    model_cache_dir: Path | None = None,
    limit: int = 50,
) -> list[str]:
    """Rank candidate passage texts by cosine distance using prebuilt sidecars.

    Each sidecar comes with the candidate passages (identity to text) it may rank;
    only the query string is embedded.
    """
    if not any(candidates for _, candidates in sidecars):
        return []
    sqlite_vec = _require_sqlite_vec()
    (query_vector,) = _lazy_embed(model, model_cache_dir)([query])
    blob = sqlite_vec.serialize_float32(query_vector)
    scored: list[tuple[float, str]] = []
    for path, candidates in sidecars:
        try:
            with closing(_open_sidecar(path, load_vec=True)) as conn:
                rows = conn.execute(
                    "SELECT record_index, char_start, char_end, vec_distance_cosine(vector, ?) "
                    "FROM vectors WHERE model = ? AND dim = ?",
                    (blob, model, len(query_vector)),
                ).fetchall()
        except sqlite3.Error as err:
            raise VectorSearchError(f"Could not read vector sidecar {path}: {err}") from err
        for record_index, char_start, char_end, distance in rows:
            text = candidates.get((int(record_index), int(char_start), int(char_end)))
            if text is not None and distance is not None:
                scored.append((float(distance), text))
    ranked: list[str] = []
    seen: set[str] = set()
    for _, text in sorted(scored):
        if text not in seen:
            seen.add(text)
            ranked.append(text)
            if len(ranked) >= limit:
                break
    return ranked


def reciprocal_rank_fusion(rankings: Sequence[Sequence[K]], *, k: int = RRF_K) -> dict[K, float]:
    """``sum(1 / (k + rank))`` over every ranking an item appears in (rank starts at 1)."""
    scores: dict[K, float] = {}
    for ranking in rankings:
        for rank, item in enumerate(ranking, start=1):
            scores[item] = scores.get(item, 0.0) + 1.0 / (k + rank)
    return scores


__all__ = [
    "DEFAULT_EMBEDDING_MODEL",
    "RRF_K",
    "SIDECAR_SCHEMA",
    "VectorSearchError",
    "build_sidecar",
    "model_slug",
    "reciprocal_rank_fusion",
    "resolve_model",
    "sidecar_digest",
    "sidecar_matches",
    "sidecar_path",
    "sidecar_ranking",
    "vector_ranking",
]
