"""The CPU engines with their real models: OnnxTR (default), RapidOCR (other scripts) and the chain that picks
between them. Each one's result becomes a searchable text layer through the replay plugin."""

from __future__ import annotations

import io
import logging

import pdfplumber
import pytest

from app.modules.ocr.cpu_chain import CpuOcrProvider
from app.modules.ocr.limits import OcrLimits
from app.modules.ocr.onnxtr_backend import onnxtr_pages
from app.modules.ocr.pipeline import add_text_layer
from app.modules.ocr.rapidocr_backend import rapidocr_pages
from app.modules.ocr.tesseract import tesseract_pages
from app.modules.ocr.text_layer import LayerPass, write_text_layer
from tests.unit.modules.ocr.real_tools.scoring import cer, page_texts, recall
from tests.unit.modules.ocr.samples import SCAN_LINES, image_bomb_pdf, scan_pdf

pytestmark = pytest.mark.timeout(300)

LOG = logging.getLogger("test.ocr.engines")
SECOND_PAGE = [
    "PURCHASE ORDER 55810",
    "Supplier: Ostrava Photonics, delivery to the Bergen warehouse",
    "Twelve pressure gauges at 14.50 EUR each, total 174.00 EUR",
    "Payment within thirty days of the invoice date",
]
TRUTHS = ("\n".join(SCAN_LINES), "\n".join(SECOND_PAGE))
ENGINES = {"onnxtr": onnxtr_pages, "rapidocr": rapidocr_pages, "tesseract": tesseract_pages}
# Per engine: the worst CER allowed on these generated scans (OnnxTR and RapidOCR should beat Tesseract's bound).
MAX_CER = {"onnxtr": 0.03, "rapidocr": 0.04, "tesseract": 0.05}


@pytest.fixture(scope="module")
def two_page_scan() -> bytes:
    return scan_pdf([SCAN_LINES, SECOND_PAGE], dpi=200, skew_deg=0.6, noise=2000)


@pytest.mark.parametrize("engine", sorted(ENGINES))
def test_each_engine_reads_the_scan_with_word_boxes(engine: str, two_page_scan: bytes) -> None:
    result = ENGINES[engine](two_page_scan, [1, 2], OcrLimits(), 240)

    assert result.failed_pages == ()
    for page, truth in zip(result.pages, TRUTHS, strict=True):
        text = "\n".join(" ".join(w.text for w in line.words) for line in page.lines)
        assert cer(truth, text) <= MAX_CER[engine], text
        assert recall(truth, text) >= 0.95, text
    first = result.pages[0].words[0]
    # The scan draws its first line 0.8 inch from the left edge of an A4 page (8.27 inch wide).
    assert first.text.startswith("CALIBRATION") and first.bbox[0] == pytest.approx(0.8 / 8.27, abs=0.015)


@pytest.mark.parametrize("engine", sorted(ENGINES))
def test_each_engine_s_result_becomes_a_searchable_layer_where_the_words_are(engine: str, two_page_scan: bytes) -> None:
    result = ENGINES[engine](two_page_scan, [1, 2], OcrLimits(), 240)

    layered = write_text_layer(two_page_scan, result, [LayerPass("skip", (1, 2))], OcrLimits(), 240)

    for truth, text in zip(TRUTHS, page_texts(layered), strict=True):
        assert recall(truth, text) >= 0.95, text
    with pdfplumber.open(io.BytesIO(layered)) as pdf:
        words = {w["text"]: w for w in pdf.pages[0].extract_words()}
    assert words["CALIBRATION"]["x0"] == pytest.approx(0.8 * 72, abs=6)


async def test_the_cpu_chain_reads_a_latin_scan_with_onnxtr_alone(two_page_scan: bytes) -> None:
    outcome = await add_text_layer(two_page_scan, CpuOcrProvider(OcrLimits()), OcrLimits(), LOG)

    assert outcome.status == "done"
    assert outcome.identity is not None and outcome.identity.engine == "onnxtr"
    for truth, text in zip(TRUTHS, page_texts(outcome.content), strict=True):
        assert cer(truth, text) <= MAX_CER["onnxtr"], text


async def test_the_cpu_chain_falls_back_to_tesseract_when_the_onnxtr_models_are_missing(
    two_page_scan: bytes, monkeypatch: pytest.MonkeyPatch, tmp_path: object
) -> None:
    monkeypatch.setenv("OCR_MODEL_DIR", str(tmp_path))

    outcome = await add_text_layer(two_page_scan, CpuOcrProvider(OcrLimits()), OcrLimits(), LOG)

    assert outcome.identity is not None and outcome.identity.engine == "tesseract"
    assert recall(TRUTHS[0], page_texts(outcome.content)[0]) >= 0.95


async def test_a_bomb_is_skipped_before_any_engine_loads(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_engine(*_: object) -> None:
        raise AssertionError("an engine ran on a page over the caps")

    monkeypatch.setattr("app.modules.ocr.cpu_chain.onnxtr_pages", no_engine)

    outcome = await add_text_layer(image_bomb_pdf(pages=2), CpuOcrProvider(OcrLimits()), OcrLimits(), LOG)

    assert outcome.status == "skipped" and set(outcome.skipped.values()) == {"image_too_large"}


def test_an_engine_past_its_deadline_lists_the_pages_it_did_not_read(two_page_scan: bytes) -> None:
    for engine in (onnxtr_pages, rapidocr_pages):
        result = engine(two_page_scan, [1, 2], OcrLimits(), 0.0)
        assert result.pages == () and result.failed_pages == (1, 2)
