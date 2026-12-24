"""OCR for the pages of a text-layer PDF whose content has no text layer.

The whole-document OCR check answers for a document, so a page whose text is drawn as outlines (a
schedule, a chart with its labels) inside a document that is otherwise text is never read: it has
about as many characters as a page number and thousands of curves. ``plan_page_ocr`` finds those
pages (``pdf_inspection.textless_pages``), and ``PageOcrPlan.apply`` reads only them with the configured VLM OCR and replaces
each page's text regions with the OCR text (pictures stay), so page order, page numbers and every other page stay as they were.

In a Private AI mode this step sends nothing: the generic OCR route (``app.modules.ocr``) already decided every page
with the same drawn-content score and read these pages with the mode's own provider before the layout parse.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app import platform_events
from app.config.constants.ai_models import OCRProvider
from app.config.constants.service import config_node_constants
from app.exceptions.indexing_exceptions import (
    AISettingsUnavailableError,
    MultimodalModelNotConfiguredError,
    OcrRefusedError,
)
from app.modules.ocr.provider import OcrBackendError, OcrEndpointNotLocalError
from app.modules.parsers import parse_pool, worker_deaths
from app.modules.parsers.pdf.ocr_handler import OCRHandler
from app.modules.parsers.pdf.ocr_resolution import (
    OcrProviderMisconfiguredError,
    resolve_configured_ocr,
)
from app.modules.parsers.pdf.opencv_layout_analyzer import (
    LayoutRegion,
    LayoutRegionType,
)
from app.modules.parsers.pdf.pdf_inspection import (
    TextlessScan,
    extract_pages,
    has_scanned_page,
    textless_pages,
)
from app.services.paid_cache.orphan import RecordGone
from app.services.paid_calls.accessors import mode_is_private
from app.services.paid_calls.caps import OcrRoute
from app.services.paid_calls.context import current_remote_record
from app.services.paid_calls.remote_vlm import remote_page_reader
from app.services.resource_governor.kinds import ParseKind
from app.utils import error_class
from app.utils.aimodels import is_multimodal_llm
from app.utils.env_config import env_int
from app.utils.llm import LLMUnavailableError
from app.utils.logging_fields import log_event
from app.utils.spool import SpoolHandle

if TYPE_CHECKING:
    from app.config.configuration_service import ConfigurationService
    from app.modules.parsers.pdf.layout_pages import ParsedPageData

# At most this many pages of one document are read by OCR; 0 turns the step off.
PAGE_OCR_MAX_PAGES_ENV = "PDF_PAGE_OCR_MAX_PAGES"
DEFAULT_PAGE_OCR_MAX_PAGES = 25

_PARAGRAPH_SPLIT_RE = re.compile(r"\n\s*\n")

# Pages left as parsed, by why. Each page is counted once, under the first cause in this order that applies to it.
_UNREAD_CAUSES = ("over_cap", "unreadable", "refused", "no_model", "error", "uninspectable")


@dataclass(frozen=True)
class PdfPagesParsed:
    """The layout parse of a PDF, with the textless pages read by OCR."""

    pages: list[ParsedPageData]
    # Pages whose text now comes from OCR (fully or partly); [] when none.
    ocr_pages: list[int] = field(default_factory=list)
    # Qualifying or uninspectable pages not (fully) read; [] when none. A partly read page is in both lists.
    unread_pages: list[int] = field(default_factory=list)
    # The search for these pages was itself contained or could not count the file's characters.
    detection_failed: bool = False


def must_propagate(error: Exception) -> bool:
    """True for the errors that send the record back instead of indexing it without these pages.

    A settings store that did not answer, a provider that is down, a parse the pool gave up on, a parse that waited out
    its slot and a record that was deleted are all dealt with by the caller; nothing has been indexed yet, so the pages
    are read on the next attempt. A page the model refuses is not one of them: that page is listed, the others are read.
    """
    from app.services.messaging.consumer_concurrency import RequeueWithoutAttempt
    from app.services.paid_calls.interface import PaidCallsLeaves
    from app.services.paid_calls.tripwire import PaidCallOutsideCore

    return isinstance(
        error,
        (
            AISettingsUnavailableError,
            parse_pool.ParseAbandonedError,
            RequeueWithoutAttempt,
            LLMUnavailableError,
            RecordGone,
            OcrBackendError,
            OcrProviderMisconfiguredError,
            PaidCallsLeaves,
            PaidCallOutsideCore,
        ),
    )


def _textless_pages_of_file(path: str, max_pages: int) -> TextlessScan:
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


async def _vlm_ocr_handler(config: ConfigurationService, logger: logging.Logger) -> OCRHandler | None:
    """The OCR handler the OCR route would use, or None when no OCR provider or multimodal model is set.

    It keeps reading the other pages when the model refuses one (``contain_page_refusals``).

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
    resolved = resolve_configured_ocr(logger, ai_models, config, contain_page_refusals=True)
    if resolved is not None:
        return resolved.handler
    if not any(is_multimodal_llm(c) for c in ai_models.get("llm") or []):
        return None
    return OCRHandler(logger, OCRProvider.VLM_OCR.value, config=config, contain_page_refusals=True)


def _record_id() -> str | None:
    from app.utils.indexing_timing import current_record_id

    return current_record_id()


@dataclass
class PageOcrPlan:
    """What detection decided, and the work left once the layout parse is done (``apply``)."""

    scan: TextlessScan
    handler: OCRHandler | None
    logger: logging.Logger
    detection_failed: bool = False
    # An error that ended the handler's construction without being one the caller deals with.
    handler_error: BaseException | None = None

    @property
    def active(self) -> bool:
        return bool(self.scan.selected)

    async def apply(self, source: bytes | SpoolHandle, pages: list[ParsedPageData]) -> PdfPagesParsed:
        """Replace the regions of the selected pages of *pages* with their OCR text."""
        scan, logger = self.scan, self.logger
        causes: dict[int, str] = {}

        def unread(numbers: list[int], cause: str) -> None:
            for number in numbers:
                prior = causes.get(number)
                if prior is None or _UNREAD_CAUSES.index(cause) < _UNREAD_CAUSES.index(prior):
                    causes[number] = cause

        by_number = {p.page_number: p for p in pages}
        extracted = [n for n in scan.selected if n in by_number]
        unread(scan.over_cap, "over_cap")
        unread(scan.uninspectable, "uninspectable")
        replaced: list[int] = []
        raised: BaseException | None = None
        failure_classes: list[str] = []
        # Nothing was sent because of the AI mode: no OCR failed, so no failure line.
        skipped_for_mode = False
        if extracted:
            if self.handler_error is not None:
                raised = self.handler_error
            elif self.handler is None:
                logger.info(
                    "Page OCR: %d pages without a text layer left as parsed, no VLM OCR provider or multimodal model is configured",
                    len(extracted),
                )
                unread(extracted, "no_model")
            elif await mode_is_private():
                # The mode is read again here: it may have changed since the plan was made, and an OCR provider that is a
                # remote service must not receive the pages of a private org.
                logger.info("page_ocr.skipped", extra={"reason": "ai_mode", "pages": len(extracted)})
                unread(extracted, "no_model")
                skipped_for_mode = True
            else:
                spooled = isinstance(source, SpoolHandle)
                size = source.size if isinstance(source, SpoolHandle) else len(source)
                try:
                    subset = await parse_pool.submit(
                        _extract_pages_of_file if spooled else extract_pages,
                        source.path if isinstance(source, SpoolHandle) else source,
                        extracted, label="page-ocr-extract", size=size, kind=ParseKind.INSPECT,
                    )
                    remote = current_remote_record()
                    result = await self.handler.process_document(
                        subset, **({"remote_pages": remote_page_reader(remote)} if remote is not None else {}),
                    )
                except Exception as e:
                    # A first death of the parse worker keeps the record's one retry, here as at detection.
                    if must_propagate(e) or worker_deaths.is_retrying_death(e):
                        raise
                    if isinstance(e, OcrEndpointNotLocalError):
                        # The mode turned private after the check above; the provider sent nothing, as that branch.
                        unread(extracted, "no_model")
                        skipped_for_mode = True
                    elif isinstance(e, OcrRefusedError):
                        # A refusal of the whole batch before anything was sent (more pages than the provider reads):
                        # the record keeps its reason, as a scan refused whole does. Not retried work, so not in
                        # ``must_propagate``.
                        raise
                    else:
                        raised = e
                    result = None
                if raised is None and not skipped_for_mode:
                    result = result or {}
                    failure_classes = [str(c) for c in result.get("failure_classes") or []]
                    for ocr_page in result.get("pages", []):
                        index = ocr_page.get("page_number")
                        if not isinstance(index, int) or not 1 <= index <= len(extracted):
                            continue
                        page = by_number[extracted[index - 1]]
                        text_regions = regions_from_markdown(ocr_page.get("markdown", ""), page)
                        if text_regions:
                            page.regions = _with_ocr_text(page.regions, text_regions)
                            replaced.append(page.page_number)
                    unread(
                        [extracted[i - 1] for i in result.get("unreadable_pages") or [] if 1 <= i <= len(extracted)],
                        "unreadable",
                    )
                    unread(
                        [extracted[i - 1] for i in result.get("refused_pages") or [] if 1 <= i <= len(extracted)],
                        "refused",
                    )
        if raised is not None:
            if isinstance(raised, MultimodalModelNotConfiguredError):
                unread(extracted, "no_model")
            else:
                # Logged once, below, as the failure of every selected page.
                unread(extracted, "error")
        for number in causes:
            platform_events.emit("document.page.left_unread", reason=causes[number])
        asked = bool(extracted) and (self.handler is not None or self.handler_error is not None)
        asked = asked and not isinstance(raised, MultimodalModelNotConfiguredError) and not skipped_for_mode
        if asked and not (set(replaced) - set(causes)):
            record_id = _record_id()
            if set(extracted) <= set(causes):
                # Every selected page failed: one ERROR line (an alert), here, where the failure is handled (the pages
                # stay as parsed). Never the error's text: a model's answer can quote the page.
                if raised is not None:
                    error_class.log_failure(
                        logger, "page_ocr.all_pages_failed", raised, include_error_text=False,
                        level=error_class.key_refusal_level(raised) or logging.ERROR,
                        pages=len(extracted), error_classes=type(raised).__name__, record_id=record_id,
                    )
                else:
                    # Each page failed on its own and the strategy contained it: no one exception, so the line names
                    # the classes that failed (comma-separated: a log field is a scalar).
                    # Every page refused as misconfigured is the model key (each page's line already passed the gate).
                    refused = set(failure_classes) == {"misconfigured"}
                    log_event(
                        logger, "page_ocr.all_pages_failed", outcome="failure",
                        level=(error_class.model_key_level("misconfigured") if refused else None) or logging.ERROR,
                        error_classes=",".join(sorted(set(failure_classes))), pages=len(extracted), record_id=record_id,
                    )
            else:
                # The model answered, but found no text on these pages (a drawing with no words): nothing failed.
                note: dict[str, Any] = {"pages": len(extracted), "reason": "model_returned_no_text"}
                if record_id:
                    note["record_id"] = record_id
                logger.info("page_ocr.no_text_read", extra=note)
        ocr_pages = sorted(replaced)
        unread_pages = sorted(causes)
        if ocr_pages or unread_pages:
            # Counts only: a log field is a scalar, and the page lists grow with the document (every over-cap page is
            # unread). The page numbers stay on the result, which the record keeps.
            textless = len(scan.selected) + len(scan.over_cap) + len(scan.uninspectable)
            logger.info(
                "Page OCR: read %d of %d pages without a text layer; %d left as parsed",
                len(ocr_pages), textless, len(unread_pages),
                extra={
                    "record_id": _record_id(), "ocr_page_count": len(ocr_pages),
                    "textless_page_count": textless, "unread_page_count": len(unread_pages),
                },
            )
        return PdfPagesParsed(
            pages=pages, ocr_pages=ocr_pages, unread_pages=unread_pages, detection_failed=self.detection_failed,
        )


def _raise_or_contain(error: Exception, logger: logging.Logger) -> None:
    """A failed look for pages to read: raised when the record is to be tried again, otherwise logged."""
    if must_propagate(error) or worker_deaths.is_retrying_death(error):
        raise error
    if isinstance(error, MemoryError):
        governor = parse_pool._State.governor
        if governor is not None:
            governor.report_memory_incident("page_ocr_detection")
    logger.warning("Could not look for pages without a text layer: %s", type(error).__name__)


async def needs_page_ocr_for_a_scan(content: bytes, logger: logging.Logger) -> bool:
    """Whether a text PDF holds a scanned page, which only the layout parser reads (``plan_page_ocr``).

    False when page OCR is turned off, and when the look fails: the file then takes the route it had.
    """
    if page_ocr_max_pages() <= 0 or not content:
        return False
    try:
        return await parse_pool.submit(
            has_scanned_page, content, label="page-ocr-route", size=len(content), kind=ParseKind.INSPECT,
        )
    except Exception as e:
        _raise_or_contain(e, logger)
        return False


async def plan_page_ocr(
    source: bytes | SpoolHandle,
    config: ConfigurationService,
    logger: logging.Logger,
    *,
    private_ocr_done: bool = False,
) -> PageOcrPlan:
    """Look for the pages of *source* without a text layer and, only when there are some to read, read the AI settings.

    Runs before the layout parse, so that a settings store that does not answer stops the record before the parse.
    Raises only what ``must_propagate`` names, and a retrying death of the parse worker at detection (so the record
    keeps its one retry). Every other detection failure is contained and the plan says so.
    """
    empty = TextlessScan([], [], [], counted=True)
    cap = page_ocr_max_pages()
    if cap <= 0 or not source:
        return PageOcrPlan(empty, None, logger)
    spooled = isinstance(source, SpoolHandle)
    size = source.size if isinstance(source, SpoolHandle) else len(source)
    try:
        scan = await parse_pool.submit(
            _textless_pages_of_file if spooled else textless_pages,
            source.path if isinstance(source, SpoolHandle) else source,
            cap, label="page-ocr-detect", size=size, kind=ParseKind.INSPECT,
        )
    except Exception as e:
        _raise_or_contain(e, logger)
        return PageOcrPlan(empty, None, logger, detection_failed=True)
    if not scan.counted:
        logger.warning("Could not count the characters of the pages, so pages without a text layer were not looked for")
        return PageOcrPlan(scan, None, logger, detection_failed=True)
    if scan.over_cap:
        logger.info(
            "Page OCR: %d pages without a text layer, reading the %d with the most drawn content (cap %s=%d)",
            len(scan.selected) + len(scan.over_cap), len(scan.selected), PAGE_OCR_MAX_PAGES_ENV, cap,
        )
    if not scan.selected:
        return PageOcrPlan(scan, None, logger)
    # Read before any model is built, and raised as it is: an outage is retried, a mode this release does not know is
    # the admin's to fix, and neither sends anything.
    if await mode_is_private():
        # Nothing is sent. ``private_ocr_done``: the generic OCR route already decided every page of this file (and named
        # the ones it could not read), so this step adds nothing. Otherwise (the parsing service, which gets the file
        # as it was) the pages found here are left as parsed and named as unread.
        logger.info("page_ocr.skipped", extra={"reason": "ai_mode", "pages": len(scan.selected)})
        return PageOcrPlan(empty if private_ocr_done else scan, None, logger)
    remote = current_remote_record()
    if remote is not None:
        # A remote record follows its plan's OCR route, as the in-process route follows the org's settings. ``vlm``: the pages
        # are read in core, which holds the org's models (the pod reads no AI setting); the handler only carries the
        # strategy's page loop and ``apply`` hands it core's page reader. Any other route has no model that reads a page:
        # no handler, so the pages are left as parsed and named unread, exactly as in process. (``azure_di`` records are not
        # remote until core serves that route.)
        if remote.paid.plan().ocr.route is not OcrRoute.VLM:
            return PageOcrPlan(scan, None, logger)
        return PageOcrPlan(scan, OCRHandler(logger, OCRProvider.VLM_OCR.value, config=config, contain_page_refusals=True), logger)
    try:
        handler = await _vlm_ocr_handler(config, logger)
    except Exception as e:
        if must_propagate(e):
            raise
        return PageOcrPlan(scan, None, logger, handler_error=e)
    return PageOcrPlan(scan, handler, logger)
