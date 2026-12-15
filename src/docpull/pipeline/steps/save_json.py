"""JsonSaveStep - JSON output pipeline step with streaming writes."""

from __future__ import annotations

import contextlib
import json
import logging
from pathlib import Path
from typing import IO

from ..._fileutil import atomic_open, atomic_write_text
from ...models.document import DocumentRecord
from ...models.events import EventType, FetchEvent
from ...models.run import RunIdentity
from ...output_contract import OUTPUT_CONTRACT_SCHEMA_VERSION, document_context_fields
from ...time_utils import utc_now_iso
from ..base import EventEmitter, PageContext
from ..manifest import CorpusManifest

logger = logging.getLogger(__name__)


class JsonSaveStep:
    """
    Pipeline step that streams documents to a JSON file.

    Uses streaming writes to avoid holding all documents in memory.
    Each document is written immediately, with the final structure
    assembled on finalize().

    The output format is:
    {
        "generated_at": "...",
        "document_count": N,
        "documents": [...]
    }

    Example:
        json_step = JsonSaveStep(base_output_dir=Path("./docs"))

        # Execute for each page (streams to temp file)
        for url in urls:
            ctx = await json_step.execute(ctx)

        # Finalize to complete the JSON file
        json_step.finalize()
    """

    name = "save_json"

    def __init__(
        self,
        base_output_dir: Path,
        filename: str = "documents.json",
        run_identity: RunIdentity | None = None,
    ) -> None:
        """
        Initialize the JSON save step.

        Args:
            base_output_dir: Directory to write the JSON file
            filename: Name of the output JSON file
        """
        self._base_dir = base_output_dir.resolve()
        self._output_file = self._base_dir / filename
        self._document_count = 0
        self._temp_file: IO[str] | None = None
        # Holds the open atomic_open() context: closing it fsyncs the temp file
        # and replaces the output; aborting it removes the temp file.
        self._temp_stack: contextlib.ExitStack | None = None
        self._first_doc = True
        self._run_identity = run_identity
        self._manifest = CorpusManifest(
            self._base_dir,
            output_format="json",
            run_identity=run_identity,
        )

    def _ensure_temp_file(self) -> IO[str]:
        """Create temp file for streaming writes if not already open."""
        if self._temp_file is None:
            stack = contextlib.ExitStack()
            handle: IO[str] = stack.enter_context(atomic_open(self._output_file, "w"))
            self._temp_file = handle
            self._temp_stack = stack
            handle.write('{\n  "documents": [\n')
            self._first_doc = True
            return handle
        return self._temp_file

    async def execute(
        self,
        ctx: PageContext,
        emit: EventEmitter | None = None,
    ) -> PageContext:
        """
        Execute the JSON streaming step.

        Args:
            ctx: Page context with content to save
            emit: Optional callback to emit events

        Returns:
            PageContext (unchanged)
        """
        if ctx.should_skip or not ctx.markdown:
            return ctx

        record = DocumentRecord.from_page(
            url=ctx.url,
            title=ctx.title,
            content=ctx.markdown,
            metadata=ctx.metadata,
            extraction=ctx.extraction_info,
            source_type=ctx.source_type,
            run_identity=self._run_identity,
            **document_context_fields(ctx, output_format="json"),
        )
        doc = record.model_dump(mode="json", exclude_none=True)
        self._manifest.add_record(record, self._output_file)

        f = self._ensure_temp_file()

        if not self._first_doc:
            f.write(",\n")
        self._first_doc = False

        doc_json = json.dumps(doc, indent=2, ensure_ascii=False)
        indented = "\n".join("    " + line for line in doc_json.split("\n"))
        f.write(indented)

        self._document_count += 1
        ctx.persisted_path = self._output_file

        if emit:
            emit(
                FetchEvent(
                    type=EventType.PAGE_SAVED,
                    url=ctx.url,
                    message=f"Streamed to JSON ({self._document_count} docs)",
                )
            )

        return ctx

    def finalize(self) -> Path:
        """
        Complete the JSON file and move to final location.

        Returns:
            Path to the written JSON file
        """
        if self._temp_file is None:
            # No documents written - create empty structure
            self._base_dir.mkdir(parents=True, exist_ok=True)
            output = {
                "schema_version": OUTPUT_CONTRACT_SCHEMA_VERSION,
                "output_contract_version": OUTPUT_CONTRACT_SCHEMA_VERSION,
                "generated_at": utc_now_iso(),
                "run": self._run_identity.model_dump(mode="json") if self._run_identity else None,
                "document_count": 0,
                "documents": [],
            }
            atomic_write_text(self._output_file, json.dumps(output, indent=2, ensure_ascii=False))
            self._manifest.finalize()
            logger.info(f"Saved 0 documents to {self._output_file}")
            return self._output_file

        stack = self._temp_stack
        try:
            self._temp_file.write("\n  ],\n")
            self._temp_file.write(f'  "schema_version": {OUTPUT_CONTRACT_SCHEMA_VERSION},\n')
            self._temp_file.write(f'  "output_contract_version": {OUTPUT_CONTRACT_SCHEMA_VERSION},\n')
            self._temp_file.write(f'  "generated_at": "{utc_now_iso()}",\n')
            if self._run_identity:
                run_json = json.dumps(self._run_identity.model_dump(mode="json"), ensure_ascii=False)
                self._temp_file.write(f'  "run": {run_json},\n')
            self._temp_file.write(f'  "document_count": {self._document_count}\n')
            self._temp_file.write("}\n")
        except BaseException:
            self._abort_temp_file()
            raise
        self._temp_file = None
        self._temp_stack = None
        if stack is not None:
            stack.close()  # fsync, then atomically replace the output file
        self._manifest.finalize()
        logger.info(f"Saved {self._document_count} documents to {self._output_file}")
        return self._output_file

    def _abort_temp_file(self) -> None:
        """Drop the streamed temp file without touching the output file."""
        stack, self._temp_stack, self._temp_file = self._temp_stack, None, None
        if stack is None:
            return
        try:
            stack.__exit__(RuntimeError, RuntimeError("JSON output aborted"), None)
        except Exception:  # noqa: BLE001 - cleanup must not mask the original failure
            logger.warning("Could not remove temporary JSON output for %s", self._output_file, exc_info=True)

    def __del__(self) -> None:
        """Clean up temp file if not finalized."""
        if getattr(self, "_temp_stack", None) is not None:
            self._abort_temp_file()

    @property
    def document_count(self) -> int:
        """Return the number of saved documents."""
        return self._document_count
