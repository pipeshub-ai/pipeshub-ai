"""Hindi with the real tools: Tesseract's Hindi reader, the searchable layer OCRmyPDF writes for Devanagari, and a
legacy-font text layer read from the page image instead. The chain's routing of Hindi, bilingual and other Indic
pages is in ``test_ocr_scripts_real.py``.

The pages are drawn with Noto Sans Devanagari (``fonts-noto-core``) and Pillow's complex-script layout (raqm, which
needs ``libfribidi0``). Where either is missing the tests skip, or fail under ``PIPESHUB_REQUIRE_OCR_TOOLS=1``.
"""

from __future__ import annotations

import io
import logging
import os
import re

import pytest
from PIL import Image

from app.modules.ocr.cpu_chain import CpuOcrProvider
from app.modules.ocr.limits import OcrLimits
from app.modules.ocr.onnxtr_backend import onnxtr_pages
from app.modules.ocr.pipeline import add_text_layer
from app.modules.ocr.result import OcrIdentity, OcrPage, OcrResult, OcrWord, line_of
from app.modules.ocr.tesseract import CHECK_LINES, devanagari_found, devanagari_pages
from app.modules.ocr.text_layer import LayerPass, write_text_layer
from tests.unit.modules.ocr.kruti import to_kruti
from tests.unit.modules.ocr.real_tools.scoring import cer, page_texts
from tests.unit.modules.ocr.samples import (
    degraded_scan_pdf,
    font_file,
    indic_fonts,
    indic_scan_pdf,
)

pytestmark = pytest.mark.timeout(300)

LOG = logging.getLogger("test.ocr.hindi")
HINDI = [
    "भारत सरकार के गृह मंत्रालय द्वारा जारी अधिसूचना",
    "आवेदन पत्र के साथ पहचान पत्र की स्वप्रमाणित प्रति संलग्न करना अनिवार्य है",
    "कार्यालय का समय सुबह दस बजे से शाम पाँच बजे तक रहेगा",
    "जिला अधिकारी ने बाढ़ प्रभावित क्षेत्रों का निरीक्षण किया",
]
# The same Hindi lines as a Kruti Dev 010 text layer holds them (half forms, the i sign before its cluster, reph Z).
KRUTI = [to_kruti(line) for line in HINDI]
CONTROL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f]")


@pytest.fixture(scope="module")
def fonts() -> dict[str, str]:
    found = indic_fonts()
    if found is None:
        _missing("Hindi page fixtures need Noto Sans Devanagari, Tamil, Bengali and Pillow's raqm layout")
    return found


def _missing(message: str) -> None:
    """Skip, or fail where the tools are required (``PIPESHUB_REQUIRE_OCR_TOOLS=1``)."""
    if os.environ.get("PIPESHUB_REQUIRE_OCR_TOOLS") == "1":
        pytest.fail(message)
    pytest.skip(message)


def test_a_hindi_layer_copies_out_exactly() -> None:
    """The layer a reader searches and copies holds the words as read, with no control characters in place of the
    glyphs of a cluster (OCRmyPDF's shaping of invisible Indic text did that)."""
    words = [*HINDI[0].split(), "Ministry", "of", "Home", "Affairs"]
    boxes = [OcrWord(w, (0.05 + 0.04 * i, 0.1, 0.05 + 0.04 * i + 0.035, 0.12), 0.95) for i, w in enumerate(words)]
    result = OcrResult(OcrIdentity.of("cpu_local", "test", "1"), (OcrPage(1, (line_of(boxes),)),))
    blank = io.BytesIO()
    Image.new("RGB", (1654, 2339), "white").save(blank, "PDF", resolution=200)

    layered = write_text_layer(blank.getvalue(), result, [LayerPass("skip", (1,))], OcrLimits(), 120)

    text = page_texts(layered)[0]
    assert not CONTROL.search(text) and text.split() == words, repr(text)


def test_the_hindi_reader_reads_a_hindi_scan(fonts: dict[str, str]) -> None:
    result = devanagari_pages(indic_scan_pdf(HINDI, fonts), [1], OcrLimits(), 240)

    assert result.failed_pages == ()
    text = "\n".join(line.text for line in result.pages[0].lines)
    assert cer("\n".join(HINDI), text) <= 0.05, text


async def test_a_legacy_font_layer_is_replaced_by_the_hindi_the_page_shows(fonts: dict[str, str]) -> None:
    outcome = await add_text_layer(
        indic_scan_pdf(HINDI, fonts, layer=KRUTI), CpuOcrProvider(OcrLimits()), OcrLimits(), LOG
    )

    assert [(v.kind, v.reason) for v in outcome.verdicts] == [("broken_visible", "legacy_font")]
    assert outcome.status == "done", outcome.skipped
    layer = page_texts(outcome.content)[0]
    assert "ljdkj" not in layer and not CONTROL.search(layer) and cer("\n".join(HINDI), layer) <= 0.05, layer



ENGLISH_POOR = [
    "Quarterly service report for the pump station and the valve replacement",
    "The office forwarded the final figures for the fiscal year to the finance officer",
    "Please confirm the shipment reference before the first of February",
    "Inspection of the filter housing found no fault in the fittings",
]


@pytest.mark.parametrize("kind", ["hindi", "bilingual", "poor-english"])
def test_tesseract_s_check_of_the_unsure_lines_finds_devanagari_only_where_it_is(kind: str, fonts: dict[str, str]) -> None:
    """The check that decides the Hindi read, on OnnxTR's own unsure lines of real scans: a Hindi page and a bilingual
    one (English lines read surely, Hindi lines not) are sent, a poor English scan with f-rich words is not."""
    if kind == "poor-english":
        latin_font = font_file()
        if latin_font is None:
            _missing("the poor English scan needs DejaVu Sans")
        pdf = degraded_scan_pdf(ENGLISH_POOR, latin_font, dpi=115, pt=10,
                                degrade={"blur": 1.4, "noise": 0.009, "q": 16, "rot": 0.0}, seed=7)
    else:
        lines = HINDI if kind == "hindi" else [
            "Ministry of Home Affairs, Government of India", HINDI[0], "नाम / Name: रमेश कुमार शर्मा", HINDI[2],
        ]
        pdf = indic_scan_pdf(lines, fonts)
    page = onnxtr_pages(pdf, [1], OcrLimits(), 240).pages[0]
    unsure = sorted((line for line in page.lines if (line.confidence or 1.0) < OcrLimits().non_latin_confidence),
                    key=lambda line: (line.bbox[2] - line.bbox[0]) * (line.bbox[3] - line.bbox[1]), reverse=True)
    assert unsure, "no unsure line: the case says nothing"

    check = devanagari_found(pdf, [1], OcrLimits(), 120, {1: [line.bbox for line in unsure[:CHECK_LINES]]})

    assert check.unchecked == []
    assert check.found == ([] if kind == "poor-english" else [1]), [line.text for line in unsure]
