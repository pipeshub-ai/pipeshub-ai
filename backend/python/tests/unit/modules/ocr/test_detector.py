"""The per-page OCR verdict: language-agnostic, and no longer fooled by a short text page."""

from __future__ import annotations

import io

import pdfplumber
import pytest

from app.modules.ocr.detector import classify_page, classify_pages, garbage_reason
from app.modules.parsers.pdf.ocr_handler import OCRStrategy
from app.modules.parsers.pdf.pdf_inspection import DrawnContent
from tests.support.pdf_samples import text_pdf
from tests.unit.modules.ocr.samples import (
    SCAN_LINES,
    low_density_text_pdf,
    mixed_pdf,
    scan_pdf,
    text_pdf_with,
)

FRENCH = "Le contrat de maintenance couvre l'étalonnage annuel, les pièces d'usure et le déplacement du technicien. " * 3
GERMAN = "Die Wartungsvereinbarung umfasst die jährliche Kalibrierung, Verschleißteile und die Anfahrt des Technikers. " * 3
JAPANESE = "保守契約には年次校正、消耗部品、技術者の出張費が含まれます。納品書は月末までに送付してください。" * 3
NUMBERS = "Invoice INV-2026-0931  Qty 12  Unit 14.50 EUR  Total 174.00 EUR  VAT 21% 36.54 EUR  Due 2026-11-30 " * 2


@pytest.mark.parametrize("text", [FRENCH, GERMAN, JAPANESE, NUMBERS, "Short heading"], ids=["fr", "de", "ja", "numbers", "short"])
def test_text_in_any_language_reads_as_text(text: str) -> None:
    assert garbage_reason(text) is None


@pytest.mark.parametrize(
    ("text", "unmapped", "reason"),
    [
        ("x" * 60, 40, "unmapped_glyphs"),
        (" " * 20 + "abc", 0, "invalid_code_points"),
        ("@#%&*!^~ ;:/\\|<>{}[] " * 10 + "ab", 0, "symbol_soup"),
        ("Ã©tÃ© Ã  la cafÃ©tÃ©ria aujourdâ€™hui, trÃ¨s agrÃ©able et Ã©lÃ©gant " * 2, 0, "mojibake"),
        ("Прибор gauge давления pressure калибровки calibrate Сертификат validated " * 3, 0, "mixed_scripts"),
        ("averyveryverylongtokenwithoutanybreaksatallinsideit " * 8, 0, "no_word_breaks"),
    ],
    ids=["unmapped", "invalid", "symbols", "mojibake", "mixed-scripts", "no-breaks"],
)
def test_a_layer_that_is_not_text_is_caught(text: str, unmapped: int, reason: str) -> None:
    assert garbage_reason(text, unmapped) == reason


def test_a_layer_of_shifted_letters_is_not_caught_by_shape_alone() -> None:
    """The known blind spot: same script, word shapes intact. Needs an image comparison (not done)."""
    shifted = "".join(chr((ord(c) - 97 + 3) % 26 + 97) if c.islower() else c for c in "the quick brown fox jumps " * 6)
    assert garbage_reason(shifted) is None


def _drawn(paths: int = 0, image_share: float = 0.0) -> DrawnContent:
    side = image_share**0.5
    images = ((0.0, 0.0, 595 * side, 842 * side),) if image_share else ()
    return DrawnContent(paths=paths, images=images, width=595, height=842)


@pytest.mark.parametrize(
    ("chars", "text", "drawn", "invisible", "kind"),
    [
        (0, "", _drawn(), False, "blank"),
        (0, "", _drawn(image_share=1.0), False, "no_text"),
        (0, "", _drawn(paths=5), False, "no_text"),
        (2, "12", _drawn(paths=5000), False, "outlined"),
        (2, "12", _drawn(image_share=0.9), False, "outlined"),
        (95, "Revision history: issued 2026-09-01, reviewed 2026-10-15, approved by engineering team now.", _drawn(), False, "text"),
        (400, "@#%&*!^~ ;:/\\|<>{}[] " * 20, None, True, "broken_invisible"),
        (400, "@#%&*!^~ ;:/\\|<>{}[] " * 20, None, False, "broken_visible"),
        (400, FRENCH, None, True, "text"),
    ],
    ids=["blank", "scan", "drawing", "outlines", "picture", "sparse-text", "bad-invisible", "bad-visible", "good-invisible"],
)
def test_page_verdicts(chars: int, text: str, drawn: DrawnContent | None, invisible: bool, kind: str) -> None:
    assert classify_page(1, text, chars, 0, drawn, all_invisible=invisible).kind == kind


def test_a_short_text_page_is_text_where_the_old_density_rule_called_it_scanned() -> None:
    content = low_density_text_pdf()
    with pdfplumber.open(io.BytesIO(content)) as pdf:
        old = [OCRStrategy.needs_ocr(page, None) for page in pdf.pages]

    assert old == [False, True]  # the misread this verdict replaces
    assert [v.kind for v in classify_pages(content)] == ["text", "text"]


def test_a_mixed_document_is_judged_page_by_page() -> None:
    verdicts = classify_pages(mixed_pdf())

    assert [(v.page_number, v.kind) for v in verdicts] == [(1, "text"), (2, "no_text"), (3, "blank"), (4, "outlined")]


@pytest.mark.parametrize(
    ("content", "kinds"),
    [
        (lambda: scan_pdf([SCAN_LINES, SCAN_LINES]), ["no_text", "no_text"]),
        (lambda: text_pdf(pages=2), ["text", "text"]),
        (lambda: text_pdf_with([FRENCH[:90], FRENCH[90:180]]), ["text"]),
        (lambda: text_pdf_with([JAPANESE[:30], JAPANESE[30:60]], font="HeiseiMin-W3"), ["text"]),
        (lambda: text_pdf_with(SCAN_LINES, invisible=True, over_scan=True), ["text"]),
        (lambda: text_pdf_with(["@#%&*!^~ ;:/\\|<>{}[] " * 4] * 6, invisible=True, over_scan=True), ["broken_invisible"]),
        (lambda: text_pdf_with(["Ã©tÃ© Ã  la cafÃ©tÃ©ria aujourdâ€™hui, trÃ¨s agrÃ©able"] * 4), ["broken_visible"]),
    ],
    ids=["scan", "english", "french", "japanese-cid", "good-ocr-layer", "bad-ocr-layer", "mojibake"],
)
def test_real_pages(content: object, kinds: list[str]) -> None:
    assert [v.kind for v in classify_pages(content())] == kinds  # type: ignore[operator]


def test_only_the_pages_asked_for_are_judged() -> None:
    assert [v.page_number for v in classify_pages(mixed_pdf(), [2, 4, 9])] == [2, 4]


def test_a_text_page_records_its_script_in_any_language() -> None:
    from app.modules.ocr.detector import dominant_script

    assert (dominant_script(FRENCH), dominant_script(JAPANESE), dominant_script("short")) == ("LATIN", "CJK", None)
    assert dominant_script("Сертификат калибровки прибора давления выдан лабораторией") == "CYRILLIC"
    assert [v.script for v in classify_pages(text_pdf_with([JAPANESE[:30], JAPANESE[30:60]], font="HeiseiMin-W3"))] == ["CJK"]
    assert [v.script for v in classify_pages(mixed_pdf())] == ["LATIN", None, None, None]


@pytest.mark.parametrize("depth", [0, 3, 4, 5, 8, 20])
def test_a_picture_nested_in_forms_is_read_however_deep(depth: int) -> None:
    """pdfium itself stops nesting at 40 levels; the detector looks as deep as pdfium loaded."""
    from tests.unit.modules.ocr.samples import nested_image_pdf

    assert classify_pages(nested_image_pdf(depth))[0].kind == "no_text"


def test_a_form_that_draws_itself_ends() -> None:
    from tests.unit.modules.ocr.samples import cyclic_form_pdf

    assert classify_pages(cyclic_form_pdf())[0].kind in ("blank", "no_text")
