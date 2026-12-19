"""What the parse route answers when the org's OCR provider cannot be used or cannot read: the client must not resend it
as a server fault (500), and it must never turn into a read of the text layer."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from app.modules.ocr.provider import OcrBackendError
from app.modules.parsers.pdf.ocr_resolution import OcrProviderMisconfiguredError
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
