"""Every scenario in tests/scenarios replays offline with all its expects met."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.scenario import ScenarioError, load_scenario, run_scenario

SCENARIOS = sorted((Path(__file__).parent / "scenarios").glob("*.yaml"))


@pytest.mark.parametrize("path", SCENARIOS, ids=[path.stem for path in SCENARIOS])
def test_scenario_passes(path: Path, tmp_path: Path) -> None:
    passed = run_scenario(load_scenario(path), tmp_path)
    assert passed, (tmp_path / "REPORT.md").read_text()


def test_invalid_scenario_names_the_bad_field(tmp_path: Path) -> None:
    path = tmp_path / "bad.yaml"
    path.write_text("name: x\nsteps:\n  - run: sync\n    expect: {lock: gone}\n")
    with pytest.raises(ScenarioError, match=r"steps\.0\.expect\.lock"):
        load_scenario(path)
