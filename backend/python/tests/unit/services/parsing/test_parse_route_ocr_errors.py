"""What the parse route answers when the org's OCR provider cannot be used or cannot read: the client must not resend it
as a server fault (500), and it must never turn into a read of the text layer."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.exceptions.indexing_exceptions import DocumentProcessingError
from app.modules.ocr.provider import OcrBackendError
from app.modules.parsers.pdf import azure_di_ocr_strategy
from app.modules.parsers.pdf.ocr_resolution import (
    OcrProviderMisconfiguredError,
    resolve_configured_ocr,
)
from app.services.parsing.client import ParsingClientError
from app.services.parsing.interface import ParseErrorCode
from app.utils.user_errors import FILE_TOO_LARGE, to_user_reason
from tests.support import azure_di_fake
from tests.unit.services.parsing.test_parse_route_file_path import _client_and_parser


def _post(client: object):  # noqa: ANN202
    with patch("app.api.routes.parsing.acquire_gate_with_backpressure", AsyncMock(return_value=True)):
        return client.post(  # type: ignore[attr-defined]
            "/api/v1/parse",
            files={"file": ("a.pdf", b"%PDF-1.4", "application/pdf")},
            data={"record_name": "a.pdf", "extension": "pdf", "provider": "default"},
        )


def test_an_azure_entry_without_a_key_is_a_422_that_says_what_to_set() -> None:
    client, parser = _client_and_parser()
    parser.parse.side_effect = OcrProviderMisconfiguredError("set the endpoint and API key", details={"provider": "azureDI"})
    response = _post(client)
    assert response.status_code == 422
    assert "endpoint and API key" in response.json()["error"]["message"]


@pytest.mark.parametrize("error", [OcrBackendError("down"), OcrBackendError("timed out")])
def test_an_azure_outage_is_a_424_the_indexer_retries_not_a_500(error: Exception) -> None:
    client, parser = _client_and_parser()
    parser.parse.side_effect = error
    response = _post(client)
    assert response.status_code == 424
    assert response.json()["error"]["code"] == "PARSE_BACKPRESSURE"
    assert "down" not in response.text and "timed out" not in response.text


def _misconfigured() -> OcrProviderMisconfiguredError:
    """The refusal the resolver raises for an Azure entry saved without its key."""
    entry = {"provider": "azureDI", "configuration": {"endpoint": "https://di.example.test"}}
    with pytest.raises(OcrProviderMisconfiguredError) as caught:
        resolve_configured_ocr(logging.getLogger("test"), {"ocr": [entry]}, MagicMock())
    return caught.value


async def _over_the_page_cap(monkeypatch: pytest.MonkeyPatch) -> DocumentProcessingError:
    """The refusal the Azure strategy raises for a scan with more pages than it reads."""
    monkeypatch.setenv(azure_di_ocr_strategy.MAX_PAGES_ENV, "2")
    sent: list[object] = []
    strategy = azure_di_ocr_strategy.AzureDIOCRStrategy(
        logging.getLogger("test"),
        {"configuration": {"endpoint": "https://di.example.test", "apiKey": "k"}},
        client_factory=lambda *a: sent.append(a),
    )
    with pytest.raises(DocumentProcessingError) as caught:
        await strategy.load_document(azure_di_fake.scanned_pdf(3))
    assert sent == [], "a scan over the cap reached Azure"
    return caught.value


def _reason_through_the_parsing_service(error: Exception) -> tuple[int, str]:
    """The status the parse route answers for ``error``, and the reason the indexer stores from that answer."""
    client, parser = _client_and_parser()
    parser.parse.side_effect = error
    response = _post(client)
    body = response.json()["error"]
    answered = ParsingClientError(ParseErrorCode(body["code"]), body["message"], body.get("details"))
    return response.status_code, to_user_reason(answered)


def test_a_missing_azure_key_stores_the_settings_sentence_on_both_routes() -> None:
    error = _misconfigured()
    assert to_user_reason(error) == error.message
    assert to_user_reason(DocumentProcessingError("OCR failed")) != error.message
    # The in-process route wraps what the handler raised; the cause still decides.
    try:
        raise DocumentProcessingError("OCR failed") from error
    except DocumentProcessingError as wrapped:
        assert to_user_reason(wrapped) == error.message
    assert _reason_through_the_parsing_service(error) == (422, error.message)


async def test_a_scan_over_the_page_cap_is_a_422_that_stores_file_too_large(monkeypatch: pytest.MonkeyPatch) -> None:
    error = await _over_the_page_cap(monkeypatch)
    assert to_user_reason(error) == FILE_TOO_LARGE
    assert _reason_through_the_parsing_service(error) == (422, FILE_TOO_LARGE)
