"""A CSV whose table call is throttled inside the Parsing Service comes back to the indexer as a wait, not as plain text."""
from __future__ import annotations

import io
import logging
from unittest.mock import AsyncMock, MagicMock

import openpyxl
import pytest
from fastapi import Request  # noqa: TC002 - FastAPI reads the dependency's annotation at run time
from httpx import ASGITransport, AsyncClient

from app.api.middlewares.auth import authMiddleware
from app.exceptions.indexing_exceptions import DocumentProcessingError
from app.modules.indexing.rate_limit_deferral import provider_rate_limit_wait
from app.modules.parsers.csv import csv_parser
from app.modules.parsers.excel import excel_parser
from app.services.llm_gateway.gateway import ProviderUnavailableError, RateLimited
from app.services.model_identity.propagation import encode_pcp
from app.services.paid_calls.table_sites import RecordMustWait
from app.services.parsing.client import ParsingClient
from app.services.parsing.interface import ParserProvider
from app.services.parsing.providers.smart_pdf_parser import SmartPDFParser
from app.services.parsing.registry import ParserRegistry
from app.services.parsing.text_fallback import is_content_rejection
from tests.support.paid_cache import record_in_flight
from tests.unit.api.routes.test_parsing_routes import (
    _build_app,
    _handler_outcome,
    _never_failed,
    _SecretsConfigService,
)
from tests.unit.services.parsing.test_non_retryable_parse_stop import _plumber_refusing

WAIT_S = 120.0


class _Gateway:
    async def invoke(self, *_a: object, **_kw: object) -> object:
        raise RateLimited("p asks for 120s", provider="p", retry_after=WAIT_S)


def _workbook() -> bytes:
    book, out = openpyxl.Workbook(), io.BytesIO()
    for row in (["Name", "Offset"], ["REG0", 1], ["REG1", 2]):
        book.active.append(row)
    book.save(out)
    return out.getvalue()


@pytest.mark.parametrize("extension", ["csv", "xlsx"])
async def test_the_wait_survives_the_hop(extension: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.utils.streaming.get_llm_gateway", _Gateway)
    monkeypatch.setattr("app.services.llm_gateway.gateway.get_llm_gateway", _Gateway)
    for module in (csv_parser, excel_parser):
        monkeypatch.setattr(module, "tables_without_model", AsyncMock(return_value=False))
        monkeypatch.setattr(module, "mode_is_private", AsyncMock(return_value=False))
        monkeypatch.setattr(module, "indexing_table_model", AsyncMock(return_value=MagicMock()))
    parser, content, mime_type = {
        "csv": (csv_parser.CSVParser(MagicMock()), b"Name,Offset\nREG0,1\nREG1,2\n", "text/csv"),
        "xlsx": (
            excel_parser.ExcelParser(logging.getLogger("t"), MagicMock()),
            _workbook(),
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ),
    }[extension]
    registry = MagicMock(spec=ParserRegistry)
    registry.resolve = MagicMock(return_value=parser)
    app = _build_app(registry)

    with record_in_flight("org-123", "rec-1"):
        claims = {"orgId": "org-123", "scopes": ["document:parse"], "token_type": "scoped", "pcp": encode_pcp()}

    async def authenticated(request: Request) -> Request:
        request.state.user = claims
        return request

    app.dependency_overrides[authMiddleware] = authenticated
    client = ParsingClient(service_url="http://parsing.test", max_retries=2, retry_delay=0.0, config_service=_SecretsConfigService())
    client._make_client = lambda: AsyncClient(transport=ASGITransport(app=app))

    with pytest.raises(Exception) as raised:
        await client.parse(
            file_content=content, record_name=f"rows.{extension}", mime_type=mime_type, extension=extension,
            provider=ParserProvider.DEFAULT,
        )
    outcome, harness = await _handler_outcome(raised.value)

    assert provider_rate_limit_wait(raised.value) == WAIT_S
    assert type(outcome).__name__ == "ProviderRateLimitRequeue"
    assert _never_failed(harness)


def test_a_provider_that_could_not_serve_is_not_a_verdict_on_the_file() -> None:
    """Read as one, the file was indexed as plain text."""
    unavailable = ProviderUnavailableError("down", provider="p", sent=False)
    wrapped = DocumentProcessingError("Error processing the page")
    wrapped.__cause__ = unavailable

    assert not is_content_rejection(unavailable) and not is_content_rejection(wrapped)


async def test_a_pdf_whose_table_is_throttled_is_neither_wrapped_nor_sent_to_ocr() -> None:
    wait = RecordMustWait(RateLimited("p asks for 120s", provider="p", retry_after=WAIT_S))
    ocr = MagicMock(parse=AsyncMock())

    with pytest.raises(RecordMustWait) as raised:
        await SmartPDFParser(_plumber_refusing(wait), ocr)._parse_text(b"%PDF-1.7", "report.pdf", None, 3)

    assert raised.value is wait and provider_rate_limit_wait(wait) == WAIT_S
    ocr.parse.assert_not_called()
