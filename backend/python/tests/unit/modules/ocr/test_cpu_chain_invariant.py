"""The routing contract held against random and hand-built layouts: the second engine never removes, replaces or
duplicates a confident OnnxTR line that is not suspect, whatever the re-read's boxes look like."""

from __future__ import annotations

import random

import pytest

from app.modules.ocr.cpu_chain import _suspect, line_script, merge_page
from app.modules.ocr.result import OcrLine, OcrPage, OcrWord

THRESHOLD = 0.85
LATIN = ["pump", "valve", "report", "budget", "invoice", "order", "term", "Tokyo", "office", "1,284.50", "4471"]
CJK = ["注文", "請求書", "会議記録", "担当者", "承認済", "東京"]
CYRILLIC = ["Журнал", "станции", "отчёт"]
ALIKE = ["XKypHan", "CTaHLMM", "06cnyKH"]


def _line(words: list[str], x0: float, y0: float, x1: float, y1: float, confidence: float) -> OcrLine:
    step = (x1 - x0) / max(1, len(words))
    return OcrLine(
        tuple(OcrWord(w, (x0 + i * step, y0, x0 + (i + 1) * step, y1), confidence) for i, w in enumerate(words)),
        (x0, y0, x1, y1),
    )


def _page(lines: list[OcrLine]) -> OcrPage:
    return OcrPage(1, tuple(lines))


def _protected(line: OcrLine) -> bool:
    return line_script(line) == "LATIN" and (line.confidence or 0.0) >= THRESHOLD and not _suspect(line)


@pytest.mark.parametrize("seed", range(20261219, 20261219 + 2000))
def test_no_confident_latin_line_is_ever_removed_replaced_or_duplicated(seed: int) -> None:
    rng = random.Random(seed)
    first = []
    for row in range(rng.randint(1, 6)):
        columns = rng.choice([1, 1, 2, 3])
        for column in range(columns):
            x0 = 0.05 + column * (0.9 / columns)
            x1 = x0 + rng.uniform(0.1, 0.9 / columns - 0.02)
            y0 = 0.05 + row * 0.04
            pool = rng.choice([LATIN, LATIN, LATIN, ALIKE, CJK])
            words = [rng.choice(pool) for _ in range(rng.randint(1, 4))]
            first.append(_line(words, x0, y0, x1, y0 + 0.02, rng.uniform(0.3, 0.99)))
    reread = []
    for _ in range(rng.randint(0, 8)):
        x0, y0 = rng.uniform(0.0, 0.8), rng.uniform(0.03, 0.3)
        width, height = rng.uniform(0.02, 0.9), rng.choice([0.02, 0.02, 0.05, 0.12])
        pool = rng.choice([LATIN, CJK, CJK, CYRILLIC])
        words = [rng.choice(pool) for _ in range(rng.randint(1, 3))]
        reread.append(_line(words, x0, y0, min(1.0, x0 + width), y0 + height, rng.uniform(0.3, 1.0)))

    out, _ = merge_page(_page(first), _page(reread), THRESHOLD)

    for own in first:
        kept = sum(line is own for line in out.lines)
        assert kept <= 1, ("an OnnxTR line twice", own.text)
        if _protected(own):
            assert kept == 1, ("a confident Latin line removed", own.text, [line.text for line in out.lines])


def test_an_inline_cjk_word_does_not_replace_its_latin_line() -> None:
    own = _line(["Order", "注文", "4471", "shipped", "to", "Osaka"], 0.1, 0.1, 0.8, 0.12, 0.88)
    word = _line(["注文"], 0.21, 0.1, 0.28, 0.12, 0.99)  # the re-read boxes the CJK word on its own

    out, _ = merge_page(_page([own]), _page([word]), THRESHOLD)

    assert out.lines == (own,)


def test_a_cjk_stamp_over_two_latin_lines_removes_neither() -> None:
    a = _line(["Approval", "signature", "owner"], 0.1, 0.10, 0.7, 0.12, 0.9)
    b = _line(["Payment", "term", "deadline"], 0.1, 0.13, 0.7, 0.15, 0.9)
    stamp = _line(["承認済"], 0.05, 0.09, 0.75, 0.16, 0.97)  # a large seal drawn across both

    out, _ = merge_page(_page([a, b]), _page([stamp]), THRESHOLD)

    assert a in out.lines and b in out.lines


def test_a_tall_cjk_box_replaces_only_the_weak_line_it_covers() -> None:
    weak = _line(["XKypHan"], 0.1, 0.10, 0.6, 0.12, 0.5)
    strong = _line(["Payment", "term", "net", "30"], 0.1, 0.125, 0.6, 0.145, 0.95)
    tall = _line(["会議記録", "担当者"], 0.1, 0.10, 0.6, 0.15, 0.97)

    out, _ = merge_page(_page([weak, strong]), _page([tall]), THRESHOLD)

    assert [line.text for line in out.lines] == ["会議記録 担当者", "Payment term net 30"]


def test_a_cjk_line_as_confident_as_the_weak_line_replaces_nothing() -> None:
    weak = _line(["RTECI", "7i"], 0.1, 0.1, 0.6, 0.12, 0.7)

    out, _ = merge_page(_page([weak]), _page([_line(["契約書"], 0.1, 0.1, 0.6, 0.12, 0.7)]), THRESHOLD)

    assert out.lines == (weak,)


def test_a_weak_line_more_confident_than_the_cjk_line_stays() -> None:
    """Of two weak lines a CJK line covers, only the one it is more confident than goes."""
    a = _line(["RTECI"], 0.1, 0.10, 0.6, 0.12, 0.4)
    b = _line(["LLEETET"], 0.1, 0.125, 0.6, 0.145, 0.8)
    tall = _line(["会議記録"], 0.1, 0.10, 0.6, 0.15, 0.6)

    out, _ = merge_page(_page([a, b]), _page([tall]), THRESHOLD)

    assert [line.text for line in out.lines] == ["会議記録", "LLEETET"]


def test_pieces_of_a_line_inside_the_cjk_line_are_one_line_with_it() -> None:
    """OnnxTR splits a CJK line it cannot read into narrow pieces: each lies inside the CJK line's box, with an IoU
    under 0.3, and is replaced."""
    pieces = [_line([text], 0.1 + 0.2 * i, 0.1, 0.25 + 0.2 * i, 0.12, 0.4) for i, text in enumerate(["RT", "EC", "I7", "iy"])]
    whole = _line(["契約書", "第三条"], 0.1, 0.1, 0.9, 0.12, 0.99)

    out, _ = merge_page(_page(pieces), _page([whole]), THRESHOLD)

    assert [line.text for line in out.lines] == ["契約書 第三条"]


def test_boxes_that_barely_overlap_are_two_lines() -> None:
    """IoU 0.1 and no box mostly inside the other: the CJK line is a line of its own, added, not a replacement."""
    own = _line(["RTECI"], 0.1, 0.10, 0.5, 0.12, 0.4)
    other = _line(["会議記録"], 0.3, 0.11, 0.8, 0.13, 0.99)

    out, _ = merge_page(_page([own]), _page([other]), THRESHOLD)

    assert own in out.lines
