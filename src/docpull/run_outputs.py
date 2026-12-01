"""Machine-readable run outputs: Prometheus metrics, JSONL events, signed webhooks.

``sync``, ``ci``, and ``monitor run`` can write a Prometheus text-format file
(for node_exporter's textfile collector or a push step), append one JSON event
per run to a JSONL log, and (monitor) POST the run summary to an HTTPS webhook.

Webhook bodies are signed with HMAC-SHA256 when a secret is available from an
environment variable. The signature header is
``X-DocPull-Signature-256: sha256=<hex>`` over ``"<timestamp>.<body>"``, with the
timestamp sent in ``X-DocPull-Timestamp``, so receivers can reject replays. The
POST resolves DNS through the same private-network guard as other fetches and
refuses redirects. The secret is never written to reports.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import time
from pathlib import Path
from typing import Any

from .time_utils import utc_now_iso

DEFAULT_WEBHOOK_SECRET_ENV = "DOCPULL_WEBHOOK_SECRET"
EVENT_SCHEMA_VERSION = 1
_METRIC_NAME_RE = re.compile(r"[^a-zA-Z0-9_]")
_MAX_WEBHOOK_BODY = 256_000


class RunOutputError(RuntimeError):
    """A metrics, events, or webhook output could not be produced."""


def _metric_name(*parts: str) -> str:
    return "_".join(_METRIC_NAME_RE.sub("_", part).strip("_").lower() for part in parts if part)


def _label_value(value: Any) -> str:
    return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _labels(labels: dict[str, Any]) -> str:
    items = [f'{key}="{_label_value(value)}"' for key, value in sorted(labels.items()) if value is not None]
    return "{" + ",".join(items) + "}" if items else ""


def prometheus_text(kind: str, payload: dict[str, Any], *, labels: dict[str, Any] | None = None) -> str:
    """Render a run summary as Prometheus text exposition (gauges only)."""
    labels = dict(labels or {})
    lines: list[str] = []

    def gauge(name: str, value: float, extra: dict[str, Any] | None = None, help_text: str = "") -> None:
        metric = _metric_name("docpull", kind, name)
        if not any(line.startswith(f"# TYPE {metric} ") for line in lines):
            if help_text:
                lines.append(f"# HELP {metric} {help_text}")
            lines.append(f"# TYPE {metric} gauge")
        rendered = str(value) if isinstance(value, int) else repr(float(value))
        lines.append(f"{metric}{_labels({**labels, **(extra or {})})} {rendered}")

    summary = payload.get("summary")
    if isinstance(summary, dict):
        for key, value in sorted(summary.items()):
            if isinstance(value, bool):
                gauge(key, int(value))
            elif isinstance(value, (int, float)):
                gauge(key, value)
    status = payload.get("status") or (summary or {}).get("status")
    if "passed" in payload:
        gauge("passed", int(bool(payload["passed"])), help_text="1 when every gate passed")
        status = status or ("passed" if payload["passed"] else "failed")
    if status:
        gauge("status", 1, {"status": status}, "Run status as a label")
    for gate in payload.get("gates") or []:
        if isinstance(gate, dict) and gate.get("name"):
            gauge("gate_pass", int(gate.get("status") in {"pass", "skip"}), {"gate": gate["name"]})
    for source in payload.get("sources") or []:
        if isinstance(source, dict) and source.get("source_name"):
            for key in ("document_count", "failed_count", "skipped_count", "js_required_count"):
                if isinstance(source.get(key), int):
                    gauge(f"source_{key}", source[key], {"source": source["source_name"]})
    gauge("last_run_timestamp_seconds", int(time.time()), help_text="Unix time this file was written")
    return "\n".join(lines) + "\n"


def write_metrics(
    path: Path, kind: str, payload: dict[str, Any], *, labels: dict[str, Any] | None = None
) -> None:
    """Write metrics atomically so a textfile collector never reads a partial file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(prometheus_text(kind, payload, labels=labels), encoding="utf-8")
    tmp.replace(path)


def run_event(kind: str, payload: dict[str, Any], *, labels: dict[str, Any] | None = None) -> dict[str, Any]:
    status = payload.get("status") or (payload.get("summary") or {}).get("status")
    if status is None and "passed" in payload:
        status = "passed" if payload["passed"] else "failed"
    event: dict[str, Any] = {
        "schema_version": EVENT_SCHEMA_VERSION,
        "event": f"docpull.{kind}.completed",
        "at": utc_now_iso(),
        "status": status,
        **{key: value for key, value in (labels or {}).items() if value is not None},
    }
    for key in ("run_id", "name", "project"):
        if payload.get(key) is not None:
            event.setdefault(key, payload[key])
    if isinstance(payload.get("summary"), dict):
        event["summary"] = payload["summary"]
    return event


def append_event(
    path: Path, kind: str, payload: dict[str, Any], *, labels: dict[str, Any] | None = None
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(run_event(kind, payload, labels=labels), sort_keys=True, ensure_ascii=False)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def sign_webhook_body(body: bytes, secret: str, timestamp: int) -> str:
    digest = hmac.new(secret.encode("utf-8"), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _webhook_secret(secret_env: str | None) -> str | None:
    if secret_env:
        value = os.environ.get(secret_env)
        if not value:
            raise RunOutputError(f"Webhook secret variable {secret_env} is not set")
        return value
    return os.environ.get(DEFAULT_WEBHOOK_SECRET_ENV) or None


async def _post_guarded(url: str, body: bytes, headers: dict[str, str]) -> int:
    import aiohttp

    from .http.client import _ValidatedResolver
    from .security.url_validator import UrlValidator

    validator = UrlValidator(allowed_schemes={"https"})
    result = validator.validate(url)
    if not result.is_valid:
        raise RunOutputError(f"Refusing webhook URL: {result.rejection_reason}")
    connector = aiohttp.TCPConnector(resolver=_ValidatedResolver(validator))
    timeout = aiohttp.ClientTimeout(total=20)
    try:
        async with (
            aiohttp.ClientSession(connector=connector, timeout=timeout) as session,
            session.post(url, data=body, headers=headers, allow_redirects=False) as response,
        ):
            return int(response.status)
    except (aiohttp.ClientError, OSError, TimeoutError) as err:
        raise RunOutputError(f"Webhook POST failed: {type(err).__name__}") from err


def post_webhook(
    url: str,
    kind: str,
    payload: dict[str, Any],
    *,
    secret_env: str | None = None,
    labels: dict[str, Any] | None = None,
    post: Any = None,
) -> dict[str, Any]:
    """POST the run event to ``url``; returns a status dict that never contains the URL or secret."""
    from urllib.parse import urlsplit

    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise RunOutputError("--webhook must be an https URL without embedded credentials")
    secret = _webhook_secret(secret_env)
    body = json.dumps(run_event(kind, payload, labels=labels), sort_keys=True, ensure_ascii=False).encode()
    if len(body) > _MAX_WEBHOOK_BODY:
        raise RunOutputError("Webhook body exceeds the 256 KB limit")
    timestamp = int(time.time())
    headers = {"Content-Type": "application/json", "X-DocPull-Timestamp": str(timestamp)}
    if secret:
        headers["X-DocPull-Signature-256"] = sign_webhook_body(body, secret, timestamp)
    try:
        status = post(url, body, headers) if post else asyncio.run(_post_guarded(url, body, headers))
    except RunOutputError as err:
        return {"status": "error", "error": str(err)[:200], "signed": bool(secret)}
    if not 200 <= int(status) < 300:
        return {"status": "error", "error": f"HTTP {status}", "signed": bool(secret)}
    return {"status": "sent", "http_status": int(status), "signed": bool(secret)}


def emit_run_outputs(
    kind: str,
    payload: dict[str, Any],
    *,
    metrics_out: Path | None = None,
    events_out: Path | None = None,
    labels: dict[str, Any] | None = None,
) -> None:
    if metrics_out is not None:
        write_metrics(metrics_out, kind, payload, labels=labels)
    if events_out is not None:
        append_event(events_out, kind, payload, labels=labels)


def add_output_arguments(parser: Any) -> None:
    parser.add_argument("--metrics-out", type=Path, help="Write Prometheus text metrics for this run")
    parser.add_argument("--events-out", type=Path, help="Append one JSON event for this run to a JSONL file")


__all__ = [
    "DEFAULT_WEBHOOK_SECRET_ENV",
    "RunOutputError",
    "add_output_arguments",
    "append_event",
    "emit_run_outputs",
    "post_webhook",
    "prometheus_text",
    "run_event",
    "sign_webhook_body",
    "write_metrics",
]
