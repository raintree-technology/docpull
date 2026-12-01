"""Opt-in social sources: spec parsing, API mapping, token gating."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from docpull.context_packs import social
from docpull.context_packs.common import ContextPackError
from docpull.context_packs.typed import RemoteText


@pytest.mark.parametrize(
    ("spec", "network", "ids"),
    [
        ("hn:8863", "hn", {"id": "8863"}),
        ("https://news.ycombinator.com/item?id=8863", "hn", {"id": "8863"}),
        ("bsky:bsky.app/post/3l6oveex3ii2l", "bsky", {"handle": "bsky.app", "rkey": "3l6oveex3ii2l"}),
        (
            "https://bsky.app/profile/bsky.app/post/3l6oveex3ii2l",
            "bsky",
            {"handle": "bsky.app", "rkey": "3l6oveex3ii2l"},
        ),
        ("mastodon:mastodon.social/@Gargron/1", "mastodon", {"instance": "mastodon.social", "id": "1"}),
        ("https://www.reddit.com/r/python/comments/abc123/title/", "reddit", {"id": "abc123"}),
        ("x:1234567890", "x", {"id": "1234567890"}),
        ("https://x.com/someone/status/1234567890", "x", {"id": "1234567890"}),
    ],
)
def test_parse_social_spec(spec: str, network: str, ids: dict[str, str]) -> None:
    assert social.parse_social_spec(spec) == (network, ids)


def test_unknown_spec_is_refused() -> None:
    with pytest.raises(ContextPackError):
        social.parse_social_spec("https://example.com/blog/post")


def _fake_api(responses: dict[str, Any], calls: list[tuple[str, Any]]) -> Any:
    def fake(url: str, *, accept: str, max_bytes: int, headers: Any = None, **_: Any) -> RemoteText:
        calls.append((url, headers))
        for prefix, payload in responses.items():
            if url.startswith(prefix):
                return RemoteText(
                    text=json.dumps(payload), url=url, content_type="application/json", status_code=200
                )
        raise AssertionError(f"unexpected request {url}")

    return fake


def test_hn_thread_becomes_post_and_reply_records(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, Any]] = []
    base = "https://hacker-news.firebaseio.com/v0/item/"
    monkeypatch.setattr(
        social,
        "read_https_text",
        _fake_api(
            {
                f"{base}1.json": {"id": 1, "by": "pg", "time": 1175714200, "title": "Launch", "kids": [2, 3]},
                f"{base}2.json": {
                    "id": 2,
                    "by": "dang",
                    "time": 1175714300,
                    "text": "Rate limit is <i>100</i> per minute.",
                },
                f"{base}3.json": {"id": 3, "deleted": True},
            },
            calls,
        ),
    )
    result = social.build_social_pack(["hn:1"], output_dir=tmp_path / "pack")
    rows = [json.loads(line) for line in (tmp_path / "pack" / "documents.ndjson").read_text().splitlines()]
    assert [row["url"] for row in rows] == [
        "https://news.ycombinator.com/item?id=1",
        "https://news.ycombinator.com/item?id=2",
    ]
    assert "Rate limit is 100 per minute." in rows[1]["content"]
    assert "- Published: 2007-04-04T" in rows[0]["content"]
    assert '"thread_count": 1' in json.dumps(result)
    assert all(headers is None for _, headers in calls)


@pytest.mark.parametrize("network,spec", [("reddit", "reddit:r/python/comments/abc123"), ("x", "x:123")])
def test_token_networks_need_your_own_token(
    network: str, spec: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(social.TOKEN_ENV[network], raising=False)
    calls: list[tuple[str, Any]] = []
    monkeypatch.setattr(social, "read_https_text", _fake_api({}, calls))
    with pytest.raises(ContextPackError, match=social.TOKEN_ENV[network]):
        social.fetch_social_thread(spec, cache_dir=tmp_path / "cache")
    assert calls == []


def test_token_requests_skip_the_shared_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOCPULL_X_BEARER_TOKEN", "test-token")
    calls: list[tuple[str, Any]] = []
    monkeypatch.setattr(
        social,
        "read_https_text",
        _fake_api(
            {
                "https://api.x.com/2/tweets/123": {
                    "data": {
                        "id": "123",
                        "text": "Hello",
                        "author_id": "9",
                        "created_at": "2026-01-01T00:00:00Z",
                    },
                    "includes": {"users": [{"id": "9", "username": "someone"}]},
                }
            },
            calls,
        ),
    )
    used: list[Any] = []
    monkeypatch.setattr(
        social, "typed_http_cache", lambda *a, **k: used.append(a) or pytest.fail("cache used")
    )
    thread = social.fetch_social_thread("x:123", cache_dir=tmp_path / "cache")
    assert thread["post"]["url"] == "https://x.com/someone/status/123"
    assert calls[0][1] == {"Authorization": "Bearer test-token"}
    assert not used


def test_social_prefix_infers_type_and_urls_do_not() -> None:
    from docpull.project import _infer_typed_source_type

    assert _infer_typed_source_type("hn:8863") == "social"
    assert _infer_typed_source_type("https://news.ycombinator.com/item?id=8863") is None
