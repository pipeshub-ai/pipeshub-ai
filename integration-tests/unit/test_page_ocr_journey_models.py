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


def test_a_kb_whose_indexing_fails_is_deleted_by_the_setup_that_made_it() -> None:
    import asyncio
    import importlib.util

    spec = importlib.util.spec_from_file_location("page_ocr_journeys", JOURNEYS)
    journeys = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(journeys)
    kb_client = MagicMock()
    kb_client.create_kb.return_value = {"id": "kb-1"}
    kb_client.upload_file.return_value = {"summary": {"failed": 0}, "records": [{"recordId": "r-1"}]}
    with patch.object(journeys, "wait_for_virtual_id", side_effect=TimeoutError("not indexed")):
        try:
            asyncio.run(journeys._index(kb_client, MagicMock(), MagicMock(), "org-1", "x.pdf", b"%PDF"))
        except TimeoutError:
            pass
        else:
            raise AssertionError("the failure was swallowed")
    kb_client.delete_kb.assert_called_once_with("kb-1")
