"""The in-process OCR route for an Azure Document Intelligence org: a failure surfaces, it never becomes the text layer."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from app.exceptions.indexing_exceptions import DocumentProcessingError, IndexingError
from app.modules.parsers.pdf.ocr_handler import OCRHandler
from app.services.messaging.error_classifier import (
    MessageErrorClassifier,
    MessageErrorType,
)
from tests.support import azure_di_fake as fake
from tests.unit.events.test_processor import _base_record_dict, _make_processor

SECRET = "S3CR3T-KEY-processor-7f3a91"


def _azure(endpoint: str | None = "https://di.example.test", key: str | None = SECRET) -> dict:
    conf = {k: v for k, v in (("endpoint", endpoint), ("apiKey", key)) if v is not None}
    return {"provider": "azureDI", "configuration": conf}


def _processor(models: dict) -> Any:  # noqa: ANN401
    proc, _, graph, config = _make_processor()
    graph.get_document.return_value = _base_record_dict(mimeType="application/pdf")
    config.get_config = AsyncMock(return_value=models)
    return proc


async def _run(proc: Any, pdf: bytes) -> list:  # noqa: ANN401
    return [
        e async for e in proc.process_pdf_document_with_ocr(
            recordName="t.pdf", recordId="rec-1", version=1, source="upload", orgId="org-1",
            pdf_binary=pdf, virtual_record_id="vr-1",
        )
    ]


@pytest.mark.asyncio
async def test_a_missing_key_fails_loudly_even_when_a_multimodal_model_exists(monkeypatch: pytest.MonkeyPatch) -> None:
    azure = fake.install(monkeypatch)
    llm = {"provider": "openAI", "isMultimodal": True, "configuration": {"model": "gpt-4o"}}
    proc = _processor({"ocr": [_azure(key=None)], "llm": [llm]})
    with patch("app.events.processor.OCRHandler", wraps=OCRHandler) as built, \
            pytest.raises(DocumentProcessingError, match="endpoint or API key") as raised:
        await _run(proc, fake.scanned_pdf(1))
    assert built.call_count == 0 and azure.calls == []
    assert MessageErrorClassifier.classify_by_exception(raised.value) == MessageErrorType.TERMINAL


class _FailingClient(fake.FakeAzureClient):
    async def begin_analyze_document(self, *_a: object, **_k: object) -> Any:  # noqa: ANN401
        raise RuntimeError(f"503 for key {SECRET}")


@pytest.mark.asyncio
async def test_an_azure_failure_propagates_and_is_never_read_from_the_text_layer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("azure.ai.formrecognizer.aio.DocumentAnalysisClient", _FailingClient)
    proc = _processor({"ocr": [_azure()], "llm": []})
    proc.docling_processor = AsyncMock()
    with patch("app.events.processor.IndexingPipeline"), pytest.raises(IndexingError) as raised:
        await _run(proc, fake.scanned_pdf(1))
    proc.docling_processor.parse_document.assert_not_called()
    assert SECRET not in str(raised.value) and SECRET not in repr(getattr(raised.value, "details", ""))
    assert MessageErrorClassifier.classify_by_exception(raised.value) == MessageErrorType.TRANSIENT


@pytest.mark.asyncio
async def test_an_unknown_provider_entry_is_skipped_and_azure_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    azure = fake.install(monkeypatch)
    proc = _processor({"ocr": [{"provider": "notYet"}, _azure()], "llm": []})
    proc.docling_processor = AsyncMock()
    proc.docling_processor.create_blocks.return_value = None
    proc._pipeline = lambda: SimpleNamespace(apply=AsyncMock())
    await _run(proc, fake.scanned_pdf(1))
    assert len(azure.calls) == 1
