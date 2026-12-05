"""A model call that fails during VLM OCR is a provider outage, not bad content: the record is retried (capped).

The real strategy, gateway and processor: a page's model call times out, the gateway raises ProviderUnavailableError, the
OCR gather cancels the other pages and re-raises it, and the processor's catch-all wraps it in a DocumentProcessingError.
"""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.ai_models import OCRProvider
from app.events.processor import Processor
from app.exceptions.indexing_exceptions import DocumentProcessingError
from app.modules.parsers.pdf.vlm_ocr_strategy import VLMOCRStrategy, VlmOutputTruncated
from app.services.llm_gateway import gateway as gateway_module
from app.services.llm_gateway.gateway import LLMGateway, ProviderUnavailableError
from app.services.messaging.error_classifier import (
    MessageErrorClassifier,
    MessageErrorType,
)
from app.utils.error_class import classify_error, innermost_type

classify = MessageErrorClassifier.classify_by_exception


def _causes(exc: BaseException) -> list[BaseException]:
    out: list[BaseException] = []
    cur: BaseException | None = exc
    while cur is not None and cur not in out:
        out.append(cur)
        cur = cur.__cause__
    return out


class _HangingModel:
    async def ainvoke(self, _messages: Any) -> Any:  # noqa: ANN401
        await asyncio.Event().wait()


def _strategy(pages: int) -> VLMOCRStrategy:
    strategy = VLMOCRStrategy(logging.getLogger("ocr-outage"), MagicMock())
    strategy.PAGE_RENDER_BATCH_SIZE = 4
    strategy.CONCURRENCY_LIMIT = 4
    strategy.doc = MagicMock(pages=[MagicMock(width=1, height=2) for _ in range(pages)])
    strategy._pdf_path = "/unused.pdf"
    strategy._render_page_batch_to_base64 = lambda numbers: {n: f"img{n}" for n in numbers}  # type: ignore[method-assign]
    return strategy


def _processor() -> Processor:
    with patch("app.events.processor.DoclingClient"), patch("app.events.processor.DoclingProcessor"):
        proc = Processor(
            logger=logging.getLogger("ocr-outage-proc"), config_service=MagicMock(), indexing_pipeline=MagicMock(),
            graph_provider=AsyncMock(), parsers={}, document_extractor=MagicMock(), sink_orchestrator=MagicMock(),
        )
    proc.config_service.get_config = AsyncMock(return_value={"ocr": [{"provider": OCRProvider.VLM_OCR.value}]})
    return proc


async def _process(proc: Processor, handler: object) -> list[Any]:
    with patch("app.events.processor.OCRHandler", return_value=handler):
        return [e async for e in proc.process_pdf_document_with_ocr("scan.pdf", "rec-1", 1, "upload", "org-1", b"%PDF", "vr-1")]


async def _ocr(strategy: VLMOCRStrategy) -> list[Any]:
    return await _process(_processor(), SimpleNamespace(process_document=lambda _pdf: strategy._preprocess_document()))


async def test_a_page_timeout_that_cancels_the_other_page_is_transient(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gateway_module, "CALL_TIMEOUT_S", 0.05)
    gateway = LLMGateway(4, failure_threshold=5)
    strategy = _strategy(pages=2)
    page_two_waiting = asyncio.Event()
    page_two_cancelled: list[asyncio.CancelledError] = []

    async def call_llm(image_base64: str, page_number: int) -> str:
        if page_number == 1:
            await page_two_waiting.wait()  # page 1 times out only once page 2 is in flight, to be cancelled
            return (await gateway.invoke(_HangingModel(), [], provider="p")).content
        page_two_waiting.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError as cancelled:
            page_two_cancelled.append(cancelled)
            raise
        return "never"

    strategy._call_llm_for_markdown = call_llm  # type: ignore[method-assign]
    with pytest.raises(DocumentProcessingError) as raised:
        await _ocr(strategy)
    exc = raised.value

    # The processor's wrapper, the page's own error, and Python's timeout (raised from the CancelledError it used).
    assert [type(e).__name__ for e in _causes(exc)] == [
        "DocumentProcessingError", "ProviderUnavailableError", "TimeoutError", "CancelledError",
    ]
    # The other page's cancellation is collected by the gather, never put in the chain.
    assert len(page_two_cancelled) == 1 and all(link is not page_two_cancelled[0] for link in _causes(exc))
    # The fields a dead-lettered record logged; the log fields are not changed by this rule.
    assert classify_error(exc) == "bad_request" and innermost_type(exc) == "CancelledError"
    assert classify(exc) == MessageErrorType.TRANSIENT


async def test_a_table_build_outage_that_cancels_the_other_pages_is_transient() -> None:
    """The processor's second gather (create_blocks per OCR page, with model calls for tables): same wrapper."""
    proc = _processor()
    proc.docling_processor = MagicMock()
    proc.docling_processor.parse_document = AsyncMock(return_value=MagicMock())
    page_two_waiting = asyncio.Event()
    cancelled: list[int] = []

    async def create_blocks(conv_res: object, page_number: int) -> object:
        if page_number == 1:
            await page_two_waiting.wait()
            raise ProviderUnavailableError("p could not serve the call: TimeoutError", provider="p")
        page_two_waiting.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(page_number)
            raise

    proc.docling_processor.create_blocks = create_blocks
    handler = SimpleNamespace(process_document=AsyncMock(return_value={
        "pages": [{"page_number": 1, "markdown": "# one"}, {"page_number": 2, "markdown": "# two"}],
    }))
    with pytest.raises(DocumentProcessingError) as raised:
        await _process(proc, handler)

    assert cancelled == [2]
    assert isinstance(raised.value.__cause__, ProviderUnavailableError)
    assert classify(raised.value) == MessageErrorType.TRANSIENT


async def test_every_page_unreadable_stays_terminal() -> None:
    strategy = _strategy(pages=2)

    async def call_llm(image_base64: str, page_number: int) -> str:
        raise VlmOutputTruncated(f"VLM OCR output was truncated for page {page_number}")

    strategy._call_llm_for_markdown = call_llm  # type: ignore[method-assign]
    with pytest.raises(VlmOutputTruncated) as raised:  # an IndexingError: the processor re-raises it unwrapped
        await _ocr(strategy)
    assert classify(raised.value) == MessageErrorType.TERMINAL


async def test_a_shutdown_cancel_propagates_as_a_cancellation() -> None:
    """Not caught and wrapped by the processor, so the record handler leaves the record for redelivery."""
    strategy = _strategy(pages=2)
    started = asyncio.Event()

    async def call_llm(image_base64: str, page_number: int) -> str:
        started.set()
        await asyncio.Event().wait()
        return "never"

    strategy._call_llm_for_markdown = call_llm  # type: ignore[method-assign]
    job = asyncio.create_task(_ocr(strategy))
    await started.wait()
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job


async def test_a_placement_rule_that_cannot_be_read_is_transient_and_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    """The model lookup lets the outage through; the processor wraps it, and the record is retried by its attempts (the
    outage says nothing of a send, so it is not handed back like an open circuit)."""
    from app.modules.indexing.rate_limit_deferral import provider_refusal_wait
    from app.utils.llm import LLMUnavailableError
    from tests.support.model_placement import placement_unreadable

    placement_unreadable(monkeypatch)
    settings = MagicMock()
    settings.get_config = AsyncMock(return_value={
        "llm": [{"provider": "openai", "isDefault": True, "isMultimodal": True, "configuration": {"model": "gpt-4o"}}],
    })
    strategy = VLMOCRStrategy(logging.getLogger("ocr-outage"), settings)

    with pytest.raises(DocumentProcessingError) as raised:
        await _process(_processor(), SimpleNamespace(process_document=lambda _pdf: strategy._get_multimodal_llm()))

    assert type(raised.value) is DocumentProcessingError
    assert isinstance(raised.value.__cause__, LLMUnavailableError)
    assert classify(raised.value) == MessageErrorType.TRANSIENT
    assert provider_refusal_wait(raised.value) is None
