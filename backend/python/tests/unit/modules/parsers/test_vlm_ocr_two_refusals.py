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
