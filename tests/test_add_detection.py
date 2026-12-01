"""`docpull add <anything>`: input normalization and source type detection."""

from __future__ import annotations

from pathlib import Path

import pytest

from docpull.cli import main
from docpull.project import add_sources, init_project, normalize_source_input


@pytest.mark.parametrize(
    ("value", "expected", "rule"),
    [
        ("https://www.npmjs.com/package/react", "npm:react", "npm_url"),
        ("https://www.npmjs.com/package/@types/node", "npm:@types/node", "npm_url"),
        ("https://pypi.org/project/requests/", "pypi:requests", "pypi_url"),
        ("https://doi.org/10.1145/3292500.3330701", "doi:10.1145/3292500.3330701", "doi_url"),
        ("https://arxiv.org/abs/2401.01234", "arxiv:2401.01234", "arxiv_url"),
        ("https://arxiv.org/pdf/2401.01234.pdf", "arxiv:2401.01234", "arxiv_url"),
        ("10.1038/nature12373", "doi:10.1038/nature12373", "bare_doi"),
        ("docs.stripe.com", "https://docs.stripe.com", "bare_domain"),
        ("stripe.com/docs/api", "https://stripe.com/docs/api", "bare_domain"),
        ("vercel/next.js", "vercel/next.js", None),
        ("data.csv", "data.csv", None),
        ("https://docs.stripe.com", "https://docs.stripe.com", None),
        ("stripe", "stripe", None),
    ],
)
def test_normalize_source_input(value: str, expected: str, rule: str | None) -> None:
    assert normalize_source_input(value) == (expected, rule)


@pytest.mark.parametrize(
    ("value", "source_type", "url"),
    [
        ("https://api.example.com/openapi.json", "openapi", "https://api.example.com/openapi.json"),
        ("https://api.example.com/v2/swagger.yaml", "openapi", "https://api.example.com/v2/swagger.yaml"),
        ("https://blog.example.com/feed", "feed", "https://blog.example.com/feed"),
        ("https://blog.example.com/rss.xml", "feed", "https://blog.example.com/rss.xml"),
        ("https://example.com/paper.pdf", "pdf", "https://example.com/paper.pdf"),
        ("https://pypi.org/project/requests", "package", "pypi:requests"),
        ("10.1038/nature12373", "paper", "doi:10.1038/nature12373"),
        ("https://github.com/vercel/next.js", "repo", "https://github.com/vercel/next.js"),
        ("docs.example.com/guide", "auto", "https://docs.example.com/guide"),
    ],
)
def test_add_detects_source_type(tmp_path: Path, value: str, source_type: str, url: str) -> None:
    init_project(name="detect", root=tmp_path)
    source = add_sources([value], root=tmp_path)["sources"][0]
    assert source["type"] == source_type
    assert source["url"] == url


def test_explicit_type_skips_normalization(tmp_path: Path) -> None:
    init_project(name="explicit", root=tmp_path)
    source = add_sources(["https://example.com/feed"], root=tmp_path, source_type="html")["sources"][0]
    assert source["type"] == "html"
    assert "detected" not in source


def test_add_cli_reports_detected_type(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    init_project(name="cli", root=tmp_path)
    monkeypatch.chdir(tmp_path)
    assert main(["add", "https://api.example.com/openapi.yaml"]) == 0
    assert "detected openapi" in capsys.readouterr().out
