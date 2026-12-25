"""A private workspace sends no page to an Azure Document Intelligence endpoint that is not on its own network.

The mode is read at the submission (``AzureDocumentIntelligenceProvider.recognize``), which every route reaches: the
generic OCR pipeline, the scanned-PDF strategy of the in-process and parsing-service routes, and page OCR. So a
workspace that turned private after its route chose Azure still sends nothing. A local endpoint (by the provider
table) is still read, as the OCR selection allows.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.modules.ocr import azure_di
from app.modules.ocr.azure_di import AzureDocumentIntelligenceProvider
from app.modules.ocr.provider import OCR_ENDPOINT_NOT_LOCAL, OcrEndpointNotLocalError
from app.modules.parsers.pdf.ocr_resolution import resolve_configured_ocr
from app.utils.user_errors import to_user_reason
from tests.support import azure_di_fake as fake
from tests.unit.modules.ocr.test_selection import LOCAL_AZURE_DI, _local_ocr_table

LOG = logging.getLogger("test.azure.private")
CLOUD_AZURE_DI = {
    "provider": "azureDI", "configuration": {"endpoint": "https://di.example.test", "apiKey": "k"},
}


class _Client:
    def __init__(self) -> None:
        self.submitted: list[str] = []

    async def __aenter__(self) -> _Client:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def begin_analyze_document(self, model: str, **kwargs: Any) -> Any:  # noqa: ANN401
        self.submitted.append(str(kwargs.get("pages")))
        return SimpleNamespace(result=AsyncMock(return_value=SimpleNamespace(pages=[])))


@pytest.fixture
def table(monkeypatch: pytest.MonkeyPatch) -> None:
    """The provider table with an OCR row: an entry declared local at a private address is local."""
    monkeypatch.setattr(azure_di, "entry_is_local", _local_ocr_table)


def _mode(monkeypatch: pytest.MonkeyPatch, *private: bool) -> None:
    monkeypatch.setattr(azure_di, "indexing_mode", AsyncMock(side_effect=[SimpleNamespace(private=p) for p in private]))


@pytest.mark.usefixtures("table")
async def test_a_private_workspace_sends_nothing_to_an_endpoint_off_its_network(monkeypatch: pytest.MonkeyPatch) -> None:
    _mode(monkeypatch, True)
    client = _Client()
    with pytest.raises(OcrEndpointNotLocalError) as refused:
        await AzureDocumentIntelligenceProvider(CLOUD_AZURE_DI, client_factory=lambda *_: client).recognize(
            b"%PDF", [1], timeout_s=10,
        )
    assert client.submitted == []
    assert to_user_reason(refused.value) == OCR_ENDPOINT_NOT_LOCAL


@pytest.mark.usefixtures("table")
@pytest.mark.parametrize(("entry", "private"), [(LOCAL_AZURE_DI, True), (CLOUD_AZURE_DI, False)], ids=["private-local", "cloud"])
async def test_a_local_endpoint_or_a_cloud_workspace_is_sent_the_pages(
    monkeypatch: pytest.MonkeyPatch, entry: dict[str, Any], private: bool,
) -> None:
    _mode(monkeypatch, private)
    client = _Client()
    await AzureDocumentIntelligenceProvider(entry, client_factory=lambda *_: client).recognize(b"%PDF", [1], timeout_s=10)
    assert client.submitted == ["1"]


@pytest.mark.usefixtures("table")
@pytest.mark.parametrize(("entry", "sent"), [(CLOUD_AZURE_DI, False), (LOCAL_AZURE_DI, True)], ids=["cloud-entry", "local-entry"])
async def test_the_scanned_pdf_route_keeps_the_entrys_locality(
    monkeypatch: pytest.MonkeyPatch, entry: dict[str, Any], sent: bool,
) -> None:
    """The in-process and parsing-service routes build their handler from the saved entry: its locality reaches the
    provider, so the same entry is judged as the OCR selection judges it."""
    azure = fake.install(monkeypatch)
    _mode(monkeypatch, True)
    resolved = resolve_configured_ocr(LOG, {"ocr": [entry]}, SimpleNamespace())
    assert resolved is not None
    if sent:
        await resolved.handler.process_document(fake.scanned_pdf(1))
    else:
        with pytest.raises(OcrEndpointNotLocalError):
            await resolved.handler.process_document(fake.scanned_pdf(1))
    assert bool(azure.calls) is sent


@pytest.mark.usefixtures("table")
async def test_a_workspace_that_turns_private_during_the_deletion_check_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The deletion check reads a store and may wait: the mode is read after it, as the last step before the submission,
    so a switch to private made while it waited is seen."""
    state = {"private": False}

    async def _mode_now(*_: object, **__: object) -> SimpleNamespace:
        return SimpleNamespace(private=state["private"])

    async def _check_while_the_admin_switches(_site: str) -> None:
        state["private"] = True

    monkeypatch.setattr(azure_di, "indexing_mode", _mode_now)
    monkeypatch.setattr(azure_di, "ensure_bound_record_alive", _check_while_the_admin_switches)
    client = _Client()
    with pytest.raises(OcrEndpointNotLocalError):
        await AzureDocumentIntelligenceProvider(CLOUD_AZURE_DI, client_factory=lambda *_: client).recognize(
            b"%PDF", [1], timeout_s=10,
        )
    assert client.submitted == []
