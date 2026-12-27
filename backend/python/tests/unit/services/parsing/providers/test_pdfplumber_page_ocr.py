"""The parsing service reads the pages of a text PDF that have no text layer with OCR, as the in-process route does."""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.exceptions.indexing_exceptions import AISettingsUnavailableError
from app.exceptions.non_retryable import NonRetryableError
from app.modules.parsers import parse_pool
from app.modules.parsers.pdf import page_ocr, pdf_inspection
from app.modules.parsers.pdf.layout_pages import ParsedPageData
from app.modules.parsers.pdf.pdfplumber_opencv_processor import (
    PDFPlumberOpenCVProcessor,
)
from app.modules.parsers.pdf.vlm_ocr_strategy import VlmOutputTruncated
from app.services.llm_gateway.gateway import ProviderUnavailableError
from app.services.paid_cache.orphan import RecordGone
from app.services.parsing.providers.pdfplumber_parser import PdfPlumberParser
from app.services.parsing.text_fallback import INDEXING_NOTE_KEY
from app.utils import error_class
from app.utils.logger import log_record_fields
from app.utils.user_errors import page_detection_failed_note, unreadable_pages_note
from tests.support import page_ocr_fixtures as fx
from tests.support.log_capture import assert_text_free, failure_line
from tests.support.page_ocr_model import PHRASE, ai_config, fake_vlm
from tests.support.platform_event_capture import event_calls
from tests.support.provider_errors import openai_error

# A block's id and its place in the running count move with the pages before it; its content and page do not.
_RUNNING = {"id", "index", "parent_index", "parent_block_index"}
LOGGER = logging.getLogger("page-ocr-test")


@pytest.fixture(scope="module")
def outlined_40() -> bytes:
    return fx.outlined_40()


@pytest.fixture(scope="module")
def text_only_40() -> bytes:
    return fx.text_only_40()


@pytest.fixture(scope="module")
def small_12() -> bytes:
    return fx.small_12()


def _processor(config: MagicMock) -> PDFPlumberOpenCVProcessor:
    return PDFPlumberOpenCVProcessor(logger=LOGGER, config=config)


def _parser(config: MagicMock) -> PdfPlumberParser:
    return PdfPlumberParser(_processor(config))


def _texts(parsed: object, page: int) -> list[str]:
    return [str(b.data) for b in parsed.block_container.blocks if b.citation_metadata and b.citation_metadata.page_number == page]


@pytest.mark.asyncio
async def test_outlined_pages_are_read_by_ocr_on_the_service(small_12: bytes) -> None:
    with patch.object(page_ocr, "page_ocr_max_pages", return_value=0):
        before = await _parser(ai_config()).parse(small_12, "x.pdf", {"skip_table_enrichment": True})
    with fake_vlm() as sent:
        result = await _parser(ai_config()).parse(small_12, "x.pdf", {"skip_table_enrichment": True})
    assert sent == list(range(1, 5)), "the four pages without a text layer are sent, as one document of four pages"
    assert result.metadata["ocr_pages"] == fx.SMALL_12_PAGES
    assert INDEXING_NOTE_KEY not in result.metadata
    for number in fx.SMALL_12_PAGES:
        assert any(PHRASE in t for t in _texts(result, number)), number
        assert not any(PHRASE in t for t in _texts(before, number)), "without the step these pages are empty"
    for number in sorted(set(range(1, 13)) - set(fx.SMALL_12_PAGES)):
        old = [b.model_dump(exclude=_RUNNING) for b in before.block_container.blocks if b.citation_metadata.page_number == number]
        new = [b.model_dump(exclude=_RUNNING) for b in result.block_container.blocks if b.citation_metadata.page_number == number]
        assert old and old == new, number


@pytest.mark.asyncio
async def test_a_text_pdf_is_unchanged_and_reads_no_settings(text_only_40: bytes) -> None:
    config = ai_config()
    result = await _parser(config).parse(text_only_40, "x.pdf", {"skip_table_enrichment": True})
    config.get_config.assert_not_awaited()
    assert "ocr_pages" not in result.metadata and INDEXING_NOTE_KEY not in result.metadata


@pytest.mark.asyncio
async def test_no_model_leaves_the_pages_and_notes_them(small_12: bytes) -> None:
    result = await _parser(ai_config({"llm": [], "ocr": []})).parse(small_12, "x.pdf", {"skip_table_enrichment": True})
    assert "ocr_pages" not in result.metadata
    assert result.metadata[INDEXING_NOTE_KEY] == unreadable_pages_note(fx.SMALL_12_PAGES)


@pytest.mark.asyncio
async def test_unreadable_ai_settings_stop_before_the_layout_parse(outlined_40: bytes) -> None:
    processor = _processor(ai_config(error=ConnectionError("store down")))
    with patch.object(PDFPlumberOpenCVProcessor, "parse_document", AsyncMock()) as layout, \
         pytest.raises(AISettingsUnavailableError):
        await PdfPlumberParser(processor).parse(outlined_40, "x.pdf")
    layout.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("sent", [False, True])
async def test_a_provider_outage_is_not_indexed_as_empty_pages(small_12: bytes, sent: bool) -> None:
    outage = ProviderUnavailableError("down", provider="p", retry_after=30.0, sent=sent)
    with fake_vlm(dict.fromkeys(range(1, 5), outage)), pytest.raises(ProviderUnavailableError) as raised:
        await _parser(ai_config()).parse(small_12, "x.pdf", {"skip_table_enrichment": True})
    assert type(raised.value) is ProviderUnavailableError


@pytest.mark.asyncio
async def test_an_unreadable_page_is_listed_in_document_numbering(small_12: bytes) -> None:
    """Subset page 3 is document page 8 (the pages sent are 3, 5, 8, 10)."""
    with fake_vlm({3: RuntimeError("unreadable")}):
        read = await _processor(ai_config()).parse_document_with_page_ocr("x.pdf", small_12)
    assert read.unread_pages == [8]
    assert read.ocr_pages == [3, 5, 10]


@pytest.mark.asyncio
async def test_a_partly_read_page_is_in_both_lists(small_12: bytes) -> None:
    handler = MagicMock()
    handler.process_document = AsyncMock(return_value={
        "pages": [{"page_number": i, "markdown": f"text {i}"} for i in range(1, 5)],
        "unreadable_pages": [2],
    })
    with patch.object(page_ocr, "_vlm_ocr_handler", AsyncMock(return_value=handler)):
        read = await _processor(ai_config()).parse_document_with_page_ocr("x.pdf", small_12)
    assert read.ocr_pages == [3, 5, 8, 10] and read.unread_pages == [5]


@pytest.mark.asyncio
async def test_over_cap_pages_are_the_lower_scoring_ones_and_are_listed(small_12: bytes, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(page_ocr.PAGE_OCR_MAX_PAGES_ENV, "2")
    counter = MagicMock()
    with fake_vlm() as sent, event_calls("document.page.left_unread", "reason", to=counter.inc):
        read = await _processor(ai_config()).parse_document_with_page_ocr("x.pdf", small_12)
    assert sent == [1, 2]
    assert read.ocr_pages == [8, 10], "the pages with more drawn on them are read, not the first two by number"
    assert read.unread_pages == [3, 5]
    assert [c.args for c in counter.inc.call_args_list] == [("over_cap",), ("over_cap",)]


def test_uninspectable_pages_are_listed_and_an_uncountable_file_is_a_detection_failure(small_12: bytes) -> None:
    real = pdf_inspection.drawn_content
    calls = {"n": 0}

    def flaky(page: object) -> object:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("cannot inspect")
        return real(page)

    with patch.object(pdf_inspection, "drawn_content", flaky):
        scan = pdf_inspection.textless_pages(small_12, 25)
    assert scan.uninspectable == [3] and scan.selected == [5, 8, 10] and scan.counted
    with patch.object(pdf_inspection, "text_layer_char_counts", return_value=None):
        scan = pdf_inspection.textless_pages(small_12, 25)
    assert (scan.selected, scan.over_cap, scan.uninspectable, scan.counted) == ([], [], [], False)


@pytest.mark.asyncio
async def test_an_uncountable_file_notes_the_failed_search_and_lists_no_page(small_12: bytes) -> None:
    with patch.object(pdf_inspection, "text_layer_char_counts", return_value=None):
        result = await _parser(ai_config()).parse(small_12, "x.pdf", {"skip_table_enrichment": True})
    assert result.metadata[INDEXING_NOTE_KEY] == page_detection_failed_note()


@pytest.mark.asyncio
async def test_a_refused_page_costs_only_itself(small_12: bytes) -> None:
    counter = MagicMock()
    with fake_vlm({2: NonRetryableError("refused")}), event_calls("document.page.left_unread", "reason", to=counter.inc):
        read = await _processor(ai_config()).parse_document_with_page_ocr("x.pdf", small_12)
    assert read.unread_pages == [5] and read.ocr_pages == [3, 8, 10]
    assert [c.args for c in counter.inc.call_args_list] == [("refused",)]


@pytest.mark.asyncio
async def test_a_page_refused_on_a_half_of_a_cut_off_page_is_contained(small_12: bytes) -> None:
    with fake_vlm({2: VlmOutputTruncated("cut"), }, cut_off_refusal=True):
        read = await _processor(ai_config()).parse_document_with_page_ocr("x.pdf", small_12)
    assert read.unread_pages == [5] and read.ocr_pages == [3, 8, 10]


@pytest.mark.asyncio
async def test_every_refused_page_is_listed_and_one_error_event_is_logged(small_12: bytes, caplog: pytest.LogCaptureFixture) -> None:
    with fake_vlm({n: NonRetryableError("refused") for n in range(1, 5)}), caplog.at_level(logging.ERROR, logger=LOGGER.name):
        read = await _processor(ai_config()).parse_document_with_page_ocr("x.pdf", small_12)
    assert read.unread_pages == [3, 5, 8, 10] and read.ocr_pages == []
    events = [r for r in caplog.records if r.getMessage() == "page_ocr.all_pages_failed"]
    assert len(events) == 1 and events[0].error_classes == "NonRetryableError" and events[0].pages == 4


# Text a model's refusal can carry (a quote of the page): it must never reach a log line.
QUOTED = "quoted page text 7f3a91"


@pytest.mark.asyncio
async def test_a_raised_ocr_failure_is_one_text_free_failure_line(small_12: bytes, caplog: pytest.LogCaptureFixture) -> None:
    handler = MagicMock()
    refusal = NonRetryableError(QUOTED)
    handler.process_document = AsyncMock(side_effect=refusal)
    with patch.object(page_ocr, "_vlm_ocr_handler", AsyncMock(return_value=handler)), \
         caplog.at_level(logging.INFO, logger=LOGGER.name):
        read = await _processor(ai_config()).parse_document_with_page_ocr("x.pdf", small_12)
    assert read.unread_pages == [3, 5, 8, 10]
    own = [r for r in caplog.records if r.name == LOGGER.name]
    fields = failure_line(
        own, "page_ocr.all_pages_failed", error_class.classify_error(refusal), logging.ERROR, QUOTED, handler="apply",
    )
    assert fields["pages"] == 4 and fields["error_classes"] == "NonRetryableError"


@pytest.mark.asyncio
async def test_a_refused_model_key_alerts_once_and_the_next_documents_warn(small_12: bytes, caplog: pytest.LogCaptureFixture) -> None:
    # The customer's key, refused on every PDF: one alert per org and hour (error_class.model_key_level), not one per file.
    handler = MagicMock()
    handler.process_document = AsyncMock(side_effect=[openai_error(401), openai_error(401)])
    with patch.object(page_ocr, "_vlm_ocr_handler", AsyncMock(return_value=handler)), \
         caplog.at_level(logging.INFO, logger=LOGGER.name):
        for _ in range(2):
            await _processor(ai_config()).parse_document_with_page_ocr("x.pdf", small_12)
    lines = [r for r in caplog.records if r.getMessage() == "page_ocr.all_pages_failed"]
    assert [(r.error_class, r.levelno) for r in lines] == [("misconfigured", logging.ERROR), ("misconfigured", logging.WARNING)]


@pytest.mark.asyncio
async def test_a_refused_model_key_on_every_page_pages_once_across_documents(small_12: bytes, caplog: pytest.LogCaptureFixture) -> None:
    # Not DEBUG for every logger: pdfminer's debug output makes parsing the file far slower.
    caplog.set_level(logging.WARNING)
    caplog.set_level(logging.INFO, logger=LOGGER.name)
    for _ in range(2):
        with fake_vlm({n: openai_error(401) for n in range(1, 5)}):
            await _processor(ai_config()).parse_document_with_page_ocr("x.pdf", small_12)
    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert errors == ["vlm_ocr.page_failed"]  # the first page of the first document; every later line warns
    # The document's failure is its outcome line's; the strategy's own note of it is INFO.
    notes = [r.levelno for r in caplog.records if r.getMessage().startswith("VLM OCR could not read any")]
    assert notes == [logging.INFO, logging.INFO]


@pytest.mark.asyncio
async def test_contained_failures_on_every_page_log_one_failure_line_without_their_text(
    small_12: bytes, caplog: pytest.LogCaptureFixture
) -> None:
    with fake_vlm({n: NonRetryableError(QUOTED) for n in range(1, 5)}), caplog.at_level(logging.INFO, logger=LOGGER.name):
        await _processor(ai_config()).parse_document_with_page_ocr("x.pdf", small_12)
    lines = [r for r in caplog.records if r.getMessage() == "page_ocr.all_pages_failed"]
    assert len(lines) == 1 and lines[0].levelno == logging.ERROR
    assert log_record_fields(lines[0])["outcome"] == "failure"
    assert_text_free([r for r in caplog.records if r.name == LOGGER.name], QUOTED)


@pytest.mark.asyncio
async def test_a_refusal_outside_the_page_call_lists_every_page_and_a_deleted_record_propagates(small_12: bytes) -> None:
    handler = MagicMock()
    handler.process_document = AsyncMock(side_effect=NonRetryableError("refused building the handler"))
    with patch.object(page_ocr, "_vlm_ocr_handler", AsyncMock(return_value=handler)):
        read = await _processor(ai_config()).parse_document_with_page_ocr("x.pdf", small_12)
    assert read.unread_pages == [3, 5, 8, 10]
    handler.process_document = AsyncMock(side_effect=RecordGone("rec-1"))
    with patch.object(page_ocr, "_vlm_ocr_handler", AsyncMock(return_value=handler)), pytest.raises(RecordGone):
        await _processor(ai_config()).parse_document_with_page_ocr("x.pdf", small_12)


@pytest.mark.asyncio
async def test_an_untyped_outage_on_every_page_completes_with_a_note_and_an_event(
    small_12: bytes, caplog: pytest.LogCaptureFixture
) -> None:
    counter = MagicMock()
    with fake_vlm({n: TimeoutError("slow") for n in range(1, 5)}), event_calls("document.page.left_unread", "reason", to=counter.inc), \
         caplog.at_level(logging.ERROR, logger=LOGGER.name):
        result = await _parser(ai_config()).parse(small_12, "x.pdf", {"skip_table_enrichment": True})
    assert result.metadata[INDEXING_NOTE_KEY] == unreadable_pages_note(fx.SMALL_12_PAGES)
    events = [r for r in caplog.records if r.getMessage() == "page_ocr.all_pages_failed"]
    assert len(events) == 1 and events[0].error_classes == "TimeoutError"
    assert [c.args for c in counter.inc.call_args_list] == [("error",)] * 4


def _bare_layout(total: int) -> AsyncMock:
    """A layout parse that answers *total* pages with no regions, in place of reading every page's geometry with OpenCV.

    The cause counting below happens in ``plan.apply``, which needs the page objects and nothing on them, and the real layout of a
    12-page PDF (three parses here) is seconds of CPU that grows with the runner's slowness.
    """
    return AsyncMock(return_value=[ParsedPageData(page_number=n, width=612.0, height=792.0, regions=[]) for n in range(1, total + 1)])


@pytest.mark.asyncio
@pytest.mark.timeout(180)  # four full layout parses of a twelve-page PDF, each with its page OCR
async def test_unread_pages_are_counted_by_cause(small_12: bytes, caplog: pytest.LogCaptureFixture) -> None:
    counter = MagicMock()
    # One refused, one unreadable, two read: no event, each counted once under its own cause.
    with fake_vlm({1: NonRetryableError("refused"), 2: RuntimeError("unreadable")}), \
         patch.object(PDFPlumberOpenCVProcessor, "parse_document", _bare_layout(12)), \
         event_calls("document.page.left_unread", "reason", to=counter.inc), caplog.at_level(logging.ERROR, logger=LOGGER.name):
        await _processor(ai_config()).parse_document_with_page_ocr("x.pdf", small_12)
    assert sorted(c.args[0] for c in counter.inc.call_args_list) == ["refused", "unreadable"]
    assert not [r for r in caplog.records if r.getMessage() == "page_ocr.all_pages_failed"]
    # No multimodal model: counted as no_model, with no error event.
    counter.reset_mock()
    with patch.object(PDFPlumberOpenCVProcessor, "parse_document", _bare_layout(12)), \
         event_calls("document.page.left_unread", "reason", to=counter.inc), caplog.at_level(logging.ERROR, logger=LOGGER.name):
        await _processor(ai_config({"llm": [], "ocr": []})).parse_document_with_page_ocr("x.pdf", small_12)
    assert [c.args for c in counter.inc.call_args_list] == [("no_model",)] * 4
    assert not [r for r in caplog.records if r.getMessage() == "page_ocr.all_pages_failed"]
    # Nothing raised and nothing read: the event names the failure classes of the pages.
    handler = MagicMock()
    handler.process_document = AsyncMock(return_value={
        "pages": [{"page_number": i, "markdown": ""} for i in range(1, 5)],
        "unreadable_pages": [1, 2, 3, 4], "failure_classes": ["ValueError", "ValueError"],
    })
    with patch.object(page_ocr, "_vlm_ocr_handler", AsyncMock(return_value=handler)), \
         patch.object(PDFPlumberOpenCVProcessor, "parse_document", _bare_layout(12)), \
         caplog.at_level(logging.ERROR, logger=LOGGER.name):
        await _processor(ai_config()).parse_document_with_page_ocr("x.pdf", small_12)
    events = [r for r in caplog.records if r.getMessage() == "page_ocr.all_pages_failed"]
    assert len(events) == 1 and events[0].error_classes == "ValueError"


@pytest.mark.asyncio
async def test_cap_zero_turns_page_ocr_off_on_the_service(small_12: bytes, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(page_ocr.PAGE_OCR_MAX_PAGES_ENV, "0")
    config = ai_config()
    labels: list[object] = []
    real_submit = parse_pool.submit

    async def submit(*args: object, **kwargs: object) -> object:
        labels.append(kwargs.get("label"))
        return await real_submit(*args, **kwargs)

    with patch.object(page_ocr.parse_pool, "submit", side_effect=submit):
        result = await _parser(config).parse(small_12, "x.pdf", {"skip_table_enrichment": True})
    assert "page-ocr-detect" not in labels
    config.get_config.assert_not_awaited()
    assert "ocr_pages" not in result.metadata


def _pool_error(error: BaseException, governor: object = None) -> object:
    """Detection fails with *error*; *governor* is the pool's only while it does, so the layout parse that follows runs as usual."""
    real_submit = parse_pool.submit
    original = parse_pool._State.governor

    async def submit(*args: object, **kwargs: object) -> object:
        if kwargs.get("label") == "page-ocr-detect":
            if governor is not None:
                parse_pool._State.governor = governor
            raise error
        parse_pool._State.governor = original
        return await real_submit(*args, **kwargs)

    return patch.object(page_ocr.parse_pool, "submit", side_effect=submit)


@pytest.mark.asyncio
async def test_detection_failures_follow_their_rules(small_12: bytes) -> None:
    """The pool is told what happened to the worker by the pool itself; here the detection call fails with each error."""
    retrying = parse_pool.ParseWorkerError("killed", "crashed", retrying=True)
    with _pool_error(retrying), pytest.raises(parse_pool.ParseWorkerError) as raised:
        await _processor(ai_config()).parse_document_with_page_ocr("x.pdf", small_12)
    assert raised.value.retrying_worker_death is True

    governor = MagicMock()
    with _pool_error(MemoryError(), governor):
        read = await _processor(ai_config()).parse_document_with_page_ocr("x.pdf", small_12)
    governor.report_memory_incident.assert_called_once()
    assert read.detection_failed and read.pages and read.unread_pages == []

    governor = MagicMock()
    with _pool_error(RuntimeError("boom"), governor):
        read = await _processor(ai_config()).parse_document_with_page_ocr("x.pdf", small_12)
    governor.report_memory_incident.assert_not_called()
    assert read.detection_failed and read.pages

    # A worker death that is not a retry (the service binds no record): contained with the note.
    with _pool_error(parse_pool.ParseWorkerError("killed", "crashed")):
        result = await _parser(ai_config()).parse(small_12, "x.pdf", {"skip_table_enrichment": True})
    assert result.metadata[INDEXING_NOTE_KEY] == page_detection_failed_note()


@pytest.mark.asyncio
async def test_blank_answers_raise_no_error_event(small_12: bytes, caplog: pytest.LogCaptureFixture) -> None:
    """The model answers every textless page with nothing (drawings with no words): not a failure, so no ERROR alert."""
    with fake_vlm(dict.fromkeys(range(1, 5), "")), caplog.at_level(logging.INFO, logger=LOGGER.name):
        read = await _processor(ai_config()).parse_document_with_page_ocr("x.pdf", small_12)
    assert read.ocr_pages == [] and read.unread_pages == []
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    (line,) = [r for r in caplog.records if r.getMessage() == "page_ocr.no_text_read"]
    assert (line.pages, line.reason) == (4, "model_returned_no_text") and line.levelno == logging.INFO


@pytest.mark.asyncio
async def test_a_vlm_ocr_provider_with_no_multimodal_model_is_counted_as_no_model(
    small_12: bytes, caplog: pytest.LogCaptureFixture
) -> None:
    """The OCR call finds no multimodal model: the pages stay as parsed, counted ``no_model``, and no ERROR event is logged."""
    from app.exceptions.indexing_exceptions import MultimodalModelNotConfiguredError

    handler = MagicMock()
    handler.process_document = AsyncMock(side_effect=MultimodalModelNotConfiguredError("none"))
    counter = MagicMock()
    with patch.object(page_ocr, "_vlm_ocr_handler", AsyncMock(return_value=handler)), \
         event_calls("document.page.left_unread", "reason", to=counter.inc), caplog.at_level(logging.ERROR, logger=LOGGER.name):
        read = await _processor(ai_config()).parse_document_with_page_ocr("x.pdf", small_12)
    assert read.ocr_pages == [] and read.unread_pages == [3, 5, 8, 10]
    assert [c.args for c in counter.inc.call_args_list] == [("no_model",)] * 4
    assert not [r for r in caplog.records if r.getMessage() == "page_ocr.all_pages_failed"]


@pytest.mark.asyncio
async def test_a_first_worker_death_while_extracting_pages_keeps_the_records_retry(small_12: bytes) -> None:
    """As at detection: a retrying death re-raises (the record is retried), it is not an ordinary extraction failure."""
    retrying = parse_pool.ParseWorkerError("killed", "crashed", retrying=True)
    real_submit = parse_pool.submit

    async def submit(*args: object, **kwargs: object) -> object:
        if kwargs.get("label") == "page-ocr-extract":
            raise retrying
        return await real_submit(*args, **kwargs)

    with fake_vlm(), patch.object(page_ocr.parse_pool, "submit", side_effect=submit), \
         pytest.raises(parse_pool.ParseWorkerError) as raised:
        await _processor(ai_config()).parse_document_with_page_ocr("x.pdf", small_12)
    assert raised.value.retrying_worker_death is True

    # A death that is not a retry is contained: the pages stay as parsed and are listed.
    plain = parse_pool.ParseWorkerError("killed", "crashed")

    async def submit_plain(*args: object, **kwargs: object) -> object:
        if kwargs.get("label") == "page-ocr-extract":
            raise plain
        return await real_submit(*args, **kwargs)

    with fake_vlm(), patch.object(page_ocr.parse_pool, "submit", side_effect=submit_plain):
        read = await _processor(ai_config()).parse_document_with_page_ocr("x.pdf", small_12)
    assert read.ocr_pages == [] and read.unread_pages == [3, 5, 8, 10]
