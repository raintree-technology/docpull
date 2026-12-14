"""Tests for SQLite output schema compatibility."""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace

import pytest

from docpull.models.document import DocumentRecord
from docpull.pack_reader import load_pack
from docpull.pipeline.base import PageContext
from docpull.pipeline.steps.save_sqlite import SqliteSaveStep, search_sqlite_documents


@pytest.mark.asyncio
async def test_sqlite_save_migrates_legacy_documents_table(tmp_path):
    db_path = tmp_path / "documents.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE documents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            url TEXT UNIQUE NOT NULL,
            title TEXT,
            content TEXT,
            metadata TEXT,
            fetched_at TEXT
        )
        """
    )
    conn.commit()
    conn.close()

    step = SqliteSaveStep(tmp_path)
    ctx = PageContext(
        url="https://example.com/page",
        output_path=tmp_path / "page.md",
        markdown="# Page\n\nBody",
        title="Page",
    )

    await step.execute(ctx)
    step.close()

    conn = sqlite3.connect(db_path)
    try:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(documents)")}
        assert {"schema_version", "content_hash", "source_type", "extraction"} <= columns
        row = conn.execute("SELECT url, schema_version, content_hash FROM documents").fetchone()
        assert row[0] == "https://example.com/page"
        assert row[1] == 3
        assert row[2]
        fts_row = conn.execute("SELECT url FROM documents_fts WHERE documents_fts MATCH 'Body'").fetchone()
        assert fts_row == ("https://example.com/page",)
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_sqlite_output_is_full_text_searchable(tmp_path):
    step = SqliteSaveStep(tmp_path)
    ctx = PageContext(
        url="https://example.com/install",
        output_path=tmp_path / "install.md",
        markdown="# Install\n\nUse the orbital wrench package manager for setup.",
        title="Install",
    )

    await step.execute(ctx)
    step.close()

    hits = search_sqlite_documents(tmp_path / "documents.db", "orbital")

    assert len(hits) == 1
    assert hits[0].url == "https://example.com/install"
    assert hits[0].title == "Install"
    assert "[orbital]" in hits[0].snippet


def test_sqlite_search_missing_database_returns_empty_without_creating_file(tmp_path):
    db_path = tmp_path / "missing.db"

    hits = search_sqlite_documents(db_path, "anything")

    assert hits == []
    assert not db_path.exists()


async def _save(root, *pages):
    step = SqliteSaveStep(root)
    for url, body in pages:
        ctx = PageContext(url=url, output_path=root / "page.md", markdown=body, title="Page")
        await step.execute(ctx)
        assert ctx.error is None
    step.close()
    return step.document_count


@pytest.mark.asyncio
async def test_database_with_unique_urls_stores_updated_pages_and_stays_readable(tmp_path):
    """docpull 5.5.1 and earlier made ``url`` unique, which silently dropped changed pages."""
    price, same = "https://example.com/price", "https://example.com/same"
    conn = sqlite3.connect(tmp_path / "documents.db")
    conn.execute(
        "CREATE TABLE documents (id INTEGER PRIMARY KEY AUTOINCREMENT, url TEXT UNIQUE NOT NULL, "
        "title TEXT, content TEXT, metadata TEXT, fetched_at TEXT)"
    )
    conn.executemany(
        "INSERT INTO documents (url, title, content, metadata, fetched_at) VALUES (?, 'T', ?, '{}', ?)",
        [(price, "PRICE IS 10", "2026-01-01T00:00:00"), (same, "SAME", "2026-01-01T00:00:00")],
    )
    conn.commit()
    conn.close()

    assert await _save(tmp_path, (price, "PRICE IS 99"), (same, "SAME")) == 1

    records = [(r.url, r.content) for r in load_pack(tmp_path).documents]
    assert sorted(records) == [(price, "PRICE IS 99"), (same, "SAME")]
    assert [hit.url for hit in search_sqlite_documents(tmp_path / "documents.db", "99")] == [price]
    # Reopening finds nothing left to convert.
    assert await _save(tmp_path, (price, "PRICE IS 99"), (same, "SAME")) == 0


@pytest.mark.asyncio
async def test_failed_conversion_leaves_the_old_database_as_it_was(tmp_path, monkeypatch):
    conn = sqlite3.connect(tmp_path / "documents.db")
    conn.execute("CREATE TABLE documents (id INTEGER PRIMARY KEY, url TEXT UNIQUE NOT NULL, content TEXT)")
    conn.execute("INSERT INTO documents (url, content) VALUES ('https://example.com/', 'KEPT')")
    conn.commit()
    conn.close()

    def crash(**_kwargs):
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(DocumentRecord, "from_page", crash)
    step = SqliteSaveStep(tmp_path)
    for _page in range(2):
        with pytest.raises(sqlite3.OperationalError):
            step._ensure_db()
    step.close()

    conn = sqlite3.connect(tmp_path / "documents.db")
    assert conn.execute("SELECT url, content FROM documents").fetchall() == [("https://example.com/", "KEPT")]
    conn.close()


@pytest.mark.asyncio
async def test_updated_page_replaces_its_old_version(tmp_path):
    price, same = "https://example.com/price", "https://example.com/same"
    db_path = tmp_path / "documents.db"
    assert await _save(tmp_path, (price, "COSTS ten"), (same, "SAME")) == 2
    for body in ("COSTS ninety", "COSTS ten"):
        assert await _save(tmp_path, (price, body), (same, "SAME")) == 1
        records = [(r.url, r.content) for r in load_pack(tmp_path).documents]
        assert sorted(records) == [(price, body), (same, "SAME")]
        assert len(search_sqlite_documents(db_path, "costs")) == 1


@pytest.mark.asyncio
async def test_old_version_goes_when_the_current_one_is_already_stored(tmp_path):
    """Databases from 6.x may hold both; saving the stored page again must still clean up."""
    url = "https://example.com/price"
    await _save(tmp_path, (url, "PRICE IS 10"))
    with sqlite3.connect(tmp_path / "documents.db") as conn:
        conn.execute(
            "INSERT INTO documents (record_key, url, content) VALUES ('old', ?, 'PRICE IS 5')", (url,)
        )
    assert await _save(tmp_path, (url, "PRICE IS 10")) == 0
    assert [r.content for r in load_pack(tmp_path).documents] == ["PRICE IS 10"]


@pytest.mark.asyncio
async def test_chunks_of_a_changed_page_are_replaced_together(tmp_path):
    for texts in (("one", "two", "three"), ("one", "2")):
        step = SqliteSaveStep(tmp_path, emit_chunks=True)
        ctx = PageContext(url="https://example.com/", output_path=tmp_path / "p.md", markdown="x", title="P")
        ctx.chunks = [SimpleNamespace(text=text, index=i) for i, text in enumerate(texts)]
        await step.execute(ctx)
        step.close()
        assert [r.content for r in load_pack(tmp_path).documents] == list(texts)
