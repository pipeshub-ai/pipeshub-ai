"""The page OCR journeys need an org with an LLM that reads images: they must ask for it, and it must be seeded as one."""

from __future__ import annotations

import ast
from pathlib import Path
from unittest.mock import MagicMock, patch

from helper import ai_models_setup as setup

JOURNEYS = Path(__file__).resolve().parents[1] / "parsers" / "test_parsing_service_page_ocr.py"


def test_every_journey_asks_for_the_multimodal_models() -> None:
    tree = ast.parse(JOURNEYS.read_text())
    journeys = [n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name.startswith("test_")]
    assert len(journeys) == 2
    for journey in journeys:
        names = {a.arg for a in journey.args.args}
        assert "ai_models_multimodal_configured" in names, f"{journey.name} would run with no image-reading model"
        assert "ai_models_configured" not in names, f"{journey.name} seeds a text-only model too"


def test_the_multimodal_variant_seeds_an_llm_that_reads_images() -> None:
    client = MagicMock()
    with patch.object(setup, "setup_test_llm_model") as llm, patch.object(setup, "setup_test_embedding_model"):
        setup.setup_test_indexing_models(client, multimodal_llm=True)
        assert llm.call_args.kwargs.get("is_multimodal") is True
        setup.setup_test_indexing_models(client)
        assert llm.call_args.kwargs.get("is_multimodal") is False
