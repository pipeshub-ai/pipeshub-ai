"""The ``cpu_local`` backend: three engines behind one ``OcrProvider``, chosen per document and per page.

1. **OnnxTR** reads Latin-script pages (the default: faster than Tesseract and more accurate on the eval kit).
2. **RapidOCR** (PP-OCRv6 small) reads pages in other scripts. A page goes to it when the document's own text
   layer is mostly in another script, or when OnnxTR's Latin recognizer reads the page with a low mean word
   confidence (it has no characters for that script). No extra model decides this.
3. **Tesseract** reads everything when OnnxTR cannot run (not installed, or its pinned models are missing).

The scripts these engines read are Latin and CJK (Han, Hiragana, Katakana). A page whose best read is in another
script, whose letters the second engine mostly could not find, or whose mean word confidence stays under
``OCR_NON_LATIN_CONFIDENCE``, is left unread with its reason (``OcrResult.unread``): the record shows the page as not
read instead of indexing garbage as its text. A document whose own text layer is in another script is not read.

Lines are checked too. OnnxTR reads Cyrillic as confident Latin look-alikes ("XKypHan"), so a page with such a line
goes to RapidOCR as well. A line of the best read in another script, or a line of OnnxTR's that looked foreign and
that the re-read has nothing for, is not indexed: the page keeps its other lines and is listed with the reason, so
the record is partial instead of done.

Every engine runs in a parse worker and loads its model for the job only.
"""

from __future__ import annotations

import itertools
import logging
import time
from typing import TYPE_CHECKING, Any, Final

from app.modules.ocr.detector import dominant_script
from app.modules.ocr.onnxtr_backend import onnxtr_identity, onnxtr_pages
from app.modules.ocr.provider import OcrBackendError
from app.modules.ocr.rapidocr_backend import rapidocr_identity, rapidocr_pages
from app.modules.ocr.result import OcrIdentity, OcrLine, OcrPage, OcrResult, OcrWord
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
CJK: Final = "CJK"
# The scripts OnnxTR (Latin) and RapidOCR PP-OCRv6 small (CJK, and Latin) read. Others are left unread.
SUPPORTED_SCRIPTS: Final = frozenset({LATIN, CJK})
# A page needs this many words before its confidence says anything about its script. One: a short page in another
# script reads as one or two low-confidence Latin words, and must still be routed by them.
MIN_WORDS_FOR_SCRIPT: Final = 1
# A re-read that finds under this share of the letters OnnxTR saw on the page: neither engine knows its script
# (measured: a Cyrillic scan, 98 letters from OnnxTR, none from RapidOCR; a Japanese scan, 38 and 42).
MIN_LETTER_SHARE: Final = 0.25
# A line needs this many letters before its script is read from them.
MIN_LINE_LETTERS: Final = 3


def mean_confidence(page: OcrPage) -> float | None:
    known = [w.confidence for w in page.words if w.confidence is not None]
    return sum(known) / len(known) if len(known) >= MIN_WORDS_FOR_SCRIPT else None


def _letters(page: OcrPage | None) -> int:
    return sum(c.isalpha() for c in page.text) if page is not None else 0


def looks_alike(words: Sequence[OcrWord]) -> bool:
    """Most of the words carry an upper-case letter right after a lower-case one ("XKypHan", "CTaHLMM"): how OnnxTR's
    Latin recognizer reads Cyrillic, with high confidence. Latin text has that only in a few names (iPhone)."""
    texts = [w.text for w in words if sum(c.isalpha() for c in w.text) >= 2]
    odd = sum(any(a.islower() and b.isupper() for a, b in itertools.pairwise(t)) for t in texts)
    return 2 * odd > len(texts)


def _unsupported_line(line: OcrLine) -> bool:
    script = dominant_script(line.text, MIN_LINE_LETTERS)
    return script is not None and script not in SUPPORTED_SCRIPTS


def _foreign_latin_line(line: OcrLine, threshold: float) -> bool:
    """A line of OnnxTR's read that is likely in another script: look-alike words, or a low mean confidence."""
    return looks_alike(line.words) or (line.confidence is not None and line.confidence < threshold)


def _covered(line: OcrLine, lines: Sequence[OcrLine]) -> bool:
    """Whether a line of ``lines`` overlaps ``line`` vertically: the re-read found text where it is."""
    top, bottom = line.bbox[1], line.bbox[3]
    return any(min(bottom, other.bbox[3]) > max(top, other.bbox[1]) for other in lines)


def why_unread(page: OcrPage, first: OcrPage | None, threshold: float) -> str | None:
    """Why the chain's best read of ``page`` must not be indexed, or None. ``first`` is OnnxTR's read of the page
    when RapidOCR read it again."""
    script = dominant_script(page.text)
    if script is not None and script not in SUPPORTED_SCRIPTS:
        return "unsupported_script"
    if first is not None and not page.words:
        # The re-read found no text at all: its script is unknown (a one-word page in any script reads so).
        return "low_confidence"
    if first is not None and _letters(page) < MIN_LETTER_SHARE * _letters(first):
        return "unsupported_script"
    confidence = mean_confidence(page)
    if confidence is not None and confidence < threshold:
        return "low_confidence"
    return None


def _lines_kept(page: OcrPage, *, latin_read: bool) -> tuple[OcrLine, ...]:
    """The lines of ``page`` to index: none in a script no engine reads and, read by OnnxTR alone, none of its
    look-alikes."""
    return tuple(
        line for line in page.lines
        if not _unsupported_line(line) and not (latin_read and looks_alike(line.words))
    )


def trusted(
    result: OcrResult, threshold: float, first: OcrResult | None = None, *, latin_read: bool = False
) -> OcrResult:
    """``result`` without the pages ``why_unread`` refuses (listed as failed, with their reason) and without the lines
    in another script (the page kept, listed with the reason: partial). ``latin_read``: ``result`` is OnnxTR's own."""
    unread = dict(result.unread)
    pages: list[OcrPage] = []
    for page in result.pages:
        before = first.page(page.page_number) if first is not None else None
        reason = why_unread(page, before, threshold)
        kept = _lines_kept(page, latin_read=latin_read) if reason is None else ()
        if reason is None and not kept:
            reason = "unsupported_script"
        if reason is not None:
            unread[page.page_number] = reason
            continue
        lost = before is not None and any(
            _foreign_latin_line(line, threshold) and not _covered(line, kept) for line in before.lines
        )
        if len(kept) < len(page.lines) or lost:
            unread[page.page_number] = "unsupported_script"
        pages.append(OcrPage(page.page_number, kept, page.box_source, page.language) if kept != page.lines else page)
    if len(unread) == len(result.unread):
        return result
    logger.info("ocr.pages_unread", extra={"pages": len(unread), "reasons": ",".join(sorted(set(unread.values())))})
    kept_numbers = {p.page_number for p in pages}
    failed = tuple(sorted({*result.failed_pages, *(n for n in unread if n not in kept_numbers)}))
    return OcrResult(result.identity, tuple(pages), failed, tuple(sorted(unread.items())))


def pages_in_other_scripts(result: OcrResult, threshold: float) -> list[int]:
    """The pages of a Latin read likely in another script, in whole or in part: a mean word confidence under
    ``threshold``, or a line of look-alike words."""
    out = []
    for page in result.pages:
        confidence = mean_confidence(page)
        if (confidence is not None and confidence < threshold) or any(looks_alike(line.words) for line in page.lines):
            out.append(page.page_number)
    return out


def merged(base: OcrResult, replacement: OcrResult, identity: OcrIdentity) -> OcrResult:
    """``base`` with the pages ``replacement`` read put in their place."""
    replaced = {p.page_number: p for p in replacement.pages}
    pages = [replaced.pop(p.page_number, p) for p in base.pages]
    pages.extend(replaced.values())
    failed = [n for n in base.failed_pages if n not in {p.page_number for p in pages}]
    reasons = tuple((n, reason) for n, reason in base.unread if n in failed)
    return OcrResult(identity, tuple(sorted(pages, key=lambda p: p.page_number)), tuple(sorted(set(failed))), reasons)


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
        return OcrIdentity.of("cpu_local", "cpu-chain", "2", **parts)

    async def _run(self, fn: Any, pdf: bytes, pages: Sequence[int], timeout_s: float, *extra: object) -> OcrResult:  # noqa: ANN401
        from app.modules.parsers import parse_pool
        from app.services.resource_governor.kinds import ParseKind

        return await parse_pool.submit(
            fn, pdf, list(pages), self._limits, timeout_s, *extra, label=f"ocr-{fn.__name__}", size=len(pdf),
            timeout=timeout_s + self._limits.page_timeout_s + 30.0, kind=ParseKind.OCR,
        )

    async def recognize(
        self, pdf: bytes, page_numbers: Sequence[int], *, timeout_s: float, script: str | None = None
    ) -> OcrResult:
        started = time.monotonic()

        def left() -> float:
            return max(1.0, timeout_s - (time.monotonic() - started))

        threshold = self._limits.non_latin_confidence
        if script is not None and script not in SUPPORTED_SCRIPTS:
            logger.info("ocr.pages_unread", extra={"pages": len(page_numbers), "reasons": "unsupported_script"})
            numbers = tuple(sorted(set(page_numbers)))
            return OcrResult(self.identity, (), numbers, tuple((n, "unsupported_script") for n in numbers))
        if script == CJK:
            try:
                return trusted(await self._run(rapidocr_pages, pdf, page_numbers, left()), threshold)
            except OcrBackendError:
                logger.warning("ocr.engine.unavailable", extra={"ocr_engine": "rapidocr", "ocr_fallback": "tesseract"})
                return await self._run(tesseract_pages, pdf, page_numbers, left())
        try:
            latin = await self._run(onnxtr_pages, pdf, page_numbers, left(), self._model_dir)
        except OcrBackendError:
            logger.warning("ocr.engine.unavailable", extra={"ocr_engine": "onnxtr", "ocr_fallback": "tesseract"})
            return await self._run(tesseract_pages, pdf, page_numbers, left())
        other = pages_in_other_scripts(latin, threshold)
        if not other:
            return latin
        try:
            reread = await self._run(rapidocr_pages, pdf, other, left())
        except OcrBackendError:
            logger.warning("ocr.engine.unavailable", extra={"ocr_engine": "rapidocr", "pages": len(other)})
            return trusted(latin, threshold, latin_read=True)
        logger.info("ocr.script_route", extra={"pages": len(other), "ocr_engine": "rapidocr"})
        return trusted(merged(latin, reread, self.identity), threshold, latin)
