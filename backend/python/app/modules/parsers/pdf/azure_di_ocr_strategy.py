"""OCR strategy for an org whose OCR provider is Azure AI Document Intelligence.

It sends the PDF and the list of its pages to ``AzureDocumentIntelligenceProvider`` (the contract every OCR backend
shares: ``recognize(pdf, page_numbers)`` returning an ``OcrResult``) and hands the lines back as one markdown text per
page, the shape the VLM strategy returns, so every route that reads scanned PDFs treats both providers the same way.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping
from typing import Any

from app.modules.ocr.azure_di import AzureDocumentIntelligenceProvider
from app.modules.ocr.limits import limits_from_env
from app.modules.parsers.pdf.ocr_handler import OCRStrategy


def _page_count(content: bytes) -> int:
    from app.modules.parsers.pdf.pdf_inspection import quick_facts
    from app.modules.parsers.pdf.pdfium_lock import PDFIUM_LOCK

    with PDFIUM_LOCK:
        return quick_facts(content, sample_pages=1).page_count


class AzureDIOCRStrategy(OCRStrategy):
    def __init__(
        self,
        logger: logging.Logger,
        entry: Mapping[str, Any],
        client_factory: Callable[[str, str], Any] | None = None,
    ) -> None:
        super().__init__(logger)
        self._provider = (
            AzureDocumentIntelligenceProvider(entry, client_factory)
            if client_factory is not None
            else AzureDocumentIntelligenceProvider(entry)
        )
        self.document_analysis_result: dict[str, Any] | None = None

    async def process_page(self, page) -> dict[str, Any]:  # noqa: ANN001
        raise NotImplementedError("Azure Document Intelligence reads the whole document at once")

    async def load_document(self, content: bytes) -> None:
        count = await asyncio.to_thread(_page_count, content)
        if count <= 0:
            self.document_analysis_result = {"pages": [], "unreadable_pages": []}
            return
        wanted = list(range(1, count + 1))
        result = await self._provider.recognize(content, wanted, timeout_s=limits_from_env().deadline_for(count))
        by_number = {p.page_number: p for p in result.pages}
        pages = [
            {"page_number": n, "markdown": by_number[n].text if n in by_number else ""} for n in wanted
        ]
        self.document_analysis_result = {
            "pages": pages,
            "unreadable_pages": sorted(set(result.failed_pages) | {n for n, _ in result.unread if n not in by_number}),
        }
