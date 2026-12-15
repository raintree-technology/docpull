"""The shared JSON/NDJSON writers are atomic and the readers split only on newline."""

from __future__ import annotations

import json
import logging
import os
import stat
from pathlib import Path

import pytest

from docpull._jsonutil import iter_ndjson, iter_ndjson_text, read_ndjson, write_json, write_ndjson


class _Boom:
    """Not JSON serializable, so ``json.dumps`` raises partway through a payload."""


class _Error(Exception):
    pass


def _siblings(path: Path) -> list[str]:
    return sorted(p.name for p in path.parent.iterdir())


def test_write_json_keeps_old_file_when_serialization_raises_midway(tmp_path: Path) -> None:
    target = tmp_path / "state.json"
    write_json(target, {"version": 1})
    before = target.read_bytes()

    payload = {"a": list(range(100)), "b": {"nested": [1, 2, _Boom()]}, "c": "after"}
    with pytest.raises(TypeError):
        write_json(target, payload)

    assert target.read_bytes() == before
    assert _siblings(target) == ["state.json"], "no temp file is left behind"


def test_write_ndjson_keeps_old_file_when_a_later_record_fails(tmp_path: Path) -> None:
    target = tmp_path / "records.ndjson"
    write_ndjson(target, [{"id": 1}, {"id": 2}])
    before = target.read_bytes()

    def records():
        yield {"id": "new-1"}
        yield {"id": "new-2"}
        yield {"id": _Boom()}

    with pytest.raises(TypeError):
        write_ndjson(target, records())

    assert target.read_bytes() == before
    assert _siblings(target) == ["records.ndjson"]


@pytest.mark.parametrize("separator", ["\u2028", "\u2029", "\u0085"])
def test_ndjson_value_with_unicode_line_separator_round_trips(tmp_path: Path, separator: str) -> None:
    target = tmp_path / "records.ndjson"
    records = [{"text": f"before{separator}after", "n": 1}, {"text": "plain", "n": 2}]

    assert write_ndjson(target, records) == 2
    # ensure_ascii=False writes the separator raw, which str.splitlines would split on.
    assert separator in target.read_text(encoding="utf-8")
    assert len(target.read_text(encoding="utf-8").splitlines()) > 2

    assert read_ndjson(target) == records
    assert list(iter_ndjson(target)) == records
    assert list(iter_ndjson_text(target.read_text(encoding="utf-8"))) == records


def test_write_json_round_trips_u2028(tmp_path: Path) -> None:
    target = tmp_path / "state.json"
    write_json(target, {"text": "a\u2028b"})
    assert json.loads(target.read_text(encoding="utf-8")) == {"text": "a\u2028b"}


def test_write_json_keeps_formatting_options(tmp_path: Path) -> None:
    target = tmp_path / "state.json"
    write_json(target, {"b": "é", "a": 1}, sort_keys=True, ensure_ascii=True)
    assert target.read_text(encoding="utf-8") == '{\n  "a": 1,\n  "b": "\\u00e9"\n}\n'
    write_json(target, {"b": "é"}, indent=None)
    assert target.read_text(encoding="utf-8") == '{"b": "é"}\n'


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_write_json_keeps_existing_file_mode(tmp_path: Path) -> None:
    target = tmp_path / "state.json"
    write_json(target, {"v": 1})
    target.chmod(0o640)
    write_json(target, {"v": 2})
    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    assert json.loads(target.read_text(encoding="utf-8")) == {"v": 2}


def test_strict_reader_raises_with_line_number(tmp_path: Path) -> None:
    target = tmp_path / "records.ndjson"
    target.write_text('{"a": 1}\n\nnot json\n', encoding="utf-8")
    with pytest.raises(_Error, match="line 3"):
        read_ndjson(target, error=_Error)
    target.write_text('{"a": 1}\n[1]\n', encoding="utf-8")
    with pytest.raises(_Error, match="line 2: expected object"):
        read_ndjson(target, error=_Error)


def test_lenient_reader_skips_bad_lines(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    target = tmp_path / "records.ndjson"
    target.write_text('{"a": 1}\nnot json\n[1]\n{"a": 2}\r\n', encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="docpull._jsonutil"):
        assert read_ndjson(target, lenient=True, skip_log_level=logging.WARNING) == [{"a": 1}, {"a": 2}]
    assert "line 2" in caplog.text and "line 3" in caplog.text
    assert read_ndjson(target, lenient=True, objects_only=False) == [{"a": 1}, [1], {"a": 2}]


def test_missing_file_raises_error(tmp_path: Path) -> None:
    with pytest.raises(_Error, match="Missing required file"):
        read_ndjson(tmp_path / "absent.ndjson", error=_Error)

