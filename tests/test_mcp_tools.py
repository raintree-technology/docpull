"""Tests for the Python MCP tool layer (pure functions, no network)."""

from __future__ import annotations

import logging
import threading
import time

import pytest

import docpull.mcp.sources as mcp_sources
import docpull.mcp.tools as mcp_tools
from docpull.mcp.sources import (
    BUILTIN_SOURCES,
    all_sources,
    is_safe_library_name,
    load_user_sources,
    resolve_source,
)
from docpull.mcp.tools import (
    add_source,
    explain_routes,
    fetch_url,
    grep_docs,
    list_indexed,
    list_sources,
    read_doc,
    remove_source,
)
from docpull.security.url_validator import UrlValidationResult, UrlValidator


@pytest.fixture(autouse=True)
def deterministic_source_url_validation(monkeypatch):
    validator = UrlValidator(allowed_schemes={"https"}, resolver=lambda _hostname: ["93.184.216.34"])
    monkeypatch.setattr(mcp_sources, "_USER_SOURCE_URL_VALIDATOR", validator)
    monkeypatch.setattr(mcp_tools, "_ADD_SOURCE_VALIDATOR", validator)


def test_builtin_sources_include_common_libraries():
    assert "react" in BUILTIN_SOURCES
    assert "nextjs" in BUILTIN_SOURCES
    assert "anthropic" in BUILTIN_SOURCES
    assert "langchain" in BUILTIN_SOURCES


def test_resolve_rejects_raw_urls():
    assert resolve_source("https://example.com/") is None


def test_resolve_known_alias():
    src = resolve_source("react")
    assert src is not None
    assert src.url.startswith("https://")


def test_resolve_unknown_returns_none():
    assert resolve_source("this-does-not-exist-xyz") is None


def test_list_sources_renders_rows():
    result = list_sources()
    assert "react" in result.text
    assert result.is_error is False


def test_list_sources_filter_by_category():
    result = list_sources(category="ai")
    assert "anthropic" in result.text
    assert "react" not in result.text


def test_list_indexed_when_empty(tmp_path):
    result = list_indexed(docs_dir=tmp_path)
    assert "No fetched sources" in result.text or "No sources fetched" in result.text


def test_grep_docs_requires_fetched_content(tmp_path):
    # Empty dir: should error cleanly
    result = grep_docs("pattern", docs_dir=tmp_path / "missing")
    assert result.is_error is True


def test_grep_docs_finds_matches(tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir(parents=True)
    (lib / "a.md").write_text("line one\nHello world\nbye")
    result = grep_docs("Hello", docs_dir=tmp_path)
    assert "Hello world" in result.text
    assert result.is_error is False


def test_load_user_sources_missing_file(tmp_path):
    sources = load_user_sources(path=tmp_path / "does-not-exist.yaml")
    assert sources == {}


def test_load_user_sources_parses_yaml(tmp_path):
    path = tmp_path / "sources.yaml"
    path.write_text("""
sources:
  mydocs:
    url: https://example.com/docs
    description: My docs
    category: internal
    maxPages: 50
""")
    sources = load_user_sources(path=path)
    assert "mydocs" in sources
    assert sources["mydocs"].url == "https://example.com/docs"
    assert sources["mydocs"].max_pages == 50


def test_all_sources_merges_builtin_and_user(tmp_path, monkeypatch):
    path = tmp_path / "sources.yaml"
    path.write_text("sources:\n  custom1:\n    url: https://example.com\n")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    (tmp_path / "docpull-mcp").mkdir()
    (tmp_path / "docpull-mcp" / "sources.yaml").write_text(
        "sources:\n  custom1:\n    url: https://example.com\n    description: custom\n    category: user\n"
    )
    merged = all_sources()
    assert "react" in merged  # builtin present
    assert "custom1" in merged  # user present


def test_grep_docs_ranks_by_match_density(tmp_path):
    """Files with more matches should appear before files with fewer."""
    a = tmp_path / "lib_a"
    b = tmp_path / "lib_b"
    a.mkdir()
    b.mkdir()
    (a / "page.md").write_text("needle one\nneedle two\nneedle three\nfour\nfive")
    (b / "page.md").write_text("filler\nneedle one\nfiller")

    result = grep_docs("needle", docs_dir=tmp_path)
    assert result.is_error is False
    # File with 3 matches should appear before file with 1 match.
    a_idx = result.text.find("lib_a/page.md")
    b_idx = result.text.find("lib_b/page.md")
    assert a_idx >= 0 and b_idx >= 0
    assert a_idx < b_idx


def test_grep_docs_includes_context_lines(tmp_path):
    """Each match should include a line above and below by default."""
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "page.md").write_text("alpha\ntargeted\nbravo\ncharlie")

    result = grep_docs("targeted", docs_dir=tmp_path)
    assert "alpha" in result.text  # line before
    assert "bravo" in result.text  # line after
    assert "targeted" in result.text


def test_grep_docs_context_zero_disables_context(tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "page.md").write_text("alpha\ntargeted\nbravo")

    result = grep_docs("targeted", docs_dir=tmp_path, context=0)
    # The hit line is present but the surrounding lines are not.
    assert "targeted" in result.text
    assert "alpha" not in result.text


def test_list_indexed_reports_fetch_age(tmp_path):
    """list_indexed should surface a humanized age string when meta exists."""
    import json
    import time

    sub = tmp_path / "src"
    sub.mkdir()
    (sub / "index.md").write_text("body")

    meta = tmp_path / ".src.meta.json"
    meta.write_text(
        json.dumps(
            {
                "source": "src",
                "url": "https://x.test/",
                "fetched_at_epoch": time.time() - 3700,  # ~1h 1m ago
                "fetched_at": "2026-04-26T00:00:00",
                "page_count": 1,
            }
        )
    )

    result = list_indexed(docs_dir=tmp_path)
    assert "fetched 1h ago" in result.text


def test_list_indexed_keeps_fresh_sources_with_max_pages_fresh(tmp_path):
    """Freshness display should honor the same meta fields ensure_docs writes."""
    import json
    import time

    sub = tmp_path / "src"
    sub.mkdir()
    (sub / "index.md").write_text("body")

    meta = tmp_path / ".src.meta.json"
    meta.write_text(
        json.dumps(
            {
                "source": "src",
                "url": "https://x.test/",
                "schema_version": 1,
                "profile": "quick",
                "max_pages": 1,
                "fetched_at_epoch": time.time(),
                "fetched_at": "2026-04-26T00:00:00",
                "page_count": 1,
            }
        )
    )

    result = list_indexed(docs_dir=tmp_path)

    assert result.data is not None
    library = result.data["libraries"][0]
    assert library["name"] == "src"
    assert library["file_count"] == 1
    assert library["fresh"] is True
    assert library["fetched_at"] == "2026-04-26T00:00:00"
    assert library["age_seconds"] >= 0
    assert "(fresh)" in result.text


def test_resolve_profile_accepts_known_names():
    from docpull.mcp.tools import _resolve_profile
    from docpull.models.config import ProfileName

    assert _resolve_profile("rag") is ProfileName.RAG
    assert _resolve_profile("RAG") is ProfileName.RAG
    assert _resolve_profile(None) is ProfileName.RAG
    assert _resolve_profile("llm") is ProfileName.LLM


def test_resolve_profile_rejects_unknown():
    from docpull.mcp.tools import _resolve_profile

    try:
        _resolve_profile("bogus")
    except ValueError as err:
        assert "Unknown profile" in str(err)
    else:
        raise AssertionError("expected ValueError")


def test_resolve_profile_rejects_custom():
    """CUSTOM is a marker for ad-hoc config, not an agent-facing profile."""
    from docpull.mcp.tools import _resolve_profile

    with pytest.raises(ValueError, match="not exposed to agents"):
        _resolve_profile("custom")


# --- Security: SSRF ---------------------------------------------------


@pytest.mark.asyncio
async def test_fetch_url_rejects_http():
    result = await fetch_url("http://example.com/")
    assert result.is_error
    assert "rejected" in result.text.lower() or "scheme" in result.text.lower()


@pytest.mark.asyncio
async def test_fetch_url_rejects_file_scheme():
    result = await fetch_url("file:///etc/passwd")
    assert result.is_error


@pytest.mark.asyncio
async def test_fetch_url_rejects_localhost():
    result = await fetch_url("https://localhost/admin")
    assert result.is_error
    assert "localhost" in result.text.lower() or "rejected" in result.text.lower()


@pytest.mark.asyncio
async def test_fetch_url_rejects_metadata_ip():
    result = await fetch_url("https://169.254.169.254/latest/meta-data/")
    assert result.is_error


@pytest.mark.asyncio
async def test_fetch_url_rejects_private_ip():
    result = await fetch_url("https://10.0.0.1/")
    assert result.is_error


# --- Security: path traversal ----------------------------------------


def test_is_safe_library_name_rejects_traversal():
    assert is_safe_library_name("react")
    assert is_safe_library_name("react-19")
    assert is_safe_library_name("my.docs")
    assert not is_safe_library_name("..")
    assert not is_safe_library_name("../etc")
    assert not is_safe_library_name("a/b")
    assert not is_safe_library_name(".hidden")
    assert not is_safe_library_name("")
    assert not is_safe_library_name("a" * 200)


def test_grep_docs_rejects_traversal_library(tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / "a.md").write_text("hello")
    result = grep_docs("hello", library="../etc", docs_dir=tmp_path)
    assert result.is_error
    assert "Invalid library" in result.text


def test_grep_docs_skips_symlinked_markdown_escape(tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "safe.md").write_text("inside")
    secret = tmp_path / "secret.md"
    secret.write_text("SECRET_NEEDLE")
    (lib / "leak.md").symlink_to(secret)

    result = grep_docs("SECRET_NEEDLE", docs_dir=tmp_path)

    assert result.is_error is False
    assert result.data == {
        "pattern": "SECRET_NEEDLE",
        "total_matches": 0,
        "files": [],
        "truncated": False,
        "timed_out": False,
    }


def test_read_doc_rejects_traversal_library(tmp_path):
    (tmp_path / "real").mkdir()
    result = read_doc("../etc", "passwd", docs_dir=tmp_path)
    assert result.is_error


def test_read_doc_rejects_path_escape(tmp_path):
    """Even with a valid library name, path arg can't escape the lib root."""
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "a.md").write_text("inside")
    (tmp_path / "secret.md").write_text("outside")
    result = read_doc("lib", "../secret.md", docs_dir=tmp_path)
    assert result.is_error
    assert "escapes" in result.text.lower()


def test_read_doc_returns_full_file(tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "a.md").write_text("line1\nline2\nline3")
    result = read_doc("lib", "a.md", docs_dir=tmp_path)
    assert not result.is_error
    assert "line1" in result.text and "line3" in result.text


def test_read_doc_slices_lines(tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "a.md").write_text("\n".join(f"line{i}" for i in range(1, 11)))
    result = read_doc("lib", "a.md", docs_dir=tmp_path, line_start=3, line_end=5)
    assert not result.is_error
    assert "line3" in result.text and "line5" in result.text
    assert "line1" not in result.text
    assert "line7" not in result.text


def test_read_doc_slices_large_file(tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    large = lib / "large.md"
    large.write_text("first line\n" + ("x" * 1024 + "\n") * 1100)

    result = read_doc("lib", "large.md", docs_dir=tmp_path, line_start=1, line_end=1)

    assert not result.is_error
    assert result.data is not None
    assert result.data["text"] == "first line"
    assert result.data["line_start"] == 1
    assert result.data["line_end"] == 1
    assert result.data["total_lines"] == 1101


def test_read_doc_large_file_requires_bounded_slice(tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "large.md").write_text("first line\n" + ("x" * 1024 + "\n") * 1100)

    result = read_doc("lib", "large.md", docs_dir=tmp_path, line_start=1)

    assert result.is_error
    assert "Provide line_end" in result.text


def test_read_doc_missing_file(tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    result = read_doc("lib", "nope.md", docs_dir=tmp_path)
    assert result.is_error


# --- Security: ReDoS / oversized pattern ------------------------------


def test_grep_docs_rejects_oversized_pattern(tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "a.md").write_text("hello")
    result = grep_docs("a" * 1001, docs_dir=tmp_path)
    assert result.is_error
    assert "too long" in result.text.lower()


def test_grep_docs_rejects_invalid_regex(tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "a.md").write_text("hello")
    result = grep_docs("[unclosed", docs_dir=tmp_path)
    assert result.is_error
    assert "Invalid pattern" in result.text


def test_grep_docs_times_out_pathological_regex(tmp_path, monkeypatch):
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "a.md").write_text("a" * 20_000 + "!")
    monkeypatch.setattr("docpull.mcp.tools.GREP_LINE_TIMEOUT_SECONDS", 0.001)

    result = grep_docs(r"(a+)+$", docs_dir=tmp_path)

    assert result.is_error is False
    assert result.data["timed_out"] is True


# --- Robustness -------------------------------------------------------


def test_load_user_sources_logs_yaml_error(tmp_path, caplog):
    path = tmp_path / "sources.yaml"
    path.write_text(": : : not valid yaml [")
    with caplog.at_level(logging.WARNING, logger="docpull.mcp.sources"):
        sources = load_user_sources(path=path)
    assert sources == {}
    assert any("Failed to parse" in rec.message for rec in caplog.records)


def test_load_user_sources_rejects_unsafe_manual_entries(tmp_path, caplog, monkeypatch):
    class FakeValidator:
        def validate(self, url: str) -> UrlValidationResult:
            if "blocked.example" in url:
                return UrlValidationResult.invalid("blocked test host")
            return UrlValidationResult.valid()

    monkeypatch.setattr("docpull.mcp.sources._USER_SOURCE_URL_VALIDATOR", FakeValidator())
    path = tmp_path / "sources.yaml"
    path.write_text(
        """
sources:
  good:
    url: https://example.com/docs
    max_pages: "5"
  ../bad:
    url: https://example.com/docs
  plain_http:
    url: http://example.com/docs
  blocked:
    url: https://blocked.example/docs
  too_many:
    url: https://example.com/docs
    max_pages: 100001
"""
    )

    with caplog.at_level(logging.WARNING, logger="docpull.mcp.sources"):
        sources = load_user_sources(path=path)

    assert list(sources) == ["good"]
    assert sources["good"].max_pages == 5
    assert any("unsafe source name" in rec.message for rec in caplog.records)
    assert any("url must be an HTTPS URL" in rec.message for rec in caplog.records)
    assert any("blocked test host" in rec.message for rec in caplog.records)
    assert any("max_pages must be between" in rec.message for rec in caplog.records)


def test_partial_meta_treats_cache_as_stale(tmp_path):
    """A meta file marked partial=true should not be considered fresh."""
    import json
    import time

    from docpull.mcp.tools import _cache_fresh

    meta = tmp_path / ".x.meta.json"
    meta.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "fetched_at_epoch": time.time(),
                "page_count": 5,
                "partial": True,
            }
        )
    )
    assert _cache_fresh(meta) is False


def test_grep_docs_context_two_renders_two_lines(tmp_path):
    """`context=2` should render two lines above and below, not silently cap at 1."""
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "a.md").write_text("L1\nL2\nL3\nTARGET\nL5\nL6\nL7")
    result = grep_docs("TARGET", docs_dir=tmp_path, context=2)
    assert "L2" in result.text and "L3" in result.text
    assert "L5" in result.text and "L6" in result.text
    assert "L1" not in result.text
    assert "L7" not in result.text


def test_atomic_meta_write_no_tmp_left_behind(tmp_path):
    """After ``_write_meta``, no .tmp sibling should remain."""
    from docpull.mcp.tools import _write_meta

    meta = tmp_path / ".x.meta.json"
    _write_meta(meta, "x", "https://x.test", 3, profile="rag", max_pages=100)
    assert meta.exists()
    assert not (tmp_path / ".x.meta.json.tmp").exists()


# --- add_source / remove_source --------------------------------------


def test_add_source_writes_user_yaml(tmp_path):
    """add_source persists the new entry to sources.yaml under config_dir."""
    import yaml

    result = add_source(
        "mydocs",
        "https://example.com/docs",
        description="My internal docs",
        category="user",
        max_pages=100,
        config_dir=tmp_path,
    )
    assert not result.is_error
    yaml_path = tmp_path / "sources.yaml"
    assert yaml_path.exists()
    parsed = yaml.safe_load(yaml_path.read_text())
    assert parsed["sources"]["mydocs"]["url"] == "https://example.com/docs"
    assert parsed["sources"]["mydocs"]["max_pages"] == 100
    assert result.data == {
        "name": "mydocs",
        "url": "https://example.com/docs",
        "replaced": False,
        "shadowed_builtin": False,
        "config_path": str(yaml_path),
    }


def test_add_source_rejects_invalid_name(tmp_path):
    result = add_source("../bad", "https://example.com/", config_dir=tmp_path)
    assert result.is_error
    assert "Invalid source name" in result.text


def test_add_source_rejects_http(tmp_path):
    """SSRF guard: only HTTPS allowed."""
    result = add_source("plain", "http://example.com/", config_dir=tmp_path)
    assert result.is_error
    assert "rejected" in result.text.lower()


def test_add_source_rejects_localhost(tmp_path):
    result = add_source("local", "https://localhost/", config_dir=tmp_path)
    assert result.is_error


def test_add_source_rejects_private_ip(tmp_path):
    result = add_source("internal", "https://10.0.0.1/", config_dir=tmp_path)
    assert result.is_error


def test_add_source_refuses_builtin_without_force(tmp_path):
    # NB: URL must be DNS-resolvable because UrlValidator does live lookups.
    result = add_source("react", "https://example.com/", config_dir=tmp_path)
    assert result.is_error
    assert "builtin" in result.text.lower()


def test_add_source_force_overrides_builtin(tmp_path):
    result = add_source("react", "https://example.com/", force=True, config_dir=tmp_path)
    assert not result.is_error
    assert result.data["shadowed_builtin"] is True


def test_add_source_updates_existing_user_source(tmp_path):
    add_source("mydocs", "https://example.com/a", config_dir=tmp_path)
    result = add_source("mydocs", "https://example.com/b", config_dir=tmp_path)
    assert not result.is_error
    assert result.data["replaced"] is True


def test_add_source_rejects_oversized_description(tmp_path):
    result = add_source(
        "mydocs",
        "https://example.com/",
        description="x" * 1000,
        config_dir=tmp_path,
    )
    assert result.is_error


def test_add_source_rejects_unknown_category(tmp_path):
    result = add_source("mydocs", "https://example.com/", category="bogus", config_dir=tmp_path)
    assert result.is_error
    assert "category" in result.text.lower()


def test_remove_source_removes_user_entry(tmp_path):
    add_source("mydocs", "https://example.com/", config_dir=tmp_path)
    result = remove_source("mydocs", config_dir=tmp_path, docs_dir=tmp_path)
    assert not result.is_error
    assert result.data["removed"] is True
    assert result.data["cache_deleted"] is False


def test_remove_source_refuses_builtin(tmp_path):
    result = remove_source("react", config_dir=tmp_path, docs_dir=tmp_path)
    assert result.is_error
    assert "builtin" in result.text.lower()


def test_remove_source_with_delete_cache(tmp_path):
    add_source("mydocs", "https://example.com/", config_dir=tmp_path)
    cache = tmp_path / "mydocs"
    cache.mkdir()
    (cache / "page.md").write_text("hi")
    meta = tmp_path / ".mydocs.meta.json"
    meta.write_text("{}")

    result = remove_source("mydocs", delete_cache=True, config_dir=tmp_path, docs_dir=tmp_path)
    assert not result.is_error
    assert result.data["removed"] is True
    assert result.data["cache_deleted"] is True
    assert not cache.exists()
    assert not meta.exists()


def test_remove_source_unknown_no_op(tmp_path):
    result = remove_source("ghost", config_dir=tmp_path, docs_dir=tmp_path)
    # Not an error — just nothing to do.
    assert not result.is_error
    assert result.data["removed"] is False


def test_remove_source_rejects_traversal(tmp_path):
    result = remove_source("../etc", config_dir=tmp_path, docs_dir=tmp_path)
    assert result.is_error


def test_add_source_atomic_no_tmp_left_behind(tmp_path):
    add_source("mydocs", "https://example.com/", config_dir=tmp_path)
    assert (tmp_path / "sources.yaml").exists()
    assert not (tmp_path / "sources.yaml.tmp").exists()


# --- Structured output (outputSchema / structuredContent) ------------


def test_list_sources_structured_payload():
    result = list_sources()
    assert result.data is not None
    assert "sources" in result.data
    assert any(s["name"] == "react" for s in result.data["sources"])
    react = next(s for s in result.data["sources"] if s["name"] == "react")
    assert react["url"].startswith("https://")
    assert "category" in react


def test_list_sources_filtered_structured_payload():
    result = list_sources(category="ai")
    assert all(s["category"] == "ai" for s in result.data["sources"])


def test_list_indexed_structured_payload(tmp_path):
    sub = tmp_path / "lib"
    sub.mkdir()
    (sub / "page.md").write_text("hi")
    result = list_indexed(docs_dir=tmp_path)
    assert result.data is not None
    libs = result.data["libraries"]
    assert any(lib["name"] == "lib" and lib["file_count"] == 1 for lib in libs)


def test_list_indexed_empty_structured_payload(tmp_path):
    result = list_indexed(docs_dir=tmp_path / "missing")
    assert result.data == {"libraries": []}


def test_grep_docs_structured_payload(tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "a.md").write_text("alpha\nTARGET\nbravo")
    result = grep_docs("TARGET", docs_dir=tmp_path)
    assert result.data is not None
    assert result.data["pattern"] == "TARGET"
    assert result.data["total_matches"] == 1
    assert result.data["truncated"] is False
    assert result.data["timed_out"] is False
    files = result.data["files"]
    # path is library-relative (no library prefix), library is its own field
    assert files[0]["library"] == "lib"
    assert files[0]["path"] == "a.md"
    assert files[0]["matches"][0]["lineno"] == 2
    assert files[0]["matches"][0]["line"] == "TARGET"


def test_grep_docs_path_is_library_relative_in_subdir(tmp_path):
    """Files nested inside a library should still report library-relative path."""
    lib = tmp_path / "hono"
    (lib / "middleware").mkdir(parents=True)
    (lib / "middleware" / "basic-auth.md").write_text("alpha\nbasicAuth\nbravo")
    result = grep_docs("basicAuth", docs_dir=tmp_path)
    files = result.data["files"]
    assert files[0]["library"] == "hono"
    assert files[0]["path"] == "middleware/basic-auth.md"


def test_grep_to_read_doc_roundtrip(tmp_path):
    """Regression: grep_docs results must be directly usable as read_doc inputs.

    The contract (per the read_doc tool description) is that an agent can
    pass each grep result's `library` and `path` straight into read_doc.
    Prior to this fix grep returned `<library>/<path>` and read_doc
    re-prepended the library, producing a doubled prefix.
    """
    lib = tmp_path / "hono"
    (lib / "middleware").mkdir(parents=True)
    (lib / "middleware" / "basic-auth.md").write_text("intro\nbasicAuth example\nmore text\nfinal line")
    grep_result = grep_docs("basicAuth", docs_dir=tmp_path)
    file_hit = grep_result.data["files"][0]

    # Pass library + path verbatim — no manual munging.
    read_result = read_doc(file_hit["library"], file_hit["path"], docs_dir=tmp_path)
    assert read_result.is_error is False, read_result.text
    assert "basicAuth example" in read_result.data["text"]


def test_grep_to_read_doc_roundtrip_with_line_slice(tmp_path):
    """Roundtrip should also work with line-range slicing around the hit."""
    lib = tmp_path / "react"
    lib.mkdir()
    body = "\n".join(f"line{i}" for i in range(1, 21))  # line1..line20
    body = body.replace("line10", "needle here")
    (lib / "hooks.md").write_text(body)

    grep_result = grep_docs("needle", docs_dir=tmp_path)
    hit = grep_result.data["files"][0]
    match = hit["matches"][0]

    read_result = read_doc(
        hit["library"],
        hit["path"],
        docs_dir=tmp_path,
        line_start=match["lineno"] - 2,
        line_end=match["lineno"] + 2,
    )
    assert read_result.is_error is False
    assert "needle here" in read_result.data["text"]
    assert read_result.data["line_start"] == 8
    assert read_result.data["line_end"] == 12


def test_grep_docs_no_matches_structured_payload(tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "a.md").write_text("nothing here")
    result = grep_docs("ghost", docs_dir=tmp_path)
    assert result.data == {
        "pattern": "ghost",
        "total_matches": 0,
        "files": [],
        "truncated": False,
        "timed_out": False,
    }


def test_read_doc_structured_payload(tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "a.md").write_text("L1\nL2\nL3")
    result = read_doc("lib", "a.md", docs_dir=tmp_path)
    assert result.data is not None
    assert result.data["library"] == "lib"
    assert result.data["path"] == "a.md"
    assert result.data["text"] == "L1\nL2\nL3"
    assert result.data["total_lines"] == 3


def test_read_doc_sliced_structured_payload(tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "a.md").write_text("\n".join(f"L{i}" for i in range(1, 11)))
    result = read_doc("lib", "a.md", docs_dir=tmp_path, line_start=2, line_end=4)
    assert result.data["line_start"] == 2
    assert result.data["line_end"] == 4
    assert result.data["text"] == "L2\nL3\nL4"


def test_explain_routes_returns_cost_ordered_ladder():
    result = explain_routes()
    assert result.is_error is False
    assert result.data is not None
    route_names = [step["name"] for step in result.data["route_steps"]]
    # Cheapest-first ladder including the zero-dollar archive fallback.
    assert route_names[0] == "cache"
    assert "archive_fallback" in route_names
    for step in result.data["route_steps"]:
        assert step["cost_class"] in {"local", "paid-capable"}
    assert result.data["budget_semantics"]["budget_zero_blocks_paid_routes"] is True


def test_explain_routes_reports_provider_key_names_not_values(monkeypatch):
    monkeypatch.setenv("TAVILY_API_KEY", "secret-value-should-never-leak")
    result = explain_routes()
    assert "secret-value-should-never-leak" not in result.text
    tavily = [e for e in result.data["provider_keys"] if e["name"] == "TAVILY_API_KEY"]
    assert tavily and tavily[0]["configured"] is True
    assert "secret-value-should-never-leak" not in repr(result.data)


def test_explain_routes_lists_discovery_sources_for_url():
    result = explain_routes("https://docs.example.com/api")
    assert result.data["url"] == "https://docs.example.com/api"
    sources = [item["source"] for item in result.data["discovery_sources"]]
    assert "archive_fallback" in sources


def test_explain_routes_rejects_non_https_url():
    result = explain_routes("http://insecure.example.com")
    assert result.is_error is True


@pytest.mark.parametrize(
    "damage",
    ["  bad: [unclosed\n", "  bare: https://bare.example.com/\n", "  no_url:\n    max_pages: 3\n"],
)
def test_source_edits_refuse_a_sources_file_they_cannot_read_in_full(tmp_path, damage):
    for name in "abc":
        assert not add_source(name, f"https://{name}.example.com/", config_dir=tmp_path).is_error
    path = tmp_path / "sources.yaml"
    path.write_text(path.read_text() + damage)
    before = path.read_text()

    added = add_source("new", "https://new.example.com/", config_dir=tmp_path)
    removed = remove_source("a", config_dir=tmp_path)

    assert path.read_text() == before
    assert added.is_error and removed.is_error
    assert "sources.yaml" in added.text


@pytest.mark.parametrize("other", ["add", "remove"])
def test_overlapping_source_edits_both_stay(tmp_path, monkeypatch, other):
    """Each MCP client runs its own server against the same sources.yaml."""
    add_source("old", "https://old.example.com/", config_dir=tmp_path)
    read = mcp_tools._read_user_sources_raw

    def slow(path):
        entries = read(path)
        time.sleep(0.2)
        return entries

    monkeypatch.setattr(mcp_tools, "_read_user_sources_raw", slow)
    edits = [
        lambda: add_source("x", "https://x.example.com/", config_dir=tmp_path),
        (lambda: add_source("y", "https://y.example.com/", config_dir=tmp_path))
        if other == "add"
        else (lambda: remove_source("old", config_dir=tmp_path)),
    ]
    threads = [threading.Thread(target=edit, daemon=True) for edit in edits]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert set(read(tmp_path / "sources.yaml")) == ({"old", "x", "y"} if other == "add" else {"x"})
