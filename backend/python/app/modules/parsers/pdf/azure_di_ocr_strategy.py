"""OCR strategy for an org whose OCR provider is Azure AI Document Intelligence.

It sends the PDF and the list of its pages to ``AzureDocumentIntelligenceProvider`` (the contract every OCR backend
shares: ``recognize(pdf, page_numbers)`` returning an ``OcrResult``) and hands the lines back as one markdown text per
page, the shape the VLM strategy returns, so every route that reads scanned PDFs treats both providers the same way.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, Final

from app.exceptions.indexing_exceptions import OcrRefusedError
from app.modules.ocr.azure_di import AzureDocumentIntelligenceProvider
from app.modules.parsers.pdf.ocr_handler import OCRStrategy
from app.utils.env_config import env_float, env_int
from app.utils.user_errors import FILE_TOO_LARGE

if TYPE_CHECKING:
    import logging
    from collections.abc import Callable, Mapping

# Seconds Azure may take for a whole document. 0 (the default) derives it from the page count: ``BASE + PER_PAGE * pages``.
# Independent of the local OCR settings (``OCR_JOBS`` and the like), which size CPU engines, not a remote service.
TIMEOUT_ENV: Final = "AZURE_DI_DOCUMENT_TIMEOUT_SECONDS"
BASE_TIMEOUT_S: Final = 60.0
PER_PAGE_TIMEOUT_S: Final = 3.0
# The most pages one document may have for Azure to read (the same default as the model route's ``VLM_OCR_MAX_PAGES``): a
# document is sent whole, and sent again, and billed again, when a call times out.
MAX_PAGES_ENV: Final = "AZURE_DI_MAX_PAGES"
DEFAULT_MAX_PAGES: Final = 500


def document_timeout_s(pages: int) -> float:
    """The deadline for reading ``pages`` pages: the environment's, else ``60 s + 3 s per page``."""
    fixed = env_float(TIMEOUT_ENV, 0.0, low=0.0, high=86400.0)
    return fixed if fixed > 0 else BASE_TIMEOUT_S + PER_PAGE_TIMEOUT_S * pages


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
        max_pages = max(1, env_int(MAX_PAGES_ENV, DEFAULT_MAX_PAGES))
        if count > max_pages:
            raise OcrRefusedError(
                f"The file is too large for OCR: {count} pages, more than the {max_pages} read with OCR ({MAX_PAGES_ENV})",
                user_reason=FILE_TOO_LARGE,
                details={"pages": count, "max_pages": max_pages},
            )
        wanted = list(range(1, count + 1))
        result = await self._provider.recognize(content, wanted, timeout_s=document_timeout_s(count))
        by_number = {p.page_number: p for p in result.pages}
        pages = [
            {"page_number": n, "markdown": by_number[n].text if n in by_number else ""} for n in wanted
        ]
        self.document_analysis_result = {
            "pages": pages,
            "unreadable_pages": sorted(set(result.failed_pages) | {n for n, _ in result.unread if n not in by_number}),
        }
