"""IX1 QA r2 probe: with a page already answered, the refusal that is RAISED must read as sent, whichever of several refusals it is.

The fix marks only the first refusal in task order (`next(...)`); the bare `raise` re-raises whichever error ended the gather.
Delay patterns make two refusals settle in the same loop turn with the later task raising first.
"""
from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest

from app.modules.indexing.rate_limit_deferral import provider_refusal_wait
from app.modules.parsers.pdf.vlm_ocr_strategy import VLMOCRStrategy
from app.services.llm_gateway.gateway import ProviderUnavailableError


def _strategy(plan: list) -> VLMOCRStrategy:
    strat = VLMOCRStrategy.__new__(VLMOCRStrategy)
    strat.logger = MagicMock()
    strat.CONCURRENCY_LIMIT = 8
    strat.MAX_RETRY_ATTEMPTS = 0
    strat.PAGE_RENDER_BATCH_SIZE = 8
    strat.doc = MagicMock(pages=[MagicMock(width=1, height=1) for _ in plan])
    strat._page_images = {}

    async def preload(_numbers):  # noqa: ANN202
        return None

    async def process_page(page, number):  # noqa: ANN202
        delay, out = plan[number - 1]
        if delay is None:
            pass  # same tick, no sleep
        else:
            await asyncio.sleep(delay)
        if isinstance(out, BaseException):
            raise out
        strat._note_page_sent()
        return {"page_number": number, "markdown": "x", "width": 1, "height": 1}

    strat._preload_page_images = preload
    strat.process_page = process_page
    return strat


def _refusal(tag: str) -> ProviderUnavailableError:
    return ProviderUnavailableError(f"circuit open {tag}", provider="p", retry_after=30.0, sent=False)


PLANS = {
    "same-tick": [(0.0, "ok"), (None, "R2"), (None, "R3")],
    "later-raises-first": [(0.0, "ok"), (0.02, "R2"), (0.0199, "R3")],
    "three-refusals": [(0.0, "ok"), (0.01, "R2"), (0.01, "R3"), (0.01, "R4")],
}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", list(PLANS))
async def test_the_raised_refusal_counts_as_sent_after_a_page_was_answered(name: str) -> None:
    plan = [(d, _refusal(o) if o.startswith("R") else o) for d, o in PLANS[name]]
    strat = _strategy(plan)
    with pytest.raises(ProviderUnavailableError) as raised:
        await strat._preprocess_document()
    refusals = [o for _, o in plan if isinstance(o, BaseException)]
    print(name, "raised:", raised.value, "sent flags:", [r.sent for r in refusals])
    assert provider_refusal_wait(raised.value) is None, "a page was answered, yet the raised refusal reads as nothing sent"


def _refusing_strategy(contain: bool | None, cut_off: bool = False) -> VLMOCRStrategy:
    """Three pages; page 2's call (or, with *cut_off*, the read of its halves) is refused for good."""
    from app.exceptions.non_retryable import NonRetryableError
    from app.modules.parsers.pdf.vlm_ocr_strategy import VlmOutputTruncated

    strat = _strategy([(0.0, "ok")] * 3)
    if contain is not None:
        strat.contain_page_refusals = contain

    async def process_page(page, number):  # noqa: ANN202
        if number == 2:
            raise VlmOutputTruncated("cut") if cut_off else NonRetryableError("refused")
        return {"page_number": number, "markdown": "x", "width": 1, "height": 1}

    async def cut_off_page(page, number, cut):  # noqa: ANN202
        raise NonRetryableError("refused on a half")

    strat.process_page = process_page
    strat._read_cut_off_page = cut_off_page
    return strat


@pytest.mark.asyncio
@pytest.mark.parametrize("cut_off", [False, True], ids=["whole-page", "half-of-a-cut-off-page"])
async def test_whole_document_ocr_still_stops_at_the_first_refusal(cut_off: bool) -> None:
    from app.exceptions.non_retryable import NonRetryableError

    for contain in (None, False):  # the default, and the argument given as False
        with pytest.raises(NonRetryableError):
            await _refusing_strategy(contain, cut_off)._preprocess_document()


@pytest.mark.asyncio
@pytest.mark.parametrize("cut_off", [False, True], ids=["whole-page", "half-of-a-cut-off-page"])
async def test_a_contained_refusal_gives_up_only_that_page(cut_off: bool) -> None:
    result = await _refusing_strategy(True, cut_off)._preprocess_document()
    assert result["refused_pages"] == [2]
    assert [p["markdown"] for p in result["pages"]] == ["x", "", "x"]
    assert "NonRetryableError" in result["failure_classes"]


def test_the_handler_builds_a_strategy_that_does_not_contain_refusals_unless_asked() -> None:
    from app.modules.parsers.pdf.ocr_handler import OCRHandler

    logger = MagicMock()
    assert OCRHandler(logger, "vlmOCR", config=MagicMock())._create_strategy("vlmOCR", config=MagicMock()).contain_page_refusals is False
    handler = OCRHandler(logger, "vlmOCR", config=MagicMock(), contain_page_refusals=True)
    assert handler._create_strategy("vlmOCR", **handler._strategy_kwargs).contain_page_refusals is True
    # Other stored arguments are not handed to the strategy.
    handler = OCRHandler(logger, "vlmOCR", config=MagicMock(), endpoint="e", key="k", model_id="m")
    handler._create_strategy("vlmOCR", **handler._strategy_kwargs)
    assert VLMOCRStrategy.contain_page_refusals is False
