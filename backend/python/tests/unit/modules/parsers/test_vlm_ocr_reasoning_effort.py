"""VLM OCR builds its model with the indexing role's low reasoning effort.

The role lookup asked for ``reasoning_effort="low"``, but the model VLM OCR then built itself carried none, so a model
flagged as reasoning got the factory's default ("high"). On a 4096-token output cap a reasoning model then spent most or
all of each page's answer on reasoning and the visible text was cut off. Built through the real factory; nothing is sent.
"""
from __future__ import annotations

import logging
from typing import Any

import pytest

from app.config.constants.service import config_node_constants
from app.modules.parsers.pdf.vlm_ocr_strategy import VLMOCRStrategy
from tests.support.in_memory_config import InMemoryConfigService
from tests.support.provider_configs import BASE


def _service(*, reasoning: bool, role: bool = False, default: bool = True) -> InMemoryConfigService:
    entry: dict[str, Any] = {
        "provider": "openAICompatible", "modelKey": "k1", "isDefault": default, "isMultimodal": True,
        "isReasoning": reasoning, "configuration": {**BASE, "model": "some-vl"},
    }
    models: dict[str, Any] = {"llm": [entry]}
    if role:
        models["modelRoles"] = {"indexing": {"modelType": "llm", "modelKey": "k1"}}
    service = InMemoryConfigService()
    service.values[config_node_constants.AI_MODELS.value] = models
    return service


@pytest.mark.parametrize("selection", ["role", "default", "first_multimodal"])
async def test_a_reasoning_model_is_built_with_low_effort(selection: str) -> None:
    service = _service(reasoning=True, role=selection == "role", default=selection != "first_multimodal")
    model = await VLMOCRStrategy(logging.getLogger("t"), service)._get_multimodal_llm()
    assert getattr(model, "reasoning_effort", None) == "low"


async def test_a_model_not_flagged_as_reasoning_is_asked_not_to_think() -> None:
    """It may think unless told otherwise. A server without the setting is asked again without it (`refused_effort`)."""
    model = await VLMOCRStrategy(logging.getLogger("t"), _service(reasoning=False))._get_multimodal_llm()
    assert getattr(model, "reasoning_effort", None) == "none"
