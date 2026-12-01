"""Prometheus metrics, JSONL events, and signed webhooks for sync, ci, and monitor."""

from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path

import pytest

from docpull.cli import main
from docpull.run_outputs import (
    RunOutputError,
    post_webhook,
    prometheus_text,
    run_event,
    sign_webhook_body,
)
from tests.test_project_lifecycle import two_source_project  # noqa: F401  (fixture)

SYNC_PAYLOAD = {
    "project": 'de"mo',
    "run_id": "run_1",
    "status": "success",
    "summary": {"document_count": 3, "failed_count": 0, "skipped_count": 1, "ok": True},
    "sources": [{"source_name": "alpha", "document_count": 2, "js_required_count": 1}],
}


def test_prometheus_text_has_typed_gauges_and_escaped_labels() -> None:
    text = prometheus_text("sync", SYNC_PAYLOAD, labels={"project": SYNC_PAYLOAD["project"]})
    assert "# TYPE docpull_sync_document_count gauge" in text
    assert 'docpull_sync_document_count{project="de\\"mo"} 3' in text
    assert 'docpull_sync_status{project="de\\"mo",status="success"} 1' in text
    assert 'docpull_sync_source_js_required_count{project="de\\"mo",source="alpha"} 1' in text
    assert "docpull_sync_ok" in text and "docpull_sync_last_run_timestamp_seconds" in text
    assert text.count("# TYPE docpull_sync_source_document_count gauge") == 1
    ci = prometheus_text("ci", {"passed": False, "gates": [{"name": "pack_score", "status": "fail"}]})
    assert 'docpull_ci_gate_pass{gate="pack_score"} 0' in ci
    assert 'docpull_ci_status{status="failed"} 1' in ci


def test_prometheus_values_keep_full_precision(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("docpull.run_outputs.time.time", lambda: 1764000123.9)
    text = prometheus_text("sync", {"summary": {"document_count": 1234567, "ratio": 0.5}})
    assert "docpull_sync_last_run_timestamp_seconds 1764000123\n" in text
    assert "docpull_sync_document_count 1234567\n" in text
    assert "docpull_sync_ratio 0.5\n" in text


def test_run_event_shape() -> None:
    event = run_event("sync", SYNC_PAYLOAD)
    assert event["event"] == "docpull.sync.completed"
    assert event["run_id"] == "run_1" and event["status"] == "success"
    assert event["summary"]["document_count"] == 3


def test_webhook_is_signed_and_never_leaks_url_or_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: dict[str, object] = {}

    def fake_post(url: str, body: bytes, headers: dict[str, str]) -> int:
        sent.update(url=url, body=body, headers=headers)
        return 204

    monkeypatch.setenv("HOOK_SECRET", "s3cret")
    result = post_webhook(
        "https://hooks.example.com/x?token=abc",
        "monitor",
        {"name": "m", "summary": {}},
        secret_env="HOOK_SECRET",
        post=fake_post,
    )
    assert result == {"status": "sent", "http_status": 204, "signed": True}
    headers = sent["headers"]
    assert isinstance(headers, dict)
    timestamp = headers["X-DocPull-Timestamp"]
    expected = hmac.new(b"s3cret", f"{timestamp}.".encode() + sent["body"], hashlib.sha256).hexdigest()  # type: ignore[operator]
    assert headers["X-DocPull-Signature-256"] == f"sha256={expected}"
    assert sign_webhook_body(b"x", "k", 1).startswith("sha256=")
    assert "abc" not in json.dumps(result) and "s3cret" not in json.dumps(result)

    with pytest.raises(RunOutputError, match="https"):
        post_webhook("http://hooks.example.com", "monitor", {}, post=fake_post)
    with pytest.raises(RunOutputError, match="not set"):
        post_webhook("https://hooks.example.com", "monitor", {}, secret_env="MISSING_SECRET", post=fake_post)
    assert post_webhook("https://hooks.example.com", "monitor", {}, post=lambda *_: 500)["status"] == "error"


def test_webhook_refuses_private_network_targets() -> None:
    result = post_webhook("https://127.0.0.1/hook", "monitor", {"summary": {}})
    assert result["status"] == "error"
    assert "Refusing" in result["error"]


def test_sync_and_ci_write_metrics_and_events(two_source_project, monkeypatch) -> None:  # noqa: F811
    root, _pages, _seen = two_source_project
    monkeypatch.chdir(root)
    metrics, events = root / "out" / "sync.prom", root / "out" / "events.jsonl"
    assert (
        main(["sync", "--run-id", "run_2", "--metrics-out", str(metrics), "--events-out", str(events)]) == 0
    )
    text = metrics.read_text(encoding="utf-8")
    assert 'docpull_sync_document_count{project="demo"} 3' in text
    assert 'source="alpha"' in text
    main(["ci", "--metrics-out", str(root / "out" / "ci.prom"), "--events-out", str(events)])
    assert "docpull_ci_passed" in (root / "out" / "ci.prom").read_text(encoding="utf-8")
    lines = [json.loads(line) for line in events.read_text(encoding="utf-8").splitlines()]
    assert [line["event"] for line in lines] == ["docpull.sync.completed", "docpull.ci.completed"]
    assert not list(Path(metrics.parent).glob("*.tmp"))
