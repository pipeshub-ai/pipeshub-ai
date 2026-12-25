"""An org whose OCR provider is Azure Document Intelligence is read by it on every route that reads scanned
PDFs (the in-process route, the parsing service's route and the page OCR of a text PDF), through one resolution
(``resolve_configured_ocr``). A configured provider is never skipped for the text layer; an org with none keeps it.
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.exceptions.indexing_exceptions import (
    DocumentProcessingError,
    MultimodalModelNotConfiguredError,
)
from app.modules.parsers.pdf.ocr_handler import OCRHandler
from app.modules.parsers.pdf.ocr_resolution import resolve_configured_ocr
from app.services.parsing.providers.ocr_parser import OCRParser
from tests.support import azure_di_fake as fake

log = logging.getLogger("test")


@pytest.fixture
def azure(monkeypatch: pytest.MonkeyPatch) -> type[fake.FakeAzureClient]:
    return fake.install(monkeypatch)


class _Config:
    def __init__(self, models: dict) -> None:
        self.models = models

    async def get_config(self, *_args: object, **_kwargs: object) -> dict:
        return self.models


@pytest.mark.asyncio
async def test_handler_reads_every_page_with_azure(azure: type[fake.FakeAzureClient]) -> None:
    handler = OCRHandler(log, "azureDI", endpoint="https://di.example.test", key="k-1")
    result = await handler.process_document(fake.scanned_pdf(2))
    assert [p["page_number"] for p in result["pages"]] == [1, 2]
    assert all(p["markdown"] == fake.EXPECTED_MARKDOWN for p in result["pages"])
    assert result["unreadable_pages"] == []
    assert azure.calls == [{
        "model": "prebuilt-document", "bytes": azure.calls[0]["bytes"], "pages": [1, 2], "spec": "1-2",
        "endpoint": "https://di.example.test",
    }]


def test_resolution_of_each_provider() -> None:
    config = MagicMock()
    azure = resolve_configured_ocr(log, fake.AZURE_MODELS, config)
    assert azure is not None and azure.provider == "azureDI" and azure.handler.provider == "azureDI"
    vlm = resolve_configured_ocr(log, {"ocr": [{"provider": "vlmOCR", "configuration": {}}]}, config)
    assert vlm is not None and vlm.provider == "vlmOCR"
    assert resolve_configured_ocr(log, {"ocr": [], "llm": []}, config) is None
    assert resolve_configured_ocr(log, None, config) is None


def test_azure_entry_without_a_key_is_refused_not_skipped() -> None:
    models = {"ocr": [{"provider": "azureDI", "configuration": {"endpoint": "https://di.example.test"}}]}
    with pytest.raises(DocumentProcessingError, match="endpoint or API key"):
        resolve_configured_ocr(log, models, MagicMock())


class _MdParser:
    def __init__(self) -> None:
        self.seen: list[str] = []

    async def parse_to_blocks(self, markdown: str, page_number: int | None = None) -> None:
        self.seen.append(markdown)


@pytest.mark.asyncio
async def test_registry_route_reads_an_azure_org_with_azure(azure: type[fake.FakeAzureClient]) -> None:
    default = AsyncMock()
    default.provider = "vlmOCR"
    default.process_document.side_effect = MultimodalModelNotConfiguredError("no model")
    md = _MdParser()
    parser = OCRParser(default, md, None, _Config(fake.AZURE_MODELS))
    result = await parser.parse(fake.scanned_pdf(2), "scan.pdf")
    assert md.seen == [fake.EXPECTED_MARKDOWN, fake.EXPECTED_MARKDOWN]
    assert result.metadata["ocr_provider"] == "azureDI"
    assert len(azure.calls) == 1
    default.process_document.assert_not_called()


@pytest.mark.asyncio
async def test_registry_route_without_ocr_provider_keeps_the_default_route(azure: type[fake.FakeAzureClient]) -> None:
    default = AsyncMock()
    default.provider = "vlmOCR"
    default.process_document.side_effect = MultimodalModelNotConfiguredError("no model")
    parser = OCRParser(default, _MdParser(), None, _Config({"ocr": [], "llm": []}))
    with pytest.raises(MultimodalModelNotConfiguredError):
        await parser.parse(fake.scanned_pdf(1), "scan.pdf")
    assert azure.calls == []


@pytest.mark.asyncio
async def test_registry_route_vlm_org_is_unchanged(azure: type[fake.FakeAzureClient]) -> None:
    vlm = AsyncMock()
    vlm.provider = "vlmOCR"
    vlm.process_document.return_value = {"pages": [{"page_number": 1, "markdown": "from the model"}]}
    md = _MdParser()
    config = _Config({"ocr": [{"provider": "vlmOCR", "configuration": {}}]})
    parser = OCRParser(vlm, md, None, config)
    from unittest.mock import patch

    from app.modules.parsers.pdf.ocr_resolution import ResolvedOcr

    # The resolver builds its own VLM handler for the entry.
    with patch("app.services.parsing.providers.ocr_parser.resolve_configured_ocr", return_value=ResolvedOcr(vlm, "vlmOCR")):
        await parser.parse(b"%PDF-", "scan.pdf")
    assert md.seen == ["from the model"]
    assert azure.calls == []


@pytest.mark.asyncio
async def test_page_ocr_of_a_text_pdf_uses_azure_for_an_azure_org() -> None:
    from app.modules.parsers.pdf.page_ocr import _vlm_ocr_handler

    handler = await _vlm_ocr_handler(_Config(fake.AZURE_MODELS), log)  # type: ignore[arg-type]
    assert handler is not None and handler.provider == "azureDI"
    assert await _vlm_ocr_handler(_Config({"ocr": [], "llm": []}), log) is None  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_page_ocr_with_an_azure_entry_without_a_key_is_a_handler_error_not_silence() -> None:
    from app.modules.parsers.pdf.page_ocr import _vlm_ocr_handler

    entry = {"provider": "azureDI", "configuration": {"endpoint": "https://di.example.test"}}
    with pytest.raises(DocumentProcessingError, match="endpoint or API key"):
        await _vlm_ocr_handler(_Config({"ocr": [entry], "llm": []}), log)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_page_ocr_vlm_and_multimodal_handlers_keep_containing_page_refusals() -> None:
    from unittest.mock import patch

    from app.modules.parsers.pdf.page_ocr import _vlm_ocr_handler

    vlm = await _vlm_ocr_handler(_Config({"ocr": [{"provider": "vlmOCR"}]}), log)  # type: ignore[arg-type]
    assert vlm is not None and vlm.provider == "vlmOCR" and vlm._strategy_kwargs.get("contain_page_refusals") is True
    with patch("app.modules.parsers.pdf.page_ocr.is_multimodal_llm", return_value=True):
        model = await _vlm_ocr_handler(_Config({"ocr": [], "llm": [{"provider": "x"}]}), log)  # type: ignore[arg-type]
    assert model is not None and model.provider == "vlmOCR" and model._strategy_kwargs.get("contain_page_refusals") is True
