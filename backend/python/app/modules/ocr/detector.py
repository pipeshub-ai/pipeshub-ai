"""Which pages of a PDF need OCR, decided per page from pdfium alone and without any language model.

A page is one of:

- ``text``: a text layer that reads as text. Left alone.
- ``blank``: no text and nothing drawn. Nothing to read.
- ``no_text``: no text layer over a picture or drawing (a scan). OCR'd, the page kept byte for byte.
- ``outlined``: a few characters (a page number) over heavy drawing or a full-page picture: the text is drawn as
  outlines or pixels. OCR'd from a raster of the page.
- ``broken_invisible`` / ``broken_visible``: a text layer that is not text. Invisible (an old OCR layer): redone.
  Visible: OCR'd from a raster, since the visible text cannot be trusted.

The garbage checks look at the shape of the text, never at a vocabulary, so a French, German or Japanese page is
read as text. They do not catch a layer whose every letter was replaced by another of the same script; that needs
a comparison with the image, which is not done here. One such case is caught: a legacy Hindi font (Kruti Dev,
DevLys, Chanakya and the like) draws Devanagari at Latin-1 codes ("Hkkjr ljdkj }kjk"), recognized by the font's name
or by its codes converting to Devanagari (``legacy_hindi``). A Devanagari layer in Unicode is text.

Run in a parse worker: imports stay light.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Literal

from app.modules.ocr.legacy_hindi import (
    DEVANAGARI_FONT_NAME,
    GARBLED_SHARE,
    LEGACY_FONT_NAME,
    MIN_LINE_WORDS,
    garbled_share,
    legacy_line,
)
from app.modules.ocr.preflight import MAX_FORM_DEPTH
from app.modules.parsers.pdf.pdf_inspection import (
    TEXTLESS_PAGE_IMAGE_SHARE,
    TEXTLESS_PAGE_MAX_CHARS,
    DrawnContent,
    image_share,
    textless_page_score,
)

if TYPE_CHECKING:
    from app.modules.ocr.limits import OcrLimits

PageKind = Literal["text", "blank", "no_text", "outlined", "broken_invisible", "broken_visible"]
NEEDS_OCR: Final[frozenset[str]] = frozenset({"no_text", "outlined", "broken_invisible", "broken_visible"})

# A share is judged only over at least this many characters, so a short heading never reads as garbage.
MIN_CHARS: Final = 20
UNMAPPED_SHARE: Final = 0.30
INVALID_SHARE: Final = 0.30
SYMBOL_SHARE: Final = 0.35
DOMINANT_SCRIPT_SHARE: Final = 0.60
MOJIBAKE_MIN: Final = 5
MAX_MEAN_TOKEN_LENGTH: Final = 25
MIN_TOKENS: Final = 5

# A page is in a legacy Hindi font when it draws this share of the letters pdfium samples in a font named after one.
LEGACY_FONT_SHARE: Final = 0.25
# A font named after a legacy Hindi font draws only Hindi codes: a short heading in one ("Hkkjr ds", seven letters)
# is evidence enough. The rewritten-map rule, a guess from garbled words, needs ``MIN_CHARS // 2`` letters.
MIN_LEGACY_FONT_LETTERS: Final = 4
_FONT_SAMPLES: Final = 400

_MOJIBAKE: Final = re.compile("Ã[\u0080-¿]|â€")
_INVISIBLE: Final = 3
# Han, Hiragana and Katakana are written together, so they count as one script.
_SCRIPT_GROUPS: Final = {"CJK": "CJK", "HIRAGANA": "CJK", "KATAKANA": "CJK", "HALFWIDTH": "CJK", "FULLWIDTH": "CJK"}


@dataclass(frozen=True)
class PageVerdict:
    page_number: int
    kind: PageKind
    # Why, as a short code: logged and kept with the outcome.
    reason: str
    # The dominant script of a ``text`` page's layer ("LATIN", "CJK", "CYRILLIC", ...), or None.
    script: str | None = None


def _script(char: str) -> str:
    name = unicodedata.name(char, "")
    head = name.split(" ", 1)[0]
    return _SCRIPT_GROUPS.get(head, head)


def dominant_script(text: str, min_chars: int = MIN_CHARS) -> str | None:
    """The script most of ``text``'s letters are in, from their Unicode names; None under ``min_chars`` letters."""
    letters = [c for c in text if c.isalpha()]
    if len(letters) < min_chars:
        return None
    return Counter(_script(c) for c in letters).most_common(1)[0][0]


def garbage_reason(text: str, unmapped: int = 0) -> str | None:
    """Why ``text`` (a page's text layer) is not text, or None when it reads as text in any language.

    ``unmapped`` is the number of characters pdfium could not map to Unicode.
    """
    visible = [c for c in text if not c.isspace()]
    total = len(visible)
    if total < MIN_CHARS:
        return None
    if unmapped >= MIN_CHARS and unmapped / total >= UNMAPPED_SHARE:
        return "unmapped_glyphs"
    invalid = sum(
        1 for c in visible if unicodedata.category(c) in ("Cc", "Co", "Cn", "Cs") or c in "�￾￿"
    )
    if invalid / total >= INVALID_SHARE:
        return "invalid_code_points"
    symbols = sum(1 for c in visible if unicodedata.category(c)[0] in ("P", "S"))
    if symbols / total >= SYMBOL_SHARE:
        return "symbol_soup"
    if len(_MOJIBAKE.findall(text)) >= MOJIBAKE_MIN:
        return "mojibake"
    letters = [c for c in visible if c.isalpha()]
    if len(letters) >= MIN_CHARS:
        scripts = Counter(_script(c) for c in letters)
        if scripts.most_common(1)[0][1] / len(letters) < DOMINANT_SCRIPT_SHARE:
            return "mixed_scripts"
        if scripts.most_common(1)[0][0] != "CJK":
            tokens = text.split()
            if len(tokens) >= MIN_TOKENS and sum(len(t) for t in tokens) / len(tokens) > MAX_MEAN_TOKEN_LENGTH:
                return "no_word_breaks"
    if _legacy_text(text):
        return "legacy_font"
    return None


def _legacy_text(text: str) -> bool:
    """Whether lines of ``text`` read as a legacy Hindi font's codes: two of them, or one that is half the page's
    lines long enough to judge (a few Kruti lines on a Unicode Hindi or English page are enough)."""
    lines = [line for line in text.splitlines() if len(line.split()) >= MIN_LINE_WORDS]
    legacy = sum(legacy_line(line) for line in lines)
    return legacy >= 2 or (legacy == 1 and 2 * legacy >= len(lines))


def classify_page(
    page_number: int, text: str, chars: int, unmapped: int, drawn: DrawnContent | None, *, all_invisible: bool,
    legacy_font: bool = False,
) -> PageVerdict:
    """The verdict for one page from what pdfium read of it. ``drawn`` may be None for a page with at least
    ``TEXTLESS_PAGE_MAX_CHARS`` characters: what it draws cannot change its verdict. ``legacy_font``: the page draws
    its letters in a font named after a legacy Hindi font."""
    if chars == 0:
        if drawn is None or (drawn.paths == 0 and not drawn.images):
            return PageVerdict(page_number, "blank", "nothing_drawn")
        return PageVerdict(page_number, "no_text", "no_text_layer")
    reason = garbage_reason(text, unmapped) or ("legacy_font" if legacy_font else None)
    if reason is not None:
        return PageVerdict(page_number, "broken_invisible" if all_invisible else "broken_visible", reason)
    if drawn is not None and textless_page_score(drawn, chars):
        why = "drawn_text" if image_share(drawn) < TEXTLESS_PAGE_IMAGE_SHARE else "text_in_picture"
        return PageVerdict(page_number, "outlined", why)
    return PageVerdict(page_number, "text", "text_layer", dominant_script(text))


def _drawn(page: object, pdfium_c: object) -> DrawnContent:
    left, bottom, right, top = page.get_mediabox()  # type: ignore[attr-defined]
    paths, images = 0, []
    for obj in page.get_objects(  # type: ignore[attr-defined]
        filter=[pdfium_c.FPDF_PAGEOBJ_PATH, pdfium_c.FPDF_PAGEOBJ_IMAGE], max_depth=MAX_FORM_DEPTH  # type: ignore[attr-defined]
    ):
        if obj.type == pdfium_c.FPDF_PAGEOBJ_PATH:  # type: ignore[attr-defined]
            paths += 1
        else:
            x0, y0, x1, y1 = obj.get_bounds()
            images.append((x0 - left, y0 - bottom, x1 - left, y1 - bottom))
    return DrawnContent(paths=paths, images=tuple(images), width=right - left, height=top - bottom)


def _drawn_in_legacy_font(textpage: object, chars: int, pdfium_c: object, text: str) -> bool:
    """Whether the page draws ``LEGACY_FONT_SHARE`` of its Latin letters (sampled, up to ``_FONT_SAMPLES``) in a font
    named after a legacy Hindi font (``LEGACY_FONT_NAME``), or in a Devanagari font while its words are garbled by
    symbols between letters (a rewritten ToUnicode map, ``GARBLED_SHARE``)."""
    import ctypes

    step = max(1, chars // _FONT_SAMPLES)
    buffer = ctypes.create_string_buffer(256)
    flags = ctypes.c_int()
    letters = legacy = devanagari = 0
    for i in range(0, chars, step):
        char = chr(pdfium_c.FPDFText_GetUnicode(textpage.raw, i))  # type: ignore[attr-defined]
        if not (char.isascii() and char.isalpha()):
            continue
        letters += 1
        size = pdfium_c.FPDFText_GetFontInfo(textpage.raw, i, buffer, len(buffer), ctypes.byref(flags))  # type: ignore[attr-defined]
        name = buffer.value.decode("latin-1") if size else ""
        legacy += bool(LEGACY_FONT_NAME.search(name))
        devanagari += bool(DEVANAGARI_FONT_NAME.search(name))
    if letters >= MIN_LEGACY_FONT_LETTERS and legacy >= LEGACY_FONT_SHARE * letters:
        return True
    return letters >= MIN_CHARS // 2 and devanagari >= LEGACY_FONT_SHARE * letters and (
        garbled_share(text) >= GARBLED_SHARE
    )


def _all_text_invisible(page: object, pdfium_c: object) -> bool:
    modes = [
        pdfium_c.FPDFTextObj_GetTextRenderMode(obj.raw)  # type: ignore[attr-defined]
        for obj in page.get_objects(filter=[pdfium_c.FPDF_PAGEOBJ_TEXT], max_depth=MAX_FORM_DEPTH)  # type: ignore[attr-defined]
    ]
    return bool(modes) and all(mode == _INVISIBLE for mode in modes)


def _read_page(document: object, index: int) -> PageVerdict:
    import pypdfium2.raw as pdfium_c

    page = document[index]  # type: ignore[index]
    try:
        textpage = page.get_textpage()
        try:
            chars = textpage.count_chars()
            text = textpage.get_text_range() if chars else ""
            unmapped = sum(1 for i in range(chars) if pdfium_c.FPDFText_HasUnicodeMapError(textpage.raw, i) == 1)
            legacy = _drawn_in_legacy_font(textpage, chars, pdfium_c, text)
        finally:
            textpage.close()
        # Walking a page's objects is the costly part (a page of outlined text paints thousands of paths): only the
        # pages whose verdict depends on it pay for it.
        drawn = _drawn(page, pdfium_c) if chars < TEXTLESS_PAGE_MAX_CHARS else None
        broken = legacy or garbage_reason(text, unmapped) is not None
        invisible = broken and _all_text_invisible(page, pdfium_c)
        return classify_page(index + 1, text, chars, unmapped, drawn, all_invisible=invisible, legacy_font=legacy)
    finally:
        page.close()


def classify_pages(
    pdf: bytes | str, page_numbers: list[int] | None = None, limits: OcrLimits | None = None,
) -> list[PageVerdict]:
    """The verdict for each page (all of them, or the 1-based ``page_numbers``). A page pdfium cannot read is
    ``no_text``: OCR is the only way left to read it. Module level: it runs in a parse worker, and the pages are read
    in the pdfium process (``render.contained_pages``), so a page that inflates when it loads ends that process
    only; it is ``no_text`` too, with why, and the pre-flight then names it."""
    from app.modules.ocr.limits import limits_from_env
    from app.modules.ocr.render import ContainedPages

    verdicts = []
    with ContainedPages(pdf, "classify", limits or limits_from_env()) as pages:
        wanted = page_numbers if page_numbers is not None else range(1, pages.page_count + 1)
        replies = [(number, pages(number)) for number in wanted if 1 <= number <= pages.page_count]
    for number, reply in replies:
        if isinstance(reply, str) or "kind" not in reply:
            reason = reply if isinstance(reply, str) else "unreadable_page"
            verdicts.append(PageVerdict(number, "no_text", reason))
        else:
            verdicts.append(PageVerdict(number, reply["kind"], str(reply["reason"]), reply.get("script")))  # type: ignore[arg-type]
    return verdicts
