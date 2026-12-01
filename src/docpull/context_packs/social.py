"""Opt-in social sources: one post or thread per spec, through each network's own API.

Nothing here runs unless a source names it (``type: social`` or a ``hn:``,
``bsky:``, ``mastodon:``, ``reddit:`` or ``x:`` spec). Public APIs need no key:
Hacker News (official Firebase API), Bluesky (public AppView) and Mastodon
(an instance's public statuses API). Reddit and X need your own token in
``DOCPULL_REDDIT_TOKEN`` / ``DOCPULL_X_BEARER_TOKEN``; responses fetched with a
token are never written to the shared HTTP cache. robots.txt is checked on
every API host, and no page is scraped through a browser.
"""

from __future__ import annotations

import asyncio
import html
import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

from .common import ContextPackError
from .typed import (
    PrepareLevel,
    TypedPackItem,
    read_https_text,
    simple_summary_markdown,
    typed_http_cache,
    write_typed_pack,
)

SOCIAL_WORKFLOW = "social-pack"
DEFAULT_SOCIAL_OUTPUT_DIR = Path("packs/social")
MAX_REPLIES = 30
MAX_RESPONSE_BYTES = 2_000_000
TOKEN_ENV = {"reddit": "DOCPULL_REDDIT_TOKEN", "x": "DOCPULL_X_BEARER_TOKEN"}
NETWORKS = ("hn", "bsky", "mastodon", "reddit", "x")


def parse_social_spec(spec: str) -> tuple[str, dict[str, str]]:
    """``(network, ids)`` for a ``network:`` spec or a post URL."""
    value = spec.strip()
    prefix, _, rest = value.partition(":")
    if prefix in NETWORKS and not rest.startswith("//"):
        value = rest.strip()
        if prefix == "hn" and value.isdigit():
            return "hn", {"id": value}
        if prefix == "bsky":
            handle, _, rkey = value.partition("/post/")
            if handle and rkey:
                return "bsky", {"handle": handle.strip("/"), "rkey": rkey.strip("/")}
        if prefix == "mastodon":
            value = "https://" + value
        if prefix == "reddit":
            match = re.search(r"comments/([a-z0-9]+)", value)
            if match:
                return "reddit", {"id": match.group(1)}
        if prefix == "x" and value.isdigit():
            return "x", {"id": value}
    parsed = urlparse(value)
    host = (parsed.hostname or "").removeprefix("www.")
    if parsed.scheme != "https" or not host:
        raise ContextPackError(
            f"Unsupported social source {spec!r}; see `docpull add --help` for social specs"
        )
    if host == "news.ycombinator.com":
        item = parse_qs(parsed.query).get("id", [""])[0]
        if item.isdigit():
            return "hn", {"id": item}
    if host == "bsky.app":
        match = re.match(r"^/profile/([^/]+)/post/([^/]+)", parsed.path)
        if match:
            return "bsky", {"handle": match.group(1), "rkey": match.group(2)}
    if host in {"reddit.com", "old.reddit.com"}:
        match = re.search(r"/comments/([a-z0-9]+)", parsed.path)
        if match:
            return "reddit", {"id": match.group(1)}
    if host in {"x.com", "twitter.com"}:
        match = re.match(r"^/[^/]+/status/(\d+)", parsed.path)
        if match:
            return "x", {"id": match.group(1)}
    match = re.match(r"^/@[^/]+/(\d+)$", parsed.path)
    if match:
        return "mastodon", {"instance": host, "id": match.group(1)}
    raise ContextPackError(f"Unsupported social source {spec!r}; see `docpull add --help` for social specs")


def _json(url: str, *, headers: dict[str, str] | None = None) -> Any:
    response = read_https_text(url, accept="application/json", max_bytes=MAX_RESPONSE_BYTES, headers=headers)
    return json.loads(response.text)


def _token(network: str) -> dict[str, str]:
    env = TOKEN_ENV[network]
    token = os.environ.get(env, "").strip()
    if not token:
        raise ContextPackError(f"{network} sources need your own API token in {env}; nothing was fetched")
    return {"Authorization": f"Bearer {token}"}


def _iso(value: Any) -> str | None:
    if isinstance(value, int | float):
        return datetime.fromtimestamp(value, tz=UTC).isoformat().replace("+00:00", "Z")
    return str(value) if value else None


def _text(raw: Any) -> str:
    """Plain text from an API's HTML or text body."""
    text = re.sub(r"<p>|<br\s*/?>", "\n\n", str(raw or ""), flags=re.I)
    return html.unescape(re.sub(r"<[^>]+>", "", text)).strip()


def _post(
    *, network: str, url: str, author: str | None, created: str | None, text: str, title: str | None = None
) -> dict[str, Any]:
    return {
        "network": network,
        "url": url,
        "author": author,
        "created_at": created,
        "title": title,
        "text": text,
    }


def _hn(ids: dict[str, str]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    base = "https://hacker-news.firebaseio.com/v0/item/"
    item = _json(f"{base}{ids['id']}.json")
    if not isinstance(item, dict):
        raise ContextPackError(f"Hacker News item {ids['id']} not found")
    root = _post(
        network="hn",
        url=f"https://news.ycombinator.com/item?id={ids['id']}",
        author=item.get("by"),
        created=_iso(item.get("time")),
        title=item.get("title"),
        text=_text(item.get("text")) or str(item.get("url") or ""),
    )
    replies = []
    for kid in list(item.get("kids") or [])[:MAX_REPLIES]:
        child = _json(f"{base}{kid}.json")
        if isinstance(child, dict) and not child.get("deleted") and not child.get("dead"):
            replies.append(
                _post(
                    network="hn",
                    url=f"https://news.ycombinator.com/item?id={kid}",
                    author=child.get("by"),
                    created=_iso(child.get("time")),
                    text=_text(child.get("text")),
                )
            )
    return root, replies


def _bsky(ids: dict[str, str]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    uri = f"at://{ids['handle']}/app.bsky.feed.post/{ids['rkey']}"
    thread = _json(
        "https://public.api.bsky.app/xrpc/app.bsky.feed.getPostThread?depth=1&uri=" + quote(uri, safe="")
    ).get("thread", {})

    def convert(node: dict[str, Any]) -> dict[str, Any]:
        post = node.get("post") or {}
        author = post.get("author") or {}
        rkey = str(post.get("uri") or "").rsplit("/", 1)[-1]
        return _post(
            network="bsky",
            url=f"https://bsky.app/profile/{author.get('handle')}/post/{rkey}",
            author=author.get("handle"),
            created=(post.get("record") or {}).get("createdAt"),
            text=str((post.get("record") or {}).get("text") or ""),
        )

    if not thread.get("post"):
        raise ContextPackError(f"Bluesky post {uri} not found or not public")
    replies = [convert(node) for node in (thread.get("replies") or [])[:MAX_REPLIES] if node.get("post")]
    return convert(thread), replies


def _mastodon(ids: dict[str, str]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    base = f"https://{ids['instance']}/api/v1/statuses/{ids['id']}"

    def convert(status: dict[str, Any]) -> dict[str, Any]:
        account = status.get("account") or {}
        return _post(
            network="mastodon",
            url=str(status.get("url") or status.get("uri") or ""),
            author=account.get("acct"),
            created=status.get("created_at"),
            text=_text(status.get("content")),
        )

    status = _json(base)
    context = _json(base + "/context")
    replies = [convert(s) for s in (context.get("descendants") or [])[:MAX_REPLIES] if isinstance(s, dict)]
    return convert(status), replies


def _reddit(ids: dict[str, str]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    payload = _json(
        f"https://oauth.reddit.com/comments/{ids['id']}?limit={MAX_REPLIES}&depth=1&raw_json=1",
        headers=_token("reddit"),
    )
    post = payload[0]["data"]["children"][0]["data"]
    root = _post(
        network="reddit",
        url="https://www.reddit.com" + str(post.get("permalink") or ""),
        author=post.get("author"),
        created=_iso(post.get("created_utc")),
        title=post.get("title"),
        text=str(post.get("selftext") or post.get("url") or ""),
    )
    replies = []
    for child in payload[1]["data"]["children"][:MAX_REPLIES]:
        data = child.get("data") or {}
        if child.get("kind") == "t1" and data.get("body") not in {None, "[deleted]", "[removed]"}:
            replies.append(
                _post(
                    network="reddit",
                    url="https://www.reddit.com" + str(data.get("permalink") or ""),
                    author=data.get("author"),
                    created=_iso(data.get("created_utc")),
                    text=str(data.get("body") or ""),
                )
            )
    return root, replies


def _x(ids: dict[str, str]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    payload = _json(
        f"https://api.x.com/2/tweets/{ids['id']}?tweet.fields=created_at,author_id,note_tweet"
        "&expansions=author_id&user.fields=username",
        headers=_token("x"),
    )
    data = payload.get("data") or {}
    users = {u.get("id"): u.get("username") for u in (payload.get("includes") or {}).get("users", [])}
    username = users.get(data.get("author_id")) or "i"
    text = (data.get("note_tweet") or {}).get("text") or data.get("text") or ""
    root = _post(
        network="x",
        url=f"https://x.com/{username}/status/{ids['id']}",
        author=username,
        created=data.get("created_at"),
        text=str(text),
    )
    return root, []


_FETCHERS = {"hn": _hn, "bsky": _bsky, "mastodon": _mastodon, "reddit": _reddit, "x": _x}


def fetch_social_thread(spec: str, *, cache_dir: Path | None = None) -> dict[str, Any]:
    network, ids = parse_social_spec(spec)
    if network in TOKEN_ENV:
        root, replies = _FETCHERS[network](ids)  # token-backed: never cached
    else:
        with typed_http_cache(cache_dir):
            root, replies = _FETCHERS[network](ids)
    return {"network": network, "spec": spec, "post": root, "replies": replies}


def _markdown(post: dict[str, Any], heading: str) -> str:
    lines = [f"# {heading}", "", f"- Network: {post['network']}", f"- URL: {post['url']}"]
    if post.get("author"):
        lines.append(f"- Author: {post['author']}")
    if post.get("created_at"):
        lines.append(f"- Published: {post['created_at']}")
    return "\n".join([*lines, "", post.get("text") or ""])


def build_social_pack(
    sources: list[str],
    *,
    output_dir: Path = DEFAULT_SOCIAL_OUTPUT_DIR,
    max_items: int = 100,
    chunk_tokens: int = 4000,
    prepare_level: PrepareLevel = "raw",
    cache_dir: Path | None = None,
) -> dict[str, Any]:
    """Build a v3 pack with one record per post and reply."""
    if not sources:
        raise ContextPackError("social-pack requires at least one post or thread.")
    items: list[TypedPackItem] = []
    threads = []
    for spec in sources:
        thread = fetch_social_thread(spec, cache_dir=cache_dir)
        threads.append(thread)
        post = thread["post"]
        title = post.get("title") or f"{post['network']} post by {post.get('author') or 'unknown'}"
        for index, entry in enumerate([post, *thread["replies"]]):
            heading = title if index == 0 else f"Reply by {entry.get('author') or 'unknown'} to {title}"
            items.append(
                TypedPackItem(
                    title=heading[:200],
                    url=entry["url"],
                    markdown=_markdown(entry, heading[:200]),
                    source_type="social",
                    item_kind="post" if index == 0 else "reply",
                    metadata={
                        "network": entry["network"],
                        "author": entry.get("author"),
                        "published_at": entry.get("created_at"),
                        "thread_url": post["url"],
                    },
                    route={"network": entry["network"], "spec": spec},
                    public={"author": entry.get("author"), "published_at": entry.get("created_at")},
                )
            )
        if len(items) >= max_items:
            items = items[:max_items]
            break
    output_dir = output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    return write_typed_pack(
        workflow=SOCIAL_WORKFLOW,
        output_format="social",
        output_dir=output_dir,
        items=items,
        pack_filename="social.pack.json",
        index_filename="social.index.json",
        items_filename="social.items.ndjson",
        summary_filename="SOCIAL.md",
        index_payload={
            "schema_version": 3,
            "workflow": SOCIAL_WORKFLOW,
            "threads": [
                {"network": t["network"], "spec": t["spec"], "replies": len(t["replies"])} for t in threads
            ],
        },
        summary_markdown=simple_summary_markdown(title="Social Pack", source=", ".join(sources), items=items),
        result_summary={"thread_count": len(threads), "item_count": len(items)},
        objective="Review social posts and replies for " + ", ".join(sources[:3]),
        chunk_tokens=chunk_tokens,
        prepare_level=prepare_level,
    )


async def async_build_social_pack(sources: list[str], **kwargs: Any) -> dict[str, Any]:
    return await asyncio.to_thread(build_social_pack, sources, **kwargs)
