"""Azure Document Intelligence is a paid call: a record deleted while its parse is in flight is never sent to it.

The check is the bound delivery guard every paid path uses (``ensure_record_alive``), made before the PDF is submitted,
so the generic OCR pipeline, the scanned-PDF strategy and page OCR of a mixed PDF all get it.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.modules.ocr.azure_di import AzureDocumentIntelligenceProvider
from app.services.paid_cache.orphan import (
    DeliveryGuard,
    ProbeResult,
    RecordGone,
    bind_guard,
)

ENTRY = {"provider": "azureDI", "configuration": {"endpoint": "https://di.example.test", "apiKey": "k"}}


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


def _provider() -> tuple[AzureDocumentIntelligenceProvider, _Client, list[int]]:
    client, built = _Client(), []

    def factory(*_: str) -> _Client:
        built.append(1)
        return client

    return AzureDocumentIntelligenceProvider(ENTRY, client_factory=factory), client, built


def _bind(*, gone: bool) -> DeliveryGuard:
    async def probe() -> ProbeResult:
        return ProbeResult(found=False) if gone else ProbeResult(True, True, None)

    guard = DeliveryGuard(org_id="org-1", record_id="rec-1", probe=probe, confirm_first=True)
    bind_guard(guard)
    return guard


async def test_a_deleted_record_is_never_submitted() -> None:
    provider, client, built = _provider()
    guard = _bind(gone=True)
    try:
        with pytest.raises(RecordGone):
            await provider.recognize(b"%PDF", [1, 2], timeout_s=10)
    finally:
        guard.finish()
    assert client.submitted == [] and built == [], "the PDF went to Azure for a deleted record"


async def test_a_live_record_is_submitted_after_the_same_check() -> None:
    provider, client, _ = _provider()
    guard = _bind(gone=False)
    try:
        await provider.recognize(b"%PDF", [1, 2], timeout_s=10)
    finally:
        guard.finish()
    assert client.submitted == ["1-2"]


async def test_with_no_guard_bound_the_call_goes_ahead() -> None:
    provider, client, _ = _provider()
    await provider.recognize(b"%PDF", [3], timeout_s=10)
    assert client.submitted == ["3"]
