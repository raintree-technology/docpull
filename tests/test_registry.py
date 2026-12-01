"""Pack recipes: export from a synced project, verified fetch, add, and drift reports."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from docpull import discovery_index, registry
from docpull import project as project_module
from docpull.cli import main
from docpull.project import init_project, load_project_config, sync_project
from docpull.registry import RegistryError, export_recipe, fetch_recipe, install_recipe, verify_recipe

PAGES = {
    "https://docs.alpha.example/retry": "# Retry\n\nWait 2 seconds.",
    "https://docs.alpha.example/auth": "# Auth\n\nUse a token.",
}
BASE = "https://registry.example/"


def _fake_sync(monkeypatch: pytest.MonkeyPatch, pages: dict[str, str]) -> None:
    async def fetch(**kwargs: Any) -> dict[str, Any]:
        source = kwargs["source"]
        records = [
            {
                "document_id": f"doc_{i}",
                "url": url,
                "title": url,
                "content": content,
                "content_hash": hashlib.sha256(content.encode()).hexdigest(),
                "metadata": {"docpull_project_source": source.name},
            }
            for i, (url, content) in enumerate(pages.items())
            if url.startswith(source.url.rstrip("/"))
        ]
        return {"records": records, "errors": [], "skips": [], "stats": {}}

    monkeypatch.setattr(project_module, "_sync_source", fetch)


def _publisher(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "publisher"
    init_project(name="publisher", source="https://docs.alpha.example/", root=root)
    config = load_project_config(root)
    pinned = config.sources[0].model_copy(update={"discovered_urls": sorted(PAGES)})
    project_module.save_project_config(root, config.model_copy(update={"sources": [pinned]}))
    _fake_sync(monkeypatch, PAGES)
    sync_project(root=root, run_id="publisher_run")
    return root


def _serve(monkeypatch: pytest.MonkeyPatch, recipe_bytes: bytes, sha256: str | None = None) -> None:
    index = {
        "schema_version": 1,
        "packs": {
            "alpha-docs": {
                "latest": "2026-10",
                "versions": {
                    "2026-10": {
                        "path": "packs/alpha-docs/2026-10.json",
                        "sha256": sha256 or hashlib.sha256(recipe_bytes).hexdigest(),
                    }
                },
            }
        },
    }
    files = {
        BASE + "index.json": json.dumps(index).encode(),
        BASE + "packs/alpha-docs/2026-10.json": recipe_bytes,
    }

    async def fake_fetch(url: str, limit: int) -> bytes:
        return files[url]

    monkeypatch.setattr(registry, "_fetch_bytes", fake_fetch)
    monkeypatch.setenv(registry.REGISTRY_URL_ENV, BASE)


def test_export_records_pinned_sources_and_page_hashes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recipe = export_recipe(_publisher(tmp_path, monkeypatch), "alpha-docs", "2026-10", "Alpha docs")
    [source] = recipe.sources
    assert source.discovered_urls == sorted(PAGES)
    assert recipe.expected[source.name] == {
        url: hashlib.sha256(content.encode()).hexdigest() for url, content in sorted(PAGES.items())
    }
    assert b"Wait 2 seconds" not in recipe.canonical()
    with pytest.raises(RegistryError, match="name"):
        export_recipe(tmp_path / "publisher", "Bad Name", "1")


def test_export_refuses_private_sources(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _publisher(tmp_path, monkeypatch)
    config = load_project_config(root)
    private = config.sources[0].model_copy(
        update={"auth": project_module.ProjectSourceAuth(type="bearer_env", env="TOKEN")}
    )
    project_module.save_project_config(root, config.model_copy(update={"sources": [private]}))
    with pytest.raises(RegistryError, match="auth"):
        export_recipe(root, "alpha-docs", "2026-10")


def test_fetch_verifies_sha256_and_resolves_latest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = export_recipe(_publisher(tmp_path, monkeypatch), "alpha-docs", "2026-10").canonical()
    _serve(monkeypatch, data)
    assert asyncio.run(fetch_recipe("alpha-docs@latest")).version == "2026-10"
    with pytest.raises(RegistryError, match="no version 2027"):
        asyncio.run(fetch_recipe("alpha-docs@2027"))
    with pytest.raises(RegistryError, match="no pack named"):
        asyncio.run(fetch_recipe("beta@1"))
    _serve(monkeypatch, data, sha256="0" * 64)
    with pytest.raises(RegistryError, match="sha256 mismatch"):
        asyncio.run(fetch_recipe("alpha-docs@2026-10"))


@pytest.mark.parametrize(
    "source",
    [
        {"name": "local", "url": "./secrets.sqlite", "type": "auto"},
        {"name": "typed", "url": "https://github.com/a/b", "type": "repo"},
        {"name": "plain", "url": "http://docs.example/", "type": "auto"},
    ],
)
def test_registry_recipes_only_allow_public_crawl_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: dict[str, str]
) -> None:
    payload = {
        "schema_version": 1,
        "name": "alpha-docs",
        "version": "2026-10",
        "sources": [source],
        "expected": {},
    }
    _serve(monkeypatch, json.dumps(payload).encode())
    with pytest.raises(RegistryError, match="Invalid recipe"):
        asyncio.run(fetch_recipe("alpha-docs@2026-10"))


def test_add_installs_syncs_and_reports_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data = export_recipe(_publisher(tmp_path, monkeypatch), "alpha-docs", "2026-10").canonical()
    _serve(monkeypatch, data)
    consumer = tmp_path / "consumer"
    init_project(name="consumer", root=consumer)
    monkeypatch.chdir(consumer)
    changed = {**PAGES, "https://docs.alpha.example/auth": "# Auth\n\nUse an API key."}
    _fake_sync(monkeypatch, changed)

    assert main(["add", "alpha-docs@2026-10"]) == 0
    assert "1/2 pages match" in capsys.readouterr().out
    [source] = load_project_config(consumer).sources
    assert source.discover is False and source.discovered_urls == sorted(PAGES)
    report = verify_recipe(consumer, "alpha-docs@2026-10")
    assert (report["matched"], report["changed"], report["missing"], report["new"]) == (1, 1, 0, 0)
    assert report["match_ratio"] == 0.5

    with pytest.raises(RegistryError, match="already has sources"):
        install_recipe(asyncio.run(fetch_recipe("alpha-docs@2026-10")), consumer)
    assert main(["registry", "verify", "alpha-docs@2026-10", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["matched"] == 1


def test_add_still_resolves_aliases_urls_and_typed_specs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_registry(*args: Any, **kwargs: Any) -> None:
        pytest.fail("non-registry source reached the registry")

    monkeypatch.setattr(discovery_index, "_fetch_bytes", no_registry)
    monkeypatch.setattr(registry, "_fetch_bytes", no_registry)
    root = tmp_path / "plain"
    init_project(name="plain", root=root)
    monkeypatch.chdir(root)
    assert main(["add", "react"]) == 0
    assert main(["add", "https://docs.gamma.example/"]) == 0
    assert main(["add", "npm:react@18.3.1"]) == 0
    assert main(["add", "owner/repo@v1"]) == 0
    assert len(load_project_config(root).sources) == 4


def _local_registry(tmp_path: Path, recipes: dict[str, bytes]) -> Path:
    root = tmp_path / "registry-checkout"
    versions = {}
    for version, data in recipes.items():
        path = root / "packs" / "alpha-docs" / f"{version}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        versions[version] = {
            "path": f"packs/alpha-docs/{version}.json",
            "sha256": hashlib.sha256(data).hexdigest(),
        }
    index = {"schema_version": 1, "packs": {"alpha-docs": {"latest": max(versions), "versions": versions}}}
    (root / "index.json").write_text(json.dumps(index), encoding="utf-8")
    return root


def test_ranges_resolve_against_local_registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    publisher = _publisher(tmp_path, monkeypatch)
    recipes = {v: export_recipe(publisher, "alpha-docs", v).canonical() for v in ("1.2.0", "1.4.0", "2.0.0")}
    root = _local_registry(tmp_path, recipes)
    assert asyncio.run(fetch_recipe("alpha-docs@^1", str(root))).version == "1.4.0"
    assert asyncio.run(fetch_recipe("alpha-docs@>=1.3,<2", f"file://{root}")).version == "1.4.0"
    assert asyncio.run(fetch_recipe("alpha-docs@latest", str(root))).version == "2.0.0"
    with pytest.raises(RegistryError, match="matching"):
        asyncio.run(fetch_recipe("alpha-docs@^3", str(root)))
    with pytest.raises(RegistryError, match="https:// URLs or local"):
        asyncio.run(fetch_recipe("alpha-docs@^1", "http://insecure.example/"))
    index = json.loads((root / "index.json").read_text(encoding="utf-8"))
    index["packs"]["alpha-docs"]["versions"]["1.4.0"]["path"] = "../../outside.json"
    (root / "index.json").write_text(json.dumps(index), encoding="utf-8")
    with pytest.raises(RegistryError, match="escapes"):
        asyncio.run(fetch_recipe("alpha-docs@1.4.0", str(root)))


def test_registry_install_cli_pins_resolved_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    publisher = _publisher(tmp_path, monkeypatch)
    root = _local_registry(tmp_path, {"1.4.0": export_recipe(publisher, "alpha-docs", "1.4.0").canonical()})
    consumer = tmp_path / "consumer"
    init_project(name="consumer", root=consumer)
    monkeypatch.chdir(consumer)
    assert main(["registry", "install", "alpha-docs@^1", "--registry", str(root)]) == 0
    assert "Resolved alpha-docs@^1 to alpha-docs@1.4.0" in capsys.readouterr().out
    assert verify_recipe(consumer, "alpha-docs@1.4.0")["matched"] == 2


def test_signed_index_is_required_when_a_key_is_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("cryptography")
    import base64

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    publisher = _publisher(tmp_path, monkeypatch)
    root = _local_registry(tmp_path, {"1.0.0": export_recipe(publisher, "alpha-docs", "1.0.0").canonical()})
    key = Ed25519PrivateKey.generate()
    key_path = tmp_path / "signing.pem"
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    public = base64.b64encode(
        key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    ).decode()
    monkeypatch.setenv(registry.REGISTRY_PUBLIC_KEY_ENV, public)
    with pytest.raises(RegistryError, match="unsigned"):
        asyncio.run(fetch_recipe("alpha-docs@1.0.0", str(root)))

    assert main(["registry", "sign", str(root / "index.json"), "--key", str(key_path)]) == 0
    assert asyncio.run(fetch_recipe("alpha-docs@1.0.0", str(root))).version == "1.0.0"

    (root / "index.json").write_text(
        (root / "index.json").read_text(encoding="utf-8") + " ", encoding="utf-8"
    )
    with pytest.raises(RegistryError, match="does not verify"):
        asyncio.run(fetch_recipe("alpha-docs@1.0.0", str(root)))


def test_default_registry_is_verified_with_the_embedded_key(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from docpull import registry

    monkeypatch.delenv("DOCPULL_REGISTRY_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("DOCPULL_REGISTRY_URL", raising=False)

    async def read(base: str, relative: str, limit: int) -> bytes:
        return b'{"schema_version": 1, "packs": {}}'

    async def unsigned(base: str, relative: str, limit: int) -> None:
        return None

    monkeypatch.setattr(registry, "_read_registry_file", read)
    monkeypatch.setattr(registry, "_read_optional_registry_file", unsigned)
    with pytest.raises(registry.RegistryError, match="signature|unsigned|sig"):
        asyncio.run(registry.fetch_recipe("stripe@latest"))


def test_private_registry_token_goes_only_to_private_registries(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, dict[str, str] | None]] = []

    async def fake_fetch(url: str, limit: int, headers: dict[str, str] | None = None) -> bytes:
        seen.append((url, headers))
        return b"{}"

    monkeypatch.setattr(registry, "_fetch_bytes", fake_fetch)
    monkeypatch.setenv(registry.REGISTRY_TOKEN_ENV, "secret-token")
    asyncio.run(registry._read_registry_file("https://packs.internal.example/", "index.json", 100))
    asyncio.run(registry._read_registry_file(registry.DEFAULT_REGISTRY_URL, "index.json", 100))
    assert seen[0][1] == {"Authorization": "Bearer secret-token"}
    assert seen[1][1] is None
    with pytest.raises(RegistryError, match="leaves the registry host"):
        asyncio.run(registry._read_registry_file("https://packs.internal.example/", "//evil.example/x", 100))
