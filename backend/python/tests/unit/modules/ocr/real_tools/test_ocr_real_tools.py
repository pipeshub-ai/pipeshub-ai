"""The generic OCR route with the real tools: Tesseract reads generated scans, OCRmyPDF writes the layer, and the
layer is searchable, positioned where the words are, and leaves the original and its images untouched."""

from __future__ import annotations

import hashlib
import io
import logging
import time

import pdfplumber
import pypdfium2
import pypdfium2.raw as pdfium_c
import pytest

from app.modules.ocr.limits import OcrLimits
from app.modules.ocr.pipeline import add_text_layer
from app.modules.ocr.result import (
    OcrIdentity,
    OcrPage,
    OcrResult,
    OcrWord,
    estimated_page,
    line_of,
)
from app.modules.ocr.tesseract import TesseractProvider, image_dpi, tesseract_pages
from app.modules.ocr.text_layer import LayerPass, TextLayerError, write_text_layer
from tests.unit.modules.ocr.real_tools.scoring import cer, page_texts, recall, wer
from tests.unit.modules.ocr.samples import (
    SCAN_LINES,
    image_bomb_pdf,
    mixed_pdf,
    scan_pdf,
)

pytestmark = pytest.mark.timeout(240)

LOG = logging.getLogger("test.ocr.real")
SECOND_PAGE = [
    "PURCHASE ORDER 55810",
    "Supplier: Ostrava Photonics, delivery to the Bergen warehouse",
    "Twelve pressure gauges at 14.50 EUR each, total 174.00 EUR",
    "Payment within thirty days of the invoice date",
]


def _image_streams(pdf: bytes) -> list[str]:
    document = pypdfium2.PdfDocument(pdf)
    try:
        digests: list[str] = []
        for page in document:
            images = page.get_objects(filter=[pdfium_c.FPDF_PAGEOBJ_IMAGE])
            digests.extend(hashlib.sha256(bytes(obj.get_data(decode_simple=False))).hexdigest() for obj in images)
            page.close()
        return digests
    finally:
        document.close()


async def test_a_scan_becomes_searchable_with_the_original_and_its_images_untouched() -> None:
    original = scan_pdf([SCAN_LINES, SECOND_PAGE], dpi=200, skew_deg=0.8, noise=4000)
    before = hashlib.sha256(original).hexdigest()

    outcome = await add_text_layer(original, TesseractProvider(OcrLimits()), OcrLimits(), LOG)

    assert outcome.status == "done" and outcome.pages_read == (1, 2)
    assert hashlib.sha256(original).hexdigest() == before
    assert _image_streams(outcome.content) == _image_streams(original)
    texts = page_texts(outcome.content)
    for truth, text in zip(("\n".join(SCAN_LINES), "\n".join(SECOND_PAGE)), texts, strict=True):
        assert cer(truth, text) <= 0.05, text
        # Specks of noise read as stray marks ("~", "©") count as inserted words.
        assert wer(truth, text) <= 0.25, text
        assert recall(truth, text) >= 0.95, text
    assert outcome.identity is not None and outcome.identity.engine == "tesseract"


async def test_the_layer_is_where_the_words_are_for_a_parser_without_ocr() -> None:
    outcome = await add_text_layer(scan_pdf([SCAN_LINES]), TesseractProvider(OcrLimits()), OcrLimits(), LOG)

    with pdfplumber.open(io.BytesIO(outcome.content)) as pdf:
        page = pdf.pages[0]
        words = {w["text"]: w for w in page.extract_words()}
    title = words["CALIBRATION"]
    # The scan draws the first line 0.8 inch from the left and top edges.
    assert title["x0"] == pytest.approx(0.8 * 72, abs=4)
    assert title["top"] == pytest.approx(0.8 * 72, abs=8)


async def test_only_the_pages_without_text_are_read_and_the_text_pages_stay_as_they_were() -> None:
    original = mixed_pdf()

    outcome = await add_text_layer(original, TesseractProvider(OcrLimits()), OcrLimits(), LOG)

    before, after = page_texts(original), page_texts(outcome.content)
    assert after[0] == before[0]
    assert recall("\n".join(SCAN_LINES), after[1]) >= 0.95
    assert after[2] == ""
    assert [v.kind for v in outcome.verdicts] == ["text", "no_text", "blank", "outlined"]


def _contract_result(page: OcrPage, backend: str = "api") -> OcrResult:
    return OcrResult(OcrIdentity.of(backend, "fixture", "1"), (page,))  # type: ignore[arg-type]


def test_any_backends_result_is_written_with_no_ocr_binary_on_the_path(monkeypatch: pytest.MonkeyPatch, tmp_path: object) -> None:
    """The layer writer needs neither Ghostscript nor Tesseract: an empty PATH still writes it."""
    words = [OcrWord("Harbourline", (0.1, 0.1, 0.3, 0.13), 0.9), OcrWord("Utilities", (0.32, 0.1, 0.5, 0.13), 0.9)]
    native = _contract_result(OcrPage(1, (line_of(words),)))
    vision = _contract_result(estimated_page(1, ["Master services agreement", "Signed in Bergen"]), "gpu_local")
    original = scan_pdf([["   "]], dpi=100)
    monkeypatch.setenv("PATH", str(tmp_path))

    # One line of three or more words, as a vision model gives for a short page: it once wrote no text at all.
    one_line = _contract_result(estimated_page(1, ["Master services agreement signed"]), "gpu_local")

    for result, expected in (
        (native, "Harbourline Utilities"), (vision, "Master services agreement"),
        (one_line, "Master services agreement signed"),
    ):
        layered = write_text_layer(original, result, [LayerPass("skip", (1,))], OcrLimits(), 120)
        assert expected in page_texts(layered)[0].replace("\r\n", " ").replace("\n", " ")


def test_native_boxes_land_within_a_point_or_two() -> None:
    word = OcrWord("Kelpie", (0.2, 0.3, 0.35, 0.33), 0.9)
    result = _contract_result(OcrPage(1, (line_of([word]),)))

    layered = write_text_layer(scan_pdf([["   "]], dpi=100), result, [LayerPass("skip", (1,))], OcrLimits(), 120)

    with pdfplumber.open(io.BytesIO(layered)) as pdf:
        (found,) = [w for w in pdf.pages[0].extract_words() if w["text"] == "Kelpie"]
    width, height = 595.0, 842.0
    assert (found["x0"] + found["x1"]) / 2 == pytest.approx(0.275 * width, abs=2)
    assert (found["top"] + found["bottom"]) / 2 == pytest.approx(0.315 * height, abs=4)


def test_a_layer_that_outruns_its_deadline_is_killed_and_reported() -> None:
    result = _contract_result(estimated_page(1, ["text"]))

    with pytest.raises(TextLayerError) as caught:
        write_text_layer(scan_pdf([["a"]] * 3, dpi=100), result, [LayerPass("force", (1, 2, 3))], OcrLimits(), 0.3)

    assert caught.value.reason == "timed_out"


def test_a_layer_over_its_memory_limit_fails_cleanly() -> None:
    result = _contract_result(estimated_page(1, ["text"]))

    with pytest.raises(TextLayerError) as caught:
        write_text_layer(scan_pdf([["a"]], dpi=100), result, [LayerPass("skip", (1,))], OcrLimits(memory_mb=48), 60)

    assert caught.value.reason == "failed"


async def test_a_decompression_bomb_is_skipped_before_any_page_is_read() -> None:
    started = time.monotonic()

    outcome = await add_text_layer(image_bomb_pdf(pages=2), TesseractProvider(OcrLimits()), OcrLimits(), LOG)

    assert outcome.status == "skipped"
    assert set(outcome.skipped.values()) == {"image_too_large"}
    # wall-clock-ok: decoding this bomb takes tens of seconds and gigabytes; the bound shows it was never decoded
    assert time.monotonic() - started < 5


async def test_a_page_past_the_cap_is_left_unread_and_the_document_partial() -> None:
    limits = OcrLimits(max_pages=1)

    outcome = await add_text_layer(scan_pdf([SCAN_LINES, SECOND_PAGE]), TesseractProvider(limits), limits, LOG)

    assert outcome.status == "partial"
    assert outcome.skipped == {2: "page_cap"}
    texts = page_texts(outcome.content)
    assert recall("\n".join(SCAN_LINES), texts[0]) >= 0.95 and texts[1] == ""


def test_a_tesseract_page_over_its_time_limit_is_listed_not_raised() -> None:
    result = tesseract_pages(scan_pdf([SCAN_LINES, SECOND_PAGE]), [1, 2], OcrLimits(page_timeout_s=0.001), 60)

    assert result.pages == ()
    assert result.failed_pages == (1, 2)


def test_a_scan_is_read_at_the_resolution_it_was_scanned_at() -> None:
    document = pypdfium2.PdfDocument(scan_pdf([SCAN_LINES], dpi=200))
    try:
        assert image_dpi(document[0]) == pytest.approx(200, abs=1)
    finally:
        document.close()


@pytest.mark.real_docling
# Docling's layout model is downloaded on first use, as the other real-Docling tests do.
@pytest.mark.network
@pytest.mark.timeout(600)
async def test_docling_without_its_own_ocr_reads_the_layer_where_the_words_are() -> None:
    from docling.datamodel.base_models import DocumentStream

    from app.modules.parsers.pdf import docling_processor

    outcome = await add_text_layer(scan_pdf([SCAN_LINES]), TesseractProvider(OcrLimits()), OcrLimits(), LOG)
    docling_processor._get_converter.cache_clear()
    try:
        converted = docling_processor._get_converter().convert(
            DocumentStream(name="scan.pdf", stream=io.BytesIO(outcome.content))
        )
    finally:
        docling_processor._get_converter.cache_clear()

    items = [item for item in converted.document.texts if item.prov]
    text = " ".join(item.text for item in items)
    assert recall("\n".join(SCAN_LINES), text) >= 0.95
    first = min(items, key=lambda item: -item.prov[0].bbox.t)
    # Bottom-left points: the first line sits 0.8 inch from the left and top edges.
    assert first.prov[0].bbox.l == pytest.approx(0.8 * 72, abs=4)
    assert first.prov[0].bbox.t == pytest.approx(842 - 0.8 * 72, abs=10)
