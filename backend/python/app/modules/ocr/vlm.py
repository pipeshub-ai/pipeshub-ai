"""The ``gpu_local`` backend: a vision model on an endpoint on this network (an OpenAI-compatible server).

It reuses the VLM OCR strategy (rendering, the paid-call cache, retries) pinned to one model entry that the
selection already found local. The entry is checked again right before the client is built, so no page reaches
a model that is not local even if the entry changed in between. A vision model returns text without positions,
so its pages carry estimated line boxes (``result.estimated_page``).
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, Final

from app.ai_mode.provider_targets import entry_is_local
from app.modules.ocr.provider import OcrBackendError, OcrModelNotLocalError
from app.modules.ocr.result import OcrIdentity, OcrResult, estimated_page
from app.modules.parsers.pdf.vlm_ocr_strategy import VLMOCRStrategy

if TYPE_CHECKING:
    import logging

    from langchain_core.language_models.chat_models import BaseChatModel

    from app.config.configuration_service import ConfigurationService

# The model type whose client builder serves the llm entries a vision model is chosen from.
VLM_MODEL_TYPE: Final = "llm"

_IMAGE_PLACEHOLDER = re.compile(r"\{\{IMAGE:[^}]*\}\}")
_TABLE_RULE = re.compile(r"^\s*\|?\s*:?-{3,}")
_MARKUP = re.compile(r"(^#{1,6}\s+)|(\*\*|__|`)|(^\s*[-*+]\s+)|(^\s*\d+\.\s+)|(^\s*>\s?)")


def markdown_to_lines(markdown: str) -> list[str]:
    """The text lines of a model's markdown: markup, image descriptions and table rules dropped, cells kept."""
    out: list[str] = []
    for raw in _IMAGE_PLACEHOLDER.sub(" ", markdown or "").splitlines():
        if _TABLE_RULE.match(raw):
            continue
        line = _MARKUP.sub("", raw.replace("|", " ")).strip()
        line = re.sub(r"\s+", " ", line)
        if line:
            out.append(line)
    return out


class _PinnedVlmStrategy(VLMOCRStrategy):
    """VLM OCR on exactly one model entry, refused unless that entry is local."""

    def __init__(self, logger: logging.Logger, config: ConfigurationService, entry: Mapping[str, Any]) -> None:
        # A page the model refuses is given up alone and listed, so the pages it read are kept.
        super().__init__(logger, config, contain_page_refusals=True)
        self._entry = dict(entry)

    async def _get_multimodal_llm(self) -> BaseChatModel:
        return await self._create_llm_from_config(self._entry)

    async def _create_llm_from_config(self, config: dict[str, Any]) -> BaseChatModel:
        if not entry_is_local(VLM_MODEL_TYPE, config):
            raise OcrModelNotLocalError()
        return await super()._create_llm_from_config(config)


class LocalVlmProvider:
    def __init__(self, entry: Mapping[str, Any], config: ConfigurationService, logger: logging.Logger) -> None:
        if not entry_is_local(VLM_MODEL_TYPE, entry):
            raise OcrModelNotLocalError()
        self._entry = entry
        self._config = config
        self._logger = logger

    @property
    def identity(self) -> OcrIdentity:
        configuration = self._entry.get("configuration")
        model = str(configuration.get("model") or "") if isinstance(configuration, Mapping) else ""
        return OcrIdentity.of(
            "gpu_local", "vlm", model or "unknown", provider=str(self._entry.get("provider") or ""),
            prompt=hashlib.sha256(VLMOCRStrategy.DEFAULT_PROMPT.encode("utf-8")).hexdigest()[:16],
            dpi=VLMOCRStrategy.RENDER_DPI,
        )

    async def recognize(
        self, pdf: bytes, page_numbers: Sequence[int], *, timeout_s: float, script: str | None = None
    ) -> OcrResult:
        import asyncio

        from app.modules.parsers import parse_pool
        from app.modules.parsers.pdf.pdf_inspection import extract_pages
        from app.services.resource_governor.kinds import ParseKind

        numbers = list(page_numbers)
        subset = await parse_pool.submit(
            extract_pages, pdf, numbers, label="ocr-vlm-extract", size=len(pdf), kind=ParseKind.INSPECT
        )
        strategy = _PinnedVlmStrategy(self._logger, self._config, self._entry)
        try:
            await asyncio.wait_for(strategy.load_document(subset), timeout=timeout_s)
        except OcrModelNotLocalError:
            raise
        except asyncio.TimeoutError as exc:
            raise OcrBackendError("The vision model did not read the pages in time") from exc
        analysis = strategy.document_analysis_result or {}

        def originals(key: str) -> set[int]:
            listed = analysis.get(key) or []
            return {numbers[i - 1] for i in listed if isinstance(i, int) and 1 <= i <= len(numbers)}

        # A page the strategy says it could not read whole (an error or a cut-off answer), or that the model refused,
        # keeps any text it gave but is listed as not read, so the record says partial.
        unread = dict.fromkeys(originals("unreadable_pages"), "not_read")
        unread.update(dict.fromkeys(originals("refused_pages"), "failed"))
        pages = []
        read: set[int] = set()
        for page in analysis.get("pages", []):
            index = page.get("page_number")
            if not isinstance(index, int) or not 1 <= index <= len(numbers):
                continue
            original = numbers[index - 1]
            pages.append(estimated_page(original, markdown_to_lines(page.get("markdown", ""))))
            read.add(original)
        failed = tuple(sorted({*(n for n in numbers if n not in read), *unread}))
        return OcrResult(self.identity, tuple(pages), failed, tuple(sorted(unread.items())))
