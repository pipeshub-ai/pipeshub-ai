"""A configured multimodal model for the page OCR tests, with its answer per page chosen by the test.

``ai_config`` is the configuration service a PDF processor reads its AI settings from. ``fake_vlm`` keeps the real VLM OCR
strategy and handler and replaces only the model call for each page, so what the strategy does with an answer, a refusal or
an outage is the code under test.
"""
from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

from app.exceptions.non_retryable import NonRetryableError
from app.modules.parsers.pdf.vlm_ocr_strategy import VLMOCRStrategy

if TYPE_CHECKING:
    from collections.abc import Iterator

# What the fake model reads on a page it answers: this phrase and the page's number in the document it was sent.
PHRASE = "Page text recognised by the fake vision model"
# AI settings with one multimodal model and no OCR provider: the configuration that turns page OCR on.
MODELS = {"llm": [{"provider": "openAICompatible", "isMultimodal": True, "configuration": {"model": "m"}}], "ocr": []}


def ai_config(models: object = MODELS, *, error: Exception | None = None) -> MagicMock:
    """A configuration service whose ``get_config`` answers *models*, or raises *error*."""
    config = MagicMock()
    config.get_config = AsyncMock(return_value=models, side_effect=error)
    return config


@contextmanager
def fake_vlm(outcomes: dict[int, Any] | None = None, *, cut_off_refusal: bool = False) -> Iterator[list[int]]:
    """The real strategy and handler, with the model call per page replaced; yields the pages sent, in order.

    *outcomes* maps a page of the document sent to OCR (1-based, the subset) to an exception to raise or a text to read;
    any other page reads ``f"{PHRASE} {page}"``. With *cut_off_refusal*, the model refuses the halves of a cut-off page.
    """
    outcomes = outcomes or {}
    sent: list[int] = []

    async def process_page(self: VLMOCRStrategy, page: object, number: int) -> dict[str, Any]:
        sent.append(number)
        outcome = outcomes.get(number, f"{PHRASE} {number}")
        if isinstance(outcome, BaseException):
            raise outcome
        return {"page_number": number, "markdown": outcome, "width": 612, "height": 792}

    async def cut_off_page(self: VLMOCRStrategy, page: object, number: int, cut: object) -> tuple[str, bool]:
        raise NonRetryableError("refused on a half")

    async def no_preload(self: VLMOCRStrategy, numbers: object = None) -> None:
        return None

    with patch.object(VLMOCRStrategy, "process_page", process_page), \
         patch.object(VLMOCRStrategy, "_preload_page_images", no_preload), \
         patch.object(VLMOCRStrategy, "_get_multimodal_llm", AsyncMock(return_value=MagicMock())), \
         patch.object(VLMOCRStrategy, "MAX_RETRY_ATTEMPTS", 0), \
         patch.object(VLMOCRStrategy, "_read_cut_off_page", cut_off_page if cut_off_refusal else VLMOCRStrategy._read_cut_off_page):
        yield sent
