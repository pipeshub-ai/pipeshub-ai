"""OCRmyPDF plugin that writes a stored ``OcrResult`` as the text layer instead of running an OCR engine.

Loaded by path (``ocrmypdf --plugin <this file> --ocr-engine none``) in the OCRmyPDF process that
``text_layer.write_text_layer`` starts, so it imports nothing from PipesHub: only OCRmyPDF and Pillow. The result is
the JSON of ``app.modules.ocr.result.OcrResult`` at the path in ``PIPESHUB_OCR_RESULT_JSON``. Its boxes are
normalised to the page, so they are scaled to whatever image OCRmyPDF rasterised. External plugins register after
the built-in ones and pluggy asks the newest first, so this engine answers before the null engine.
"""

from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING

from ocrmypdf import hookimpl
from ocrmypdf.fpdf_renderer import renderer as _renderer
from ocrmypdf.hocrtransform import BoundingBox, OcrClass, OcrElement
from ocrmypdf.pluginspec import OcrEngine, OrientationConfidence
from PIL import Image

if TYPE_CHECKING:
    from argparse import Namespace

RESULT_ENV = "PIPESHUB_OCR_RESULT_JSON"
# A file the pages OCRmyPDF actually wrote a layer for are appended to, one number a line: it skips a page (too big, blank)
# and still writes a valid PDF, so the output alone does not say which pages have a layer.
DONE_ENV = "PIPESHUB_OCR_DONE"
VERSION = "1"

# OCRmyPDF shapes invisible Devanagari (and other Indic) words with HarfBuzz, and fpdf2 then maps a multi-glyph
# cluster to its first glyph and leaves the others unmapped: the copied text reads "वि\tभाग" for "विभाग". The layer is
# invisible, so the one-glyph-per-character encoding OCRmyPDF already uses for Latin and right-to-left words gives the
# exact text for these scripts too.
if hasattr(_renderer, "_needs_complex_shaping"):
    _renderer._needs_complex_shaping = lambda text: False


@lru_cache(maxsize=2)
def _pages(path: str) -> dict[int, list[dict]]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return {int(p["pageNumber"]): p.get("lines", []) for p in data["pages"]}


def _scaled(box: list[float], width: int, height: int) -> BoundingBox:
    x0, y0, x1, y1 = box
    return BoundingBox(left=x0 * width, top=y0 * height, right=x1 * width, bottom=y1 * height)


class ReplayEngine(OcrEngine):
    @staticmethod
    def version() -> str:
        return VERSION

    @staticmethod
    def creator_tag(options: Namespace) -> str:
        return f"pipeshub-ocr-replay {VERSION}"

    def __str__(self) -> str:
        return f"pipeshub-ocr-replay {VERSION}"

    @staticmethod
    def languages(options: Namespace) -> set[str]:
        # The text comes from the stored result, so any language tag is accepted.
        return set(options.languages or []) | {"eng"}

    @staticmethod
    def get_orientation(input_file: Path, options: Namespace) -> OrientationConfidence:
        return OrientationConfidence(angle=0, confidence=0.0)

    @staticmethod
    def get_deskew(input_file: Path, options: Namespace) -> float:
        return 0.0

    @staticmethod
    def supports_generate_ocr() -> bool:
        return True

    @staticmethod
    def generate_ocr(input_file: Path, options: Namespace, page_number: int = 0) -> tuple[OcrElement, str]:
        with Image.open(input_file) as image:
            width, height = image.size
            dpi = float((image.info.get("dpi") or (300, 300))[0])
        language = options.languages[0] if options.languages else None
        if done := os.environ.get(DONE_ENV):
            with open(done, "a", encoding="ascii") as marks:
                marks.write(f"{page_number + 1}\n")
        page = OcrElement(
            ocr_class=OcrClass.PAGE, bbox=BoundingBox(left=0, top=0, right=width, bottom=height),
            dpi=dpi, page_number=page_number, language=language,
        )
        texts = []
        for raw_line in _pages(os.environ[RESULT_ENV]).get(page_number + 1, []):
            words = [w for w in raw_line.get("words", []) if str(w.get("text", "")).strip()]
            if not words:
                continue
            children = [
                OcrElement(
                    ocr_class=OcrClass.WORD, bbox=_scaled(w["bbox"], width, height), text=str(w["text"]),
                    confidence=float(w["confidence"]) if w.get("confidence") is not None else 1.0, language=language,
                )
                for w in words
            ]
            line = OcrElement(
                ocr_class=OcrClass.LINE, bbox=_scaled(raw_line["bbox"], width, height), children=children,
                language=language,
            )
            page.children.append(
                OcrElement(ocr_class=OcrClass.PARAGRAPH, bbox=line.bbox, children=[line], language=language)
            )
            texts.append(" ".join(str(w["text"]) for w in words))
        return page, "\n".join(texts) + ("\n" if texts else "")

    @staticmethod
    def generate_hocr(input_file: Path, output_hocr: Path, output_text: Path, options: Namespace) -> None:
        raise NotImplementedError("the replay engine writes through generate_ocr")

    @staticmethod
    def generate_pdf(input_file: Path, output_pdf: Path, output_text: Path, options: Namespace) -> None:
        raise NotImplementedError("the replay engine writes through generate_ocr")


@hookimpl
def rasterize_pdf_page(
    input_file: Path, output_file: Path, raster_device: str, raster_dpi: object, pageno: int, page_dpi: object,
    rotation: int | None, filter_vector: bool, stop_on_soft_error: bool, options: object, use_cropbox: bool,  # noqa: FBT001 - OCRmyPDF's hook
) -> Path | None:
    """The replay engine reads only the page image's size and resolution, so in ``skip`` and ``redo`` modes, where
    the raster is only read, OCRmyPDF gets a blank image of the geometry its own pypdfium rasterizer gives, and never
    decodes the page's pictures: a 49 MP JPEG 2000 scan took it 0.9 GB at the scan's own resolution."""
    # In force mode OCRmyPDF puts the raster in place of the page's content: there the real one is drawn.
    if not os.environ.get(RESULT_ENV) or str(getattr(options, "mode", "")) not in ("skip", "redo"):
        return None
    import pypdfium2
    from ocrmypdf.builtin_plugins.pypdfium import (
        _pdfium_lock,  # pdfium is not thread safe: OCRmyPDF's own lock
    )

    with _pdfium_lock:
        document = pypdfium2.PdfDocument(str(input_file))
        try:
            page = document[pageno - 1]
            try:
                width_pt, height_pt = page.get_size()  # loading a page decodes none of its images; rendering would
            finally:
                page.close()
        finally:
            document.close()
    x, y = round(float(raster_dpi.x), 6), round(float(raster_dpi.y), 6)  # type: ignore[attr-defined]
    width, height = int(round(width_pt * x / 72.0)), int(round(height_pt * y / 72.0))
    if rotation and rotation % 180 == 90:
        width, height = height, width
    dpi = page_dpi or raster_dpi
    Image.new("L", (max(1, width), max(1, height)), 255).save(
        output_file, format="PNG", dpi=(float(dpi.x), float(dpi.y)),  # type: ignore[attr-defined]
    )
    return output_file


def _check_output(input_file: Path, progress: object = None) -> bool:
    """OCRmyPDF's check of its output decodes every image stream in it: a 49 MP JPEG 2000 scan took it 1 GB after
    the layer was written, past the memory the page had been rendered in. The replay engine adds text only, so the
    output is checked without decoding images: it opens, and has pages."""
    import pikepdf

    try:
        with pikepdf.open(input_file) as pdf:
            return len(pdf.pages) > 0
    except pikepdf.PdfError:
        return False


if os.environ.get(RESULT_ENV):
    # A missing name raises here, so an OCRmyPDF that moved it fails every layer instead of decoding images again.
    import ocrmypdf._pipelines._common as _pipeline_common

    if not hasattr(_pipeline_common, "check_pdf"):  # assigning to a missing name would make it, and do nothing
        raise ImportError("ocrmypdf._pipelines._common.check_pdf")
    _pipeline_common.check_pdf = _check_output  # type: ignore[assignment]


@hookimpl
def get_ocr_engine(options: Namespace) -> OcrEngine | None:
    if os.environ.get(RESULT_ENV):
        return ReplayEngine()
    return None
