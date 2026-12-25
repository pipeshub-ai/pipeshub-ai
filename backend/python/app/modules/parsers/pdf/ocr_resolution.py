"""The one place an org's configured OCR provider becomes an OCR handler.

The in-process indexing route, the parsing service's route and the page OCR of a text PDF all call
``resolve_configured_ocr``; none of them chooses a provider on its own, so a provider that one route reads cannot be
skipped by another. A provider that is configured but cannot be used is refused with an error, never skipped.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.config.constants.ai_models import AzureDocIntelligenceModel, OCRProvider
from app.exceptions.indexing_exceptions import OcrRefusedError
from app.modules.parsers.pdf.ocr_handler import OCRHandler

if TYPE_CHECKING:
    import logging

    from app.config.configuration_service import ConfigurationService

class OcrProviderMisconfiguredError(OcrRefusedError):
    """The org's configured OCR provider cannot be used as saved (an Azure entry with no endpoint or key). A fact about the
    settings: final for the record, answered 422 by the parsing service, and never read from the text layer instead. Its
    message says what to set, and is the reason the record stores."""

    def __init__(self, message: str, details: dict | None = None) -> None:
        super().__init__(message, user_reason=message, details=details)


# Providers whose handler returns ``{"pages": [{"page_number", "markdown"}], "unreadable_pages": [...]}``.
PAGE_MARKDOWN_PROVIDERS = frozenset({OCRProvider.VLM_OCR.value, OCRProvider.AZURE_DI.value})


@dataclass(frozen=True)
class ResolvedOcr:
    handler: OCRHandler
    provider: str


def resolve_configured_ocr(
    logger: logging.Logger,
    ai_models: Mapping[str, Any] | None,
    config: ConfigurationService,
    *,
    contain_page_refusals: bool = False,
    handler_factory: Callable[..., OCRHandler] = OCRHandler,
) -> ResolvedOcr | None:
    """The handler for the first ``ocr`` entry of the AI models that this server can run, or None when no OCR
    provider is configured (the caller then looks for a multimodal model, or the text layer).

    ``handler_factory`` builds the handler (``OCRHandler``); a caller passes its own to be able to substitute it.

    Raises ``OcrProviderMisconfiguredError`` for an Azure Document Intelligence entry with no endpoint or key.
    """
    entries = (ai_models or {}).get("ocr") if isinstance(ai_models, Mapping) else None
    for entry in entries or []:
        if not isinstance(entry, Mapping):
            continue
        provider = entry.get("provider")
        if provider == OCRProvider.VLM_OCR.value:
            return ResolvedOcr(
                handler_factory(logger, provider, config=config, contain_page_refusals=contain_page_refusals), provider
            )
        if provider == OCRProvider.AZURE_DI.value:
            configuration = entry.get("configuration")
            configuration = configuration if isinstance(configuration, Mapping) else {}
            endpoint, key = configuration.get("endpoint"), configuration.get("apiKey")
            if not endpoint or not key:
                raise OcrProviderMisconfiguredError(
                    "Azure Document Intelligence is the OCR provider but has no endpoint or API key; set both in the "
                    "AI model settings.",
                    details={"provider": provider},
                )
            return ResolvedOcr(
                handler_factory(
                    logger, provider, endpoint=endpoint, key=key, locality=entry.get("locality"),
                    model_id=AzureDocIntelligenceModel.PREBUILT_DOCUMENT.value,
                ),
                provider,
            )
    return None
