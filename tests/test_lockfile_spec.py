"""Conformance suite for the context lock spec v1 (docs/lockfile-spec.md)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import jsonschema
import pytest

from docpull.project import add_source, init_project, sync_project
from tests.test_project_lifecycle import _install_site

SCHEMA = json.loads(
    (Path(__file__).parents[1] / "src/docpull/schemas/context-lock.v1.schema.json").read_text(
        encoding="utf-8"
    )
)


def _spec_lock_hash(lock: dict) -> str:
    """Independent implementation of the documented lock_hash rule."""
    body = {k: v for k, v in lock.items() if k not in {"generated_at", "docpull_version", "lock_hash"}}
    return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


@pytest.fixture
def lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    _install_site(
        monkeypatch, {"https://a.example.com/docs": "A page.", "https://a.example.com/docs/b": "B."}
    )
    init_project(name="demo", root=tmp_path)
    add_source("https://a.example.com/docs", name="alpha", root=tmp_path)
    sync_project(root=tmp_path, run_id="run_1")
    return json.loads((tmp_path / ".docpull/context.lock.json").read_text(encoding="utf-8"))


def test_written_lock_conforms_to_schema(lock: dict) -> None:
    jsonschema.validate(lock, SCHEMA)


def test_lock_hash_follows_the_spec(lock: dict) -> None:
    assert lock["lock_hash"] == _spec_lock_hash(lock)


def test_content_hash_summary_follows_the_spec(lock: dict) -> None:
    joined = "\n".join(lock["content_hashes"]).encode("utf-8")
    assert lock["content_hashes"] == sorted(lock["content_hashes"])
    assert lock["content_hash_summary"]["hash"] == hashlib.sha256(joined).hexdigest()


@pytest.mark.parametrize(
    "mutate",
    [
        lambda lock: lock.update(schema_version=2),
        lambda lock: lock.pop("lock_hash"),
        lambda lock: lock.update(content_hashes=["not-a-hash"]),
        lambda lock: lock["sources"][0].update(discovered_urls=["http://plain.example.com/"]),
        lambda lock: lock.update(source_urls=["ftp://example.com/"]),
    ],
)
def test_invalid_locks_are_rejected(lock: dict, mutate) -> None:  # type: ignore[no-untyped-def]
    mutate(lock)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(lock, SCHEMA)


def test_unknown_fields_are_allowed(lock: dict) -> None:
    lock["future_field"] = {"anything": True}
    jsonschema.validate(lock, SCHEMA)


def test_unsupported_schema_version_is_refused(lock: dict) -> None:
    from docpull.project import ProjectError, _validate_context_lock

    lock["schema_version"] = 2
    with pytest.raises(ProjectError, match="schema_version 2"):
        _validate_context_lock(None, lock)  # type: ignore[arg-type]  # version is checked first
