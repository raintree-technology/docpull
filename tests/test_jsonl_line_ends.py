"""JSONL records end at ``\\n`` only; U+2028, U+2029 and U+0085 stay inside strings."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from docpull import (
    basis,
    claims,
    eval_grade,
    graph,
    hub,
    impact,
    inventory,
    monitor,
    output_contract,
    readiness,
)
from docpull._jsonutil import read_ndjson
from docpull.integrations._records import _iter_jsonl_records
from docpull.project import sync_project
from tests.offline_site import install_site, make_project, page

A = "https://a.example.com/"
SEPARATORS = ["\u2028", "\u2029", "\u0085"]


@pytest.mark.parametrize("separator", SEPARATORS)
@pytest.mark.parametrize("where", ["title", "code"])
def test_sync_keeps_a_page_with_a_unicode_line_separator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, separator: str, where: str
) -> None:
    site = install_site(monkeypatch)
    site[A] = (
        page("text", f"Guide{separator}Intro")
        if where == "title"
        else page("x").replace("</article>", f"<pre><code>a = 1{separator}b = 2</code></pre></article>")
    )
    make_project(tmp_path, a=A)
    assert sync_project(root=tmp_path, run_id="r1")["status"] == "success"
    assert list(hub.project_summary(tmp_path)["pages"]) == [A]
    assert len(inventory._locked(tmp_path)[1]) == 1
    (tmp_path / ".docpull/runs/r1/claims.jsonl").unlink()
    claims.run_claims(tmp_path / ".docpull/runs/r1")


@pytest.mark.parametrize("separator", SEPARATORS)
def test_readers_split_records_on_newline_only(tmp_path: Path, separator: str) -> None:
    record: dict[str, Any] = {"url": A, "content": f"a{separator}b", "content_hash": "h", "claim": "c"}
    path = tmp_path / "documents.ndjson"
    path.write_text(json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8")
    assert read_ndjson(path, error=ValueError) == [record]
    assert graph._read_ndjson(path) == [record]
    assert eval_grade._read_jsonl(path) == [record]
    assert eval_grade._line_count(path) == 1
    assert impact._read_records(path) == [record]
    assert readiness._read_jsonl_lenient(path) == [record]
    assert output_contract._read_records(tmp_path) == [record]
    assert monitor._monitor_records_by_url(path) == {A: [record]}
    assert len(list(_iter_jsonl_records(path))) == 1
    assert len(basis.read_basis(path)) == 1


def test_monitor_fingerprint_sees_a_page_with_a_line_separator(tmp_path: Path) -> None:
    def fingerprint(content_hash: str) -> str:
        record = {"url": A, "title": "a\u2028b", "content_hash": content_hash}
        (tmp_path / "documents.ndjson").write_text(
            json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        return monitor._change_fingerprint("url+content_hash", {"changed_urls": [A]}, tmp_path)

    assert fingerprint("one") != fingerprint("two")
