"""Tests for URL and meta tag version inference."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from docpull.pipeline.base import PageContext
from docpull.pipeline.steps import convert as convert_module
from docpull.pipeline.steps.convert import ConvertStep
from docpull.url_versions import infer_version


@pytest.mark.parametrize(
    ("url", "version"),
    [
        ("https://example.com/v2/guide", "2"),
        ("https://example.com/api/v2.1/users", "2.1"),
        ("https://example.com/docs/V1.4.x/intro", "1.4.x"),
        ("https://example.com/docs/2.x/intro", "2.x"),
        ("https://example.com/docs/3.1/intro", "3.1"),
        ("https://example.com/docs/3/intro", "3"),
        ("https://example.com/docs/react/18.2/hooks", "18.2"),
        ("https://example.com/en/5.0/topics/", "5.0"),
        ("https://example.com/pt-br/4.2/ref/", "4.2"),
        ("https://docs.python.org/3.12/library/json.html", "3.12"),
        ("https://docs.python.org/3/library/json.html", "3"),
        ("https://example.com/pkg@1.4/readme", "1.4"),
        ("https://example.com/@scope/pkg@v2.0.1/readme", "2.0.1"),
        ("https://example.com/reference/1.2.3", "1.2.3"),
        ("https://example.com/docs/3.1/intro?version=9.9#v8", "3.1"),
        ("https://example.com/docs/1.0.x/", "1.0.x"),
    ],
)
def test_url_versions(url: str, version: str) -> None:
    assert infer_version(url) == (version, "url")


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/docs/guide",
        "https://example.com/en/stable/intro/",
        "https://example.com/en/latest/api/v2/",
        "https://example.com/docs/current/3.1/",
        "https://example.com/blog/2024/05/post",
        "https://example.com/docs/2024/05/notes",
        "https://example.com/docs/2026.1/intro",
        "https://example.com/docs/12345/intro",
        "https://example.com/docs/123/intro",
        "https://example.com/docs/articles/12/intro",
        "https://example.com/docs/05/intro",
        "https://example.com/3.1/intro",
        "https://example.com/products/3/item",
        "https://example.com/v2024/notes",
        "https://example.com/docs/guide?v=2",
        "https://example.com/docs/guide#v2",
        "https://docs.example.com/2024/05/",
        "https://example.com/docs/1.2.3.4/",
        "not a url",
        "",
    ],
)
def test_url_non_versions(url: str) -> None:
    assert infer_version(url) is None


@pytest.mark.parametrize(
    ("html", "version"),
    [
        ('<meta name="docsearch:version" content="2.1">', "2.1"),
        ("<meta content='v3.0.0' name='docsearch:version'>", "3.0.0"),
        ('<meta name="docsearch:version" content="current,2.1">', "2.1"),
        ('<meta name="docsearch:docusaurus_tag" content="docs-default-2.1">', "2.1"),
        ('<meta name="version" content="1.4.0-beta.1">', "1.4.0-beta.1"),
        (
            b'<meta name="version" content="9.0"><meta name="docsearch:docusaurus_tag" content="docs-x-1.0">'
            b'<meta name="docsearch:version" content="2.0">',
            "2.0",
        ),
        (
            '<meta name="version" content="9.0"><meta name="docsearch:docusaurus_tag" content="docs-x-1.0">',
            "1.0",
        ),
    ],
)
def test_meta_versions(html: str | bytes, version: str) -> None:
    assert infer_version("https://example.com/guide", html) == (version, "meta")


def test_meta_wins_over_url_and_bad_meta_falls_back() -> None:
    meta = '<meta name="docsearch:version" content="4.0">'
    assert infer_version("https://example.com/docs/3.1/x", meta) == ("4.0", "meta")
    for html in (
        '<meta name="docsearch:version" content="current">',
        '<meta name="docsearch:docusaurus_tag" content="docs-default-current">',
        '<meta name="version" content="not a version">',
        '<meta name="description" content="2.0">',
        "",
    ):
        assert infer_version("https://example.com/docs/3.1/x", html) == ("3.1", "url")


def _ctx(url: str, html: bytes, metadata: dict[str, Any] | None = None) -> PageContext:
    ctx = PageContext(url=url, output_path=Path("page.md"))
    ctx.html = html
    ctx.metadata = dict(metadata or {})
    return ctx


_PAGE = (
    b"<html><head><title>Intro</title><meta name='docsearch:version' content='2.1'>"
    b"</head><body><main><h1>Intro</h1><p>Install the tool and run it. " + b"More words here. " * 20 + b"</p>"
    b"</main></body></html>"
)


def test_apply_version_metadata_respects_declared() -> None:
    inferred = _ctx("https://example.com/docs/3.1/x", _PAGE)
    convert_module._apply_version_metadata(inferred)
    assert inferred.metadata["version"] == "2.1"
    assert inferred.metadata["version_source"] == "meta"
    assert inferred.metadata["version_rule"].startswith("meta.")

    declared = _ctx("https://example.com/docs/3.1/x", _PAGE, {"version": "7"})
    convert_module._apply_version_metadata(declared)
    assert declared.metadata == {"version": "7", "version_source": "declared"}

    keep_source = _ctx("https://example.com/x", b"", {"version": "7", "version_source": "config"})
    convert_module._apply_version_metadata(keep_source)
    assert keep_source.metadata["version_source"] == "config"

    none = _ctx("https://example.com/guide", b"<html></html>")
    convert_module._apply_version_metadata(none)
    assert "version" not in none.metadata and "version_source" not in none.metadata


def test_convert_sets_version_without_changing_markdown(monkeypatch: pytest.MonkeyPatch) -> None:
    url = "https://example.com/docs/3.1/intro"
    with_version = asyncio.run(ConvertStep().execute(_ctx(url, _PAGE)))
    monkeypatch.setattr(convert_module, "infer_version_detail", lambda *_args: None)
    without = asyncio.run(ConvertStep().execute(_ctx(url, _PAGE)))

    assert "version" not in without.metadata
    assert with_version.metadata["version"] == "2.1"
    assert with_version.metadata["version_source"] == "meta"
    assert with_version.markdown == without.markdown
    assert with_version.markdown and "version" not in with_version.markdown.split("---")[1]
    assert "version" not in convert_module._FRONTMATTER_METADATA_KEYS
    assert "version_source" not in convert_module._FRONTMATTER_METADATA_KEYS


def test_project_version_pattern_overrides_guess_but_not_declared() -> None:
    import pytest as _pytest
    from pydantic import ValidationError

    from docpull.project import ProjectSource, _normalize_project_record, _source_fetch_options

    source = ProjectSource(name="docs", url="https://example.com/docs", version_pattern=r"/release-(\d+)/")
    guessed = {
        "url": "https://example.com/release-7/intro",
        "metadata": {"version": "1", "version_source": "url"},
    }
    declared = {
        "url": "https://example.com/release-7/intro",
        "metadata": {"version": "9", "version_source": "declared"},
    }
    assert _normalize_project_record(guessed, source)["metadata"]["version"] == "7"
    assert _normalize_project_record(guessed, source)["metadata"]["version_source"] == "pattern"
    assert _normalize_project_record(declared, source)["metadata"]["version"] == "9"
    assert _source_fetch_options(source)["version_pattern"] == r"/release-(\d+)/"
    assert "version_pattern" not in _source_fetch_options(ProjectSource(name="d", url="https://example.com"))
    for bad in (r"/release-\d+/", r"(a)(b)", r"(unclosed"):
        with _pytest.raises(ValidationError):
            ProjectSource(name="docs", url="https://example.com", version_pattern=bad)


@pytest.mark.parametrize(
    ("url", "html", "rule"),
    [
        ("https://e.com/x", '<meta name="docsearch:version" content="2.1">', "meta.docsearch_version"),
        (
            "https://e.com/x",
            '<meta name="docsearch:docusaurus_tag" content="docs-default-3.0">',
            "meta.docusaurus_tag",
        ),
        ("https://e.com/x", '<meta name="version" content="1.2">', "meta.version"),
        ("https://e.com/v2/guide", None, "url.prefixed_v"),
        ("https://pkg.go.dev/github.com/a/b@v1.9.1", None, "url.at_segment"),
        ("https://www.postgresql.org/docs/16/sql.html", None, "url.after_docs"),
        ("https://docs.djangoproject.com/en/5.0/topics/", None, "url.after_language"),
        ("https://pandas.pydata.org/pandas-docs/version/1.5/", None, "url.after_version"),
        ("https://docs.pydantic.dev/2.6/concepts/", None, "url.docs_host"),
        ("https://docs.openshift.com/container-platform/4.15/welcome/", None, "url.docs_host_product"),
        ("https://dev.mysql.com/doc/refman/8.0/en/select.html", None, "url.docs_product"),
    ],
)
def test_infer_version_detail_names_the_rule(url: str, html: str | None, rule: str) -> None:
    from docpull.url_versions import infer_version_detail

    detail = infer_version_detail(url, html)
    assert detail is not None and detail["rule"] == rule
    assert (detail["version"], detail["source"]) == infer_version(url, html)


@pytest.mark.parametrize(
    "url",
    [
        "https://nodejs.org/en/blog/release/v20.11.0",
        "https://github.com/vercel/next.js/releases/tag/v14.1.0",
        "https://docs.example.com/changelog/v2.3.0",
        "https://www.postgresql.org/docs/release/16.2/",
        "https://www.typescriptlang.org/docs/handbook/2/basic-types.html",
        "https://www.example.com/users/id/12",
    ],
)
def test_release_pages_chapters_and_ids_are_unversioned(url: str) -> None:
    from docpull.url_versions import infer_version_detail

    assert infer_version(url) is None
    assert infer_version_detail(url) is None


def test_version_tree_before_a_release_segment_still_counts() -> None:
    assert infer_version("https://docs.python.org/3.13/whatsnew/3.13.html") == ("3.13", "url")


def test_project_version_inference_off_keeps_declared_and_pattern() -> None:
    from docpull.project import (
        ProjectSource,
        _normalize_project_record,
        _source_fetch_options,
    )

    off = ProjectSource(name="docs", url="https://example.com/docs", version_inference="off")
    for source in ("url", "meta"):
        record = {
            "url": "https://example.com/docs/v2/intro",
            "metadata": {"version": "2", "version_source": source, "version_rule": "url.prefixed_v"},
        }
        metadata = _normalize_project_record(record, off)["metadata"]
        assert not {"version", "version_source", "version_rule"} & set(metadata)
    declared = {
        "url": "https://example.com/docs/v2",
        "metadata": {"version": "9", "version_source": "declared"},
    }
    assert _normalize_project_record(declared, off)["metadata"]["version"] == "9"
    patterned = off.model_copy(update={"version_pattern": r"/v(\d+)/"})
    guessed = {
        "url": "https://example.com/docs/v2/intro",
        "metadata": {"version": "2", "version_source": "url"},
    }
    assert _normalize_project_record(guessed, patterned)["metadata"]["version_source"] == "pattern"

    assert _source_fetch_options(off) == {"version_inference": "off"}
    auto = ProjectSource(name="docs", url="https://example.com/docs")
    assert auto.version_inference == "auto"
    assert _source_fetch_options(auto) == {}
    kept = {"url": "https://example.com/docs/v2/intro", "metadata": {"version": "2", "version_source": "url"}}
    assert _normalize_project_record(kept, auto)["metadata"]["version"] == "2"


def test_version_inference_auto_stays_out_of_docpull_yaml(tmp_path: Path) -> None:
    from docpull.project import add_source, init_project, load_project_config, save_project_config

    init_project(name="demo", root=tmp_path)
    add_source("https://example.com/docs", name="docs", root=tmp_path)
    text = (tmp_path / "docpull.yaml").read_text(encoding="utf-8")
    assert "version_inference" not in text
    config = load_project_config(tmp_path)
    source = config.sources[0].model_copy(update={"version_inference": "off"})
    save_project_config(tmp_path, config.model_copy(update={"sources": [source]}))
    text = (tmp_path / "docpull.yaml").read_text(encoding="utf-8")
    assert "version_inference: 'off'" in text
    assert load_project_config(tmp_path).sources[0].version_inference == "off"
    # Hand-written YAML usually leaves ``off`` unquoted, which YAML 1.1 reads as false.
    (tmp_path / "docpull.yaml").write_text(
        text.replace("version_inference: 'off'", "version_inference: off"), encoding="utf-8"
    )
    assert load_project_config(tmp_path).sources[0].version_inference == "off"
