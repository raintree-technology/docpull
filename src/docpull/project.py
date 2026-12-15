"""Persistent DocPull project workflows.

This module keeps project mode as an orchestration layer over the existing
fetcher, pack, manifest, diff, and export primitives. A project run is also a
normal local DocPull pack, so existing pack tooling can read it directly.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import html
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import yaml
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator
from rich.console import Console
from rich.markup import escape

from ._fileutil import atomic_write_text, file_lock, replace_keeping_mode
from ._jsonutil import dict_value as _dict_value
from ._jsonutil import read_json, write_json
from ._jsonutil import stable_id as _stable_id
from .accounting import RunAccounting, current_spend, shared_spend
from .context_aliases import context_alias_for_url, get_context_alias, list_context_aliases
from .conversion.chunking import TokenCounter, chunk_markdown
from .exports import export_pack
from .frozen import FrozenArtifactError, create_run_artifact, run_fingerprints, stage_run_artifact
from .judge import DEFAULT_ANTHROPIC_MODEL, _AnthropicMessagesClient, _JudgeTransportError
from .models.config import (
    AuthConfig,
    AuthType,
    BudgetConfig,
    CacheConfig,
    ContentFilterConfig,
    CrawlConfig,
    DocpullConfig,
    OutputConfig,
    ProfileName,
    RenderConfig,
)
from .models.events import EventType, SkipReason
from .pack_tools import (
    PackToolError,
    _diff_markdown,
    build_citation_map,
    diff_packs,
)
from .time_utils import utc_now, utc_now_iso

PROJECT_SCHEMA_VERSION = 1
PROJECT_INDEX_USER_VERSION = 3
PROJECT_CONFIG_FILENAME = "docpull.yaml"
PROJECT_DIRNAME = ".docpull"
CONTEXT_LOCK_FILENAME = "context.lock.json"
DEFAULT_CHUNK_TOKENS = 4000
WATCH_AD_HOC_MAX_PAGES = 1
WATCH_AD_HOC_MAX_DEPTH = 1
SEMANTIC_MODEL_ENV = "DOCPULL_SEMANTIC_DIFF_MODEL"
SEMANTIC_ENABLE_ENV = "DOCPULL_SEMANTIC_DIFF"
ANTHROPIC_API_KEY_ENV = "ANTHROPIC_API_KEY"


def __getattr__(name: str) -> Any:
    """Preserve the historical patchable Fetcher attribute without eager imports."""
    if name == "Fetcher":
        from .core.fetcher import Fetcher

        return Fetcher
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _fetcher_class() -> Any:
    override = globals().get("Fetcher")
    if override is not None:
        return override
    from .core.fetcher import Fetcher

    return Fetcher


_RUN_ID_RE = re.compile(r"^[0-9A-Za-z_.-]+$")
_STALE_FETCH_SECONDS = 24 * 60 * 60
_SYNC_LOCK_FILENAME = "sync.lock"

logger = logging.getLogger(__name__)

SourceType = Literal[
    "auto",
    "html",
    "pdf",
    "markdown",
    "github",
    "sitemap",
    "openapi",
    "feed",
    "paper",
    "repo",
    "package",
    "standards",
    "dataset",
    "transcript",
    "wiki",
    "brand",
    "product",
    "styleguide",
    "visual",
    "policy",
    "relationship",
    "social",
]
OutputFormat = Literal["markdown", "ndjson", "sqlite", "context-pack"]
SemanticMode = Literal["auto", "off", "on", "local"]
ContextTarget = Literal["cursor", "claude", "codex", "openai", "llamaindex", "langchain"]
SourceAuthType = Literal["bearer_env", "basic_env", "cookie_env", "header_env"]
RemoteDocumentsMode = Literal["off", "pdf"]
RemoteDocumentBackend = Literal["auto", "pypdf", "pdfplumber", "markitdown", "unstructured"]
REMOTE_DOCUMENT_BACKENDS: tuple[str, ...] = ("auto", "pypdf", "pdfplumber", "markitdown", "unstructured")

CRAWL_SOURCE_TYPES: tuple[str, ...] = ("auto", "html", "pdf", "markdown", "github", "sitemap")
TYPED_PROJECT_SOURCE_TYPES: tuple[str, ...] = (
    "openapi",
    "feed",
    "paper",
    "repo",
    "package",
    "standards",
    "dataset",
    "transcript",
    "wiki",
    "brand",
    "product",
    "styleguide",
    "visual",
    "policy",
    "relationship",
    "social",
)
SOURCE_TYPES: tuple[str, ...] = (*CRAWL_SOURCE_TYPES, *TYPED_PROJECT_SOURCE_TYPES)
CONTEXT_TARGETS: tuple[str, ...] = ("cursor", "claude", "codex", "openai", "llamaindex", "langchain")

SemanticClient = Callable[[str], str]


class ProjectError(RuntimeError):
    """User-facing project workflow error."""


class ProjectSourceAuth(BaseModel):
    """Environment-backed source credential reference.

    The referenced environment variable value is resolved only at sync time and
    is never serialized into run artifacts, SQLite, or remote payloads.
    """

    type: SourceAuthType
    env: str
    policy: Literal["explicit-private", "public-token-only"] = "explicit-private"
    header_name: str | None = None

    model_config = {"extra": "forbid"}

    @field_validator("env")
    @classmethod
    def _validate_env(cls, value: str) -> str:
        env = value.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", env):
            raise ValueError("auth env must be a valid environment variable name")
        return env

    @model_validator(mode="after")
    def _validate_header_name(self) -> ProjectSourceAuth:
        if self.type == "header_env" and not self.header_name:
            raise ValueError("header_env auth requires header_name")
        if self.type != "header_env" and self.header_name:
            raise ValueError("header_name is only valid for header_env auth")
        return self


class ProjectSearchSpec(BaseModel):
    """A search query whose result set is the source: locked like discovered URLs.

    Sync fetches the pinned result URLs; ``docpull update --discover`` reruns the
    query and re-pins; ``docpull outdated`` reports result drift.
    """

    query: str = Field(min_length=1, max_length=500)
    backend: Literal["searxng", "marginalia", "index", "brave", "exa", "parallel", "tavily"]
    max_results: int = Field(10, ge=1, le=20)
    include_domains: list[str] = Field(default_factory=list)
    exclude_domains: list[str] = Field(default_factory=list)

    model_config = {"extra": "forbid"}


class ProjectSource(BaseModel):
    """One durable source in a DocPull project."""

    name: str
    url: str
    type: SourceType = "auto"
    discover: bool = False
    discovered_urls: list[str] = Field(default_factory=list)
    discovered_at: str | None = None
    auth: ProjectSourceAuth | None = None
    # Fetch exactly ``url`` with no sitemap discovery or link crawling. ``None``
    # means "infer": on for ``type: pdf`` and for URLs whose path ends in .pdf.
    single: bool | None = None
    # Per-source page cap; overrides ``crawl.max_pages`` for this source only.
    max_pages: int | None = Field(None, ge=1)
    # Per-source overrides of ``crawl.remote_documents`` / ``crawl.remote_document_backend``.
    # ``type: pdf`` implies ``remote_documents: pdf`` unless set to ``off`` here.
    remote_documents: RemoteDocumentsMode | None = None
    remote_document_backend: RemoteDocumentBackend | None = None
    # Keep only pages whose ``<html lang>`` falls under these tags (``en`` covers
    # ``en-US``). Pages with no declared language are kept.
    languages: list[str] = Field(default_factory=list)
    # ``fallback`` renders pages that come back as JS-only shells through the local
    # agent-browser backend. Never on unless set here; cloud backends are not used.
    render: Literal["off", "fallback"] | None = None
    # Regex with one group that captures the page version from the URL path, for
    # sites the built-in guess misses. Wins over a guessed version, never over one
    # the page declares.
    version_pattern: str | None = None
    # ``off`` drops versions guessed from the URL or meta tags for this source;
    # declared versions and ``version_pattern`` matches are kept.
    version_inference: Literal["auto", "off"] = "auto"
    # Freshness policy: the source's records are ``aged`` when DocPull last observed
    # them longer ago than this (``12h``, ``30d``, ``2w``). Not part of the lock.
    stale_after: str | None = None
    # Content age policy: records whose own page date (updated, else published) is
    # older than this count as aged. Pages without a date are reported as undated.
    max_content_age: str | None = None
    # Whether this source publishes about itself (a vendor's own docs or pricing).
    # ``None`` infers it per page; see ``record_meta.infer_first_party``.
    first_party: bool | None = None
    # Lock a search result set instead of a crawl. See ``ProjectSearchSpec``.
    search: ProjectSearchSpec | None = None
    # Bring-your-own-key fetch backend for this source; see ``fetch_backends``.
    fetch_backend: Literal["crawl4ai", "firecrawl", "jina", "context-dev", "parallel", "tavily"] | None = None

    model_config = {"extra": "forbid"}

    @field_validator("stale_after", "max_content_age")
    @classmethod
    def _validate_stale_after(cls, value: str | None) -> str | None:
        from .freshness import FreshnessError, validate_duration

        try:
            return validate_duration(value)
        except FreshnessError as err:
            raise ValueError(str(err)) from err

    @field_validator("version_inference", mode="before")
    @classmethod
    def _yaml_bool_version_inference(cls, value: Any) -> Any:
        # YAML 1.1 reads an unquoted ``off`` as false.
        return "off" if value is False else value

    @field_validator("version_pattern")
    @classmethod
    def _validate_version_pattern(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if len(value) > 200:
            raise ValueError("version_pattern must be at most 200 characters")
        try:
            compiled = re.compile(value)
        except re.error as err:
            raise ValueError(f"version_pattern is not a valid regex: {err}") from err
        if compiled.groups != 1:
            raise ValueError("version_pattern must have exactly one capture group")
        return value

    @field_validator("languages")
    @classmethod
    def _validate_languages(cls, value: list[str]) -> list[str]:
        from .metadata_extractor import normalize_language

        tags = [normalize_language(item) for item in value if item.strip()]
        if any(not re.fullmatch(r"[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})*", tag) for tag in tags):
            raise ValueError("languages must be BCP 47 tags such as en or pt-BR")
        return list(dict.fromkeys(tags))

    @property
    def is_single(self) -> bool:
        if self.single is not None:
            return self.single
        return self.type == "pdf" or urlparse(self.url).path.lower().endswith(".pdf")

    def effective_max_pages(self, crawl: ProjectCrawlConfig) -> int | None:
        if self.is_single:
            return 1
        return self.max_pages if self.max_pages is not None else crawl.max_pages

    def effective_remote_documents(self, crawl: ProjectCrawlConfig) -> RemoteDocumentsMode:
        if self.remote_documents is not None:
            return self.remote_documents
        if self.type == "pdf":
            return "pdf"
        return crawl.remote_documents

    def effective_remote_document_backend(self, crawl: ProjectCrawlConfig) -> RemoteDocumentBackend:
        return self.remote_document_backend or crawl.remote_document_backend

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        name = _slug(value)
        if not name:
            raise ValueError("source name must not be empty")
        return name

    @field_validator("url")
    @classmethod
    def _validate_url(cls, value: str) -> str:
        url = value.strip()
        if not url:
            raise ValueError("source url must not be empty")
        parsed = urlparse(url)
        if parsed.username or parsed.password:
            raise ValueError("source url must not contain embedded credentials")
        return url

    @model_validator(mode="after")
    def _validate_source_spec(self) -> ProjectSource:
        parsed = urlparse(self.url)
        if self.type in CRAWL_SOURCE_TYPES:
            if parsed.scheme != "https" or not parsed.netloc:
                raise ValueError("crawl source url must be an absolute https URL")
            if self.single and self.discover:
                raise ValueError("single-URL sources cannot use discovery")
            if self.fetch_backend is not None and self.render is not None and self.render != "off":
                raise ValueError("fetch_backend and render cannot be combined")
            if self.search is not None and self.single:
                raise ValueError("search sources fetch their result set; single does not apply")
            return self
        if self.search is not None:
            raise ValueError("search applies to crawl sources only")
        if (
            self.single is not None
            or self.max_pages is not None
            or self.remote_documents is not None
            or self.remote_document_backend is not None
        ):
            raise ValueError("single, max_pages, and remote_documents apply to crawl sources only")
        if self.type not in TYPED_PROJECT_SOURCE_TYPES:
            raise ValueError(f"unsupported source type: {self.type}")
        if not _typed_project_source_spec_allowed(self.type, self.url):
            raise ValueError(f"{self.type} source is not a supported typed source spec")
        if self.auth is not None:
            raise ValueError("typed project sources do not support auth credentials yet")
        return self

    @field_validator("discovered_urls")
    @classmethod
    def _validate_discovered_urls(cls, value: list[str]) -> list[str]:
        seen: set[str] = set()
        urls: list[str] = []
        for item in value:
            url = item.strip()
            parsed = urlparse(url)
            if parsed.scheme not in {"https"} or not parsed.netloc:
                raise ValueError("discovered URLs must be absolute https URLs")
            if parsed.username or parsed.password:
                raise ValueError("discovered URLs must not contain embedded credentials")
            if url not in seen:
                urls.append(url)
                seen.add(url)
        return urls


class ProjectCrawlConfig(BaseModel):
    """Crawl settings used by project sync."""

    max_pages: int | None = Field(500, ge=1)
    max_depth: int = Field(5, ge=1)
    max_concurrent: int = Field(10, ge=1)
    per_host_concurrent: int = Field(3, ge=1)
    rate_limit: float = Field(0.5, ge=0)
    include_paths: list[str] = Field(default_factory=list)
    exclude_paths: list[str] = Field(default_factory=list)
    streaming_discovery: bool = True
    # Explicit opt-in to download and locally parse remote PDFs (same switch as
    # `docpull URL --remote-documents pdf`). Sources may override it.
    remote_documents: RemoteDocumentsMode = "off"
    remote_document_backend: RemoteDocumentBackend = "auto"
    # Seed discovery from /llms.txt and /.well-known/ai-catalog.json.
    agent_files: bool = True
    # One robots-checked random-path probe per host to skip soft 404 pages.
    soft_404: bool = True

    model_config = {"extra": "forbid"}


# Crawl fields added after 6.10 are written to docpull.yaml only when changed.
_CRAWL_TIDY_DEFAULTS = {"agent_files": True, "soft_404": True}


class ProjectPolicyConfig(BaseModel):
    """Project source policy."""

    robots: Literal["respect"] = "respect"

    model_config = {"extra": "forbid"}


class ProjectBudgetConfig(BaseModel):
    """Project spend guard."""

    maximum_paid_cost_usd: float | None = Field(0, ge=0)

    model_config = {"extra": "forbid"}


class ProjectRefreshConfig(BaseModel):
    """Refresh preferences for project commands."""

    schedule: str = "manual"
    semantic_diff: SemanticMode = "auto"

    model_config = {"extra": "forbid"}


class ProjectCIConfig(BaseModel):
    """Context CI thresholds for project runs."""

    min_pack_score: int = Field(80, ge=0, le=100)
    min_audit_score: int = Field(80, ge=0, le=100)
    min_citation_coverage: float = Field(0.90, ge=0, le=1)
    min_context_pass_rate: float = Field(0.80, ge=0, le=1)
    min_freshdocs_pass_rate: float | None = Field(None, ge=0, le=1)
    fail_on_medium_coverage: bool = False
    max_age_days: int | None = Field(None, ge=1)
    require_rights: list[Literal["eval_generation", "redistribution", "model_training"]] = Field(
        default_factory=list
    )
    citations: list[str] = Field(
        default_factory=list,
        description="Saved query results or basis files (relative to the project) to check with `impact`",
    )
    max_stale_citations: int = Field(0, ge=0)
    # Fail when more than this many claim groups disagree across sources. Unset skips the gate.
    max_disputed_claims: int | None = Field(None, ge=0)
    # An org policy file (docpull policy format) the locked run must satisfy. Unset skips the gate.
    policy: str | None = None

    model_config = {"extra": "forbid"}

    @field_validator("require_rights")
    @classmethod
    def _dedupe_rights(cls, value: list[str]) -> list[str]:
        seen: set[str] = set()
        deduped: list[str] = []
        for item in value:
            if item not in seen:
                deduped.append(item)
                seen.add(item)
        return deduped


def _default_output_formats() -> list[OutputFormat]:
    return ["markdown", "ndjson", "sqlite", "context-pack"]


class ProjectOutputsConfig(BaseModel):
    """Output formats expected from project runs."""

    formats: list[OutputFormat] = Field(default_factory=_default_output_formats)

    model_config = {"extra": "forbid"}

    @field_validator("formats")
    @classmethod
    def _dedupe_formats(cls, value: list[OutputFormat]) -> list[OutputFormat]:
        seen: set[OutputFormat] = set()
        deduped: list[OutputFormat] = []
        for item in value:
            if item not in seen:
                deduped.append(item)
                seen.add(item)
        return deduped


class ProjectQueryConfig(BaseModel):
    """Opt-in query settings; ``vectors`` builds a locked embedding sidecar at sync."""

    vectors: bool = False
    embedding_model: str | None = Field(None, min_length=1)
    # ``false`` turns off ``conflicts`` flags in ``docpull query`` for this project.
    conflicts: bool = True

    model_config = {"extra": "forbid"}


class ProjectRetentionConfig(BaseModel):
    """Defaults for ``docpull gc``: how many runs to keep and for how long. Held runs are never deleted."""

    keep_runs: int | None = Field(None, ge=1)
    max_age_days: float | None = Field(None, ge=0)

    model_config = {"extra": "forbid"}


class ProjectFreshnessConfig(BaseModel):
    """Project defaults for ``stale_after`` and ``max_content_age``; sources override them."""

    stale_after: str | None = None
    max_content_age: str | None = None

    model_config = {"extra": "forbid"}

    @field_validator("stale_after", "max_content_age")
    @classmethod
    def _validate_stale_after(cls, value: str | None) -> str | None:
        from .freshness import FreshnessError, validate_duration

        try:
            return validate_duration(value)
        except FreshnessError as err:
            raise ValueError(str(err)) from err


class ContextNeed(BaseModel):
    """One fact the agent must know: covered when a locked claim matches it.

    ``entity`` matches as a word substring of the claim's entity name;
    ``scope`` entries must all match the claim's scope.
    """

    id: str = Field(min_length=1, max_length=120)
    attribute: str = Field(min_length=1, max_length=120)
    entity: str | None = Field(None, max_length=200)
    scope: dict[str, str] = Field(default_factory=dict)
    description: str | None = Field(None, max_length=500)

    model_config = {"extra": "forbid"}


class ProjectConfig(BaseModel):
    """Persistent project configuration."""

    name: str
    sources: list[ProjectSource] = Field(default_factory=list)
    crawl: ProjectCrawlConfig = Field(default_factory=ProjectCrawlConfig)
    policy: ProjectPolicyConfig = Field(default_factory=ProjectPolicyConfig)
    budget: ProjectBudgetConfig = Field(default_factory=ProjectBudgetConfig)
    refresh: ProjectRefreshConfig = Field(default_factory=ProjectRefreshConfig)
    ci: ProjectCIConfig = Field(default_factory=ProjectCIConfig)
    outputs: ProjectOutputsConfig = Field(default_factory=ProjectOutputsConfig)
    # Omitted from docpull.yaml unless set, so existing configs round-trip unchanged.
    query: ProjectQueryConfig | None = None
    freshness: ProjectFreshnessConfig | None = None
    retention: ProjectRetentionConfig | None = None
    # Context contract: facts the agent must know. CI fails on uncovered or disputed needs.
    needs: list[ContextNeed] | None = None

    model_config = {"extra": "forbid"}

    def source_stale_after(self, source: ProjectSource) -> tuple[str | None, str | None]:
        """Resolved ``stale_after`` for a source and the rule that set it."""
        from .freshness import stale_after_for

        return stale_after_for(
            source.stale_after, source.type, self.freshness.stale_after if self.freshness else None
        )

    def source_max_content_age(self, source: ProjectSource) -> str | None:
        """Resolved ``max_content_age``: the source's, else the project default. No built-in default."""
        return source.max_content_age or (self.freshness.max_content_age if self.freshness else None)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        name = _slug(value)
        if not name:
            raise ValueError("project name must not be empty")
        return name

    @model_validator(mode="after")
    def _validate_sources_unique(self) -> ProjectConfig:
        names = [source.name for source in self.sources]
        if len(names) != len(set(names)):
            raise ValueError("source names must be unique")
        urls = [source.url for source in self.sources]
        if len(urls) != len(set(urls)):
            raise ValueError("source URLs must be unique")
        return self


@dataclass(frozen=True)
class ProjectPaths:
    """Resolved project filesystem paths."""

    root: Path
    config: Path
    state: Path
    runs: Path
    cache: Path
    manifests: Path
    exports: Path
    evals: Path
    releases: Path
    index: Path
    latest_run: Path
    remote_config: Path
    context_lock: Path


def run_init_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="docpull init", description="Create a DocPull project")
    parser.add_argument("name", nargs="?", help="Project name")
    parser.add_argument("--source", help="Initial source URL")
    parser.add_argument("--force", action="store_true", help="Overwrite an existing docpull.yaml")
    args = parser.parse_args(argv)
    console = Console()
    try:
        payload = init_project(name=args.name, source=args.source, force=args.force)
    except ProjectError as err:
        console.print("[red]Project error:[/red] " + escape(str(err)))
        return 1
    console.print(f"[green]Project initialized:[/green] {payload['name']} -> {payload['config']}")
    return 0


def run_add_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="docpull add", description="Add a source to a DocPull project")
    parser.add_argument(
        "sources",
        nargs="*",
        help="HTTPS URL, bundled alias, typed source spec, or registry pack name@version",
    )
    parser.add_argument(
        "--search",
        metavar="QUERY",
        help="Add a search source: lock the query's result set and fetch those pages",
    )
    parser.add_argument(
        "--search-backend",
        choices=["searxng", "marginalia", "index", "brave", "exa", "parallel", "tavily"],
        help="Backend for --search. Paid backends need a key and budget.maximum_paid_cost_usd",
    )
    parser.add_argument("--search-max-results", type=int, default=10)
    parser.add_argument("--include-domain", action="append", default=[], dest="include_domains")
    parser.add_argument("--exclude-domain", action="append", default=[], dest="exclude_domains")
    parser.add_argument("--name", help="Source name")
    parser.add_argument(
        "--type",
        choices=SOURCE_TYPES,
        default="auto",
        help="Source type; social takes hn:ID, bsky:HANDLE/post/RKEY, mastodon:HOST/@USER/ID, "
        "reddit:r/SUB/comments/ID or x:ID (Reddit and X need your own token)",
    )
    parser.add_argument("--discover", action="store_true", help="Discover and store source URLs now")
    parser.add_argument(
        "--auth",
        choices=["bearer-env", "basic-env", "cookie-env", "header-env"],
        help="Use a credential from an environment variable for this source",
    )
    parser.add_argument("--auth-env", help="Environment variable that provides the source credential")
    parser.add_argument(
        "--auth-policy",
        choices=["explicit-private", "public-token-only"],
        default="explicit-private",
    )
    parser.add_argument("--auth-header-name", help="Header name for --auth header-env")
    parser.add_argument(
        "--single",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Fetch exactly this URL (no sitemap or link crawl). Default: on for --type pdf and .pdf URLs",
    )
    parser.add_argument("--max-pages", type=int, help="Page cap for this source (overrides crawl.max_pages)")
    parser.add_argument(
        "--remote-documents",
        choices=["off", "pdf"],
        help="Allow downloading and locally parsing remote PDFs for this source (--type pdf implies pdf)",
    )
    parser.add_argument(
        "--remote-document-backend",
        choices=REMOTE_DOCUMENT_BACKENDS,
        help="Local PDF parser for this source; pdfplumber keeps tables as Markdown tables",
    )
    parser.add_argument(
        "--language",
        action="append",
        dest="languages",
        help="Keep only pages in this language (BCP 47, e.g. en). Repeat as needed",
    )
    parser.add_argument(
        "--render",
        choices=["off", "fallback"],
        help="fallback: render JS-only pages with the local agent-browser backend",
    )
    parser.add_argument(
        "--stale-after",
        help="Freshness policy, e.g. 30d, 12h, 2w: records observed longer ago count as aged",
    )
    parser.add_argument(
        "--max-content-age",
        help="Content age policy, e.g. 365d: pages whose own date is older count as aged",
    )
    args = parser.parse_args(argv)
    if args.search is not None:
        return _add_search_cli(args)
    if not args.sources:
        parser.error("give a source, or --search QUERY")
    fetch_options = {
        key: value
        for key, value in {
            "single": args.single,
            "max_pages": args.max_pages,
            "remote_documents": args.remote_documents,
            "remote_document_backend": args.remote_document_backend,
            "languages": args.languages,
            "render": args.render,
            "stale_after": args.stale_after,
            "max_content_age": args.max_content_age,
        }.items()
        if value is not None
    }
    if len(args.sources) == 1 and _infer_typed_source_type(args.sources[0]) is None:
        from .registry import REF, run_add_recipe_cli

        if REF.fullmatch(args.sources[0].strip()):
            if args.name or args.type != "auto" or args.discover or args.auth or fetch_options:
                Console().print(
                    "[red]Project error:[/red] registry packs take no --name, --type, --discover, or --auth"
                )
                return 1
            return run_add_recipe_cli(args.sources[0].strip())
    console = Console()
    try:
        auth = _auth_ref_from_cli(
            auth_type=args.auth,
            env=args.auth_env,
            policy=args.auth_policy,
            header_name=args.auth_header_name,
        )
        payload = add_sources(
            args.sources,
            name=args.name,
            source_type=args.type,
            discover=args.discover,
            auth=auth,
            **fetch_options,
        )
    except ProjectError as err:
        console.print("[red]Project error:[/red] " + escape(str(err)))
        return 1
    for source in payload["sources"]:
        detected = source.get("detected")
        note = f" [dim](detected {escape(str(detected['type']))})[/dim]" if detected else ""
        console.print(
            f"[green]Source added:[/green] {escape(source['name'])} -> {escape(source['url'])}{note}"
        )
    return 0


def _add_search_cli(args: argparse.Namespace) -> int:
    console = Console()
    if args.sources:
        console.print("[red]Project error:[/red] --search takes no positional sources")
        return 1
    if not args.search_backend:
        console.print("[red]Project error:[/red] --search needs --search-backend")
        return 1
    try:
        payload = add_source(
            "",
            name=args.name,
            search={
                "query": args.search,
                "backend": args.search_backend,
                "max_results": args.search_max_results,
                "include_domains": args.include_domains,
                "exclude_domains": args.exclude_domains,
            },
            max_pages=args.max_pages,
            stale_after=args.stale_after,
        )
    except ProjectError as err:
        console.print("[red]Project error:[/red] " + escape(str(err)))
        return 1
    source = payload["source"]
    console.print(
        f"[green]Search source added:[/green] {escape(source['name'])} "
        f"({len(source['discovered_urls'])} results pinned)"
    )
    return 0


def run_install_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="docpull install",
        description="Validate context dependencies and write a reproducibility lockfile",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--sync",
        action="store_true",
        help="Run `docpull sync` after validating dependencies",
    )
    mode.add_argument(
        "--frozen", action="store_true", help="Restore the exact locked context without fetching"
    )
    parser.add_argument("--artifact-dir", type=Path, help="Local archive directory for --frozen")
    parser.add_argument("--json", action="store_true", dest="json_output")
    args = parser.parse_args(argv)
    console = Console()
    try:
        payload = install_project(sync=args.sync, frozen=args.frozen, artifact_dir=args.artifact_dir)
    except ProjectError as err:
        console.print("[red]Project install error:[/red] " + escape(str(err)))
        return 1
    if args.json_output:
        console.print_json(data=payload)
    else:
        console.print(
            "[green]Context dependencies installed:[/green] "
            f"{payload['source_count']} sources -> {payload['lockfile']}"
        )
        for source in payload["sources"]:
            alias = source.get("alias")
            label = f"{source['name']} ({alias})" if alias else source["name"]
            console.print(f"- {escape(label)}: {escape(source['url'])}")
    return 0


def run_deps_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="docpull deps",
        description="Show context dependency and lockfile status",
    )
    parser.add_argument("--json", action="store_true", dest="json_output")
    args = parser.parse_args(argv)
    console = Console()
    try:
        payload = context_dependency_status()
    except ProjectError as err:
        console.print("[red]Project deps error:[/red] " + escape(str(err)))
        return 1
    if args.json_output:
        console.print_json(data=payload)
    else:
        console.print(f"Project: {escape(payload['project'])}")
        console.print(f"Lockfile: {escape(payload['lock_status'])}")
        console.print(f"Last run: {escape(str(payload.get('last_run_id') or 'none'))}")
        console.print(f"Sources: {payload['source_count']}")
        for source in payload["sources"]:
            alias = source.get("alias")
            label = f"{source['name']} ({alias})" if alias else source["name"]
            lock_marker = "locked" if source.get("locked") else "unlocked"
            console.print(f"- {escape(label)} [{lock_marker}] {escape(source['url'])}")
        exports = payload.get("exports") or []
        if exports:
            console.print("Exports:")
            for item in exports:
                console.print(f"- {escape(str(item.get('target')))} -> {escape(str(item.get('output_dir')))}")
    return 0


def run_sources_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="docpull sources",
        description="List bundled context source aliases",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    list_parser = subparsers.add_parser("list", help="List bundled aliases")
    list_parser.add_argument("--json", action="store_true", dest="json_output")
    args = parser.parse_args(argv)
    console = Console()
    if args.command != "list":  # pragma: no cover - guarded by argparse
        parser.error(f"Unknown sources command: {args.command}")
    payload = list_context_sources()
    if args.json_output:
        console.print_json(data=payload)
    else:
        for item in payload["sources"]:
            console.print(
                f"[bold]{escape(item['name'])}[/bold]  {escape(item['title'])}  "
                f"{escape(item['url'])}\n  {escape(item['description'])}"
            )
    return 0


def run_sync_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="docpull sync", description="Sync configured project sources")
    parser.add_argument("--source", help="Only sync one source name")
    parser.add_argument("--run-id", help="Explicit run ID")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--json", action="store_true", dest="json_output")
    parser.add_argument(
        "--update-discovery",
        action="store_true",
        help="Record that source discovery should be refreshed before future syncs",
    )
    parser.add_argument(
        "--vectors",
        action="store_true",
        help="Also build a locked embedding sidecar for hybrid query this run (docpull[vectors])",
    )
    from .run_outputs import add_output_arguments, emit_run_outputs

    add_output_arguments(parser)
    args = parser.parse_args(argv)
    console = Console()
    try:
        payload = sync_project(
            source_name=args.source,
            run_id=args.run_id,
            dry_run=args.dry_run,
            update_discovery=args.update_discovery,
            vectors=args.vectors,
        )
    except ProjectError as err:
        console.print("[red]Project error:[/red] " + escape(str(err)))
        return 1
    emit_run_outputs(
        "sync",
        {**payload, "sources": _read_run_source_health(payload)},
        metrics_out=args.metrics_out,
        events_out=args.events_out,
        labels={"project": payload.get("project")},
    )
    if args.json_output:
        console.print_json(data=payload)
    else:
        summary = payload["summary"]
        run_status = str(payload.get("status") or "")
        color = (
            "green"
            if run_status in {"success", "dry_run"}
            else ("yellow" if run_status == "partial" else "red")
        )
        console.print(
            f"[{color}]Project sync ({escape(run_status)}):[/{color}] "
            f"{payload['run_id']} docs={summary['document_count']} "
            f"chunks={summary['chunk_count']} failed={summary['failed_count']}"
        )
        vectors_status = payload.get("vectors")
        if isinstance(vectors_status, dict) and vectors_status.get("warning"):
            console.print("[yellow]Warning:[/yellow] " + escape(str(vectors_status["warning"])))
    if payload.get("status") == "dry_run":
        return 0
    # Exit status follows the reported status: only "success" exits 0. Failed or
    # partial syncs (any source error) report a non-success status and exit 1.
    return 0 if payload.get("status") == "success" else 1


def _read_run_source_health(payload: dict[str, Any]) -> list[dict[str, Any]]:
    run_id = payload.get("run_id")
    if not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", run_id):
        return []
    try:
        run_dir = project_paths(find_project_root(Path.cwd())).runs / run_id
    except ProjectError:
        return []  # not inside a project: there is no source health to show
    health = _read_json(run_dir / "source-health.json", default={})
    sources = health.get("sources") if isinstance(health, dict) else None
    return [item for item in sources or [] if isinstance(item, dict)]


def run_diff_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="docpull diff", description="Diff project runs")
    parser.add_argument("--from", dest="from_run_id", help="Older run ID")
    parser.add_argument("--to", dest="to_run_id", help="Newer run ID")
    parser.add_argument(
        "--semantic",
        choices=["auto", "off", "on", "local"],
        default="auto",
        help="local: offline heuristic summary; on: BYOK model summary; auto: model if configured",
    )
    parser.add_argument(
        "--claims",
        action="store_true",
        help="Classify the change by claims: patch (no fact changed), minor (new facts), breaking",
    )
    parser.add_argument("--json", action="store_true", dest="json_output")
    args = parser.parse_args(argv)
    console = Console()
    try:
        payload = diff_project(
            from_run_id=args.from_run_id,
            to_run_id=args.to_run_id,
            semantic=args.semantic,
            claims=args.claims,
        )
    except ProjectError as err:
        console.print("[red]Project error:[/red] " + escape(str(err)))
        return 1
    if args.json_output:
        console.print_json(data=payload)
    else:
        _print_project_diff(console, payload)
    return 0


def run_status_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="docpull status", description="Show project status")
    parser.add_argument("--json", action="store_true", dest="json_output")
    args = parser.parse_args(argv)
    console = Console()
    try:
        payload = project_status()
    except ProjectError as err:
        console.print("[red]Project error:[/red] " + escape(str(err)))
        return 1
    if args.json_output:
        console.print_json(data=payload)
    else:
        console.print(f"Project: {payload['project']}")
        console.print(f"Last run: {payload.get('last_run_id') or 'none'}")
        console.print(f"Sources: {payload['source_count']}")
        console.print(f"Discovered URLs: {payload['discovered_url_count']}")
        console.print(f"Documents: {payload['document_count']}")
        console.print(f"Changed since previous run: {payload['changed_since_previous_run']}")
        console.print(f"Failed URLs: {payload['failed_url_count']}")
        console.print(f"Paid/cloud routes used: {payload['paid_cloud_routes_used']}")
        console.print(f"Robots blocked: {payload['robots_blocked']}")
        console.print(f"Total size: {_format_bytes(payload['total_size_bytes'])}")
    return 0


def run_project_export_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="docpull export context-pack",
        description="Export a project run as an agent context pack",
    )
    parser.add_argument("--target", required=True, choices=CONTEXT_TARGETS)
    parser.add_argument("--run", dest="run_id", help="Run ID to export")
    parser.add_argument("--output", "-o", type=Path, help="Output directory")
    args = parser.parse_args(argv)
    console = Console()
    try:
        payload = export_context_pack(target=args.target, run_id=args.run_id, output_dir=args.output)
    except (ProjectError, PackToolError) as err:
        console.print("[red]Project export error:[/red] " + escape(str(err)))
        return 1
    console.print(f"[green]Context pack exported:[/green] {payload['target']} -> {payload['output_dir']}")
    return 0


def run_history_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="docpull history", description="Show project run history")
    parser.add_argument("--json", action="store_true", dest="json_output")
    parser.add_argument("--limit", type=int, default=20)
    args = parser.parse_args(argv)
    console = Console()
    try:
        payload = project_history(limit=args.limit)
    except ProjectError as err:
        console.print("[red]Project error:[/red] " + escape(str(err)))
        return 1
    if args.json_output:
        console.print_json(data=payload)
    else:
        console.print(f"Project: {payload['project']}")
        for item in payload["runs"]:
            console.print(
                f"- {item['run_id']} {item['status']} docs={item['document_count']} "
                f"changed={item['changed_count']} finished={item['finished_at']}"
            )
    return 0


def run_review_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="docpull review", description="Review a project run")
    parser.add_argument("--run", dest="run_id", help="Run ID to review")
    parser.add_argument("--json", action="store_true", dest="json_output")
    args = parser.parse_args(argv)
    console = Console()
    try:
        payload = review_project_run(run_id=args.run_id)
    except ProjectError as err:
        console.print("[red]Project error:[/red] " + escape(str(err)))
        return 1
    if args.json_output:
        console.print_json(data=payload)
    else:
        summary = payload["summary"]
        console.print(
            f"[green]Project review:[/green] {payload['run_id']} "
            f"docs={summary['document_count']} changed={summary['changed_count']} "
            f"failed={summary['failed_count']}"
        )
        console.print(f"Review: {payload['paths']['json']}")
    return 0


def run_release_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="docpull release", description="Create project release artifacts")
    subparsers = parser.add_subparsers(dest="command", required=True)
    context = subparsers.add_parser("context-pack", help="Release a context pack")
    context.add_argument("--target", required=True, choices=CONTEXT_TARGETS)
    context.add_argument("--run", dest="run_id", help="Run ID to release")
    context.add_argument("--tag", help="Release tag")
    args = parser.parse_args(argv)
    console = Console()
    try:
        if args.command == "context-pack":
            payload = release_context_pack(target=args.target, run_id=args.run_id, tag=args.tag)
        else:
            parser.error(f"Unknown release command: {args.command}")
    except (ProjectError, PackToolError) as err:
        console.print("[red]Project release error:[/red] " + escape(str(err)))
        return 1
    console.print(f"[green]Release created:[/green] {payload['tag']} -> {payload['release_dir']}")
    return 0


def run_watch_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="docpull watch", description="Sync, diff, and export one URL")
    parser.add_argument("url", help="HTTPS source URL")
    parser.add_argument("--export", required=True, choices=CONTEXT_TARGETS, dest="export_target")
    parser.add_argument("--alert", choices=["changes"], default="changes")
    parser.add_argument("--interval", type=float, help="Repeat locally every N seconds")
    parser.add_argument(
        "--max-pages",
        type=int,
        help="Bound pages fetched per watch sync. Defaults to 1 for ad hoc watch projects.",
    )
    parser.add_argument(
        "--max-depth",
        type=int,
        help="Bound crawl depth per watch sync. Defaults to 1 for ad hoc watch projects.",
    )
    args = parser.parse_args(argv)
    console = Console()
    try:
        payload = watch_project(
            args.url,
            export_target=args.export_target,
            alert=args.alert,
            interval_seconds=args.interval,
            max_pages=args.max_pages,
            max_depth=args.max_depth,
        )
    except (ProjectError, PackToolError) as err:
        console.print("[red]Project watch error:[/red] " + escape(str(err)))
        return 1
    if payload["export"] is None:
        console.print(f"[red]Watch run:[/red] {payload['run_id']} sync failed; nothing exported")
        return 1
    console.print(
        f"[green]Watch run:[/green] {payload['run_id']} "
        f"changed={payload['changed']} export={payload['export']['output_dir']}"
    )
    return 0


def init_project(
    *,
    name: str | None = None,
    source: str | None = None,
    force: bool = False,
    root: Path | None = None,
) -> dict[str, Any]:
    project_root = (root or Path.cwd()).resolve()
    paths = project_paths(project_root)
    if paths.config.exists() and not force:
        raise ProjectError(f"{paths.config} already exists; pass --force to overwrite it")

    sources: list[ProjectSource] = []
    if source:
        try:
            sources.append(ProjectSource(name=_source_name_from_url(source), url=source, type="auto"))
        except ValidationError as err:
            raise ProjectError(f"Invalid initial source: {err}") from err
    try:
        config = ProjectConfig(name=name or project_root.name or "docpull-project", sources=sources)
    except ValidationError as err:
        raise ProjectError(f"Invalid project config: {err}") from err

    ensure_project_dirs(project_root)
    save_project_config(project_root, config)
    ensure_project_index(project_root, config)
    return {
        "schema_version": PROJECT_SCHEMA_VERSION,
        "name": config.name,
        "config": str(paths.config),
        "project_dir": str(paths.state),
    }


def add_source(
    url: str,
    *,
    name: str | None = None,
    source_type: str = "auto",
    discover: bool = False,
    auth: ProjectSourceAuth | dict[str, Any] | None = None,
    root: Path | None = None,
    single: bool | None = None,
    max_pages: int | None = None,
    remote_documents: str | None = None,
    remote_document_backend: str | None = None,
    languages: list[str] | None = None,
    render: str | None = None,
    stale_after: str | None = None,
    max_content_age: str | None = None,
    search: dict[str, Any] | None = None,
) -> dict[str, Any]:
    project_root = find_project_root(root or Path.cwd())
    config = load_project_config(project_root)
    if search:
        from .search_sources import search_page_url

        discover = True
        url = url or search_page_url(search)
        name = name or _unique_source_name(config.sources, "search-" + _slug(str(search["query"]))[:40])
    source = _new_source(
        project_root,
        config,
        name=name or _unique_source_name(config.sources, _source_name_from_url(url)),
        url=url,
        source_type=source_type,
        discover=discover,
        auth=auth,
        single=single,
        max_pages=max_pages,
        remote_documents=remote_documents,
        remote_document_backend=remote_document_backend,
        languages=languages or [],
        render=render,
        stale_after=stale_after,
        max_content_age=max_content_age,
        search=search,
    )
    return {
        "schema_version": PROJECT_SCHEMA_VERSION,
        "project": _save_new_sources(project_root, [source]).name,
        "source": source.model_dump(mode="json"),
    }


def _new_source(
    project_root: Path,
    config: ProjectConfig,
    *,
    source_type: str,
    discover: bool,
    auth: ProjectSourceAuth | dict[str, Any] | None,
    **fields: Any,
) -> ProjectSource:
    """Validate a source against ``config`` and discover its pages, without saving it."""
    try:
        source = ProjectSource.model_validate(
            {
                **fields,
                "type": _source_type(source_type),
                "discover": discover,
                "auth": ProjectSourceAuth.model_validate(auth) if auth else None,
            }
        )
    except ValidationError as err:
        raise ProjectError(f"Invalid source: {err}") from err
    if discover and source.type in TYPED_PROJECT_SOURCE_TYPES:
        raise ProjectError("Typed project sources do not support discovery; sync reads the source directly.")
    updated = _with_new_source(config, source)
    if discover:
        updated = _refresh_project_discovery(project_root, updated, source_names=[source.name])
        source = next(item for item in updated.sources if item.name == source.name)
    return source


def _save_new_sources(project_root: Path, sources: list[ProjectSource]) -> ProjectConfig:
    with _config_edit_lock(project_root):
        # Discovery can take minutes; add to what docpull.yaml holds now, not before it.
        config = load_project_config(project_root)
        for source in sources:
            config = _with_new_source(config, source)
        save_project_config(project_root, config)
        ensure_project_index(project_root, config)
    return config


def _config_edit_lock(project_root: Path) -> contextlib.AbstractContextManager[None]:
    """Hold from reading docpull.yaml to saving it. Sync holds the same lock; it does not nest."""
    return file_lock(ensure_project_dirs(project_root).state / _SYNC_LOCK_FILENAME)


def _with_new_source(config: ProjectConfig, source: ProjectSource) -> ProjectConfig:
    if any(existing.name == source.name for existing in config.sources):
        raise ProjectError(f"Source name already exists: {source.name}")
    if any(existing.url == source.url for existing in config.sources):
        raise ProjectError(f"Source URL already exists: {source.url}")
    return config.model_copy(update={"sources": [*config.sources, source]})


def add_sources(
    values: list[str],
    *,
    name: str | None = None,
    source_type: str = "auto",
    discover: bool = False,
    auth: ProjectSourceAuth | dict[str, Any] | None = None,
    root: Path | None = None,
    single: bool | None = None,
    max_pages: int | None = None,
    remote_documents: str | None = None,
    remote_document_backend: str | None = None,
    languages: list[str] | None = None,
    render: str | None = None,
    stale_after: str | None = None,
    max_content_age: str | None = None,
) -> dict[str, Any]:
    """Add one or more URL or alias sources to a project: all of them, or none if one is refused."""

    if not values:
        raise ProjectError("At least one source or alias is required")
    if len(values) > 1 and name:
        raise ProjectError("--name can only be used when adding one source")
    if len(values) > 1 and auth:
        raise ProjectError("--auth can only be used when adding one source")
    project_root = find_project_root(root or Path.cwd())
    config = load_project_config(project_root)
    sources: list[ProjectSource] = []
    added: list[dict[str, Any]] = []
    for spec in [_resolve_source_input(value, source_type=source_type) for value in values]:
        if discover and spec["type"] in TYPED_PROJECT_SOURCE_TYPES:
            raise ProjectError(
                "Typed project sources do not support --discover; sync reads the source directly."
            )
        if spec["alias"] and auth:
            raise ProjectError("Bundled aliases cannot define auth; add the resolved URL explicitly")
        source = _new_source(
            project_root,
            config,
            name=name or str(spec["name"]),
            url=str(spec["url"]),
            source_type=source_type if source_type != "auto" or not spec["type"] else str(spec["type"]),
            discover=(discover if not spec["alias"] else False),
            auth=auth,
            single=single,
            max_pages=max_pages,
            remote_documents=remote_documents,
            remote_document_backend=remote_document_backend,
            languages=languages or [],
            render=render,
            stale_after=stale_after,
            max_content_age=max_content_age,
        )
        if spec["alias"] and (discover or bool(spec["discover"])):
            source = source.model_copy(update={"discover": True})
        config = _with_new_source(config, source)
        sources.append(source)
        source_payload = source.model_dump(mode="json")
        if spec["alias"]:
            source_payload["alias"] = spec["alias"]
            source_payload["alias_title"] = spec["title"]
        if spec.get("detected"):
            source_payload["detected"] = spec["detected"]
        added.append(source_payload)
    return {
        "schema_version": PROJECT_SCHEMA_VERSION,
        "project": _save_new_sources(project_root, sources).name,
        "sources": added,
    }


def list_context_sources() -> dict[str, Any]:
    """Return bundled context source aliases."""

    return {
        "schema_version": PROJECT_SCHEMA_VERSION,
        "sources": [alias.to_dict() for alias in list_context_aliases()],
    }


def install_project(
    *,
    sync: bool = False,
    frozen: bool = False,
    artifact_dir: Path | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Validate dependencies or restore pinned evidence from a local archive."""

    if sync and frozen:
        raise ProjectError("--sync and --frozen are mutually exclusive")
    if artifact_dir is not None and not frozen:
        raise ProjectError("--artifact-dir requires --frozen")
    project_root = find_project_root(root or Path.cwd())
    config = load_project_config(project_root)
    paths = project_paths(project_root)
    existing_lock = _read_context_lock(paths.context_lock)
    if frozen:
        return _install_frozen_project(project_root, config, existing_lock, artifact_dir)
    if existing_lock:
        _validate_context_lock(config, existing_lock)
    ensure_project_index(project_root, config)
    payload = existing_lock
    if not payload:
        with file_lock(paths.state / _SYNC_LOCK_FILENAME):
            # A sync may have written the lock since the first read.
            payload = _read_context_lock(paths.context_lock) or _write_context_lock(
                project_root=project_root,
                config=config,
                run_id=None if sync else _newest_complete_run_id(project_root, config),
            )
    sync_payload: dict[str, Any] | None = None
    if sync:
        sync_payload = sync_project(root=project_root)
        payload = _read_context_lock(paths.context_lock) or payload
    result = {
        "schema_version": PROJECT_SCHEMA_VERSION,
        "project": config.name,
        "source_count": len(config.sources),
        "sources": [_context_dependency_payload(source) for source in config.sources],
        "lockfile": str(paths.context_lock),
        "validated_existing_lock": bool(existing_lock),
    }
    if sync_payload:
        result["sync"] = sync_payload
    if payload.get("run_id"):
        result["run_id"] = payload["run_id"]
    return result


def _install_frozen_project(
    project_root: Path,
    config: ProjectConfig,
    lock: dict[str, Any] | None,
    artifact_dir: Path | None,
) -> dict[str, Any]:
    paths = project_paths(project_root)
    if not lock:
        raise ProjectError("Frozen installation requires an existing context lockfile")
    _validate_context_lock(config, lock)
    if lock.get("lock_hash") != _context_lock_hash(lock):
        raise ProjectError("Context lockfile hash mismatch")
    if lock.get("project") != config.name:
        raise ProjectError("Context lockfile belongs to a different project")
    if not isinstance(lock.get("run_id"), str):
        raise ProjectError("Frozen installation requires a locked run; run `docpull sync` first")
    run_id, run_dir = _run_dir_for_id(paths, lock["run_id"])
    try:
        with tempfile.TemporaryDirectory(prefix="docpull-frozen-") as temporary:
            staged = Path(temporary) / "run"
            staged.mkdir()
            stage_run_artifact(lock.get("artifact"), artifact_dir or paths.state / "artifacts", staged)
            run = _run_payload(staged)
            if not run or run.get("run_id") != run_id or run.get("project") != config.name:
                raise ProjectError("Frozen artifact does not match the locked run")
            records = _read_jsonl(staged / "documents.jsonl")
            if sorted(str(row["content_hash"]) for row in records if row.get("content_hash")) != lock.get(
                "content_hashes"
            ) or _content_hash_summary(records) != lock.get("content_hash_summary"):
                raise ProjectError("Frozen artifact content does not match the lockfile")
            chunks = _read_jsonl(staged / "chunks.jsonl")
            errors = _read_jsonl(staged / "errors.jsonl")
            health = _read_json(staged / "source-health.json")
            manifest = _read_json(staged / "manifest.json")
            if not isinstance(health, dict) or not isinstance(health.get("sources"), list):
                raise ProjectError("Frozen artifact is missing source health")
            if not isinstance(manifest, dict):
                raise ProjectError("Frozen artifact is missing its manifest")
            # The archive precedes its own lock digest. Complete operational metadata
            # without changing any captured document, chunk, or citation bytes.
            if "context_lock_hash" not in run:
                run["context_lock_hash"] = lock["lock_hash"]
                _write_json(staged / "run.json", run)
            if run_dir.exists():
                # Exporting changes the lock but does not change the captured evidence.
                actual_run = dict(_run_payload(run_dir) or {})
                expected_run = dict(run)
                actual_run.pop("context_lock_hash", None)
                expected_run.pop("context_lock_hash", None)
                # diff, review and ci add their reports to the run folder, so it may hold more files.
                missing_or_changed = run_fingerprints(staged).items() - run_fingerprints(run_dir).items()
                if actual_run != expected_run or missing_or_changed:
                    raise ProjectError(f"Existing run differs from frozen artifact: {run_id}")
            else:
                # Validation finishes before any project state is created or changed.
                ensure_project_dirs(project_root)
                with tempfile.TemporaryDirectory(prefix=".install-", dir=paths.state) as pending:
                    pending_run = Path(pending) / "run"
                    shutil.copytree(staged, pending_run)
                    pending_run.rename(run_dir)
            _index_run(project_root, config, run, records, chunks, errors, health["sources"])
            _write_json(paths.manifests / f"{run_id}.json", manifest)
            atomic_write_text(paths.latest_run, run_id + "\n")
    except (FrozenArtifactError, OSError) as err:
        raise ProjectError(str(err)) from err
    return {
        "schema_version": PROJECT_SCHEMA_VERSION,
        "project": config.name,
        "source_count": len(config.sources),
        "sources": lock["sources"],
        "lockfile": str(paths.context_lock),
        "validated_existing_lock": True,
        "frozen": True,
        "run_id": run_id,
        "artifact": lock["artifact"],
    }


def context_dependency_status(*, root: Path | None = None) -> dict[str, Any]:
    """Return project dependency, lockfile, and latest run status."""

    project_root = find_project_root(root or Path.cwd())
    config = load_project_config(project_root)
    paths = project_paths(project_root)
    lock = _read_context_lock(paths.context_lock)
    latest = _latest_run_id(project_root)
    latest_run = _run_payload(_run_dir_for_id(paths, latest)[1]) if latest else None
    locked_by_url: dict[str, dict[str, Any]] = {}
    if isinstance(lock, dict):
        for item in lock.get("sources", []):
            if isinstance(item, dict) and item.get("url"):
                locked_by_url[str(item["url"])] = item
    sources = []
    for source in config.sources:
        payload = _context_dependency_payload(source)
        locked = locked_by_url.get(source.url)
        payload["locked"] = bool(locked)
        if locked and locked.get("discovered_urls") != source.discovered_urls:
            payload["lock_drift"] = "discovered_urls"
        sources.append(payload)
    return {
        "schema_version": PROJECT_SCHEMA_VERSION,
        "project": config.name,
        "project_root": str(project_root),
        "source_count": len(config.sources),
        "sources": sources,
        "lockfile": str(paths.context_lock),
        "lock_status": _context_lock_status(project_root, config, lock),
        "lock_hash": lock.get("lock_hash") if isinstance(lock, dict) else None,
        "last_run_id": latest,
        "last_run_status": latest_run.get("status") if latest_run else None,
        "content_hash_summary": lock.get("content_hash_summary") if isinstance(lock, dict) else None,
        "exports": lock.get("exports", []) if isinstance(lock, dict) else [],
    }


def sync_project(
    *,
    source_name: str | None = None,
    run_id: str | None = None,
    dry_run: bool = False,
    update_discovery: bool = False,
    root: Path | None = None,
    source_names: list[str] | None = None,
    carry_forward: bool = False,
    vectors: bool = False,
) -> dict[str, Any]:
    """Sync project sources.

    ``source_names`` limits fetching to those sources. With ``carry_forward``,
    every other configured source keeps its records from the locked run, so the
    new run is complete and may move the lock (``docpull update`` / ``remove``).
    ``vectors`` builds the locked embedding sidecar for this run even when
    ``query.vectors`` is off in docpull.yaml.
    """
    project_root = find_project_root(root or Path.cwd())
    paths = ensure_project_dirs(project_root)
    # One sync per project at a time: runs, the lockfile, latest-run and the index
    # are written as a set and must not interleave across processes.
    with file_lock(paths.state / _SYNC_LOCK_FILENAME), shared_spend():
        return _sync_project_locked(
            project_root=project_root,
            source_name=source_name,
            run_id=run_id,
            dry_run=dry_run,
            update_discovery=update_discovery,
            source_names=source_names,
            carry_forward=carry_forward,
            vectors=vectors,
        )


def update_project(
    source_names: list[str] | None = None,
    *,
    run_id: str | None = None,
    dry_run: bool = False,
    root: Path | None = None,
    discover: bool = False,
) -> dict[str, Any]:
    """Refetch ``source_names`` (all when empty) and pin a lock covering every source.

    Unlike ``sync --source``, sources that are not named keep their locked
    records, so the resulting run is complete and moves the lock. ``discover``
    re-runs discovery first, including the queries of search sources.
    """
    if not source_names:
        return sync_project(run_id=run_id, dry_run=dry_run, root=root, update_discovery=discover)
    return sync_project(
        source_names=source_names,
        carry_forward=True,
        run_id=run_id,
        dry_run=dry_run,
        root=root,
        update_discovery=discover,
    )


def remove_sources(
    names: list[str],
    *,
    purge_cache: bool = False,
    root: Path | None = None,
) -> dict[str, Any]:
    """Remove sources from ``docpull.yaml`` and re-pin the lock without them.

    When a lock exists, a new run carries the remaining sources' locked records
    forward without fetching, so ``install`` and ``query`` stay consistent.
    """
    if not names:
        raise ProjectError("At least one source name is required")
    project_root = find_project_root(root or Path.cwd())
    paths = project_paths(project_root)
    run_payload: dict[str, Any] | None = None
    with _config_edit_lock(project_root):
        config = load_project_config(project_root)
        removed = _selected_sources(config, names)
        removed_names = {source.name for source in removed}
        updated = config.model_copy(
            update={"sources": [source for source in config.sources if source.name not in removed_names]}
        )
        lock = _read_context_lock(paths.context_lock)
        if lock and lock.get("run_id"):
            # Saves docpull.yaml together with the new lock.
            run_payload = _sync_project_locked(
                project_root=project_root,
                source_name=None,
                run_id=None,
                dry_run=False,
                update_discovery=False,
                source_names=[],
                carry_forward=True,
                edited_config=updated,
            )
        else:
            save_project_config(project_root, updated)
            ensure_project_index(project_root, updated)
            if lock:
                _write_context_lock(project_root=project_root, config=updated, run_id=None)
    purged: list[str] = []
    if purge_cache:
        cache_root = paths.cache.resolve()
        for name in sorted(removed_names):
            target = (paths.cache / name).resolve()
            if target.parent == cache_root and target.is_dir():
                shutil.rmtree(target)
                purged.append(name)
    result: dict[str, Any] = {
        "schema_version": PROJECT_SCHEMA_VERSION,
        "project": updated.name,
        "removed": sorted(removed_names),
        "remaining_source_count": len(updated.sources),
        "cache_purged": purged,
    }
    if run_payload is not None:
        result["run_id"] = run_payload["run_id"]
        result["status"] = run_payload["status"]
    return result


_OUTDATED_DEFAULT_MAX_PROBES = 200


def outdated_by_age(
    source_names: list[str] | None = None,
    *,
    root: Path | None = None,
    now: Any = None,
) -> dict[str, Any]:
    """Report each source's freshness from the locked run. No network, never writes."""
    from .freshness import age_report

    project_root = find_project_root(root or Path.cwd())
    config = load_project_config(project_root)
    selected = _selected_sources(config, source_names or None)
    lock = _read_context_lock(project_paths(project_root).context_lock)
    locked_run_id = str(lock["run_id"]) if lock and lock.get("run_id") else None
    records = _read_run_records_for_lock(project_root, locked_run_id)
    sources = []
    for source in selected:
        stale_after, rule = config.source_stale_after(source)
        sources.append(
            {
                "name": source.name,
                "type": source.type,
                "stale_after": stale_after,
                "stale_after_rule": rule,
                "max_content_age": config.source_max_content_age(source),
            }
        )
    report = age_report(sources, records, now=now)
    summary: dict[str, int] = {}
    for item in report:
        summary[item["status"]] = summary.get(item["status"], 0) + 1
    return {
        "schema_version": PROJECT_SCHEMA_VERSION,
        "project": config.name,
        "locked_run_id": locked_run_id,
        "mode": "age",
        "summary": summary,
        "sources": report,
    }


def outdated_project(
    source_names: list[str] | None = None,
    *,
    full: bool = False,
    mode: str | None = None,
    max_probes: int = _OUTDATED_DEFAULT_MAX_PROBES,
    root: Path | None = None,
) -> dict[str, Any]:
    """Compare live sources with the locked run without touching docpull.yaml, runs, or the lock.

    ``mode="probe"`` (the default) fetches each crawl source's entry URL through
    the normal pipeline (robots, SSRF guards) and compares its content hash with
    the locked record. ``mode="sitemap"`` checks every locked page of a crawl
    source: sitemap ``<lastmod>`` dates first, then conditional requests with
    cached validators, then a pipeline refetch, at most ``max_probes`` network
    probes per source. ``mode="full"`` (or ``full=True``) refetches every source
    in a scratch directory and compares complete URL/hash sets. Package, repo
    and openapi sources get a cheap registry, Git ref, or spec hash check in
    probe and sitemap modes; other typed sources need ``full``.
    """
    resolved_mode = _outdated_mode(mode, full)
    if max_probes < 0:
        raise ProjectError("--max-probes must be zero or more")
    full = resolved_mode == "full"
    project_root = find_project_root(root or Path.cwd())
    config = load_project_config(project_root)
    paths = ensure_project_dirs(project_root)
    selected = _selected_sources(config, source_names or None)
    lock = _read_context_lock(paths.context_lock)
    locked_run_id = str(lock["run_id"]) if lock and lock.get("run_id") else None
    locked_records = _read_run_records_for_lock(project_root, locked_run_id)
    locked_by_source: dict[str, dict[str, str]] = {}
    locked_rows_by_source: dict[str, list[dict[str, Any]]] = {}
    for record in locked_records:
        locked_by_source.setdefault(_record_source_name(record), {})[str(record.get("url") or "")] = str(
            record.get("content_hash") or ""
        )
        locked_rows_by_source.setdefault(_record_source_name(record), []).append(record)
    entries: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="outdated-", dir=paths.state) as scratch, shared_spend():
        for source in selected:
            locked = locked_by_source.get(source.name, {})
            locked_rows = locked_rows_by_source.get(source.name, [])
            entry: dict[str, Any] = {
                "source_name": source.name,
                "url": source.url,
                "mode": resolved_mode,
                "locked_document_count": len(locked),
            }
            if source.search is not None:
                from .search_sources import search_drift

                try:
                    entries.append({**entry, **search_drift(config, source)})
                except ProjectError as err:
                    entries.append({**entry, "status": "error", "error": str(err)})
                continue
            if source.type in TYPED_PROJECT_SOURCE_TYPES and not full:
                from .outdated_probe import probe_typed_source

                entries.append({**entry, **probe_typed_source(source.type, source.url, locked_rows)})
                continue
            if resolved_mode == "sitemap" and source.type in CRAWL_SOURCE_TYPES and locked:
                entries.append(
                    {
                        **entry,
                        **_outdated_sitemap_source(
                            project_root=project_root,
                            config=config,
                            source=source,
                            locked_rows=locked_rows,
                            output_dir=Path(scratch) / source.name,
                            max_probes=max_probes,
                        ),
                    }
                )
                continue
            probe = source
            if not full and source.type in CRAWL_SOURCE_TYPES:
                probe = source.model_copy(update={"single": True, "discover": False, "discovered_urls": []})
            try:
                result = asyncio.run(
                    _sync_source(
                        project_root=project_root,
                        config=config,
                        source=probe,
                        output_dir=Path(scratch) / source.name,
                    )
                )
            except Exception as err:  # noqa: BLE001 - per-source isolation: one source's fetch failure is reported, others still run
                entries.append({**entry, "status": "error", "error": str(err)})
                continue
            live = {str(r.get("url") or ""): str(r.get("content_hash") or "") for r in result["records"]}
            if result["errors"] and not live:
                entries.append({**entry, "status": "error", "error": result["errors"][-1].get("error")})
                continue
            if source.type in TYPED_PROJECT_SOURCE_TYPES:
                from .outdated_probe import typed_record_state, typed_state_fields

                entry.update(
                    typed_state_fields(
                        source.type,
                        typed_record_state(source.type, locked_rows),
                        typed_record_state(source.type, result["records"]),
                    )
                )
            if not locked:
                entries.append({**entry, "status": "new", "live_document_count": len(live)})
                continue
            compared = live if full else {url: digest for url, digest in live.items() if url in locked}
            changed = sorted(
                url for url, digest in compared.items() if url in locked and locked[url] != digest
            )
            added = sorted(set(live) - set(locked)) if full else []
            removed = sorted(set(locked) - set(live)) if full else []
            status = "outdated" if changed or added or removed else "current"
            if not full and not compared:
                status = "unknown"
            entries.append(
                {
                    **entry,
                    "status": status,
                    "checked_urls": sorted(compared),
                    "changed_urls": changed,
                    "added_urls": added,
                    "removed_urls": removed,
                }
            )
    counts: dict[str, int] = {}
    for item in entries:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    return {
        "schema_version": PROJECT_SCHEMA_VERSION,
        "project": config.name,
        "locked_run_id": locked_run_id,
        "mode": resolved_mode,
        "summary": counts,
        "sources": entries,
    }


_OUTDATED_MODES = ("probe", "sitemap", "full")


def _outdated_mode(mode: str | None, full: bool) -> str:
    if mode is None:
        return "full" if full else "probe"
    if mode not in _OUTDATED_MODES:
        raise ProjectError(f"Unknown outdated mode: {mode!r} (use probe, sitemap, or full)")
    if full and mode != "full":
        raise ProjectError("full=True conflicts with mode=" + repr(mode))
    return mode


def _outdated_sitemap_source(
    *,
    project_root: Path,
    config: ProjectConfig,
    source: ProjectSource,
    locked_rows: list[dict[str, Any]],
    output_dir: Path,
    max_probes: int,
) -> dict[str, Any]:
    """``outdated --sitemap`` for one crawl source with a locked run."""
    from .outdated_probe import (
        LockedPage,
        finish_sitemap_check,
        read_cache_validators,
        record_fetched_at,
        sitemap_check,
    )

    locked: dict[str, LockedPage] = {}
    for record in locked_rows:
        url = str(record.get("url") or "")
        if url:
            locked[url] = LockedPage(
                url=url,
                content_hash=str(record.get("content_hash") or ""),
                fetched_at=record_fetched_at(record),
            )
    validators = read_cache_validators(project_paths(project_root).cache / source.name)
    output_dir.mkdir(parents=True, exist_ok=True)
    fetch_config = _fetch_config(project_root, config, source, output_dir)

    async def run() -> Any:
        async with _fetcher_class()(fetch_config) as fetcher:
            return await sitemap_check(
                fetcher,
                start_url=source.url,
                locked=locked,
                validators=validators,
                max_checks=source.effective_max_pages(config.crawl),
                max_probes=max_probes,
            )

    try:
        check = asyncio.run(run())
    except Exception as err:  # noqa: BLE001 - per-source isolation: the check failure is reported as this source's status
        return {"status": "error", "error": str(err)}
    records_path = output_dir / "documents.ndjson"
    live_hashes: dict[str, str] = {}
    for record in _read_jsonl(records_path) if records_path.exists() else []:
        normalized = _normalize_project_record(record, source)
        live_hashes[str(normalized.get("url") or "")] = str(normalized.get("content_hash") or "")
    return finish_sitemap_check(check, locked, live_hashes)


def _print_outdated(console: Console, payload: dict[str, Any]) -> None:
    for item in payload["sources"]:
        status = item["status"]
        color = {"current": "green", "outdated": "yellow", "new": "yellow"}.get(status, "red")
        if status in {"unchecked", "unknown"}:
            color = "dim"
        detail = ""
        if item.get("changed_urls") or item.get("added_urls") or item.get("removed_urls"):
            detail = (
                f" ~{len(item.get('changed_urls', []))} +{len(item.get('added_urls', []))}"
                f" -{len(item.get('removed_urls', []))}"
            )
        elif item.get("error") or item.get("reason"):
            detail = " " + escape(str(item.get("error") or item.get("reason")))
        for key in ("version", "ref", "commit", "spec_hash"):
            locked_value, live_value = item.get(f"locked_{key}"), item.get(f"live_{key}")
            if locked_value != live_value and (locked_value or live_value):
                width = 12 if key in {"commit", "spec_hash"} else None
                old_text, new_text = (str(v)[:width] if v else str(v) for v in (locked_value, live_value))
                detail += f" {key} {escape(old_text)} -> {escape(new_text)}"
        if item.get("possibly_removed_urls"):
            detail += f" ?{len(item['possibly_removed_urls'])} possibly removed"
        if item.get("unchecked_urls"):
            detail += f" ({item['unchecked_urls']} unchecked)"
        console.print(f"[{color}]{status:9}[/{color}] {escape(item['source_name'])}{detail}")


def run_remove_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="docpull remove", description="Remove sources and re-pin the lockfile without them"
    )
    parser.add_argument("names", nargs="+", help="Source names from docpull.yaml")
    parser.add_argument("--purge-cache", action="store_true", help="Also delete the sources' fetch cache")
    parser.add_argument("--json", action="store_true", dest="json_output")
    args = parser.parse_args(argv)
    console = Console()
    try:
        payload = remove_sources(args.names, purge_cache=args.purge_cache)
    except ProjectError as err:
        console.print("[red]Project error:[/red] " + escape(str(err)))
        return 1
    if args.json_output:
        console.print_json(data=payload)
    else:
        run_note = f" run={payload['run_id']}" if payload.get("run_id") else ""
        console.print(
            f"[green]Removed:[/green] {escape(', '.join(payload['removed']))} "
            f"remaining={payload['remaining_source_count']}{run_note}"
        )
    return 0


def run_update_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="docpull update",
        description="Refetch named sources (or all) and pin a complete lockfile",
    )
    parser.add_argument("names", nargs="*", help="Source names to refetch; omit to update all")
    parser.add_argument("--run-id", help="Explicit run ID")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--discover",
        action="store_true",
        help="Rediscover URLs first; reruns search-source queries and re-pins their results",
    )
    parser.add_argument("--json", action="store_true", dest="json_output")
    args = parser.parse_args(argv)
    console = Console()
    try:
        payload = update_project(args.names, run_id=args.run_id, dry_run=args.dry_run, discover=args.discover)
    except ProjectError as err:
        console.print("[red]Project error:[/red] " + escape(str(err)))
        return 1
    if args.json_output:
        console.print_json(data=payload)
    else:
        summary = payload["summary"]
        console.print(
            f"Project update ({escape(str(payload.get('status')))}): {payload['run_id']} "
            f"docs={summary['document_count']} failed={summary['failed_count']}"
        )
    if payload.get("status") == "dry_run":
        return 0
    return 0 if payload.get("status") == "success" else 1


def run_outdated_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="docpull outdated",
        description="Check which sources changed upstream since the locked run",
    )
    parser.add_argument("names", nargs="*", help="Source names to check; omit to check all")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--full", action="store_true", help="Refetch every page instead of the entry URL")
    modes.add_argument(
        "--sitemap",
        action="store_true",
        help="Check every locked page via sitemap lastmod, then conditional requests",
    )
    parser.add_argument(
        "--max-probes",
        type=int,
        default=_OUTDATED_DEFAULT_MAX_PROBES,
        help="With --sitemap: network checks per source before the rest count as unchecked",
    )
    modes.add_argument(
        "--by-age",
        action="store_true",
        help="Offline: report sources past their stale_after or max_content_age",
    )
    parser.add_argument("--json", action="store_true", dest="json_output")
    args = parser.parse_args(argv)
    console = Console()
    if args.by_age:
        try:
            payload = outdated_by_age(args.names or None)
        except ProjectError as err:
            console.print("[red]Project error:[/red] " + escape(str(err)))
            return 1
        if args.json_output:
            console.print_json(data=payload)
        else:
            for item in payload["sources"]:
                color = {"fresh": "green", "aged": "yellow"}.get(item["status"], "dim")
                age = f" {item['age_days']}d old" if item.get("age_days") is not None else ""
                policy = f" (stale_after {item['stale_after']})" if item.get("stale_after") else ""
                aged = f" {len(item['aged_urls'])} aged" if item["aged_urls"] else ""
                if item.get("old_content_urls"):
                    aged += f" {len(item['old_content_urls'])} old content"
                if item.get("undated_count"):
                    aged += f" {item['undated_count']} undated"
                console.print(
                    f"[{color}]{item['status']:9}[/{color}] {escape(item['source_name'])}{age}{policy}{aged}"
                )
        return 1 if any(item["status"] == "aged" for item in payload["sources"]) else 0
    mode = "full" if args.full else "sitemap" if args.sitemap else "probe"
    try:
        payload = outdated_project(args.names or None, mode=mode, max_probes=args.max_probes)
    except ProjectError as err:
        console.print("[red]Project error:[/red] " + escape(str(err)))
        return 1
    if args.json_output:
        console.print_json(data=payload)
    else:
        _print_outdated(console, payload)
    # Like `npm outdated`: non-zero when anything needs attention.
    attention = {"outdated", "new", "error"}
    return 1 if any(item["status"] in attention for item in payload["sources"]) else 0


def _is_refusal(skip: dict[str, Any]) -> bool:
    """True for a 4xx that does not say the page is gone; 404 and 410 mean it was removed."""
    status_code = _safe_int(skip.get("status_code"))
    return 400 <= status_code < 500 and status_code not in (404, 410)


def _sync_project_locked(
    *,
    project_root: Path,
    source_name: str | None,
    run_id: str | None,
    dry_run: bool,
    update_discovery: bool,
    source_names: list[str] | None = None,
    carry_forward: bool = False,
    vectors: bool = False,
    edited_config: ProjectConfig | None = None,
) -> dict[str, Any]:
    config = edited_config or load_project_config(project_root)
    if not config.sources and not carry_forward:
        raise ProjectError("Project has no sources. Add one with `docpull add URL`.")
    selection = source_names if source_names is not None else ([source_name] if source_name else None)
    selected = _selected_sources(config, selection)
    carried_records: list[dict[str, Any]] = []
    carried_health: list[dict[str, Any]] = []
    if carry_forward:
        carried_records, carried_health = _carried_source_records(project_root, config, selected)
    discovery_refresh_names = [source.name for source in selected if source.discover]
    # docpull.yaml is persisted only with a successful run, together with the lock.
    pending_config = edited_config
    if not dry_run and (update_discovery or discovery_refresh_names):
        refresh_names = [source.name for source in selected] if update_discovery else discovery_refresh_names
        config = _refresh_project_discovery(project_root, config, source_names=refresh_names)
        pending_config = config
        selected = _selected_sources(config, selection)
    _validate_auth_ready(selected)
    _validate_fetch_backends_ready(config, selected)
    paths = ensure_project_dirs(project_root)
    ensure_project_index(project_root, config)
    locked_run_id = (_read_context_lock(paths.context_lock) or {}).get("run_id")
    locked_records = _read_run_records_for_lock(project_root, locked_run_id)
    locked_urls = {str(record.get("url") or "") for record in locked_records}
    _cleanup_stale_fetch_dirs(paths)
    _reconcile_locked_run(project_root, config)
    current_run_id = _safe_run_id(run_id or _new_run_id())
    run_dir = paths.runs / current_run_id
    if run_dir.exists():
        raise ProjectError(f"Run already exists: {current_run_id}")
    run_dir.mkdir(parents=True)

    started_at = utc_now_iso()
    source_health: list[dict[str, Any]] = []
    records: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    skip_entries: list[dict[str, Any]] = []
    fetch_stats: dict[str, int] = {
        "pages_fetched": 0,
        "pages_failed": 0,
        "pages_skipped": 0,
        "robots_blocked": 0,
        "http_request_count": 0,
    }

    if dry_run:
        for source in selected:
            source_health.append(_source_health(source, status="planned"))
        source_health.extend(carried_health)
        return _finalize_project_run(
            project_root=project_root,
            config=config,
            run_id=current_run_id,
            run_dir=run_dir,
            started_at=started_at,
            status="dry_run",
            records=[],
            errors=[],
            skips=[],
            source_health=source_health,
            fetch_stats=fetch_stats,
            update_discovery=update_discovery,
        )

    for source in selected:
        source_output_dir = run_dir / "_fetch" / source.name
        source_errors: list[dict[str, Any]] = []
        source_skips: list[dict[str, Any]] = []
        try:
            result = asyncio.run(
                _sync_source(
                    project_root=project_root,
                    config=config,
                    source=source,
                    output_dir=source_output_dir,
                )
            )
        except Exception as err:  # noqa: BLE001 - per-source isolation: one failed source is recorded, the sync continues
            source_error = {
                "source_name": source.name,
                "url": source.url,
                "error": str(err),
                "type": "source_sync_failed",
            }
            errors.append(source_error)
            source_health.append(_source_health(source, status="error", failed_count=1, last_error=str(err)))
            continue

        source_records, language_skips = _filter_languages(source, result["records"])
        records.extend(source_records)
        source_errors = result["errors"]
        source_skips = [*result["skips"], *language_skips]
        if not result["records"] and source_skips and not source_errors:
            # Skips are not errors, but a site that refused every page, or a source
            # whose locked pages are all gone, did not sync.
            reasons = sorted({str(skip.get("reason")) for skip in source_skips})
            if SkipReason.HTTP_ERROR.value in reasons or any(
                _record_source_name(record) == source.name for record in locked_records
            ):
                source_errors = [
                    {
                        "source_name": source.name,
                        "url": source.url,
                        "error": f"No pages kept; {len(source_skips)} skipped ({', '.join(reasons)})",
                        "type": "source_sync_failed",
                    }
                ]
        refused = [skip for skip in source_skips if skip["url"] in locked_urls and _is_refusal(skip)]
        if refused and not any(e.get("type") == "source_sync_failed" for e in source_errors):
            # The site still has the page but would not serve it, so it must not leave the lock.
            source_skips = [skip for skip in source_skips if skip not in refused]
            source_errors = [
                *source_errors,
                *(
                    {**skip, "type": "fetch_failed", "error": f"HTTP {skip['status_code']}"}
                    for skip in refused
                ),
            ]
        errors.extend(source_errors)
        skip_entries.extend(source_skips)
        stats = result["stats"]
        for key in fetch_stats:
            fetch_stats[key] += int(stats.get(key, 0))
        health_status = "ok" if not source_errors else "degraded"
        source_health.append(
            _source_health(
                source,
                status=health_status,
                document_count=len(source_records),
                failed_count=len(source_errors),
                skipped_count=len(source_skips),
                robots_blocked_count=int(stats.get("robots_blocked", 0)),
                last_error=source_errors[-1].get("error") if source_errors else None,
                js_required_count=sum(1 for s in source_skips if s.get("reason") == "js_only_spa"),
                language_filtered_count=len(language_skips),
                signals=result.get("signals") or {},
                soft_404_count=sum(1 for s in source_skips if s.get("reason") == "soft_404"),
            )
        )

    records.extend(carried_records)
    source_health.extend(carried_health)
    records = _dedupe_project_records(records, config=config)
    final_counts = _record_counts_by_source(records)
    source_health = [
        {
            **item,
            "document_count": final_counts.get(str(item.get("source_name") or ""), 0),
        }
        if item.get("status") in {"ok", "degraded", "carried"}
        else item
        for item in source_health
    ]

    # "partial": some documents landed but a page or source failed. It is kept as
    # the latest run (so diffs still work) but never reported, or exited, as green.
    status = ("partial" if errors else "success") if records or not errors else "failed"
    failed_urls = {str(error.get("url") or "") for error in errors}
    loses_locked_page = bool(locked_urls & failed_urls)
    return _finalize_project_run(
        project_root=project_root,
        config=config,
        run_id=current_run_id,
        run_dir=run_dir,
        started_at=started_at,
        status=status,
        records=records,
        errors=errors,
        skips=skip_entries,
        source_health=source_health,
        fetch_stats=fetch_stats,
        update_discovery=update_discovery,
        pin_lock=(carry_forward or selection is None)
        and not loses_locked_page
        and not any(e.get("type") == "source_sync_failed" for e in errors),
        pending_config=None if loses_locked_page else pending_config,
        vectors=vectors,
    )


def diff_project(
    *,
    from_run_id: str | None = None,
    to_run_id: str | None = None,
    semantic: str = "auto",
    semantic_client: SemanticClient | None = None,
    root: Path | None = None,
    claims: bool = False,
) -> dict[str, Any]:
    project_root = find_project_root(root or Path.cwd())
    config = load_project_config(project_root)
    paths = ensure_project_dirs(project_root)
    ensure_project_index(project_root, config)
    old_run_id, new_run_id = _resolve_diff_run_ids(project_root, from_run_id, to_run_id)
    old_run_dir = paths.runs / old_run_id
    new_run_dir = paths.runs / new_run_id
    if not old_run_dir.exists() or not new_run_dir.exists():
        raise ProjectError("Both diff runs must exist")
    try:
        base = diff_packs(old_run_dir, new_run_dir)
    except PackToolError as err:
        raise ProjectError(str(err)) from err

    old_rows = _read_jsonl(old_run_dir / "documents.ndjson")
    new_rows = _read_jsonl(new_run_dir / "documents.ndjson")
    old_records = _records_by_url(old_rows)
    new_records = _records_by_url(new_rows)
    likely_api = _likely_api_behavior_changes(base, old_records, new_records)
    pricing = _pricing_changes(base, old_records, new_records)
    health_delta = _source_health_delta(
        _read_json(new_run_dir / "source-health.json", default={"sources": []}),
        _read_json(old_run_dir / "source-health.json", default={"sources": []}),
    )
    semantic_payload = _semantic_diff(
        base,
        config=config,
        mode=_semantic_mode(semantic),
        client=semantic_client,
        likely_api=likely_api,
        pricing=pricing,
    )
    payload = {
        **base,
        "project": config.name,
        "from_run_id": old_run_id,
        "to_run_id": new_run_id,
        "summary": {
            "added_count": len(base["added_urls"]),
            "removed_count": len(base["removed_urls"]),
            "changed_count": len(base["changed_urls"]),
            "unchanged_count": len(base["unchanged_urls"]),
            "likely_api_behavior_change_count": len(likely_api),
            "pricing_change_count": len(pricing),
            "change_event_count": len(base.get("change_events") or []),
        },
        "likely_api_behavior_changes": likely_api,
        "pricing_changes": pricing,
        "source_health_delta": health_delta,
        "semantic": semantic_payload,
    }
    if claims:
        from .claims import diff_claims, run_claims
        from .reliance import annotate_claim_diff, load_reliance

        payload["claims"] = annotate_claim_diff(
            diff_claims(run_claims(old_run_dir), run_claims(new_run_dir), changed_urls=base["changed_urls"]),
            load_reliance(project_root),
        )
    typed_changes = _typed_source_changes(old_run_dir, new_run_dir, old_rows, new_rows)
    if typed_changes:
        # Only present when something moved, so diffs without typed changes stay byte-identical.
        payload["typed_changes"] = typed_changes
    diff_path = new_run_dir / "project.diff.json"
    semantic_diff_path = new_run_dir / "semantic.diff.json"
    change_events_path = new_run_dir / "change.events.jsonl"
    markdown_path = new_run_dir / "PROJECT_DIFF.md"
    semantic_diff_payload = base.get("semantic_diff")
    if isinstance(semantic_diff_payload, dict):
        _write_json(semantic_diff_path, semantic_diff_payload)
    from .change_events import write_change_events

    write_change_events(change_events_path, list(payload.get("change_events") or []))
    _write_json(diff_path, payload)
    markdown = _project_diff_markdown(payload)
    if typed_changes:
        markdown = markdown.rstrip("\n") + "\n\n" + _typed_changes_markdown(typed_changes)
    markdown_path.write_text(markdown, encoding="utf-8")
    _index_diff(project_root, payload)
    return payload


def _typed_source_changes(
    old_run_dir: Path,
    new_run_dir: Path,
    old_rows: list[dict[str, Any]],
    new_rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Structured OpenAPI and package changes for typed sources present in both runs."""
    from .outdated_probe import typed_record_state
    from .typed_diff import openapi_diff, package_diff, spec_from_openapi_records

    def by_source(rows: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
        grouped: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            source_type = str(_dict_value(row.get("metadata")).get("docpull_source_type") or "")
            if source_type in {"openapi", "package"}:
                grouped.setdefault(_record_source_name(row), []).append(row)
        return grouped

    def raw_spec(run_dir: Path, source_name: str) -> dict[str, Any] | None:
        spec = _read_json(run_dir / "_fetch" / source_name / "openapi.spec.json", default=None)
        return spec if isinstance(spec, dict) else None

    old_by_source, new_by_source = by_source(old_rows), by_source(new_rows)
    changes: list[dict[str, Any]] = []
    for name in sorted(set(old_by_source) & set(new_by_source)):
        old_group, new_group = old_by_source[name], new_by_source[name]
        if {str(r.get("content_hash") or "") for r in old_group} == {
            str(r.get("content_hash") or "") for r in new_group
        }:
            continue
        metadata = _dict_value(new_group[0].get("metadata"))
        kind = str(metadata.get("docpull_source_type") or "")
        if kind == "openapi":
            old_spec, new_spec = raw_spec(old_run_dir, name), raw_spec(new_run_dir, name)
            spec_source = "spec"
            if old_spec is None or new_spec is None:
                # Compare like with like: rebuild both from records when either spec file is gone.
                old_spec = spec_from_openapi_records(old_group)
                new_spec = spec_from_openapi_records(new_group)
                spec_source = "records"
            result = openapi_diff(old_spec, new_spec)
            url = str(metadata.get("source_url") or new_group[0].get("url") or "")
            extra: dict[str, Any] = {"compared_from": spec_source}
        else:
            result = package_diff(
                typed_record_state("package", old_group) or {},
                typed_record_state("package", new_group) or {},
            )
            url = str(metadata.get("registry_url") or new_group[0].get("url") or "")
            extra = {}
        if result["changes"]:
            changes.append({"source_name": name, "url": url, "kind": kind, **result, **extra})
    return changes


def _typed_changes_markdown(typed_changes: list[dict[str, Any]]) -> str:
    lines = ["## Typed Source Changes", ""]
    for item in typed_changes:
        breaking = [change for change in item["changes"] if change.get("breaking")]
        lines.append(
            f"- {item['source_name']} ({item['kind']}): {len(item['changes'])} changes, "
            f"{len(breaking)} breaking"
        )
        for change in breaking:
            keys = ("method", "path", "status", "in", "name", "location")
            where = " ".join(str(change[key]) for key in keys if change.get(key))
            detail = f" ({change['from']} -> {change['to']})" if "from" in change and "to" in change else ""
            lines.append(f"  - BREAKING {change['type']}: {where}{detail}".rstrip())
    return "\n".join(lines) + "\n"


def project_status(*, root: Path | None = None) -> dict[str, Any]:
    project_root = find_project_root(root or Path.cwd())
    config = load_project_config(project_root)
    paths = ensure_project_dirs(project_root)
    ensure_project_index(project_root, config)
    with file_lock(paths.state / _SYNC_LOCK_FILENAME):
        _reconcile_locked_run(project_root, config)
    latest = _latest_run_id(project_root)
    latest_run = _run_payload(paths.runs / latest) if latest else None
    diff_payload = _latest_diff_payload(paths.runs / latest) if latest else None
    failed_url_count = 0
    robots_blocked = 0
    paid_cloud_routes_used = 0
    document_count = 0
    changed_since_previous = 0
    if latest_run:
        summary = _dict_value(latest_run.get("summary"))
        document_count = _safe_int(summary.get("document_count"))
        failed_url_count = _safe_int(summary.get("failed_count"))
        robots_blocked = _safe_int(summary.get("robots_blocked"))
        paid_cloud_routes_used = _safe_int(summary.get("paid_cloud_routes_used"))
    if diff_payload:
        summary = _dict_value(diff_payload.get("summary"))
        changed_since_previous = _safe_int(summary.get("changed_count"))
    elif latest:
        previous = _previous_run_id(project_root, latest)
        if previous:
            try:
                diff_payload = diff_project(
                    from_run_id=previous,
                    to_run_id=latest,
                    semantic="off",
                    root=project_root,
                )
                changed_since_previous = _safe_int(diff_payload["summary"].get("changed_count"))
            except ProjectError as err:
                logger.warning("Could not diff run %s against %s: %s", latest, previous, err)
                changed_since_previous = 0
    return {
        "schema_version": PROJECT_SCHEMA_VERSION,
        "generated_at": utc_now_iso(),
        "project": config.name,
        "project_root": str(project_root),
        "last_run_id": latest,
        "last_run_at": latest_run.get("finished_at") if latest_run else None,
        "source_count": len(config.sources),
        "sources": [_source_public_payload(source) for source in config.sources],
        "discovered_url_count": sum(len(source.discovered_urls) for source in config.sources),
        "document_count": document_count,
        "changed_since_previous_run": changed_since_previous,
        "failed_url_count": failed_url_count,
        "paid_cloud_routes_used": paid_cloud_routes_used,
        "robots_blocked": robots_blocked,
        "total_size_bytes": _directory_size(paths.state),
    }


def export_context_pack(
    *,
    target: str,
    run_id: str | None = None,
    output_dir: Path | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    project_root = find_project_root(root or Path.cwd())
    config = load_project_config(project_root)
    paths = ensure_project_dirs(project_root)
    ensure_project_index(project_root, config)
    target_name = _context_target(target)
    selected_run_id = run_id or _latest_run_id(project_root)
    if not selected_run_id:
        raise ProjectError("No project run exists. Run `docpull sync` first.")
    selected_run_id, run_dir = _run_dir_for_id(paths, selected_run_id)
    if not run_dir.exists():
        raise ProjectError(f"Run does not exist: {selected_run_id}")
    out = (output_dir or (paths.exports / f"{target_name}-{selected_run_id}")).resolve()
    out.mkdir(parents=True, exist_ok=True)

    records = _read_jsonl(run_dir / "documents.ndjson")
    chunks = _read_jsonl(run_dir / "chunks.jsonl")
    citation_payload = build_citation_map(run_dir)
    sources = citation_payload.get("sources", [])

    chunks_path = out / "chunks.jsonl"
    shutil.copyfile(run_dir / "chunks.jsonl", chunks_path)
    sources_path = out / "sources.json"
    citations_path = out / "citations.json"
    context_path = out / "context.md"
    manifest_path = out / "manifest.json"
    _write_json(sources_path, {"schema_version": PROJECT_SCHEMA_VERSION, "sources": sources})
    _write_json(citations_path, citation_payload)
    context_path.write_text(
        _context_markdown(config.name, selected_run_id, chunks, sources),
        encoding="utf-8",
    )

    native_artifacts = _write_native_context_export(
        run_dir=run_dir,
        output_dir=out,
        target=target_name,
        project_name=config.name,
    )
    aliases = [
        alias.name for source in config.sources if (alias := context_alias_for_url(source.url)) is not None
    ]
    content_summary = _content_hash_summary(records)
    lock_path = project_paths(project_root).context_lock
    manifest = {
        "schema_version": PROJECT_SCHEMA_VERSION,
        "generated_at": utc_now_iso(),
        "project": config.name,
        "pack_name": config.name,
        "pack_version": selected_run_id,
        "run_id": selected_run_id,
        "target": target_name,
        "source_count": len(config.sources),
        "source_aliases": aliases,
        "document_count": len(records),
        "chunk_count": len(chunks),
        "content_hash_summary": content_summary,
        "context_lock": str(lock_path.relative_to(project_root)) if lock_path.exists() else None,
        "artifacts": {
            "context": context_path.name,
            "sources": sources_path.name,
            "chunks": chunks_path.name,
            "citations": citations_path.name,
            **native_artifacts,
        },
    }
    _write_json(manifest_path, manifest)
    payload = {
        **manifest,
        "output_dir": str(out),
        "manifest_path": str(manifest_path),
    }
    # Under the sync lock, or a sync that pins a run in between would be undone.
    with file_lock(paths.state / _SYNC_LOCK_FILENAME):
        pinned = _read_context_lock(paths.context_lock)
        _write_context_lock(
            project_root=project_root,
            config=config,
            # Exporting records the export; it never pins a run (an unpinned lock stays a skeleton).
            run_id=(pinned or {}).get("run_id"),
            export={
                "target": target_name,
                "run_id": selected_run_id,
                "output_dir": str(out),
                "manifest_path": str(manifest_path),
                "generated_at": manifest["generated_at"],
            },
        )
    _index_export(project_root, payload)
    return payload


def project_history(*, limit: int = 20, root: Path | None = None) -> dict[str, Any]:
    if limit < 1:
        raise ProjectError("--limit must be at least 1")
    project_root = find_project_root(root or Path.cwd())
    config = load_project_config(project_root)
    paths = ensure_project_dirs(project_root)
    ensure_project_index(project_root, config)
    conn = _connect_index(paths.index)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT run_id, started_at, finished_at, status, source_count, document_count,
                   chunk_count, failed_count, skipped_count, changed_count, added_count,
                   removed_count, output_dir
            FROM runs
            ORDER BY finished_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    finally:
        conn.close()
    return {
        "schema_version": PROJECT_SCHEMA_VERSION,
        "generated_at": utc_now_iso(),
        "project": config.name,
        "runs": [dict(row) for row in rows],
    }


def review_project_run(*, run_id: str | None = None, root: Path | None = None) -> dict[str, Any]:
    project_root = find_project_root(root or Path.cwd())
    config = load_project_config(project_root)
    paths = ensure_project_dirs(project_root)
    selected_candidate = run_id or _latest_run_id(project_root)
    if not selected_candidate:
        raise ProjectError("No project run exists. Run `docpull sync` first.")
    selected_run_id, run_dir = _run_dir_for_id(paths, selected_candidate)
    if not run_dir.exists():
        raise ProjectError(f"Run does not exist: {selected_run_id}")
    run_payload = _run_payload(run_dir)
    if run_payload is None:
        raise ProjectError(f"Run metadata is missing: {selected_run_id}")
    summary = dict(_dict_value(run_payload.get("summary")))
    diff_payload = _latest_diff_payload(run_dir)
    previous = _previous_run_id(project_root, selected_run_id)
    if diff_payload is None and previous:
        diff_payload = diff_project(
            from_run_id=previous,
            to_run_id=selected_run_id,
            semantic="off",
            root=project_root,
        )
    diff_summary = _dict_value(diff_payload.get("summary") if diff_payload else None)
    review_summary = {
        "document_count": _safe_int(summary.get("document_count")),
        "chunk_count": _safe_int(summary.get("chunk_count")),
        "failed_count": _safe_int(summary.get("failed_count")),
        "skipped_count": _safe_int(summary.get("skipped_count")),
        "robots_blocked": _safe_int(summary.get("robots_blocked")),
        "changed_count": _safe_int(diff_summary.get("changed_count")),
        "added_count": _safe_int(diff_summary.get("added_count")),
        "removed_count": _safe_int(diff_summary.get("removed_count")),
        "likely_api_behavior_change_count": _safe_int(diff_summary.get("likely_api_behavior_change_count")),
        "pricing_change_count": _safe_int(diff_summary.get("pricing_change_count")),
        "change_event_count": _safe_int(diff_summary.get("change_event_count")),
    }
    health = _read_json(run_dir / "source-health.json", default={"sources": []})
    errors = _read_jsonl(run_dir / "errors.jsonl")
    payload = {
        "schema_version": PROJECT_SCHEMA_VERSION,
        "generated_at": utc_now_iso(),
        "project": config.name,
        "run_id": selected_run_id,
        "previous_run_id": previous,
        "summary": review_summary,
        "sources": health.get("sources", []) if isinstance(health, dict) else [],
        "errors": errors,
        "diff": diff_payload,
        "auth": [_source_auth_public_payload(source) for source in config.sources],
    }
    json_path = run_dir / "project.review.json"
    markdown_path = run_dir / "PROJECT_REVIEW.md"
    _write_json(json_path, payload)
    markdown_path.write_text(_project_review_markdown(payload), encoding="utf-8")
    payload["paths"] = {"json": str(json_path), "markdown": str(markdown_path)}
    _index_review(project_root, payload)
    return payload


def release_context_pack(
    *,
    target: str,
    run_id: str | None = None,
    tag: str | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    project_root = find_project_root(root or Path.cwd())
    config = load_project_config(project_root)
    paths = ensure_project_dirs(project_root)
    selected_candidate = run_id or _latest_run_id(project_root)
    if not selected_candidate:
        raise ProjectError("No project run exists. Run `docpull sync` first.")
    selected_run_id, run_dir = _run_dir_for_id(paths, selected_candidate)
    target_name = _context_target(target)
    release_tag = _safe_release_tag(tag or f"{target_name}-{selected_run_id}")
    release_dir = paths.releases / release_tag
    with file_lock(paths.state / "release.lock"):
        if (release_dir / "release.json").exists():
            raise ProjectError(f"Release already exists: {release_tag}")
        # release.json is written last: a folder without one is a release that failed part way.
        if release_dir.exists():
            shutil.rmtree(release_dir)
        export_payload = export_context_pack(
            target=target_name,
            run_id=selected_run_id,
            output_dir=release_dir / "context-pack",
            root=project_root,
        )
        diff_payload = _latest_diff_payload(run_dir)
        review_payload = review_project_run(run_id=selected_run_id, root=project_root)
        release_payload = {
            "schema_version": PROJECT_SCHEMA_VERSION,
            "generated_at": utc_now_iso(),
            "project": config.name,
            "tag": release_tag,
            "run_id": selected_run_id,
            "target": target_name,
            "release_dir": str(release_dir),
            "export": export_payload,
            "diff_summary": _dict_value(diff_payload.get("summary") if diff_payload else None),
            "review_summary": review_payload["summary"],
            "citations": "context-pack/citations.json",
            # Descriptive metadata, not a credential.
            "secret_handling": "Source credential values are not stored in release artifacts.",  # nosec B105
        }
        _write_json(release_dir / "release.json", release_payload)
        _index_release(project_root, release_payload)
    return release_payload


def watch_project(
    url: str,
    *,
    export_target: str,
    alert: str = "changes",
    interval_seconds: float | None = None,
    max_pages: int | None = None,
    max_depth: int | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    if alert != "changes":
        raise ProjectError("Only --alert changes is supported")
    if interval_seconds is not None and interval_seconds <= 0:
        raise ProjectError("--interval must be greater than 0")
    if max_pages is not None and max_pages <= 0:
        raise ProjectError("--max-pages must be greater than 0")
    if max_depth is not None and max_depth <= 0:
        raise ProjectError("--max-depth must be greater than 0")
    project_root = (root or Path.cwd()).resolve()
    if not (project_root / PROJECT_CONFIG_FILENAME).exists():
        init_project(name=_source_name_from_url(url), source=url, root=project_root)
        _configure_watch_project(
            project_root,
            max_pages=max_pages or WATCH_AD_HOC_MAX_PAGES,
            max_depth=max_depth or WATCH_AD_HOC_MAX_DEPTH,
            disable_discovery=True,
        )
    else:
        config = load_project_config(project_root)
        if not any(source.url == url for source in config.sources):
            add_source(url, root=project_root)
        if max_pages is not None or max_depth is not None:
            _configure_watch_project(
                project_root,
                max_pages=max_pages,
                max_depth=max_depth,
                disable_discovery=False,
            )

    latest_payload: dict[str, Any] | None = None
    while True:
        before = _latest_run_id(project_root)
        sync_payload = sync_project(root=project_root)
        # A failed sync has no documents: diffing it would report every page removed.
        usable = sync_payload["status"] in {"success", "partial"}
        diff_payload: dict[str, Any] | None = None
        if before and usable:
            diff_payload = diff_project(
                from_run_id=before,
                to_run_id=sync_payload["run_id"],
                semantic="off",
                root=project_root,
            )
        export_payload = (
            export_context_pack(target=export_target, run_id=sync_payload["run_id"], root=project_root)
            if usable
            else None
        )
        changed = 0
        if diff_payload:
            summary = _dict_value(diff_payload.get("summary"))
            changed = (
                _safe_int(summary.get("added_count"))
                + _safe_int(summary.get("removed_count"))
                + _safe_int(summary.get("changed_count"))
            )
        latest_payload = {
            "schema_version": PROJECT_SCHEMA_VERSION,
            "generated_at": utc_now_iso(),
            "run_id": sync_payload["run_id"],
            "changed": changed,
            "alert": alert,
            "sync": sync_payload,
            "diff": diff_payload,
            "export": export_payload,
        }
        if interval_seconds is None:
            return latest_payload
        time.sleep(interval_seconds)


def _configure_watch_project(
    project_root: Path,
    *,
    max_pages: int | None,
    max_depth: int | None,
    disable_discovery: bool,
) -> None:
    """Persist explicit watch bounds before the sync loop starts."""
    with _config_edit_lock(project_root):
        config = load_project_config(project_root)
        crawl_updates: dict[str, int] = {}
        if max_pages is not None:
            crawl_updates["max_pages"] = max_pages
        if max_depth is not None:
            crawl_updates["max_depth"] = max_depth
        bounded_crawl = config.crawl.model_copy(update=crawl_updates)
        sources = (
            [source.model_copy(update={"discover": False}) for source in config.sources]
            if disable_discovery
            else config.sources
        )
        save_project_config(
            project_root,
            config.model_copy(update={"crawl": bounded_crawl, "sources": sources}),
        )
        ensure_project_index(project_root)


async def _sync_source(
    *,
    project_root: Path,
    config: ProjectConfig,
    source: ProjectSource,
    output_dir: Path,
) -> dict[str, Any]:
    if source.type in TYPED_PROJECT_SOURCE_TYPES:
        return await asyncio.to_thread(
            _sync_typed_project_source,
            project_root=project_root,
            config=config,
            source=source,
            output_dir=output_dir,
        )
    output_dir.mkdir(parents=True, exist_ok=True)
    fetch_config = _fetch_config(project_root, config, source, output_dir)
    errors: list[dict[str, Any]] = []
    skips: list[dict[str, Any]] = []
    robots_blocked = 0
    max_pages = source.effective_max_pages(config.crawl)
    crawled_explicit = bool(source.is_single or source.discovered_urls or source.search is not None)
    async with _fetcher_class()(fetch_config) as fetcher:
        if crawled_explicit:
            if source.is_single:
                urls = [source.url]
            elif source.search is not None:
                urls = list(source.discovered_urls)  # the search page itself is never fetched
            else:
                urls = _unique_urls([source.url, *source.discovered_urls])
            if max_pages is not None:
                urls = urls[:max_pages]
            for url in urls:
                ctx = await fetcher.fetch_one(url, save=True)
                if ctx.error:
                    errors.append(
                        {
                            "source_name": source.name,
                            "url": url,
                            "error": ctx.error,
                            "type": "fetch_failed",
                            **({"status_code": ctx.status_code} if ctx.status_code else {}),
                            **(
                                {"retry_after_seconds": ctx.retry_after_seconds}
                                if ctx.retry_after_seconds is not None
                                else {}
                            ),
                        }
                    )
                elif ctx.should_skip:
                    if ctx.skip_code == SkipReason.ROBOTS_DISALLOWED:
                        robots_blocked += 1
                    skips.append(
                        {
                            "source_name": source.name,
                            "url": url,
                            "reason": _skip_reason_value(ctx.skip_code or ctx.skip_reason),
                            "type": "fetch_skipped",
                            "status_code": ctx.status_code,
                        }
                    )
        else:
            async for event in fetcher.run():
                event_type = getattr(event, "type", None)
                if event_type == EventType.FETCH_FAILED:
                    errors.append(
                        {
                            "source_name": source.name,
                            "url": str(getattr(event, "url", "") or ""),
                            "error": str(getattr(event, "error", "") or "fetch failed"),
                            "type": "fetch_failed",
                            **(
                                {"status_code": event.status_code}
                                if getattr(event, "status_code", None)
                                else {}
                            ),
                            **(
                                {"retry_after_seconds": event.retry_after_seconds}
                                if getattr(event, "retry_after_seconds", None) is not None
                                else {}
                            ),
                        }
                    )
                elif event_type == EventType.FETCH_SKIPPED:
                    skip_reason = getattr(event, "skip_reason", None)
                    if skip_reason == SkipReason.ROBOTS_DISALLOWED:
                        robots_blocked += 1
                    skips.append(
                        {
                            "source_name": source.name,
                            "url": str(getattr(event, "url", "") or ""),
                            "reason": _skip_reason_value(skip_reason),
                            "type": "fetch_skipped",
                            "status_code": getattr(event, "status_code", None),
                        }
                    )
    records_path = output_dir / "documents.ndjson"
    records = _read_jsonl(records_path) if records_path.exists() else []
    normalized = [_normalize_project_record(record, source) for record in records]
    stats = {
        "pages_fetched": int(getattr(fetcher.stats, "pages_fetched", len(normalized))),
        "pages_failed": int(getattr(fetcher.stats, "pages_failed", len(errors))),
        "pages_skipped": int(getattr(fetcher.stats, "pages_skipped", len(skips))),
        "robots_blocked": robots_blocked,
        "http_request_count": int(getattr(fetcher.stats, "pages_fetched", 0))
        + int(getattr(fetcher.stats, "pages_failed", 0)),
    }
    signals_fn = getattr(fetcher, "discovery_signals", None)
    # Explicit URL lists skip discovery, so only a crawl reports site files.
    signals = signals_fn() if callable(signals_fn) and not crawled_explicit else {}
    return {
        "records": normalized,
        "errors": errors,
        "skips": skips,
        "stats": stats,
        "signals": signals if isinstance(signals, dict) else {},
    }


def _sync_typed_project_source(
    *,
    project_root: Path,
    config: ProjectConfig,
    source: ProjectSource,
    output_dir: Path,
) -> dict[str, Any]:
    output_dir.mkdir(parents=True, exist_ok=True)
    max_items = config.crawl.max_pages or 50
    cache_dir = project_paths(project_root).cache / source.name / "typed"
    source_spec = source.url
    pack: dict[str, Any] = {}  # result of the builders that report lost pages instead of raising

    if source.type == "openapi":
        from .context_packs.openapi import build_openapi_pack

        build_openapi_pack(source_spec, output_dir=output_dir, chunk_tokens=DEFAULT_CHUNK_TOKENS)
    elif source.type == "feed":
        from .context_packs.feed import build_feed_pack

        build_feed_pack(
            source_spec,
            output_dir=output_dir,
            max_items=max_items,
            chunk_tokens=DEFAULT_CHUNK_TOKENS,
        )
    elif source.type == "paper":
        from .context_packs.paper import build_paper_pack

        build_paper_pack(
            [source_spec],
            output_dir=output_dir,
            max_items=max_items,
            chunk_tokens=DEFAULT_CHUNK_TOKENS,
            cache_dir=cache_dir,
        )
    elif source.type == "repo":
        from .context_packs.repo import build_repo_pack

        build_repo_pack(
            source_spec,
            output_dir=output_dir,
            max_items=max_items,
            chunk_tokens=DEFAULT_CHUNK_TOKENS,
            cache_dir=cache_dir,
        )
    elif source.type == "package":
        from .context_packs.package import build_package_pack

        build_package_pack(
            source_spec,
            output_dir=output_dir,
            max_items=max_items,
            chunk_tokens=DEFAULT_CHUNK_TOKENS,
            cache_dir=cache_dir,
        )
    elif source.type == "standards":
        from .context_packs.standards import build_standards_pack

        build_standards_pack(
            [source_spec],
            output_dir=output_dir,
            max_items=max_items,
            chunk_tokens=DEFAULT_CHUNK_TOKENS,
            cache_dir=cache_dir,
        )
    elif source.type == "dataset":
        from .context_packs.dataset import build_dataset_pack

        build_dataset_pack(
            [source_spec],
            output_dir=output_dir,
            max_items=max_items,
            chunk_tokens=DEFAULT_CHUNK_TOKENS,
        )
    elif source.type == "transcript":
        from .context_packs.transcript import build_transcript_pack

        build_transcript_pack(
            [source_spec],
            output_dir=output_dir,
            max_items=max_items,
            chunk_tokens=DEFAULT_CHUNK_TOKENS,
        )
    elif source.type == "social":
        from .context_packs.social import build_social_pack

        build_social_pack(
            [source_spec],
            output_dir=output_dir,
            max_items=max_items,
            chunk_tokens=DEFAULT_CHUNK_TOKENS,
            cache_dir=cache_dir,
        )
    elif source.type == "wiki":
        from .context_packs.wiki import build_wiki_pack

        build_wiki_pack(
            [source_spec],
            output_dir=output_dir,
            max_items=max_items,
            chunk_tokens=DEFAULT_CHUNK_TOKENS,
            cache_dir=cache_dir,
        )
    elif source.type == "brand":
        from .context_packs.brand import build_brand_pack

        pack = build_brand_pack(
            source_spec,
            output_dir=output_dir,
            download_assets=False,
            max_pages=min(max_items, 6),
        )
    elif source.type == "product":
        from .context_packs.product import build_product_pack

        pack = build_product_pack(
            source_spec,
            mode="site",
            output_dir=output_dir,
            max_pages=min(max_items, 8),
        )
    elif source.type == "styleguide":
        from .context_packs.styleguide import build_styleguide_pack

        pack = build_styleguide_pack(
            source_spec,
            output_dir=output_dir,
            render=False,
        )
    elif source.type == "visual":
        from .context_packs.visuals import build_image_pack

        pack = build_image_pack(
            source_spec,
            output_dir=output_dir,
            download_assets=False,
            max_assets=min(max_items, 40),
        )
    elif source.type == "policy":
        from .context_packs.policy_pack import build_policy_pack

        pack = build_policy_pack(
            source_spec,
            output_dir=output_dir,
            max_pages=min(max_items, 16),
        )
    elif source.type == "relationship":
        from .context_packs.relationship import build_relationship_pack

        pack = build_relationship_pack(
            [{"name": source.name, "url": source_spec}],
            output_dir=output_dir,
            max_pages_per_source=min(max_items, 8),
        )
    else:
        raise ProjectError(f"Unsupported typed project source type: {source.type}")

    records_path = output_dir / "documents.ndjson"
    records = _read_jsonl(records_path) if records_path.exists() else []
    normalized = [_normalize_project_record(record, source) for record in records]
    errors: list[dict[str, Any]] = []
    skips: list[dict[str, Any]] = []
    for failure in pack.get("errors") or []:
        entry = {"source_name": source.name, "url": str(failure.get("url") or source.url)}
        status_code = failure.get("http_status")
        # Same split as a crawl: refused or missing pages are skips, the rest failed.
        if failure.get("blocked") or 400 <= _safe_int(status_code) < 500:
            reason = str(failure.get("code")) if failure.get("blocked") else SkipReason.HTTP_ERROR.value
            skips.append({**entry, "reason": reason, "type": "fetch_skipped", "status_code": status_code})
            continue
        errors.append(
            {
                **entry,
                "error": str(failure.get("error") or "fetch failed"),
                "type": "fetch_failed",
                **({"status_code": status_code} if status_code else {}),
            }
        )
    accounting_payload = _read_json(output_dir / "run.accounting.json", default={})
    stats = {
        "pages_fetched": len(normalized),
        "pages_failed": len(errors),
        "pages_skipped": len(skips),
        "robots_blocked": 0,
        "http_request_count": _safe_int(accounting_payload.get("http_request_count")),
    }
    return {
        "records": normalized,
        "errors": errors,
        "skips": skips,
        "stats": stats,
    }


def _refresh_project_discovery(
    project_root: Path,
    config: ProjectConfig,
    *,
    source_names: list[str],
) -> ProjectConfig:
    if not source_names:
        return config
    requested = set(source_names)
    updated_sources: list[ProjectSource] = []
    for source in config.sources:
        if source.name not in requested:
            updated_sources.append(source)
            continue
        if source.type in TYPED_PROJECT_SOURCE_TYPES or source.is_single:
            updated_sources.append(
                source.model_copy(
                    update={
                        "discover": False,
                        "discovered_urls": [],
                        "discovered_at": None,
                    }
                )
            )
            continue
        if source.search is not None:
            from .search_sources import search_source_urls

            urls = search_source_urls(config, source)
        else:
            urls = asyncio.run(_discover_source_urls(project_root=project_root, config=config, source=source))
        updated_sources.append(
            source.model_copy(
                update={
                    # A search source's result set stays pinned until an explicit
                    # `update --discover`; sync never reruns the query.
                    "discover": source.search is None,
                    "discovered_urls": urls,
                    "discovered_at": utc_now_iso(),
                }
            )
        )
    return config.model_copy(update={"sources": updated_sources})


async def _discover_source_urls(
    *,
    project_root: Path,
    config: ProjectConfig,
    source: ProjectSource,
) -> list[str]:
    output_dir = project_paths(project_root).cache / "discovery" / source.name
    discover_config = _fetch_config(project_root, config, source, output_dir)
    async with _fetcher_class()(discover_config) as fetcher:
        try:
            urls = await fetcher.discover()
        except Exception as err:
            raise ProjectError(f"Discovery failed for {source.name}: {err}") from err
        if getattr(getattr(fetcher, "_discoverer", None), "sitemap_unreadable", False):
            # A failed sitemap is not news that its pages were removed.
            logger.warning("Sitemap for %s could not be read; keeping its known URLs", source.name)
            urls = [*source.discovered_urls, *urls]
    return _unique_urls(urls)


def _unique_urls(values: list[str]) -> list[str]:
    seen: set[str] = set()
    output: list[str] = []
    for value in values:
        url = value.strip()
        if not url or url in seen:
            continue
        seen.add(url)
        output.append(url)
    return output


def _validate_fetch_backends_ready(config: ProjectConfig, sources: list[ProjectSource]) -> None:
    from .fetch_backends import FetchBackendError, check_backend_ready

    for source in sources:
        if source.fetch_backend is None:
            continue
        try:
            check_backend_ready(source.fetch_backend, config.budget.maximum_paid_cost_usd)
        except FetchBackendError as err:
            raise ProjectError(f"Source {source.name}: {err}") from err


def _fetch_config(
    project_root: Path,
    config: ProjectConfig,
    source: ProjectSource,
    output_dir: Path,
) -> DocpullConfig:
    return DocpullConfig(
        profile=ProfileName.CUSTOM,
        url=source.url,
        crawl=CrawlConfig(
            max_pages=source.effective_max_pages(config.crawl),
            max_depth=config.crawl.max_depth,
            max_concurrent=config.crawl.max_concurrent,
            per_host_concurrent=config.crawl.per_host_concurrent,
            rate_limit=config.crawl.rate_limit,
            include_paths=config.crawl.include_paths,
            exclude_paths=config.crawl.exclude_paths,
            streaming_discovery=config.crawl.streaming_discovery,
            agent_files=config.crawl.agent_files,
            soft_404=config.crawl.soft_404,
        ),
        output=OutputConfig(
            directory=output_dir,
            format="ndjson",
            ndjson_filename="documents.ndjson",
            naming_strategy="hierarchical",
        ),
        cache=CacheConfig(
            enabled=True,
            directory=project_paths(project_root).cache / source.name,
            skip_unchanged=False,
        ),
        content_filter=ContentFilterConfig(
            remote_documents=source.effective_remote_documents(config.crawl),
            remote_document_backend=source.effective_remote_document_backend(config.crawl),
        ),
        budget=BudgetConfig(maximum_paid_cost_usd=config.budget.maximum_paid_cost_usd),
        fetch_backend=source.fetch_backend,
        auth=_resolve_source_auth(source),
        render=(
            RenderConfig(mode="fallback", backend="agent-browser")
            if source.render == "fallback"
            else RenderConfig()
        ),
    )


def _finalize_project_run(
    *,
    project_root: Path,
    config: ProjectConfig,
    run_id: str,
    run_dir: Path,
    started_at: str,
    status: str,
    records: list[dict[str, Any]],
    errors: list[dict[str, Any]],
    skips: list[dict[str, Any]],
    source_health: list[dict[str, Any]],
    fetch_stats: dict[str, int],
    update_discovery: bool,
    pin_lock: bool = True,
    pending_config: ProjectConfig | None = None,
    vectors: bool = False,
) -> dict[str, Any]:
    paths = project_paths(project_root)
    finished_at = utc_now_iso()
    from .claims import write_run_claims
    from .freshness import annotate_record_dates
    from .record_meta import annotate_record

    sources_by_name = {source.name: source for source in config.sources}
    for record in records:
        annotate_record_dates(record)
        raw_metadata = record.get("metadata")
        source_name = raw_metadata.get("docpull_project_source") if isinstance(raw_metadata, dict) else None
        source = sources_by_name.get(str(source_name or ""))
        annotate_record(
            record,
            source_url=source.url if source else None,
            source_type=source.type if source else None,
            first_party=source.first_party if source else None,
        )
    from .record_meta import annotate_syndication

    annotate_syndication(records)
    source_entries = _write_run_sources(run_dir, records)
    chunks = _build_chunks(records)
    _write_jsonl(run_dir / "documents.jsonl", records)
    _write_jsonl(run_dir / "documents.ndjson", records)
    _write_jsonl(run_dir / "chunks.jsonl", chunks)
    claim_count = write_run_claims(run_dir, records)
    _write_jsonl(run_dir / "errors.jsonl", errors)
    _write_json(
        run_dir / "source-health.json",
        {"schema_version": PROJECT_SCHEMA_VERSION, "sources": source_health},
    )
    manifest = _run_manifest(
        config=config,
        run_id=run_id,
        status=status,
        records=records,
        chunks=chunks,
        source_entries=source_entries,
        started_at=started_at,
        finished_at=finished_at,
        update_discovery=update_discovery,
    )
    _write_json(run_dir / "manifest.json", manifest)
    _write_json(run_dir / "corpus.manifest.json", _corpus_manifest(manifest, records, source_entries))
    atomic_write_text(run_dir / "sources.md", _sources_markdown(source_entries))
    _write_json(run_dir / "local.pack.json", _local_pack(config, records, source_entries))
    accounting = _run_accounting(config, fetch_stats)
    _write_json(run_dir / "accounting.json", accounting)
    _write_json(paths.manifests / f"{run_id}.json", manifest)
    run_payload = {
        "schema_version": PROJECT_SCHEMA_VERSION,
        "project": config.name,
        "run_id": run_id,
        "status": status,
        "started_at": started_at,
        "finished_at": finished_at,
        "summary": {
            "source_count": len(source_health),
            "document_count": len(records),
            "chunk_count": len(chunks),
            "claim_count": claim_count,
            "failed_count": len(errors),
            "skipped_count": len(skips),
            "robots_blocked": sum(_safe_int(item.get("robots_blocked_count")) for item in source_health),
            "paid_cloud_routes_used": current_spend().calls,
        },
        "artifacts": {
            "run": "run.json",
            "documents_jsonl": "documents.jsonl",
            "chunks_jsonl": "chunks.jsonl",
            "claims_jsonl": "claims.jsonl",
            "manifest": "manifest.json",
            "errors": "errors.jsonl",
            "accounting": "accounting.json",
            "source_health": "source-health.json",
            "documents_ndjson": "documents.ndjson",
            "corpus_manifest": "corpus.manifest.json",
            "sources": "sources.md",
            "pack": "local.pack.json",
            "context_lock": str(paths.context_lock.relative_to(project_root)),
        },
    }
    run_payload["context_lock"] = str(paths.context_lock)
    if status != "dry_run":
        from .agent_publish import AgentPublishError, publish_agent_docs
        from .pack_tools import PackToolError

        try:
            publish_payload = publish_agent_docs(run_dir)
        except (AgentPublishError, PackToolError) as err:
            run_payload["agent_publish"] = {"status": "error", "error": str(err)}
        else:
            run_payload["agent_publish"] = {
                "status": "completed",
                "artifacts": publish_payload.get("artifacts", {}),
            }
    usable = status in {"success", "partial"}
    run_payload["complete"] = (
        status == "success"
        and not errors
        and all(item.get("status") in {"ok", "carried"} for item in source_health)
    )
    _write_json(run_dir / "run.json", run_payload)
    # A changed config reaches docpull.yaml only with a successful run, written
    # together with the lock so a failed command leaves both untouched.
    if usable and pending_config is not None and not pin_lock:
        save_project_config(project_root, pending_config)
    # Dry, failed and scoped runs, and runs that could not refetch a source or a
    # locked page, keep the previous pin so it never loses pinned evidence.
    # A crash after this point is reconciled by ``_reconcile_locked_run``.
    query_config = config.query or ProjectQueryConfig()
    want_vectors = status != "dry_run" and (vectors or query_config.vectors)
    vectors_status: dict[str, Any] | None = {} if want_vectors else None
    if usable and pin_lock:
        lock_payload = _write_context_lock(
            project_root=project_root,
            config=config,
            run_id=run_id,
            records=records,
            vectors_status=vectors_status,
            embedding_model=query_config.embedding_model,
            save_config=pending_config is not None,
        )
        run_payload["context_lock_hash"] = lock_payload.get("lock_hash")
        _write_json(run_dir / "run.json", run_payload)
    if usable:
        atomic_write_text(paths.latest_run, run_id + "\n")
    _index_run(project_root, config, run_payload, records, chunks, errors, source_health)
    if vectors_status is not None:
        # Reported on the sync result only: run.json and source health are archived
        # evidence that frozen install compares byte for byte.
        run_payload["vectors"] = vectors_status or {
            "status": "skipped",
            "warning": "Vector sidecar skipped: this run did not move the lock",
        }
    return run_payload


def _cleanup_stale_fetch_dirs(
    paths: ProjectPaths, *, max_age_seconds: float = _STALE_FETCH_SECONDS
) -> list[str]:
    """Remove ``runs/<id>/_fetch`` left by crashed syncs (no run.json, older than the cutoff)."""

    removed: list[str] = []
    if not paths.runs.is_dir():
        return removed
    cutoff = time.time() - max_age_seconds
    for run_dir in paths.runs.iterdir():
        fetch_dir = run_dir / "_fetch"
        if not run_dir.is_dir() or (run_dir / "run.json").exists() or not fetch_dir.is_dir():
            continue
        try:
            if fetch_dir.stat().st_mtime > cutoff:
                continue
            shutil.rmtree(fetch_dir)
            if not any(run_dir.iterdir()):
                run_dir.rmdir()
        except OSError as err:
            logger.warning("Could not remove stale fetch directory %s: %s", fetch_dir, err)
            continue
        removed.append(run_dir.name)
    return removed


def _reconcile_locked_run(project_root: Path, config: ProjectConfig) -> str | None:
    """Repair latest-run and the index when a crash interrupted run finalization.

    The lockfile is written before latest-run and the SQLite index, so a lock that
    names a completed run the index does not know, or that is newer than latest-run,
    means finalization stopped part way. Rebuild the lagging state from run files,
    mirroring frozen install. Returns the reconciled run ID, if any.
    """

    paths = project_paths(project_root)
    lock = _read_context_lock(paths.context_lock)
    run_id = lock.get("run_id") if isinstance(lock, dict) else None
    if not isinstance(run_id, str) or not _RUN_ID_RE.fullmatch(run_id):
        return None
    run_dir = paths.runs / run_id
    run = _run_payload(run_dir)
    if not run or run.get("run_id") != run_id or run.get("status") not in {"success", "partial"}:
        return None
    latest = paths.latest_run.read_text(encoding="utf-8").strip() if paths.latest_run.exists() else ""
    latest_run = _run_payload(paths.runs / latest) if latest and _RUN_ID_RE.fullmatch(latest) else None
    latest_lags = latest_run is None or str(latest_run.get("started_at") or "") < str(
        run.get("started_at") or ""
    )
    indexed = False
    if paths.index.exists():
        conn = _connect_index(paths.index)
        try:
            indexed = conn.execute("SELECT 1 FROM runs WHERE run_id = ?", (run_id,)).fetchone() is not None
        except sqlite3.Error as err:
            # An unreadable index counts as not indexed, so the run is reconciled below.
            logger.debug("Could not read run index %s: %s", paths.index, err)
            indexed = False
        finally:
            conn.close()
    if indexed and not latest_lags and run.get("context_lock_hash"):
        return None
    logger.warning("Reconciling interrupted finalization of run %s", run_id)
    if not run.get("context_lock_hash") and lock and lock.get("lock_hash"):
        run["context_lock_hash"] = lock["lock_hash"]
        _write_json(run_dir / "run.json", run)
    if not indexed:
        health = _read_json(run_dir / "source-health.json", default={"sources": []})
        sources = health.get("sources") if isinstance(health, dict) else None
        _index_run(
            project_root,
            config,
            run,
            _read_jsonl(run_dir / "documents.jsonl"),
            _read_jsonl(run_dir / "chunks.jsonl"),
            _read_jsonl(run_dir / "errors.jsonl"),
            sources if isinstance(sources, list) else [],
        )
    if latest_lags:
        atomic_write_text(paths.latest_run, run_id + "\n")
    return run_id


def project_paths(root: Path) -> ProjectPaths:
    project_root = root.resolve()
    state = project_root / PROJECT_DIRNAME
    return ProjectPaths(
        root=project_root,
        config=project_root / PROJECT_CONFIG_FILENAME,
        state=state,
        runs=state / "runs",
        cache=state / "cache",
        manifests=state / "manifests",
        exports=state / "exports",
        evals=state / "evals",
        releases=state / "releases",
        index=state / "index.sqlite",
        latest_run=state / "latest-run",
        remote_config=state / "remote.json",
        context_lock=state / CONTEXT_LOCK_FILENAME,
    )


def ensure_project_dirs(root: Path) -> ProjectPaths:
    paths = project_paths(root)
    for directory in (
        paths.state,
        paths.runs,
        paths.cache,
        paths.manifests,
        paths.exports,
        paths.evals,
        paths.releases,
    ):
        directory.mkdir(parents=True, exist_ok=True)
    return paths


def find_project_root(start: Path) -> Path:
    current = start.resolve()
    for directory in (current, *current.parents):
        if (directory / PROJECT_CONFIG_FILENAME).exists():
            return directory
    raise ProjectError("No docpull.yaml found. Run `docpull init` first.")


def load_project_config(root: Path) -> ProjectConfig:
    paths = project_paths(root)
    if not paths.config.exists():
        raise ProjectError("No docpull.yaml found. Run `docpull init` first.")
    try:
        raw = yaml.safe_load(paths.config.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as err:
        raise ProjectError(f"Invalid {PROJECT_CONFIG_FILENAME}: {err}") from err
    if not isinstance(raw, dict):
        raise ProjectError(f"{PROJECT_CONFIG_FILENAME} must contain a YAML object")
    raw = dict(raw)
    raw["sources"] = _coerce_sources(raw.get("sources", []))
    try:
        return ProjectConfig.model_validate(raw)
    except Exception as err:
        raise ProjectError(f"Invalid project config: {err}") from err


def save_project_config(root: Path, config: ProjectConfig) -> None:
    paths = project_paths(root)
    data = config.model_dump(mode="json")
    if data.get("query") is None:
        data.pop("query", None)
    if data.get("freshness") is None:
        data.pop("freshness", None)
    if data.get("needs") is None:
        data.pop("needs", None)
    if data.get("retention") is None:
        data.pop("retention", None)
    if isinstance(data.get("ci"), dict):
        for field in ("max_disputed_claims", "policy"):
            if data["ci"].get(field) is None:
                data["ci"].pop(field, None)
    crawl = data.get("crawl")
    if isinstance(crawl, dict):
        for field, default in _CRAWL_TIDY_DEFAULTS.items():
            if crawl.get(field) == default:
                crawl.pop(field, None)
    for source in data.get("sources") or []:
        # Keep docpull.yaml tidy: unset per-source fetch options are omitted.
        for field in _SOURCE_FETCH_OPTION_FIELDS:
            if source.get(field) is None or _fetch_option_default(field, source.get(field)):
                source.pop(field, None)
        for field in ("stale_after", "max_content_age", "first_party", "search", "fetch_backend"):
            if source.get(field) is None:
                source.pop(field, None)
    text = yaml.safe_dump(data, sort_keys=False)
    _replace_atomically(paths.config, lambda target: target.write_text(text, encoding="utf-8"))


def ensure_project_index(root: Path, config: ProjectConfig | None = None) -> Path:
    paths = ensure_project_dirs(root)
    with _index_transaction(paths.index) as conn:
        current_version = conn.execute("PRAGMA user_version").fetchone()[0]
        if int(current_version) < PROJECT_INDEX_USER_VERSION:
            _create_index_schema(conn)
            conn.execute(f"PRAGMA user_version = {PROJECT_INDEX_USER_VERSION}")
        if config is not None:
            now = utc_now_iso()
            conn.execute(
                """
                INSERT INTO projects (name, config_path, project_dir, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    config_path=excluded.config_path,
                    project_dir=excluded.project_dir,
                    updated_at=excluded.updated_at
                """,
                (config.name, str(paths.config), str(paths.state), now, now),
            )
            # A copy of docpull.yaml, rebuilt whole: a rename or URL swap would collide with
            # the old rows' UNIQUE url.
            conn.execute("DELETE FROM sources")
            for source in config.sources:
                conn.execute(
                    """
                    INSERT INTO sources
                    (source_name, url, source_type, discover, discovered_count, discovered_at,
                     auth_type, auth_policy, auth_ready, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        source.name,
                        source.url,
                        source.type,
                        int(source.discover),
                        len(source.discovered_urls),
                        source.discovered_at,
                        _source_auth_type(source),
                        source.auth.policy if source.auth else "none",
                        int(_source_auth_ready(source)),
                        now,
                    ),
                )
    return paths.index


def _create_index_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS projects (
            name TEXT PRIMARY KEY,
            config_path TEXT NOT NULL,
            project_dir TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sources (
            source_name TEXT PRIMARY KEY,
            url TEXT NOT NULL UNIQUE,
            source_type TEXT NOT NULL,
            discover INTEGER NOT NULL DEFAULT 0,
            discovered_count INTEGER NOT NULL DEFAULT 0,
            discovered_at TEXT,
            auth_type TEXT NOT NULL DEFAULT 'none',
            auth_policy TEXT NOT NULL DEFAULT 'none',
            auth_ready INTEGER NOT NULL DEFAULT 1,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS runs (
            run_id TEXT PRIMARY KEY,
            started_at TEXT NOT NULL,
            finished_at TEXT NOT NULL,
            status TEXT NOT NULL,
            source_count INTEGER NOT NULL,
            document_count INTEGER NOT NULL,
            chunk_count INTEGER NOT NULL,
            failed_count INTEGER NOT NULL,
            skipped_count INTEGER NOT NULL,
            changed_count INTEGER NOT NULL DEFAULT 0,
            added_count INTEGER NOT NULL DEFAULT 0,
            removed_count INTEGER NOT NULL DEFAULT 0,
            output_dir TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS documents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL,
            document_id TEXT NOT NULL,
            chunk_id TEXT,
            url TEXT NOT NULL,
            canonical_url TEXT,
            title TEXT,
            content_hash TEXT NOT NULL,
            source_type TEXT,
            license_hint TEXT,
            fetched_at TEXT,
            text_path TEXT,
            source_name TEXT,
            metadata_json TEXT,
            extraction_json TEXT,
            token_count INTEGER
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_project_documents_unique
            ON documents(run_id, document_id, IFNULL(chunk_id, ''));
        CREATE TABLE IF NOT EXISTS chunks (
            run_id TEXT NOT NULL,
            chunk_id TEXT NOT NULL,
            document_id TEXT NOT NULL,
            url TEXT NOT NULL,
            chunk_index INTEGER NOT NULL,
            chunk_heading TEXT,
            token_count INTEGER,
            content_hash TEXT NOT NULL,
            PRIMARY KEY (run_id, chunk_id)
        );
        CREATE TABLE IF NOT EXISTS errors (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL,
            source_name TEXT,
            url TEXT,
            error TEXT,
            reason TEXT,
            code TEXT
        );
        CREATE TABLE IF NOT EXISTS diffs (
            diff_id TEXT PRIMARY KEY,
            from_run_id TEXT NOT NULL,
            to_run_id TEXT NOT NULL,
            generated_at TEXT NOT NULL,
            added_count INTEGER NOT NULL,
            removed_count INTEGER NOT NULL,
            changed_count INTEGER NOT NULL,
            pricing_count INTEGER NOT NULL,
            api_behavior_count INTEGER NOT NULL,
            payload_json TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS exports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL,
            target TEXT NOT NULL,
            output_dir TEXT NOT NULL,
            generated_at TEXT NOT NULL,
            artifact_json TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS source_health (
            run_id TEXT NOT NULL,
            source_name TEXT NOT NULL,
            url TEXT NOT NULL,
            status TEXT NOT NULL,
            auth_type TEXT NOT NULL DEFAULT 'none',
            auth_policy TEXT NOT NULL DEFAULT 'none',
            auth_ready INTEGER NOT NULL DEFAULT 1,
            discovered_url_count INTEGER NOT NULL DEFAULT 0,
            discovered_at TEXT,
            document_count INTEGER NOT NULL,
            failed_count INTEGER NOT NULL,
            skipped_count INTEGER NOT NULL,
            robots_blocked_count INTEGER NOT NULL,
            last_error TEXT,
            PRIMARY KEY (run_id, source_name)
        );
        CREATE TABLE IF NOT EXISTS reviews (
            run_id TEXT PRIMARY KEY,
            generated_at TEXT NOT NULL,
            changed_count INTEGER NOT NULL,
            failed_count INTEGER NOT NULL,
            payload_json TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS releases (
            tag TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            target TEXT NOT NULL,
            generated_at TEXT NOT NULL,
            release_dir TEXT NOT NULL,
            payload_json TEXT NOT NULL
        );
        """
    )
    _ensure_sqlite_columns(
        conn,
        "sources",
        {
            "discovered_count": "INTEGER NOT NULL DEFAULT 0",
            "discovered_at": "TEXT",
            "auth_type": "TEXT NOT NULL DEFAULT 'none'",
            "auth_policy": "TEXT NOT NULL DEFAULT 'none'",
            "auth_ready": "INTEGER NOT NULL DEFAULT 1",
        },
    )
    _ensure_sqlite_columns(
        conn,
        "documents",
        {
            "canonical_url": "TEXT",
            "license_hint": "TEXT",
        },
    )
    _ensure_sqlite_columns(
        conn,
        "source_health",
        {
            "auth_type": "TEXT NOT NULL DEFAULT 'none'",
            "auth_policy": "TEXT NOT NULL DEFAULT 'none'",
            "auth_ready": "INTEGER NOT NULL DEFAULT 1",
            "discovered_url_count": "INTEGER NOT NULL DEFAULT 0",
            "discovered_at": "TEXT",
        },
    )


def _ensure_sqlite_columns(conn: sqlite3.Connection, table: str, columns: dict[str, str]) -> None:
    existing = {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}
    for name, definition in columns.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")


def _index_run(
    project_root: Path,
    config: ProjectConfig,
    run_payload: dict[str, Any],
    records: list[dict[str, Any]],
    chunks: list[dict[str, Any]],
    errors: list[dict[str, Any]],
    source_health: list[dict[str, Any]],
) -> None:
    paths = project_paths(project_root)
    ensure_project_index(project_root, config)
    summary = _dict_value(run_payload.get("summary"))
    with _index_transaction(paths.index) as conn:
        conn.execute(
            """
            INSERT INTO runs
            (run_id, started_at, finished_at, status, source_count, document_count,
             chunk_count, failed_count, skipped_count, output_dir)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            -- A run indexed again keeps the change counts that diff added to its row.
            ON CONFLICT(run_id) DO UPDATE SET
                started_at = excluded.started_at,
                finished_at = excluded.finished_at,
                status = excluded.status,
                source_count = excluded.source_count,
                document_count = excluded.document_count,
                chunk_count = excluded.chunk_count,
                failed_count = excluded.failed_count,
                skipped_count = excluded.skipped_count,
                output_dir = excluded.output_dir
            """,
            (
                run_payload["run_id"],
                run_payload["started_at"],
                run_payload["finished_at"],
                run_payload["status"],
                _safe_int(summary.get("source_count")),
                _safe_int(summary.get("document_count")),
                _safe_int(summary.get("chunk_count")),
                _safe_int(summary.get("failed_count")),
                _safe_int(summary.get("skipped_count")),
                str(paths.runs / str(run_payload["run_id"])),
            ),
        )
        for record in records:
            metadata = _dict_value(record.get("metadata"))
            extraction = _dict_value(record.get("extraction"))
            conn.execute(
                """
                INSERT OR REPLACE INTO documents
                (run_id, document_id, chunk_id, url, canonical_url, title, content_hash, source_type,
                 license_hint, fetched_at, text_path, source_name, metadata_json, extraction_json,
                 token_count)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_payload["run_id"],
                    str(record.get("document_id") or ""),
                    record.get("chunk_id"),
                    str(record.get("url") or ""),
                    record.get("canonical_url"),
                    record.get("title"),
                    str(record.get("content_hash") or ""),
                    record.get("source_type"),
                    record.get("license_hint"),
                    record.get("fetched_at"),
                    record.get("text_path"),
                    metadata.get("docpull_project_source"),
                    json.dumps(metadata, ensure_ascii=False, sort_keys=True),
                    json.dumps(extraction, ensure_ascii=False, sort_keys=True),
                    record.get("token_count") if isinstance(record.get("token_count"), int) else None,
                ),
            )
        for chunk in chunks:
            conn.execute(
                """
                INSERT OR REPLACE INTO chunks
                (run_id, chunk_id, document_id, url, chunk_index, chunk_heading, token_count, content_hash)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_payload["run_id"],
                    str(chunk["chunk_id"]),
                    str(chunk["document_id"]),
                    str(chunk["url"]),
                    _safe_int(chunk.get("chunk_index")),
                    chunk.get("chunk_heading"),
                    chunk.get("token_count") if isinstance(chunk.get("token_count"), int) else None,
                    str(chunk["content_hash"]),
                ),
            )
        conn.execute("DELETE FROM errors WHERE run_id = ?", (run_payload["run_id"],))
        for item in errors:
            conn.execute(
                """
                INSERT INTO errors (run_id, source_name, url, error, reason, code)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    run_payload["run_id"],
                    item.get("source_name"),
                    item.get("url"),
                    item.get("error"),
                    item.get("reason") or item.get("type"),
                    item.get("code") or item.get("status_code"),
                ),
            )
        for health in source_health:
            conn.execute(
                """
                INSERT OR REPLACE INTO source_health
                (run_id, source_name, url, status, auth_type, auth_policy, auth_ready,
                 discovered_url_count, discovered_at,
                 document_count, failed_count, skipped_count, robots_blocked_count, last_error)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_payload["run_id"],
                    health["source_name"],
                    health["url"],
                    health["status"],
                    health.get("auth_type", "none"),
                    health.get("auth_policy", "none"),
                    int(bool(health.get("auth_ready", True))),
                    _safe_int(health.get("discovered_url_count")),
                    health.get("discovered_at"),
                    _safe_int(health.get("document_count")),
                    _safe_int(health.get("failed_count")),
                    _safe_int(health.get("skipped_count")),
                    _safe_int(health.get("robots_blocked_count")),
                    health.get("last_error"),
                ),
            )


def _index_diff(project_root: Path, payload: dict[str, Any]) -> None:
    paths = project_paths(project_root)
    summary = _dict_value(payload.get("summary"))
    diff_id = _stable_id("diff", str(payload["from_run_id"]), str(payload["to_run_id"]))
    with _index_transaction(paths.index) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO diffs
            (diff_id, from_run_id, to_run_id, generated_at, added_count, removed_count,
             changed_count, pricing_count, api_behavior_count, payload_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                diff_id,
                payload["from_run_id"],
                payload["to_run_id"],
                payload["generated_at"],
                _safe_int(summary.get("added_count")),
                _safe_int(summary.get("removed_count")),
                _safe_int(summary.get("changed_count")),
                _safe_int(summary.get("pricing_change_count")),
                _safe_int(summary.get("likely_api_behavior_change_count")),
                json.dumps(payload, ensure_ascii=False, sort_keys=True),
            ),
        )
        conn.execute(
            "UPDATE runs SET changed_count=?, added_count=?, removed_count=? WHERE run_id=?",
            (
                _safe_int(summary.get("changed_count")),
                _safe_int(summary.get("added_count")),
                _safe_int(summary.get("removed_count")),
                payload["to_run_id"],
            ),
        )


def _index_export(project_root: Path, payload: dict[str, Any]) -> None:
    paths = project_paths(project_root)
    with _index_transaction(paths.index) as conn:
        conn.execute(
            """
            INSERT INTO exports (run_id, target, output_dir, generated_at, artifact_json)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                payload["run_id"],
                payload["target"],
                payload["output_dir"],
                payload["generated_at"],
                json.dumps(payload.get("artifacts", {}), ensure_ascii=False, sort_keys=True),
            ),
        )


def _index_review(project_root: Path, payload: dict[str, Any]) -> None:
    paths = project_paths(project_root)
    summary = _dict_value(payload.get("summary"))
    with _index_transaction(paths.index) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO reviews
            (run_id, generated_at, changed_count, failed_count, payload_json)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                payload["run_id"],
                payload["generated_at"],
                _safe_int(summary.get("changed_count")),
                _safe_int(summary.get("failed_count")),
                json.dumps(payload, ensure_ascii=False, sort_keys=True),
            ),
        )


def _index_release(project_root: Path, payload: dict[str, Any]) -> None:
    paths = project_paths(project_root)
    with _index_transaction(paths.index) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO releases
            (tag, run_id, target, generated_at, release_dir, payload_json)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                payload["tag"],
                payload["run_id"],
                payload["target"],
                payload["generated_at"],
                payload["release_dir"],
                json.dumps(payload, ensure_ascii=False, sort_keys=True),
            ),
        )


def _coerce_sources(value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ProjectError("sources must be a list")
    output: list[dict[str, Any]] = []
    used_names: set[str] = set()
    for item in value:
        if isinstance(item, str):
            name = _unique_name(used_names, _source_name_from_url(item))
            output.append({"name": name, "url": item, "type": "auto"})
            used_names.add(name)
            continue
        if isinstance(item, dict):
            entry = dict(item)
            raw_url = entry.get("url")
            if not isinstance(raw_url, str):
                raise ProjectError("source entries must include a URL")
            raw_name = entry.get("name")
            if raw_name:
                name = _slug(str(raw_name))
            else:
                name = _unique_name(used_names, _source_name_from_url(raw_url))
            entry["name"] = name
            entry.setdefault("type", "auto")
            output.append(entry)
            used_names.add(name)
            continue
        raise ProjectError("sources entries must be URLs or objects")
    return output


def _selected_sources(config: ProjectConfig, names: list[str] | None) -> list[ProjectSource]:
    """Return all sources for ``None``, else the named ones in config order."""
    if names is None:
        return list(config.sources)
    by_name = {source.name: source for source in config.sources}
    wanted = {_slug(name) for name in names}
    unknown = sorted(name for name in names if _slug(name) not in by_name)
    if unknown:
        raise ProjectError(f"Unknown source: {', '.join(unknown)}")
    return [source for source in config.sources if source.name in wanted]


def _carried_source_records(
    project_root: Path,
    config: ProjectConfig,
    selected: list[ProjectSource],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Records and health for configured sources that are not refetched this run."""
    selected_names = {source.name for source in selected}
    carried = [source for source in config.sources if source.name not in selected_names]
    if not carried:
        return [], []
    lock = _read_context_lock(project_paths(project_root).context_lock)
    locked_run_id = lock.get("run_id") if lock else None
    if not locked_run_id:
        raise ProjectError("No locked run to carry sources from. Run `docpull sync` first.")
    if not (project_paths(project_root).runs / str(locked_run_id) / "documents.jsonl").is_file():
        raise ProjectError(
            f"Locked run {locked_run_id} is not on this machine, so the other sources' pages cannot be "
            "kept. Restore it with `docpull install --frozen` or run `docpull sync`."
        )
    missing = _sources_missing_from_run(project_root, carried, str(locked_run_id))
    if missing:
        raise ProjectError(
            f"Locked run {locked_run_id} has no pages for: {', '.join(missing)}. "
            "Run `docpull sync` to fetch every source."
        )
    previous = _read_run_records_for_lock(project_root, str(locked_run_id))
    carried_names = {source.name for source in carried}
    records = [record for record in previous if _record_source_name(record) in carried_names]
    counts = _record_counts_by_source(records)
    health = [
        _source_health(source, status="carried", document_count=counts.get(source.name, 0))
        for source in carried
    ]
    return records, health


def _auth_ref_from_cli(
    *,
    auth_type: str | None,
    env: str | None,
    policy: str,
    header_name: str | None,
) -> ProjectSourceAuth | None:
    if not auth_type:
        if env or header_name:
            raise ProjectError("--auth-env and --auth-header-name require --auth")
        return None
    if not env:
        raise ProjectError("--auth requires --auth-env")
    try:
        return ProjectSourceAuth.model_validate(
            {
                "type": auth_type.replace("-", "_"),
                "env": env,
                "policy": policy,
                "header_name": header_name,
            }
        )
    except ValidationError as err:
        raise ProjectError(f"Invalid source auth: {err}") from err


def _validate_auth_ready(sources: list[ProjectSource]) -> None:
    missing = [source for source in sources if source.auth and not os.environ.get(source.auth.env)]
    if missing:
        names = ", ".join(f"{source.name} ({source.auth.env})" for source in missing if source.auth)
        raise ProjectError(f"Missing source auth environment variable(s): {names}")


def _resolve_source_auth(source: ProjectSource) -> AuthConfig:
    if source.auth is None:
        return AuthConfig()
    value = os.environ.get(source.auth.env)
    if not value:
        raise ProjectError(f"Missing source auth environment variable: {source.auth.env}")
    payload: dict[str, Any] = {"policy": source.auth.policy}
    if source.auth.type == "bearer_env":
        payload.update({"type": AuthType.BEARER, "token": value})
    elif source.auth.type == "basic_env":
        if ":" not in value:
            raise ProjectError(f"{source.auth.env} must contain USER:PASS for basic_env auth")
        username, password = value.split(":", 1)
        payload.update({"type": AuthType.BASIC, "username": username, "password": password})
    elif source.auth.type == "cookie_env":
        payload.update({"type": AuthType.COOKIE, "cookie": value})
    elif source.auth.type == "header_env":
        payload.update(
            {
                "type": AuthType.HEADER,
                "header_name": source.auth.header_name,
                "header_value": value,
            }
        )
    else:
        raise ProjectError(f"Unsupported source auth type: {source.auth.type}")
    try:
        return AuthConfig.model_validate(payload)
    except ValidationError as err:
        raise ProjectError(f"Invalid resolved source auth for {source.name}: {err}") from err


_DOMAIN = re.compile(r"(?i)^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}(?::\d{1,5})?(?:/\S*)?$")
_BARE_DOI = re.compile(r"^10\.\d{4,9}/\S+$")
_OPENAPI_FILE = re.compile(r"(?i)(?:^|[-_.])(?:openapi|swagger)(?:[-_.][\w.-]*)?\.(?:json|ya?ml)$")
_FEED_FILES = {"feed", "rss", "atom", "feed.xml", "rss.xml", "atom.xml", "index.xml", "feed.json"}


def normalize_source_input(value: str) -> tuple[str, str | None]:
    """Rewrite a loose ``docpull add`` input into the form its source type expects.

    Returns the rewritten value and the rule that fired (``None`` when unchanged):
    package registry URLs become ``npm:``/``pypi:``, DOI and arXiv URLs become
    ``doi:``/``arxiv:``, bare DOIs gain ``doi:``, and bare domains (``stripe.com/docs``)
    gain ``https://``. GitHub owners cannot contain dots, so ``a.b/c`` is a domain.
    """
    text = value.strip()
    parsed = urlparse(text)
    host = (parsed.hostname or "").lower().removeprefix("www.")
    parts = [part for part in parsed.path.split("/") if part]
    if parsed.scheme == "https" and host:
        if host == "npmjs.com" and len(parts) >= 2 and parts[0] == "package":
            name = "/".join(parts[1:3]) if parts[1].startswith("@") else parts[1]
            return f"npm:{name}", "npm_url"
        if host == "pypi.org" and len(parts) >= 2 and parts[0] == "project":
            return f"pypi:{parts[1]}", "pypi_url"
        if host in {"doi.org", "dx.doi.org"} and parts and _BARE_DOI.match("/".join(parts)):
            return f"doi:{'/'.join(parts)}", "doi_url"
        if host == "arxiv.org" and len(parts) >= 2 and parts[0] in {"abs", "pdf"}:
            return f"arxiv:{parts[1].removesuffix('.pdf')}", "arxiv_url"
        return text, None
    if parsed.scheme or text.startswith(("/", "./", "../", "~")):
        return text, None
    if _BARE_DOI.match(text):
        return f"doi:{text}", "bare_doi"
    first = text.split("/", 1)[0]
    if (
        "." in first
        and _DOMAIN.match(text)
        and Path(text).suffix.lower()
        not in {".csv", ".tsv", ".db", ".sqlite", ".sqlite3", ".parquet", ".vtt", ".srt", ".json"}
    ):
        return f"https://{text}", "bare_domain"
    return text, None


def _detect_url_type(text: str) -> str | None:
    """Crawl and typed source types recognisable from an https URL path alone."""
    parsed = urlparse(text)
    if parsed.scheme != "https" or not parsed.netloc:
        return None
    last = parsed.path.rstrip("/").rsplit("/", 1)[-1].lower()
    if last.endswith(".pdf"):
        return "pdf"
    if _OPENAPI_FILE.search(last):
        return "openapi"
    if last in _FEED_FILES or last.endswith((".rss", ".atom")):
        return "feed"
    return None


def _resolve_source_input(value: str, *, source_type: str = "auto") -> dict[str, Any]:
    requested_type = _source_type(source_type)
    text, rule = normalize_source_input(value) if requested_type == "auto" else (value.strip(), None)
    inferred_type = _infer_typed_source_type(text)
    if inferred_type is None and requested_type == "auto":
        inferred_type = _detect_url_type(text)
        if inferred_type == "pdf":
            # pdf is a crawl type: keep the URL path, mark it for single-URL fetch.
            spec = _resolve_source_input(text, source_type="pdf")
            return {**spec, "detected": {"type": "pdf", "rule": rule or "url_suffix"}}
    if requested_type in TYPED_PROJECT_SOURCE_TYPES or (
        requested_type == "auto" and inferred_type is not None
    ):
        resolved_type = requested_type if requested_type != "auto" else inferred_type
        return {
            "alias": None,
            "title": None,
            "name": _source_name_from_url(text),
            "url": text,
            "type": resolved_type,
            "discover": False,
            "detected": {"type": resolved_type, "rule": rule or "pattern"}
            if requested_type == "auto"
            else None,
        }
    if requested_type in TYPED_PROJECT_SOURCE_TYPES or (
        requested_type == "auto" and inferred_type is not None
    ):
        resolved_type = requested_type if requested_type != "auto" else inferred_type
        return {
            "alias": None,
            "title": None,
            "name": _source_name_from_url(text),
            "url": text,
            "type": resolved_type,
            "discover": False,
        }
    parsed = urlparse(text)
    if parsed.scheme or parsed.netloc:
        if parsed.scheme != "https" or not parsed.netloc:
            raise ProjectError("Sources must be bundled aliases or absolute https URLs")
        return {
            "alias": None,
            "title": None,
            "name": _source_name_from_url(text),
            "url": text,
            "type": requested_type,
            "discover": False,
        }
    alias = get_context_alias(_slug(text))
    if not alias:
        raise ProjectError(
            f"Unknown context alias: {value}. Use an https URL, owner/repo, npm:NAME, pypi:NAME, "
            "doi:ID, arxiv:ID, rfc:NUMBER, a local file, or a bundled alias (`docpull sources list`)."
        )
    return {
        "alias": alias.name,
        "title": alias.title,
        "name": alias.name,
        "url": alias.url,
        "type": alias.source_type,
        "discover": alias.discover,
    }


SOCIAL_SPEC_PREFIXES = ("hn:", "bsky:", "mastodon:", "reddit:", "x:")


def _infer_typed_source_type(value: str) -> str | None:
    text = value.strip()
    lowered = text.lower()
    parsed = urlparse(text)
    if lowered.startswith(("wiki:", "wikipedia:")):
        return "wiki"
    if lowered.startswith(("npm:", "pypi:")):
        return "package"
    if lowered.startswith(("arxiv:", "doi:", "pmid:")):
        return "paper"
    if lowered.startswith(("rfc:", "ietf:", "w3c:", "whatwg:")):
        return "standards"
    if lowered.startswith(SOCIAL_SPEC_PREFIXES):
        return "social"  # explicit prefix only: a pasted post URL stays a plain page unless --type social
    if parsed.scheme and parsed.netloc:
        if _is_github_repo_url(parsed):
            return "repo"
        if _is_wiki_page_url(parsed):
            return "wiki"
        return None
    suffix = Path(text).suffix.lower()
    if suffix in {".csv", ".tsv", ".db", ".sqlite", ".sqlite3", ".parquet"}:
        return "dataset"
    if suffix in {".vtt", ".srt"}:
        return "transcript"
    if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:@\S+)?", text):
        return "repo"
    return None


def _typed_project_source_spec_allowed(source_type: str, value: str) -> bool:
    text = value.strip()
    lowered = text.lower()
    parsed = urlparse(text)
    is_https = parsed.scheme == "https" and bool(parsed.netloc)
    if source_type in {"openapi", "feed", "transcript"}:
        return is_https or bool(text)
    if source_type == "paper":
        return is_https or lowered.startswith(("arxiv:", "doi:", "pmid:")) or bool(Path(text).suffix)
    if source_type == "repo":
        return _is_github_repo_url(parsed) or bool(
            re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:@\S+)?", text)
        )
    if source_type == "package":
        return lowered.startswith(("npm:", "pypi:"))
    if source_type == "standards":
        return is_https or lowered.startswith(("rfc:", "ietf:", "w3c:", "whatwg:"))
    if source_type == "dataset":
        return not parsed.scheme or (is_https and Path(parsed.path).suffix.lower() in {".json", ".csv"})
    if source_type == "wiki":
        return _is_wiki_page_url(parsed) or lowered.startswith(("wiki:", "wikipedia:"))
    if source_type in {"brand", "product", "styleguide", "visual", "policy", "relationship"}:
        return is_https or bool(re.fullmatch(r"[A-Za-z0-9.-]+\.[A-Za-z]{2,}", text))
    if source_type == "social":
        from .context_packs.common import ContextPackError
        from .context_packs.social import parse_social_spec

        try:
            parse_social_spec(text)
        except ContextPackError:
            return False
        return True
    return False


def _is_github_repo_url(parsed: Any) -> bool:
    if parsed.scheme != "https" or parsed.netloc.lower() not in {"github.com", "www.github.com"}:
        return False
    parts = [part for part in parsed.path.split("/") if part]
    return len(parts) >= 2


def _is_wiki_page_url(parsed: Any) -> bool:
    if parsed.scheme != "https" or not parsed.netloc:
        return False
    host = parsed.netloc.lower()
    if not (
        host == "www.mediawiki.org"
        or host == "mediawiki.org"
        or host.endswith(".wikipedia.org")
        or host.endswith(".wikimedia.org")
        or host.endswith(".wiktionary.org")
        or host.endswith(".wikibooks.org")
        or host.endswith(".wikiquote.org")
        or host.endswith(".wikivoyage.org")
        or host.endswith(".wikiversity.org")
        or host.endswith(".wikisource.org")
        or host.endswith(".wikinews.org")
    ):
        return False
    return bool(re.match(r"^/(wiki|w/rest\.php/v1/page)/", parsed.path))


def _context_dependency_payload(source: ProjectSource) -> dict[str, Any]:
    alias = context_alias_for_url(source.url)
    payload = {
        "name": source.name,
        "url": source.url,
        "type": source.type,
        "discover": source.discover,
        "discovered_urls": list(source.discovered_urls),
        "discovered_at": source.discovered_at,
        "auth": _source_auth_public_payload(source),
    }
    fetch_options = _source_fetch_options(source)
    if fetch_options:
        payload["fetch"] = fetch_options
    if source.search is not None:
        payload["search"] = source.search.model_dump(mode="json")
    if alias:
        payload["alias"] = alias.name
        payload["alias_title"] = alias.title
        payload["alias_homepage"] = alias.homepage
    return payload


_SOURCE_FETCH_OPTION_FIELDS = (
    "single",
    "max_pages",
    "remote_documents",
    "remote_document_backend",
    "render",
    "languages",
    "version_pattern",
    "version_inference",
    "fetch_backend",
)


def _fetch_option_default(field: str, value: Any) -> bool:
    """True for a non-None default that must stay out of locks and docpull.yaml."""
    return field == "version_inference" and value == "auto"


def _source_fetch_options(source: ProjectSource) -> dict[str, Any]:
    """Explicit per-source fetch options; omitted when unset so older locks stay valid."""
    return {
        field: getattr(source, field)
        for field in _SOURCE_FETCH_OPTION_FIELDS
        if getattr(source, field) not in (None, [])
        and not _fetch_option_default(field, getattr(source, field))
    }


def _content_hash_summary(records: list[dict[str, Any]]) -> dict[str, Any]:
    hashes = sorted(str(record.get("content_hash")) for record in records if record.get("content_hash"))
    digest = hashlib.sha256("\n".join(hashes).encode("utf-8")).hexdigest() if hashes else None
    return {
        "algorithm": "sha256",
        "hash": digest,
        "record_count": len(records),
        "content_hash_count": len(hashes),
    }


def _read_run_records_for_lock(project_root: Path, run_id: str | None) -> list[dict[str, Any]]:
    if not run_id:
        return []
    paths = project_paths(project_root)
    try:
        _selected_run_id, run_dir = _run_dir_for_id(paths, run_id)
    except ProjectError as err:
        logger.warning("Ignoring lock run id %r: %s", run_id, err)
        return []
    records_path = run_dir / "documents.jsonl"
    return _read_jsonl(records_path) if records_path.exists() else []


def _write_context_lock(
    *,
    project_root: Path,
    config: ProjectConfig,
    run_id: str | None,
    records: list[dict[str, Any]] | None = None,
    export: dict[str, Any] | None = None,
    vectors_status: dict[str, Any] | None = None,
    embedding_model: str | None = None,
    save_config: bool = False,
) -> dict[str, Any]:
    """Write the context lock, and ``config`` to docpull.yaml when ``save_config`` is set.

    Passing ``vectors_status`` (a dict to fill) opts this write into building the
    embedding sidecar; the lock gains ``vectors`` only when one was built.
    """
    from . import __version__

    paths = ensure_project_dirs(project_root)
    previous = _read_context_lock(paths.context_lock)
    current_records = records if records is not None else _read_run_records_for_lock(project_root, run_id)
    exports: list[dict[str, Any]] = []
    if isinstance(previous, dict) and isinstance(previous.get("exports"), list):
        exports = [item for item in previous["exports"] if isinstance(item, dict)]
    if export:
        exports = [
            item
            for item in exports
            if item.get("target") != export.get("target") or item.get("run_id") != export.get("run_id")
        ]
        exports.append(export)
        exports.sort(key=lambda item: (str(item.get("target") or ""), str(item.get("run_id") or "")))
    source_urls: list[str] = []
    source_specs: list[str] = []
    for source in config.sources:
        source_specs.append(source.url)
        parsed = urlparse(source.url)
        if parsed.scheme == "https" and parsed.netloc:
            source_urls.append(source.url)
            source_urls.extend(source.discovered_urls)
    payload: dict[str, Any] = {
        "schema_version": PROJECT_SCHEMA_VERSION,
        "generated_at": utc_now_iso(),
        "docpull_version": __version__,
        "project": config.name,
        "run_id": run_id,
        "sources": [_context_dependency_payload(source) for source in config.sources],
        "source_urls": _unique_urls(source_urls),
        "source_specs": _unique_urls(source_specs),
        "content_hashes": sorted(
            str(record.get("content_hash")) for record in current_records if record.get("content_hash")
        ),
        "content_hash_summary": _content_hash_summary(current_records),
        "exports": exports,
    }
    if export and run_id and previous:
        # An export leaves the pin alone. docpull.yaml may have gained sources since
        # the pinned run, and that run has no pages for them.
        pinned = ("sources", "source_urls", "source_specs", "content_hashes", "content_hash_summary")
        payload.update({key: previous[key] for key in pinned if key in previous})
    if run_id:
        if previous and previous.get("run_id") == run_id and previous.get("artifact"):
            payload["artifact"] = previous["artifact"]
        else:
            _, run_dir = _run_dir_for_id(paths, run_id)
            if (run_dir / "run.json").is_file():
                try:
                    payload["artifact"] = create_run_artifact(run_dir, paths.state / "artifacts")
                except (FrozenArtifactError, OSError) as err:
                    raise ProjectError(str(err)) from err
    if payload.get("artifact") and vectors_status is not None:
        from .context_query import build_vector_sidecar

        built = build_vector_sidecar(paths.state, payload, embedding_model)
        vectors_status.update(built)
        if built.get("status") == "built":
            payload["vectors"] = built["lock"]
        else:
            logger.warning("%s", built.get("warning"))
    elif (
        previous
        and previous.get("vectors")
        and previous.get("run_id") == run_id
        and previous.get("artifact") == payload.get("artifact")
    ):
        # Rewrites of the same pinned run (exports) keep its sidecar pin.
        payload["vectors"] = previous["vectors"]
    payload["lock_hash"] = _context_lock_hash(payload)
    _write_json(paths.context_lock, payload)
    if save_config:
        # Right after the lock, once everything that can be slow or fail is done. Were this
        # write to fail, the same command run again would still finish the job.
        save_project_config(project_root, config)
    if payload.get("artifact"):
        from .context_query import build_query_index

        build_query_index(paths.state, payload)
    return payload


def _context_lock_hash(payload: dict[str, Any]) -> str:
    lock_hash_payload = dict(payload)
    lock_hash_payload.pop("generated_at", None)
    lock_hash_payload.pop("docpull_version", None)
    lock_hash_payload.pop("lock_hash", None)
    return hashlib.sha256(
        json.dumps(lock_hash_payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def _read_context_lock(path: Path) -> dict[str, Any] | None:
    value = _read_json(path, default=None)
    return value if isinstance(value, dict) else None


SUPPORTED_LOCK_SCHEMA_VERSIONS = (1,)


def _validate_context_lock(config: ProjectConfig, lock: dict[str, Any]) -> None:
    version = lock.get("schema_version")
    if version is None:
        raise ProjectError("Context lockfile has no schema_version; regenerate it with `docpull sync`")
    if version not in SUPPORTED_LOCK_SCHEMA_VERSIONS:
        raise ProjectError(
            f"Context lockfile schema_version {version!r} is not supported by this DocPull "
            f"(supported: {', '.join(map(str, SUPPORTED_LOCK_SCHEMA_VERSIONS))}); upgrade DocPull"
        )
    locked_sources = lock.get("sources")
    if not isinstance(locked_sources, list):
        raise ProjectError("Invalid context lockfile: sources must be a list")
    current = []
    for source in config.sources:
        alias = context_alias_for_url(source.url)
        current.append(
            {
                "name": source.name,
                "url": source.url,
                "type": source.type,
                "discover": source.discover,
                "discovered_urls": list(source.discovered_urls),
                "alias": alias.name if alias else None,
                "fetch": _source_fetch_options(source) or None,
            }
        )
    locked = [
        {
            "name": str(item.get("name")),
            "url": str(item.get("url")),
            "type": str(item.get("type")),
            "discover": bool(item.get("discover")),
            "discovered_urls": list(item.get("discovered_urls") or []),
            "alias": item.get("alias"),
            "fetch": item.get("fetch") or None,
        }
        for item in locked_sources
        if isinstance(item, dict)
    ]
    for item in locked:
        alias_name = item.get("alias")
        if alias_name and get_context_alias(str(alias_name)) is None:
            if not item.get("url") or item["url"] == "None":
                raise ProjectError(
                    f"Context lockfile references unknown alias {alias_name!r} and records no URL; "
                    "replace the source with an explicit URL (`docpull add URL`) and run `docpull sync`"
                )
            # The alias was retired from this DocPull version; the lock still records the
            # resolved URL and discovery, which is all restoring the pin needs.
            logger.warning(
                "Context lockfile alias %r is unknown to this DocPull version; using locked URL %s",
                alias_name,
                item["url"],
            )
            item["alias"] = None
    if current != locked:
        raise ProjectError(
            "docpull.yaml diverges from .docpull/context.lock.json; run `docpull sync` "
            "or update dependencies intentionally"
        )


def _context_lock_status(project_root: Path, config: ProjectConfig, lock: dict[str, Any] | None) -> str:
    if not lock:
        return "missing"
    try:
        _validate_context_lock(config, lock)
    except ProjectError:
        return "drifted"
    run_id = str(lock.get("run_id") or "")
    # DocPull 6.0 to 6.8 could pin a one-source run. Without the run here there is nothing to check.
    if (
        run_id
        and (project_paths(project_root).runs / run_id / "documents.jsonl").is_file()
        and _sources_missing_from_run(project_root, config.sources, run_id)
    ):
        return "drifted"
    return "locked"


def _source_public_payload(source: ProjectSource) -> dict[str, Any]:
    payload = source.model_dump(mode="json", exclude={"auth"})
    payload["auth"] = _source_auth_public_payload(source)
    alias = context_alias_for_url(source.url)
    if alias:
        payload["alias"] = alias.name
        payload["alias_title"] = alias.title
    return payload


def _source_auth_public_payload(source: ProjectSource) -> dict[str, Any]:
    return {
        "source_name": source.name,
        "type": _source_auth_type(source),
        "policy": source.auth.policy if source.auth else "none",
        "ready": _source_auth_ready(source),
        "credential": "[env]" if source.auth else None,
    }


def _source_auth_type(source: ProjectSource) -> str:
    return source.auth.type if source.auth else "none"


def _source_auth_ready(source: ProjectSource) -> bool:
    return bool(source.auth is None or os.environ.get(source.auth.env))


def _normalize_project_record(record: dict[str, Any], source: ProjectSource) -> dict[str, Any]:
    normalized = dict(record)
    metadata = dict(_dict_value(normalized.get("metadata")))
    metadata["docpull_project_source"] = source.name
    metadata["docpull_source_type"] = source.type
    if source.version_inference == "off" and metadata.get("version_source") in ("url", "meta"):
        metadata.pop("version", None)
        metadata.pop("version_source", None)
        metadata.pop("version_rule", None)
    if source.version_pattern and metadata.get("version_source") != "declared":
        match = re.search(source.version_pattern, urlparse(str(normalized.get("url") or "")).path)
        if match and match.group(1):
            metadata["version"], metadata["version_source"] = match.group(1), "pattern"
            metadata.pop("version_rule", None)
    normalized["metadata"] = metadata
    normalized["title"] = _clean_title(str(normalized.get("title") or normalized.get("url") or ""))
    normalized["canonical_url"] = _canonical_url(
        str(
            metadata.get("canonical_url")
            or metadata.get("canonical")
            or normalized.get("canonical_url")
            or normalized.get("url")
            or ""
        )
    )
    normalized.setdefault("license_hint", metadata.get("license_hint"))
    normalized.setdefault("source_type", None if source.type == "auto" else source.type)
    if not normalized.get("document_id"):
        normalized["document_id"] = _stable_id(
            "doc",
            str(normalized.get("url") or ""),
            str(normalized.get("content_hash") or ""),
        )
    if not normalized.get("content_hash"):
        normalized["content_hash"] = _sha256(str(normalized.get("content") or ""))
    return normalized


def _dedupe_project_records(
    records: list[dict[str, Any]],
    *,
    config: ProjectConfig,
) -> list[dict[str, Any]]:
    source_hosts = {source.name: (urlparse(source.url).hostname or "").lower() for source in config.sources}
    seen: dict[str, int] = {}
    output: list[dict[str, Any]] = []
    for record in records:
        keys = _record_dedupe_keys(record)
        existing_index = next((seen[key] for key in keys if key in seen), None)
        if existing_index is None:
            output.append(record)
            current_index = len(output) - 1
            for key in keys:
                seen[key] = current_index
            continue

        existing = output[existing_index]
        if _record_quality_score(record, source_hosts) > _record_quality_score(existing, source_hosts):
            output[existing_index] = record
            for key in _record_dedupe_keys(existing):
                if seen.get(key) == existing_index:
                    del seen[key]
            for key in keys:
                seen[key] = existing_index
    return output


def _record_dedupe_keys(record: dict[str, Any]) -> list[str]:
    source_name = _record_source_name(record)
    title = _clean_title(str(record.get("title") or ""))
    keys: list[str] = []
    raw_url = str(record.get("url") or "")
    # Typed packs address several records inside one page with fragments
    # (``...#version-2``, ``...#get-/users``); those stay distinct records, and
    # true duplicates still meet on the content hash key below.
    fragment = urlparse(raw_url).fragment
    canonical = _canonical_url(str(record.get("canonical_url") or ""))
    if canonical and not fragment:
        keys.append(f"canonical:{canonical}")
    url = _canonical_url(raw_url)
    if url:
        keys.append(f"url:{url}#{fragment}" if fragment else f"url:{url}")
    content_hash = str(record.get("content_hash") or "")
    if content_hash:
        keys.append(f"hash:{content_hash}")
    fingerprint = _content_fingerprint(str(record.get("content") or ""))
    if source_name and title and fingerprint:
        keys.append(f"fingerprint:{source_name}:{title.lower()}:{fingerprint}")
    return keys


def _record_quality_score(record: dict[str, Any], source_hosts: dict[str, str]) -> tuple[int, int, int]:
    source_name = _record_source_name(record)
    source_host = source_hosts.get(source_name, "")
    url_host = (urlparse(str(record.get("url") or "")).hostname or "").lower()
    canonical_host = (urlparse(str(record.get("canonical_url") or "")).hostname or "").lower()
    host_score = int(bool(source_host and url_host == source_host)) + int(
        bool(source_host and canonical_host == source_host)
    )
    content_length = len(str(record.get("content") or ""))
    title_length = len(str(record.get("title") or ""))
    return (host_score, content_length, title_length)


def _record_counts_by_source(records: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for record in records:
        source_name = _record_source_name(record)
        if source_name:
            counts[source_name] = counts.get(source_name, 0) + 1
    return counts


def _record_source_name(record: dict[str, Any]) -> str:
    metadata = _dict_value(record.get("metadata"))
    return str(metadata.get("docpull_project_source") or "")


def _clean_title(value: str) -> str:
    without_comments = re.sub(r"<!--.*?-->", "", html.unescape(value), flags=re.DOTALL)
    return re.sub(r"\s+", " ", without_comments).strip()


def _canonical_url(value: str) -> str:
    raw = value.strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    if not parsed.scheme or not parsed.netloc:
        return raw
    path = parsed.path or "/"
    if path != "/":
        path = path.rstrip("/")
    return parsed._replace(
        scheme=parsed.scheme.lower(),
        netloc=parsed.netloc.lower(),
        path=path,
        params="",
        fragment="",
    ).geturl()


def _content_fingerprint(content: str) -> str:
    text = html.unescape(content).lower()
    text = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)
    text = re.sub(r"https?://[^\s)>\]\"']+", "<url>", text)
    text = re.sub(r"\s+", " ", text).strip()
    return _sha256(text) if text else ""


def _write_run_sources(run_dir: Path, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    sources_dir = run_dir / "sources"
    sources_dir.mkdir(parents=True, exist_ok=True)
    source_entries: list[dict[str, Any]] = []
    for index, record in enumerate(records, start=1):
        source_path = sources_dir / f"{index:03d}.md"
        content = str(record.get("content") or "")
        source_path.write_text(content, encoding="utf-8")
        rel_path = source_path.relative_to(run_dir).as_posix()
        record["text_path"] = rel_path
        source_entries.append(
            {
                "index": index,
                "url": record.get("url"),
                "title": record.get("title") or record.get("url"),
                "path": rel_path,
                "source_name": (
                    record.get("metadata", {}).get("docpull_project_source")
                    if isinstance(record.get("metadata"), dict)
                    else None
                ),
            }
        )
    return source_entries


def _build_chunks(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    counter = TokenCounter()
    chunks: list[dict[str, Any]] = []
    for record in records:
        content = str(record.get("content") or "")
        if not content.strip():
            continue
        document_id = str(
            record.get("document_id") or _stable_id("doc", str(record.get("url") or ""), content)
        )
        markdown_chunks = chunk_markdown(content, max_tokens=DEFAULT_CHUNK_TOKENS, counter=counter)
        if not markdown_chunks:
            markdown_chunks = []
        for index, chunk in enumerate(markdown_chunks):
            chunk_hash = _sha256(chunk.text)
            chunk_id = _stable_id("chunk", document_id, str(index), chunk_hash)
            chunks.append(
                {
                    "schema_version": PROJECT_SCHEMA_VERSION,
                    "chunk_id": chunk_id,
                    "document_id": document_id,
                    "url": record.get("url"),
                    "title": record.get("title"),
                    "content": chunk.text,
                    "content_hash": chunk_hash,
                    "source_content_hash": record.get("content_hash"),
                    "chunk_index": chunk.index,
                    "chunk_heading": chunk.heading,
                    "token_count": chunk.token_count,
                    "source_name": (
                        record.get("metadata", {}).get("docpull_project_source")
                        if isinstance(record.get("metadata"), dict)
                        else None
                    ),
                }
            )
    return chunks


def _run_manifest(
    *,
    config: ProjectConfig,
    run_id: str,
    status: str,
    records: list[dict[str, Any]],
    chunks: list[dict[str, Any]],
    source_entries: list[dict[str, Any]],
    started_at: str,
    finished_at: str,
    update_discovery: bool,
) -> dict[str, Any]:
    return {
        "schema_version": PROJECT_SCHEMA_VERSION,
        "generated_at": finished_at,
        "project": config.name,
        "run_id": run_id,
        "status": status,
        "started_at": started_at,
        "finished_at": finished_at,
        "update_discovery": update_discovery,
        "sources": [_source_public_payload(source) for source in config.sources],
        "document_count": len(records),
        "chunk_count": len(chunks),
        "records": [
            {
                "document_id": record.get("document_id"),
                "url": record.get("url"),
                "canonical_url": record.get("canonical_url"),
                "title": record.get("title"),
                "content_hash": record.get("content_hash"),
                "source_type": record.get("source_type"),
                "license_hint": record.get("license_hint"),
                "output_path": entry.get("path") if index < len(source_entries) else None,
            }
            for index, (record, entry) in enumerate(zip(records, source_entries, strict=False))
        ],
    }


def _corpus_manifest(
    manifest: dict[str, Any],
    records: list[dict[str, Any]],
    source_entries: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "generated_at": manifest["generated_at"],
        "output_format": "ndjson",
        "run": {
            "project": manifest["project"],
            "run_id": manifest["run_id"],
            "status": manifest["status"],
        },
        "document_count": len({str(record.get("document_id")) for record in records}),
        "record_count": len(records),
        "chunk_count": 0,
        "records": [
            {
                "document_id": record.get("document_id"),
                "url": record.get("url"),
                "canonical_url": record.get("canonical_url"),
                "title": record.get("title"),
                "content_hash": record.get("content_hash"),
                "source_type": record.get("source_type"),
                "license_hint": record.get("license_hint"),
                "output_path": source_entries[index].get("path") if index < len(source_entries) else None,
            }
            for index, record in enumerate(records)
        ],
    }


def _local_pack(
    config: ProjectConfig,
    records: list[dict[str, Any]],
    source_entries: list[dict[str, Any]],
) -> dict[str, Any]:
    include_domains = sorted(
        {
            urlparse(str(source.url)).hostname or ""
            for source in config.sources
            if urlparse(str(source.url)).hostname
        }
    )
    return {
        "schema_version": PROJECT_SCHEMA_VERSION,
        "provider": "local",
        "workflow": "project-sync",
        "objective": f"Persistent DocPull project: {config.name}",
        "request_options": {
            "source_policy": {
                "include_domains": include_domains,
                "robots": config.policy.robots,
            }
        },
        "record_count": len(records),
        "extract_error_count": 0,
        "sources": source_entries,
        "artifacts": {
            "documents_ndjson": "documents.ndjson",
            "corpus_manifest": "corpus.manifest.json",
            "sources": "sources.md",
            "project_manifest": "manifest.json",
            "chunks": "chunks.jsonl",
            "accounting": "accounting.json",
        },
    }


def _run_accounting(config: ProjectConfig, stats: dict[str, int]) -> dict[str, Any]:
    spend = current_spend()
    accounting = RunAccounting(
        budget_limit_usd=config.budget.maximum_paid_cost_usd,
        estimated_paid_cost_usd=spend.usd,
        paid_request_count=spend.calls,
        http_request_count=_safe_int(stats.get("http_request_count")),
        cache_hit_count=0,
        command="project sync",
    )
    return accounting.to_dict()


def _source_health(
    source: ProjectSource,
    *,
    status: str,
    document_count: int = 0,
    failed_count: int = 0,
    skipped_count: int = 0,
    robots_blocked_count: int = 0,
    last_error: str | None = None,
    js_required_count: int = 0,
    language_filtered_count: int = 0,
    signals: dict[str, Any] | None = None,
    soft_404_count: int = 0,
) -> dict[str, Any]:
    extra: dict[str, Any] = {}
    signals = signals or {}
    # Site discovery facts for ``docpull readiness``; unknown values stay out.
    for key in ("sitemap_found", "llms_txt", "ai_catalog"):
        if isinstance(signals.get(key), bool):
            extra[key] = signals[key]
    if soft_404_count or signals.get("soft_404_checked") is True:
        extra["soft_404_count"] = soft_404_count
    if js_required_count:
        # Pages that need a browser: set ``render: fallback`` on the source to render them.
        extra["js_required_count"] = js_required_count
    if language_filtered_count:
        extra["language_filtered_count"] = language_filtered_count
    return {
        "source_name": source.name,
        "url": source.url,
        "source_type": source.type,
        "status": status,
        "auth_type": _source_auth_type(source),
        "auth_policy": source.auth.policy if source.auth else "none",
        "auth_ready": _source_auth_ready(source),
        "discovered_url_count": len(source.discovered_urls),
        "discovered_at": source.discovered_at,
        "document_count": document_count,
        "failed_count": failed_count,
        "skipped_count": skipped_count,
        "robots_blocked_count": robots_blocked_count,
        "last_error": last_error,
        **extra,
    }


def _filter_languages(
    source: ProjectSource, records: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if not source.languages:
        return records, []
    from .metadata_extractor import language_matches

    kept: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for record in records:
        metadata = record.get("metadata")
        language = metadata.get("language") if isinstance(metadata, dict) else None
        if language_matches(language if isinstance(language, str) else None, source.languages):
            kept.append(record)
        else:
            skipped.append(
                {
                    "source_name": source.name,
                    "url": str(record.get("url") or ""),
                    "reason": f"language_filtered:{language}",
                    "type": "language_filtered",
                }
            )
    return kept, skipped


def _sources_markdown(source_entries: list[dict[str, Any]]) -> str:
    lines = ["# Sources", ""]
    if not source_entries:
        lines.append("_No sources fetched._")
    for source in source_entries:
        lines.append(f"- [{source.get('title') or source.get('url')}]({source.get('url')})")
        lines.append(f"  - Path: `{source.get('path')}`")
        if source.get("source_name"):
            lines.append(f"  - Project source: `{source.get('source_name')}`")
    return "\n".join(lines).rstrip() + "\n"


def _likely_api_behavior_changes(
    diff_payload: dict[str, Any],
    old_records: dict[str, dict[str, Any]],
    new_records: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    candidates = set(diff_payload.get("changed_urls", [])) | set(diff_payload.get("added_urls", []))
    output: list[dict[str, Any]] = []
    for url in sorted(candidates):
        old = old_records.get(url, {})
        new = new_records.get(url, {})
        text = f"{url}\n{new.get('title') or ''}\n{new.get('content') or ''}".lower()
        signals = [
            signal
            for signal in (
                "api",
                "sdk",
                "openapi",
                "webhook",
                "required",
                "deprecated",
                "parameter",
                "field",
                "retry",
                "auth",
                "rate limit",
            )
            if signal in text
        ]
        if signals:
            output.append(
                {
                    "url": url,
                    "title": new.get("title") or old.get("title"),
                    "signals": signals[:6],
                    "old_hash": old.get("content_hash"),
                    "new_hash": new.get("content_hash"),
                }
            )
    return output


def _pricing_changes(
    diff_payload: dict[str, Any],
    old_records: dict[str, dict[str, Any]],
    new_records: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    candidates = (
        set(diff_payload.get("changed_urls", []))
        | set(diff_payload.get("added_urls", []))
        | set(diff_payload.get("removed_urls", []))
    )
    output: list[dict[str, Any]] = []
    for url in sorted(candidates):
        record = new_records.get(url) or old_records.get(url) or {}
        text = f"{url}\n{record.get('title') or ''}\n{record.get('content') or ''}".lower()
        signals = [
            signal for signal in ("pricing", "price", "billing", "plan", "fee", "usage") if signal in text
        ]
        if signals:
            output.append(
                {
                    "url": url,
                    "title": record.get("title"),
                    "signals": signals[:6],
                    "content_hash": record.get("content_hash"),
                }
            )
    return output


def _source_health_delta(new_health: dict[str, Any], old_health: dict[str, Any]) -> list[dict[str, Any]]:
    old_by_name = {
        str(item.get("source_name")): item
        for item in old_health.get("sources", [])
        if isinstance(item, dict) and item.get("source_name")
    }
    deltas: list[dict[str, Any]] = []
    for item in new_health.get("sources", []):
        if not isinstance(item, dict) or not item.get("source_name"):
            continue
        name = str(item["source_name"])
        old = old_by_name.get(name, {})
        if not old:
            deltas.append({"source_name": name, "change": "added", "new_status": item.get("status")})
            continue
        fields = {}
        for key in (
            "status",
            "discovered_url_count",
            "discovered_at",
            "document_count",
            "failed_count",
            "skipped_count",
            "robots_blocked_count",
        ):
            if old.get(key) != item.get(key):
                fields[key] = {"old": old.get(key), "new": item.get(key)}
        if fields:
            deltas.append({"source_name": name, "change": "changed", "fields": fields})
    return deltas


def _semantic_diff(
    diff_payload: dict[str, Any],
    *,
    config: ProjectConfig,
    mode: SemanticMode,
    client: SemanticClient | None,
    likely_api: list[dict[str, Any]] | None = None,
    pricing: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    effective_mode = mode if mode != "auto" else config.refresh.semantic_diff
    model = os.environ.get(SEMANTIC_MODEL_ENV)
    local = _local_semantic_summary(diff_payload, likely_api or [], pricing or [])
    if effective_mode == "off":
        return _semantic_skipped("semantic diff disabled", model=model)
    if effective_mode == "local":
        return {
            "schema_version": PROJECT_SCHEMA_VERSION,
            "skipped": False,
            "skip_reason": None,
            "model": None,
            "tier": "local",
            "summary": local,
        }
    if mode == "auto" and effective_mode == "auto":
        enabled = os.environ.get(SEMANTIC_ENABLE_ENV) == "1"
        if not (enabled and model and os.environ.get(ANTHROPIC_API_KEY_ENV)):
            # The model tier stays opt-in; the offline summary rides along.
            return {
                **_semantic_skipped(
                    "semantic diff auto skipped; set BYOK semantic model to enable",
                    model=model,
                ),
                "local_summary": local,
            }
    resolved_client = client
    resolved_model = model or DEFAULT_ANTHROPIC_MODEL
    if resolved_client is None:
        api_key = os.environ.get(ANTHROPIC_API_KEY_ENV)
        if not api_key:
            return _semantic_skipped(f"{ANTHROPIC_API_KEY_ENV} not set", model=resolved_model)
        resolved_client = _AnthropicMessagesClient(api_key=api_key, model=resolved_model, max_tokens=700)
    prompt = _semantic_prompt(diff_payload)
    try:
        text = resolved_client(prompt)
    except _JudgeTransportError as err:
        return _semantic_skipped(f"semantic transport error: {err}", model=resolved_model)
    parsed = _parse_json_object(text)
    if parsed is None:
        return _semantic_skipped("semantic provider returned non-JSON response", model=resolved_model)
    return {
        "schema_version": PROJECT_SCHEMA_VERSION,
        "skipped": False,
        "skip_reason": None,
        "model": resolved_model,
        "summary": parsed,
    }


_LOCAL_CATEGORY_LABELS = {
    "breaking_change_candidate": "possible breaking change",
    "deprecation_candidate": "deprecation",
    "new_feature_candidate": "new feature",
    "removed_section": "removed page",
    "auth_security_change": "auth or security change",
    "pricing_or_limit_change": "pricing or limit change",
}


def _local_semantic_summary(
    diff_payload: dict[str, Any],
    likely_api: list[dict[str, Any]],
    pricing: list[dict[str, Any]],
) -> dict[str, Any]:
    """Offline summary in the same shape as the model tier: summary, changes, risks."""
    semantic = diff_payload.get("semantic_diff")
    categories = semantic.get("categories") if isinstance(semantic, dict) else None
    categories = categories if isinstance(categories, dict) else {}
    changes: list[str] = []
    for key, label in _LOCAL_CATEGORY_LABELS.items():
        for item in categories.get(key) or []:
            if isinstance(item, dict) and item.get("url"):
                changes.append(f"{label}: {item['url']}")
    for item in likely_api:
        url = item.get("url")
        if url and not any(str(url) in change for change in changes):
            changes.append(f"API behavior: {url}")
    risks = [
        line
        for line in changes
        if line.startswith(("possible breaking change", "auth or security", "removed page", "pricing"))
    ]
    added = len(diff_payload.get("added_urls") or [])
    removed = len(diff_payload.get("removed_urls") or [])
    changed = len(diff_payload.get("changed_urls") or [])
    summary = f"{changed} changed, {added} added, {removed} removed pages"
    if risks:
        summary += f"; {len(risks)} need review"
    if pricing:
        summary += f"; {len(pricing)} pricing signals"
    return {"summary": summary, "likely_behavior_changes": changes[:50], "risks": risks[:50]}


def _semantic_skipped(reason: str, *, model: str | None) -> dict[str, Any]:
    return {
        "schema_version": PROJECT_SCHEMA_VERSION,
        "skipped": True,
        "skip_reason": reason,
        "model": model,
        "summary": None,
    }


def _semantic_prompt(diff_payload: dict[str, Any]) -> str:
    details = diff_payload.get("changed_details")
    if not isinstance(details, list):
        details = []
    compact = [
        {
            "url": item.get("url"),
            "content_changed": item.get("content_changed"),
            "title_changed": item.get("title_changed"),
            "old_titles": item.get("old_titles"),
            "new_titles": item.get("new_titles"),
        }
        for item in details[:25]
        if isinstance(item, dict)
    ]
    return (
        "Summarize likely documentation behavior changes from this DocPull hash diff. "
        "Return only JSON with keys: summary, likely_behavior_changes, risks.\n\n"
        + json.dumps(
            {
                "added_urls": diff_payload.get("added_urls", [])[:25],
                "removed_urls": diff_payload.get("removed_urls", [])[:25],
                "changed_details": compact,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
    )


def _parse_json_object(text: str) -> dict[str, Any] | None:
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        value = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def _project_diff_markdown(payload: dict[str, Any]) -> str:
    lines = [
        _diff_markdown(payload),
        "## Project Signals",
        "",
        f"- Likely API behavior changes: {payload['summary']['likely_api_behavior_change_count']}",
        f"- Pricing changes: {payload['summary']['pricing_change_count']}",
    ]
    semantic = payload.get("semantic")
    if isinstance(semantic, dict):
        lines.extend(["", "## Semantic Summary", ""])
        if semantic.get("skipped"):
            lines.append(f"Skipped: {semantic.get('skip_reason')}")
            if isinstance(semantic.get("local_summary"), dict):
                lines.extend(["", "Local summary:", ""])
                lines.append(json.dumps(semantic["local_summary"], indent=2, ensure_ascii=False))
        else:
            lines.append(json.dumps(semantic.get("summary"), indent=2, ensure_ascii=False))
    return "\n".join(lines).rstrip() + "\n"


def _project_review_markdown(payload: dict[str, Any]) -> str:
    summary = _dict_value(payload.get("summary"))
    lines = [
        f"# Project Review: {payload.get('run_id')}",
        "",
        f"- Documents: {summary.get('document_count', 0)}",
        f"- Chunks: {summary.get('chunk_count', 0)}",
        f"- Changed: {summary.get('changed_count', 0)}",
        f"- Added: {summary.get('added_count', 0)}",
        f"- Removed: {summary.get('removed_count', 0)}",
        f"- Failed URLs: {summary.get('failed_count', 0)}",
        f"- Robots blocked: {summary.get('robots_blocked', 0)}",
        f"- Likely API behavior changes: {summary.get('likely_api_behavior_change_count', 0)}",
        f"- Pricing changes: {summary.get('pricing_change_count', 0)}",
        "",
        "## Source Health",
        "",
    ]
    sources = payload.get("sources")
    if isinstance(sources, list) and sources:
        for source in sources:
            if isinstance(source, dict):
                lines.append(
                    f"- `{source.get('source_name')}`: {source.get('status')} "
                    f"docs={source.get('document_count', 0)} failed={source.get('failed_count', 0)} "
                    f"auth={source.get('auth_type', 'none')} ready={source.get('auth_ready', True)}"
                )
    else:
        lines.append("_No source health recorded._")
    errors = payload.get("errors")
    lines.extend(["", "## Errors", ""])
    if isinstance(errors, list) and errors:
        for error in errors[:20]:
            if isinstance(error, dict):
                lines.append(f"- {error.get('url') or error.get('source_name')}: {error.get('error')}")
    else:
        lines.append("_No errors recorded._")
    return "\n".join(lines).rstrip() + "\n"


def _print_claim_diff(console: Console, claims: dict[str, Any]) -> None:
    summary = _dict_value(claims.get("summary"))
    console.print("")
    console.print(
        f"[bold]Claims: {claims.get('level')}[/bold] "
        f"changed={summary.get('changed', 0)} validity={summary.get('validity_changed', 0)} "
        f"added={summary.get('added', 0)} removed={summary.get('removed', 0)} "
        f"patch-only pages={summary.get('patch_only_urls', 0)}"
    )
    for item in list(claims.get("changed") or [])[:10]:
        old, new = item["old"], item["new"]
        unit = f" {new['unit']}" if new.get("unit") else ""
        console.print(
            f"~ {escape(str(new['entity']))} / {escape(str(new['attribute']))}: "
            f"{escape(str(old['value']))} -> {escape(str(new['value']))}{escape(unit)}  "
            f"{_display_url_path(new['url'])}"
        )
    for item in list(claims.get("removed") or [])[:5]:
        console.print(
            f"- {escape(str(item['entity']))} / {escape(str(item['attribute']))} = "
            f"{escape(str(item['value']))}"
        )


def _print_project_diff(console: Console, payload: dict[str, Any]) -> None:
    summary = _dict_value(payload.get("summary"))
    console.print(
        "[green]Project diff:[/green] "
        f"+{summary.get('added_count', 0)} -{summary.get('removed_count', 0)} "
        f"~{summary.get('changed_count', 0)} "
        f"api={summary.get('likely_api_behavior_change_count', 0)} "
        f"pricing={summary.get('pricing_change_count', 0)}"
    )
    details = {
        str(item.get("url")): item
        for item in payload.get("changed_details", [])
        if isinstance(item, dict) and item.get("url")
    }
    api_urls = {
        str(item.get("url")): item
        for item in payload.get("likely_api_behavior_changes", [])
        if isinstance(item, dict) and item.get("url")
    }
    pricing_urls = {
        str(item.get("url")): item
        for item in payload.get("pricing_changes", [])
        if isinstance(item, dict) and item.get("url")
    }
    changed_urls = [str(url) for url in payload.get("changed_urls", []) if url]
    added_urls = [str(url) for url in payload.get("added_urls", []) if url]
    removed_urls = [str(url) for url in payload.get("removed_urls", []) if url]
    if changed_urls:
        console.print("")
        console.print("[bold]Changed pages:[/bold]")
        for url in changed_urls[:10]:
            labels = _diff_signal_labels(url, api_urls, pricing_urls)
            suffix = f" ({', '.join(labels)})" if labels else ""
            title = details.get(url, {}).get("new_titles") or details.get(url, {}).get("old_titles")
            title_text = _first_title(title)
            console.print(f"- {_display_url_path(url)}{suffix}")
            if title_text:
                console.print(f"  {escape(title_text)}")
        if len(changed_urls) > 10:
            console.print(f"  ... {len(changed_urls) - 10} more changed pages")
    if added_urls:
        _print_url_group(console, "Added pages", added_urls, "+")
    if removed_urls:
        _print_url_group(console, "Removed pages", removed_urls, "-")
    claims = payload.get("claims")
    if isinstance(claims, dict):
        _print_claim_diff(console, claims)
    health_delta = payload.get("source_health_delta")
    if isinstance(health_delta, list) and health_delta:
        console.print("")
        console.print("[bold]Source health:[/bold]")
        for item in health_delta[:5]:
            if isinstance(item, dict):
                console.print(f"- {escape(str(item.get('source_name') or 'unknown'))}: {item.get('change')}")


def _diff_signal_labels(
    url: str,
    api_urls: dict[str, dict[str, Any]],
    pricing_urls: dict[str, dict[str, Any]],
) -> list[str]:
    labels: list[str] = []
    if url in api_urls:
        labels.append("likely API behavior change")
    if url in pricing_urls:
        labels.append("pricing/billing change")
    return labels


def _print_url_group(console: Console, title: str, urls: list[str], marker: str) -> None:
    console.print("")
    console.print(f"[bold]{title}:[/bold]")
    for url in urls[:10]:
        console.print(f"{marker} {_display_url_path(url)}")
    if len(urls) > 10:
        console.print(f"  ... {len(urls) - 10} more")


def _display_url_path(url: str) -> str:
    parsed = urlparse(url)
    if parsed.path and parsed.path != "/":
        path = parsed.path.rstrip("/")
        return escape(path or url)
    return escape(url)


def _first_title(value: Any) -> str:
    if isinstance(value, list) and value:
        return str(value[0])
    if isinstance(value, str):
        return value
    return ""


def _write_native_context_export(
    *,
    run_dir: Path,
    output_dir: Path,
    target: ContextTarget,
    project_name: str,
) -> dict[str, str]:
    artifacts: dict[str, str] = {}
    if target == "cursor":
        result = export_pack(run_dir, format="cursor-rules", output=output_dir / f"{project_name}.mdc")
        artifacts["native"] = Path(result.output_path).relative_to(output_dir).as_posix()
    elif target == "claude":
        result = export_pack(run_dir, format="claude-skill", output=output_dir / project_name)
        artifacts["native"] = Path(result.output_path).relative_to(output_dir).as_posix()
    elif target == "codex":
        result = export_pack(run_dir, format="codex-skill", output=output_dir / project_name)
        artifacts["native"] = Path(result.output_path).relative_to(output_dir).as_posix()
    elif target == "openai":
        result = export_pack(run_dir, format="openai-vector-jsonl", output=output_dir / "openai-vector.jsonl")
        artifacts["native"] = Path(result.output_path).relative_to(output_dir).as_posix()
    elif target == "llamaindex":
        result = export_pack(run_dir, format="llamaindex-jsonl", output=output_dir / "llamaindex.jsonl")
        artifacts["native"] = Path(result.output_path).relative_to(output_dir).as_posix()
    elif target == "langchain":
        result = export_pack(run_dir, format="langchain-jsonl", output=output_dir / "langchain.jsonl")
        artifacts["native"] = Path(result.output_path).relative_to(output_dir).as_posix()
    else:  # pragma: no cover - guarded by parser and validator
        raise ProjectError(f"Unsupported context-pack target: {target}")
    return artifacts


def _context_markdown(
    project_name: str,
    run_id: str,
    chunks: list[dict[str, Any]],
    sources: Any,
) -> str:
    citation_by_url = {
        str(source.get("url")): str(source.get("citation_id"))
        for source in sources
        if isinstance(source, dict) and source.get("url") and source.get("citation_id")
    }
    lines = [
        f"# {project_name} Context Pack",
        "",
        f"Run: `{run_id}`",
        "",
        "## Sources",
        "",
    ]
    for source in sources if isinstance(sources, list) else []:
        if isinstance(source, dict):
            lines.append(
                f"- [{source.get('citation_id')}] "
                f"{source.get('title') or source.get('url')} - {source.get('url')}"
            )
    lines.extend(["", "## Chunks", ""])
    for chunk in chunks:
        url = str(chunk.get("url") or "")
        citation = citation_by_url.get(url, "S?")
        heading = chunk.get("chunk_heading") or chunk.get("title") or url
        lines.append(f"### [{citation}] {heading}")
        lines.append("")
        lines.append(str(chunk.get("content") or "").strip())
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _resolve_diff_run_ids(
    project_root: Path,
    from_run_id: str | None,
    to_run_id: str | None,
) -> tuple[str, str]:
    runs = _run_ids(project_root)
    if from_run_id and to_run_id:
        return _safe_run_id(from_run_id), _safe_run_id(to_run_id)
    if to_run_id and not from_run_id:
        previous = _previous_run_id(project_root, _safe_run_id(to_run_id))
        if not previous:
            raise ProjectError(f"No previous run found before {to_run_id}")
        return previous, _safe_run_id(to_run_id)
    if from_run_id and not to_run_id:
        latest = _latest_run_id(project_root)
        if not latest:
            raise ProjectError("No latest run found")
        return _safe_run_id(from_run_id), latest
    if len(runs) < 2:
        raise ProjectError("Need at least two sync runs to diff")
    return runs[-2], runs[-1]


def _run_ids(project_root: Path, *, include: str | None = None) -> list[str]:
    """Runs that have documents, oldest first, plus ``include`` whatever its status."""
    paths = project_paths(project_root)
    if not paths.index.exists():
        return []
    conn = _connect_index(paths.index)
    try:
        rows = conn.execute(
            "SELECT run_id FROM runs WHERE status IN ('success', 'partial') OR run_id = ? "
            "ORDER BY started_at, run_id",
            (include,),
        ).fetchall()
    finally:
        conn.close()
    return [str(row[0]) for row in rows]


def _latest_run_id(project_root: Path) -> str | None:
    paths = project_paths(project_root)
    if paths.latest_run.exists():
        text = paths.latest_run.read_text(encoding="utf-8").strip()
        if text:
            return text
    runs = _run_ids(project_root)
    return runs[-1] if runs else None


def _newest_complete_run_id(project_root: Path, config: ProjectConfig) -> str | None:
    """Newest run that covers every configured source, or ``None`` before the first run."""
    latest = _latest_run_id(project_root)
    if latest is None:
        return None
    for run_id in dict.fromkeys([latest, *reversed(_run_ids(project_root))]):
        if not _sources_missing_from_run(project_root, config.sources, run_id):
            return run_id
    raise ProjectError("No run on this machine has pages for every source. Run `docpull sync` first.")


def _sources_missing_from_run(project_root: Path, sources: list[ProjectSource], run_id: str) -> list[str]:
    """Sources a run has no pages for, unless it synced them and they were empty."""
    counts = _record_counts_by_source(_read_run_records_for_lock(project_root, run_id))
    health = _read_json(project_paths(project_root).runs / run_id / "source-health.json", default={})
    synced = {
        item.get("source_name")
        for item in _dict_value(health).get("sources") or []
        if item.get("status") in {"ok", "carried"}
    }
    return [source.name for source in sources if not counts.get(source.name) and source.name not in synced]


def _previous_run_id(project_root: Path, run_id: str) -> str | None:
    runs = _run_ids(project_root, include=run_id)
    if run_id not in runs:
        return None
    index = runs.index(run_id)
    if index <= 0:
        return None
    return runs[index - 1]


def _run_payload(run_dir: Path | None) -> dict[str, Any] | None:
    if run_dir is None:
        return None
    path = run_dir / "run.json"
    if not path.exists():
        return None
    value = _read_json(path, default=None)
    return value if isinstance(value, dict) else None


def _latest_diff_payload(run_dir: Path | None) -> dict[str, Any] | None:
    if run_dir is None:
        return None
    path = run_dir / "project.diff.json"
    if not path.exists():
        return None
    value = _read_json(path, default=None)
    return value if isinstance(value, dict) else None


def _records_by_url(records: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {str(record.get("url")): record for record in records if record.get("url")}


_read_json = partial(read_json, error=ProjectError, required=False)


_SQLITE_TIMEOUT_SECONDS = 30.0


@contextlib.contextmanager
def _index_transaction(path: Path) -> Iterator[sqlite3.Connection]:
    """Yield an index connection, committing on success and always closing it."""
    conn = _connect_index(path)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def _connect_index(path: Path) -> sqlite3.Connection:
    """Open the project index with WAL and a busy timeout so concurrent agents wait, not fail."""
    conn = sqlite3.connect(path, timeout=_SQLITE_TIMEOUT_SECONDS)
    conn.execute(f"PRAGMA busy_timeout = {int(_SQLITE_TIMEOUT_SECONDS * 1000)}")
    # Read-only or exotic filesystems keep the default journal; the timeout still applies.
    with contextlib.suppress(sqlite3.OperationalError):
        conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _replace_atomically(path: Path, write: Callable[[Path], object]) -> None:
    """Write via a unique sibling temp file so a crash never leaves a truncated ``path``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    os.close(handle)
    temporary = Path(name)
    try:
        write(temporary)
        replace_keeping_mode(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _write_json(path: Path, payload: Any) -> None:
    _replace_atomically(path, lambda target: write_json(target, payload, sort_keys=True))


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        raise ProjectError(f"Missing required file: {path}")
    records: list[dict[str, Any]] = []
    for index, line in enumerate(path.read_text(encoding="utf-8").split("\n"), start=1):
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError as err:
            raise ProjectError(f"Invalid JSONL in {path} line {index}: {err}") from err
        if not isinstance(value, dict):
            raise ProjectError(f"Invalid JSONL in {path} line {index}: expected object")
        records.append(value)
    return records


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    def write(target: Path) -> None:
        with target.open("w", encoding="utf-8") as handle:
            for record in records:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    _replace_atomically(path, write)


def _new_run_id() -> str:
    return "run_" + utc_now().strftime("%Y%m%dT%H%M%S%fZ")


def _safe_run_id(value: str) -> str:
    run_id = value.strip()
    if not run_id:
        raise ProjectError("run ID must not be empty")
    if "/" in run_id or "\\" in run_id or run_id in {".", ".."}:
        raise ProjectError("run ID must not contain path separators or dot segments")
    if not _RUN_ID_RE.fullmatch(run_id):
        raise ProjectError("run ID contains unsupported characters")
    return run_id


def _run_dir_for_id(paths: ProjectPaths, run_id: str) -> tuple[str, Path]:
    selected_run_id = _safe_run_id(run_id)
    run_dir = (paths.runs / selected_run_id).resolve()
    runs_root = paths.runs.resolve()
    try:
        run_dir.relative_to(runs_root)
    except ValueError as err:
        raise ProjectError("run ID resolves outside project runs directory") from err
    return selected_run_id, run_dir


def _safe_release_tag(value: str) -> str:
    tag = re.sub(r"[^0-9A-Za-z_.-]+", "-", value.strip()).strip("-")
    if not tag:
        raise ProjectError("release tag must not be empty")
    return tag


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.strip().lower()).strip("-")


def _source_name_from_url(url: str) -> str:
    parsed = urlparse(url)
    if not parsed.hostname:
        return _slug(url.replace(":", "-").replace("@", "-")) or "source"
    host = (parsed.hostname or "source").removeprefix("www.")
    path_bits = [part for part in parsed.path.split("/") if part][:2]
    base = "-".join([host.replace(".", "-"), *path_bits])
    return _slug(base) or "source"


def _unique_source_name(sources: list[ProjectSource], base: str) -> str:
    return _unique_name({source.name for source in sources}, base)


def _unique_name(used: set[str], base: str) -> str:
    candidate = _slug(base) or "source"
    if candidate not in used:
        return candidate
    index = 2
    while f"{candidate}-{index}" in used:
        index += 1
    return f"{candidate}-{index}"


def _source_type(value: str) -> SourceType:
    if value not in SOURCE_TYPES:
        raise ProjectError(f"Unsupported source type: {value}")
    return value  # type: ignore[return-value]


def _semantic_mode(value: str) -> SemanticMode:
    if value not in {"auto", "off", "on", "local"}:
        raise ProjectError(f"Unsupported semantic mode: {value}")
    return value  # type: ignore[return-value]


def _context_target(value: str) -> ContextTarget:
    if value not in CONTEXT_TARGETS:
        raise ProjectError(f"Unsupported context-pack target: {value}")
    return value  # type: ignore[return-value]


def _skip_reason_value(value: Any) -> str:
    if hasattr(value, "value"):
        return str(value.value)
    return str(value or "")


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _safe_int(value: Any) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return 0
    return 0


def _directory_size(path: Path) -> int:
    if not path.exists():
        return 0
    total = 0
    for item in path.rglob("*"):
        if item.is_file():
            try:
                total += item.stat().st_size
            except OSError:
                continue  # removed or unreadable mid-scan: the size is an estimate
    return total


def _format_bytes(value: int) -> str:
    size = float(value)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{value} B"
