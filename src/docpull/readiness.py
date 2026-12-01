"""Source readiness: map what the last sync recorded onto AgentReady practices.

This is a local read of a project run. It never fetches anything. Every check
reports ``unknown`` when the run did not record the signal it needs, so a
``pass`` always rests on recorded evidence.

Practice IDs follow AgentReady v2.0 (https://agentready.org). The IDs changed
between spec versions before, so every check carries ``spec: agentready-2.0``.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

READINESS_SCHEMA_VERSION = 1
SPEC_VERSION = "agentready-2.0"
SPEC_URL = "https://agentready.org"

MUST = "MUST"
SHOULD = "SHOULD"
MAY = "MAY"

PASS = "pass"
FAIL = "fail"
UNKNOWN = "unknown"

# (id, strength, title) in report order.
CHECKS: tuple[tuple[str, str, str], ...] = (
    ("AR-FIND-01", MUST, "Agents allowed by robots.txt and bot protection"),
    ("AR-FIND-03", SHOULD, "Pages listed in sitemap.xml"),
    ("AR-FIND-04", MAY, "Publishes /.well-known/ai-catalog.json"),
    ("AR-READ-01", MUST, "Fetchable without JavaScript"),
    ("AR-READ-02", MUST, "Real HTTP status codes (no soft 404s, 429 with Retry-After)"),
    ("AR-READ-07", SHOULD, "Ships llms.txt"),
    ("AR-READ-08", SHOULD, "JSON-LD facts repeated as visible text"),
    ("AR-ACT-02", SHOULD, "Ships an OpenAPI description"),
)

# Source types fetched by the crawler, which records robots and skip signals.
_CRAWL_TYPES = frozenset({"auto", "html", "pdf", "markdown", "github", "sitemap"})
# Health statuses whose counts were recorded by this run's fetch.
_FETCHED_STATUSES = frozenset({"ok", "degraded"})
_SIGNAL_CONTAINERS = ("discovery", "signals", "site")


class ReadinessError(RuntimeError):
    """Raised when readiness cannot be computed for a project."""


def source_readiness(root: Path | str | None = None, run_id: str | None = None) -> dict[str, Any]:
    """Return per-source AgentReady checks for the locked (or given) project run."""

    from .project import (
        ProjectError,
        _latest_run_id,
        _run_dir_for_id,
        find_project_root,
        load_project_config,
        project_paths,
    )

    try:
        project_root = find_project_root(Path(root) if root is not None else Path.cwd())
        config = load_project_config(project_root)
        paths = project_paths(project_root)
        run_origin = "given"
        selected = run_id
        if not selected:
            lock = _read_json(paths.context_lock)
            locked = lock.get("run_id") if isinstance(lock, dict) else None
            if isinstance(locked, str) and locked:
                selected, run_origin = locked, "lock"
            else:
                selected, run_origin = _latest_run_id(project_root), "latest"
        if not selected:
            raise ReadinessError("No project run exists. Run `docpull sync` first.")
        selected, run_dir = _run_dir_for_id(paths, selected)
    except ProjectError as err:
        raise ReadinessError(str(err)) from err
    if not run_dir.is_dir():
        raise ReadinessError(f"Run does not exist: {selected}")

    health_payload = _read_json(run_dir / "source-health.json")
    health_items = health_payload.get("sources") if isinstance(health_payload, dict) else None
    health = [item for item in health_items or [] if isinstance(item, dict)]
    records = _read_jsonl_lenient(run_dir / "documents.jsonl")
    errors = _read_jsonl_lenient(run_dir / "errors.jsonl")
    skips = _read_jsonl_lenient(run_dir / "skips.jsonl")

    openapi_hosts = {
        _site(source.url) for source in config.sources if source.type == "openapi" and _site(source.url)
    }
    openapi_hosts.update(
        _site(str(item.get("url") or ""))
        for item in health
        if item.get("source_type") == "openapi" and _site(str(item.get("url") or ""))
    )

    sources: list[dict[str, Any]] = []
    for item in health:
        name = str(item.get("source_name") or "")
        source_records = [r for r in records if _record_source(r) == name]
        source_errors = [e for e in errors if e.get("source_name") == name]
        source_skips = [s for s in skips if s.get("source_name") == name]
        checks = _source_checks(item, source_records, source_errors, source_skips, openapi_hosts)
        summary = {
            status: sum(1 for c in checks if c["status"] == status) for status in (PASS, FAIL, UNKNOWN)
        }
        sources.append(
            {
                "source_name": name,
                "url": item.get("url"),
                "source_type": item.get("source_type"),
                "health_status": item.get("status"),
                "checks": checks,
                "summary": summary,
                "fragile": any(c["status"] == FAIL and c["strength"] == MUST for c in checks),
            }
        )

    totals = {status: sum(s["summary"][status] for s in sources) for status in (PASS, FAIL, UNKNOWN)}
    return {
        "schema_version": READINESS_SCHEMA_VERSION,
        "spec": SPEC_VERSION,
        "spec_url": SPEC_URL,
        "project": config.name,
        "run_id": selected,
        "run_origin": run_origin,
        "local_read": True,
        "summary": {
            "source_count": len(sources),
            "fragile_count": sum(1 for s in sources if s["fragile"]),
            **totals,
        },
        "sources": sources,
    }


def _source_checks(
    health: dict[str, Any],
    records: list[dict[str, Any]],
    errors: list[dict[str, Any]],
    skips: list[dict[str, Any]],
    openapi_hosts: set[str],
) -> list[dict[str, Any]]:
    source_type = str(health.get("source_type") or "")
    fetched = health.get("status") in _FETCHED_STATUSES
    crawled = fetched and source_type in _CRAWL_TYPES
    not_crawled = _not_crawled_reason(health, source_type)
    results = {
        "AR-FIND-01": _find_01(health, crawled, not_crawled),
        "AR-FIND-03": _find_03(health, records, fetched, source_type),
        "AR-FIND-04": _well_known(health, records, "ai_catalog", "/.well-known/ai-catalog.json"),
        "AR-READ-01": _read_01(health, records, crawled, not_crawled),
        "AR-READ-02": _read_02(health, errors, skips, crawled, not_crawled),
        "AR-READ-07": _well_known(health, records, "llms_txt", "/llms.txt"),
        "AR-READ-08": _read_08(records),
        "AR-ACT-02": _act_02(health, records, source_type, openapi_hosts),
    }
    return [
        {
            "id": check_id,
            "strength": strength,
            "title": title,
            "status": results[check_id][0],
            "evidence": results[check_id][1],
            "spec": SPEC_VERSION,
        }
        for check_id, strength, title in CHECKS
    ]


def _not_crawled_reason(health: dict[str, Any], source_type: str) -> str:
    status = health.get("status")
    if status == "carried":
        return "source was carried from an earlier run; this run recorded no fetch signals for it"
    if status not in _FETCHED_STATUSES:
        return f"source status is {status or 'unrecorded'}; no fetch signals recorded"
    return f"typed {source_type} source; the crawler signals this check needs were not recorded"


def _find_01(health: dict[str, Any], crawled: bool, not_crawled: str) -> tuple[str, str]:
    if not crawled:
        return UNKNOWN, not_crawled
    blocked = _int(health.get("robots_blocked_count"))
    if blocked:
        return FAIL, f"{blocked} page(s) disallowed by robots.txt"
    docs = _int(health.get("document_count"))
    return (
        PASS,
        f"0 pages disallowed by robots.txt, {docs} fetched; bot protection beyond robots not recorded",
    )


def _find_03(
    health: dict[str, Any], records: list[dict[str, Any]], fetched: bool, source_type: str
) -> tuple[str, str]:
    if source_type == "sitemap" and fetched and records:
        return PASS, f"source is a sitemap; {len(records)} page(s) fetched from it"
    found, detail = _signal(health, ("sitemap_found", "sitemap_url", "sitemap"))
    if found is None:
        return (
            UNKNOWN,
            "run did not record whether a sitemap was found (needs sitemap_found in source-health)",
        )
    if found:
        return PASS, f"sitemap found during discovery{detail}"
    return FAIL, "discovery recorded no sitemap"


def _well_known(
    health: dict[str, Any], records: list[dict[str, Any]], key: str, path: str
) -> tuple[str, str]:
    hits = [r for r in records if _url_path(str(r.get("url") or "")).endswith(path) or _is_type(r, key)]
    if hits:
        return PASS, f"{len(hits)} fetched document(s) at {path}"
    found, detail = _signal(health, (key, f"{key}_found", f"{key}_url"))
    if found is None:
        return UNKNOWN, f"run did not record whether {path} exists (needs {key} in source-health)"
    if found:
        return PASS, f"{path} found during discovery{detail}"
    return FAIL, f"discovery recorded no {path}"


def _read_01(
    health: dict[str, Any], records: list[dict[str, Any]], crawled: bool, not_crawled: str
) -> tuple[str, str]:
    if not crawled:
        return UNKNOWN, not_crawled
    js_only = _int(health.get("js_required_count"))
    rendered = sum(1 for r in records if _metadata(r).get("rendered") is True)
    docs = _int(health.get("document_count"))
    if js_only or rendered:
        return FAIL, f"{js_only} page(s) skipped as JS-only, {rendered} needed browser rendering"
    if not docs:
        return UNKNOWN, "no pages fetched, so no initial-HTML evidence was recorded"
    return PASS, f"{docs} page(s) extracted from initial HTML, 0 JS-only"


def _read_02(
    health: dict[str, Any],
    errors: list[dict[str, Any]],
    skips: list[dict[str, Any]],
    crawled: bool,
    not_crawled: str,
) -> tuple[str, str]:
    if not crawled:
        return UNKNOWN, not_crawled
    soft_404 = _soft_404_count(health, skips)
    throttled = [e for e in errors if _int(e.get("status_code")) == 429]
    missing_retry = [e for e in throttled if e.get("retry_after_seconds", e.get("retry_after")) is None]
    statuses_recorded = all("status_code" in e for e in errors)
    fails: list[str] = []
    if soft_404:
        fails.append(f"{soft_404} soft 404 page(s)")
    if missing_retry:
        fails.append(f"{len(missing_retry)} 429 response(s) without Retry-After")
    if fails:
        return FAIL, ", ".join(fails)
    gaps: list[str] = []
    if soft_404 is None:
        gaps.append("soft 404 detection not recorded (needs soft_404_count in source-health)")
    if not statuses_recorded:
        gaps.append(f"{sum(1 for e in errors if 'status_code' not in e)} error(s) without a status code")
    if gaps:
        return UNKNOWN, "; ".join(gaps)
    return PASS, f"0 soft 404s, {len(throttled)} 429(s) all with Retry-After, {len(errors)} error(s) total"


def _read_08(records: list[dict[str, Any]]) -> tuple[str, str]:
    tagged = [r for r in records if "jsonld_only_facts" in _metadata(r)]
    if not tagged:
        return UNKNOWN, "run did not record jsonld_only_facts on any document"
    flagged = [r for r in tagged if _metadata(r).get("jsonld_only_facts")]
    if flagged:
        return FAIL, f"{len(flagged)} of {len(tagged)} page(s) have JSON-LD facts missing from visible text"
    return PASS, f"{len(tagged)} page(s) checked, none with JSON-LD-only facts"


def _act_02(
    health: dict[str, Any], records: list[dict[str, Any]], source_type: str, openapi_hosts: set[str]
) -> tuple[str, str]:
    if source_type == "openapi":
        return PASS, "source is an OpenAPI description"
    site = _site(str(health.get("url") or ""))
    if site and site in openapi_hosts:
        return PASS, f"project has an openapi source for {site}"
    linked = sum(1 for r in records if _metadata(r).get("openapi_url"))
    if linked:
        return PASS, f"{linked} page(s) link an OpenAPI description"
    return UNKNOWN, "no openapi source for this site in the project; the run does not record OpenAPI links"


def _signal(health: dict[str, Any], keys: Iterable[str]) -> tuple[bool | None, str]:
    """Read a recorded presence signal: ``None`` when it was never recorded."""

    containers: list[dict[str, Any]] = [health]
    containers.extend(c for name in _SIGNAL_CONTAINERS if isinstance(c := health.get(name), dict))
    for container in containers:
        for key in keys:
            if key not in container:
                continue
            value = container[key]
            if isinstance(value, dict):
                url = value.get("url")
                found = value.get("found", value.get("present", bool(url)))
                return bool(found), f" ({url})" if url else ""
            if isinstance(value, str):
                return bool(value), f" ({value})" if value else ""
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return value > 0, ""
            return bool(value), ""
    return None, ""


def _soft_404_count(health: dict[str, Any], skips: list[dict[str, Any]]) -> int | None:
    from_skips = sum(1 for s in skips if s.get("reason") == "soft_404")
    if "soft_404_count" in health:
        return max(_int(health.get("soft_404_count")), from_skips)
    for key in ("skip_reasons", "skip_reason_counts"):
        reasons = health.get(key)
        if isinstance(reasons, dict):
            return max(_int(reasons.get("soft_404")), from_skips)
    return from_skips or None


def _record_source(record: dict[str, Any]) -> str:
    return str(_metadata(record).get("docpull_project_source") or record.get("source_name") or "")


def _metadata(record: dict[str, Any]) -> dict[str, Any]:
    value = record.get("metadata")
    return value if isinstance(value, dict) else {}


def _is_type(record: dict[str, Any], key: str) -> bool:
    return record.get("source_type") == key or _metadata(record).get("source_type") == key


def _url_path(url: str) -> str:
    return urlparse(url).path.rstrip("/") if url else ""


def _site(url: str) -> str:
    """Approximate the site of ``url`` as its last two host labels."""

    host = (urlparse(url).hostname or "").lower()
    labels = [label for label in host.split(".") if label]
    return ".".join(labels[-2:]) if len(labels) >= 2 else host


def _int(value: Any) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _read_jsonl_lenient(path: Path) -> list[dict[str, Any]]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    rows: list[dict[str, Any]] = []
    for line in lines:
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            rows.append(value)
    return rows


def readiness_failed(payload: dict[str, Any], fail_on: str) -> bool:
    """True when ``payload`` has a failing check at or above ``fail_on``."""

    if fail_on == "none":
        return False
    strengths = {MUST} if fail_on == "must" else {MUST, SHOULD}
    return any(
        check["status"] == FAIL and check["strength"] in strengths
        for source in payload.get("sources", [])
        for check in source.get("checks", [])
    )


def format_readiness(payload: dict[str, Any]) -> str:
    lines: list[str] = []
    for source in payload.get("sources", []):
        summary = source["summary"]
        fails = [c["id"] for c in source["checks"] if c["status"] == FAIL]
        marker = "FRAGILE" if source["fragile"] else "ok"
        line = (
            f"{source['source_name']} {marker} pass={summary[PASS]} fail={summary[FAIL]} "
            f"unknown={summary[UNKNOWN]}"
        )
        if fails:
            line += " fails: " + ", ".join(fails)
        lines.append(line)
    if not lines:
        lines.append("No sources recorded in this run.")
    lines.append(
        f"Spec {payload['spec']}. Local read of the last sync (run {payload['run_id']}), not a site scan."
    )
    return "\n".join(lines)


def create_readiness_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="docpull readiness",
        description=(
            "Report AgentReady practice checks per source from what the last sync recorded. "
            "Local read only: nothing is fetched."
        ),
    )
    parser.add_argument("--run", dest="run_id", help="Run ID to read (default: the locked run)")
    parser.add_argument("--json", action="store_true", dest="json_output", help="Print JSON")
    parser.add_argument(
        "--fail-on",
        choices=["must", "should", "none"],
        default="none",
        help="Exit 1 when a check of this strength or stronger fails (default: none, report only)",
    )
    return parser


def run_readiness_cli(argv: list[str] | None = None) -> int:
    args = create_readiness_parser().parse_args(argv)
    try:
        payload = source_readiness(run_id=args.run_id)
    except ReadinessError as err:
        print(f"Readiness error: {err}")
        return 1
    if args.json_output:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(format_readiness(payload))
    return 1 if readiness_failed(payload, args.fail_on) else 0


__all__ = [
    "CHECKS",
    "SPEC_VERSION",
    "ReadinessError",
    "create_readiness_parser",
    "format_readiness",
    "readiness_failed",
    "run_readiness_cli",
    "source_readiness",
]
