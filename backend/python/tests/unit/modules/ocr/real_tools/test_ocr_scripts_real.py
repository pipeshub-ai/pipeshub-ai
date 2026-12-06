"""The CPU chain's script routing on the real engines, with real scans.

- Latin pages with mixed-case words (brand names, code identifiers) are read as Latin, clean and degraded, with no
  text lost to the second engine.
- A Cyrillic line that OnnxTR reads as confident Latin look-alikes is never indexed as text: the page is unread or
  partial, with its reason.

The scans are drawn in DejaVu Sans (Latin, Greek and Cyrillic glyphs), which the CI runner has.
"""

from __future__ import annotations

import os
import random

import pytest

from app.modules.ocr.cpu_chain import CpuOcrProvider
from app.modules.ocr.limits import OcrLimits
from tests.unit.modules.ocr.real_tools.scoring import recall
from tests.unit.modules.ocr.samples import degraded_scan_pdf, font_file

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
MEDIUM = {"blur": 0.9, "noise": 0.004, "rot": 0.8, "q": 30}


@pytest.fixture(scope="module")
def font() -> str:
    found = font_file()
    if found is None:
        if os.environ.get("PIPESHUB_REQUIRE_OCR_TOOLS") == "1":
            pytest.fail("DejaVu Sans is missing: the script cases need its Cyrillic glyphs")
        pytest.skip("DejaVu Sans is missing")
    return found


def _paragraph(rng: random.Random, lines: int) -> list[str]:
    return [" ".join(rng.choice(WORDS) for _ in range(rng.randint(5, 9))).capitalize() for _ in range(lines)]


async def _read(pdf: bytes) -> tuple[str, dict[int, str]]:
    result = await CpuOcrProvider(OcrLimits()).recognize(pdf, [1], timeout_s=300)
    return "\n".join(p.text for p in result.pages), dict(result.unread)


@pytest.mark.parametrize("heading", HEADINGS)
async def test_a_degraded_latin_page_under_a_mixed_case_heading_loses_nothing(font: str, heading: str) -> None:
    """A heading such as GitHub or iPhone once sent the page to the second engine, whose read of a degraded scan
    replaced OnnxTR's and lost most of the page (recall 0.36 to 0.68), some of it marked as another script."""
    lines = [heading, *_paragraph(random.Random(f"{heading}-20261209"), 6)]
    pdf = degraded_scan_pdf(lines, font, dpi=150, pt=10, degrade=MEDIUM, seed=20261209)

    text, unread = await _read(pdf)

    assert unread == {}, text
    assert recall("\n".join(lines), text) >= 0.9, text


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
    pdf = degraded_scan_pdf(lines, font, dpi=150 if degrade else 200, pt=10 if degrade else 11, degrade=degrade, seed=7)

    text, unread = await _read(pdf)

    assert unread == {}, text
    assert recall("\n".join(lines), text) >= 0.9, text


@pytest.mark.parametrize(
    ("lines", "reason"),
    [
        (["Журнал"], "low_confidence"),  # one word: read by OnnxTR as "XKypHan", 0.96; the re-read finds nothing
        (["Протокол заседания комиссии"], "unsupported_script"),
    ],
    ids=["one-word", "one-line"],
)
async def test_a_cyrillic_page_is_left_unread_with_its_reason(font: str, lines: list[str], reason: str) -> None:
    text, unread = await _read(degraded_scan_pdf(lines, font))

    assert (text, unread) == ("", {1: reason})


async def test_a_page_with_a_cyrillic_line_keeps_its_latin_line_and_is_partial(font: str) -> None:
    lines = ["Pump station 14 maintenance", "Журнал обслуживания насосной станции"]

    text, unread = await _read(degraded_scan_pdf(lines, font))

    assert text == "Pump station 14 maintenance"
    assert unread == {1: "unsupported_script"}
