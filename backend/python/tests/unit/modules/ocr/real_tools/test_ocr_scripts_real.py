"""The CPU chain on real Latin layouts, with the real engines: every word kept and nothing marked unread.

Mixed-case words (brand names, code identifiers), short lines of units and amounts, and two-column pages are where a
change to the chain's script routing has lost or duplicated Latin text. A page with text in a script no engine reads
keeps all of it and is listed as partly read, with its reason.

The scans are drawn in DejaVu Sans (Latin, Greek and Cyrillic glyphs), which the CI runner has.
"""

from __future__ import annotations

import logging
import os
import random

import pytest

from app.modules.ocr.cpu_chain import CpuOcrProvider
from app.modules.ocr.limits import OcrLimits
from app.modules.ocr.pipeline import add_text_layer
from tests.unit.modules.ocr.real_tools.scoring import cer, recall
from tests.unit.modules.ocr.samples import (
    degraded_scan_pdf,
    font_file,
    indic_fonts,
    indic_scan_pdf,
)

pytestmark = pytest.mark.timeout(600)

WORDS = (
    "pump valve pressure station report quarterly review budget invoice supplier contract clause payment term "
    "delivery schedule inspection warranty service order shipment account balance network server storage backup "
    "policy meeting agenda minutes action owner deadline approval signature"
).split()
HEADINGS = [
    "JavaScript", "PowerPoint", "YouTube", "iPhone", "McDonald", "LinkedIn", "PayPal", "GitHub", "WordPress",
    "SharePoint", "OneDrive", "PostgreSQL",
]
LIGHT = {"blur": 0.5, "noise": 0.001, "rot": 0.3, "q": 50}
MEDIUM = {"blur": 0.9, "noise": 0.004, "rot": 0.8, "q": 30}


@pytest.fixture(scope="module")
def font() -> str:
    found = font_file()
    if found is None:
        if os.environ.get("PIPESHUB_REQUIRE_OCR_TOOLS") == "1":
            pytest.fail("DejaVu Sans is missing: these cases draw their scans with it")
        pytest.skip("DejaVu Sans is missing")
    return found


def _paragraph(rng: random.Random, lines: int, words: tuple[int, int] = (5, 9)) -> list[str]:
    return [" ".join(rng.choice(WORDS) for _ in range(rng.randint(*words))).capitalize() for _ in range(lines)]


def _scan(lines: list, font: str, degrade: dict | None, seed: int = 7) -> bytes:
    return degraded_scan_pdf(lines, font, dpi=150 if degrade else 200, pt=10 if degrade else 11, degrade=degrade, seed=seed)


async def _read(pdf: bytes) -> tuple[str, dict[int, str]]:
    result = await CpuOcrProvider(OcrLimits()).recognize(pdf, [1], timeout_s=300)
    return "\n".join(p.text for p in result.pages), dict(result.unread)


def _truth(lines: list) -> str:
    columns = lines if lines and isinstance(lines[0], tuple) else [(0.8, lines)]
    return "\n".join(line for _, column in columns for line in column)


@pytest.mark.parametrize("heading", HEADINGS)
async def test_a_degraded_latin_page_under_a_mixed_case_heading_loses_nothing(font: str, heading: str) -> None:
    lines = [heading, *_paragraph(random.Random(f"{heading}-20261209"), 6)]

    text, unread = await _read(_scan(lines, font, MEDIUM, seed=20261209))

    assert unread == {}, text
    assert recall(_truth(lines), text) >= 0.9, text


@pytest.mark.parametrize(
    "lines",
    [
        ["The iPhone and iPad sync with the MacBook through iCloud", "eBay PayPal YouTube LinkedIn GitHub"],
        ["Approval account server agenda meeting", "getUserById setTimeout innerHTML", "Payment storage delivery term"],
        ["PostgreSQL MySQL MongoDB DynamoDB OpenSearch", "WiFi eSIM iOS macOS"],
    ],
    ids=["products", "code-only-line", "mixed-case-words"],
)
@pytest.mark.parametrize("degrade", [None, MEDIUM], ids=["clean", "degraded"])
async def test_lines_of_names_and_identifiers_are_read_as_latin(font: str, lines: list[str], degrade: dict | None) -> None:
    text, unread = await _read(_scan(lines, font, degrade))

    assert unread == {}, text
    assert recall(_truth(lines), text) >= 0.9, text


_RNG = random.Random(20261213)
SPEC_SHEET = ["Specification", "Memory 16 GiB", "16 GiB", "Noise 40 dB", "40 dB", "Volume 10 mL", "10 mL", "pH 7.4",
              "Voltage 5 kV", "5 kV", *_paragraph(_RNG, 2)]
INVOICE = ["Invoice 4471", "Date", "12/03/2026", "Amount", "1,284.50", "Tax", "256.90", "Total", "1,541.40",
           *_paragraph(_RNG, 3, (4, 7))]
INVOICE_UNITS = ["Invoice 4471", "pH 7.4", "Date", "12/03/2026", "Amount", "1,284.50", "Total", "1,541.40",
                 *_paragraph(_RNG, 3, (4, 7))]
TWO_COLUMNS = [(0.6, _paragraph(_RNG, 8, (2, 4))), (4.4, _paragraph(_RNG, 8, (2, 4)))]
TWO_COLUMNS_UNITS = [(0.6, ["IoT SaaS", *_paragraph(_RNG, 7, (2, 4))]),
                     (4.4, [*_paragraph(_RNG, 4, (2, 4)), "16 GiB", "pH 7.4", *_paragraph(_RNG, 2, (2, 4))])]


@pytest.mark.parametrize(
    ("lines", "degrade", "least"),
    [
        (SPEC_SHEET, None, 1.0), (SPEC_SHEET, LIGHT, 0.95),
        (INVOICE, None, 1.0), (INVOICE, LIGHT, 0.95),
        (INVOICE_UNITS, None, 1.0), (INVOICE_UNITS, LIGHT, 0.9),
        (TWO_COLUMNS, None, 1.0), (TWO_COLUMNS_UNITS, None, 1.0),
    ],
    ids=["spec-sheet-clean", "spec-sheet-light", "invoice-clean", "invoice-light", "invoice-units-clean",
         "invoice-units-light", "two-columns-clean", "two-columns-units-clean"],
)
async def test_short_lines_units_amounts_and_columns_are_all_kept_once(font: str, lines, degrade, least: float) -> None:
    """Short lines ("40 dB", "pH 7.4", "1,541.40", a date) and both columns of a page: every word kept, none twice."""
    text, unread = await _read(_scan(lines, font, degrade))

    assert unread == {}, text
    assert recall(_truth(lines), text) >= least, text
    if degrade is None:
        assert len(text.split()) <= len(_truth(lines).split()), text  # nothing read twice


@pytest.mark.parametrize(
    "lines",
    [["Протокол заседания комиссии"], ["Журнал"], ["Pump station 14 maintenance", "Журнал обслуживания насосной станции"],
     ["Quarterly service report for station 9", "Отчёт о проверке оборудования"]],
    ids=["one-line", "one-word", "latin-and-cyrillic", "latin-and-plain-looking-cyrillic"],
)
async def test_a_page_with_a_script_no_engine_reads_keeps_all_its_text_and_is_partial(font: str, lines: list[str]) -> None:
    """The second engine never removes text: OnnxTR's read stays (garbage for the Cyrillic, the Latin word for word)
    and the page is listed as partly read, with its reason."""
    text, unread = await _read(_scan(lines, font, None))

    assert text and unread == {1: "unsupported_script"}, text
    for latin in (line for line in lines if line.isascii()):
        assert latin in text.split("\n"), text


_LOW_RNG = random.Random(20261223)
LOW_PARAGRAPH = _paragraph(_LOW_RNG, 10)
LOW_THREE_COLUMNS = [(x, _paragraph(_LOW_RNG, 8, (2, 3))) for x in (0.4, 3.0, 5.6)]
POOR = {"blur": 1.4, "noise": 0.009, "q": 16, "rot": 0.0}


@pytest.mark.parametrize("lines", [LOW_PARAGRAPH, LOW_THREE_COLUMNS], ids=["paragraph", "three-columns"])
async def test_a_poor_latin_scan_keeps_every_confident_onnxtr_line_and_reads_no_worse(font: str, lines: list) -> None:
    """OnnxTR reads the page under the threshold, so the second engine reads it again. Its Latin lines may take only
    OnnxTR's low-confidence lines: every confident one stays word for word, the page reads at least as well as
    OnnxTR's own read, and it is listed as partly read."""
    from app.modules.ocr.onnxtr_backend import onnxtr_pages

    pdf = degraded_scan_pdf(lines, font, dpi=115, pt=10, degrade=POOR, seed=7)
    first = onnxtr_pages(pdf, [1], OcrLimits(), 240).pages[0]
    assert (first.lines and sum(w.confidence or 0 for w in first.words) / len(first.words)) < OcrLimits().non_latin_confidence

    text, unread = await _read(pdf)

    for line in first.lines:
        if (line.confidence or 0.0) >= OcrLimits().non_latin_confidence:
            assert line.text in text.split("\n"), (line.text, text)
    assert recall(_truth(lines), text) >= recall(_truth(lines), first.text), text
    assert unread == {1: "low_confidence"}, text


# Hindi, routed by its Unicode block to Tesseract's Hindi reader; Tamil and Bengali, which no engine reads.
LOG = logging.getLogger("test.ocr.scripts")
HINDI = [
    "भारत सरकार के गृह मंत्रालय द्वारा जारी अधिसूचना",
    "आवेदन पत्र के साथ पहचान पत्र की स्वप्रमाणित प्रति संलग्न करना अनिवार्य है",
    "कार्यालय का समय सुबह दस बजे से शाम पाँच बजे तक रहेगा",
]
ENGLISH = ["Ministry of Home Affairs, Government of India", "Subject: Revised office timings for all departments"]


@pytest.fixture(scope="module")
def fonts() -> dict[str, str]:
    found = indic_fonts()
    if found is None:
        if os.environ.get("PIPESHUB_REQUIRE_OCR_TOOLS") == "1":
            pytest.fail("The Indic cases need Noto Sans Devanagari, Tamil, Bengali and Pillow's raqm layout")
        pytest.skip("Noto Indic fonts or raqm missing")
    return found


async def test_a_hindi_page_is_read_by_the_hindi_reader(fonts: dict[str, str]) -> None:
    text, unread = await _read(indic_scan_pdf(HINDI, fonts))

    assert unread == {}, text
    assert cer("\n".join(HINDI), text) <= 0.05, text


async def test_a_bilingual_page_keeps_onnxtr_s_english_lines_and_reads_every_hindi_line(fonts: dict[str, str]) -> None:
    lines = [ENGLISH[0], HINDI[0], "नाम / Name: रमेश कुमार शर्मा", ENGLISH[1], HINDI[2]]

    text, unread = await _read(indic_scan_pdf(lines, fonts))

    assert unread == {}, text
    read = text.splitlines()
    assert all(line in read for line in ENGLISH), text
    assert all(min(cer(line, got) for got in read) <= 0.08 for line in lines), text


@pytest.mark.parametrize(
    ("lines", "font"),
    [
        (["தமிழ்நாடு அரசு அறிவிப்பு", "அனைத்து துறைகளுக்கும் புதிய விதிமுறைகள் பொருந்தும்"], "NotoSansTamil"),
        (["পশ্চিমবঙ্গ সরকারের বিজ্ঞপ্তি", "সমস্ত বিভাগকে জানানো হচ্ছে যে নতুন নিয়ম চালু হবে"], "NotoSansBengali"),
    ],
    ids=["tamil", "bengali"],
)
async def test_an_indic_page_no_engine_reads_is_not_done(fonts: dict[str, str], lines: list[str], font: str) -> None:
    """OnnxTR reads these scripts as confident runs of zeros. Nothing is dropped, but the record is not done: base
    indexed "000000000 0000" as a page read in full."""
    outcome = await add_text_layer(indic_scan_pdf(lines, fonts, script=font), CpuOcrProvider(OcrLimits()), OcrLimits(), LOG)

    assert outcome.status in ("partial", "skipped"), outcome
    assert set(outcome.skipped.values()) <= {"unsupported_script", "low_confidence"} and outcome.skipped
