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


def _odd_word(text: str) -> bool:
    """Whether ``text`` reads like OnnxTR's Latin look-alikes of a Cyrillic word: a lower-case letter followed by an
    upper-case one, together with a lone capital that starts no word part ("XKypHan": X, "CTaHLMM": C, "KnanaH": H)
    or a digit right before a lower-case letter ("06cnyKHBaHHR"). Brand names and code identifiers split into parts of
    two letters or more, or end in an acronym (GitHub, iPhone, PostgreSQL, getUserById, XMLHttpRequest), so they
    never count."""
    letters = [c for c in text if c.isalpha()]
    if len(letters) < 2 or not any(a.islower() and b.isupper() for a, b in itertools.pairwise(text)):
        return False
    if any(a.isdigit() and b.isalpha() and b.islower() for a, b in itertools.pairwise(text)):
        return True
    index = 0
    while index < len(text):
        if not text[index].isupper():
            index += 1
            continue
        run = index
        while run < len(text) and text[run].isupper():
            run += 1
        # A run of capitals before a lower-case letter: its last capital starts the next part.
        acronym = run - index - (1 if run < len(text) and text[run].islower() else 0)
        if acronym == 1:
            return True
        index = run
    return False


def looks_alike(words: Sequence[OcrWord]) -> bool:
    """Most of the words read like OnnxTR's Latin look-alikes of Cyrillic (``_odd_word``)."""
    texts = [w.text for w in words if sum(c.isalpha() for c in w.text) >= 2]
    return 2 * sum(_odd_word(t) for t in texts) > len(texts)


def _unsupported_line(line: OcrLine) -> bool:
    script = dominant_script(line.text, MIN_LINE_LETTERS)
    return script is not None and script not in SUPPORTED_SCRIPTS


def _overlap(a: OcrLine, b: OcrLine) -> float:
    return max(0.0, min(a.bbox[3], b.bbox[3]) - max(a.bbox[1], b.bbox[1]))


def _confidence(lines: Sequence[OcrLine]) -> float:
    known = [w.confidence for line in lines for w in line.words if w.confidence is not None]
    return sum(known) / len(known) if known else 0.0


def merge_page(first: OcrPage, reread: OcrPage, threshold: float) -> tuple[OcrPage, str | None]:
    """OnnxTR's read of a page with RapidOCR's re-read merged in line by line, and why text was lost, if it was.

    A line of OnnxTR's that is neither look-alikes nor under ``threshold`` is kept as it is: a Latin line never loses
    words to the second engine. Each other line is matched with the re-read's lines that overlap it (by height):
    - none (or under ``MIN_LINE_LETTERS`` letters): the re-read found nothing there; the line is dropped
      (``unsupported_script`` for look-alikes or a line of several words, ``low_confidence`` for one word);
    - in a script no engine reads: dropped, ``unsupported_script``;
    - CJK: the re-read's lines replace it;
    - otherwise (Latin): the re-read's lines replace it only when more confident and with no fewer words.
    A re-read line that overlaps none of OnnxTR's is added when it is CJK or Latin above ``threshold``. A re-read
    mostly in CJK replaces the page: OnnxTR reads no CJK, so its lines there are noise.
    """
    if dominant_script(reread.text, MIN_LINE_LETTERS) == CJK:
        return reread, None
    matched: dict[int, list[OcrLine]] = {}
    extra: list[OcrLine] = []
    for line in reread.lines:
        overlaps = [_overlap(line, own) for own in first.lines]
        best = max(range(len(overlaps)), key=overlaps.__getitem__, default=None)
        if best is None or overlaps[best] <= 0:
            extra.append(line)
        else:
            matched.setdefault(best, []).append(line)
    lines: list[OcrLine] = []
    lost: str | None = None
    for index, own in enumerate(first.lines):
        alike = looks_alike(own.words)
        if not alike and (own.confidence is None or own.confidence >= threshold):
            lines.append(own)
            continue
        cover = sorted(matched.get(index, []), key=lambda line: line.bbox[0])
        text = " ".join(line.text for line in cover)
        script = dominant_script(text, MIN_LINE_LETTERS)
        if sum(c.isalpha() for c in text) < MIN_LINE_LETTERS:
            cover = []  # a stray mark or two is not a read of the line
        if not cover or (script is not None and script not in SUPPORTED_SCRIPTS):
            # Words OnnxTR saw where the re-read, which reads Latin and CJK, saw none: another script.
            lost = lost or ("unsupported_script" if alike or cover or len(own.words) >= 2 else "low_confidence")
        elif script == CJK or (
            _confidence(cover) > _confidence([own]) and sum(len(c.words) for c in cover) >= len(own.words)
        ):
            lines.extend(cover)
        else:
            lines.append(own)
    for line in extra:
        script = dominant_script(line.text, MIN_LINE_LETTERS)
        if script == CJK or (script == LATIN and _confidence([line]) >= threshold):
            lines.append(line)
    lines.sort(key=lambda line: (line.bbox[1], line.bbox[0]))
    return OcrPage(first.page_number, tuple(lines), first.box_source, first.language), lost


def why_unread(page: OcrPage, first: OcrPage | None, threshold: float) -> str | None:
    """Why the chain's best read of ``page`` must not be indexed, or None. ``first`` is OnnxTR's read of the page
    when RapidOCR read it again."""
    script = dominant_script(page.text)
    if script is not None and script not in SUPPORTED_SCRIPTS:
        return "unsupported_script"
    if first is not None and not page.words and len(first.words) < 2:
        # Nothing read on a one-word page: its script is unknown (a one-word Japanese page reads so).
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
    in another script (the page kept, listed with the reason: partial). ``first``: OnnxTR's read, when ``result`` is
    the merge of a re-read into it. ``latin_read``: ``result`` is OnnxTR's own. A page already listed in
    ``result.unread`` but kept (read in part by the merge) stays listed."""
    unread = dict(result.unread)
    pages: list[OcrPage] = []
    for page in result.pages:
        reason = why_unread(page, first.page(page.page_number) if first is not None else None, threshold)
        kept = _lines_kept(page, latin_read=latin_read) if reason is None else ()
        if reason is None and not kept:
            reason = "unsupported_script"
        if reason is not None:
            unread[page.page_number] = reason
            continue
        if len(kept) < len(page.lines):
            unread[page.page_number] = "unsupported_script"
        pages.append(OcrPage(page.page_number, kept, page.box_source, page.language) if kept != page.lines else page)
    if unread != dict(result.unread):
        logger.info("ocr.pages_unread", extra={"pages": len(unread), "reasons": ",".join(sorted(set(unread.values())))})
    kept_numbers = {p.page_number for p in pages}
    failed = tuple(sorted({*result.failed_pages, *(n for n in unread if n not in kept_numbers)}))
    return OcrResult(result.identity, tuple(pages), failed, tuple(sorted(unread.items())))


def pages_in_other_scripts(result: OcrResult, threshold: float) -> list[int]:
    """The pages of a Latin read likely in another script, in whole or in part: a mean word confidence under
    ``threshold``, or a line of look-alike words. A re-read of them is merged line by line (``merge_page``)."""
    out = []
    for page in result.pages:
        confidence = mean_confidence(page)
        if (confidence is not None and confidence < threshold) or any(looks_alike(line.words) for line in page.lines):
            out.append(page.page_number)
    return out
def merged(base: OcrResult, replacement: OcrResult, identity: OcrIdentity, threshold: float | None = None) -> OcrResult:
    """``base`` with the pages ``replacement`` read merged in: line by line (``merge_page``) when ``threshold`` is
    given and ``base`` read the page, else the re-read page in its place. A page that lost text is listed in
    ``unread`` with the reason, and kept."""
    own = {p.page_number: p for p in base.pages}
    replaced = {p.page_number: p for p in replacement.pages}
    reasons = dict(base.unread)
    pages: list[OcrPage] = []
    for number in sorted({*own, *replaced}):
        if number in replaced and number in own and threshold is not None:
            page, lost = merge_page(own[number], replaced[number], threshold)
            if lost is not None:
                reasons[number] = lost
        else:
            page = replaced.get(number) or own[number]
        pages.append(page)
    read = {p.page_number for p in pages}
    failed = tuple(sorted({n for n in base.failed_pages if n not in read}))
    unread = tuple(sorted((n, r) for n, r in reasons.items() if n in failed or n in read))
    return OcrResult(identity, tuple(pages), failed, unread)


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
        return trusted(merged(latin, reread, self.identity, threshold), threshold, latin)
