"""Pipeline steps for fetch, conversion, deduplication, and persistence."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..._lazy import lazy_exports

_LAZY_EXPORTS = {
    "ChunkStep": (".chunk", "ChunkStep"),
    "ConvertStep": (".convert", "ConvertStep"),
    "DedupStep": (".dedup", "DedupStep"),
    "FetchStep": (".fetch", "FetchStep"),
    "MetadataStep": (".metadata", "MetadataStep"),
    "RenderStep": (".render", "RenderStep"),
    "SaveStep": (".save", "SaveStep"),
    "JsonSaveStep": (".save_json", "JsonSaveStep"),
    "NdjsonSaveStep": (".save_ndjson", "NdjsonSaveStep"),
    "OkfSaveStep": (".save_okf", "OkfSaveStep"),
    **{
        name: (".save_sqlite", name)
        for name in ("SqliteSaveStep", "SqliteSearchResult", "search_sqlite_documents")
    },
    "ValidateStep": (".validate", "ValidateStep"),
}

__all__ = [
    "ChunkStep",
    "ConvertStep",
    "DedupStep",
    "FetchStep",
    "JsonSaveStep",
    "MetadataStep",
    "NdjsonSaveStep",
    "OkfSaveStep",
    "RenderStep",
    "SaveStep",
    "SqliteSaveStep",
    "SqliteSearchResult",
    "ValidateStep",
    "search_sqlite_documents",
]


__getattr__, __dir__ = lazy_exports(__name__, globals(), _LAZY_EXPORTS, __all__)


if TYPE_CHECKING:
    from .chunk import ChunkStep
    from .convert import ConvertStep
    from .dedup import DedupStep
    from .fetch import FetchStep
    from .metadata import MetadataStep
    from .render import RenderStep
    from .save import SaveStep
    from .save_json import JsonSaveStep
    from .save_ndjson import NdjsonSaveStep
    from .save_okf import OkfSaveStep
    from .save_sqlite import SqliteSaveStep, SqliteSearchResult, search_sqlite_documents
    from .validate import ValidateStep


assert set(_LAZY_EXPORTS) == set(__all__)
