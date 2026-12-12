"""The ``cpu_local`` backend: three engines behind one ``OcrProvider``, chosen per document and per page.

1. **OnnxTR** reads Latin-script pages (the default: faster than Tesseract and more accurate on the eval kit).
2. **RapidOCR** (PP-OCRv6 small) reads pages in other scripts. A page goes to it when the document's own text
   layer is mostly in another script, or when OnnxTR's Latin recognizer reads the page with a low mean word
   confidence (it has no characters for that script). No extra model decides this.
3. **Tesseract** reads everything when OnnxTR cannot run (not installed, or its pinned models are missing).

**Hindi** (Devanagari) is read again by Tesseract with its pinned Hindi model and English (``hin+eng``) on a page with
a line OnnxTR is unsure of (a line confidence under ``OCR_NON_LATIN_CONFIDENCE``) whose largest unsure lines
Tesseract itself reads as Devanagari (a cheap check on a few line crops, ``devanagari_found``), within its pages'
share of the time left, and merged by the same rule as a CJK re-read; its Devanagari lines must also pass two
confidence floors (``devanagari_lines``), and a page read with little confidence is partial (``poorly_read``). A
document whose text layer is in Devanagari goes to it directly.

The scripts these engines read are Latin, Devanagari and CJK (Han, Hiragana, Katakana).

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
import unicodedata
from typing import TYPE_CHECKING, Any, Final

from app.modules.ocr.detector import dominant_script
from app.modules.ocr.onnxtr_backend import onnxtr_identity, onnxtr_pages
from app.modules.ocr.provider import OcrBackendError
from app.modules.ocr.rapidocr_backend import rapidocr_identity, rapidocr_pages
from app.modules.ocr.result import (
    OcrIdentity,
    OcrLine,
    OcrPage,
    OcrResult,
    OcrWord,
    line_of,
)
from app.modules.ocr.tesseract import (
    CHECK_LINES,
    devanagari_found,
    devanagari_identity,
    devanagari_pages,
    tesseract_identity,
    tesseract_pages,
    tesseract_version,
)

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence

    from app.modules.ocr.limits import OcrLimits

logger = logging.getLogger(__name__)

LATIN: Final = "LATIN"
CJK: Final = "CJK"
DEVANAGARI: Final = "DEVANAGARI"
# The scripts OnnxTR (Latin), RapidOCR PP-OCRv6 small (CJK, and Latin) and Tesseract's Hindi model read. Others are
# left unread.
SUPPORTED_SCRIPTS: Final = frozenset({LATIN, CJK, DEVANAGARI})
# A page needs this many words before its confidence says anything about its script. One: a short page in another
# script reads as one or two low-confidence Latin words, and must still be routed by them.
MIN_WORDS_FOR_SCRIPT: Final = 1
# A re-read that finds under this share of the letters OnnxTR saw on the page: neither engine knows its script
# (measured: a Cyrillic scan, 98 letters from OnnxTR, none from RapidOCR; a Japanese scan, 38 and 42).
MIN_LETTER_SHARE: Final = 0.25
# Scripts the second engine reads and OnnxTR does not: only a re-read line in one of them may replace or add a line.
SECOND_ENGINE_SCRIPTS: Final = frozenset({CJK, DEVANAGARI})
# A line's script is read from this many letters (a CJK word can be one character).
MIN_LINE_LETTERS: Final = 2
# Two line boxes are one line when their intersection over union reaches LINE_IOU, or when the smaller one lies at
# least LINE_CONTAINED inside the other (OnnxTR splits a CJK line it cannot read into pieces).
LINE_IOU: Final = 0.3
LINE_CONTAINED: Final = 0.6
# A re-read word takes the place of an OnnxTR word when the re-read's words cover this share of its width, and of the
# shorter height.
MIN_COVER: Final = 0.5
# A line of the Hindi read is taken when it holds this many Devanagari letters (matras are marks, not letters) with at
# least this mean word confidence; on a page with this many such lines (a Hindi page), down to the lower one. Its
# English model reads Latin too, so a line without Devanagari is left to OnnxTR. Measured on 33 Hindi and bilingual
# scans: Devanagari lines at 0.48-0.99 (10th percentile 0.85; 5 of 303 under 0.60, all on pages with 4 or more lines
# over 0.80). On 29 Latin, CJK and Cyrillic scans and Tamil, Bengali and Telugu pages, the only line with Devanagari
# letters was a lone 0.62 on a degraded English page.
ZERO_READ_MIN: Final = 8
ZERO_READ_SHARE: Final = 0.75
MIN_DEVANAGARI_LETTERS: Final = 2
MIN_DEVANAGARI_CONFIDENCE: Final = 0.80
MIN_DEVANAGARI_CONFIDENCE_ON_HINDI_PAGE: Final = 0.60
HINDI_PAGE_LINES: Final = 3
# A page is read as Hindi only with this many Devanagari letters in those lines: one word ("सूचना") is enough; a stray
# "है है" (two letters) Tesseract read in the graphics of a degraded English spec sheet is not.
MIN_HINDI_PAGE_LETTERS: Final = 3
# A Hindi page whose Devanagari words Tesseract read at a mean confidence under this is partial (``low_confidence``),
# its text kept. Measured on 53 scans: pages under it read at 19.5 % (a Marathi page), 20.5 % and 72 % CER; pages over
# it at 9.1 % or better (Hindi pages of the eval kit: 0.93-0.96).
MIN_DEVANAGARI_PAGE_CONFIDENCE: Final = 0.86
MIN_DEVANAGARI_PAGE_WORDS: Final = 5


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


def _word_script(word: OcrWord) -> str | None:
    """The script of a word's letters; Devanagari digits (२१) are Devanagari, as OnnxTR misreads them as Latin ("29")."""
    script = dominant_script(word.text, 1)
    if script is None and any("\u0966" <= c <= "\u096f" for c in word.text):
        return DEVANAGARI
    return script


def _overlap_x(a: OcrWord, b: OcrWord) -> float:
    """How much of ``a``'s width ``b`` covers, on the same line (over half the shorter height)."""
    down = min(a.bbox[3], b.bbox[3]) - max(a.bbox[1], b.bbox[1])
    if down < MIN_COVER * min(a.bbox[3] - a.bbox[1], b.bbox[3] - b.bbox[1]):
        return 0.0
    return max(0.0, min(a.bbox[2], b.bbox[2]) - max(a.bbox[0], b.bbox[0]))


def _span(words: Sequence[OcrWord]) -> OcrWord:
    """One word whose box spans ``words``: the stretch of a line they read."""
    return OcrWord("", (min(w.bbox[0] for w in words), min(w.bbox[1] for w in words),
                        max(w.bbox[2] for w in words), max(w.bbox[3] for w in words)), None)


def _covered(word: OcrWord, span: OcrWord) -> bool:
    """Whether ``span`` (the stretch of a re-read line its script words read) lies over ``MIN_COVER`` of ``word``'s
    width, on the same line. A span, not each word: OnnxTR splits a line it cannot read where the re-read does not, and
    a sliver of garbage in the gap between two re-read words is still under the re-read line."""
    return _overlap_x(word, span) >= MIN_COVER * max(word.bbox[2] - word.bbox[0], 1e-9)


def _script_words_merged(first: OcrPage, reread: OcrPage, threshold: float) -> OcrPage:
    """``first`` with the re-read's words in a ``SECOND_ENGINE_SCRIPTS`` script merged in, word by word.

    Only these words of the re-read are used: a word in such a script, and in a line in such a script a word with no
    letter (〇, digits, 、). A re-read line replaces the words of a replaceable OnnxTR line (``_replaceable``; a
    confident line that is not suspect is never touched) that ``_same_line`` matches, under the stretch its script
    words read (``_covered``), when it is more confident than each of them and their line; a word one of its script
    words lies over gives way when the line, and that script word, are more confident than the word's line alone. Its words that touch no
    OnnxTR word are added in reading order; where they lie mostly over OnnxTR words it does not replace, OnnxTR's
    stay. A re-read line's replacing words, with its other words, join the first OnnxTR line they replace words of
    that keeps words of its own, else take the place of the first line they replace: a form row OnnxTR splits into a
    label and a value, and the re-read gives as one line, comes back as one line and repeats neither. Re-read words in
    Latin are never used here."""
    new: list[tuple[int, OcrWord]] = []
    for number, line in enumerate(reread.lines):
        script = line_script(line)
        if script is not None and script not in SUPPORTED_SCRIPTS:
            continue
        if script in SECOND_ENGINE_SCRIPTS:
            # Words with no letter (〇, digits, 、) belong to their line; Latin words of any line are never used.
            new.extend((number, w) for w in line.words if _word_script(w) in (*SECOND_ENGINE_SCRIPTS, None))
        else:
            new.extend((number, w) for w in line.words if _word_script(w) in SECOND_ENGINE_SCRIPTS)
    if not new:
        return first
    # Each re-read line's stretch, from its words with letters in a second-engine script. The re-read line must beat
    # both the OnnxTR line and the word: a sure English word between two Hindi ones stays.
    spans = [
        (
            _span(script_words), _confidence(reread.lines[number]),
            line_script(reread.lines[number]) in SECOND_ENGINE_SCRIPTS, reread.lines[number],
        )
        for number in sorted({number for number, _ in new})
        if (script_words := [w for n, w in new if n == number and _word_script(w) in SECOND_ENGINE_SCRIPTS])
    ]
    gone: set[tuple[int, int]] = set()
    for i, own in enumerate(first.lines):
        if not _replaceable(own, threshold):
            continue  # a confident line that is not suspect is never touched
        for j, word in enumerate(own.words):
            over = [
                (confidence, whole) for span, confidence, whole, line in spans
                if _covered(word, span) and _same_line(own, line)
            ]
            # A sure word is OnnxTR's to keep. A sure symbol ("*", "=") gives way only to a line in the script, which
            # brings its own symbols and digits; in a mostly English re-read line a sure "/" stays.
            symbol = not any(c.isalnum() for c in word.text)
            # A word one of a script line's own script words lies over is OnnxTR's misread of that glyph ("報 de 告"),
            # however sure: it gives way when that line, and the script words over it, are each more confident than
            # its own line (an unsure Hindi word in a sure re-read line does not take it). A word no script word
            # covers stays unless the line also beats the word (the re-read reads an English word in a Hindi line as
            # Latin).
            glyph = [
                min([confidence, *(w.confidence if w.confidence is not None else 0.0 for w in on_word)])
                for _, confidence, whole, line in spans
                if whole and _same_line(own, line)
                and (on_word := [w for w in line.words if _word_script(w) in SECOND_ENGINE_SCRIPTS and _covered(word, w)])
            ]
            # Where the re-read itself read Latin (a sure "PAN" between Hindi words, the "Name:" OnnxTR glued to the
            # Hindi value), OnnxTR's word stays: the re-read's Latin words are never used, so nothing else would.
            if any(
                _covered(latin, word) for _, _, _, line in spans if _same_line(own, line)
                for latin in line.words if _word_script(latin) == LATIN
            ):
                continue
            if glyph and all(confidence > _confidence(own) for confidence in glyph):
                gone.add((i, j))
            elif not glyph and over and all(
                confidence > max(_confidence(own), 0.0 if symbol and whole else word.confidence or 0.0)
                for confidence, whole in over
            ):
                gone.add((i, j))
    placing: dict[int, list[OcrWord]] = {}
    touched_lines: dict[int, set[int]] = {}
    added: dict[int, list[OcrWord]] = {}
    held: dict[int, list[OcrWord]] = {}
    for number, word in new:
        touched = [
            (i, j) for i, own in enumerate(first.lines) for j, w in enumerate(own.words) if _overlap_x(w, word) > 0
        ]
        replacing = {i for i, j in touched if (i, j) in gone}
        # OnnxTR's kept words hold the place when they lie over most of the word: the value OnnxTR read beside a
        # Hindi label is not repeated, an inline CJK word over a confident Latin line is not added, and a word that
        # replaces a label is not printed over the sure value beside it.
        kept_over = sum(_overlap_x(word, first.lines[i].words[j]) for i, j in touched if (i, j) not in gone)
        free = kept_over < MIN_COVER * max(word.bbox[2] - word.bbox[0], 1e-9)
        kept_beside = sum(  # on the lines it replaces words of
            _overlap_x(word, first.lines[i].words[j]) for i, j in touched if (i, j) not in gone and i in replacing
        )
        if replacing and kept_beside < MIN_COVER * max(word.bbox[2] - word.bbox[0], 1e-9):
            placing.setdefault(number, []).append(word)
            touched_lines.setdefault(number, set()).update(replacing)
        elif free:
            added.setdefault(number, []).append(word)
        elif not replacing and _word_script(word) in SECOND_ENGINE_SCRIPTS and not any(
            first.lines[i].words[j].text == word.text for i, j in touched if (i, j) not in gone
        ):  # a word OnnxTR kept as the same text is not held: joining a replaced label it would repeat. A word refused
            # above for lying over a sure value is not held either: its line placing another word would print it there
            held.setdefault(number, []).append(word)
    # A word goes only where a re-read word replaces it: one the stretch between two script words covers, that no
    # re-read word lies over ("Rs." between two Hindi words), stays.
    gone &= {(i, j) for number in placing for word in placing[number] for i, line in enumerate(first.lines)
             for j, w in enumerate(line.words) if (i, j) in gone and _overlap_x(w, word) > 0}
    # A re-read line that replaces words somewhere keeps its other words with them, in one line: its untouched words,
    # and its words in the script that OnnxTR held a read of (a kana it read as a stray "C" on the next line). A held
    # word lying over a word kept on a line it joins is left out: it would print over that word ("PAN").
    for number in list(placing):
        beside = [w for i in touched_lines[number] for j, w in enumerate(first.lines[i].words) if (i, j) not in gone]
        placing[number].extend((*added.pop(number, ()), *(
            word for word in held.get(number, ())
            if sum(_overlap_x(word, w) for w in beside) < MIN_COVER * max(word.bbox[2] - word.bbox[0], 1e-9)
        )))
    if not gone and not added:
        return first
    kept = {i: [w for j, w in enumerate(own.words) if (i, j) not in gone] for i, own in enumerate(first.lines)}
    # A re-read line's words join the first OnnxTR line they replace words of that keeps words of its own, else take
    # the place of the first one they replace: a row split by OnnxTR comes back as one line.
    anchored: dict[int, list[OcrWord]] = {}
    for number, words_here in placing.items():
        under = sorted(touched_lines[number])
        anchor = next((i for i in under if kept[i]), under[0])
        anchored.setdefault(anchor, []).extend(words_here)
    lines: list[OcrLine] = []
    for i, own in enumerate(first.lines):
        if i not in anchored and len(kept[i]) == len(own.words):
            lines.append(own)
        elif i in anchored or kept[i]:
            lines.append(line_of(sorted((*kept[i], *anchored.get(i, ())), key=lambda w: w.bbox[0]), own.language))
    for extra in sorted((line_of(ws) for ws in added.values()), key=lambda line: (line.bbox[1], line.bbox[0])):
        lines.insert(_reading_position(lines, extra), extra)
    return OcrPage(first.page_number, tuple(lines), first.box_source, first.language)


def merge_page(
    first: OcrPage, reread: OcrPage, threshold: float = 0.85, *, latin: bool = True
) -> tuple[OcrPage, str | None]:
    """OnnxTR's read of a page with the re-read merged in, and the reason the page is only partly read, if it is.
    OnnxTR's lines are kept in their order. On a page OnnxTR read poorly, a more confident Latin re-read line may take
    low-confidence lines only (``latin``: the Hindi reader's English is OnnxTR's to read, so its merge passes False).
    The re-read's words in a script only the second engine reads are merged word by word
    (``_script_words_merged``), and only into replaceable lines: a confident line that is not suspect is never
    replaced or removed. A re-read line in a script no engine reads is never added (``unsupported_script``). A
    look-alike line of OnnxTR's that the re-read found nothing for also says ``unsupported_script``."""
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
            continue  # merged word by word below (``_script_words_merged``)
        if latin and script in (LATIN, None) and low_page:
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
    page = first if not replaced and not gone and not added else OcrPage(
        first.page_number, tuple(lines), first.box_source, first.language
    )
    # A re-read line the Latin rule took whole brings its own CJK or Devanagari words: they are not placed again.
    used = {id(line) for line in (*added, *(line for taken in replaced.values() for line in taken))}
    rest = reread if not used else OcrPage(
        reread.page_number, tuple(line for line in reread.lines if id(line) not in used), reread.box_source,
        reread.language,
    )
    return _script_words_merged(page, rest, threshold), reason


def _devanagari_letters(text: str) -> int:
    return sum(c.isalpha() and unicodedata.name(c, "").startswith("DEVANAGARI") for c in text)


def devanagari_line(line: OcrLine, floor: float = MIN_DEVANAGARI_CONFIDENCE) -> bool:
    """A line of the Hindi read that is Devanagari text read with at least ``floor``."""
    return _devanagari_letters(line.text) >= MIN_DEVANAGARI_LETTERS and (
        line.confidence is None or line.confidence >= floor
    )


def devanagari_lines(page: OcrPage) -> list[OcrLine]:
    """The lines of the Hindi read of ``page`` to take: the confident ones, and on a page with
    ``HINDI_PAGE_LINES`` of those also the ones read with less confidence (a degraded line of a Hindi page)."""
    sure = [line for line in page.lines if devanagari_line(line)]
    if len(sure) < HINDI_PAGE_LINES:
        return sure
    return [line for line in page.lines if devanagari_line(line, MIN_DEVANAGARI_CONFIDENCE_ON_HINDI_PAGE)]


def unsure_pages(result: OcrResult, threshold: float) -> list[int]:
    """The pages of OnnxTR's read with a line it is unsure of (a line confidence under ``threshold``): the lines a
    Latin recognizer reads in a script it has no characters for."""
    return [
        p.page_number for p in result.pages
        if any(line.confidence is not None and line.confidence < threshold for line in p.lines)
    ]


def poorly_read(page: OcrPage) -> bool:
    """Whether the Hindi read of ``page`` is too unsure of its Devanagari words to pass as read (see
    ``MIN_DEVANAGARI_PAGE_CONFIDENCE``)."""
    confidences = [
        w.confidence for w in page.words if w.confidence is not None and _devanagari_letters(w.text)
    ]
    return len(confidences) >= MIN_DEVANAGARI_PAGE_WORDS and (
        sum(confidences) / len(confidences) < MIN_DEVANAGARI_PAGE_CONFIDENCE
    )


def hindi_reread(reread: OcrPage) -> OcrPage | None:
    """The Hindi read of a page to merge, or None when it found no Devanagari it is sure of: its Devanagari lines that
    pass the floors (``devanagari_lines``) and its other lines (Latin, which ``merge_page`` never uses)."""
    found = devanagari_lines(reread)
    if sum(_devanagari_letters(line.text) for line in found) < MIN_HINDI_PAGE_LETTERS:
        return None
    lines = tuple(line for line in reread.lines if line in found or not _devanagari_letters(line.text))
    return OcrPage(reread.page_number, lines, reread.box_source, reread.language)


def zero_read(line: OcrLine) -> bool:
    """A line OnnxTR read as runs of zeros: how its Latin recognizer reads the round letters of Tamil, Bengali and
    Telugu, with high confidence (measured 0.85-0.99). Three quarters of its characters, and at least 8, are 0 or O."""
    chars = [c for c in line.text if not c.isspace()]
    zeros = sum(c in "0O" for c in chars)
    return zeros >= ZERO_READ_MIN and zeros >= ZERO_READ_SHARE * len(chars)


def with_zero_reads_marked(result: OcrResult) -> OcrResult:
    """``result`` with each page holding a zero-run line listed as ``unsupported_script`` (partial). Its text is kept:
    the record says it was not read in full instead of passing as done."""
    marked = {p.page_number for p in result.pages if any(zero_read(line) for line in p.lines)}
    unread = dict(result.unread)
    for number in marked:
        unread.setdefault(number, "unsupported_script")
    if len(unread) == len(result.unread):
        return result
    return OcrResult(result.identity, result.pages, result.failed_pages, tuple(sorted(unread.items())))


def _hindi_read_failure(exc: Exception) -> str:
    """The reason a page the Hindi read failed on is listed with: ``tesseract_failed`` for a storage error (its page
    images could not be written to a full temporary disk), else ``engine_unavailable``."""
    return "tesseract_failed" if isinstance(exc, OSError) else "engine_unavailable"


def with_marked(result: OcrResult, reasons: dict[int, str]) -> OcrResult:
    """``result`` with ``reasons`` listed for pages it gives none for: partial, text kept."""
    unread = {**reasons, **dict(result.unread)}
    if len(unread) == len(result.unread):
        return result
    return OcrResult(result.identity, result.pages, result.failed_pages, tuple(sorted(unread.items())))


def _unsure_other_word(word: OcrWord, threshold: float, onnxtr: Collection[OcrWord]) -> bool:
    """An OnnxTR word with no Devanagari letter read under ``threshold``: one with letters (the Hindi read's Latin
    words are never merged), or a number that is one of OnnxTR's words (``onnxtr``), not the Hindi read's own digits,
    which carry Tesseract's lower confidences. A sure English word or account number is not."""
    return (
        word.confidence is not None and word.confidence < threshold and not _devanagari_letters(word.text)
        and (any(c.isalpha() for c in word.text) or (any(c.isdigit() for c in word.text) and word in onnxtr))
    )


def with_unsure_lines_marked(result: OcrResult, threshold: float, onnxtr: Mapping[int, OcrPage]) -> OcrResult:
    """``result`` (Hindi pages after the merge) with each page that still has a line OnnxTR was unsure of and nothing
    replaced (a stamp, a line in a script neither engine reads), or an unsure OnnxTR word left in a line the Hindi read
    replaced in part, listed as ``unsupported_script``: partial, text kept. ``onnxtr`` is OnnxTR's read of each page."""
    unread = dict(result.unread)
    for page in result.pages:
        own = onnxtr.get(page.page_number)
        own_words = frozenset(own.words) if own is not None else frozenset()
        if any(
            (not _devanagari_letters(line.text) and line.confidence is not None and line.confidence < threshold)
            # a line the Hindi read replaced in part keeps OnnxTR's unsure words where it read nothing
            or (_devanagari_letters(line.text) and any(_unsure_other_word(w, threshold, own_words) for w in line.words))
            for line in page.lines
        ):
            unread.setdefault(page.page_number, "unsupported_script")
    if len(unread) == len(result.unread):
        return result
    return OcrResult(result.identity, result.pages, result.failed_pages, tuple(sorted(unread.items())))


def _pages(result: OcrResult, numbers: set[int], *, keep: bool) -> OcrResult:
    """``result`` with only the pages in ``numbers`` (``keep``) or only the others."""
    def chosen(n: int) -> bool:
        return (n in numbers) == keep

    return OcrResult(
        result.identity, tuple(p for p in result.pages if chosen(p.page_number)),
        tuple(n for n in result.failed_pages if chosen(n)), tuple((n, r) for n, r in result.unread if chosen(n)),
    )


def joined(result: OcrResult, other: OcrResult | None, identity: OcrIdentity) -> OcrResult:
    """``result`` and the pages of ``other`` (read apart), as one result named by ``identity``."""
    if other is None:
        return result
    return OcrResult(
        identity, tuple(sorted((*result.pages, *other.pages), key=lambda p: p.page_number)),
        tuple(sorted({*result.failed_pages, *other.failed_pages})), tuple(sorted({*result.unread, *other.unread})),
    )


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
    reread_why = dict(replacement.unread)  # why the re-read did not read a page (``memory_limit``), when it says
    pages: list[OcrPage] = []
    for number in sorted({*own, *again}):
        first, reread = own.get(number), again.get(number)
        if first is None:
            pages.append(reread)  # type: ignore[arg-type]
            continue
        if reread is None:
            pages.append(first)
            if number in pages_reread:
                reasons[number] = reread_why.get(number) or _without_reread(first, threshold)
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


def _log_pages(result: OcrResult, page_numbers: Sequence[int]) -> None:
    """One line per document read: how many pages, and how many of them were not read or read in part, by reason
    (``memory_limit``, ``timed_out``, ``image_too_large`` from the renderer, a script, or ``not_read`` for a page that
    failed with none). Counts only."""
    reasons = dict(result.unread)
    counts: dict[str, int] = {}
    for number in result.failed_pages:
        key = reasons.get(number, "not_read")
        counts[key] = counts.get(key, 0) + 1
    kept = {p.page_number for p in result.pages}
    for number, reason in result.unread:
        if number in kept:
            counts[f"partial_{reason}"] = counts.get(f"partial_{reason}", 0) + 1
    if not counts:
        return
    lost = any(key in counts for key in ("memory_limit", "timed_out", "not_read", "image_too_large", "unreadable_page"))
    logger.log(
        logging.WARNING if lost else logging.INFO,
        "ocr.engine_pages",
        extra={
            "pages": len(set(page_numbers)), "pages_read": len(kept),
            "page_reasons": ",".join(f"{key}:{value}" for key, value in sorted(counts.items())),
        },
    )


class CpuOcrProvider:
    """``OcrProvider`` for ``cpu_local``."""

    def __init__(self, limits: OcrLimits, model_dir: str | None = None) -> None:
        self._limits = limits
        self._model_dir = model_dir

    @property
    def identity(self) -> OcrIdentity:
        """Names every engine: a change to any of them changes the text layer's identity."""
        parts = {
            "latin": onnxtr_identity(self._limits).digest,
            "other": rapidocr_identity().digest,
            "devanagari": devanagari_identity(self._limits).digest,
            "fallback": tesseract_identity(tesseract_version() or "unknown", self._limits).digest,
        }
        return OcrIdentity.of("cpu_local", "cpu-chain", "3", **parts)

    async def _run(self, fn: Any, pdf: bytes, pages: Sequence[int], timeout_s: float, *extra: object) -> OcrResult:  # noqa: ANN401
        from app.modules.ocr.pipeline import current_debt, engine_job
        from app.modules.parsers import parse_pool
        from app.services.resource_governor.kinds import ParseKind

        # The worker marks the document's debt paid while the engine is in memory, and owed again when the job ends.
        return await parse_pool.submit(
            engine_job, current_debt(), fn, pdf, list(pages), self._limits, timeout_s, *extra,
            label=f"ocr-{fn.__name__}", size=len(pdf), timeout=timeout_s + self._limits.page_timeout_s + 30.0,
            kind=ParseKind.OCR,
        )

    async def recognize(
        self, pdf: bytes, page_numbers: Sequence[int], *, timeout_s: float, script: str | None = None
    ) -> OcrResult:
        result = await self._recognize(pdf, page_numbers, timeout_s=timeout_s, script=script)
        _log_pages(result, page_numbers)
        return result

    async def _recognize(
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
        if script == DEVANAGARI:
            try:
                # Tesseract's word confidences run lower than OnnxTR's: a bilingual table page reads at 0.78 overall.
                read = await self._run(devanagari_pages, pdf, page_numbers, left())
                return trusted(read, MIN_DEVANAGARI_CONFIDENCE_ON_HINDI_PAGE)
            except (OcrBackendError, OSError) as exc:
                # The fallback Tesseract reads English only: Devanagari would be indexed as garbage. Left unread.
                reason = _hindi_read_failure(exc)
                logger.warning("ocr.engine.unavailable", extra={"ocr_engine": "tesseract-hindi", "reasons": reason})
                numbers = tuple(sorted(set(page_numbers)))
                return OcrResult(self.identity, (), numbers, tuple((n, reason) for n in numbers))
        try:
            latin = await self._run(onnxtr_pages, pdf, page_numbers, left(), self._model_dir)
        except OcrBackendError:
            logger.warning("ocr.engine.unavailable", extra={"ocr_engine": "onnxtr", "ocr_fallback": "tesseract"})
            return await self._run(tesseract_pages, pdf, page_numbers, left())
        # Hindi pages are merged and judged apart: Tesseract's confidences are not OnnxTR's.
        before = set(dict(latin.unread))
        latin, hindi = await self._devanagari(pdf, latin, threshold, left)
        # A page found Hindi whose Hindi read failed keeps OnnxTR's text and its reason: RapidOCR does not take it.
        held = set(dict(latin.unread)) - before
        # Zero runs are judged on the text that is kept: one RapidOCR read again is not left marked.
        rest = with_zero_reads_marked(await self._other_scripts(pdf, latin, threshold, left, held))
        return joined(rest, hindi and with_zero_reads_marked(hindi), self.identity)

    async def _other_scripts(
        self, pdf: bytes, latin: OcrResult, threshold: float, left: Any,  # noqa: ANN401 - () -> float
        held: set[int] | None = None,
    ) -> OcrResult:
        other = [n for n in pages_in_other_scripts(latin, threshold) if n not in (held or ())]
        if not other:
            return latin
        try:
            reread = await self._run(rapidocr_pages, pdf, other, left())
        except OcrBackendError:
            logger.warning("ocr.engine.unavailable", extra={"ocr_engine": "rapidocr", "pages": len(other)})
            return merged(latin, OcrResult(latin.identity, ()), latin.identity, threshold, other)
        logger.info("ocr.script_route", extra={"pages": len(other), "ocr_engine": "rapidocr"})
        return merged(latin, reread, self.identity, threshold, other)

    async def _devanagari(
        self, pdf: bytes, latin: OcrResult, threshold: float, left: Any  # noqa: ANN401 - () -> float
    ) -> tuple[OcrResult, OcrResult | None]:
        """``latin`` without its Hindi pages, and those pages: the ones it is unsure of whose largest unsure lines
        Tesseract reads as Devanagari (``devanagari_found``), on which Tesseract's Hindi read found Devanagari, merged
        (``merge_page``). None when there are none. The Hindi read gets the share of the time left that its pages are of the pages two engines
        will read, so a CJK document's RapidOCR read is not starved."""
        own = {p.page_number: p for p in latin.pages}
        unsure = unsure_pages(latin, threshold)
        if not unsure:
            return latin, None
        lines = {
            n: [line.bbox for line in sorted(
                (line for line in own[n].lines if line.confidence is not None and line.confidence < threshold),
                key=lambda line: _area(line.bbox), reverse=True,
            )[:CHECK_LINES]]
            for n in unsure
        }
        try:
            check = await self._run(devanagari_found, pdf, unsure, left(), lines)
        except OcrBackendError:
            logger.warning("ocr.engine.unavailable", extra={"ocr_engine": "tesseract-hindi", "pages": len(unsure)})
            return latin, None
        if check.unchecked:
            # Unknown is not "no Devanagari": those pages go to the Hindi read, which decides.
            logger.warning("ocr.hindi_check_incomplete", extra={"pages": len(check.unchecked), "reason": check.reason})
        unsure = [n for n in unsure if n in set(check.found)]
        if not unsure:
            return latin, None
        others = [n for n in pages_in_other_scripts(latin, threshold) if n not in unsure]
        budget = left() * len(unsure) / (len(unsure) + len(others))
        try:
            reread = await self._run(devanagari_pages, pdf, unsure, max(1.0, budget))
        except (OcrBackendError, OSError) as exc:
            reason = _hindi_read_failure(exc)
            logger.warning(
                "ocr.engine.unavailable", extra={"ocr_engine": "tesseract-hindi", "pages": len(unsure), "reasons": reason}
            )
            # OnnxTR's text is kept; a page the check found Hindi on was not read in full, and says so. A page left
            # unchecked is not known to hold Hindi.
            confirmed = set(unsure) - set(check.unchecked)
            return with_marked(latin, dict.fromkeys(sorted(confirmed), reason)), None
        # A page found Hindi that the Hindi read returned nothing for (a time-out on that page) is not read either.
        why = dict(reread.unread)
        returned = {p.page_number for p in reread.pages}
        latin = with_marked(latin, {
            n: why.get(n) or "engine_unavailable" for n in unsure if n not in returned and n not in check.unchecked
        })
        found = tuple(page for p in reread.pages if (page := hindi_reread(p)) is not None)
        if not found:
            return latin, None
        # A page the merge gave no Devanagari (it touched only OnnxTR's surer words) is not Hindi.
        numbers = {
            p.page_number for p in found
            if _devanagari_letters(merge_page(own[p.page_number], p, threshold, latin=False)[0].text)
            >= MIN_DEVANAGARI_LETTERS
        }
        if not numbers:
            return latin, None
        logger.info("ocr.script_route", extra={"pages": len(numbers), "ocr_engine": "tesseract-hindi"})
        # Merged by OnnxTR's threshold (which of its lines are replaceable), but not judged by it: a degraded Hindi
        # page reads at 0.6-0.8 by Tesseract's confidences. Unsure OnnxTR lines left mark the page instead.
        reasons = {n: r for n, r in latin.unread if n in numbers}
        pages = []
        for page in found:
            if page.page_number in numbers:
                merged_page, reason = merge_page(own[page.page_number], page, threshold, latin=False)
                pages.append(merged_page)
                if reason is None and poorly_read(page):
                    reason = "low_confidence"
                if reason is not None:
                    reasons[page.page_number] = reason
        hindi = OcrResult(self.identity, tuple(pages), (), tuple(sorted(reasons.items())))
        return _pages(latin, numbers, keep=False), with_unsure_lines_marked(hindi, threshold, own)
