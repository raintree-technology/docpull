"""``docpull inventory``: the locked web context as a CycloneDX or SPDX document.

Each locked page is one component (CycloneDX ``data``) or package (SPDX), with
its URL, the sha256 of the text the agent read, when it was fetched, and the
license or payment signals the page declared. Audit and supply-chain tools can
then list what an agent's context depended on next to its code dependencies.
Nothing is fetched; the inventory is built from the lock and its pinned run.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import uuid
from pathlib import Path
from typing import Any

from . import __version__

FORMATS = ("cyclonedx", "spdx", "record")
_NAMESPACE = uuid.UUID("6f1b2c43-5d0e-4f43-9d5c-6a8f0c2d7e11")


def _locked(root: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    from .project import ProjectError, _read_context_lock, project_paths

    paths = project_paths(root)
    lock = _read_context_lock(paths.context_lock)
    if lock is None:
        raise ProjectError(f"No context lock at {paths.context_lock}; run `docpull sync` first")
    run_id = lock.get("run_id")
    records: list[dict[str, Any]] = []
    documents = paths.runs / str(run_id) / "documents.jsonl" if run_id else None
    if documents is not None and documents.exists():
        for line in documents.read_text(encoding="utf-8").splitlines():
            if line.strip():
                records.append(json.loads(line))
    return lock, records


def _rights(record: dict[str, Any]) -> dict[str, Any]:
    metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
    meta = metadata.get("record") if isinstance(metadata, dict) else None
    rights = meta.get("rights") if isinstance(meta, dict) else None
    return rights if isinstance(rights, dict) else {}


def _serial(lock: dict[str, Any]) -> str:
    return str(uuid.uuid5(_NAMESPACE, str(lock.get("lock_hash") or "")))


def cyclonedx(lock: dict[str, Any], records: list[dict[str, Any]]) -> dict[str, Any]:
    """CycloneDX 1.6 JSON with one ``data`` component per locked page."""
    components = []
    for record in records:
        url = str(record.get("url") or "")
        properties = [
            {
                "name": "docpull:source",
                "value": str((record.get("metadata") or {}).get("docpull_project_source") or ""),
            },
            {"name": "docpull:fetched_at", "value": str(record.get("fetched_at") or "")},
        ]
        rights = _rights(record)
        for key in ("paywalled", "payment_required", "crawler_price", "rsl_license_url"):
            if rights.get(key):
                properties.append({"name": f"docpull:rights:{key}", "value": str(rights[key])})
        component: dict[str, Any] = {
            "type": "data",
            "bom-ref": str(record.get("document_id") or url),
            "name": url,
            "hashes": [{"alg": "SHA-256", "content": str(record.get("content_hash") or "")}],
            "externalReferences": [{"type": "website", "url": url}],
            "properties": [p for p in properties if p["value"]],
        }
        if record.get("title"):
            component["description"] = str(record["title"])[:500]
        if rights.get("license_url"):
            component["licenses"] = [
                {"license": {"name": "Declared by page", "url": str(rights["license_url"])}}
            ]
        components.append(component)
    return {
        "bomFormat": "CycloneDX",
        "specVersion": "1.6",
        "serialNumber": f"urn:uuid:{_serial(lock)}",
        "version": 1,
        "metadata": {
            "timestamp": lock.get("generated_at"),
            "tools": {"components": [{"type": "application", "name": "docpull", "version": __version__}]},
            "component": {
                "type": "data",
                "bom-ref": f"docpull-project:{lock.get('project')}",
                "name": str(lock.get("project") or "docpull-project"),
                "version": str(lock.get("run_id") or ""),
                "hashes": [{"alg": "SHA-256", "content": str(lock.get("lock_hash") or "")}],
            },
        },
        "components": components,
    }


def _spdx_id(text: str) -> str:
    return "SPDXRef-" + re.sub(r"[^A-Za-z0-9.-]", "-", text)[:120]


def spdx(lock: dict[str, Any], records: list[dict[str, Any]]) -> dict[str, Any]:
    """SPDX 2.3 JSON with one package per locked page."""
    packages = []
    relationships = []
    for record in records:
        url = str(record.get("url") or "")
        spdx_id = _spdx_id(str(record.get("document_id") or url))
        rights = _rights(record)
        notes = [f"fetched_at={record.get('fetched_at')}"]
        if rights.get("license_url"):
            notes.append(f"declared license: {rights['license_url']}")
        if rights.get("paywalled"):
            notes.append("paywalled")
        packages.append(
            {
                "SPDXID": spdx_id,
                "name": url,
                "downloadLocation": url,
                "filesAnalyzed": False,
                "checksums": [
                    {"algorithm": "SHA256", "checksumValue": str(record.get("content_hash") or "")}
                ],
                "licenseConcluded": "NOASSERTION",
                "licenseDeclared": "NOASSERTION",
                "copyrightText": "NOASSERTION",
                "primaryPackagePurpose": "OTHER",
                "comment": "; ".join(notes),
            }
        )
        relationships.append(
            {
                "spdxElementId": "SPDXRef-DOCUMENT",
                "relationshipType": "DESCRIBES",
                "relatedSpdxElement": spdx_id,
            }
        )
    # SPDX wants whole seconds in UTC: 2026-11-30T10:00:00Z.
    created = re.sub(r"\.\d+", "", str(lock.get("generated_at") or "")).replace("+00:00", "Z")
    return {
        "spdxVersion": "SPDX-2.3",
        "dataLicense": "CC0-1.0",
        "SPDXID": "SPDXRef-DOCUMENT",
        "name": f"{lock.get('project') or 'docpull-project'} web context",
        "documentNamespace": f"https://docpull.dev/spdx/{lock.get('project')}/{_serial(lock)}",
        "creationInfo": {"created": created, "creators": [f"Tool: docpull-{__version__}"]},
        "comment": f"run_id={lock.get('run_id')}; lock_hash={lock.get('lock_hash')}",
        "packages": packages,
        "relationships": relationships,
    }


def record(
    root: Path, lock: dict[str, Any], records: list[dict[str, Any]], citation_files: list[Path]
) -> dict[str, Any]:
    """What the agent knew: per page and per saved citation, the snapshot, claims, rights and fetch time.

    Each citation is checked against the locked page: ``matches_lock`` is false
    when the citation was made from a different version of the page than the
    one the lock pins. Claim values are included; page text is not.
    """
    from .claims import claims_in_span, run_claims
    from .impact import ImpactError, _load_inputs
    from .project import project_paths

    run_dir = project_paths(root).runs / str(lock.get("run_id") or "")
    claims = run_claims(run_dir) if lock.get("run_id") and run_dir.exists() else []
    by_url = {str(r.get("url") or ""): r for r in records}
    pages = [
        {
            "url": url,
            "fetched_at": r.get("fetched_at"),
            "content_hash": r.get("content_hash"),
            "source": (r.get("metadata") or {}).get("docpull_project_source"),
            "rights": _rights(r),
            "claims": sum(1 for c in claims if c["source"]["url"] == url),
        }
        for url, r in sorted(by_url.items())
    ]
    citations: list[dict[str, Any]] = []
    for path in citation_files:
        try:
            loaded, _ = _load_inputs([path], [])
        except ImpactError as err:
            raise ValueError(f"cannot read citations from {path}: {err}") from err
        for citation in loaded:
            url = str(citation.get("url") or "")
            page = by_url.get(url)
            start, end = citation.get("char_start"), citation.get("char_end")
            in_span = (
                claims_in_span(claims, url, start, end)
                if isinstance(start, int) and isinstance(end, int)
                else []
            )
            citations.append(
                {
                    "file": str(path),
                    "citation": citation.get("id"),
                    "url": url,
                    "char_start": start,
                    "char_end": end,
                    "locked": page is not None,
                    "matches_lock": bool(page)
                    and bool(citation.get("content_hash"))
                    and citation.get("content_hash") == (page or {}).get("content_hash"),
                    "fetched_at": (page or {}).get("fetched_at"),
                    "rights": _rights(page) if page else {},
                    "claims": [
                        {
                            "claim_id": c["claim_id"],
                            "entity": c["entity"]["name"],
                            "attribute": c["attribute"],
                            "value": c["value"],
                            "unit": c.get("unit"),
                        }
                        for c in in_span
                    ],
                }
            )
    return {
        "schema_version": 1,
        "kind": "docpull.context_record",
        "project": lock.get("project"),
        "run_id": lock.get("run_id"),
        "lock_hash": lock.get("lock_hash"),
        "locked_at": lock.get("generated_at"),
        "docpull_version": __version__,
        "pages": pages,
        "citations": citations,
        "summary": {
            "pages": len(pages),
            "claims": len(claims),
            "citations": len(citations),
            "citations_not_matching_lock": sum(1 for c in citations if not c["matches_lock"]),
            "pages_with_rights_signals": sum(1 for p in pages if p["rights"]),
        },
    }


def build_inventory(root: Path, fmt: str, citation_files: list[Path] | None = None) -> dict[str, Any]:
    if fmt not in FORMATS:
        raise ValueError(f"unknown inventory format {fmt!r}; choose from {', '.join(FORMATS)}")
    lock, records = _locked(root)
    if fmt == "record":
        return record(root, lock, records, citation_files or [])
    return cyclonedx(lock, records) if fmt == "cyclonedx" else spdx(lock, records)


def run_inventory_cli(argv: list[str] | None = None) -> int:
    from .project import ProjectError, find_project_root

    parser = argparse.ArgumentParser(
        prog="docpull inventory",
        description=(
            "Write the locked web context as a CycloneDX 1.6 or SPDX 2.3 document, or as a"
            " record of what the agent knew (--format record)"
        ),
    )
    parser.add_argument("--format", choices=FORMATS, default="cyclonedx")
    parser.add_argument(
        "--citations",
        type=Path,
        action="append",
        default=[],
        help="Saved answers or citation files to include in --format record. Repeat as needed",
    )
    parser.add_argument("--output", type=Path, default=None, help="File to write (default: stdout)")
    args = parser.parse_args(argv)
    try:
        document = build_inventory(find_project_root(Path.cwd()), args.format, args.citations)
    except (ProjectError, ValueError) as err:
        print(f"docpull inventory: {err}", file=sys.stderr)
        return 2
    text = json.dumps(document, indent=2, ensure_ascii=False) + "\n"
    if args.output:
        args.output.write_text(text, encoding="utf-8")
        pages = len(document.get("components") or document.get("packages") or document.get("pages") or [])
        print(f"Wrote {args.format} inventory with {pages} pages to {args.output}")
    else:
        sys.stdout.write(text)
    return 0


__all__ = ["FORMATS", "build_inventory", "cyclonedx", "record", "run_inventory_cli", "spdx"]
