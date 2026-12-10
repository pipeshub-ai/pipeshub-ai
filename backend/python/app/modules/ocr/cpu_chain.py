"""The ``cpu_local`` backend: three engines behind one ``OcrProvider``, chosen per document and per page.

1. **OnnxTR** reads Latin-script pages (the default: faster than Tesseract and more accurate on the eval kit).
2. **RapidOCR** (PP-OCRv6 small) reads pages in other scripts. A page goes to it when the document's own text
   layer is mostly in another script, or when OnnxTR's Latin recognizer reads the page with a low mean word
   confidence (it has no characters for that script). No extra model decides this.
3. **Tesseract** reads everything when OnnxTR cannot run (not installed, or its pinned models are missing).

The scripts these engines read are Latin and CJK (Han, Hiragana, Katakana).

**Routing contract: the second engine never removes, replaces or duplicates a confident OnnxTR line that is not
suspect.** OnnxTR's read of a page is kept. Only a replaceable OnnxTR line (under ``OCR_NON_LATIN_CONFIDENCE``, or
suspect: look-alikes of another script) may be replaced, and only by a more confident re-read line whose box overlaps
it (``_same_line``) and whose script, by Unicode block, is one only the second engine reads
(``SECOND_ENGINE_SCRIPTS``). Such a re-read line that overlaps none of OnnxTR's lines is added in reading order. A
re-read line in Latin is used only on a page OnnxTR read poorly, and then only for its low-confidence lines
(``merge_page``); one in a script no engine reads is never added. Nothing is dropped: a page
with text in a script the chain cannot read (letters the re-read could not find, look-alike lines it found nothing
for, a re-read line in another script) or a low mean confidence keeps all its text and is listed with the reason
(``OcrResult.unread``), so the record is partial. A document whose own text layer is in another script is not read.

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
# Scripts the second engine reads and OnnxTR does not: only a re-read line in one of them may replace or add a line.
SECOND_ENGINE_SCRIPTS: Final = frozenset({CJK})
# A line's script is read from this many letters (a CJK word can be one character).
MIN_LINE_LETTERS: Final = 2
# Two line boxes are one line when their intersection over union reaches LINE_IOU, or when the smaller one lies at
# least LINE_CONTAINED inside the other (OnnxTR splits a CJK line it cannot read into pieces).
LINE_IOU: Final = 0.3
LINE_CONTAINED: Final = 0.6


def mean_confidence(page: OcrPage) -> float | None:
    known = [w.confidence for w in page.words if w.confidence is not None]
    return sum(known) / len(known) if len(known) >= MIN_WORDS_FOR_SCRIPT else None


def _letters(page: OcrPage | None) -> int:
    return sum(c.isalpha() for c in page.text) if page is not None else 0


_ORDINALS: Final = frozenset({"st", "nd", "rd", "th"})


def _odd_word(text: str) -> bool:
    """Whether ``text`` reads like OnnxTR's Latin look-alikes of a Cyrillic word ("XKypHan", "CTaHLMM", "06cny"): a
    lower-case letter followed by an upper-case one, together with a lone capital inside a word part that starts no
    part of its own, or digits followed by two or more lower-case letters. Units, names and identifiers (dB, pH, GiB,
    GmbH, IoT, GitHub, iPhone, PostgreSQL, getUserById) never count."""
    if not any(a.islower() and b.isupper() for a, b in itertools.pairwise(text)):
        return False
    for index, char in enumerate(text[:-2]):
        # An ordinal (2ndFloor, 3rdParty, 4thQuarter) is not one.
        if char.isdigit() and text[index + 1:index + 3].isalpha() and text[index + 1:index + 3].islower() \
                and text[index + 1:index + 3] not in _ORDINALS:
            return True
    if any(c.isdigit() for c in text):
        return False  # a formula or code (KMnO4, H2SO4): its capitals are symbols
    for part in "".join(c if c.isalpha() else " " for c in text).split():
        index = 0
        while index < len(part):
            if not part[index].isupper():
                index += 1
                continue
            run = index
            while run < len(part) and part[run].isupper():
                run += 1
            # A lone capital right before another capital that starts a lower-case part: "XKyp", "CTaH", "HOi".
            if run < len(part) and run - index == 2:
                return True
            index = run
    return False


def looks_alike(words: Sequence[OcrWord]) -> bool:
    """Most of the words read like OnnxTR's Latin look-alikes of Cyrillic (``_odd_word``)."""
    texts = [w.text for w in words if sum(c.isalpha() for c in w.text) >= 2]
    return 2 * sum(_odd_word(t) for t in texts) > len(texts)


def _suspect(line: OcrLine) -> bool:
    """A line that may hold OnnxTR's Latin look-alikes of another script: mostly look-alike words, or any one of them
    ("OTYêT O nposepke 06opyRosaHMR"). Only ever routes a re-read or marks a page; it never removes the line."""
    return looks_alike(line.words) or any(_odd_word(w.text) for w in line.words)


def line_script(line: OcrLine) -> str | None:
    return dominant_script(line.text, MIN_LINE_LETTERS)


def _area(box: tuple[float, float, float, float]) -> float:
    return max(0.0, box[2] - box[0]) * max(0.0, box[3] - box[1])


def _same_line(a: OcrLine, b: OcrLine) -> bool:
    """Whether two line boxes are one line on the page, in x and y."""
    inter = _area((max(a.bbox[0], b.bbox[0]), max(a.bbox[1], b.bbox[1]), min(a.bbox[2], b.bbox[2]), min(a.bbox[3], b.bbox[3])))
    if inter <= 0:
        return False
    small, union = min(_area(a.bbox), _area(b.bbox)), _area(a.bbox) + _area(b.bbox) - inter
    return inter / union >= LINE_IOU or (small > 0 and inter / small >= LINE_CONTAINED)


def _confidence(line: OcrLine) -> float:
    return line.confidence if line.confidence is not None else 0.0


def _reading_position(lines: Sequence[OcrLine], line: OcrLine) -> int:
    """Where an added line goes in reading order: after the last line of its own column (lines it shares x with)
    that starts above it, else before the first of them; with none in its column, before the first line below it."""
    column = [i for i, own in enumerate(lines) if min(own.bbox[2], line.bbox[2]) > max(own.bbox[0], line.bbox[0])]
    above = [i for i in column if lines[i].bbox[1] <= line.bbox[1]]
    if above:
        return above[-1] + 1
    if column:
        return column[0]
    return next((i for i, own in enumerate(lines) if own.bbox[1] > line.bbox[1]), len(lines))


def _replaceable(line: OcrLine, threshold: float) -> bool:
    """An OnnxTR line the second engine may replace: under ``threshold`` or suspect. A confident line that is not
    suspect is never touched."""
    return _confidence(line) < threshold or _suspect(line)


def merge_page(first: OcrPage, reread: OcrPage, threshold: float = 0.85) -> tuple[OcrPage, str | None]:
    """OnnxTR's read of a page with the re-read's lines in a script only the second engine reads merged in, and the
    reason the page is only partly read, if it is. OnnxTR's lines are kept in their order; a line is replaced only by
    a more confident re-read line in such a script whose box overlaps it, and only when the line is replaceable (under
    ``threshold``, the chain's ``OCR_NON_LATIN_CONFIDENCE``, or suspect): a confident line that is not suspect is never
    replaced or removed. Such a re-read line that overlaps none of OnnxTR's is added before the first line below it.
    A re-read line in Latin (or of digits and signs only) is used only on a page OnnxTR read poorly (its mean confidence
    under ``threshold``): there it may take the low-confidence lines it overlaps when it is more confident and has at
    least their words, never where it also overlaps a confident line; an unmatched one is added only when it is itself
    at or above ``threshold``. One in a script no engine reads is never added (``unsupported_script``). A look-alike
    line of OnnxTR's that the re-read found nothing for also says ``unsupported_script``."""
    replaced: dict[int, list[OcrLine]] = {}
    gone: set[int] = set()
    added: list[OcrLine] = []
    reason: str | None = None
    low_page = (mean_confidence(first) or 0.0) < threshold
    for line in reread.lines:
        script = line_script(line)
        if script is not None and script not in SUPPORTED_SCRIPTS:
            reason = "unsupported_script"
            continue
        overlapping = [i for i, own in enumerate(first.lines) if _same_line(own, line)]
        if script in SECOND_ENGINE_SCRIPTS:
            weaker = [
                i for i in overlapping
                if _replaceable(first.lines[i], threshold) and _confidence(line) > _confidence(first.lines[i])
            ]
            if not overlapping:
                added.append(line)
        elif script in (LATIN, None) and low_page:
            # On a page OnnxTR read poorly, a more confident Latin re-read line (or one of digits and signs only) may
            # take low-confidence lines only, and none where it also overlaps a confident one (it would repeat it).
            if any(_confidence(first.lines[i]) >= threshold for i in overlapping):
                continue
            weaker = [i for i in overlapping if _confidence(line) > _confidence(first.lines[i])]
            if sum(len(first.lines[i].words) for i in weaker) > len(line.words):
                continue  # a shorter read ("da meeting") never stands in for more words
            if not overlapping and _confidence(line) >= threshold:
                added.append(line)
        else:
            continue
        if weaker:
            replaced.setdefault(weaker[0], []).append(line)
            gone.update(weaker[1:])
    for own in first.lines:
        if _suspect(own) and not any(_same_line(own, line) for line in reread.lines):
            reason = "unsupported_script"
    lines: list[OcrLine] = []
    for index, own in enumerate(first.lines):
        if index in replaced:
            lines.extend(sorted(replaced[index], key=lambda line: line.bbox[0]))
        elif index not in gone:
            lines.append(own)
    for line in sorted(added, key=lambda line: (line.bbox[1], line.bbox[0])):
        lines.insert(_reading_position(lines, line), line)
    if not replaced and not gone and not added:
        return first, reason
    return OcrPage(first.page_number, tuple(lines), first.box_source, first.language), reason


def why_partial(page: OcrPage, first: OcrPage | None, reread: OcrPage | None, threshold: float) -> str | None:
    """Why a page kept with all its text is only partly read, or None: the re-read could not find most of the
    letters OnnxTR saw (another script; one word says nothing of the script), or a low mean confidence."""
    if first is not None and reread is not None and _letters(reread) < MIN_LETTER_SHARE * _letters(first):
        # Another script only when OnnxTR's read shows look-alikes of one; an unreadable Latin scan reads so too.
        return "unsupported_script" if any(_suspect(line) for line in first.lines) else "low_confidence"
    confidence = mean_confidence(page)
    if confidence is not None and confidence < threshold:
        return "low_confidence"
    return None


def why_unread(page: OcrPage, first: OcrPage | None, threshold: float) -> str | None:
    """Why a page read by the second engine alone (a document whose text layer is CJK) must not be indexed, or None.
    ``first`` is OnnxTR's read of the page when RapidOCR read it again."""
    script = dominant_script(page.text)
    if script is not None and script not in SUPPORTED_SCRIPTS:
        return "unsupported_script"
    if first is not None and _letters(page) < MIN_LETTER_SHARE * _letters(first):
        return "unsupported_script"
    confidence = mean_confidence(page)
    if confidence is not None and confidence < threshold:
        return "low_confidence"
    return None


def trusted(result: OcrResult, threshold: float, first: OcrResult | None = None) -> OcrResult:
    """``result`` without the pages ``why_unread`` refuses; they are listed as failed, with their reason. Only for a
    read by the second engine alone: OnnxTR's reads go through ``merged`` and keep every page."""
    unread = dict(result.unread)
    for page in result.pages:
        reason = why_unread(page, first.page(page.page_number) if first is not None else None, threshold)
        if reason is not None:
            unread[page.page_number] = reason
    if len(unread) == len(result.unread):
        return result
    logger.info("ocr.pages_unread", extra={"pages": len(unread), "reasons": ",".join(sorted(set(unread.values())))})
    pages = tuple(p for p in result.pages if p.page_number not in unread)
    failed = tuple(sorted({*result.failed_pages, *unread}))
    return OcrResult(result.identity, pages, failed, tuple(sorted(unread.items())))


def pages_in_other_scripts(result: OcrResult, threshold: float) -> list[int]:
    """The pages of a Latin read likely to hold another script: a mean word confidence under ``threshold``, or a line
    of look-alike words. A re-read never takes a confident Latin line from them (``merge_page``)."""
    out = []
    for page in result.pages:
        confidence = mean_confidence(page)
        if (confidence is not None and confidence < threshold) or any(_suspect(line) for line in page.lines):
            out.append(page.page_number)
    return out


def merged(
    base: OcrResult, replacement: OcrResult, identity: OcrIdentity, threshold: float = 1.0,
    pages_reread: Sequence[int] = (),
) -> OcrResult:
    """OnnxTR's read ``base`` with the re-read ``replacement`` merged into each page (``merge_page``); a page the
    re-read alone read is added. Every page is kept; one only partly read is listed in ``unread`` with its reason.
    ``pages_reread``: pages the re-read was asked for but did not return (it failed on them), judged on OnnxTR's read
    alone."""
    own = {p.page_number: p for p in base.pages}
    again = {p.page_number: p for p in replacement.pages}
    reasons = dict(base.unread)
    pages: list[OcrPage] = []
    for number in sorted({*own, *again}):
        first, reread = own.get(number), again.get(number)
        if first is None:
            pages.append(reread)  # type: ignore[arg-type]
            continue
        if reread is None:
            pages.append(first)
            if number in pages_reread:
                reasons[number] = _without_reread(first, threshold)
            continue
        page, reason = merge_page(first, reread, threshold)
        reason = reason or why_partial(page, first, reread, threshold)
        if reason is not None:
            reasons[number] = reason
        pages.append(page)
    read = {p.page_number for p in pages}
    failed = tuple(sorted(n for n in base.failed_pages if n not in read))
    unread = tuple(sorted((n, r) for n, r in reasons.items() if n in read or n in failed))
    if len(unread) > len(base.unread):
        logger.info("ocr.pages_partial", extra={"pages": len(unread), "reasons": ",".join(sorted({r for _, r in unread}))})
    return OcrResult(identity, tuple(pages), failed, unread)


def _without_reread(first: OcrPage, threshold: float) -> str:
    """Why a page sent to the re-read, which could not read it, is only partly read."""
    return "unsupported_script" if any(_suspect(line) for line in first.lines) else "low_confidence"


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
            return merged(latin, OcrResult(latin.identity, ()), latin.identity, threshold, other)
        logger.info("ocr.script_route", extra={"pages": len(other), "ocr_engine": "rapidocr"})
        return merged(latin, reread, self.identity, threshold, other)
