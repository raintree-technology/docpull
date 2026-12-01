"""Receive change webhooks from vendor monitors and turn them into lock checks.

DocPull does not monitor the web itself. Monitors you already run (Parallel,
Exa, Firecrawl, Context.dev, or anything that can POST JSON) call this
receiver when a page changes. The receiver finds which project sources own
the URLs in the payload, refetches only those sources (``docpull update``),
and runs citation impact against the new lock.

Auth: every request must carry the shared token, either in the path
(``/hooks/<token>``, for vendors that only let you set a URL) or as
``Authorization: Bearer <token>``. Bodies are capped at 1 MiB. The server binds
to 127.0.0.1 by default; expose it through your own HTTPS proxy or tunnel.
"""

from __future__ import annotations

import hmac
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .time_utils import utc_now_iso

MAX_BODY_BYTES = 1024 * 1024
_URL_RE = re.compile(r"https://[^\s\"'<>]+")


def payload_urls(payload: Any, limit: int = 200) -> list[str]:
    """Every https URL anywhere in a JSON payload, in order, deduplicated."""
    found: list[str] = []

    def walk(value: Any) -> None:
        if len(found) >= limit:
            return
        if isinstance(value, dict):
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)
        elif isinstance(value, str):
            for match in _URL_RE.findall(value):
                url = match.rstrip(".,);]")
                if url not in found:
                    found.append(url)

    walk(payload)
    return found[:limit]


def _owners(config: Any, locked_urls: dict[str, str], urls: list[str]) -> list[str]:
    names: list[str] = []
    for url in urls:
        owner = locked_urls.get(url)
        if owner is None:
            for source in config.sources:
                base = source.url.rstrip("/")
                if url == source.url or url.startswith(base + "/") or url in source.discovered_urls:
                    owner = source.name
                    break
        if owner and owner not in names:
            names.append(owner)
    return names


def handle_hook(root: Path, payload: Any, *, vendor: str = "generic", sync: bool = True) -> dict[str, Any]:
    """Map a webhook payload to project sources, refetch them, and report impact."""
    from .project import (
        ProjectError,
        _read_context_lock,
        _read_run_records_for_lock,
        _record_source_name,
        find_project_root,
        load_project_config,
        project_paths,
        update_project,
    )

    project_root = find_project_root(root)
    config = load_project_config(project_root)
    lock = _read_context_lock(project_paths(project_root).context_lock)
    run_id = str(lock["run_id"]) if lock and lock.get("run_id") else None
    locked_urls = {
        str(record.get("url") or ""): _record_source_name(record)
        for record in _read_run_records_for_lock(project_root, run_id)
    }
    urls = payload_urls(payload)
    sources = _owners(config, locked_urls, urls)
    report: dict[str, Any] = {
        "received_at": utc_now_iso(),
        "vendor": vendor,
        "urls": urls[:20],
        "sources": sources,
        "status": "ignored" if not sources else "matched",
    }
    if not sources or not sync:
        return report
    try:
        run = update_project(sources, root=project_root)
    except ProjectError as err:
        return {**report, "status": "error", "error": str(err)}
    report["run_id"] = run.get("run_id")
    report["status"] = str(run.get("status"))
    if config.ci.citations:
        from .impact import ImpactError, citation_impact

        try:
            impact = citation_impact([project_root / item for item in config.ci.citations], root=project_root)
            report["impact"] = impact["summary"]
        except ImpactError as err:
            report["impact_error"] = str(err)
    return report


def create_app(root: Path, token: str, *, log_path: Path | None = None) -> Any:
    from aiohttp import web

    if len(token) < 16:
        raise ValueError("hook token must be at least 16 characters")

    def authorized(request: web.Request) -> bool:
        supplied = request.match_info.get("token") or ""
        header = request.headers.get("Authorization", "")
        if header.startswith("Bearer "):
            supplied = supplied or header[7:]
        return bool(supplied) and hmac.compare_digest(supplied.encode(), token.encode())

    async def receive(request: web.Request) -> web.Response:
        if not authorized(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        if (request.content_length or 0) > MAX_BODY_BYTES:
            return web.json_response({"error": "payload too large"}, status=413)
        body = await request.content.read(MAX_BODY_BYTES + 1)
        if len(body) > MAX_BODY_BYTES:
            return web.json_response({"error": "payload too large"}, status=413)
        try:
            payload = json.loads(body or b"{}")
        except ValueError:
            return web.json_response({"error": "body must be JSON"}, status=400)
        vendor = request.query.get("vendor") or _guess_vendor(request)
        import asyncio

        report = await asyncio.to_thread(handle_hook, root, payload, vendor=vendor)
        if log_path is not None:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(report) + "\n")
        return web.json_response(report)

    app = web.Application(client_max_size=MAX_BODY_BYTES)
    app.router.add_post("/hooks/{token}", receive)
    app.router.add_post("/hooks", receive)
    return app


def _guess_vendor(request: Any) -> str:
    agent = (request.headers.get("User-Agent") or "").lower()
    for vendor in ("parallel", "exa", "firecrawl", "context"):
        if vendor in agent:
            return vendor
    return "generic"


def serve(root: Path, *, token: str, host: str = "127.0.0.1", port: int = 8787) -> None:
    from aiohttp import web

    if host not in {"127.0.0.1", "localhost", "::1"} and not urlparse(f"http://{host}").hostname:
        raise ValueError(f"invalid host: {host}")
    log_path = Path(root) / ".docpull" / "hooks.jsonl"
    web.run_app(create_app(root, token, log_path=log_path), host=host, port=port, print=None)


__all__ = ["create_app", "handle_hook", "payload_urls", "serve"]
