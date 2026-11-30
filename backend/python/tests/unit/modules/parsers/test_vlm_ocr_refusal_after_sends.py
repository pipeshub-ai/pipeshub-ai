"""A refusal that ends a concurrent OCR run counts as "nothing sent" only when no page sent."""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest

from app.modules.parsers.pdf.vlm_ocr_strategy import VLMOCRStrategy
from app.services.llm_gateway.gateway import ProviderUnavailableError
from app.modules.indexing.rate_limit_deferral import provider_refusal_wait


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

    async def process_page(page, number):  # noqa: ANN202, ANN001
        await asyncio.sleep(0.01 * number)
        out = outcomes[number - 1]
        if isinstance(out, BaseException):
            raise out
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
async def test_a_refusal_after_a_page_failed_after_sending_counts_as_sent() -> None:
    sent_failure = ProviderUnavailableError("503", provider="p", sent=True)
    strat = _strategy([sent_failure, _refusal()])
    with pytest.raises(ProviderUnavailableError) as raised:
        await strat._preprocess_document()
    assert provider_refusal_wait(raised.value) is None or raised.value.sent


@pytest.mark.asyncio
async def test_a_page_whose_truncated_answer_is_retried_into_a_refusal_counts_as_sent() -> None:
    from app.modules.parsers.pdf.vlm_ocr_strategy import VlmOutputTruncated

    calls = {"n": 0}
    strat = _strategy(["ok"])
    strat.MAX_RETRY_ATTEMPTS = 2

    async def process_page(page, number):  # noqa: ANN202, ANN001
        calls["n"] += 1
        if calls["n"] == 1:
            raise VlmOutputTruncated("cut off")  # a paid answer came back
        raise _refusal()  # the retry is refused

    strat.process_page = process_page
    with pytest.raises(ProviderUnavailableError) as raised:
        await strat._preprocess_document()
    assert provider_refusal_wait(raised.value) is None
