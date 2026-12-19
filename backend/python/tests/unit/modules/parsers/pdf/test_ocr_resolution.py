"""``resolve_configured_ocr``: which configured OCR provider an org gets, and what is refused."""

from __future__ import annotations

import logging
from unittest.mock import MagicMock

import pytest

from app.exceptions.indexing_exceptions import DocumentProcessingError
from app.modules.parsers.pdf.ocr_resolution import resolve_configured_ocr

log = logging.getLogger("test.resolution")
SECRET = "S3CR3T-KEY-resolution-7f3a91"
ENDPOINT = "https://di.example.test"


def _azure(endpoint: str | None = ENDPOINT, key: str | None = SECRET) -> dict:
    conf: dict = {}
    if endpoint is not None:
        conf["endpoint"] = endpoint
    if key is not None:
        conf["apiKey"] = key
    return {"provider": "azureDI", "configuration": conf}


def test_an_unknown_provider_entry_is_skipped_and_the_next_supported_one_is_used() -> None:
    resolved = resolve_configured_ocr(log, {"ocr": [{"provider": "notYet"}, _azure()]}, MagicMock())
    assert resolved is not None and resolved.provider == "azureDI"


def test_the_first_supported_entry_wins() -> None:
    first_vlm = resolve_configured_ocr(log, {"ocr": [{"provider": "vlmOCR"}, _azure()]}, MagicMock())
    first_azure = resolve_configured_ocr(log, {"ocr": [_azure(), {"provider": "vlmOCR"}]}, MagicMock())
    assert first_vlm is not None and first_vlm.provider == "vlmOCR"
    assert first_azure is not None and first_azure.provider == "azureDI"


@pytest.mark.parametrize(
    "entry",
    [
        _azure(endpoint=None),
        _azure(key=None),
        _azure(endpoint="", key=SECRET),
        _azure(endpoint=ENDPOINT, key=""),
        {"provider": "azureDI"},
        {"provider": "azureDI", "configuration": None},
        {"provider": "azureDI", "configuration": "junk"},
    ],
)
def test_azure_without_an_endpoint_or_key_is_refused_and_never_leaks_the_key(entry: dict) -> None:
    with pytest.raises(DocumentProcessingError, match="endpoint or API key") as raised:
        resolve_configured_ocr(log, {"ocr": [entry]}, MagicMock())
    assert SECRET not in str(raised.value) and SECRET not in repr(raised.value.__dict__)


def test_a_refused_azure_entry_does_not_fall_through_to_a_later_vlm_entry() -> None:
    with pytest.raises(DocumentProcessingError):
        resolve_configured_ocr(log, {"ocr": [_azure(key=None), {"provider": "vlmOCR"}]}, MagicMock())


@pytest.mark.parametrize("models", [None, {}, {"ocr": None}, {"ocr": []}, {"ocr": ["junk", 3]}, "x", []])
def test_no_provider_resolves_to_none(models: object) -> None:
    assert resolve_configured_ocr(log, models, MagicMock()) is None  # type: ignore[arg-type]


def test_the_resolved_provider_does_not_show_the_key() -> None:
    resolved = resolve_configured_ocr(log, {"ocr": [_azure()]}, MagicMock())
    assert resolved is not None and SECRET not in repr(resolved)
