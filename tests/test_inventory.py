"""``docpull inventory``: CycloneDX and SPDX documents from the lock."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from docpull.inventory import build_inventory, run_inventory_cli

FIXTURE = Path(__file__).parents[1] / "sdk/js/test-fixtures/project"


@pytest.fixture
def project(tmp_path: Path) -> Path:
    shutil.copytree(FIXTURE, tmp_path / "p")
    (tmp_path / "p" / "docpull.yaml").write_text("name: demo\nsources: []\n", encoding="utf-8")
    return tmp_path / "p"


def test_cyclonedx_lists_every_locked_page(project: Path) -> None:
    bom = build_inventory(project, "cyclonedx")
    lock = json.loads((project / ".docpull/context.lock.json").read_text(encoding="utf-8"))
    assert (bom["bomFormat"], bom["specVersion"]) == ("CycloneDX", "1.6")
    assert bom["metadata"]["component"]["hashes"][0]["content"] == lock["lock_hash"]
    assert sorted(c["hashes"][0]["content"] for c in bom["components"]) == sorted(lock["content_hashes"])
    assert {c["type"] for c in bom["components"]} == {"data"}
    # Same lock, same serial number: the document is reproducible.
    assert build_inventory(project, "cyclonedx")["serialNumber"] == bom["serialNumber"]


def test_spdx_describes_every_locked_page(project: Path) -> None:
    doc = build_inventory(project, "spdx")
    assert doc["spdxVersion"] == "SPDX-2.3" and doc["dataLicense"] == "CC0-1.0"
    assert doc["creationInfo"]["created"].endswith("Z") and "." not in doc["creationInfo"]["created"]
    assert len(doc["packages"]) == len(doc["relationships"]) == 2
    assert all(p["checksums"][0]["algorithm"] == "SHA256" for p in doc["packages"])
    assert all(p["SPDXID"].startswith("SPDXRef-") for p in doc["packages"])


def test_cli_writes_file(project: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(project)
    out = tmp_path / "bom.json"
    assert run_inventory_cli(["--format", "cyclonedx", "--output", str(out)]) == 0
    assert json.loads(out.read_text(encoding="utf-8"))["bomFormat"] == "CycloneDX"
