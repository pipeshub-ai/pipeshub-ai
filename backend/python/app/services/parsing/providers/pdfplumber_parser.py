"""Parser provider wrapping PDFPlumber + OpenCV layout analyser."""
from __future__ import annotations

from typing import Any

from app.exceptions.indexing_exceptions import OcrRefusedError
from app.exceptions.non_retryable import NonRetryableError
from app.modules.parsers.pdf.page_ocr import must_propagate
from app.modules.parsers.pdf.pdfplumber_opencv_processor import PDFPlumberOpenCVProcessor
from app.services.parsing.interface import (
    IParser,
    ParseError,
    ParseErrorCode,
    ParseResult,
    ParserProvider,
)
from app.services.parsing.text_fallback import INDEXING_NOTE_KEY
from app.utils.user_errors import page_detection_failed_note, unreadable_pages_note


class PdfPlumberParser:
    """Wraps :class:`PDFPlumberOpenCVProcessor`."""

    def __init__(self, processor: PDFPlumberOpenCVProcessor) -> None:
        self._processor = processor

    def supported_formats(self) -> list[str]:
        return ["pdf"]

    async def parse(
        self,
        content: bytes,
        record_name: str,
        config: dict[str, Any] | None = None,
    ) -> ParseResult:
        record_name_pdf = record_name if record_name.lower().endswith(".pdf") else f"{record_name}.pdf"
        try:
            parsed = await self._processor.parse_document_with_page_ocr(record_name_pdf, content)
            block_containers = await self._processor.create_blocks(
                parsed.pages,
                skip_llm_enrichment=bool((config or {}).get("skip_table_enrichment")),
            )
        except Exception as e:
            if isinstance(e, (NonRetryableError, OcrRefusedError)) or must_propagate(e):
                # A deliberate stop (a table model call refused for good, a record deleted mid-run, page OCR refused
                # before it sent anything) or a wait (the settings store, the model provider or the parse pool) is not
                # a file OCR could read better, and not an empty page. A refusal keeps its reason for the record.
                raise
            # A ParseError lets SmartPDFParser fall back to OCR, as the in-process path does.
            raise ParseError(
                ParseErrorCode.PARSE_FAILED,
                f"PdfPlumber+OpenCV failed on '{record_name}': {e}",
            ) from e
        if block_containers is None:
            raise ParseError(
                ParseErrorCode.PARSE_FAILED,
                f"PdfPlumber+OpenCV returned empty result for '{record_name}'",
            )
        metadata: dict[str, Any] = {"record_name": record_name}
        if parsed.ocr_pages:
            metadata["ocr_pages"] = parsed.ocr_pages
        if parsed.detection_failed:
            metadata[INDEXING_NOTE_KEY] = page_detection_failed_note()
        elif parsed.unread_pages:
            metadata[INDEXING_NOTE_KEY] = unreadable_pages_note(parsed.unread_pages)
        return ParseResult(
            block_container=block_containers,
            provider_used=ParserProvider.DEFAULT,
            metadata=metadata,
        )

assert isinstance(PdfPlumberParser.__new__(PdfPlumberParser), IParser)
