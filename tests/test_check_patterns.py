"""Unit tests for scripts/check_patterns.py, the AST guard for IO and error patterns."""

from __future__ import annotations

import importlib.util
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("check_patterns", ROOT / "scripts" / "check_patterns.py")
assert _spec is not None and _spec.loader is not None
check_patterns = importlib.util.module_from_spec(_spec)
sys.modules["check_patterns"] = check_patterns
_spec.loader.exec_module(check_patterns)


def rules(source: str, path: str = "src/docpull/example.py") -> list[str]:
    return [f.rule for f in check_patterns.check_source(textwrap.dedent(source), path)]


# -- splitlines-read ----------------------------------------------------------


def test_splitlines_on_read_text_is_flagged() -> None:
    assert rules("lines = path.read_text(encoding='utf-8').splitlines()\n") == ["splitlines-read"]


def test_splitlines_on_variable_read_from_ndjson_is_flagged() -> None:
    source = """
    def load(root):
        target = root / "documents.ndjson"
        text = target.read_text(encoding="utf-8")
        return text.splitlines()
    """
    assert rules(source) == ["splitlines-read"]


def test_splitlines_on_variable_read_from_other_file_is_allowed() -> None:
    source = """
    def load(root):
        text = (root / "README.md").read_text(encoding="utf-8")
        return text.splitlines()
    """
    assert rules(source) == []


def test_split_on_newline_is_allowed() -> None:
    assert rules("lines = path.read_text(encoding='utf-8').split('\\n')\n") == []


def test_splitlines_on_other_strings_is_allowed() -> None:
    assert rules("lines = body.splitlines()\n") == []


# -- json-loads-loop ------------------------------------------------------------


@pytest.mark.parametrize(
    "loop",
    [
        "for line in text.split('\\n'):\n    out.append(json.loads(line))\n",
        "for line in text.splitlines():\n    out.append(json.loads(line))\n",
        "for i, line in enumerate(text.split('\\n'), start=1):\n    out.append(json.loads(line))\n",
        "out = [json.loads(line) for line in text.split('\\n') if line]\n",
        "out = [json.loads(line) for line in handle.readlines()]\n",
        "with path.open() as handle:\n    for line in handle:\n        out.append(json.loads(line))\n",
        "with open(path) as fh:\n    out = [json.loads(l) for l in fh]\n",
        "for line in sys.stdin:\n    out.append(json.loads(line))\n",
        "lines = text.split('\\n')\nfor line in lines:\n    out.append(json.loads(line))\n",
    ],
)
def test_json_loads_over_lines_is_flagged(loop: str) -> None:
    assert rules(loop) == ["json-loads-loop"]


def test_json_loads_over_other_iterables_is_allowed() -> None:
    assert rules("for blob in blobs:\n    out.append(json.loads(blob))\n") == []


def test_json_loads_loop_is_allowed_in_jsonutil() -> None:
    loop = "for line in text.split('\\n'):\n    out.append(json.loads(line))\n"
    assert rules(loop, path="src/docpull/_jsonutil.py") == []


# -- json-write-text ------------------------------------------------------------


@pytest.mark.parametrize(
    "write",
    [
        "path.write_text(json.dumps(payload) + '\\n', encoding='utf-8')\n",
        "path.write_bytes(json.dumps(payload).encode())\n",
        "text = json.dumps(payload, indent=2)\npath.write_text(text)\n",
        "(root / 'state.json').write_text(text)\n",
        "(root / 'records.ndjson').write_text(''.join(lines))\n",
        "with open(path, 'w') as fh:\n    json.dump(payload, fh)\n",
        "with path.open('w', encoding='utf-8') as fh:\n    fh.write(json.dumps(row) + '\\n')\n",
    ],
)
def test_json_write_in_place_is_flagged(write: str) -> None:
    assert rules(write) == ["json-write-text"]


@pytest.mark.parametrize(
    "write",
    [
        "(root / 'notes.md').write_text(markdown)\n",
        "json.dump(payload, sys.stdout, indent=2)\n",
        "with path.open('a') as fh:\n    fh.write(json.dumps(row) + '\\n')\n",
        "write_json(path, payload)\n",
        "atomic_write_text(path, json.dumps(payload))\n",
    ],
)
def test_other_writes_are_allowed(write: str) -> None:
    assert rules(write) == []


def test_json_write_is_allowed_in_fileutil() -> None:
    assert rules("path.write_text(json.dumps(payload))\n", path="src/docpull/_fileutil.py") == []


# -- allow comments -----------------------------------------------------------


def test_allow_with_reason_suppresses_one_rule_on_its_line() -> None:
    source = "path.write_text(json.dumps(p))  # check-patterns: allow json-write-text - fixture for a test\n"
    assert rules(source) == []


def test_allow_without_reason_is_an_error() -> None:
    source = "path.write_text(json.dumps(p))  # check-patterns: allow json-write-text\n"
    assert rules(source) == ["allow", "json-write-text"]


def test_allow_for_unknown_rule_is_an_error() -> None:
    source = "path.write_text(json.dumps(p))  # check-patterns: allow everything - because\n"
    assert rules(source) == ["allow", "json-write-text"]


def test_allow_for_a_different_rule_does_not_suppress() -> None:
    source = "path.write_text(json.dumps(p))  # check-patterns: allow json-loads-loop - wrong rule\n"
    assert rules(source) == ["json-write-text"]


# -- noqa-reason ----------------------------------------------------------------


def test_noqa_ble001_needs_a_reason() -> None:
    source = """
    try:
        run()
    except Exception:  # noqa: BLE001
        pass
    """
    assert rules(source) == ["noqa-reason"]


def test_noqa_ble001_with_reason_passes() -> None:
    source = """
    try:
        run()
    except Exception:  # noqa: BLE001 - pypdf raises arbitrary errors on malformed files
        pass
    """
    assert rules(source) == []


# -- CLI ------------------------------------------------------------------------


def test_main_reports_findings_and_exit_code(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    bad = tmp_path / "bad.py"
    bad.write_text("x = p.read_text().splitlines()\n", encoding="utf-8")
    good = tmp_path / "good.py"
    good.write_text("x = 1\n", encoding="utf-8")
    assert check_patterns.main([str(good)]) == 0
    assert check_patterns.main([str(bad)]) == 1
    assert "splitlines-read" in capsys.readouterr().out


def test_repository_is_clean() -> None:
    findings = [
        str(f)
        for path in check_patterns.iter_files(check_patterns.DEFAULT_PATHS)
        for f in check_patterns.check_source(path.read_text(encoding="utf-8"), str(path.relative_to(ROOT)))
    ]
    assert findings == []


def test_no_allow_comments_in_src() -> None:
    allows = [
        f"{path}:{number}"
        for path in (ROOT / "src").rglob("*.py")
        for number, line in enumerate(path.read_text(encoding="utf-8").split("\n"), start=1)
        if "check-patterns: allow" in line
    ]
    assert allows == []
