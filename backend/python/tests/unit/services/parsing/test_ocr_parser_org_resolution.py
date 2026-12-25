"""The parsing service's OCR route resolves the provider from each request's org settings."""

from __future__ import annotations

import asyncio
import contextvars
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.exceptions.indexing_exceptions import (
    AISettingsUnavailableError,
    DocumentProcessingError,
)
from app.services.parsing.providers.ocr_parser import (
    OCRParser,
    OcrRefusedInPrivateModeError,
)
from tests.support import azure_di_fake as fake

_ORG: contextvars.ContextVar[str] = contextvars.ContextVar("test_org", default="")


def _azure(endpoint: str | None = "https://di.example.test", key: str | None = "k") -> dict:
    conf = {k: v for k, v in (("endpoint", endpoint), ("apiKey", key)) if v is not None}
    return {"provider": "azureDI", "configuration": conf}


class _PerOrgConfig:
    """AI settings that depend on the bound org; records the cache flag of each read."""

    def __init__(self, by_org: dict[str, dict]) -> None:
        self.by_org = by_org
        self.reads: list[tuple[str, object]] = []

    async def get_config(self, _key: str, *_a: object, use_cache: object = None, **_k: object) -> dict:
        self.reads.append((_ORG.get(), use_cache))
        await asyncio.sleep(0)  # interleave concurrent requests
        return self.by_org.get(_ORG.get(), {})


class _Md:
    async def parse_to_blocks(self, markdown: str, page_number: int | None = None) -> None:
        return None


def _default() -> AsyncMock:
    default = AsyncMock()
    default.provider = "vlmOCR"
    default.process_document.return_value = {"pages": [{"page_number": 1, "markdown": "default"}]}
    return default


@pytest.mark.asyncio
async def test_concurrent_orgs_each_get_their_own_ocr_provider_from_fresh_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    azure = fake.install(monkeypatch)
    config = _PerOrgConfig({
        "org-a": {"ocr": [_azure("https://a.example.test", "ka")]},
        "org-b": {"ocr": [_azure("https://b.example.test", "kb")]},
        "org-c": {"ocr": [], "llm": []},
    })
    default = _default()
    parser = OCRParser(default, _Md(), None, config)

    async def one(org: str) -> tuple[str, object]:
        _ORG.set(org)
        return org, await parser.parse(fake.scanned_pdf(1), f"{org}.pdf")

    results = await asyncio.gather(*[one(o) for o in ["org-a", "org-b", "org-c"] * 5])
    by_endpoint = [c["endpoint"] for c in azure.calls]
    assert by_endpoint.count("https://a.example.test") == by_endpoint.count("https://b.example.test") == 5
    for org, result in results:
        assert result.metadata["ocr_provider"] == ("vlmOCR" if org == "org-c" else "azureDI")  # type: ignore[attr-defined]
    assert default.process_document.await_count == 5
    assert all(flag is False for _, flag in config.reads), config.reads


@pytest.mark.asyncio
async def test_a_settings_change_is_seen_by_the_next_request(monkeypatch: pytest.MonkeyPatch) -> None:
    fake.install(monkeypatch)
    config = _PerOrgConfig({"": {"ocr": [], "llm": []}})
    parser = OCRParser(_default(), _Md(), None, config)
    first = await parser.parse(fake.scanned_pdf(1), "a.pdf")
    config.by_org[""] = {"ocr": [_azure()]}
    second = await parser.parse(fake.scanned_pdf(1), "a.pdf")
    assert (first.metadata["ocr_provider"], second.metadata["ocr_provider"]) == ("vlmOCR", "azureDI")


@pytest.mark.asyncio
async def test_a_missing_key_is_refused_and_the_default_route_is_not_used() -> None:
    default = _default()
    parser = OCRParser(default, _Md(), None, _PerOrgConfig({"": {"ocr": [_azure(endpoint=None)]}}))
    with pytest.raises(DocumentProcessingError, match="endpoint or API key"):
        await parser.parse(fake.scanned_pdf(1), "a.pdf")
    default.process_document.assert_not_called()


@pytest.mark.asyncio
async def test_a_settings_outage_is_retryable_and_the_default_route_is_not_used() -> None:
    class _Down:
        async def get_config(self, *_a: object, **_k: object) -> dict:
            raise ConnectionError("store down")

    default = _default()
    with pytest.raises(AISettingsUnavailableError):
        await OCRParser(default, _Md(), None, _Down()).parse(fake.scanned_pdf(1), "a.pdf")  # type: ignore[arg-type]
    default.process_document.assert_not_called()


@pytest.mark.asyncio
async def test_a_private_mode_org_is_refused_before_its_settings_are_read() -> None:
    config = _PerOrgConfig({"": {"ocr": [_azure()]}})
    resolver = AsyncMock()
    resolver.resolve_for_indexing.return_value = SimpleNamespace(private=True)
    parser = OCRParser(AsyncMock(), _Md(), resolver, config)
    with patch("app.services.parsing.providers.ocr_parser.org_context.bound_org_id", return_value="org-a"), \
            pytest.raises(OcrRefusedInPrivateModeError):
        await parser.parse(fake.scanned_pdf(1), "a.pdf")
    assert config.reads == []
