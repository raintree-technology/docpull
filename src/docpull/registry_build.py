"""Build a public pack registry from a catalog of well-known sources.

``docpull registry build catalog.yaml --out REGISTRY_DIR`` syncs each catalog pack in
a scratch project, exports it as a recipe (sources, pinned URLs and content hashes,
never content), and writes ``packs/<name>/<version>.json`` plus ``index.json`` in the
layout ``docpull registry install`` reads. A new version is published only when a
pack's pinned pages or hashes changed, so a daily rebuild leaves unchanged packs
alone. With ``--key`` the index is signed (``docpull[provenance]``).

Catalog format::

    packs:
      - name: stripe
        description: Stripe API and product docs
        sources:
          - url: https://docs.stripe.com
            max_pages: 300
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import re
import tempfile
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, ValidationError

from .project import ProjectError, add_source, init_project, sync_project
from .registry import (
    PACK_NAME,
    PACK_VERSION,
    SCHEMA_VERSION,
    Recipe,
    RegistryError,
    export_recipe,
    sign_index,
)

logger = logging.getLogger(__name__)

DEFAULT_MAX_PAGES = 300


class CatalogSource(BaseModel):
    url: str
    name: str | None = None
    max_pages: int = Field(DEFAULT_MAX_PAGES, ge=1, le=5000)
    # Fetch exactly this page (pricing pages, terms, changelogs) instead of crawling the site.
    single: bool = False

    model_config = {"extra": "forbid"}


class CatalogPack(BaseModel):
    name: str = Field(pattern=rf"^{PACK_NAME}$")
    description: str = ""
    # Domain of the organization behind these sources. Verified when the domain
    # serves /.well-known/docpull-publisher.json listing this pack name.
    publisher: str | None = Field(default=None, pattern=r"^[a-z0-9.-]+\.[a-z]{2,}$")
    sources: list[CatalogSource] = Field(min_length=1)

    model_config = {"extra": "forbid"}


class Catalog(BaseModel):
    packs: list[CatalogPack] = Field(min_length=1)

    model_config = {"extra": "forbid"}


def load_catalog(path: Path) -> Catalog:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        catalog = Catalog.model_validate(data)
    except (OSError, yaml.YAMLError, ValidationError) as err:
        raise RegistryError(f"Invalid catalog {path}: {err}") from err
    names = [pack.name for pack in catalog.packs]
    if len(names) != len(set(names)):
        raise RegistryError("Catalog pack names must be unique")
    return catalog


def _read_index(out: Path) -> dict[str, Any]:
    path = out / "index.json"
    if not path.is_file():
        return {"schema_version": SCHEMA_VERSION, "packs": {}}
    index = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(index, dict) or index.get("schema_version") != SCHEMA_VERSION:
        raise RegistryError(f"{path} is not a schema_version {SCHEMA_VERSION} registry index")
    index.setdefault("packs", {})
    return index


def _latest_recipe(out: Path, entry: dict[str, Any] | None) -> Recipe | None:
    if not entry or not entry.get("latest"):
        return None
    version = (entry.get("versions") or {}).get(entry["latest"])
    if not isinstance(version, dict):
        return None
    path = out / str(version.get("path"))
    try:
        return Recipe.model_validate_json(path.read_bytes())
    except (OSError, ValidationError) as err:
        logger.warning("Previous recipe %s is unreadable; diffing against nothing: %s", path, err)
        return None


def _fingerprint(recipe: Recipe) -> Any:
    return (
        [(s.name, s.url, s.type, sorted(s.discovered_urls)) for s in recipe.sources],
        recipe.expected,
    )


def _next_version(base: str, existing: dict[str, Any]) -> str:
    """``YYYY.M.D``; a second build the same day gets ``YYYY.M.D-2`` and so on."""
    if base not in existing:
        return base
    suffix = 2
    while f"{base}-{suffix}" in existing:
        suffix += 1
    return f"{base}-{suffix}"


def build_pack(pack: CatalogPack, workdir: Path, version: str) -> Recipe:
    """Sync one catalog pack in ``workdir`` and export it as a recipe."""
    try:
        init_project(name=pack.name, root=workdir)
        for source in pack.sources:
            add_source(
                source.url,
                name=source.name,
                discover=not source.single,
                single=True if source.single else None,
                max_pages=source.max_pages,
                root=workdir,
            )
        run_id = f"registry_{version.replace('.', '_').replace('-', '_')}"
        # Pin the discovered page set so consumers fetch exactly the published pages.
        result = sync_project(root=workdir, run_id=run_id, update_discovery=True)
    except ProjectError as err:
        raise RegistryError(f"{pack.name}: {err}") from err
    if result.get("status") not in {"success", "partial"}:
        raise RegistryError(f"{pack.name}: sync finished with status {result.get('status')}")
    recipe = export_recipe(workdir, pack.name, version, pack.description)
    # Single-page sources pin their own URL, so consumers fetch that page and nothing else.
    single_urls = {source.url for source in pack.sources if source.single}
    pinned = [
        s.model_copy(update={"discovered_urls": [s.url]})
        if s.url in single_urls and not s.discovered_urls
        else s
        for s in recipe.sources
    ]
    return recipe.model_copy(update={"sources": pinned})


def build_registry(
    catalog: Catalog,
    out: Path,
    *,
    only: list[str] | None = None,
    version: str | None = None,
    key: Path | None = None,
    builder: Callable[[CatalogPack, Path, str], Recipe] = build_pack,
    verifier: Callable[[str, str], bool] | None = None,
) -> dict[str, Any]:
    """Build or refresh every catalog pack into ``out``; return a per-pack report."""
    today = date.today()
    base_version = version or f"{today.year}.{today.month}.{today.day}"
    if not re.fullmatch(PACK_VERSION, base_version):
        raise RegistryError(f"Invalid version {base_version!r}")
    out.mkdir(parents=True, exist_ok=True)
    index = _read_index(out)
    selected = [pack for pack in catalog.packs if not only or pack.name in only]
    unknown = sorted(set(only or []) - {pack.name for pack in catalog.packs})
    if unknown:
        raise RegistryError(f"Unknown catalog packs: {', '.join(unknown)}")
    report: list[dict[str, Any]] = []
    for pack in selected:
        entry = index["packs"].get(pack.name) or {"versions": {}}
        if pack.publisher:
            verified = (verifier or verify_publisher)(pack.publisher, pack.name)
            entry["publisher"] = {
                "domain": pack.publisher,
                "verified": verified,
                "checked": today.isoformat(),
            }
        else:
            entry.pop("publisher", None)
        pack_version = _next_version(base_version, entry.get("versions") or {})
        try:
            with tempfile.TemporaryDirectory(prefix=f"docpull-registry-{pack.name}-") as scratch:
                recipe = builder(pack, Path(scratch), pack_version)
                claims = claim_fingerprint(Path(scratch))
        except RegistryError as err:
            report.append({"name": pack.name, "status": "failed", "error": str(err)})
            continue
        pages = sum(len(hashes) for hashes in recipe.expected.values())
        if pages == 0:
            report.append({"name": pack.name, "status": "failed", "error": "no pages were locked"})
            continue
        previous = _latest_recipe(out, index["packs"].get(pack.name))
        if previous is not None and _fingerprint(previous) == _fingerprint(recipe):
            report.append(
                {"name": pack.name, "status": "unchanged", "version": previous.version, "pages": pages}
            )
            continue
        relative = f"packs/{pack.name}/{pack_version}.json"
        data = recipe.canonical()
        target = out / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        previous_claims = _read_claims_sidecar(out, index["packs"].get(pack.name))
        claims_relative = f"packs/{pack.name}/{pack_version}.claims.json"
        (out / claims_relative).write_text(json.dumps(claims, indent=2, sort_keys=True) + "\n", "utf-8")
        _record_change(
            out,
            pack.name,
            pack_version,
            page_diff(previous, recipe),
            claim_diff(previous_claims, claims) if previous is not None else None,
        )
        entry.setdefault("versions", {})[pack_version] = {
            "path": relative,
            "sha256": hashlib.sha256(data).hexdigest(),
            "pages": pages,
            "claims_path": claims_relative,
        }
        entry["latest"] = pack_version
        if pack.description:
            entry["description"] = pack.description
        index["packs"][pack.name] = entry
        report.append({"name": pack.name, "status": "published", "version": pack_version, "pages": pages})
    index_path = out / "index.json"
    index_path.write_text(json.dumps(index, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    write_changes_page(out, today)
    payload: dict[str, Any] = {"schema_version": SCHEMA_VERSION, "index": str(index_path), "packs": report}
    if key is not None:
        signature, public_key = sign_index(index_path, key)
        payload["signature"] = str(signature)
        payload["public_key"] = public_key
    return payload


# --- verified publishers -------------------------------------------------------

PUBLISHER_PROOF_PATH = "/.well-known/docpull-publisher.json"


def verify_publisher(domain: str, pack_name: str) -> bool:
    """True when ``https://<domain>/.well-known/docpull-publisher.json`` lists ``pack_name``.

    The file is ``{"packs": ["name", ...]}``. Only someone who controls the
    domain can publish it, so a listed pack is vouched for by that organization.
    """
    import asyncio

    from .discovery_index import DiscoveryIndexError, _fetch_bytes

    try:
        raw = asyncio.run(_fetch_bytes(f"https://{domain}{PUBLISHER_PROOF_PATH}", 65_536))
        data = json.loads(raw)
    except (DiscoveryIndexError, json.JSONDecodeError, UnicodeDecodeError) as err:
        # Most domains publish no proof file; that just means the pack is not vouched for.
        logger.debug("No publisher proof for %s: %s", domain, err)
        return False
    packs = data.get("packs") if isinstance(data, dict) else None
    return isinstance(packs, list) and pack_name in packs


# --- change pages --------------------------------------------------------------
# What changed per pack, without content: page URLs (already public in recipes)
# and claim counts from claim_id/value_key digests. No values, no text.

CHANGE_HISTORY = 100


def claim_fingerprint(project_root: Path) -> dict[str, str]:
    """``{claim_id: value_key}`` from the newest run under ``project_root``; digests only."""
    runs = sorted(
        (project_root / ".docpull" / "runs").glob("*/claims.jsonl"), key=lambda p: p.stat().st_mtime
    )
    if not runs:
        return {}
    fingerprint: dict[str, str] = {}
    for line in runs[-1].read_text(encoding="utf-8").split("\n"):
        if line.strip():
            claim = json.loads(line)
            fingerprint[str(claim["claim_id"])] = str(claim["value_key"])
    return fingerprint


def _read_claims_sidecar(out: Path, entry: dict[str, Any] | None) -> dict[str, str]:
    if not entry or not entry.get("latest"):
        return {}
    version = (entry.get("versions") or {}).get(entry["latest"]) or {}
    path = out / str(version.get("claims_path") or "")
    if not version.get("claims_path") or not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


def page_diff(previous: Recipe | None, current: Recipe) -> dict[str, Any]:
    def pages(recipe: Recipe | None) -> dict[str, str]:
        return {
            url: digest
            for hashes in (recipe.expected.values() if recipe else [])
            for url, digest in hashes.items()
        }

    old, new = pages(previous), pages(current)
    changed = sorted(url for url in old.keys() & new.keys() if old[url] != new[url])
    return {
        "added": sorted(new.keys() - old.keys())[:50],
        "removed": sorted(old.keys() - new.keys())[:50],
        "changed": changed[:50],
        "counts": {
            "added": len(new.keys() - old.keys()),
            "removed": len(old.keys() - new.keys()),
            "changed": len(changed),
            "total": len(new),
        },
    }


def claim_diff(previous: dict[str, str], current: dict[str, str]) -> dict[str, Any]:
    added = current.keys() - previous.keys()
    removed = previous.keys() - current.keys()
    changed = {key for key in previous.keys() & current.keys() if previous[key] != current[key]}
    level = "breaking" if removed or changed else "minor" if added else "none"
    return {"added": len(added), "removed": len(removed), "changed": len(changed), "level": level}


def _record_change(
    out: Path, name: str, version: str, pages: dict[str, Any], claims: dict[str, Any] | None
) -> None:
    path = out / "changes" / f"{name}.json"
    history: dict[str, Any] = {"name": name, "entries": []}
    if path.is_file():
        with contextlib.suppress(json.JSONDecodeError):
            history = json.loads(path.read_text(encoding="utf-8"))
    entry = {"version": version, "date": date.today().isoformat(), "pages": pages, "claims": claims}
    history["entries"] = [entry, *[e for e in history.get("entries", []) if e.get("version") != version]][
        :CHANGE_HISTORY
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(history, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def write_changes_page(out: Path, today: date, days: int = 7) -> Path:
    """``CHANGES.md``: every pack that changed in the last ``days`` days."""
    from datetime import timedelta

    since = (today - timedelta(days=days)).isoformat()
    rows = []
    for path in sorted((out / "changes").glob("*.json")):
        history = json.loads(path.read_text(encoding="utf-8"))
        for entry in history.get("entries", []):
            if str(entry.get("date") or "") >= since:
                rows.append((str(entry["date"]), str(history.get("name")), entry))
    lines = [f"# What changed in the last {days} days", "", f"Updated {today.isoformat()}.", ""]
    if not rows:
        lines.append("No pack changed.")
    else:
        lines += [
            "| Date | Pack | Version | Pages changed | Added | Removed | Claims |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
        for when, name, entry in sorted(rows, key=lambda row: (row[0], row[1]), reverse=True):
            counts = entry["pages"]["counts"]
            claims = entry.get("claims")
            claim_cell = (
                "first build"
                if claims is None
                else f"{claims['level']} ({claims['changed']} changed, {claims['added']} new, "
                f"{claims['removed']} gone)"
            )
            lines.append(
                f"| {when} | `{name}` | {entry['version']} | {counts['changed']} | {counts['added']}"
                f" | {counts['removed']} | {claim_cell} |"
            )
    lines += [
        "",
        "Per-pack history with the changed URLs: `changes/<pack>.json`. Claim counts come from",
        "digests; no page content or values are published.",
    ]
    target = out / "CHANGES.md"
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return target


__all__ = [
    "Catalog",
    "CatalogPack",
    "build_pack",
    "build_registry",
    "claim_diff",
    "claim_fingerprint",
    "load_catalog",
    "page_diff",
    "verify_publisher",
    "write_changes_page",
]
