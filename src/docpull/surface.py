"""Public surface registry for the DocPull CLI, Python SDK, and MCP server.

This module is intentionally data-only. CLI help, SDK exports, MCP surface
checks, and docs/tests should read from here instead of duplicating command
lists in separate files.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

CliTier = Literal["core", "packs", "advanced"]
CLI_TIERS: tuple[CliTier, ...] = ("core", "packs", "advanced")
CLI_TIER_TITLES: dict[CliTier, str] = {"core": "Core", "packs": "Packs", "advanced": "Advanced"}


@dataclass(frozen=True)
class CliCommand:
    """One public root-level CLI workflow."""

    name: str
    description: str
    pack_kind: str | None = None
    """Set for ``<kind>-pack`` builders: also reachable as ``docpull pack build <kind>``."""
    tier: CliTier = "advanced"
    """Root help shows core and packs; ``docpull help --all`` shows every tier."""
    experimental: bool = False


PUBLIC_CLI_COMMANDS: tuple[CliCommand, ...] = (
    CliCommand("init", "Create a persistent DocPull project", tier="core"),
    CliCommand("add", "Add URL, alias, or typed sources to a project", tier="core"),
    CliCommand("remove", "Remove sources and re-pin the lockfile without them", tier="core"),
    CliCommand("install", "Validate context dependencies and write a lockfile", tier="core"),
    CliCommand("update", "Refetch named sources and pin a complete lockfile", tier="core"),
    CliCommand("outdated", "Check which sources changed upstream since the locked run", tier="core"),
    CliCommand("query", "Query locked context with budgets, version filters, and citations", tier="core"),
    CliCommand("impact", "Report saved citations that a source change made stale or broken", tier="core"),
    CliCommand("claims", "List facts locked pages state (prices, limits, dates) and where sources disagree"),
    CliCommand("reliance", "Index which saved outputs cite which claims and pages"),
    CliCommand("hub", "Share lock summaries across repos and agents; report drift between them"),
    CliCommand("inventory", "Write the locked web context as a CycloneDX or SPDX document"),
    CliCommand("skills", "Install DocPull's agent skill for Claude Code, Codex, or Cursor"),
    CliCommand("deps", "Show context dependency and lockfile status"),
    CliCommand("sources", "List bundled context source aliases"),
    CliCommand("sync", "Sync configured project sources", tier="core"),
    CliCommand("diff", "Diff project runs"),
    CliCommand("status", "Show project status", tier="core"),
    CliCommand("history", "Show project run history"),
    CliCommand("review", "Write a source-health/diff review for a run"),
    CliCommand("release", "Create versioned context-pack release artifacts"),
    CliCommand("gc", "Remove old project runs, archives, and query indexes (dry run unless --yes)"),
    CliCommand("hold", "Keep runs through gc and retention (legal holds)"),
    CliCommand("readiness", "Map the last sync to AgentReady checks for each source (local, no fetch)"),
    CliCommand("ci", "Run Context CI checks for project or pack context", tier="core"),
    CliCommand("watch", "Sync, diff, and export one source"),
    CliCommand("parse", "Parse local PDF/DOCX/text files into a v3 pack"),
    CliCommand("render", "Render one public URL or check optional browser backends", experimental=True),
    CliCommand("search", "Search the web through self-hosted SearXNG, Marginalia, or a discovery index"),
    CliCommand("index", "Build, download, and list offline discovery index shards"),
    CliCommand("registry", "Export shareable pack recipes and verify installed ones"),
    CliCommand(
        "research", "Answer a question with cited passages from web search and local fetching", tier="packs"
    ),
    CliCommand("openapi-pack", "Build a local v3 pack from an OpenAPI spec", pack_kind="openapi"),
    CliCommand(
        "feed-pack", "Build a local v3 pack from an RSS, Atom, JSON Feed, or feed page", pack_kind="feed"
    ),
    CliCommand("paper-pack", "Build a local v3 pack from papers and scholarly metadata", pack_kind="paper"),
    CliCommand("repo-pack", "Build a local v3 pack from a public GitHub repository", pack_kind="repo"),
    CliCommand(
        "package-pack", "Build a local v3 pack from npm or PyPI package metadata", pack_kind="package"
    ),
    CliCommand(
        "standards-pack",
        "Build a local v3 pack from RFC, IETF, W3C, or WHATWG standards",
        pack_kind="standards",
    ),
    CliCommand("dataset-pack", "Build a v3 pack from local or HTTPS JSON/CSV datasets", pack_kind="dataset"),
    CliCommand(
        "transcript-pack", "Build a local v3 pack from transcript files or URLs", pack_kind="transcript"
    ),
    CliCommand(
        "wiki-pack", "Build a local v3 pack from Wikimedia/MediaWiki REST page content", pack_kind="wiki"
    ),
    CliCommand("brand-pack", "Build an evidence-backed brand knowledge pack", pack_kind="brand"),
    CliCommand("website-pack", "Build a portable baseline-aware website snapshot", pack_kind="website"),
    CliCommand("product-pack", "Build cited product and pricing evidence", pack_kind="product"),
    CliCommand("styleguide-pack", "Build a cited design-token and styleguide pack", pack_kind="styleguide"),
    CliCommand("image-pack", "Build a bounded visual asset manifest", pack_kind="image"),
    CliCommand(
        "screenshot-pack",
        "Capture an explicitly enabled local screenshot pack",
        pack_kind="screenshot",
        experimental=True,
    ),
    CliCommand(
        "policy-pack",
        "Discover policies and emit clause-level change evidence",
        pack_kind="policy",
        experimental=True,
    ),
    CliCommand(
        "relationship-pack",
        "Extract cited relationship candidates for human review",
        pack_kind="relationship",
    ),
    CliCommand("mcp", "Run the MCP server over stdio or local HTTP"),
    CliCommand("policy", "Validate or explain source policy files"),
    CliCommand("auth", "Check authenticated source access without writing content"),
    CliCommand("refresh", "Refresh an existing local pack and write change reports"),
    CliCommand("pack", "Score, diff, audit, search, cite, and prepare context packs", tier="packs"),
    CliCommand("contracts", "List or export versioned cross-repository JSON Schemas"),
    CliCommand("graph", "Build and query local cited source graphs for context packs", tier="packs"),
    CliCommand("export", "Export a pack for agent or RAG tools", tier="packs"),
    CliCommand("serve", "Serve a local pack over localhost JSON routes"),
    CliCommand("share", "Serve a Markdown or HTML report at a local URL", experimental=True),
    CliCommand("monitor", "Run cron-friendly local pack monitors"),
)
PUBLIC_CLI_COMMAND_NAMES = tuple(command.name for command in PUBLIC_CLI_COMMANDS)
PACK_BUILD_KINDS: dict[str, str] = {
    command.pack_kind: command.name for command in PUBLIC_CLI_COMMANDS if command.pack_kind
}

PRUNED_CLI_COMMANDS = frozenset(
    {
        "remote",
        "eval-set",
        "evalgen",
        "freshdocs",
        "scrape",
        "batch",
        "crawl",
        "extract",
        "answer",
        "entities",
        "brief",
        "images",
        "screenshot",
        "free-core-smoke",
        "parallel",
        "providers",
        "provider",
        "tavily",
        "exa",
        "benchmark",
        "discover",
        "answer-pack",
        "evidence-pack",
        "extract-pack",
        "map",
        "crawl-pack",
        "research-pack",
        "entities-pack",
        "extract-schema",
        "search-pack",
    }
)

PUBLIC_SDK_EXPORTS = (
    "__version__",
    "async_build_dataset_pack",
    "async_build_package_pack",
    "async_build_paper_pack",
    "async_build_repo_pack",
    "async_build_standards_pack",
    "async_build_transcript_pack",
    "async_build_wiki_pack",
    "async_run_workflow",
    "ArtifactManifest",
    "ChangeEvent",
    "EvidenceSpan",
    "IntelligenceBundle",
    "CoverageResult",
    "RelationshipCandidate",
    "RelationshipPack",
    "WebsiteSnapshot",
    "WebsiteSnapshotDocument",
    "SourceAuthority",
    "WorkflowRequest",
    "WorkflowResult",
    "bundled_schema_path",
    "write_contract_schemas",
    "create_workflow_request",
    "run_workflow",
    "Fetcher",
    "fetch_blocking",
    "fetch_one",
    "refresh_pack",
    "audit_pack",
    "build_dataset_pack",
    "build_brand_pack",
    "build_feed_pack",
    "build_openapi_pack",
    "build_package_pack",
    "build_paper_pack",
    "build_policy_pack",
    "build_relationship_pack",
    "build_product_pack",
    "build_repo_pack",
    "build_standards_pack",
    "build_styleguide_pack",
    "build_website_pack",
    "build_transcript_pack",
    "build_wiki_pack",
    "build_image_pack",
    "capture_screenshot_pack",
    "validate_website_snapshot_pack",
    "parse_documents",
    "parse_one_document",
    "DocumentParseError",
    "ParsedDocument",
    "score_pack",
    "score_pack_sources",
    "diff_packs",
    "build_citation_map",
    "build_intelligence_bundle",
    "build_company_brain_bundle",
    "extract_pack_entities",
    "search_pack",
    "query_context",
    "ContextQueryError",
    "build_research_brief",
    "prepare_pack",
    "validate_pack_contract",
    "run_context_ci",
    "ContextCIError",
    "CIThresholds",
    "export_pack",
    "ExportResult",
    "GraphError",
    "build_graph",
    "load_graph",
    "graph_status",
    "query_graph",
    "graph_neighbors",
    "refresh_graph",
    "load_pack",
    "LocalPack",
    "PackReadError",
    "PackSource",
    "create_pack_app",
    "PackASGIApp",
    "PackServerError",
    "create_report_server",
    "render_report_document",
    "ReportHTTPServer",
    "ShareError",
    "PageContext",
    "PolicyConfig",
    "DocpullConfig",
    "ProfileName",
    "CrawlConfig",
    "ContentFilterConfig",
    "OutputConfig",
    "NetworkConfig",
    "PerformanceConfig",
    "CacheConfig",
    "BudgetConfig",
    "RenderActionPolicy",
    "RenderConfig",
    "RenderViewport",
    "Renderer",
    "RenderedPage",
    "AgentBrowserRenderer",
    "VercelSandboxRenderer",
    "E2BSandboxRenderer",
    "RenderError",
    "RendererUnavailableError",
    "agent_browser_binary",
    "check_agent_browser_availability",
    "check_vercel_sandbox_availability",
    "check_e2b_sandbox_availability",
    "check_render_backend_availability",
    "estimate_cloud_render_cost_usd",
    "render_url",
    "render_url_to_directory",
    "EventType",
    "FetchEvent",
    "FetchStats",
    "SqliteSearchResult",
    "search_sqlite_documents",
    "CacheManager",
    "StreamingDeduplicator",
    "Chunk",
    "TokenCounter",
    "chunk_markdown",
)

PUBLIC_CONTEXT_PACK_EXPORTS = (
    "async_build_dataset_pack",
    "async_build_package_pack",
    "async_build_paper_pack",
    "async_build_repo_pack",
    "async_build_standards_pack",
    "async_build_transcript_pack",
    "async_build_wiki_pack",
    "build_brand_pack",
    "build_dataset_pack",
    "build_feed_pack",
    "build_openapi_pack",
    "build_package_pack",
    "build_paper_pack",
    "build_policy_pack",
    "build_relationship_pack",
    "build_product_pack",
    "build_repo_pack",
    "build_standards_pack",
    "build_styleguide_pack",
    "build_website_pack",
    "build_transcript_pack",
    "build_wiki_pack",
    "build_image_pack",
    "capture_screenshot_pack",
    "validate_website_snapshot_pack",
)

PRUNED_SDK_EXPORTS = frozenset(
    {
        "answer_pack",
        "extract_schema",
        "build_search_pack",
        "extract_pack",
        "map_sources",
        "crawl_pack",
        "research_pack",
        "entities_pack",
        "validate_structured_output",
        "ParityWorkflowError",
        "ScrapeResult",
        "ScrapeRunResult",
        "Scraper",
        "scrape_one",
        "scrape_one_blocking",
        "scrape_site",
    }
)

PRUNED_CONTEXT_PACK_EXPORTS = frozenset(
    {
        "extract_schema",
        "build_search_pack",
    }
)

McpToolset = Literal["core", "packs", "project", "all"]
MCP_TOOLSETS: tuple[McpToolset, ...] = ("core", "packs", "project", "all")

MCP_TOOL_TOOLSETS: dict[str, tuple[McpToolset, ...]] = {
    "fetch_url": ("core",),
    "render_url": (),
    "ensure_docs": ("core",),
    "list_sources": ("core",),
    "list_indexed": ("core",),
    "grep_docs": ("core",),
    "read_doc": ("core",),
    "workflow_run": ("packs",),
    "website_pack": ("packs",),
    "brand_pack": ("packs",),
    "product_pack": ("packs",),
    "styleguide_pack": ("packs",),
    "image_pack": ("packs",),
    "screenshot_pack": ("packs",),
    "policy_pack": ("packs",),
    "relationship_pack": ("packs",),
    "intelligence_bundle": ("packs",),
    "pack_score": ("packs",),
    "pack_diff": ("packs",),
    "refresh_pack": ("packs",),
    "audit_pack": ("packs",),
    "pack_citations": ("packs",),
    "pack_entities": ("packs",),
    "pack_search": ("packs",),
    "context_query": ("core",),
    "context_impact": ("core",),
    "pack_brief": ("packs",),
    "pack_prepare": ("packs",),
    "graph_build": ("packs",),
    "graph_status": ("packs",),
    "graph_query": ("packs",),
    "graph_neighbors": ("packs",),
    "graph_refresh": ("packs",),
    "validate_policy": (),
    "explain_routes": (),
    "export_pack": ("packs",),
    "serve_pack_status": (),
    "add_source": (),
    "remove_source": (),
    "project_status": ("core", "project"),
    "project_outdated": ("project",),
    "project_install": ("project",),
    "project_sync": ("project",),
    "project_update": ("project",),
}
"""Toolset tags per public MCP tool. Every tool is also in ``all``; an empty tuple means ``all`` only."""

PUBLIC_MCP_TOOLS = frozenset(MCP_TOOL_TOOLSETS)


def parse_mcp_toolsets(values: Iterable[str]) -> frozenset[McpToolset]:
    """Parse repeatable or comma-separated toolset names. Empty input means ``all``."""
    selected: set[McpToolset] = set()
    for value in values:
        for raw in value.split(","):
            name = raw.strip().lower()
            if not name:
                continue
            match = next((toolset for toolset in MCP_TOOLSETS if toolset == name), None)
            if match is None:
                choices = ", ".join(MCP_TOOLSETS)
                raise ValueError(f"unknown MCP toolset {raw.strip()!r}; choose from {choices}")
            selected.add(match)
    return frozenset(selected) if selected else frozenset({"all"})


def mcp_tools_for_toolsets(toolsets: Iterable[str]) -> frozenset[str]:
    """Return the public MCP tool names enabled by ``toolsets``."""
    enabled = set(toolsets)
    if "all" in enabled:
        return PUBLIC_MCP_TOOLS
    return frozenset(name for name, tags in MCP_TOOL_TOOLSETS.items() if enabled.intersection(tags))


PRUNED_MCP_TOOLS = frozenset(
    {
        "parallel_context_pack",
        "parallel_api_pack",
        "discover_sources",
        "fetch_discovered_sources",
        "extract_pack",
        "map_sources",
        "crawl_pack",
        "research_pack",
        "entities_pack",
        "extract_schema",
        "search_pack",
        "answer_pack",
    }
)

PUBLIC_PACK_SUBCOMMANDS = frozenset(
    {
        "validate",
        "score",
        "audit",
        "publish",
        "basis",
        "redact",
        "diff",
        "sources",
        "citations",
        "entities",
        "search",
        "brief",
        "prepare",
        "intelligence-bundle",
        "company-brain",
        "seal",
        "verify-seal",
        "keygen",
    }
)
PRUNED_PACK_SUBCOMMANDS: frozenset[str] = frozenset()
PRUNED_PACKAGE_EXTRAS = frozenset({"playwright", "parallel", "observability"})
PRUNED_BUILTIN_SOURCE_ALIASES = frozenset({"parallel"})


PACK_BUILD_LINE = ("pack build", "Build a v3 pack: docpull pack build <kind> --help")
MORE_HELP_LINE = "More: docpull help --all"


# Help order for the short tiers; anything not listed keeps registry order after these.
_CLI_HELP_ORDER = (
    "init",
    "add",
    "sync",
    "query",
    "impact",
    "ci",
    "outdated",
    "update",
    "remove",
    "install",
    "status",
    "pack",
    "research",
    "graph",
    "export",
)


def _help_rank(command: CliCommand) -> int:
    return _CLI_HELP_ORDER.index(command.name) if command.name in _CLI_HELP_ORDER else len(_CLI_HELP_ORDER)


def _cli_rows(tier: CliTier, *, experimental: bool) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    commands = [command for command in PUBLIC_CLI_COMMANDS if command.tier == tier and not command.pack_kind]
    for command in sorted(commands, key=_help_rank):
        suffix = " (experimental)" if experimental and command.experimental else ""
        rows.append((command.name, command.description + suffix))
        if command.name == "pack":
            rows.append(PACK_BUILD_LINE)
    return rows


def _format_rows(title: str, rows: list[tuple[str, str]], *, width: int, pad: str) -> list[str]:
    return [f"{title}:", *(f"{pad}{name.ljust(width)} {description}" for name, description in rows)]


def format_cli_subcommands(*, indent: int = 2) -> str:
    """Return the root help command block: Core, then Packs, then a pointer to ``help --all``.

    Advanced commands and ``<kind>-pack`` builders still route; ``docpull help --all`` lists them.
    """
    pad = " " * indent
    core = _cli_rows("core", experimental=False)
    packs = _cli_rows("packs", experimental=False)
    width = max(len(name) for name, _ in (*core, *packs)) + 1
    lines = _format_rows("Core", core, width=width, pad=pad)
    lines.append("")
    lines.extend(_format_rows("Packs", packs, width=width, pad=pad))
    lines.extend(["", MORE_HELP_LINE])
    return "\n".join(lines)


def format_cli_all_commands(*, indent: int = 2) -> str:
    """Return every public command grouped by tier, for ``docpull help --all``."""
    pad = " " * indent
    groups = [(CLI_TIER_TITLES[tier], _cli_rows(tier, experimental=True)) for tier in CLI_TIERS]
    builders = [
        (command.name, command.description + (" (experimental)" if command.experimental else ""))
        for command in PUBLIC_CLI_COMMANDS
        if command.pack_kind
    ]
    width = max(len(name) for _, rows in groups for name, _ in rows)
    width = max(width, *(len(name) for name, _ in builders)) + 1
    lines = ["usage: docpull <command> [options]", "       docpull help <command>", ""]
    for title, rows in groups:
        lines.extend(_format_rows(title, rows, width=width, pad=pad))
        lines.append("")
    lines.extend(
        _format_rows(
            "Pack builders (docpull pack build <kind>, or docpull <kind>-pack)",
            builders,
            width=width,
            pad=pad,
        )
    )
    return "\n".join(lines)


def format_pack_build_kinds(*, indent: int = 2) -> str:
    pad = " " * indent
    width = max(len(kind) for kind in PACK_BUILD_KINDS) + 1
    by_name = {command.name: command for command in PUBLIC_CLI_COMMANDS}
    lines = ["usage: docpull pack build <kind> [options]", "", "Kinds:"]
    lines.extend(
        f"{pad}{kind.ljust(width)} {by_name[name].description}" for kind, name in PACK_BUILD_KINDS.items()
    )
    return "\n".join(lines)
