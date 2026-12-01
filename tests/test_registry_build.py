"""`docpull registry build`: catalog -> recipes + index, publish only on change."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from docpull import project as project_module
from docpull.cli import main
from docpull.registry import SCHEMA_VERSION, Recipe, RecipeSource, RegistryError, fetch_recipe
from docpull.registry_build import Catalog, CatalogPack, build_pack, build_registry, load_catalog
from tests.test_project_lifecycle import _install_site

CATALOG = Catalog.model_validate(
    {
        "packs": [
            {
                "name": "alpha",
                "description": "Alpha docs",
                "sources": [{"url": "https://a.example.com/docs"}],
            },
            {"name": "beta", "sources": [{"url": "https://b.example.com/docs"}]},
        ]
    }
)


def _fake_builder(pages: dict[str, dict[str, str]]):
    def build(pack: CatalogPack, _workdir: Path, version: str) -> Recipe:
        if pack.name not in pages:
            raise RegistryError(f"{pack.name}: sync failed")
        url = pack.sources[0].url
        return Recipe(
            schema_version=SCHEMA_VERSION,
            name=pack.name,
            version=version,
            description=pack.description,
            sources=[RecipeSource(name="docs", url=url, discovered_urls=sorted(pages[pack.name]))],
            expected={"docs": pages[pack.name]},
        )

    return build


def test_build_publishes_then_skips_unchanged_then_versions_changes(tmp_path: Path) -> None:
    pages = {"alpha": {"https://a.example.com/docs/1": "h1"}, "beta": {"https://b.example.com/docs/1": "h2"}}
    out = tmp_path / "registry"

    first = build_registry(CATALOG, out, version="2026.11.30", builder=_fake_builder(pages))
    assert [(p["name"], p["status"], p["version"]) for p in first["packs"]] == [
        ("alpha", "published", "2026.11.30"),
        ("beta", "published", "2026.11.30"),
    ]
    index = json.loads((out / "index.json").read_text(encoding="utf-8"))
    assert index["packs"]["alpha"]["latest"] == "2026.11.30"
    assert index["packs"]["alpha"]["description"] == "Alpha docs"

    second = build_registry(CATALOG, out, version="2026.12.1", builder=_fake_builder(pages))
    assert {p["status"] for p in second["packs"]} == {"unchanged"}

    pages["alpha"]["https://a.example.com/docs/1"] = "h1-changed"
    third = build_registry(CATALOG, out, version="2026.11.30", builder=_fake_builder(pages))
    alpha = next(p for p in third["packs"] if p["name"] == "alpha")
    assert alpha == {"name": "alpha", "status": "published", "version": "2026.11.30-2", "pages": 1}

    # The output is a registry `docpull registry install` can read directly.
    recipe = asyncio.run(fetch_recipe("alpha@latest", str(out)))
    assert recipe.version == "2026.11.30-2"
    assert recipe.expected["docs"] == {"https://a.example.com/docs/1": "h1-changed"}


def test_build_reports_failures_and_keeps_going(tmp_path: Path) -> None:
    pages = {"beta": {"https://b.example.com/docs/1": "h2"}}
    payload = build_registry(CATALOG, tmp_path, version="1.0.0", builder=_fake_builder(pages))
    statuses = {p["name"]: p["status"] for p in payload["packs"]}
    assert statuses == {"alpha": "failed", "beta": "published"}
    with pytest.raises(RegistryError, match="Unknown catalog packs"):
        build_registry(CATALOG, tmp_path, only=["gamma"], builder=_fake_builder(pages))


def test_build_pack_syncs_and_pins_pages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_site(
        monkeypatch,
        {"https://a.example.com/docs": "Alpha root.", "https://a.example.com/docs/guide": "Alpha guide."},
    )

    async def discover(**_kwargs: object) -> list[str]:
        return ["https://a.example.com/docs", "https://a.example.com/docs/guide"]

    monkeypatch.setattr(project_module, "_discover_source_urls", discover)
    recipe = build_pack(CATALOG.packs[0], tmp_path / "work", "2026.11.30")
    assert recipe.sources[0].discovered_urls
    assert sum(len(h) for h in recipe.expected.values()) == 2


def test_shipped_catalog_is_valid_and_cli_builds(tmp_path: Path) -> None:
    catalog = load_catalog(Path(__file__).resolve().parents[1] / "registry" / "catalog.yaml")
    assert len(catalog.packs) >= 20
    bad = tmp_path / "bad.yaml"
    bad.write_text("packs:\n  - name: Bad Name\n    sources: []\n", encoding="utf-8")
    assert main(["registry", "build", str(bad), "--out", str(tmp_path / "out")]) == 1


def test_single_catalog_source_pins_only_its_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _install_site(
        monkeypatch,
        {
            "https://p.example.com/pricing": "Pro plan costs $20 per month.",
            "https://p.example.com/other": "x",
        },
    )
    pack = CatalogPack.model_validate(
        {"name": "pricing", "sources": [{"url": "https://p.example.com/pricing", "single": True}]}
    )
    recipe = build_pack(pack, tmp_path / "work", "2026.11.30")
    assert recipe.sources[0].discovered_urls == ["https://p.example.com/pricing"]
    assert list(recipe.expected[recipe.sources[0].name]) == ["https://p.example.com/pricing"]
    assert "https://p.example.com/other" not in seen.urls
    # A consumer's project source fetches the pinned page, not a crawl.
    assert recipe.sources[0].project_source().discovered_urls == ["https://p.example.com/pricing"]


def test_build_writes_content_free_change_pages(tmp_path: Path) -> None:
    pages = {"alpha": {"https://a.example.com/docs/1": "h1"}, "beta": {"https://b.example.com/docs/1": "h2"}}
    out = tmp_path / "registry"
    build_registry(CATALOG, out, version="2026.11.30", builder=_fake_builder(pages))
    pages["alpha"]["https://a.example.com/docs/1"] = "h1-changed"
    pages["alpha"]["https://a.example.com/docs/2"] = "h3"
    build_registry(CATALOG, out, version="2026.12.1", builder=_fake_builder(pages))

    history = json.loads((out / "changes" / "alpha.json").read_text(encoding="utf-8"))
    latest, first = history["entries"]
    assert latest["version"] == "2026.12.1"
    assert latest["pages"]["changed"] == ["https://a.example.com/docs/1"]
    assert latest["pages"]["added"] == ["https://a.example.com/docs/2"]
    assert latest["pages"]["counts"] == {"added": 1, "removed": 0, "changed": 1, "total": 2}
    assert first["claims"] is None  # first build has nothing to compare
    page = (out / "CHANGES.md").read_text(encoding="utf-8")
    assert "`alpha` | 2026.12.1 | 1 | 1 | 0" in page
    # Hashes and URLs only: no page text reaches the registry.
    assert "h1-changed" not in page


def test_claim_diff_levels() -> None:
    from docpull.registry_build import claim_diff

    assert claim_diff({"a": "1"}, {"a": "1"})["level"] == "none"
    assert claim_diff({"a": "1"}, {"a": "1", "b": "2"})["level"] == "minor"
    assert claim_diff({"a": "1"}, {"a": "2"}) == {"added": 0, "removed": 0, "changed": 1, "level": "breaking"}


def test_publisher_verification_is_recorded_in_the_index(tmp_path: Path) -> None:
    catalog = Catalog.model_validate(
        {
            "packs": [
                {
                    "name": "alpha",
                    "publisher": "a.example.com",
                    "sources": [{"url": "https://a.example.com/docs"}],
                }
            ]
        }
    )
    pages = {"alpha": {"https://a.example.com/docs/1": "h1"}}
    out = tmp_path / "registry"
    checked: list[tuple[str, str]] = []

    def verifier(domain: str, name: str) -> bool:
        checked.append((domain, name))
        return True

    build_registry(catalog, out, version="1.0.0", builder=_fake_builder(pages), verifier=verifier)
    index = json.loads((out / "index.json").read_text(encoding="utf-8"))
    assert checked == [("a.example.com", "alpha")]
    assert index["packs"]["alpha"]["publisher"]["verified"] is True

    # A later failed proof downgrades the pack even when nothing else changed.
    build_registry(catalog, out, version="1.0.1", builder=_fake_builder(pages), verifier=lambda d, n: False)
    index = json.loads((out / "index.json").read_text(encoding="utf-8"))
    assert index["packs"]["alpha"]["publisher"]["verified"] is False
