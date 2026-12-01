"""Gate the cheap heuristics on their labeled fixtures (scripts/eval_heuristics.py)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_eval() -> ModuleType:
    spec = importlib.util.spec_from_file_location("eval_heuristics", ROOT / "scripts" / "eval_heuristics.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("eval_heuristics", module)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def report() -> dict:
    return _load_eval().run()


def test_fixture_sizes_and_shapes() -> None:
    fixtures = ROOT / "tests" / "fixtures" / "heuristics"
    versions = [json.loads(line) for line in (fixtures / "versions.jsonl").read_text().splitlines()]
    conflicts = [json.loads(line) for line in (fixtures / "conflicts.jsonl").read_text().splitlines()]
    impact = [json.loads(line) for line in (fixtures / "impact.jsonl").read_text().splitlines()]
    assert len(versions) >= 300 and len(conflicts) >= 100 and len(impact) >= 90
    assert all({"url", "html_meta", "expected", "note"} <= set(row) for row in versions)
    assert all({"results", "expected_terms", "note"} <= set(row) for row in conflicts)
    assert all(row["expected"] in {"valid", "reworded", "stale", "contradicted"} for row in impact)
    # Both labels must be well represented, so precision and recall mean something.
    assert sum(row["expected"] is None for row in versions) >= 100
    assert sum(not row["expected_terms"] for row in conflicts) >= 40


@pytest.mark.parametrize(
    ("name", "floor"),
    [("versions", 0.95), ("conflicts", 0.95), ("impact_contradicted", 0.90)],
)
def test_precision_floors(report: dict, name: str, floor: float) -> None:
    entry = report["floors"][name]
    assert entry["floor"] == floor
    details = {"versions": report["versions"], "conflicts": report["conflicts"]}.get(name, report["impact"])
    assert entry["ok"], json.dumps(details["false_positives"], indent=2)


def test_every_prediction_names_a_rule(report: dict) -> None:
    assert (
        sum(r["predicted"] for r in report["versions"]["rules"].values()) == report["versions"]["predicted"]
    )
    assert (
        sum(r["predicted"] for r in report["conflicts"]["rules"].values()) == report["conflicts"]["predicted"]
    )
    impact = report["impact"]["statuses"]
    ruled = sum(r["predicted"] for r in report["impact"]["rules"].values())
    assert ruled >= impact["contradicted"]["predicted"] + impact["reworded"]["predicted"]


def test_cli_json_and_exit_code(capsys: pytest.CaptureFixture[str]) -> None:
    module = _load_eval()
    assert module.main(["--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert set(payload) >= {"versions", "conflicts", "impact", "floors"}
