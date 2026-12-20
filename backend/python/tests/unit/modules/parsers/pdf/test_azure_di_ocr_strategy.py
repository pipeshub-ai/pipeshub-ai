"""The Azure Document Intelligence OCR strategy: its page list, its deadline, and how its failures surface."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

import pytest

from app.modules.ocr.azure_di import page_spec
from app.modules.ocr.provider import OcrBackendError
from app.modules.parsers.pdf import azure_di_ocr_strategy
from app.modules.parsers.pdf.azure_di_ocr_strategy import document_timeout_s
from app.modules.parsers.pdf.ocr_handler import OCRHandler
from app.modules.parsers.pdf.ocr_resolution import resolve_configured_ocr
from tests.support import azure_di_fake as fake
from tests.support.log_capture import assert_not_logged

log = logging.getLogger("test.azure.strategy")
SECRET = "S3CR3T-KEY-strategy-7f3a91"
ENDPOINT = "https://di.example.test"


@pytest.fixture
def azure(monkeypatch: pytest.MonkeyPatch) -> type[fake.FakeAzureClient]:
    return fake.install(monkeypatch)


def _handler() -> OCRHandler:
    return OCRHandler(log, "azureDI", endpoint=ENDPOINT, key=SECRET)


@pytest.mark.parametrize(
    ("pages", "spec"),
    [([1], "1"), ([1, 2], "1-2"), (list(range(1, 501)), "1-500"), ([1, 2, 3, 7], "1-3,7"), ([2, 4, 5, 9], "2,4-5,9")],
)
def test_contiguous_pages_are_sent_as_a_range(pages: list[int], spec: str) -> None:
    assert page_spec(pages) == spec
    assert fake.pages_of(spec) == pages


@pytest.mark.asyncio
async def test_a_whole_document_is_one_range_not_a_page_list(azure: type[fake.FakeAzureClient]) -> None:
    await _handler().process_document(fake.scanned_pdf(30))
    assert azure.calls[0]["spec"] == "1-30" and azure.calls[0]["pages"] == list(range(1, 31))


class _PartialClient(fake.FakeAzureClient):
    """Answers only some pages, and adds an out-of-range page and a page 0."""

    answer: set[int] = set()

    async def begin_analyze_document(self, model: str, document: bytes, pages: str) -> Any:  # noqa: ANN401
        wanted = fake.pages_of(pages)
        type(self).calls.append({"pages": wanted})
        keep = [n for n in wanted if n in self.answer] + [0, 999]

        async def result() -> Any:  # noqa: ANN401
            return SimpleNamespace(pages=[fake.analysis_page(n) for n in keep])

        return SimpleNamespace(result=result)


@pytest.mark.asyncio
async def test_pages_are_one_based_missing_pages_unreadable_out_of_range_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    _PartialClient.calls = []
    _PartialClient.answer = {1, 3}
    monkeypatch.setattr("azure.ai.formrecognizer.aio.DocumentAnalysisClient", _PartialClient)
    result = await _handler().process_document(fake.scanned_pdf(3))
    assert _PartialClient.calls == [{"pages": [1, 2, 3]}]
    assert [p["page_number"] for p in result["pages"]] == [1, 2, 3]
    assert result["pages"][1]["markdown"] == ""
    assert result["unreadable_pages"] == [2]


@pytest.mark.asyncio
async def test_a_single_page_pdf(azure: type[fake.FakeAzureClient]) -> None:
    result = await _handler().process_document(fake.scanned_pdf(1))
    assert azure.calls[0]["pages"] == [1] and len(result["pages"]) == 1


@pytest.mark.asyncio
async def test_a_file_that_is_not_a_pdf_raises_and_sends_nothing(azure: type[fake.FakeAzureClient]) -> None:
    with pytest.raises(Exception):  # noqa: B017
        await _handler().process_document(b"not a pdf")
    assert azure.calls == []


class _FailingClient(fake.FakeAzureClient):
    async def begin_analyze_document(self, *_a: object, **_k: object) -> Any:  # noqa: ANN401
        raise RuntimeError(f"401 for key {SECRET}")


@pytest.mark.asyncio
async def test_a_backend_error_propagates_without_the_key_and_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.messaging.error_classifier import (
        MessageErrorClassifier,
        MessageErrorType,
    )

    monkeypatch.setattr("azure.ai.formrecognizer.aio.DocumentAnalysisClient", _FailingClient)
    with pytest.raises(OcrBackendError) as raised:
        await _handler().process_document(fake.scanned_pdf(1))
    assert SECRET not in str(raised.value)
    assert MessageErrorClassifier.classify_by_exception(raised.value) == MessageErrorType.TRANSIENT


@pytest.mark.asyncio
async def test_no_secret_in_the_logs(azure: type[fake.FakeAzureClient], caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    resolved = resolve_configured_ocr(log, {"ocr": [{"provider": "azureDI", "configuration": {"endpoint": ENDPOINT, "apiKey": SECRET}}]}, None)  # type: ignore[arg-type]
    assert resolved is not None
    await resolved.handler.process_document(fake.scanned_pdf(2))
    assert_not_logged(caplog.records, SECRET)


# ---- the deadline: its own setting, not the local OCR engines' ----

def test_the_default_deadline_grows_with_the_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(azure_di_ocr_strategy.TIMEOUT_ENV, raising=False)
    assert document_timeout_s(1) == 63.0
    assert document_timeout_s(500) == 1560.0


def test_the_deadline_does_not_depend_on_the_local_ocr_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(azure_di_ocr_strategy.TIMEOUT_ENV, raising=False)
    before = document_timeout_s(100)
    monkeypatch.setenv("OCR_JOBS", "16")
    monkeypatch.setenv("OCR_DOCUMENT_TIMEOUT_SECONDS", "5")
    assert document_timeout_s(100) == before


def test_the_environment_sets_a_fixed_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(azure_di_ocr_strategy.TIMEOUT_ENV, "900")
    assert document_timeout_s(2) == 900.0 and document_timeout_s(500) == 900.0


@pytest.mark.asyncio
async def test_the_provider_is_called_with_that_deadline(monkeypatch: pytest.MonkeyPatch, azure: type[fake.FakeAzureClient]) -> None:
    monkeypatch.delenv(azure_di_ocr_strategy.TIMEOUT_ENV, raising=False)
    seen: list[float] = []
    real = azure_di_ocr_strategy.AzureDocumentIntelligenceProvider.recognize

    async def spy(self: Any, pdf: bytes, pages: Any, *, timeout_s: float, script: str | None = None) -> Any:  # noqa: ANN401
        seen.append(timeout_s)
        return await real(self, pdf, pages, timeout_s=timeout_s, script=script)

    monkeypatch.setattr(azure_di_ocr_strategy.AzureDocumentIntelligenceProvider, "recognize", spy)
    await _handler().process_document(fake.scanned_pdf(4))
    assert seen == [document_timeout_s(4)] == [72.0]


@pytest.mark.asyncio
async def test_a_document_over_the_page_limit_is_refused_and_sends_nothing(
    monkeypatch: pytest.MonkeyPatch, azure: type[fake.FakeAzureClient]
) -> None:
    from app.exceptions.indexing_exceptions import DocumentProcessingError

    monkeypatch.setenv(azure_di_ocr_strategy.MAX_PAGES_ENV, "2")
    with pytest.raises(DocumentProcessingError, match="too large for OCR"):
        await _handler().process_document(fake.scanned_pdf(3))
    assert azure.calls == []
    result = await _handler().process_document(fake.scanned_pdf(2))
    assert len(result["pages"]) == 2


@pytest.mark.asyncio
async def test_one_deadline_covers_the_submission_and_the_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from app.modules.ocr.azure_di import AzureDocumentIntelligenceProvider

    class _SlowSubmit(fake.FakeAzureClient):
        async def begin_analyze_document(self, *_a: object, **_k: object) -> Any:  # noqa: ANN401
            await asyncio.sleep(5)

    provider = AzureDocumentIntelligenceProvider(
        {"configuration": {"endpoint": ENDPOINT, "apiKey": SECRET}}, client_factory=_SlowSubmit
    )
    with pytest.raises(OcrBackendError, match="in time"):
        await provider.recognize(fake.scanned_pdf(1), [1], timeout_s=0.05)
