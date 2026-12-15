"""Opt-in hosted adapters with public-URL validation and fail-closed budgets."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx

from ..budget import BudgetError, BudgetLedger
from ..models import (
    ArtifactRecord,
    BenchmarkInput,
    ContentPayload,
    CrawlInput,
    ExtractInput,
    Lane,
    RankedResult,
    RunObservation,
    SearchInput,
    SearchPayload,
)
from ..pricing import PricingSnapshot
from ..sanitization import scrub_secrets
from .base import AdapterError

TAVILY_EXTRACT_URL = "https://api.tavily.com/extract"
TAVILY_CRAWL_URL = "https://api.tavily.com/crawl"
TAVILY_SEARCH_URL = "https://api.tavily.com/search"
EXA_CONTENTS_URL = "https://api.exa.ai/contents"
EXA_SEARCH_URL = "https://api.exa.ai/search"
CONTEXT_MARKDOWN_URL = "https://api.context.dev/v1/web/scrape/markdown"
CONTEXT_CRAWL_URL = "https://api.context.dev/v1/web/crawl"
PARALLEL_EXTRACT_URL = "https://api.parallel.ai/v1/extract"
PARALLEL_SEARCH_URL = "https://api.parallel.ai/v1/search"
FIRECRAWL_SCRAPE_URL = "https://api.firecrawl.dev/v2/scrape"
FIRECRAWL_CRAWL_URL = "https://api.firecrawl.dev/v2/crawl"
FIRECRAWL_SEARCH_URL = "https://api.firecrawl.dev/v2/search"
GRASS_CONTENTS_URL = "https://api.lcr.net/contents"
JINA_READER_URL = "https://r.jina.ai/"
BRAVE_SEARCH_URL = "https://api.search.brave.com/res/v1/web/search"
BRIGHTDATA_REQUEST_URL = "https://api.brightdata.com/request"
MAX_RESPONSE_BYTES = 16 * 1024 * 1024


@dataclass(frozen=True)
class _ProviderResult:
    payload: ContentPayload | SearchPayload
    cost_usd: float
    cost_kind: Literal["actual", "estimated", "upper_bound"]
    cost_basis: str
    usage: dict[str, int | float | str | bool | None] = field(default_factory=dict)
    request_count: int = 1


class HostedAdapter(ABC):
    """Base for official hosted APIs; one request and no retries by default."""

    system: str
    version: str
    api_key_env: str
    capabilities: frozenset[Lane]
    operation_by_lane: dict[Lane, str]
    cache_policy = "provider_managed"
    retry_policy = "max_attempts=1"
    pricing_snapshot: str | None

    def __init__(
        self,
        *,
        max_cost_usd: float,
        api_key: str | None = None,
        transport: httpx.BaseTransport | None = None,
        pricing: PricingSnapshot | None = None,
    ) -> None:
        self.ledger = BudgetLedger(max_cost_usd)
        self._explicit_api_key = api_key
        self.transport = transport
        self.pricing = pricing or PricingSnapshot.load()
        self.pricing_snapshot = self.pricing.snapshot

    def estimate_case_cost(self, inputs: BenchmarkInput) -> float:
        operation = self.operation_by_lane.get(inputs.lane)
        return self.pricing.price(self._provider_name(), operation).usd if operation else 0.0

    def preflight(self, inputs: list[BenchmarkInput], *, repeat: int) -> None:
        for item in inputs:
            _validate_input_urls(item)
        total = sum(self.estimate_case_cost(item) for item in inputs) * repeat
        try:
            self.ledger.plan(total)
        except BudgetError as error:
            raise AdapterError(f"{self.system} {error}") from error

    def run(self, inputs: BenchmarkInput, output_root: Path) -> RunObservation:
        del output_root
        if inputs.lane not in self.capabilities:
            return _unsupported(self, inputs)
        estimate = self.estimate_case_cost(inputs)
        try:
            self.ledger.reserve(estimate)
            api_key = _require_api_key(self.api_key_env, self._explicit_api_key)
        except (BudgetError, AdapterError) as error:
            return RunObservation(
                case_id=inputs.case_id,
                system=self.system,
                status="budget_blocked" if isinstance(error, BudgetError) else "failed",
                elapsed_seconds=0,
                cost_usd=0,
                cost_kind="actual",
                cost_basis="No request was made.",
                request_count=0,
                attempt_count=0,
                adapter_version=self.version,
                error=str(error),
            )
        started = time.perf_counter()
        try:
            with httpx.Client(
                transport=self.transport,
                timeout=inputs.timeout_seconds,
                follow_redirects=False,
                headers={"User-Agent": "docpull-bench/0.2"},
            ) as client:
                result = self._execute(client, inputs, api_key)
        except (AdapterError, httpx.HTTPError, ValueError, TypeError) as error:
            return RunObservation(
                case_id=inputs.case_id,
                system=self.system,
                status="failed",
                elapsed_seconds=time.perf_counter() - started,
                cost_usd=estimate,
                cost_kind="upper_bound",
                cost_basis="Conservative reservation for one attempted request.",
                request_count=1,
                adapter_version=self.version,
                error=scrub_secrets(f"{type(error).__name__}: {error}", extra_secrets=(api_key,)),
            )
        has_output = bool(
            result.payload.records if isinstance(result.payload, ContentPayload) else result.payload.results
        )
        return RunObservation(
            case_id=inputs.case_id,
            system=self.system,
            status="completed" if has_output else "failed",
            payload=result.payload if has_output else None,
            elapsed_seconds=time.perf_counter() - started,
            cost_usd=result.cost_usd,
            cost_kind=result.cost_kind,
            cost_basis=result.cost_basis,
            usage=result.usage,
            request_count=result.request_count,
            adapter_version=self.version,
            error=None if has_output else f"{self.system} returned no normalized results.",
        )

    def public_config(self) -> dict[str, Any]:
        return {
            "system": self.system,
            "version": self.version,
            "capabilities": sorted(lane.value for lane in self.capabilities),
            "cache_policy": self.cache_policy,
            "retry_policy": self.retry_policy,
            "pricing_snapshot": self.pricing_snapshot,
            "operations": {lane.value: value for lane, value in self.operation_by_lane.items()},
            "request_profile": self._request_profile(),
            "pricing_entries": {
                lane.value: self.pricing.public_entry(self._provider_name(), operation)
                for lane, operation in self.operation_by_lane.items()
            },
            "budget_policy": "reserve full plan and every attempt; no paid retries",
        }

    def _request_profile(self) -> dict[str, Any]:
        return {"implementation_version": self.version}

    def _provider_name(self) -> str:
        return self.system.split("-", 1)[0].replace("context.dev", "contextdev")

    @abstractmethod
    def _execute(
        self,
        client: httpx.Client,
        inputs: BenchmarkInput,
        api_key: str,
    ) -> _ProviderResult: ...


class TavilyExtractAdapter(HostedAdapter):
    system = "tavily"
    version = "extract-basic-v2"
    api_key_env = "TAVILY_API_KEY"
    capabilities = frozenset({Lane.EXTRACT})
    operation_by_lane = {Lane.EXTRACT: "extract_basic"}
    extract_depth = "basic"

    def _request_profile(self) -> dict[str, Any]:
        return {
            "method": "POST",
            "endpoint": TAVILY_EXTRACT_URL,
            "extract_depth": self.extract_depth,
            "format": "markdown",
            "images": False,
            "usage": True,
        }

    def _execute(self, client: httpx.Client, inputs: BenchmarkInput, api_key: str) -> _ProviderResult:
        assert isinstance(inputs, ExtractInput)
        response = client.post(
            TAVILY_EXTRACT_URL,
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "urls": [inputs.url],
                "extract_depth": self.extract_depth,
                "include_images": False,
                "include_favicon": False,
                "format": "markdown",
                "timeout": max(1.0, min(inputs.timeout_seconds, 60.0)),
                "include_usage": True,
            },
        )
        payload = _response_object(response, self.system, api_key)
        records = [
            ArtifactRecord(
                url=str(result.get("url") or inputs.url),
                title=str(result.get("title") or ""),
                content=str(result.get("raw_content") or ""),
                metadata={"provider": self.system},
            )
            for result in _object_list(payload.get("results"))
            if str(result.get("raw_content") or "").strip()
        ]
        usage = _object(payload.get("usage"))
        credit_count = _number(usage.get("credits"))
        price = self.estimate_case_cost(inputs)
        return _ProviderResult(
            payload=ContentPayload(records=records, selected_urls=[record.url for record in records]),
            cost_usd=max(price, credit_count * self.pricing.price("tavily", "credit").usd),
            cost_kind="upper_bound",
            cost_basis=f"{self.pricing_snapshot}: Tavily {self.extract_depth} extraction ceiling.",
            usage={
                "credits": credit_count,
                "failed_results": len(_object_list(payload.get("failed_results"))),
            },
        )


class TavilyAdvancedExtractAdapter(TavilyExtractAdapter):
    system = "tavily-advanced"
    version = "extract-advanced-v2"
    operation_by_lane = {Lane.EXTRACT: "extract_advanced"}
    extract_depth = "advanced"

    def _provider_name(self) -> str:
        return "tavily"


class TavilyCrawlAdapter(HostedAdapter):
    system = "tavily-crawl-basic"
    version = "crawl-basic-v2"
    api_key_env = "TAVILY_API_KEY"
    capabilities = frozenset({Lane.CRAWL})
    operation_by_lane = {Lane.CRAWL: "crawl_page_basic"}
    extract_depth = "basic"
    instructions: str | None = None

    def _request_profile(self) -> dict[str, Any]:
        return {
            "method": "POST",
            "endpoint": TAVILY_CRAWL_URL,
            "extract_depth": self.extract_depth,
            "instructions": self.instructions,
            "max_depth": "case bounded 1..5",
            "max_breadth": "case max_pages bounded 1..500",
            "limit": "case max_pages",
            "path_filters": "case regex prefixes",
            "allow_external": False,
            "format": "markdown",
        }

    def _provider_name(self) -> str:
        return "tavily"

    def estimate_case_cost(self, inputs: BenchmarkInput) -> float:
        if not isinstance(inputs, CrawlInput):
            return 0
        map_credits = max(1, (inputs.max_pages + 9) // 10)
        extract_credits = max(1, (inputs.max_pages + 4) // 5)
        if self.instructions:
            map_credits *= 2
        if self.extract_depth == "advanced":
            extract_credits *= 2
        return (map_credits + extract_credits) * self.pricing.price("tavily", "credit").usd

    def _execute(self, client: httpx.Client, inputs: BenchmarkInput, api_key: str) -> _ProviderResult:
        assert isinstance(inputs, CrawlInput)
        response = client.post(
            TAVILY_CRAWL_URL,
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "url": inputs.url,
                "max_depth": max(1, min(inputs.max_depth, 5)),
                "max_breadth": max(1, min(inputs.max_pages, 500)),
                "limit": inputs.max_pages,
                "allow_external": False,
                "select_paths": [f"{re.escape(prefix)}.*" for prefix in inputs.include_path_prefixes] or None,
                "exclude_paths": [f"{re.escape(prefix)}.*" for prefix in inputs.exclude_path_prefixes]
                or None,
                "include_images": False,
                "extract_depth": self.extract_depth,
                "instructions": self.instructions,
                "format": "markdown",
                "timeout": max(10.0, min(inputs.timeout_seconds, 150.0)),
                "include_usage": True,
            },
        )
        payload = _response_object(response, self.system, api_key)
        records = [
            ArtifactRecord(
                url=str(result.get("url") or ""),
                title=str(result.get("title") or ""),
                content=str(result.get("raw_content") or ""),
                metadata={"provider": self.system},
            )
            for result in _object_list(payload.get("results"))
            if str(result.get("url") or "").strip() and str(result.get("raw_content") or "").strip()
        ]
        usage = _object(payload.get("usage"))
        return _ProviderResult(
            payload=ContentPayload(records=records, selected_urls=[record.url for record in records]),
            cost_usd=self.estimate_case_cost(inputs),
            cost_kind="upper_bound",
            cost_basis=f"{self.pricing_snapshot}: Tavily mapping-plus-extraction ceiling.",
            usage={"credits": _number(usage.get("credits")), "result_count": len(records)},
        )


class TavilyGuidedAdvancedCrawlAdapter(TavilyCrawlAdapter):
    system = "tavily-crawl-guided-advanced"
    version = "crawl-guided-advanced-v2"
    extract_depth = "advanced"
    instructions = "Crawl documentation within the selected path and exclude unrelated sections."


class TavilySearchAdapter(HostedAdapter):
    system = "tavily-search"
    version = "search-advanced-v2"
    api_key_env = "TAVILY_API_KEY"
    capabilities = frozenset({Lane.SEARCH})
    operation_by_lane = {Lane.SEARCH: "search_advanced"}

    def _request_profile(self) -> dict[str, Any]:
        return {
            "method": "POST",
            "endpoint": TAVILY_SEARCH_URL,
            "search_depth": "advanced",
            "max_results": "case bounded",
            "domain_filters": "case supplied",
            "answer": False,
            "raw_content": False,
        }

    def _provider_name(self) -> str:
        return "tavily"

    def _execute(self, client: httpx.Client, inputs: BenchmarkInput, api_key: str) -> _ProviderResult:
        assert isinstance(inputs, SearchInput)
        response = client.post(
            TAVILY_SEARCH_URL,
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "query": inputs.query,
                "search_depth": "advanced",
                "max_results": inputs.max_results,
                "include_domains": inputs.include_domains or None,
                "include_answer": False,
                "include_raw_content": False,
                "include_images": False,
                "include_usage": True,
            },
        )
        payload = _response_object(response, self.system, api_key)
        results = [
            RankedResult(
                identity=str(item.get("url") or ""),
                url=str(item.get("url") or ""),
                title=str(item.get("title") or ""),
                excerpt=str(item.get("content") or ""),
                score=_optional_number(item.get("score")),
            )
            for item in _object_list(payload.get("results"))
            if str(item.get("url") or "").strip()
        ]
        return _ProviderResult(
            payload=SearchPayload(results=results),
            cost_usd=self.estimate_case_cost(inputs),
            cost_kind="upper_bound",
            cost_basis=f"{self.pricing_snapshot}: Tavily advanced search ceiling.",
            usage={"result_count": len(results)},
        )


class ExaContentsAdapter(HostedAdapter):
    system = "exa"
    version = "contents-live-compact-v2"
    api_key_env = "EXA_API_KEY"
    capabilities = frozenset({Lane.EXTRACT})
    operation_by_lane = {Lane.EXTRACT: "contents_text"}
    text_options: bool | dict[str, Any] = True

    def _request_profile(self) -> dict[str, Any]:
        return {
            "method": "POST",
            "endpoint": EXA_CONTENTS_URL,
            "urls": "one case URL",
            "text": self.text_options,
            "max_age_hours": 0,
        }

    def _execute(self, client: httpx.Client, inputs: BenchmarkInput, api_key: str) -> _ProviderResult:
        assert isinstance(inputs, ExtractInput)
        response = client.post(
            EXA_CONTENTS_URL,
            headers={"x-api-key": api_key},
            json={"urls": [inputs.url], "text": self.text_options, "maxAgeHours": 0},
        )
        payload = _response_object(response, self.system, api_key)
        records = [
            ArtifactRecord(
                url=str(result.get("url") or result.get("id") or inputs.url),
                title=str(result.get("title") or ""),
                content=str(result.get("text") or ""),
                metadata={"provider": self.system},
            )
            for result in _object_list(payload.get("results"))
            if str(result.get("text") or "").strip()
        ]
        reported = _optional_number(_object(payload.get("costDollars")).get("total"))
        return _ProviderResult(
            payload=ContentPayload(records=records, selected_urls=[record.url for record in records]),
            cost_usd=reported if reported is not None else self.estimate_case_cost(inputs),
            cost_kind="actual" if reported is not None else "upper_bound",
            cost_basis="Provider-reported costDollars.total."
            if reported is not None
            else f"{self.pricing_snapshot}: Exa contents ceiling.",
            usage={"provider_reported_cost_usd": reported},
        )


class ExaFullContentsAdapter(ExaContentsAdapter):
    system = "exa-full"
    version = "contents-live-full-v2"
    text_options = {"verbosity": "full", "excludeSections": ["navigation", "footer", "sidebar"]}

    def _provider_name(self) -> str:
        return "exa"


class ExaSearchAdapter(HostedAdapter):
    system = "exa-search"
    version = "search-auto-v2"
    api_key_env = "EXA_API_KEY"
    capabilities = frozenset({Lane.SEARCH})
    operation_by_lane = {Lane.SEARCH: "search"}

    def _request_profile(self) -> dict[str, Any]:
        return {
            "method": "POST",
            "endpoint": EXA_SEARCH_URL,
            "type": "auto",
            "num_results": "case bounded",
            "domain_filters": "case supplied",
            "text_max_characters": 2000,
        }

    def _provider_name(self) -> str:
        return "exa"

    def _execute(self, client: httpx.Client, inputs: BenchmarkInput, api_key: str) -> _ProviderResult:
        assert isinstance(inputs, SearchInput)
        body: dict[str, Any] = {
            "query": inputs.query,
            "numResults": inputs.max_results,
            "type": "auto",
            "contents": {"text": {"maxCharacters": 2000}},
        }
        if inputs.include_domains:
            body["includeDomains"] = inputs.include_domains
        response = client.post(EXA_SEARCH_URL, headers={"x-api-key": api_key}, json=body)
        payload = _response_object(response, self.system, api_key)
        results = [
            RankedResult(
                identity=str(item.get("url") or item.get("id") or ""),
                url=str(item.get("url") or ""),
                title=str(item.get("title") or ""),
                excerpt=str(item.get("text") or ""),
                score=_optional_number(item.get("score")),
            )
            for item in _object_list(payload.get("results"))
            if str(item.get("url") or "").strip()
        ]
        reported = _optional_number(_object(payload.get("costDollars")).get("total"))
        return _ProviderResult(
            payload=SearchPayload(results=results),
            cost_usd=reported if reported is not None else self.estimate_case_cost(inputs),
            cost_kind="actual" if reported is not None else "upper_bound",
            cost_basis="Provider-reported costDollars.total."
            if reported is not None
            else f"{self.pricing_snapshot}: Exa search ceiling.",
            usage={"result_count": len(results), "provider_reported_cost_usd": reported},
        )


class BraveSearchAdapter(HostedAdapter):
    system = "brave-search"
    version = "web-search-v1"
    api_key_env = "BRAVE_API_KEY"
    capabilities = frozenset({Lane.SEARCH})
    operation_by_lane = {Lane.SEARCH: "search"}

    def _request_profile(self) -> dict[str, Any]:
        return {
            "method": "GET",
            "endpoint": BRAVE_SEARCH_URL,
            "count": "case bounded, at most 20",
            "domain_filter": "site: operator for one case domain",
        }

    def _provider_name(self) -> str:
        return "brave"

    def _execute(self, client: httpx.Client, inputs: BenchmarkInput, api_key: str) -> _ProviderResult:
        assert isinstance(inputs, SearchInput)
        if len(inputs.include_domains) > 1:
            raise AdapterError(f"{self.system} supports at most one include_domains entry")
        query = inputs.query
        if inputs.include_domains:
            query = f"{query} site:{inputs.include_domains[0]}"
        response = client.get(
            BRAVE_SEARCH_URL,
            headers={"X-Subscription-Token": api_key, "Accept": "application/json"},
            params={"q": query, "count": min(inputs.max_results, 20)},
        )
        payload = _response_object(response, self.system, api_key)
        results = [
            RankedResult(
                identity=str(item.get("url")),
                url=str(item.get("url")),
                title=str(item.get("title") or ""),
                excerpt=re.sub(r"<[^>]+>", "", str(item.get("description") or "")),
            )
            for item in _object_list(_object(payload.get("web")).get("results"))
            if str(item.get("url") or "").strip()
        ]
        return _ProviderResult(
            payload=SearchPayload(results=results),
            cost_usd=self.estimate_case_cost(inputs),
            cost_kind="upper_bound",
            cost_basis=f"{self.pricing_snapshot}: Brave Search plan per-request rate.",
            usage={"result_count": len(results)},
        )


class ParallelFullExtractAdapter(HostedAdapter):
    system = "parallel"
    version = "v1-live-full-v2"
    api_key_env = "PARALLEL_API_KEY"
    capabilities = frozenset({Lane.EXTRACT})
    operation_by_lane = {Lane.EXTRACT: "extract"}

    def _request_profile(self) -> dict[str, Any]:
        return {
            "method": "POST",
            "endpoint": PARALLEL_EXTRACT_URL,
            "urls": "one case URL",
            "full_content": True,
            "max_age_seconds": 600,
            "cache_fallback": True,
        }

    def _execute(self, client: httpx.Client, inputs: BenchmarkInput, api_key: str) -> _ProviderResult:
        assert isinstance(inputs, ExtractInput)
        response = client.post(
            PARALLEL_EXTRACT_URL,
            headers={"x-api-key": api_key},
            json={
                "urls": [inputs.url],
                "advanced_settings": {
                    "fetch_policy": {
                        "max_age_seconds": 600,
                        "timeout_seconds": max(15.0, min(inputs.timeout_seconds, 60.0)),
                        "disable_cache_fallback": False,
                    },
                    "full_content": True,
                },
            },
        )
        payload = _response_object(response, self.system, api_key)
        records = []
        for item in _object_list(payload.get("results")):
            excerpts = item.get("excerpts")
            content = str(item.get("full_content") or "").strip() or (
                "\n\n".join(str(value) for value in excerpts) if isinstance(excerpts, list) else ""
            )
            if content:
                records.append(
                    ArtifactRecord(
                        url=str(item.get("url") or inputs.url),
                        title=str(item.get("title") or ""),
                        content=content,
                        metadata={"provider": self.system},
                    )
                )
        return _ProviderResult(
            payload=ContentPayload(records=records, selected_urls=[record.url for record in records]),
            cost_usd=self.estimate_case_cost(inputs),
            cost_kind="upper_bound",
            cost_basis=f"{self.pricing_snapshot}: Parallel Extract ceiling.",
            usage={"error_count": len(_object_list(payload.get("errors")))},
        )


class ParallelSearchAdapter(HostedAdapter):
    system = "parallel-search"
    version = "v1-search-v2"
    api_key_env = "PARALLEL_API_KEY"
    capabilities = frozenset({Lane.SEARCH})
    operation_by_lane = {Lane.SEARCH: "search"}

    def _request_profile(self) -> dict[str, Any]:
        return {
            "method": "POST",
            "endpoint": PARALLEL_SEARCH_URL,
            "mode": "one objective and one search query",
            "max_results": "case bounded",
            "domain_filters": "case supplied",
            "excerpts": True,
        }

    def _provider_name(self) -> str:
        return "parallel"

    def _execute(self, client: httpx.Client, inputs: BenchmarkInput, api_key: str) -> _ProviderResult:
        assert isinstance(inputs, SearchInput)
        advanced_settings = (
            {"source_policy": {"include_domains": inputs.include_domains}} if inputs.include_domains else None
        )
        response = client.post(
            PARALLEL_SEARCH_URL,
            headers={"x-api-key": api_key},
            json={
                "objective": inputs.query,
                "search_queries": [inputs.query],
                "max_chars_total": max(2000, inputs.max_results * 1000),
                "advanced_settings": advanced_settings,
            },
        )
        payload = _response_object(response, self.system, api_key)
        results = [
            RankedResult(
                identity=str(item.get("url") or ""),
                url=str(item.get("url") or ""),
                title=str(item.get("title") or ""),
                excerpt="\n\n".join(str(value) for value in item.get("excerpts", [])),
            )
            for item in _object_list(payload.get("results"))[: inputs.max_results]
            if str(item.get("url") or "").strip()
        ]
        return _ProviderResult(
            payload=SearchPayload(results=results),
            cost_usd=self.estimate_case_cost(inputs),
            cost_kind="upper_bound",
            cost_basis=f"{self.pricing_snapshot}: Parallel Search ceiling.",
            usage={"result_count": len(results)},
        )


class GrassContentsAdapter(HostedAdapter):
    """Grass Contents API, served by LCR; one live crawl per URL."""

    system = "grass"
    version = "contents-live-compact-v1"
    api_key_env = "GRASS_API_KEY"
    capabilities = frozenset({Lane.EXTRACT})
    operation_by_lane = {Lane.EXTRACT: "contents"}
    max_characters = 200_000
    country_code = "us"

    def _request_profile(self) -> dict[str, Any]:
        return {
            "method": "POST",
            "endpoint": GRASS_CONTENTS_URL,
            "urls": "one case URL",
            "text": {"maxCharacters": self.max_characters, "verbosity": "compact"},
            "country_code": self.country_code,
            "max_age_hours": 0,
            "livecrawl_timeout": "case timeout, at most 90000 ms",
        }

    def _execute(self, client: httpx.Client, inputs: BenchmarkInput, api_key: str) -> _ProviderResult:
        assert isinstance(inputs, ExtractInput)
        response = client.post(
            GRASS_CONTENTS_URL,
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "urls": [inputs.url],
                "text": {"maxCharacters": self.max_characters, "verbosity": "compact"},
                "countryCode": self.country_code,
                "maxAgeHours": 0,
                "livecrawlTimeout": max(1, min(round(inputs.timeout_seconds * 1000), 90000)),
            },
        )
        payload = _response_object(response, self.system, api_key)
        statuses = _object_list(payload.get("statuses"))
        records = []
        for result in _object_list(payload.get("results")):
            # Prefer Markdown when the API returns it; the documented text mode is plain text.
            markdown = str(result.get("markdown") or "")
            content = markdown if markdown.strip() else str(result.get("text") or "")
            if content.strip():
                records.append(
                    ArtifactRecord(
                        url=str(result.get("url") or inputs.url),
                        title=str(result.get("title") or ""),
                        content=content,
                        metadata={
                            "provider": self.system,
                            "format": "markdown" if markdown.strip() else "text",
                        },
                    )
                )
        if not records:
            error = next((_object(item.get("error")) for item in statuses if item.get("error")), {})
            if error:
                raise AdapterError(
                    f"{self.system} {error.get('tag', 'error')} (HTTP {error.get('httpStatusCode')})"
                )
        reported_credits = [_optional_number(item.get("credits")) for item in statuses]
        credit_count = sum(item for item in reported_credits if item is not None) if statuses else None
        first = statuses[0] if statuses else {}
        return _ProviderResult(
            payload=ContentPayload(records=records, selected_urls=[record.url for record in records]),
            cost_usd=(credit_count * self.pricing.price("grass", "credit").usd)
            if credit_count is not None
            else self.estimate_case_cost(inputs),
            cost_kind="upper_bound",
            cost_basis=f"{self.pricing_snapshot}: Grass credits at the Starter plan rate.",
            usage={
                "credits": credit_count,
                "strategy": first.get("strategy") if isinstance(first.get("strategy"), str) else None,
                "source": first.get("source") if first.get("status") == "success" else None,
                "upstream_status": _optional_number(first.get("httpStatusCode")),
            },
        )


class JinaReaderAdapter(HostedAdapter):
    """Jina Reader default pipeline; billed by output tokens."""

    system = "jina"
    version = "reader-default-nocache-v1"
    api_key_env = "JINA_API_KEY"
    capabilities = frozenset({Lane.EXTRACT})
    operation_by_lane = {Lane.EXTRACT: "reader"}
    # Matches the pricing ceiling; Jina fails the request rather than exceed it.
    token_budget = 200_000

    def _request_profile(self) -> dict[str, Any]:
        return {
            "method": "POST",
            "endpoint": JINA_READER_URL,
            "respond_with": "default content pipeline",
            "no_cache": True,
            "token_budget": self.token_budget,
            "timeout": "case timeout, at most 180 s",
        }

    def _execute(self, client: httpx.Client, inputs: BenchmarkInput, api_key: str) -> _ProviderResult:
        assert isinstance(inputs, ExtractInput)
        response = client.post(
            JINA_READER_URL,
            headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
            json={
                "url": inputs.url,
                "noCache": True,
                "tokenBudget": self.token_budget,
                "timeout": max(1, min(round(inputs.timeout_seconds), 180)),
            },
        )
        payload = _response_object(response, self.system, api_key)
        data = _object(payload.get("data"))
        content = str(data.get("content") or "")
        records = (
            [
                ArtifactRecord(
                    url=str(data.get("url") or inputs.url),
                    title=str(data.get("title") or ""),
                    content=content,
                    metadata={"provider": self.system},
                )
            ]
            if content.strip()
            else []
        )
        usage = _object(data.get("usage")) or _object(_object(payload.get("meta")).get("usage"))
        tokens = _optional_number(usage.get("tokens"))
        return _ProviderResult(
            payload=ContentPayload(records=records, selected_urls=[record.url for record in records]),
            cost_usd=(tokens * self.pricing.price("jina", "token").usd)
            if tokens is not None
            else self.estimate_case_cost(inputs),
            cost_kind="upper_bound",
            cost_basis=f"{self.pricing_snapshot}: Jina output tokens at the Standard top-up rate.",
            usage={"tokens": tokens, "upstream_status": _optional_number(data.get("httpStatus"))},
        )


class BrightDataUnlockerAdapter(HostedAdapter):
    """Bright Data Web Unlocker REST API returning Markdown."""

    system = "brightdata"
    version = "unlocker-markdown-v1"
    api_key_env = "BRIGHTDATA_API_KEY"
    zone_env = "BRIGHTDATA_ZONE"
    capabilities = frozenset({Lane.EXTRACT})
    operation_by_lane = {Lane.EXTRACT: "unlocker"}
    country = "us"

    def _request_profile(self) -> dict[str, Any]:
        return {
            "method": "POST",
            "endpoint": BRIGHTDATA_REQUEST_URL,
            "zone": f"from {self.zone_env}",
            "format": "raw",
            "data_format": "markdown",
            "country": self.country,
        }

    def _execute(self, client: httpx.Client, inputs: BenchmarkInput, api_key: str) -> _ProviderResult:
        assert isinstance(inputs, ExtractInput)
        zone = _require_api_key(self.zone_env, None)
        response = client.post(
            BRIGHTDATA_REQUEST_URL,
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "zone": zone,
                "url": inputs.url,
                "format": "raw",
                "data_format": "markdown",
                "country": self.country,
            },
        )
        if response.is_error:
            # Bright Data reports unlock failures in x-brd-error rather than a JSON body.
            reason = scrub_secrets(
                response.headers.get("x-brd-error", ""), limit=200, extra_secrets=(api_key,)
            )
            raise AdapterError(
                f"{self.system} returned HTTP {response.status_code}" + (f"; {reason}" if reason else "")
            )
        if len(response.content) > MAX_RESPONSE_BYTES:
            raise AdapterError(f"{self.system} response exceeds {MAX_RESPONSE_BYTES} bytes")
        content = response.text
        records = (
            [ArtifactRecord(url=inputs.url, content=content, metadata={"provider": self.system})]
            if content.strip()
            else []
        )
        return _ProviderResult(
            payload=ContentPayload(records=records, selected_urls=[record.url for record in records]),
            cost_usd=self.estimate_case_cost(inputs),
            cost_kind="upper_bound",
            cost_basis=f"{self.pricing_snapshot}: Bright Data Web Unlocker pay-as-you-go rate.",
        )


class FirecrawlScrapeAdapter(HostedAdapter):
    system = "firecrawl"
    version = "v2-scrape-main-v1"
    api_key_env = "FIRECRAWL_API_KEY"
    capabilities = frozenset({Lane.EXTRACT})
    operation_by_lane = {Lane.EXTRACT: "scrape"}

    def _request_profile(self) -> dict[str, Any]:
        return {
            "method": "POST",
            "endpoint": FIRECRAWL_SCRAPE_URL,
            "formats": ["markdown"],
            "main_content": True,
            "clean_content": False,
            "cache": False,
            "proxy": "basic",
            "tls_verification": True,
        }

    def _execute(self, client: httpx.Client, inputs: BenchmarkInput, api_key: str) -> _ProviderResult:
        assert isinstance(inputs, ExtractInput)
        response = client.post(
            FIRECRAWL_SCRAPE_URL,
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "url": inputs.url,
                "formats": ["markdown"],
                "onlyMainContent": True,
                "onlyCleanContent": False,
                "maxAge": 0,
                "skipTlsVerification": False,
                "removeBase64Images": True,
                "blockAds": True,
                "proxy": "basic",
                "storeInCache": False,
                "timeout": max(1000, min(round(inputs.timeout_seconds * 1000), 300000)),
            },
        )
        payload = _response_object(response, self.system, api_key)
        data = _object(payload.get("data"))
        metadata = _object(data.get("metadata"))
        content = str(data.get("markdown") or "")
        records = (
            [
                ArtifactRecord(
                    url=str(metadata.get("url") or metadata.get("sourceURL") or inputs.url),
                    title=str(metadata.get("title") or ""),
                    content=content,
                    metadata={"provider": self.system},
                )
            ]
            if content.strip()
            else []
        )
        credit_count = _optional_number(payload.get("creditsUsed"))
        return _ProviderResult(
            payload=ContentPayload(records=records, selected_urls=[record.url for record in records]),
            cost_usd=(credit_count * self.pricing.price("firecrawl", "credit").usd)
            if credit_count is not None
            else self.estimate_case_cost(inputs),
            cost_kind="upper_bound",
            cost_basis=f"{self.pricing_snapshot}: Firecrawl scrape auto-recharge ceiling.",
            usage={"credits": credit_count, "provider_success": bool(payload.get("success"))},
        )


class FirecrawlCrawlAdapter(HostedAdapter):
    system = "firecrawl-crawl"
    version = "v2-crawl-bounded-v1"
    api_key_env = "FIRECRAWL_API_KEY"
    capabilities = frozenset({Lane.CRAWL})
    operation_by_lane = {Lane.CRAWL: "crawl_page"}

    def _request_profile(self) -> dict[str, Any]:
        return {
            "method": "POST then bounded status polling",
            "endpoint": FIRECRAWL_CRAWL_URL,
            "path_filters": "case pathname regex prefixes",
            "depth_and_limit": "case bounded",
            "sitemap": "skip",
            "robots": "enforced",
            "external_links": False,
            "subdomains": False,
            "page_concurrency": 1,
            "format": "markdown",
            "cache": False,
        }

    def _provider_name(self) -> str:
        return "firecrawl"

    def estimate_case_cost(self, inputs: BenchmarkInput) -> float:
        if not isinstance(inputs, CrawlInput):
            return 0.0
        return inputs.max_pages * self.pricing.price("firecrawl", "crawl_page").usd

    def _execute(self, client: httpx.Client, inputs: BenchmarkInput, api_key: str) -> _ProviderResult:
        assert isinstance(inputs, CrawlInput)
        response = client.post(
            FIRECRAWL_CRAWL_URL,
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "url": inputs.url,
                "includePaths": [
                    f"{re.escape(prefix.lstrip('/'))}.*" for prefix in inputs.include_path_prefixes
                ]
                or None,
                "excludePaths": [
                    f"{re.escape(prefix.lstrip('/'))}.*" for prefix in inputs.exclude_path_prefixes
                ]
                or None,
                "maxDiscoveryDepth": inputs.max_depth,
                "sitemap": "skip",
                "ignoreQueryParameters": True,
                "limit": inputs.max_pages,
                "crawlEntireDomain": True,
                "allowExternalLinks": False,
                "allowSubdomains": False,
                "ignoreRobotsTxt": False,
                "maxConcurrency": 1,
                "scrapeOptions": {
                    "formats": ["markdown"],
                    "onlyMainContent": True,
                    "onlyCleanContent": False,
                    "maxAge": 0,
                    "skipTlsVerification": False,
                    "removeBase64Images": True,
                    "blockAds": True,
                    "proxy": "basic",
                    "storeInCache": False,
                },
            },
        )
        created = _response_object(response, self.system, api_key)
        job_id = str(created.get("id") or "").strip()
        if not job_id:
            raise AdapterError("firecrawl crawl response omitted the job id")
        deadline = time.monotonic() + inputs.timeout_seconds
        request_count = 1
        while True:
            if time.monotonic() >= deadline:
                raise AdapterError("firecrawl crawl timed out while awaiting a terminal status")
            status_response = client.get(
                f"{FIRECRAWL_CRAWL_URL}/{job_id}",
                headers={"Authorization": f"Bearer {api_key}"},
            )
            request_count += 1
            payload = _response_object(status_response, self.system, api_key)
            status = str(payload.get("status") or "").casefold()
            if status in {"completed", "failed", "cancelled"}:
                break
            if status != "scraping":
                raise AdapterError("firecrawl crawl returned an unknown status")
            time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))
        pages = _object_list(payload.get("data"))
        records = []
        for item in pages:
            metadata = _object(item.get("metadata"))
            content = str(item.get("markdown") or "")
            url = str(metadata.get("url") or metadata.get("sourceURL") or "")
            if url.strip() and content.strip():
                records.append(
                    ArtifactRecord(
                        url=url,
                        title=str(metadata.get("title") or ""),
                        content=content,
                        metadata={"provider": self.system},
                    )
                )
        credit_count = _optional_number(payload.get("creditsUsed"))
        return _ProviderResult(
            payload=ContentPayload(records=records, selected_urls=[record.url for record in records]),
            cost_usd=(credit_count * self.pricing.price("firecrawl", "credit").usd)
            if credit_count is not None
            else self.estimate_case_cost(inputs),
            cost_kind="upper_bound",
            cost_basis=f"{self.pricing_snapshot}: Firecrawl bounded crawl auto-recharge ceiling.",
            usage={
                "credits": credit_count,
                "completed_pages": _number(payload.get("completed")),
                "terminal_status": status,
            },
            request_count=request_count,
        )


class FirecrawlSearchAdapter(HostedAdapter):
    system = "firecrawl-search"
    version = "v2-search-web-v1"
    api_key_env = "FIRECRAWL_API_KEY"
    capabilities = frozenset({Lane.SEARCH})
    operation_by_lane = {Lane.SEARCH: "search_10_results"}

    def _request_profile(self) -> dict[str, Any]:
        return {
            "method": "POST",
            "endpoint": FIRECRAWL_SEARCH_URL,
            "sources": ["web"],
            "limit": "case bounded",
            "domain_filters": "case supplied",
            "scrape_content": False,
        }

    def _provider_name(self) -> str:
        return "firecrawl"

    def estimate_case_cost(self, inputs: BenchmarkInput) -> float:
        if not isinstance(inputs, SearchInput):
            return 0.0
        units = max(1, (inputs.max_results + 9) // 10)
        return units * self.pricing.price("firecrawl", "search_10_results").usd

    def _execute(self, client: httpx.Client, inputs: BenchmarkInput, api_key: str) -> _ProviderResult:
        assert isinstance(inputs, SearchInput)
        body: dict[str, Any] = {
            "query": inputs.query,
            "limit": inputs.max_results,
            "sources": [{"type": "web"}],
            "country": "US",
            "ignoreInvalidURLs": True,
        }
        if inputs.include_domains:
            body["includeDomains"] = inputs.include_domains
        response = client.post(
            FIRECRAWL_SEARCH_URL,
            headers={"Authorization": f"Bearer {api_key}"},
            json=body,
        )
        payload = _response_object(response, self.system, api_key)
        data = _object(payload.get("data"))
        results = [
            RankedResult(
                identity=str(item.get("url") or ""),
                url=str(item.get("url") or ""),
                title=str(item.get("title") or ""),
                excerpt=str(item.get("description") or ""),
            )
            for item in _object_list(data.get("web"))[: inputs.max_results]
            if str(item.get("url") or "").strip()
        ]
        credit_count = _optional_number(payload.get("creditsUsed"))
        return _ProviderResult(
            payload=SearchPayload(results=results),
            cost_usd=(credit_count * self.pricing.price("firecrawl", "credit").usd)
            if credit_count is not None
            else self.estimate_case_cost(inputs),
            cost_kind="upper_bound",
            cost_basis=f"{self.pricing_snapshot}: Firecrawl web search auto-recharge ceiling.",
            usage={"credits": credit_count, "result_count": len(results)},
        )


class ContextMarkdownAdapter(HostedAdapter):
    system = "context.dev"
    version = "v1-markdown-main-v2"
    api_key_env = "CONTEXT_DEV_API_KEY"
    capabilities = frozenset({Lane.EXTRACT})
    operation_by_lane = {Lane.EXTRACT: "markdown"}

    def _request_profile(self) -> dict[str, Any]:
        return {
            "method": "GET",
            "endpoint": CONTEXT_MARKDOWN_URL,
            "links": True,
            "images": False,
            "main_content": True,
        }

    def _provider_name(self) -> str:
        return "contextdev"

    def _execute(self, client: httpx.Client, inputs: BenchmarkInput, api_key: str) -> _ProviderResult:
        assert isinstance(inputs, ExtractInput)
        response = client.get(
            CONTEXT_MARKDOWN_URL,
            headers={"Authorization": f"Bearer {api_key}"},
            params={
                "url": inputs.url,
                "includeLinks": "true",
                "includeImages": "false",
                "useMainContentOnly": "true",
                "timeoutMs": str(max(1, min(round(inputs.timeout_seconds * 1000), 300000))),
            },
        )
        payload = _response_object(response, self.system, api_key)
        content = str(payload.get("markdown") or "")
        metadata = _object(payload.get("metadata"))
        records = (
            [
                ArtifactRecord(
                    url=str(metadata.get("finalUrl") or payload.get("url") or inputs.url),
                    title=str(metadata.get("title") or ""),
                    content=content,
                    metadata={"provider": self.system},
                )
            ]
            if content.strip()
            else []
        )
        return _ProviderResult(
            payload=ContentPayload(records=records, selected_urls=[record.url for record in records]),
            cost_usd=self.estimate_case_cost(inputs),
            cost_kind="upper_bound",
            cost_basis=f"{self.pricing_snapshot}: Context.dev Markdown ceiling.",
            usage={
                "credits_consumed": _optional_number(
                    _object(payload.get("key_metadata")).get("credits_consumed")
                )
            },
        )


class ContextCrawlAdapter(HostedAdapter):
    system = "context.dev-crawl"
    version = "v1-crawl-v2"
    api_key_env = "CONTEXT_DEV_API_KEY"
    capabilities = frozenset({Lane.CRAWL})
    operation_by_lane = {Lane.CRAWL: "crawl_page"}

    def _request_profile(self) -> dict[str, Any]:
        return {
            "method": "POST",
            "endpoint": CONTEXT_CRAWL_URL,
            "depth_and_limit": "case bounded",
            "path_filters": "case regex prefixes",
            "main_content": True,
            "subdomains": False,
            "cache": False,
        }

    def _provider_name(self) -> str:
        return "contextdev"

    def estimate_case_cost(self, inputs: BenchmarkInput) -> float:
        if not isinstance(inputs, CrawlInput):
            return 0.0
        return inputs.max_pages * self.pricing.price("contextdev", "crawl_page").usd

    def _execute(self, client: httpx.Client, inputs: BenchmarkInput, api_key: str) -> _ProviderResult:
        assert isinstance(inputs, CrawlInput)
        prefixes = [re.escape(prefix) for prefix in inputs.include_path_prefixes]
        response = client.post(
            CONTEXT_CRAWL_URL,
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "url": inputs.url,
                "maxPages": inputs.max_pages,
                "maxDepth": inputs.max_depth,
                "urlRegex": f"^({'|'.join(prefixes)})" if prefixes else None,
                "useMainContentOnly": True,
                "followSubdomains": False,
                "maxAgeMs": 0,
                "stopAfterMs": max(10000, min(round(inputs.timeout_seconds * 1000), 240000)),
                "includeFrames": False,
            },
        )
        payload = _response_object(response, self.system, api_key)
        pages = _object_list(payload.get("pages") or payload.get("results"))
        records = [
            ArtifactRecord(
                url=str(item.get("url") or ""),
                title=str(item.get("title") or ""),
                content=str(item.get("markdown") or item.get("content") or ""),
                metadata={"provider": self.system},
            )
            for item in pages
            if str(item.get("url") or "").strip()
            and str(item.get("markdown") or item.get("content") or "").strip()
        ]
        return _ProviderResult(
            payload=ContentPayload(records=records, selected_urls=[record.url for record in records]),
            cost_usd=self.estimate_case_cost(inputs),
            cost_kind="upper_bound",
            cost_basis=f"{self.pricing_snapshot}: Context.dev maximum-page crawl ceiling.",
            usage={"result_count": len(records), "skipped": _number(payload.get("numSkipped"))},
        )


def _unsupported(adapter: HostedAdapter, inputs: BenchmarkInput) -> RunObservation:
    return RunObservation(
        case_id=inputs.case_id,
        system=adapter.system,
        status="unsupported",
        elapsed_seconds=0,
        cost_usd=0,
        cost_kind="actual",
        cost_basis="No request was made for an unsupported lane.",
        request_count=0,
        attempt_count=0,
        adapter_version=adapter.version,
        error=f"{adapter.system} adapter does not claim the {inputs.lane.value} lane.",
    )


def _validate_input_urls(inputs: BenchmarkInput) -> None:
    values: list[str] = []
    if isinstance(inputs, (ExtractInput, CrawlInput)):
        values.append(inputs.url)
    for value in values:
        _validate_public_https(value)


def _validate_public_https(value: str) -> None:
    parts = urlsplit(value)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        raise AdapterError("hosted benchmark targets must be credential-free public HTTPS URLs")
    host = parts.hostname.casefold().rstrip(".")
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        raise AdapterError("hosted benchmark targets must not use local or internal hostnames")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return  # a DNS name, not an IP literal
    if not address.is_global:
        raise AdapterError("hosted benchmark targets must not use private or non-global addresses")


def _require_api_key(name: str, explicit: str | None) -> str:
    value = explicit if explicit is not None else os.environ.get(name)
    if value is None or not value.strip():
        raise AdapterError(f"missing {name}; no requests were made")
    value = value.strip()
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise AdapterError(f"invalid control character in {name}; no requests were made")
    return value


def _response_object(response: httpx.Response, system: str, secret: str) -> dict[str, Any]:
    if response.is_error:
        detail = _bounded_error_detail(response, secret)
        suffix = f"; detail={detail}" if detail else "; response body omitted"
        raise AdapterError(f"{system} returned HTTP {response.status_code}{suffix}")
    if len(response.content) > MAX_RESPONSE_BYTES:
        raise AdapterError(f"{system} response exceeds {MAX_RESPONSE_BYTES} bytes")
    payload = response.json()
    if not isinstance(payload, dict):
        raise AdapterError("provider returned a non-object JSON response")
    return payload


def _bounded_error_detail(response: httpx.Response, secret: str) -> str:
    """Keep schema diagnostics while excluding arbitrary provider response bodies."""
    if len(response.content) > min(MAX_RESPONSE_BYTES, 64 * 1024):
        return ""
    try:
        payload = response.json()
    except ValueError:
        return ""
    if not isinstance(payload, dict):
        return ""
    selected = {
        key: payload[key]
        for key in ("error", "message", "details", "code")
        if key in payload and isinstance(payload[key], str | int | float | bool | list | dict)
    }
    if not selected:
        return ""
    detail = json.dumps(selected, sort_keys=True, default=str)
    if secret:
        detail = detail.replace(secret, "[REDACTED]")
    return scrub_secrets(detail, limit=500, extra_secrets=(secret,))


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _object_list(value: Any) -> list[dict[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _number(value: Any) -> float:
    number = _optional_number(value)
    return number if number is not None else 0.0


def _optional_number(value: Any) -> float | None:
    if isinstance(value, int | float) and not isinstance(value, bool):
        return max(0.0, float(value))
    return None
