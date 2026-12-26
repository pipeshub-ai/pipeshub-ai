"""PDFs for the page OCR tests: a text document with some pages that hold no text layer.

Every document is built with reportlab's ``invariant=1`` (no timestamps, no random ids), so the same call gives the
same structure everywhere. The two files the integration journeys upload are committed under
``integration-tests/parsers/fixtures/`` (that suite has no reportlab); run this module to rebuild them:

    python -m tests.support.page_ocr_fixtures <directory>

``test_page_ocr_fixtures.py`` keeps them equal to what this module builds.
"""
from __future__ import annotations

import io
import sys
from pathlib import Path

from PIL import Image, ImageDraw
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

TEXT_LINE = "The quarterly report describes revenue, costs and the outlook for the coming year in detail."
RASTER_PHRASE = "Schedule of grants by region"

# What a page can be. "faint", "light" and "dense" are text drawn as outlines (240, 480 and 3,000 curves; the first is
# just over what counts as drawn text); "raster" is a picture of text that covers the page.
TEXT, FAINT, LIGHT, DENSE, RASTER, BLANK = "text", "faint", "light", "dense", "raster", "blank"
_CURVES_PER_GLYPH = 30
_GLYPHS = {FAINT: 8, LIGHT: 16, DENSE: 100}
_GLYPHS_PER_ROW = 40


def _draw_outlined(c: canvas.Canvas, kind: str) -> None:
    """Closed bezier outlines, 30 to a glyph: what text converted to curves looks like."""
    c.drawString(72, 40, "Schedule footer")
    for g in range(_GLYPHS[kind]):
        row, col = divmod(g, _GLYPHS_PER_ROW)
        x, y = 40 + col * 13, 700 - row * 30
        for k in range(_CURVES_PER_GLYPH):
            ox, oy = x + (k % 6) * 1.5, y + (k // 6) * 1.5
            p = c.beginPath()
            p.moveTo(ox, oy)
            p.curveTo(ox + 4, oy + 3, ox + 6, oy + 1, ox + 7, oy - 2)
            p.curveTo(ox + 5, oy - 5, ox + 2, oy - 4, ox, oy)
            c.drawPath(p, stroke=1, fill=0)


def _raster_picture(page_number: int) -> Image.Image:
    """A picture of a page of text, with a mark that differs from page to page."""
    picture = Image.new("L", (306, 396), 255)
    draw = ImageDraw.Draw(picture)
    for line in range(14):
        draw.text((20, 20 + line * 24), f"{RASTER_PHRASE} {page_number} line {line}", fill=0)
    return picture


def build(kinds: list[str]) -> bytes:
    """A PDF with one page per entry of *kinds*: ``text``, ``faint``, ``light``, ``dense``, ``raster`` or ``blank``."""
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(612, 792), invariant=1)
    for number, kind in enumerate(kinds, start=1):
        if kind == TEXT:
            for i in range(12):
                c.drawString(72, 760 - i * 16, f"{TEXT_LINE} ({number})")
        elif kind in _GLYPHS:
            _draw_outlined(c, kind)
        elif kind == RASTER:
            c.drawImage(ImageReader(_raster_picture(number)), 0, 0, width=612, height=792)
        elif kind != BLANK:
            raise ValueError(kind)
        c.showPage()
    c.save()
    return buf.getvalue()


# name -> (kinds of its pages). The page numbers the generator plans as textless are derived from them.
def _plan_outlined_40() -> list[str]:
    return [DENSE if 21 <= n <= 28 else TEXT for n in range(1, 41)]


def _plan_small_12() -> list[str]:
    # Few curves: many tests parse this file whole, and every parse reads each curve several times.
    kinds = [TEXT] * 12
    kinds[2] = kinds[4] = FAINT  # pages 3 and 5
    kinds[7] = kinds[9] = LIGHT  # pages 8 and 10
    return kinds


def textless_of(kinds: list[str]) -> list[int]:
    return [n for n, kind in enumerate(kinds, start=1) if kind != TEXT]


def outlined_40() -> bytes:
    return build(_plan_outlined_40())


def text_only_40() -> bytes:
    return build([TEXT] * 40)


def small_12() -> bytes:
    return build(_plan_small_12())


def scanned_5() -> bytes:
    return build([RASTER] * 5)


OUTLINED_40_PAGES = textless_of(_plan_outlined_40())  # 21..28
SMALL_12_PAGES = textless_of(_plan_small_12())  # 3, 5, 8, 10


def _sampled(total: int) -> set[int]:
    """The 1-based pages either whole-document detector looks at."""
    from app.modules.parsers.pdf.pdf_inspection import sample_page_indices
    from app.modules.parsers.pdf.untrusted_pdf import ocr_sample_pages
    from app.services.parsing.providers.smart_pdf_parser import (
        _OCR_SAMPLE_PAGES,
        _sample_page_indices,
    )

    smart = _sample_page_indices(total, min(_OCR_SAMPLE_PAGES, total))
    in_process = sample_page_indices(total, ocr_sample_pages())
    return {i + 1 for i in smart} | {i + 1 for i in in_process}


def textless_pages_off_the_samples(total: int, count: int, only: tuple[int, ...] = ()) -> list[int]:
    """*count* pages of a *total*-page document, spread over it, that neither detector samples."""
    allowed = [n for n in range(1, total + 1) if n not in _sampled(total) and (not only or n in only)]
    if count > len(allowed):
        raise ValueError("not enough unsampled pages")
    step = len(allowed) / count
    return [allowed[int(i * step)] for i in range(count)]


def planned_big(name: str) -> tuple[int, list[int]]:
    """(page count, textless pages) of the fixtures only the cost job builds."""
    if name == "image_100":
        return 100, textless_pages_off_the_samples(100, 25)
    if name == "long_3000":
        return 3000, textless_pages_off_the_samples(3000, 25)
    if name == "many_candidates_400":
        return 400, textless_pages_off_the_samples(400, 200)
    raise ValueError(name)


def build_big(name: str) -> bytes:
    """image_100 (raster pages), long_3000 and many_candidates_400 (outlined pages), with the textless pages of ``planned_big``."""
    total, textless = planned_big(name)
    kind = RASTER if name == "image_100" else LIGHT
    chosen = set(textless)
    return build([kind if n in chosen else TEXT for n in range(1, total + 1)])


def write_committed(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "outlined_40.pdf").write_bytes(outlined_40())
    (directory / "scanned_5.pdf").write_bytes(scanned_5())


if __name__ == "__main__":
    write_committed(Path(sys.argv[1]))
