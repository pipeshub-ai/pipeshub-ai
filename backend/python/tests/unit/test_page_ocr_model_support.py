"""``tests/support/page_ocr_model.py``: the settings answer what they are given, and the fake model is undone on exit."""
from __future__ import annotations

import pytest

from app.modules.parsers.pdf.vlm_ocr_strategy import VLMOCRStrategy
from tests.support.page_ocr_model import MODELS, PHRASE, ai_config, fake_vlm


@pytest.mark.asyncio
async def test_ai_config_answers_its_models_or_raises_its_error() -> None:
    assert await ai_config().get_config("/services/aiModels") == MODELS
    with pytest.raises(ConnectionError):
        await ai_config(error=ConnectionError("down")).get_config("/services/aiModels")


@pytest.mark.asyncio
async def test_fake_vlm_answers_per_page_records_what_was_sent_and_restores_the_strategy() -> None:
    real = VLMOCRStrategy.process_page
    with fake_vlm({2: "custom", 3: TimeoutError("slow")}) as sent:
        strategy = VLMOCRStrategy.__new__(VLMOCRStrategy)
        assert (await strategy.process_page(None, 1))["markdown"] == f"{PHRASE} 1"
        assert (await strategy.process_page(None, 2))["markdown"] == "custom"
        with pytest.raises(TimeoutError):
            await strategy.process_page(None, 3)
    assert sent == [1, 2, 3]
    assert VLMOCRStrategy.process_page is real
