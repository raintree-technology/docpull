"""Reliance index: which saved outputs depend on which claims and pages.

Agents save query results, answers and basis files that cite locked passages.
The reliance index reads those files (``ci.citations`` in ``docpull.yaml`` plus
any paths given), maps every citation to the claims inside its span, and
writes ``.docpull/reliance.json``::

    {"claims": {"clm_…": [{"file": "answers/pricing.json", "citation": "cite_…"}]},
     "urls":   {"https://…": [...]}}

``docpull diff --claims`` and ``docpull reliance --claim`` use it to name the
outputs a changed fact affects.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path
from typing import Any

from .time_utils import utc_now_iso

logger = logging.getLogger(__name__)

RELIANCE_SCHEMA_VERSION = 1
RELIANCE_FILENAME = "reliance.json"


def _citations_in(path: Path) -> list[dict[str, Any]]:
    from .impact import ImpactError, _load_inputs

    try:
        citations, _basis = _load_inputs([path], [])
    except ImpactError as err:
        logger.warning("Skipping citations file %s: %s", path, err)
        return []
    return citations


def build_reliance(root: Path | None = None, paths: list[Path] | None = None) -> dict[str, Any]:
    from .claims import claims_in_span, run_claims
    from .project import (
        ProjectError,
        _run_dir_for_id,
        find_project_root,
        load_project_config,
        project_paths,
    )

    project_root = find_project_root(root or Path.cwd())
    config = load_project_config(project_root)
    proj_paths = project_paths(project_root)
    files = [project_root / item for item in config.ci.citations] + [Path(p) for p in paths or []]
    claims_by_run: dict[str, list[dict[str, Any]]] = {}
    by_claim: dict[str, list[dict[str, Any]]] = {}
    by_url: dict[str, list[dict[str, Any]]] = {}
    scanned = []
    for file in files:
        if not file.exists():
            continue
        try:
            label = str(file.resolve().relative_to(project_root))
        except ValueError:
            label = str(file.resolve())
        scanned.append(label)
        for citation in _citations_in(file):
            url = str(citation.get("url") or "")
            if not url:
                continue
            ref = {"file": label, "citation": citation.get("id")}
            by_url.setdefault(url, []).append(ref)
            run_id = str(citation.get("pack_version") or "")
            start, end = citation.get("char_start"), citation.get("char_end")
            if not run_id or not isinstance(start, int) or not isinstance(end, int):
                continue
            if run_id not in claims_by_run:
                try:
                    _, run_dir = _run_dir_for_id(proj_paths, run_id)
                except ProjectError as err:
                    logger.warning("Skipping citations in %s with unusable run id %r: %s", label, run_id, err)
                    claims_by_run[run_id] = []
                    continue
                claims_by_run[run_id] = run_claims(run_dir) if run_dir.exists() else []
            for claim in claims_in_span(claims_by_run[run_id], url, start, end):
                by_claim.setdefault(claim["claim_id"], []).append({**ref, "attribute": claim["attribute"]})
    payload = {
        "schema_version": RELIANCE_SCHEMA_VERSION,
        "generated_at": utc_now_iso(),
        "files": scanned,
        "claims": by_claim,
        "urls": by_url,
    }
    target = proj_paths.state / RELIANCE_FILENAME
    target.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return payload


def load_reliance(project_root: Path) -> dict[str, Any] | None:
    from .project import project_paths

    path = project_paths(project_root).state / RELIANCE_FILENAME
    if not path.exists():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        logger.warning("Ignoring unreadable reliance index %s: %s", path, err)
        return None
    return value if isinstance(value, dict) else None


def annotate_claim_diff(diff: dict[str, Any], reliance: dict[str, Any] | None) -> dict[str, Any]:
    """Add ``relied_on_by`` to changed and removed claims, and an ``affected_outputs`` count."""
    if not reliance:
        return diff
    by_claim = reliance.get("claims") or {}
    affected: set[str] = set()
    for item in diff.get("changed", []) + diff.get("validity_changed", []):
        refs = by_claim.get(item["new"]["claim_id"]) or []
        if refs:
            item["relied_on_by"] = refs
            affected.update(ref["file"] for ref in refs)
    for item in diff.get("removed", []):
        refs = by_claim.get(item["claim_id"]) or []
        if refs:
            item["relied_on_by"] = refs
            affected.update(ref["file"] for ref in refs)
    diff["summary"]["affected_outputs"] = len(affected)
    return diff


def run_reliance_cli(argv: list[str] | None = None) -> int:
    from .project import ProjectError

    parser = argparse.ArgumentParser(
        prog="docpull reliance",
        description="Index which saved outputs cite which claims and pages (.docpull/reliance.json)",
    )
    parser.add_argument("paths", nargs="*", type=Path, help="Extra citation files beyond ci.citations")
    parser.add_argument("--claim", help="Show the outputs that rely on this claim id")
    parser.add_argument("--url", help="Show the outputs that cite this URL")
    parser.add_argument("--json", action="store_true", dest="json_output")
    args = parser.parse_args(argv)
    try:
        payload = build_reliance(paths=args.paths)
    except ProjectError as err:
        print(f"docpull reliance: {err}", file=sys.stderr)
        return 1
    if args.claim or args.url:
        refs = payload["claims"].get(args.claim, []) if args.claim else payload["urls"].get(args.url, [])
        if args.json_output:
            print(json.dumps(refs, indent=2))
        else:
            for ref in refs:
                print(f"- {ref['file']}" + (f" ({ref['citation']})" if ref.get("citation") else ""))
            if not refs:
                print("Nothing relies on it.")
        return 0
    if args.json_output:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(
            f"Indexed {len(payload['files'])} files: {len(payload['claims'])} claims and "
            f"{len(payload['urls'])} URLs are relied on. Wrote .docpull/{RELIANCE_FILENAME}"
        )
    return 0


__all__ = ["annotate_claim_diff", "build_reliance", "load_reliance", "run_reliance_cli"]
