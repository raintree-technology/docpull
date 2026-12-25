"""Shared pack recipes: pinned public sources plus the content hashes a publisher saw.

A recipe never carries fetched content. ``docpull add name@version`` downloads a
recipe from the registry, adds its sources, syncs them locally, and reports which
pages still match the published hashes. Pages change, so drift is reported, not
treated as an error.

The version may be a range (``name@^2``, ``name@>=2026.1``); it resolves against the
index and the installed recipe is pinned to the exact version chosen. A registry is
an HTTPS base URL or a local directory (for example a git checkout of a registry
repository). When ``DOCPULL_REGISTRY_PUBLIC_KEY`` is set, ``index.json`` must carry
a valid Ed25519 signature in ``index.json.sig``; the recipe sha256 chain does the rest.
The default registry is verified against the embedded ``DEFAULT_REGISTRY_PUBLIC_KEY``
whenever ``cryptography`` is installed (``docpull[provenance]``).
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

from pydantic import BaseModel, Field, ValidationError, field_validator

from . import __version__
from ._fileutil import atomic_write_bytes
from ._jsonutil import read_ndjson
from .discovery_index import DiscoveryIndexError, _fetch_bytes
from .project import (
    CRAWL_SOURCE_TYPES,
    ProjectError,
    ProjectSource,
    _config_edit_lock,
    _read_context_lock,
    _run_dir_for_id,
    find_project_root,
    load_project_config,
    project_paths,
    save_project_config,
    sync_project,
)

SCHEMA_VERSION = 1
REGISTRY_URL_ENV = "DOCPULL_REGISTRY_URL"
REGISTRY_PUBLIC_KEY_ENV = "DOCPULL_REGISTRY_PUBLIC_KEY"
# Bearer token for a private HTTPS registry. Never sent to the default public registry.
REGISTRY_TOKEN_ENV = "DOCPULL_REGISTRY_TOKEN"
DEFAULT_REGISTRY_URL = "https://raw.githubusercontent.com/raintree-technology/docpull-registry/main/"
# Ed25519 key that signs the default registry's index.json (public half only).
DEFAULT_REGISTRY_PUBLIC_KEY = "k2wv0zPUlj88D66zXXQD86Knnt66MoJN2ztFitdDg00="  # gitleaks:allow (public key)
MAX_INDEX_BYTES = 1_000_000
# About 110 bytes per page, so 10 MB covers roughly 90,000 pages.
MAX_RECIPE_BYTES = 10_000_000
PACK_NAME = r"[a-z0-9][a-z0-9-]{0,63}"
PACK_VERSION = r"[A-Za-z0-9._-]{1,32}"
PACK_RANGE = r"[A-Za-z0-9._\-^~<>=*|, ]{1,64}"
EXACT_REF = re.compile(rf"({PACK_NAME})@({PACK_VERSION})")
# What ``docpull add`` accepts: an exact version, ``latest``, or a version range.
REF = re.compile(rf"({PACK_NAME})@({PACK_RANGE})")


class RegistryError(ValueError):
    """Invalid recipe, registry entry, or project state."""


class RecipeSource(BaseModel):
    """A public crawl source; typed specs and local paths are refused."""

    name: str
    url: str
    type: str = "auto"
    discovered_urls: list[str] = Field(default_factory=list)

    model_config = {"extra": "forbid"}

    @field_validator("url")
    @classmethod
    def _https(cls, value: str) -> str:
        parsed = urlsplit(value)
        if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
            raise ValueError("recipe source URLs must be absolute https URLs without credentials")
        return value

    @field_validator("type")
    @classmethod
    def _crawl_type(cls, value: str) -> str:
        if value not in CRAWL_SOURCE_TYPES:
            raise ValueError(f"recipe sources must use a crawl type: {', '.join(CRAWL_SOURCE_TYPES)}")
        return value

    def project_source(self) -> ProjectSource:
        # Pinned URLs make the page set reproducible, so they replace live discovery.
        return ProjectSource(
            name=self.name,
            url=self.url,
            type=self.type,  # type: ignore[arg-type]
            discover=not self.discovered_urls,
            discovered_urls=self.discovered_urls,
        )


class Recipe(BaseModel):
    schema_version: int
    name: str = Field(pattern=rf"^{PACK_NAME}$")
    version: str = Field(pattern=rf"^{PACK_VERSION}$")
    description: str = ""
    docpull_version: str = ""
    sources: list[RecipeSource] = Field(min_length=1)
    expected: dict[str, dict[str, str]]

    model_config = {"extra": "forbid"}

    @field_validator("schema_version")
    @classmethod
    def _schema(cls, value: int) -> int:
        if value != SCHEMA_VERSION:
            raise ValueError(f"unsupported recipe schema_version {value}")
        return value

    def canonical(self) -> bytes:
        return (json.dumps(self.model_dump(mode="json"), indent=2, sort_keys=True) + "\n").encode()


def _locked_pages(root: Path) -> dict[str, dict[str, str]]:
    """Map each source to {url: content_hash} for the locked run."""
    paths = project_paths(root)
    lock = _read_context_lock(paths.context_lock)
    if not lock or not isinstance(lock.get("run_id"), str):
        raise RegistryError(f"No locked run in {root}; run `docpull sync` first")
    _, run_dir = _run_dir_for_id(paths, lock["run_id"])
    pages: dict[str, dict[str, str]] = {}
    for record in read_ndjson(run_dir / "documents.jsonl", error=ProjectError):
        metadata = record.get("metadata")
        source = metadata.get("docpull_project_source") if isinstance(metadata, dict) else None
        url, digest = record.get("url"), record.get("content_hash")
        if isinstance(source, str) and isinstance(url, str) and isinstance(digest, str):
            pages.setdefault(source, {})[url] = digest
    return pages


def export_recipe(root: Path, name: str, version: str, description: str = "") -> Recipe:
    """Build a recipe from a synced project's sources and locked page hashes."""
    try:
        root = find_project_root(root)
        config = load_project_config(root)
        pages = _locked_pages(root)
    except ProjectError as err:
        raise RegistryError(str(err)) from err
    private = [source.name for source in config.sources if source.auth]
    if private:
        raise RegistryError(f"Sources with auth cannot be shared: {', '.join(private)}")
    try:
        return Recipe(
            schema_version=SCHEMA_VERSION,
            name=name,
            version=version,
            description=description,
            docpull_version=__version__,
            sources=[
                RecipeSource(name=s.name, url=s.url, type=s.type, discovered_urls=s.discovered_urls)
                for s in config.sources
            ],
            expected={
                source.name: dict(sorted(pages.get(source.name, {}).items())) for source in config.sources
            },
        )
    except ValidationError as err:
        raise RegistryError(f"Project cannot be exported as a recipe: {err}") from err


def registry_url() -> str:
    url = os.environ.get(REGISTRY_URL_ENV) or DEFAULT_REGISTRY_URL
    return url if url.endswith("/") or not url.startswith("https://") else url + "/"


def _local_registry_file(base: str, relative: str) -> Path:
    if "://" in base and not base.startswith("file://"):
        raise RegistryError(f"Registries must be https:// URLs or local directories: {base}")
    root = Path(base.removeprefix("file://")).expanduser().resolve()
    target = (root / relative).resolve()
    if not target.is_relative_to(root):
        raise RegistryError(f"Registry path escapes the registry directory: {relative}")
    return target


def _registry_auth(base: str) -> dict[str, str] | None:
    token = os.environ.get(REGISTRY_TOKEN_ENV, "").strip()
    if not token or base.rstrip("/") == DEFAULT_REGISTRY_URL.rstrip("/"):
        return None
    return {"Authorization": f"Bearer {token}"}


async def _fetch_registry_bytes(base: str, relative: str, limit: int) -> bytes:
    url = urljoin(base, relative)
    if urlsplit(url).netloc != urlsplit(base).netloc:
        raise RegistryError(f"Registry path leaves the registry host: {relative}")
    auth = _registry_auth(base)
    return await (_fetch_bytes(url, limit, auth) if auth else _fetch_bytes(url, limit))


async def _read_registry_file(base: str, relative: str, limit: int) -> bytes:
    """Read ``relative`` from an HTTPS registry or a local registry directory."""
    if base.startswith("https://"):
        return await _fetch_registry_bytes(base, relative, limit)
    target = _local_registry_file(base, relative)
    if not target.is_file():
        raise RegistryError(f"Registry file not found: {target}")
    if target.stat().st_size > limit:
        raise RegistryError(f"{target} is larger than the {limit}-byte limit")
    return target.read_bytes()


async def _read_optional_registry_file(base: str, relative: str, limit: int) -> bytes | None:
    if base.startswith("https://"):
        try:
            return await _fetch_registry_bytes(base, relative, limit)
        except DiscoveryIndexError as err:
            if "HTTP 404" in str(err):
                return None
            raise
    if not _local_registry_file(base, relative).is_file():
        return None
    return await _read_registry_file(base, relative, limit)


def _crypto_available() -> bool:
    try:
        import cryptography.hazmat.primitives.asymmetric.ed25519  # noqa: F401
    except ImportError:
        return False
    return True


def _load_public_key(text: str) -> Any:
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError as err:  # pragma: no cover - depends on installed extras
        raise RegistryError("Signed registries need `pip install 'docpull[provenance]'`") from err
    try:
        return Ed25519PublicKey.from_public_bytes(base64.b64decode(text.strip(), validate=True))
    except (ValueError, TypeError) as err:
        raise RegistryError(f"{REGISTRY_PUBLIC_KEY_ENV} must be a base64 Ed25519 public key") from err


def verify_index_signature(index_bytes: bytes, signature: bytes | None, public_key: str) -> None:
    """Raise unless ``signature`` (base64 text) is a valid Ed25519 signature of ``index_bytes``."""
    key = _load_public_key(public_key)  # raises a RegistryError when cryptography is missing
    from cryptography.exceptions import InvalidSignature

    if signature is None:
        raise RegistryError("Registry index is unsigned (no index.json.sig) but a public key is configured")
    try:
        key.verify(base64.b64decode(signature.strip(), validate=True), index_bytes)
    except (InvalidSignature, ValueError) as err:
        raise RegistryError("Registry index signature does not verify; refusing the registry") from err


def sign_index(index_path: Path, private_key_path: Path) -> tuple[Path, str]:
    """Write ``index.json.sig`` for a registry index; return it and the base64 public key."""
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    except ImportError as err:  # pragma: no cover - depends on installed extras
        raise RegistryError("Signing needs `pip install 'docpull[provenance]'`") from err
    try:
        key = serialization.load_pem_private_key(private_key_path.read_bytes(), password=None)
    except (OSError, ValueError, TypeError) as err:
        raise RegistryError(f"Cannot load PEM private key {private_key_path}: {err}") from err
    if not isinstance(key, Ed25519PrivateKey):
        raise RegistryError("Registry signing keys must be Ed25519 (openssl genpkey -algorithm ed25519)")
    signature = base64.b64encode(key.sign(index_path.read_bytes())).decode() + "\n"
    sig_path = index_path.with_name(index_path.name + ".sig")
    sig_path.write_text(signature, encoding="ascii")
    public = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return sig_path, base64.b64encode(public).decode()


def _resolve_version(name: str, requested: str, pack: dict[str, Any]) -> str:
    versions = pack.get("versions") or {}
    if requested == "latest":
        return str(pack.get("latest") or "")
    if requested in versions:
        return requested
    from .versions import VersionConstraintError, best_match, is_constraint

    if not is_constraint(requested):
        return requested
    try:
        chosen = best_match(requested, list(versions))
    except VersionConstraintError as err:
        raise RegistryError(f"Invalid version range for {name}: {err}") from err
    if chosen is None:
        raise RegistryError(f"Registry has no version of {name} matching {requested!r}")
    return chosen


async def fetch_recipe(ref: str, base_url: str | None = None) -> Recipe:
    """Resolve ``name@version`` (or a range) through the registry index and verify the recipe."""
    recipe, _ = await _fetch_recipe(ref, base_url)
    return recipe


async def _fetch_recipe(ref: str, base_url: str | None = None) -> tuple[Recipe, dict[str, Any]]:
    match = REF.fullmatch(ref.strip())
    if not match:
        raise RegistryError(f"Pack references look like name@version: {ref!r}")
    name, requested = match.group(1), match.group(2).strip()
    base = base_url or registry_url()
    index_bytes = await _read_registry_file(base, "index.json", MAX_INDEX_BYTES)
    public_key = os.environ.get(REGISTRY_PUBLIC_KEY_ENV)
    if not public_key and base.rstrip("/") == DEFAULT_REGISTRY_URL.rstrip("/") and _crypto_available():
        public_key = DEFAULT_REGISTRY_PUBLIC_KEY
    if public_key:
        signature = await _read_optional_registry_file(base, "index.json.sig", 4096)
        verify_index_signature(index_bytes, signature, public_key)
    try:
        index = json.loads(index_bytes)
    except json.JSONDecodeError as err:
        raise RegistryError("Registry index is not valid JSON") from err
    if not isinstance(index, dict) or index.get("schema_version") != SCHEMA_VERSION:
        raise RegistryError(f"Unsupported registry index; expected schema_version {SCHEMA_VERSION}")
    pack = (index.get("packs") or {}).get(name)
    if not isinstance(pack, dict):
        raise RegistryError(f"Registry has no pack named {name}")
    version = _resolve_version(name, requested, pack)
    entry = (pack.get("versions") or {}).get(version)
    if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
        raise RegistryError(f"Registry has no version {version or 'latest'} of {name}")
    if not re.fullmatch(r"[0-9a-f]{64}", str(entry.get("sha256"))):
        raise RegistryError(f"Registry entry for {name}@{version} has no valid sha256")
    raw = await _read_registry_file(base, entry["path"], MAX_RECIPE_BYTES)
    if hashlib.sha256(raw).hexdigest() != entry["sha256"]:
        raise RegistryError(f"sha256 mismatch for {name}@{version}; refusing the recipe")
    try:
        recipe = Recipe.model_validate_json(raw)
    except ValidationError as err:
        raise RegistryError(f"Invalid recipe {name}@{version}: {err}") from err
    if (recipe.name, recipe.version) != (name, version):
        raise RegistryError(f"Registry served {recipe.name}@{recipe.version} for {name}@{version}")
    return recipe, pack


def _recipe_path(root: Path, name: str, version: str) -> Path:
    return project_paths(root).state / "registry" / f"{name}@{version}.json"


def install_recipe(recipe: Recipe, root: Path | None = None) -> dict[str, Any]:
    """Add a recipe's sources, sync them, and return the verification report."""
    try:
        project_root = find_project_root(root or Path.cwd())
        sources = [source.project_source() for source in recipe.sources]
        with _config_edit_lock(project_root):
            config = load_project_config(project_root)
            lock = _read_context_lock(project_paths(project_root).context_lock) or {}
            locked = {item.get("name") for item in lock.get("sources") or []}
            # An earlier install whose sync failed left these here, not yet locked: carry on from there.
            sources = [s for s in sources if s not in config.sources or s.name in locked]
            names = {source.name for source in config.sources}
            urls = {source.url for source in config.sources}
            clashes = [s.name for s in sources if s.name in names or s.url in urls]
            if clashes:
                raise RegistryError(
                    f"Project already has sources named or located like: {', '.join(clashes)}"
                )
            save_project_config(
                project_root, config.model_copy(update={"sources": [*config.sources, *sources]})
            )
    except (ProjectError, ValidationError) as err:
        raise RegistryError(str(err)) from err
    target = _recipe_path(project_root, recipe.name, recipe.version)
    atomic_write_bytes(target, recipe.canonical())
    try:
        sync_project(root=project_root)
    except ProjectError as err:
        raise RegistryError(f"Sources added, but sync failed: {err}") from err
    return verify_recipe(project_root, f"{recipe.name}@{recipe.version}")


def verify_recipe(root: Path, ref: str) -> dict[str, Any]:
    """Compare the locked run's pages for each recipe source with the published hashes."""
    match = EXACT_REF.fullmatch(ref)
    if not match:
        raise RegistryError(f"Pack references look like name@version: {ref!r}")
    try:
        project_root = find_project_root(root)
        path = _recipe_path(project_root, *match.groups())
        recipe = Recipe.model_validate_json(path.read_bytes())
        pages = _locked_pages(project_root)
    except FileNotFoundError as err:
        raise RegistryError(f"{ref} is not installed in this project; run `docpull add {ref}`") from err
    except (ProjectError, ValidationError) as err:
        raise RegistryError(str(err)) from err
    report: dict[str, Any] = {"pack": ref, "sources": {}}
    totals = {"expected": 0, "matched": 0, "changed": 0, "missing": 0, "new": 0}
    for name, expected in recipe.expected.items():
        got = pages.get(name, {})
        counts = {
            "expected": len(expected),
            "matched": sum(1 for url, digest in expected.items() if got.get(url) == digest),
            "changed": sum(1 for url, digest in expected.items() if url in got and got[url] != digest),
            "missing": sum(1 for url in expected if url not in got),
            "new": sum(1 for url in got if url not in expected),
        }
        report["sources"][name] = counts
        for key, value in counts.items():
            totals[key] += value
    report.update(totals)
    report["match_ratio"] = round(totals["matched"] / totals["expected"], 4) if totals["expected"] else 1.0
    return report


def _print_report(report: dict[str, Any]) -> None:
    print(
        f"{report['pack']}: {report['matched']}/{report['expected']} pages match the published hashes "
        f"({report['changed']} changed, {report['missing']} missing, {report['new']} new)"
    )


def run_add_recipe_cli(ref: str, *, registry: str | None = None, prog: str = "docpull add") -> int:
    try:
        recipe, pack = asyncio.run(_fetch_recipe(ref, registry))
        report = install_recipe(recipe)
    except (RegistryError, ValueError) as err:
        print(f"{prog}: {err}", file=sys.stderr)
        return 1
    if ref.split("@", 1)[1].strip() != recipe.version:
        print(f"Resolved {ref} to {recipe.name}@{recipe.version}")
    publisher = pack.get("publisher")
    if isinstance(publisher, dict) and publisher.get("domain"):
        state = "verified" if publisher.get("verified") is True else "not verified"
        print(f"Publisher: {publisher['domain']} ({state}, checked {publisher.get('checked', 'unknown')})")
    _print_report(report)
    return 0


def run_registry_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="docpull registry", description=__doc__.splitlines()[0])
    subparsers = parser.add_subparsers(dest="command", required=True)
    export = subparsers.add_parser("export", help="Write a recipe from this synced project")
    export.add_argument("--name", required=True)
    export.add_argument("--version", required=True)
    export.add_argument("--description", default="")
    export.add_argument("--out", type=Path, help="Recipe file (default: <name>@<version>.json)")
    verify = subparsers.add_parser("verify", help="Compare the latest sync with an installed recipe")
    verify.add_argument("ref", help="name@version")
    verify.add_argument("--json", action="store_true", dest="json_output")
    install = subparsers.add_parser("install", help="Install name@version or name@<range> from a registry")
    install.add_argument("ref", help="name@version, name@latest, or a range such as name@^2")
    install.add_argument(
        "--registry", help=f"HTTPS base URL or local registry directory (default: ${REGISTRY_URL_ENV})"
    )
    build = subparsers.add_parser(
        "build", help="Sync a catalog of public sources and publish changed recipes into a registry directory"
    )
    build.add_argument("catalog", type=Path, help="Catalog YAML (see registry/catalog.yaml)")
    build.add_argument("--out", type=Path, required=True, help="Registry directory to update")
    build.add_argument("--only", action="append", help="Build only this pack. Repeat as needed")
    build.add_argument("--version", help="Version for new recipes (default: today as YYYY.M.D)")
    build.add_argument("--key", type=Path, help="Sign index.json with this Ed25519 private key (PEM)")
    build.add_argument("--json", action="store_true", dest="json_output")
    sign = subparsers.add_parser("sign", help="Sign a registry index.json with an Ed25519 PEM key")
    sign.add_argument("index", type=Path, help="Path to the registry index.json")
    sign.add_argument("--key", type=Path, required=True, help="Ed25519 private key (PEM)")
    args = parser.parse_args(argv)
    if args.command == "install":
        return run_add_recipe_cli(args.ref, registry=args.registry, prog="docpull registry install")
    try:
        if args.command == "build":
            from .registry_build import build_registry, load_catalog

            payload = build_registry(
                load_catalog(args.catalog), args.out, only=args.only, version=args.version, key=args.key
            )
            if args.json_output:
                print(json.dumps(payload, indent=2, sort_keys=True))
            else:
                for item in payload["packs"]:
                    detail = item.get("error") or f"{item.get('version')} ({item.get('pages')} pages)"
                    print(f"{item['status']:10} {item['name']} {detail}")
            return 1 if any(item["status"] == "failed" for item in payload["packs"]) else 0
        if args.command == "sign":
            sig_path, public_key = sign_index(args.index, args.key)
            print(f"Wrote {sig_path}")
            print(f"Consumers set {REGISTRY_PUBLIC_KEY_ENV}={public_key}")
            return 0
        if args.command == "export":
            recipe = export_recipe(Path.cwd(), args.name, args.version, args.description)
            out = args.out or Path(f"{args.name}@{args.version}.json")
            data = recipe.canonical()
            atomic_write_bytes(out, data)
            pages = sum(len(pages) for pages in recipe.expected.values())
            print(f"Wrote {out}: {len(recipe.sources)} source(s), {pages} pages")
            print(f"sha256 {hashlib.sha256(data).hexdigest()}")
            unpinned = [s.name for s in recipe.sources if not s.discovered_urls]
            if unpinned:
                print(
                    f"warning: {', '.join(unpinned)} has no pinned URLs; run `docpull add URL --discover` "
                    "or sync with discovery so consumers fetch the same pages",
                    file=sys.stderr,
                )
        else:
            report = verify_recipe(Path.cwd(), args.ref)
            if args.json_output:
                print(json.dumps(report, indent=2, sort_keys=True))
            else:
                _print_report(report)
    except RegistryError as err:
        print(f"docpull registry: {err}", file=sys.stderr)
        return 1
    return 0


__all__ = [
    "Recipe",
    "RegistryError",
    "export_recipe",
    "fetch_recipe",
    "install_recipe",
    "run_registry_cli",
    "sign_index",
    "verify_index_signature",
    "verify_recipe",
]
