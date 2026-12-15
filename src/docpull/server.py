"""HTTP server for ``docpull serve``: a built pack as a read-only JSON API.

:func:`create_pack_app` exposes one local pack over ``/health``, ``/manifest``,
``/documents``, ``/search``, ``/citations``, and ``/sources``, bound to loopback
unless network binding is explicitly allowed. ``docpull serve --compat`` instead
starts the Tavily/Exa/Firecrawl-compatible shims from :mod:`docpull.compat_api`.
This is unrelated to :mod:`docpull.mcp.server`, the stdio MCP tool server behind
``docpull mcp``.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
from collections.abc import Awaitable, Callable, MutableMapping
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote

from rich.console import Console
from rich.markup import escape

from .pack_reader import DEFAULT_DOCUMENT_LIMIT, PackReadError, load_pack

ASGIScope = MutableMapping[str, Any]
ASGIMessage = MutableMapping[str, Any]
ASGIReceive = Callable[[], Awaitable[ASGIMessage]]
ASGISend = Callable[[ASGIMessage], Awaitable[None]]

DEFAULT_SERVE_HOST = "127.0.0.1"
DEFAULT_SERVE_PORT = 8765


class PackServerError(RuntimeError):
    """User-facing local pack server error."""


class PackASGIApp:
    """Small JSON-only ASGI app backed by local pack files."""

    def __init__(self, pack_dir: Path | str, *, readonly: bool = True) -> None:
        self.pack_dir = Path(pack_dir).expanduser().resolve()
        self.readonly = readonly

    async def __call__(self, scope: ASGIScope, receive: ASGIReceive, send: ASGISend) -> None:
        scope_type = str(scope.get("type") or "")
        if scope_type == "lifespan":
            await _handle_lifespan(receive, send)
            return
        if scope_type != "http":
            await _json_response(send, 500, {"error": "Unsupported ASGI scope"})
            return

        method = str(scope.get("method") or "GET").upper()
        if method != "GET":
            await _json_response(send, 405, {"error": "Only GET endpoints are supported"})
            return

        try:
            payload, status = self._route(scope)
        except PackReadError as err:
            payload, status = {"error": str(err)}, 400
        except Exception as err:  # noqa: BLE001 - request boundary: any failure becomes a JSON 500
            payload, status = {"error": f"Pack server failed: {err}"}, 500
        await _json_response(send, status, payload)

    def _route(self, scope: ASGIScope) -> tuple[dict[str, Any], int]:
        raw_path = str(scope.get("path") or "/")
        path = raw_path.rstrip("/") or "/"
        query = parse_qs(bytes(scope.get("query_string") or b"").decode("utf-8"))
        pack = load_pack(self.pack_dir)

        if path == "/health":
            return pack.health_payload(), 200
        if path == "/manifest":
            return pack.manifest, 200
        if path == "/documents":
            limit = _query_int(query, "limit", DEFAULT_DOCUMENT_LIMIT)
            offset = _query_int(query, "offset", 0)
            return pack.documents_payload(limit=limit, offset=offset), 200
        if path.startswith("/documents/"):
            document_id = unquote(path.removeprefix("/documents/"))
            record = pack.find_document(document_id)
            if record is None:
                return {"error": "Document not found", "document_id": document_id}, 404
            return pack.document_payload(record, include_content=True), 200
        if path == "/search":
            query_values = query.get("q") or []
            search_query = query_values[0].strip() if query_values else ""
            if not search_query:
                return {"error": "Missing required query parameter: q"}, 400
            limit = _query_int(query, "limit", 10)
            return pack.search_payload(search_query, limit=limit), 200
        if path == "/citations":
            return pack.citations_payload(), 200
        if path == "/sources":
            return {
                "schema_version": 1,
                "pack_dir": str(pack.pack_dir),
                "source_count": len(pack.sources),
                "sources": [source.to_dict() for source in pack.sources],
            }, 200
        return {"error": "Not found", "path": raw_path}, 404


def create_pack_app(pack_dir: Path | str, *, readonly: bool = True) -> PackASGIApp:
    """Create a localhost-oriented ASGI app over a DocPull pack directory."""
    return PackASGIApp(pack_dir, readonly=readonly)


def create_serve_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="docpull serve",
        description="Serve a local DocPull pack as a localhost-only JSON API",
    )
    parser.add_argument("pack_dir", type=Path, nargs="?", help="Pack directory to serve")
    parser.add_argument("--host", default=DEFAULT_SERVE_HOST, help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=DEFAULT_SERVE_PORT, help="Bind port (default: 8765)")
    parser.add_argument(
        "--readonly",
        action="store_true",
        help="Accepted for explicitness; pack serving is read-only by default",
    )
    parser.add_argument(
        "--allow-network-bind",
        action="store_true",
        help="Allow non-loopback hosts such as 0.0.0.0",
    )
    parser.add_argument(
        "--compat",
        action="store_true",
        help="Serve Tavily /extract, Exa /contents, and Firecrawl /scrape request shapes from local fetching",
    )
    parser.add_argument(
        "--search-backend",
        choices=("searxng", "marginalia", "index"),
        help="With --compat, serve /search routes through this backend",
    )
    parser.add_argument("--searxng-url", help="With --search-backend searxng, the SearXNG base URL")
    parser.add_argument("--llm-url", help="With --compat, an OpenAI-compatible base URL for answers")
    parser.add_argument("--llm-model", help="Model name for --llm-url")
    parser.add_argument(
        "--llm-api-key-env", metavar="NAME", help="Environment variable holding the model key"
    )
    parser.add_argument(
        "--allow-remote-llm",
        action="store_true",
        help="Allow a non-localhost model endpoint, which may cost money",
    )
    parser.add_argument(
        "--index-dir", type=Path, help="With --search-backend index, the installed shard directory"
    )
    parser.add_argument(
        "--api-key-env",
        metavar="NAME",
        help="With --compat, require the API key stored in this environment variable",
    )
    return parser


def run_serve_cli(argv: list[str] | None = None) -> int:
    parser = create_serve_parser()
    args = parser.parse_args(argv)
    console = Console()
    if args.compat:
        return _run_compat(args, console)
    if args.pack_dir is None:
        parser.error("pack_dir is required unless --compat is set")
    try:
        validate_bind_host(args.host, allow_network_bind=args.allow_network_bind)
        load_pack(args.pack_dir)
    except (PackServerError, PackReadError) as err:
        console.print("[red]Serve error:[/red] " + escape(str(err)))
        return 1

    try:
        import uvicorn
    except ImportError:
        console.print(
            "[red]Serve error:[/red] uvicorn is required for `docpull serve`. "
            "Install with `pip install docpull[serve]`."
        )
        return 1

    app = create_pack_app(args.pack_dir, readonly=True)
    console.print(
        f"[green]Serving:[/green] {Path(args.pack_dir).resolve()} on http://{args.host}:{args.port}"
    )
    uvicorn.run(app, host=args.host, port=args.port)
    return 0


def _run_compat(args: argparse.Namespace, console: Console) -> int:
    from .compat_api import CompatASGIApp
    from .research import ResearchError, _check_llm, llm_config_from_args
    from .web_search import search_web

    api_key = None
    try:
        validate_bind_host(args.host, allow_network_bind=args.allow_network_bind)
        if args.api_key_env:
            api_key = os.environ.get(args.api_key_env) or None
            if api_key is None:
                raise PackServerError(f"Environment variable {args.api_key_env} is empty or unset.")
        if api_key is None and not _is_loopback_host(args.host):
            raise PackServerError("A non-localhost --compat server requires --api-key-env.")
        try:
            llm = llm_config_from_args(args)
            if llm is not None:
                _check_llm(llm)
        except ResearchError as err:
            raise PackServerError(str(err)) from err
        import uvicorn
    except PackServerError as err:
        console.print("[red]Serve error:[/red] " + escape(str(err)))
        return 1
    except ImportError:
        console.print("[red]Serve error:[/red] `docpull serve` needs uvicorn: `pip install docpull[serve]`.")
        return 1
    console.print(f"[green]Serving compatible extract API[/green] on http://{args.host}:{args.port}")
    search = None
    if args.search_backend:

        async def search(
            query: str, max_results: int, include: list[str], exclude: list[str], content: bool
        ) -> Any:
            return await search_web(
                query,
                backend=args.search_backend,
                max_results=max_results,
                include_domains=include,
                exclude_domains=exclude,
                include_content=content,
                searxng_url=args.searxng_url,
                index_dir=args.index_dir,
            )

    app = CompatASGIApp(search=search, llm=llm, api_key=api_key)
    uvicorn.run(app, host=args.host, port=args.port)
    return 0


def validate_bind_host(host: str, *, allow_network_bind: bool = False) -> None:
    """Refuse non-localhost binds unless the caller explicitly opts in."""
    if allow_network_bind:
        return
    if _is_loopback_host(host):
        return
    raise PackServerError(
        f"Refusing non-localhost bind host {host!r}; pass --allow-network-bind to expose the pack."
    )


async def _handle_lifespan(receive: ASGIReceive, send: ASGISend) -> None:
    while True:
        message = await receive()
        message_type = message.get("type")
        if message_type == "lifespan.startup":
            await send({"type": "lifespan.startup.complete"})
        elif message_type == "lifespan.shutdown":
            await send({"type": "lifespan.shutdown.complete"})
            return


async def _json_response(send: ASGISend, status: int, payload: dict[str, Any]) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json; charset=utf-8"),
                (b"content-length", str(len(body)).encode("ascii")),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


def _query_int(query: dict[str, list[str]], key: str, default: int) -> int:
    values = query.get(key)
    if not values:
        return default
    try:
        return int(values[0])
    except ValueError:
        return default


def _is_loopback_host(host: str) -> bool:
    normalized = host.strip().strip("[]").lower()
    if normalized == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False
