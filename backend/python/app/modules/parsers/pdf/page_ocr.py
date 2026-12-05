"""OCR for the pages of a text-layer PDF whose content has no text layer.

The whole-document OCR check answers for a document, so a page whose text is drawn as outlines (a
schedule, a chart with its labels) inside a document that is otherwise text is never read: it has
about as many characters as a page number and thousands of curves. ``ocr_textless_pages`` finds those
pages (``pdf_inspection.textless_pages``), reads only them with the configured VLM OCR and replaces
each page's text regions with the OCR text (pictures stay), so page order, page numbers and every other page stay as they were.

In a Private AI mode this step sends nothing: the generic OCR route (``app.modules.ocr``) already decided every page
with the same drawn-content score and read these pages with the mode's own provider before the layout parse.
"""
from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Optional

from app.config.constants.ai_models import OCRProvider
from app.config.constants.service import config_node_constants
from app.exceptions.indexing_exceptions import AISettingsUnavailableError
from app.modules.parsers import parse_pool
from app.modules.parsers.pdf.ocr_handler import OCRHandler
from app.modules.parsers.pdf.opencv_layout_analyzer import (
    LayoutRegion,
    LayoutRegionType,
)
from app.modules.parsers.pdf.pdf_inspection import extract_pages, textless_pages
from app.modules.pipeline.ai_mode import indexing_mode
from app.services.resource_governor.kinds import ParseKind
from app.utils.aimodels import is_multimodal_llm
from app.utils.env_config import env_int
from app.utils.spool import SpoolHandle

if TYPE_CHECKING:
    import logging

    from app.config.configuration_service import ConfigurationService
    from app.modules.parsers.pdf.layout_pages import ParsedPageData

# At most this many pages of one document are read by OCR; 0 turns the step off.
PAGE_OCR_MAX_PAGES_ENV = "PDF_PAGE_OCR_MAX_PAGES"
DEFAULT_PAGE_OCR_MAX_PAGES = 25

_PARAGRAPH_SPLIT_RE = re.compile(r"\n\s*\n")


def _must_propagate(error: Exception) -> bool:
    """True for the errors that send the record back instead of indexing it without these pages.

    A settings store that did not answer, a parse the pool gave up on, and a parse that waited out its
    slot are all retried; nothing has been indexed yet, so the pages are read on the next attempt.
    """
    from app.services.messaging.consumer_concurrency import RequeueWithoutAttempt

    return isinstance(error, (AISettingsUnavailableError, parse_pool.ParseAbandonedError, RequeueWithoutAttempt))


def _textless_pages_of_file(path: str, max_pages: int) -> tuple[list[int], int]:
    """``textless_pages`` of a file on disk, read in the worker (the job carries the path, not the file)."""
    with open(path, "rb") as f:
        return textless_pages(f.read(), max_pages)


def _extract_pages_of_file(path: str, page_numbers: list[int]) -> bytes:
    """``extract_pages`` of a file on disk, read in the worker."""
    with open(path, "rb") as f:
        return extract_pages(f.read(), page_numbers)


def page_ocr_max_pages() -> int:
    return max(0, env_int(PAGE_OCR_MAX_PAGES_ENV, DEFAULT_PAGE_OCR_MAX_PAGES))


def regions_from_markdown(markdown: str, page: ParsedPageData) -> list[LayoutRegion]:
    """One text region per paragraph of OCR *markdown*, each spanning *page* (OCR gives no boxes).

    The regions are marked ``from_ocr``, so the page-margin rules for running headers and page numbers
    do not read the page-sized box as a line at the top or bottom of the page.
    """
    bbox = (0.0, 0.0, float(page.width), float(page.height))
    return [
        LayoutRegion(type=LayoutRegionType.TEXT, bbox=bbox, text=paragraph.strip(), from_ocr=True)
        for paragraph in _PARAGRAPH_SPLIT_RE.split(markdown or "")
        if paragraph.strip()
    ]


def _with_ocr_text(regions: list[LayoutRegion], text_regions: list[LayoutRegion]) -> list[LayoutRegion]:
    """*regions* with their text, table and list regions replaced by *text_regions*; pictures stay.

    The OCR text takes the place of the first replaced region, so the order of what remains is unchanged;
    a page with only pictures gets it after them.
    """
    kept: list[LayoutRegion] = []
    placed = False
    for region in regions:
        if region.type == LayoutRegionType.IMAGE:
            kept.append(region)
        elif not placed:
            kept.extend(text_regions)
            placed = True
    if not placed:
        kept.extend(text_regions)
    return kept


async def _vlm_ocr_handler(config: ConfigurationService, logger: logging.Logger) -> Optional[OCRHandler]:
    """The VLM OCR handler the OCR route would use, or None when no OCR provider or multimodal model is set.

    Raises ``AISettingsUnavailableError`` when the settings store does not answer, as the OCR route does.
    """
    try:
        ai_models: Any = await config.get_config(config_node_constants.AI_MODELS.value, raise_on_error=True)
    except Exception as e:
        raise AISettingsUnavailableError(
            "Could not read the workspace's AI settings", details={"error": str(e)}
        ) from e
    if not isinstance(ai_models, dict):
        return None
    configured = any(
        isinstance(c, dict) and c.get("provider") == OCRProvider.VLM_OCR.value for c in ai_models.get("ocr") or []
    )
    if not configured:
        configured = any(is_multimodal_llm(c) for c in ai_models.get("llm") or [])
    if not configured:
        return None
    return OCRHandler(logger, OCRProvider.VLM_OCR.value, config=config)


async def ocr_textless_pages(
    pdf_bytes: bytes | SpoolHandle,
    parsed_data: list[ParsedPageData],
    config: ConfigurationService,
    logger: logging.Logger,
) -> list[int]:
    """Replace the regions of the text-less pages of *parsed_data* with their OCR text; the pages changed.

    *pdf_bytes* may be the record's ``SpoolHandle``: the pool jobs then carry its path and read the file in the worker.

    The pages stay as parsed when nothing is configured or the OCR fails. Raises only what
    ``_must_propagate`` names (the settings store did not answer, or the parse pool did not run the
    work), so the record is retried instead of being indexed without these pages.
    """
    cap = page_ocr_max_pages()
    if cap <= 0 or not pdf_bytes:
        return []
    spooled = isinstance(pdf_bytes, SpoolHandle)
    size = pdf_bytes.size if isinstance(pdf_bytes, SpoolHandle) else len(pdf_bytes)
    try:
        numbers, found = await parse_pool.submit(
            _textless_pages_of_file if spooled else textless_pages,
            pdf_bytes.path if isinstance(pdf_bytes, SpoolHandle) else pdf_bytes,
            cap, label="page-ocr-detect", size=size, kind=ParseKind.INSPECT,
        )
    except Exception as e:
        if _must_propagate(e):
            raise
        logger.warning("Could not look for pages without a text layer: %s", type(e).__name__)
        return []
    if not numbers:
        return []
    by_number = {p.page_number: p for p in parsed_data}
    numbers = [n for n in numbers if n in by_number]
    if not numbers:
        return []
    if found > cap:
        logger.info(
            "Page OCR: %d pages without a text layer, reading the %d with the most drawn content (cap %s=%d)",
            found, len(numbers), PAGE_OCR_MAX_PAGES_ENV, cap,
        )
    try:
        # Read before any model is built: an outage is retried, a mode this release does not know sends nothing.
        if (await indexing_mode()).private:
            logger.info("page_ocr.skipped", extra={"reason": "ai_mode", "pages": len(numbers)})
            return []
        handler = await _vlm_ocr_handler(config, logger)
        if handler is None:
            logger.info(
                "Page OCR: %d pages without a text layer left as parsed, no VLM OCR provider or multimodal model is configured",
                len(numbers),
            )
            return []
        subset = await parse_pool.submit(
            _extract_pages_of_file if spooled else extract_pages,
            pdf_bytes.path if isinstance(pdf_bytes, SpoolHandle) else pdf_bytes,
            numbers, label="page-ocr-extract", size=size, kind=ParseKind.INSPECT,
        )
        result = await handler.process_document(subset)
    except Exception as e:
        if _must_propagate(e):
            raise
        logger.warning("Page OCR failed, the pages stay as parsed: %s", type(e).__name__)
        return []
    replaced: list[int] = []
    for ocr_page in (result or {}).get("pages", []):
        index = ocr_page.get("page_number")
        if not isinstance(index, int) or not 1 <= index <= len(numbers):
            continue
        page = by_number[numbers[index - 1]]
        text_regions = regions_from_markdown(ocr_page.get("markdown", ""), page)
        if text_regions:
            page.regions = _with_ocr_text(page.regions, text_regions)
            replaced.append(page.page_number)
    logger.info("Page OCR: read %d of %d pages without a text layer", len(replaced), found)
    return sorted(replaced)
