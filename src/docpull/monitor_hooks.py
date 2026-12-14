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

import asyncio
import hashlib
import hmac
import json
import logging
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .time_utils import utc_now_iso

logger = logging.getLogger(__name__)

MAX_BODY_BYTES = 1024 * 1024
_URL_RE = re.compile(r"https://[^\s\"'<>]+")


ALERT_STATUSES = ("stale", "contradicted", "broken")
# Vendors redeliver an event they got no answer to in time.
REPEAT_WINDOW_SECONDS = 300.0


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
    before = _citation_statuses(project_root, config) if config.ci.citations else None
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
            if before is not None and len(before) == len(impact["items"]):
                # Citations that were already damaged are not news about this change.
                statuses = [item["status"] for item in impact["items"]]
                news = [new for old, new in zip(before, statuses, strict=True) if new != old]
                report["newly_damaged"] = {status: news.count(status) for status in ALERT_STATUSES}
        except ImpactError as err:
            report["impact_error"] = str(err)
    return report


def _citation_statuses(project_root: Path, config: Any) -> list[str] | None:
    """Status of each saved citation against the current lock, or None when it cannot be checked."""
    from .impact import ImpactError, citation_impact

    try:
        impact = citation_impact([project_root / item for item in config.ci.citations], root=project_root)
    except ImpactError:
        return None
    return [item["status"] for item in impact["items"]]


def alert_text(report: dict[str, Any]) -> str | None:
    """One Slack-style message when a hook broke citations, failed or could not check; else None."""
    impact = report.get("newly_damaged", report.get("impact")) or {}
    bad = {status: int(impact.get(status) or 0) for status in ALERT_STATUSES}
    vendor, status = report.get("vendor"), report.get("status")
    if status == "error":
        return f"DocPull: refetch after a {vendor} change failed: {report.get('error')}"
    sources = ", ".join(report.get("sources") or [])
    lines = []
    if status in {"failed", "partial"}:
        lines.append(
            f"DocPull: refetch of {sources} after a {vendor} change was {status}. "
            f"See run {report.get('run_id')}."
        )
    if report.get("impact_error"):
        lines.append(f"DocPull: saved citations could not be checked: {report['impact_error']}")
    if any(bad.values()):
        counts = ", ".join(f"{count} {status}" for status, count in bad.items() if count)
        lines.append(f"DocPull: a {vendor} change to {sources} affected saved citations: {counts}.")
        lines += [f"- {url}" for url in (report.get("urls") or [])[:5]]
        lines.append("Run `docpull impact` in the project for the passages.")
    return "\n".join(lines) or None


def send_alert(url: str, report: dict[str, Any], *, post: Any = None) -> dict[str, Any] | None:
    """POST ``{"text": ...}`` (Slack, or any JSON webhook). The URL is a secret: never logged."""
    import urllib.error

    from .monitor import _post_json

    text = alert_text(report)
    if text is None:
        return None
    try:
        status = (post or _post_json)(url, {"text": text})
    except (urllib.error.URLError, OSError, ValueError) as err:
        return {"status": "error", "error": type(err).__name__}
    return {"status": "sent" if 200 <= int(status) < 300 else "error", "http_status": int(status)}


def create_app(root: Path, token: str, *, log_path: Path | None = None, alert_url: str | None = None) -> Any:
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
        key = hashlib.sha256(body).hexdigest()
        task = deliveries.get(key)
        if task is None:
            task = deliveries[key] = asyncio.create_task(process(payload, vendor))
            task.add_done_callback(lambda done: forget(key, done))
        # Shielded: the vendor may hang up, and a redelivery may wait for the same work.
        report, status = await asyncio.shield(task)
        return web.json_response(report, status=status)

    deliveries: dict[str, asyncio.Task[tuple[dict[str, Any], int]]] = {}
    last_alert_failed = False

    def forget(key: str, task: asyncio.Task[tuple[dict[str, Any], int]]) -> None:
        """Keep a finished delivery for the repeat window; one that went wrong may be tried again."""
        if not task.cancelled() and task.exception() is None and task.result()[0].get("status") == "success":
            task.get_loop().call_later(REPEAT_WINDOW_SECONDS, deliveries.pop, key, None)
        else:
            deliveries.pop(key, None)

    async def process(payload: Any, vendor: str) -> tuple[dict[str, Any], int]:
        nonlocal last_alert_failed
        failed = False
        try:
            report = await asyncio.to_thread(handle_hook, root, payload, vendor=vendor)
        except Exception as err:  # still logged and alerted below
            logger.exception("Monitor hook failed")
            failed = True
            report = {
                "received_at": utc_now_iso(),
                "vendor": vendor,
                "status": "error",
                "error": f"{type(err).__name__}: {err}",
            }
        if alert_url:
            if last_alert_failed:
                # Nobody heard about the last damage, so alert on all of it again.
                report.pop("newly_damaged", None)
            alert = await asyncio.to_thread(send_alert, alert_url, report)
            if alert is not None:
                report["alert"] = alert
                last_alert_failed = alert["status"] == "error"
        if log_path is not None:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(report) + "\n")
        # The vendor learns that it failed; the details stay in the log and the alert.
        return ({"error": "hook failed"}, 500) if failed else (report, 200)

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


def serve(
    root: Path, *, token: str, host: str = "127.0.0.1", port: int = 8787, alert_url: str | None = None
) -> None:
    from aiohttp import web

    if host not in {"127.0.0.1", "localhost", "::1"} and not urlparse(f"http://{host}").hostname:
        raise ValueError(f"invalid host: {host}")
    log_path = Path(root) / ".docpull" / "hooks.jsonl"
    app = create_app(root, token, log_path=log_path, alert_url=alert_url)
    web.run_app(app, host=host, port=port, print=None)


__all__ = ["alert_text", "create_app", "handle_hook", "payload_urls", "send_alert", "serve"]
