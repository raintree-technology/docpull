"""Opt-in sync-time embedding sidecars pinned by the context lock."""

from __future__ import annotations

import builtins
import hashlib
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from docpull import context_query, query_context
from docpull import project as project_module
from docpull.cli import main
from docpull.project import (
    _context_lock_hash,
    _read_context_lock,
    init_project,
    install_project,
    project_paths,
    sync_project,
)

DOCS = [
    "Retry the request with exponential backoff.",
    "If it fails, try again later with backoff.",
    "Invoices are issued monthly through billing.",
]


def _fake_embedder(calls: list[list[str]]) -> Callable[[str, Path], Callable[[list[str]], list[list[float]]]]:
    concepts = {"retry": 0, "backoff": 0, "again": 0, "invoice": 1, "billing": 1, "token": 2}

    def factory(_model: str, _cache: Path) -> Callable[[list[str]], list[list[float]]]:
        def embed(texts: list[str]) -> list[list[float]]:
            calls.append(list(texts))
            out = []
            for text in texts:
                vec = [0.0, 0.0, 0.0, 0.01]
                for word, axis in concepts.items():
                    vec[axis] += text.lower().count(word)
                out.append(vec)
            return out

        return embed

    return factory


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    from docpull import vectors

    seen: list[list[str]] = []
    monkeypatch.setattr(vectors, "embedder_factory", _fake_embedder(seen))
    return seen


def _project(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    *,
    query: dict[str, Any] | None = None,
    vectors: bool = False,
) -> tuple[Path, dict[str, Any]]:
    root = tmp_path / name
    init_project(name=name, source=f"https://{name}.example/docs", root=root)
    if query is not None:
        config_path = root / "docpull.yaml"
        data = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        data["query"] = query
        config_path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")

    async def fetch(**kwargs: Any) -> dict[str, Any]:
        records = [
            {
                "document_id": f"doc_{i}",
                "url": f"https://{name}.example/docs/{i}",
                "title": "API Reference",
                "content": content,
                "content_hash": hashlib.sha256(content.encode()).hexdigest(),
                "metadata": {"docpull_project_source": kwargs["source"].name},
            }
            for i, content in enumerate(DOCS)
        ]
        return {"records": records, "errors": [], "skips": [], "stats": {}}

    monkeypatch.setattr(project_module, "_sync_source", fetch)
    payload = sync_project(root=root, run_id=f"{name}_run", vectors=vectors)
    return root, payload


def _lock(root: Path) -> dict[str, Any]:
    lock = _read_context_lock(project_paths(root).context_lock)
    assert lock is not None
    return lock


def _sidecars(root: Path) -> list[Path]:
    return sorted((root / ".docpull" / "search").glob("*.vectors-*.sqlite"))


def test_opted_out_sync_builds_nothing_and_keeps_the_lock_shape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, calls: list[list[str]]
) -> None:
    def never(*args: Any, **kwargs: Any) -> None:
        pytest.fail("Opted-out sync tried to build a vector sidecar")

    monkeypatch.setattr(context_query, "build_vector_sidecar", never)
    root, payload = _project(tmp_path, monkeypatch, "off")
    lock = _lock(root)
    assert "vectors" not in lock and "vectors" not in payload
    assert lock["lock_hash"] == _context_lock_hash(lock)
    assert _sidecars(root) == [] and calls == []
    assert "query" not in yaml.safe_load((root / "docpull.yaml").read_text(encoding="utf-8"))
    # The same run with the feature explicitly off hashes identically.
    root2, _ = _project(tmp_path, monkeypatch, "off2", query={"vectors": False})
    lock2 = _lock(root2)
    assert set(lock2) == set(lock)


def test_opted_in_sync_records_a_verifiable_sidecar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, calls: list[list[str]]
) -> None:
    pytest.importorskip("sqlite_vec")
    from docpull import vectors

    root, payload = _project(tmp_path, monkeypatch, "on", query={"vectors": True})
    lock = _lock(root)
    entry = lock["vectors"]
    assert set(entry) == {"model", "dim", "count", "sha256"}
    assert entry["model"] == vectors.DEFAULT_EMBEDDING_MODEL
    assert entry["dim"] == 4 and entry["count"] == 3
    assert payload["vectors"] == {"status": "built", "lock": entry}
    assert lock["lock_hash"] == _context_lock_hash(lock)
    (sidecar,) = _sidecars(root)
    digest = lock["artifact"]["sha256"]
    assert sidecar.name == f"{digest}.vectors-{vectors.model_slug(entry['model'])}.sqlite"
    with sqlite3.connect(sidecar) as conn:
        rows = conn.execute("SELECT * FROM vectors").fetchall()
    assert vectors.sidecar_digest(rows) == (entry["sha256"], 3)
    # A second sync reuses the shared embedding cache instead of re-embedding.
    calls.clear()
    sync_project(root=root, run_id="on_run2")
    assert calls == []
    assert _lock(root)["vectors"]["sha256"] == entry["sha256"]


def test_hybrid_query_uses_the_sidecar_and_only_embeds_the_query(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, calls: list[list[str]]
) -> None:
    pytest.importorskip("sqlite_vec")
    root, _ = _project(tmp_path, monkeypatch, "hyb", query={"vectors": True})
    search = root / ".docpull" / "search"
    before = {p.name: p.read_bytes() for p in search.iterdir()}
    calls.clear()

    def no_unpack(*args: Any, **kwargs: Any) -> None:
        pytest.fail("Sidecar query unpacked the archive instead of reading the index")

    monkeypatch.setattr(context_query, "_artifact_records", no_unpack)
    result = query_context("retry", project_roots=[root], retrieval="hybrid")
    assert result["retrieval"]["source"] == "sidecar"
    assert calls == [["retry"]]
    texts = [r["text"] for r in result["results"]]
    assert texts[0] == DOCS[0]
    assert DOCS[1] in texts
    assert {p.name: p.read_bytes() for p in search.iterdir()} == before  # read-only
    assert main(["query", "retry", "--project", str(root), "--retrieval", "hybrid"]) == 0

    monkeypatch.undo()
    from docpull import vectors

    monkeypatch.setattr(vectors, "embedder_factory", _fake_embedder(calls))
    for sidecar in _sidecars(root):
        sidecar.unlink()
    fallback = query_context("retry", project_roots=[root], retrieval="hybrid")
    assert fallback["retrieval"]["source"] == "query_time"
    assert [r["text"] for r in fallback["results"]] == texts
    assert _sidecars(root) == []  # query never writes the sidecar


def test_tampered_sidecar_falls_back_to_query_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, calls: list[list[str]]
) -> None:
    sqlite_vec = pytest.importorskip("sqlite_vec")
    root, _ = _project(tmp_path, monkeypatch, "tamper", query={"vectors": True})
    (sidecar,) = _sidecars(root)
    with sqlite3.connect(sidecar) as conn:
        conn.execute(
            "UPDATE vectors SET vector = ? WHERE record_index = 1",
            (sqlite_vec.serialize_float32([9.0, 9.0, 9.0, 9.0]),),
        )
    result = query_context("retry", project_roots=[root], retrieval="hybrid")
    assert result["retrieval"]["source"] == "query_time"


def test_model_mismatch_falls_back_to_query_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, calls: list[list[str]]
) -> None:
    pytest.importorskip("sqlite_vec")
    root, _ = _project(
        tmp_path, monkeypatch, "model", query={"vectors": True, "embedding_model": "acme/tiny"}
    )
    assert _lock(root)["vectors"]["model"] == "acme/tiny"
    same = query_context("retry", project_roots=[root], retrieval="hybrid", embedding_model="acme/tiny")
    assert same["retrieval"]["source"] == "sidecar"
    other = query_context("retry", project_roots=[root], retrieval="hybrid", embedding_model="acme/other")
    assert other["retrieval"] == {**other["retrieval"], "source": "query_time", "model": "acme/other"}


def test_missing_extra_skips_the_sidecar_without_failing_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_import = builtins.__import__

    def no_vec(name: str, *args: Any, **kwargs: Any) -> Any:
        if name in {"sqlite_vec", "fastembed"}:
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_vec)
    root, payload = _project(tmp_path, monkeypatch, "noextra", vectors=True)
    assert payload["status"] == "success"
    assert payload["vectors"]["status"] == "skipped"
    assert "docpull[vectors]" in payload["vectors"]["warning"]
    lock = _lock(root)
    assert "vectors" not in lock and lock["lock_hash"] == _context_lock_hash(lock)
    assert _sidecars(root) == []


def test_sync_cli_flag_and_frozen_install_with_a_vectors_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, calls: list[list[str]]
) -> None:
    pytest.importorskip("sqlite_vec")
    root, _ = _project(tmp_path, monkeypatch, "frozen")
    assert "vectors" not in _lock(root)
    monkeypatch.chdir(root)
    assert main(["sync", "--vectors", "--run-id", "frozen_run2"]) == 0
    lock = _lock(root)
    assert lock["vectors"]["count"] == 3
    result = install_project(frozen=True, root=root)
    assert result["frozen"] is True and result["run_id"] == "frozen_run2"
    assert _lock(root) == lock
    # The flag is one run only: the next plain sync does not build a sidecar.
    assert main(["sync", "--run-id", "frozen_run3"]) == 0
    assert "vectors" not in _lock(root)
