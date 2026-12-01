"""A refusal that ends a concurrent OCR run counts as "nothing sent" only when no page sent."""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest

from app.modules.indexing.rate_limit_deferral import provider_refusal_wait
from app.modules.parsers.pdf.vlm_ocr_strategy import VLMOCRStrategy
from app.services.llm_gateway.gateway import ProviderUnavailableError


def _strategy(outcomes: list) -> VLMOCRStrategy:
    strat = VLMOCRStrategy.__new__(VLMOCRStrategy)
    strat.logger = MagicMock()
    strat.CONCURRENCY_LIMIT = 4
    strat.MAX_RETRY_ATTEMPTS = 0
    strat.PAGE_RENDER_BATCH_SIZE = 8
    strat.doc = MagicMock(pages=[MagicMock(width=1, height=1) for _ in outcomes])
    strat._page_images = {}

    async def preload(_numbers):  # noqa: ANN202
        return None

    async def process_page(page, number):  # noqa: ANN202
        await asyncio.sleep(0.01 * number)
        out = outcomes[number - 1]
        if isinstance(out, BaseException):
            if getattr(out, "sent", None) is True:
                strat._note_page_sent()
            raise out
        strat._note_page_sent()  # an answered page went to the provider
        return {"page_number": number, "markdown": "x", "width": 1, "height": 1}

    strat._preload_page_images = preload
    strat.process_page = process_page
    return strat


def _refusal() -> ProviderUnavailableError:
    return ProviderUnavailableError("circuit open", provider="p", retry_after=30.0, sent=False)


@pytest.mark.asyncio
async def test_a_refusal_with_no_page_sent_stays_a_refusal() -> None:
    strat = _strategy([_refusal(), _refusal()])
    with pytest.raises(ProviderUnavailableError) as raised:
        await strat._preprocess_document()
    assert provider_refusal_wait(raised.value) is not None


@pytest.mark.asyncio
async def test_a_refusal_after_a_page_was_answered_counts_as_sent() -> None:
    strat = _strategy(["ok", _refusal()])
    with pytest.raises(ProviderUnavailableError) as raised:
        await strat._preprocess_document()
    assert provider_refusal_wait(raised.value) is None


@pytest.mark.asyncio
async def test_a_refusal_while_another_page_is_in_flight_counts_as_sent() -> None:
    strat = _strategy(["ok", "ok"])
    started = asyncio.Event()
    refusal = _refusal()

    async def process_page(page, number):  # noqa: ANN202
        if number == 1:
            strat._note_page_sent()  # page 1's request is out and has not answered
            started.set()
            await asyncio.Event().wait()
        await started.wait()
        raise refusal

    strat.process_page = process_page
    with pytest.raises(ProviderUnavailableError) as raised:
        await strat._preprocess_document()
    assert raised.value is refusal
    assert refusal.sent is True  # converted: the run had a request in flight
    assert provider_refusal_wait(raised.value) is None


@pytest.mark.asyncio
async def test_pages_served_from_the_stored_results_are_not_sends() -> None:
    """Page 1 comes from the paid-result cache (no request); page 2 is refused before sending: the run stays deferrable."""
    strat = _strategy(["ok", _refusal()])

    async def process_page(page, number):  # noqa: ANN202
        if number == 1:
            return {"page_number": 1, "markdown": "cached", "width": 1, "height": 1}  # no _note_page_sent: nothing went out
        await asyncio.sleep(0.01)
        raise _refusal()

    strat.process_page = process_page
    with pytest.raises(ProviderUnavailableError) as raised:
        await strat._preprocess_document()
    assert raised.value.sent is False
    assert provider_refusal_wait(raised.value) is not None


@pytest.mark.asyncio
async def test_a_page_whose_truncated_answer_is_retried_into_a_refusal_counts_as_sent() -> None:
    from app.modules.parsers.pdf.vlm_ocr_strategy import VlmOutputTruncated

    calls = {"n": 0}
    strat = _strategy(["ok"])
    strat.MAX_RETRY_ATTEMPTS = 2

    async def process_page(page, number):  # noqa: ANN202
        calls["n"] += 1
        if calls["n"] == 1:
            raise VlmOutputTruncated("cut off")  # a paid answer came back
        raise _refusal()  # the retry is refused

    strat.process_page = process_page
    with pytest.raises(ProviderUnavailableError) as raised:
        await strat._preprocess_document()
    assert provider_refusal_wait(raised.value) is None
