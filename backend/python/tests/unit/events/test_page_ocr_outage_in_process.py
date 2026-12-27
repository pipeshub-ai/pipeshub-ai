"""In process, the waits a page's OCR meets are waits for the record, a refused page is only that page, and a parse-slot wait says so while queued."""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.events.processor import Processor
from app.exceptions.indexing_exceptions import AISettingsUnavailableError
from app.exceptions.non_retryable import NonRetryableError
from app.modules.parsers import parse_pool
from app.modules.parsers.pdf import page_ocr
from app.services.llm_gateway.gateway import ProviderUnavailableError
from app.services.messaging.consumer_concurrency import (
    BigAdmissionTimeout,
    ParseAdmissionTimeout,
    RequeueWithoutAttempt,
)
from app.services.messaging.error_classifier import (
    MessageErrorClassifier,
    MessageErrorType,
)
from app.utils.user_errors import (
    RETRY_SCHEDULED,
    WAITING_FOR_PARSING_CAPACITY,
    retry_reason,
)
from tests.support import page_ocr_fixtures as fx
from tests.support.page_ocr_model import MODELS, fake_vlm


def _processor() -> Processor:
    with patch("app.events.processor.DoclingClient"), patch("app.events.processor.DoclingProcessor"):
        proc = Processor(
            logger=logging.getLogger("page-ocr-proc"), config_service=MagicMock(), indexing_pipeline=MagicMock(),
            graph_provider=AsyncMock(), parsers={}, document_extractor=MagicMock(), sink_orchestrator=MagicMock(),
        )
    proc.config_service.get_config = AsyncMock(return_value=MODELS)
    proc.graph_provider.get_document = AsyncMock(return_value={"_key": "r1"})
    proc._convert_record = lambda r: MagicMock()
    proc._create_transform_context = MagicMock(return_value=MagicMock())
    return proc


async def _index(proc: Processor, content: bytes) -> list[str]:
    with patch("app.events.processor.get_llm_for_role", AsyncMock(side_effect=RuntimeError("none"))), \
         patch("app.events.processor.IndexingPipeline") as pipeline:
        pipeline.return_value.apply = AsyncMock()
        return [e.event.value async for e in proc.process_pdf_with_pdf_plumber("x.pdf", "r1", content, "vr1")]


@pytest.fixture(scope="module")
def small_12() -> bytes:
    return fx.small_12()


@pytest.mark.asyncio
@pytest.mark.timeout(180)  # several real layout parses of the 12-page PDF: about 40 s on a CI runner
async def test_page_ocr_errors_wait_or_complete_never_fail_the_document(small_12: bytes) -> None:
    classify = MessageErrorClassifier.classify_by_exception
    outage = ProviderUnavailableError("down", provider="p", retry_after=30.0, sent=True)
    for error, wait in ((outage, True), (AISettingsUnavailableError("store down"), True)):
        with fake_vlm(dict.fromkeys(range(1, 5), error)), pytest.raises(Exception) as raised:
            await _index(_processor(), small_12)
        # Unwrapped or wrapped with the outage as its cause: either way the consumer reads it as a wait.
        assert raised.value is error or raised.value.__cause__ is error
        assert wait and classify(raised.value) != MessageErrorType.TERMINAL
    # A page the model refuses completes the record; only that page is listed.
    proc = _processor()
    with fake_vlm({2: NonRetryableError("refused")}):
        events = await _index(proc, small_12)
    assert "indexing_complete" in events
    note = [c.args[2]["indexingNote"] for c in proc.graph_provider.update_node.await_args_list if "indexingNote" in c.args[2]]
    assert note and "5" in note[0] and "3" not in note[0].replace("5", "")


def test_a_parse_slot_wait_shows_the_parsing_capacity_reason_while_queued() -> None:
    assert ParseAdmissionTimeout("parsing", 30.0).queued_reason == WAITING_FOR_PARSING_CAPACITY
    assert BigAdmissionTimeout("big", 30.0).queued_reason == WAITING_FOR_PARSING_CAPACITY
    assert retry_reason(ParseAdmissionTimeout("parsing", 30.0)) == WAITING_FOR_PARSING_CAPACITY
    assert retry_reason(RequeueWithoutAttempt("other wait")) == RETRY_SCHEDULED
    assert retry_reason(None) == RETRY_SCHEDULED


def test_a_failure_raised_while_a_hand_back_was_handled_is_not_labelled_as_one() -> None:
    try:
        try:
            raise ParseAdmissionTimeout("parsing", 30.0)
        except ParseAdmissionTimeout:
            raise RuntimeError("a counted failure") from None
    except RuntimeError as counted:
        assert counted.__context__ is not None
        assert retry_reason(counted) == RETRY_SCHEDULED
    try:
        try:
            raise ParseAdmissionTimeout("parsing", 30.0)
        except ParseAdmissionTimeout as wait:
            raise RuntimeError("wrapped") from wait
    except RuntimeError as wrapped:
        assert retry_reason(wrapped) == WAITING_FOR_PARSING_CAPACITY, "an explicit cause is the hand-back"


def test_the_reason_walk_stops_on_a_cycle_and_ignores_a_non_text_reason() -> None:
    a, b = RuntimeError("a"), RuntimeError("b")
    a.__cause__, b.__cause__ = b, a
    assert retry_reason(a) == RETRY_SCHEDULED
    odd = RuntimeError("odd")
    odd.queued_reason = 7  # type: ignore[attr-defined]
    empty = RuntimeError("empty")
    empty.queued_reason = ""  # type: ignore[attr-defined]
    assert retry_reason(odd) == RETRY_SCHEDULED and retry_reason(empty) == RETRY_SCHEDULED


@pytest.mark.asyncio
async def test_a_parse_slot_wait_in_page_ocr_reaches_the_consumer_as_the_hand_back(small_12: bytes) -> None:
    real_submit = parse_pool.submit

    async def submit(*args: object, **kwargs: object) -> object:
        if kwargs.get("label") == "page-ocr-extract":
            raise ParseAdmissionTimeout("parsing", 30.0)
        return await real_submit(*args, **kwargs)

    with fake_vlm(), patch.object(page_ocr.parse_pool, "submit", side_effect=submit), pytest.raises(ParseAdmissionTimeout) as raised:
        await _index(_processor(), small_12)
    assert type(raised.value) is ParseAdmissionTimeout
    assert retry_reason(raised.value) == WAITING_FOR_PARSING_CAPACITY
