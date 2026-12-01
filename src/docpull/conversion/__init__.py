"""Content conversion, extraction, frontmatter, and chunking."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .._lazy import lazy_exports

_LAZY_EXPORTS = {
    **{name: (".chunking", name) for name in ("Chunk", "TokenCounter", "chunk_markdown")},
    "MainContentExtractor": (".extractor", "MainContentExtractor"),
    **{name: (".markdown", name) for name in ("FrontmatterBuilder", "HtmlToMarkdown")},
    **{name: (".protocols", name) for name in ("ContentExtractor", "MarkdownConverter")},
    **{
        name: (".special_cases", target)
        for name, target in (
            ("DEFAULT_SPECIAL_CHAIN", "DEFAULT_CHAIN"),
            ("SpecialCaseExtractor", "SpecialCaseExtractor"),
            ("SpecialCaseResult", "SpecialCaseResult"),
            ("detect_source_type", "detect_source_type"),
            ("find_mdx_source_url", "find_mdx_source_url"),
            ("looks_like_spa", "looks_like_spa"),
        )
    },
}

__all__ = [
    "ContentExtractor",
    "MarkdownConverter",
    "SpecialCaseExtractor",
    "MainContentExtractor",
    "HtmlToMarkdown",
    "FrontmatterBuilder",
    "DEFAULT_SPECIAL_CHAIN",
    "SpecialCaseResult",
    "detect_source_type",
    "find_mdx_source_url",
    "looks_like_spa",
    "Chunk",
    "TokenCounter",
    "chunk_markdown",
]


__getattr__, __dir__ = lazy_exports(__name__, globals(), _LAZY_EXPORTS, __all__)


if TYPE_CHECKING:
    from .chunking import Chunk, TokenCounter, chunk_markdown
    from .extractor import MainContentExtractor
    from .markdown import FrontmatterBuilder, HtmlToMarkdown
    from .protocols import ContentExtractor, MarkdownConverter
    from .special_cases import (
        DEFAULT_CHAIN as DEFAULT_SPECIAL_CHAIN,
    )
    from .special_cases import (
        SpecialCaseExtractor,
        SpecialCaseResult,
        detect_source_type,
        find_mdx_source_url,
        looks_like_spa,
    )


assert set(_LAZY_EXPORTS) == set(__all__)
