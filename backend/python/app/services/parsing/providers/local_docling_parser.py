"""Parser provider using the local (in-process) Docling library.

Handles PDF, DOCX, PPTX, MD without an external HTTP call.
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from app.config import file_types
from app.modules.parsers.pdf.docling_processor import (
    DoclingProcessor,
    lease_scope,
    recycled_conversions_enabled,
    worker_priced_by_caller,
)
from app.services.parsing.interface import (
    IParser,
    ParseError,
    ParseErrorCode,
    ParseResult,
    ParserProvider,
)
from app.utils.lazy_heavy import ensure_docling

# The parsing route's own wait for a slot: a conversion that cannot get a lane in that
# time is answered as backpressure instead of holding the request open.
LEASE_WAIT_SECONDS = 120.0

_SUPPORTED_FORMATS = list(file_types.DOCLING_FORMATS)

# doc and ppt arrive converted upstream, so they are named .docx and .pptx.
_FORMAT_EXTS = file_types.DOCLING_NAME_EXTENSIONS


def _is_conversion_error(exc: BaseException) -> bool:
    """Docling's ``ConversionError``, found by name so that a recycled conversion does not import docling here."""
    return any(cls.__name__ == "ConversionError" for cls in type(exc).__mro__)


class LocalDoclingParser:
    """Wraps :class:`DoclingProcessor` for in-process Docling parsing."""

    def __init__(self, docling_processor: DoclingProcessor) -> None:
        self._processor = docling_processor

    def supported_formats(self) -> list[str]:
        return list(_SUPPORTED_FORMATS)

    async def parse(
        self,
        content: bytes,
        record_name: str,
        config: dict[str, Any] | None = None,
    ) -> ParseResult:
        ext = Path(record_name).suffix.lower().lstrip(".")
        target_ext = _FORMAT_EXTS.get(ext, Path(record_name).suffix)
        stem = Path(record_name).stem
        doc_name = f"{stem}{target_ext}"

        # Recycled: the conversion runs in a worker that exits when idle, so this process never imports docling.
        recycled = recycled_conversions_enabled()
        if not recycled:
            await ensure_docling()

        try:
            with lease_scope(LEASE_WAIT_SECONDS):
                with worker_priced_by_caller():
                    conv_res = await self._processor.parse_document(doc_name, content)
        except Exception as exc:
            if not _is_conversion_error(exc):
                raise
            msg = str(exc)
            if "File format not allowed" in msg:
                code = ParseErrorCode.UNSUPPORTED_FORMAT
            else:
                code = ParseErrorCode.PARSE_FAILED
            raise ParseError(
                code,
                msg,
                details={"record_name": record_name},
            ) from exc

        if conv_res is None or conv_res is False:
            raise ParseError(
                ParseErrorCode.PARSE_FAILED,
                f"Local Docling processor returned empty result for '{record_name}'",
            )

        raw_document = await asyncio.to_thread(conv_res.model_dump_json)
        return ParseResult(
            raw_document=raw_document,
            provider_used=ParserProvider.DOCLING,
            metadata={"record_name": record_name},
        )


assert isinstance(LocalDoclingParser.__new__(LocalDoclingParser), IParser)
