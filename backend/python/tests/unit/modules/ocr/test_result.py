"""The OCR contract: what every backend produces and the text layer reads."""

from __future__ import annotations

import json

import pytest

from app.modules.ocr.result import (
    InvalidOcrResult,
    OcrIdentity,
    OcrPage,
    OcrResult,
    OcrWord,
    estimated_page,
    line_of,
    normalized_box,
)


def _result() -> OcrResult:
    words = [OcrWord("Invoice", (0.1, 0.1, 0.3, 0.15), 0.97, "eng"), OcrWord("0931", (0.32, 0.1, 0.4, 0.15), None)]
    page = OcrPage(2, (line_of(words, "eng"),), "native", "eng")
    return OcrResult(OcrIdentity.of("cpu_local", "tesseract", "5.5.0", languages="eng"), (page,), (3,))


def test_a_result_survives_its_json_unchanged() -> None:
    result = _result()

    again = OcrResult.from_json(json.loads(json.dumps(result.to_json())))

    assert again == result
    assert again.page(2).text == "Invoice 0931"  # type: ignore[union-attr]
    assert again.page(2).lines[0].confidence == pytest.approx(0.97)  # type: ignore[union-attr]


@pytest.mark.parametrize(
    "damage",
    [
        lambda d: d.update(schemaVersion=2),
        lambda d: d["identity"].update(backend="cloud_vision"),
        lambda d: d["pages"][0].update(boxSource="guessed"),
        lambda d: d["pages"][0].update(pageNumber=0),
        lambda d: d["pages"][0].update(pageNumber=True),
        lambda d: d["pages"][0]["lines"][0]["words"][0].update(bbox=[0, 0, "nan", 1]),
        lambda d: d["pages"][0]["lines"][0]["words"][0].pop("text"),
        lambda d: d.pop("identity"),
    ],
    ids=["schema", "backend", "box-source", "page-zero", "page-bool", "nan-box", "no-text", "no-identity"],
)
def test_anything_outside_the_contract_is_refused(damage: object) -> None:
    data = _result().to_json()
    damage(data)  # type: ignore[operator]

    with pytest.raises(InvalidOcrResult):
        OcrResult.from_json(data)


def test_boxes_are_ordered_and_clamped_to_the_page() -> None:
    assert normalized_box(0.9, 1.2, -0.1, 0.5) == (0.0, 0.5, 0.9, 1.0)


def test_the_identity_digest_moves_with_every_part() -> None:
    base = OcrIdentity.of("cpu_local", "tesseract", "5.5.0", languages="eng")

    assert base.digest == OcrIdentity.of("cpu_local", "tesseract", "5.5.0", languages="eng").digest
    assert len({
        base.digest,
        OcrIdentity.of("gpu_local", "tesseract", "5.5.0", languages="eng").digest,
        OcrIdentity.of("cpu_local", "rapidocr", "5.5.0", languages="eng").digest,
        OcrIdentity.of("cpu_local", "tesseract", "5.3.0", languages="eng").digest,
        OcrIdentity.of("cpu_local", "tesseract", "5.5.0", languages="eng+fra").digest,
    }) == 5


def test_text_without_positions_gets_bands_down_the_page_in_reading_order() -> None:
    page = estimated_page(4, ["First line here", "", "  ", "Second"])

    assert page.box_source == "estimated"
    assert page.text == "First line here\nSecond"
    first, second = page.lines
    assert first.bbox[3] <= second.bbox[1]
    assert [w.bbox[0] for w in first.words] == sorted(w.bbox[0] for w in first.words)
    assert all(0.0 <= v <= 1.0 for line in page.lines for w in line.words for v in w.bbox)
    assert estimated_page(1, []).lines == ()


@pytest.mark.parametrize("lines", [["Master services agreement signed"], ["One", "Two words"], ["a"] * 60])
def test_an_estimated_line_is_as_tall_as_a_line_of_text_however_few_there_are(lines: list[str]) -> None:
    """One line of three or more words used to span most of the page, and the layer writer drew it as no text: every
    estimated word box is now a line of text tall, and the lines stay in order down the page."""
    from app.modules.ocr.result import ESTIMATED_LINE_HEIGHT

    page = estimated_page(1, lines)

    tops = [line.bbox[1] for line in page.lines]
    assert tops == sorted(tops)
    for line in page.lines:
        for word in line.words:
            assert 0 < word.bbox[3] - word.bbox[1] <= ESTIMATED_LINE_HEIGHT + 1e-9

