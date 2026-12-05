"""The ``cpu_local`` backend: three engines behind one ``OcrProvider``, chosen per document and per page.

1. **OnnxTR** reads Latin-script pages (the default: faster than Tesseract and more accurate on the eval kit).
2. **RapidOCR** (PP-OCRv6 small) reads pages in other scripts. A page goes to it when the document's own text
   layer is mostly in another script, or when OnnxTR's Latin recognizer reads the page with a low mean word
   confidence (it has no characters for that script). No extra model decides this.
3. **Tesseract** reads everything when OnnxTR cannot run (not installed, or its pinned models are missing).

Every engine runs in a parse worker and loads its model for the job only.
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Any, Final

from app.modules.ocr.onnxtr_backend import onnxtr_identity, onnxtr_pages
from app.modules.ocr.provider import OcrBackendError
from app.modules.ocr.rapidocr_backend import rapidocr_identity, rapidocr_pages
from app.modules.ocr.result import OcrIdentity, OcrPage, OcrResult
from app.modules.ocr.tesseract import (
    tesseract_identity,
    tesseract_pages,
    tesseract_version,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from app.modules.ocr.limits import OcrLimits

logger = logging.getLogger(__name__)

LATIN: Final = "LATIN"
# A page needs this many words before its confidence says anything about its script.
MIN_WORDS_FOR_SCRIPT: Final = 3


def mean_confidence(page: OcrPage) -> float | None:
    known = [w.confidence for w in page.words if w.confidence is not None]
    return sum(known) / len(known) if len(known) >= MIN_WORDS_FOR_SCRIPT else None


def pages_in_other_scripts(result: OcrResult, threshold: float) -> list[int]:
    """The pages of a Latin read whose mean word confidence is under ``threshold``: likely another script."""
    out = []
    for page in result.pages:
        confidence = mean_confidence(page)
        if confidence is not None and confidence < threshold:
            out.append(page.page_number)
    return out


def merged(base: OcrResult, replacement: OcrResult, identity: OcrIdentity) -> OcrResult:
    """``base`` with the pages ``replacement`` read put in their place."""
    replaced = {p.page_number: p for p in replacement.pages}
    pages = [replaced.pop(p.page_number, p) for p in base.pages]
    pages.extend(replaced.values())
    failed = [n for n in base.failed_pages if n not in {p.page_number for p in pages}]
    return OcrResult(identity, tuple(sorted(pages, key=lambda p: p.page_number)), tuple(sorted(set(failed))))


class CpuOcrProvider:
    """``OcrProvider`` for ``cpu_local``."""

    def __init__(self, limits: OcrLimits, model_dir: str | None = None) -> None:
        self._limits = limits
        self._model_dir = model_dir

    @property
    def identity(self) -> OcrIdentity:
        """Names all three engines: a change to any of them changes the text layer's identity."""
        parts = {
            "latin": onnxtr_identity(self._limits).digest,
            "other": rapidocr_identity().digest,
            "fallback": tesseract_identity(tesseract_version() or "unknown", self._limits).digest,
        }
        return OcrIdentity.of("cpu_local", "cpu-chain", "1", **parts)

    async def _run(self, fn: Any, pdf: bytes, pages: Sequence[int], timeout_s: float, *extra: object) -> OcrResult:  # noqa: ANN401
        from app.modules.parsers import parse_pool
        from app.services.resource_governor.kinds import ParseKind

        return await parse_pool.submit(
            fn, pdf, list(pages), self._limits, timeout_s, *extra, label=f"ocr-{fn.__name__}", size=len(pdf),
            timeout=timeout_s + self._limits.page_timeout_s + 30.0, kind=ParseKind.RENDER,
        )

    async def recognize(
        self, pdf: bytes, page_numbers: Sequence[int], *, timeout_s: float, script: str | None = None
    ) -> OcrResult:
        started = time.monotonic()

        def left() -> float:
            return max(1.0, timeout_s - (time.monotonic() - started))

        if script is not None and script != LATIN:
            try:
                return await self._run(rapidocr_pages, pdf, page_numbers, left())
            except OcrBackendError:
                logger.warning("ocr.engine.unavailable", extra={"ocr_engine": "rapidocr", "ocr_fallback": "tesseract"})
                return await self._run(tesseract_pages, pdf, page_numbers, left())
        try:
            latin = await self._run(onnxtr_pages, pdf, page_numbers, left(), self._model_dir)
        except OcrBackendError:
            logger.warning("ocr.engine.unavailable", extra={"ocr_engine": "onnxtr", "ocr_fallback": "tesseract"})
            return await self._run(tesseract_pages, pdf, page_numbers, left())
        other = pages_in_other_scripts(latin, self._limits.non_latin_confidence)
        if not other:
            return latin
        try:
            reread = await self._run(rapidocr_pages, pdf, other, left())
        except OcrBackendError:
            logger.warning("ocr.engine.unavailable", extra={"ocr_engine": "rapidocr", "pages": len(other)})
            return latin
        logger.info("ocr.script_route", extra={"pages": len(other), "ocr_engine": "rapidocr"})
        return merged(latin, reread, self.identity)
