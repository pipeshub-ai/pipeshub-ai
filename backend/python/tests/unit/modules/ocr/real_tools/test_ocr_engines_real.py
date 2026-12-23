"""The CPU engines with their real models: OnnxTR (default), RapidOCR (other scripts) and the chain that picks
between them. Each one's result becomes a searchable text layer through the replay plugin."""

from __future__ import annotations

import io
import logging
import os

import pdfplumber
import pytest

from app.modules.ocr.cpu_chain import CpuOcrProvider
from app.modules.ocr.limits import OcrLimits
from app.modules.ocr.onnxtr_backend import onnxtr_pages
from app.modules.ocr.pipeline import add_text_layer
from app.modules.ocr.rapidocr_backend import rapidocr_pages
from app.modules.ocr.result import OcrIdentity, OcrResult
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


_TWELVE_PAGES = """
import json, os, sys
from app.modules.ocr.limits import OcrLimits
from app.modules.ocr.{module} import {job}
from tests.unit.modules.ocr.samples import SCAN_LINES, scan_pdf
limits = OcrLimits()
result = {job}(scan_pdf([SCAN_LINES] * 12, dpi=200), list(range(1, 13)), limits, 300)
print(json.dumps({{"read": [p.page_number for p in result.pages], "unread": result.unread, "mb": limits.memory_mb}}))
"""


@pytest.mark.parametrize(("module", "job"), [("onnxtr_backend", "onnxtr_pages"), ("rapidocr_backend", "rapidocr_pages")])
def test_a_twelve_page_scan_is_read_whole_under_the_default_memory_limit(module: str, job: str) -> None:
    """OCR_MEMORY_MB's default (3072) bounds what an engine job adds in resident memory. It once bounded the address
    space instead, which the engines' per-CPU threads reserve far past their use: on a 16-CPU host every page of this
    document ended unread. Run in a fresh interpreter, as a parse worker runs it."""
    import json
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[5]
    done = subprocess.run(
        [sys.executable, "-c", _TWELVE_PAGES.format(module=module, job=job)],
        capture_output=True, text=True, timeout=500, cwd=root, env={**os.environ, "PYTHONPATH": str(root)},
        check=False,
    )

    assert done.returncode == 0, done.stderr[-2000:]
    out = json.loads(done.stdout.strip().splitlines()[-1])
    assert out["mb"] == 3072
    assert (out["read"], out["unread"]) == (list(range(1, 13)), [])


@pytest.mark.parametrize("checked", [True, False], ids=["pre-flight", "render-limit-alone"])
async def test_a_bomb_page_inside_a_scan_is_refused_and_the_other_pages_are_read(
    monkeypatch: pytest.MonkeyPatch, checked: bool,
) -> None:
    """A page whose image hides a 40,000^2 soft mask (1.6 GB decoded, over the 1.2 GB ceiling) between pages of a
    normal scan, at the default limits. With the pre-flight it is refused before any render; without it, the pdfium
    process refuses it from its estimate. Either way only that page is lost, with its reason, and the record is
    partial, never failed."""
    from app.modules.ocr import pipeline
    from app.modules.ocr.preflight import Preflight
    from tests.unit.modules.ocr.samples import hidden_image_pdf, with_page_between

    pages = [SCAN_LINES, SECOND_PAGE, SCAN_LINES]
    pdf = with_page_between(scan_pdf(pages), hidden_image_pdf("smask", 40_000, real=True))
    if not checked:
        monkeypatch.setattr(pipeline, "preflight", lambda _pdf, _cap, _mp, need, *_limits: Preflight(4, tuple(need)))

    outcome = await add_text_layer(pdf, CpuOcrProvider(OcrLimits()), OcrLimits(), LOG)

    assert (outcome.status, outcome.skipped) == ("partial", {2: "image_too_large"})
    texts = page_texts(outcome.content)
    for number, truth in ((1, SCAN_LINES), (3, SECOND_PAGE), (4, SCAN_LINES)):
        assert recall("\n".join(truth), texts[number - 1]) >= 0.9, number


async def test_a_page_no_reader_can_decode_does_not_cost_the_other_pages_their_layer() -> None:
    """OCRmyPDF calls its output invalid when the input holds a stream nobody can decode (a malformed CCITT image):
    the layer it wrote is kept, so the scans around that page are searchable."""
    from tests.unit.modules.ocr.samples import hidden_image_pdf, with_page_between

    pdf = with_page_between(scan_pdf([SCAN_LINES, SECOND_PAGE]), hidden_image_pdf("ccitt_lie", 0), after=1)

    outcome = await add_text_layer(pdf, CpuOcrProvider(OcrLimits()), OcrLimits(), LOG)

    assert "failed" not in outcome.skipped.values(), outcome.skipped
    texts = page_texts(outcome.content)
    assert recall("\n".join(SCAN_LINES), texts[0]) >= 0.9 and recall("\n".join(SECOND_PAGE), texts[2]) >= 0.9


_LAYER_ONLY = """
import json, resource, sys
from app.modules.ocr.limits import OcrLimits
from app.modules.ocr.result import OcrIdentity, OcrPage, OcrResult, OcrWord, line_of
from app.modules.ocr.text_layer import LayerPass, write_text_layer
pdf = open(sys.argv[1], "rb").read()
words = [OcrWord("Calibration", (0.1, 0.1, 0.3, 0.13), 0.9), OcrWord("certificate", (0.32, 0.1, 0.5, 0.13), 0.9)]
result = OcrResult(OcrIdentity.of("cpu_local", "test", "1"), (OcrPage(1, (line_of(words),)),))
layered = write_text_layer(pdf, result, [LayerPass("skip", (1,))], OcrLimits(), 240)
open(sys.argv[2], "wb").write(layered)
peak = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss  # KiB on Linux, bytes on macOS
print(json.dumps({"children_peak_mb": peak // (1 << 20) if sys.platform == "darwin" else peak // 1024}))
"""


def test_the_text_layer_never_decodes_the_pages_pictures(tmp_path: object) -> None:
    """OCRmyPDF rasterised the page at the scan's own resolution and then decoded every image again to check its
    output: 1 GB for a 49 MP JPEG 2000 page, after the page had been read within its memory budget. The replay
    engine needs only the page's geometry, so it gets a blank raster and the output is checked without decoding."""
    import json
    import subprocess
    import sys
    from pathlib import Path

    from tests.unit.modules.ocr.samples import hidden_image_pdf

    source, target = Path(str(tmp_path)) / "in.pdf", Path(str(tmp_path)) / "out.pdf"
    source.write_bytes(hidden_image_pdf("jpx_scan", 5_880, real=True))
    root = Path(__file__).resolve().parents[5]
    done = subprocess.run([sys.executable, "-c", _LAYER_ONLY, str(source), str(target)], capture_output=True,
                          text=True, timeout=300, cwd=root, env={**os.environ, "PYTHONPATH": str(root)}, check=False)

    assert done.returncode == 0, done.stderr[-2000:]
    assert json.loads(done.stdout.strip().splitlines()[-1])["children_peak_mb"] < 400
    assert "Calibration" in page_texts(target.read_bytes())[0]


def _dark_share(pdf: bytes, number: int) -> float:
    import pypdfium2

    document = pypdfium2.PdfDocument(pdf)
    try:
        # Drawn at 200 dpi and averaged down by 2 (a box filter): at 100 dpi pdfium snaps the strokes of small vector
        # text to whole pixels, which darkens a dense page by about a quarter and is not what a reader sees.
        image = document[number - 1].render(scale=200 / 72, grayscale=True).to_pil()
    finally:
        document.close()
    image = image.reduce(2)
    histogram = image.histogram()
    return sum(histogram[:128]) / max(1, sum(histogram))


@pytest.mark.parametrize("mode", ["force", "redo", "skip"])
def test_a_layered_page_looks_as_it_did(mode: str) -> None:
    """In force mode OCRmyPDF puts its raster of the page in place of the page's content: that raster must be the
    page, not the blank one the replay engine is given where the raster is only read (an outlined page came out
    white). The page's dark share is compared before and after, at the same resolution."""
    from app.modules.ocr.result import OcrPage, OcrWord, line_of
    from tests.unit.modules.ocr.samples import mixed_pdf

    pdf = mixed_pdf()
    page = 4 if mode == "force" else 2  # outlined text; a scan
    words = [OcrWord("Calibration", (0.1, 0.1, 0.3, 0.13), 0.9)]
    result = OcrResult(OcrIdentity.of("cpu_local", "test", "1"), (OcrPage(page, (line_of(words),)),))

    layered = write_text_layer(pdf, result, [LayerPass(mode, (page,))], OcrLimits(), 240)

    before, after = _dark_share(pdf, page), _dark_share(layered, page)
    assert before > 0.005
    assert after == pytest.approx(before, rel=0.25, abs=0.002)


async def test_a_scan_over_a_large_tiled_background_is_read_not_refused() -> None:
    """A tiled background whose cell is a 20,000^2 image renders within the raster cap (pdfium never decodes the
    cell in full), so the page is not refused for its pixels: its text is read."""
    from tests.unit.modules.ocr.samples import pattern_background_scan_pdf

    pdf = pattern_background_scan_pdf(SCAN_LINES, 20_000)

    outcome = await add_text_layer(pdf, CpuOcrProvider(OcrLimits()), OcrLimits(), LOG)

    assert outcome.status == "done", outcome.skipped
    assert recall("\n".join(SCAN_LINES), page_texts(outcome.content)[0]) >= 0.9
