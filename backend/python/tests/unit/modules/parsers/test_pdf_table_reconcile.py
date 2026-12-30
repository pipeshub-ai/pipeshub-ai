"""Order of evidence for the tables of a page (``PDF_TABLE_EXTRACTION``): ruled tables, group boxes,
NOTE rows, sub-areas and the classes that are not tables.

PDFs are generated here with reportlab. The layout model is stubbed: the tests hand
``extract_layout_regions`` the model boxes.
"""
from __future__ import annotations

import logging
from io import BytesIO
from typing import TYPE_CHECKING
from unittest.mock import patch

import pdfplumber
import pytest
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

import app.modules.parsers.pdf.opencv_layout_analyzer as ola
from app.modules.parsers.pdf import table_reconcile as tr
from app.modules.parsers.pdf.opencv_layout_analyzer import LayoutRegionType
from tests.support.log_capture import failure_line

if TYPE_CHECKING:
    from collections.abc import Callable

W, H = letter
LEAD = 11.0


def top(y: float) -> float:
    return H - y


def page_of(draw: Callable[[canvas.Canvas], None]) -> tuple[pdfplumber.PDF, pdfplumber.page.Page]:
    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=letter)
    draw(c)
    c.showPage()
    c.save()
    pdf = pdfplumber.open(BytesIO(buf.getvalue()))
    return pdf, pdf.pages[0]


def mbox(b: tuple[float, float, float, float]) -> tuple[tuple[float, float, float, float], float]:
    return ((b[0] / W, b[1] / H, b[2] / W, b[3] / H), 0.98)


def regions(page, boxes: list, mode: str | None, monkeypatch) -> list:
    if mode is None:
        monkeypatch.delenv(tr.ENV_MODE, raising=False)
    else:
        monkeypatch.setenv(tr.ENV_MODE, mode)
    model = {"table": boxes, "picture": []}
    with patch.object(ola, "_detect_model_boxes", return_value=model):
        return ola.extract_layout_regions(page)


def tables(rs: list) -> list:
    return sorted((r for r in rs if r.type == LayoutRegionType.TABLE), key=lambda r: (r.bbox[1], r.bbox[0]))


def grid_table(c: canvas.Canvas, x0: float, y0: float, xs: list[float], rows: list[list[str]],
               row_h: float = 20.0, hline: bool = True, vline: bool = True, rows_h: list[float] | None = None) -> tuple:
    """A ruled grid: column edges ``xs`` (absolute), one row per entry; returns its bbox."""
    c.setLineWidth(0.6)
    c.setStrokeColorRGB(0, 0, 0)
    hs = rows_h or [row_h] * len(rows)
    ys = [y0]
    for h in hs:
        ys.append(ys[-1] + h)
    if hline:
        for y in ys:
            c.line(xs[0], top(y), xs[-1], top(y))
    else:
        for y in (ys[0], ys[1], ys[-1]):
            c.line(xs[0], top(y), xs[-1], top(y))
    if vline:
        for x in xs:
            c.line(x, top(ys[0]), x, top(ys[-1]))
    c.setFont("Helvetica", 8)
    for r, row in enumerate(rows):
        for k, text in enumerate(row):
            for i, ln in enumerate(text.split("\n")):
                c.drawString(xs[k] + 4, top(ys[r] + 11 + i * LEAD), ln)
    return (xs[0], y0, xs[-1], ys[-1])


ROWS = [["Name", "Value", "Meaning"]] + [[f"Item{i}", f"{i}0", f"Meaning of item {i}"] for i in range(1, 6)]
XS = [60.0, 160.0, 240.0, 420.0]


def simple(c: canvas.Canvas) -> None:
    grid_table(c, 60, 300, XS, ROWS)
    c.setFont("Helvetica", 9)
    c.drawString(60, top(292), "Table 4-1. A caption above the grid")


def true_box(extra_top: float = 0.0, extra_bottom: float = 0.0) -> tuple[float, float, float, float]:
    return (60, 300 - extra_top, 420, 300 + 20 * len(ROWS) + extra_bottom)


@pytest.fixture(autouse=True)
def _fresh_warning_history(monkeypatch) -> None:
    """Each test starts with no unknown mode warned yet, and the module's history is restored after it."""
    monkeypatch.setattr(tr, "_warned", set())


# --- the switch -----------------------------------------------------------------------------


@pytest.mark.parametrize("value", [None, "", "legacy", "  LEGACY ", "bogus"])
def test_mode_defaults_to_legacy(value, monkeypatch, caplog) -> None:
    if value is None:
        monkeypatch.delenv(tr.ENV_MODE, raising=False)
    else:
        monkeypatch.setenv(tr.ENV_MODE, value)
    with caplog.at_level(logging.WARNING):
        assert tr.table_extraction_mode() == "legacy"
        assert tr.table_extraction_mode() == "legacy"
    warned = [r for r in caplog.records if tr.ENV_MODE in r.getMessage()]
    assert len(warned) == (1 if value == "bogus" else 0)


@pytest.mark.parametrize("run", [1, 2])
def test_an_unknown_mode_warns_once_in_every_test(run, monkeypatch, caplog) -> None:
    """The second run would miss its warning if the first one's value stayed in the module's history."""
    monkeypatch.setenv(tr.ENV_MODE, "bogus")
    with caplog.at_level(logging.WARNING):
        tr.table_extraction_mode()
        tr.table_extraction_mode()
    assert len([r for r in caplog.records if tr.ENV_MODE in r.getMessage()]) == 1


@pytest.mark.parametrize("value", ["shadow", "evidence", "Evidence"])
def test_mode_values(value, monkeypatch) -> None:
    monkeypatch.setenv(tr.ENV_MODE, value)
    assert tr.table_extraction_mode() == value.lower()


def test_unset_switch_is_the_legacy_golden(monkeypatch) -> None:
    pdf, page = page_of(simple)
    try:
        box = [mbox(true_box(extra_top=14))]
        golden = [(r.type, r.bbox, r.text) for r in regions(page, box, "legacy", monkeypatch)]
        assert golden == [(r.type, r.bbox, r.text) for r in regions(page, box, None, monkeypatch)]
        assert golden == [(r.type, r.bbox, r.text) for r in regions(page, box, "bogus", monkeypatch)]
    finally:
        pdf.close()


def test_shadow_output_is_byte_identical_to_legacy(monkeypatch) -> None:
    pdf, page = page_of(simple)
    try:
        box = [mbox(true_box(extra_top=14))]
        legacy = [(r.type, r.bbox, r.text, r.table_grid) for r in regions(page, box, "legacy", monkeypatch)]
        with patch.object(tr, "reconcile", wraps=tr.reconcile) as reconciled:
            shadow = [(r.type, r.bbox, r.text, r.table_grid) for r in regions(page, box, "shadow", monkeypatch)]
        assert legacy == shadow
        assert reconciled.call_count == 1, "shadow reads the evidence; it only does not apply it"
    finally:
        pdf.close()


def test_shadow_computes_the_decisions_and_does_not_call_apply(monkeypatch) -> None:
    pdf, page = page_of(simple)
    try:
        # a mock records the call: an error raised inside apply could be caught by the evidence fallback
        decided: list = []
        real = tr.reconcile

        def spy(*a: object, **kw: object) -> list:
            decided.append(real(*a, **kw))
            return decided[-1]

        with patch.object(tr, "apply") as applied, patch.object(tr, "reconcile", side_effect=spy):
            regions(page, [mbox(true_box())], "shadow", monkeypatch)
        assert [[d.kind for d in ds] for ds in decided] == [["ruled"]]
        applied.assert_not_called()
    finally:
        pdf.close()


# --- tier 1: a ruled table -------------------------------------------------------------------


def test_evidence_keeps_the_ruled_table_and_leaves_the_caption_outside_the_grid(monkeypatch) -> None:
    pdf, page = page_of(simple)
    try:
        ts = tables(regions(page, [mbox(true_box(extra_top=14))], "evidence", monkeypatch))
        assert len(ts) == 1
        t = ts[0]
        assert [len(r) for r in t.table_grid] == [3] * 6
        assert t.table_grid[0] == ["Name", "Value", "Meaning"]
        assert "caption" not in " ".join(c or "" for r in t.table_grid for c in r)
        assert abs(t.bbox[1] - 300) < 2.5  # the ruled table's own extent, not the model box
    finally:
        pdf.close()


def test_legacy_region_reaches_up_to_the_caption(monkeypatch) -> None:
    """Pins the difference the evidence path makes (the legacy region keeps the caption line)."""
    pdf, page = page_of(simple)
    try:
        ts = tables(regions(page, [mbox(true_box(extra_top=14))], "legacy", monkeypatch))
        assert len(ts) == 1 and ts[0].bbox[1] < 296
    finally:
        pdf.close()


def test_ruled_row_with_several_records_is_split_by_the_one_row_rule(monkeypatch) -> None:
    """Column rules only between the header and a single body band: records are cut by split_band_records."""
    rows = [["Reg", "Field", "Description"],
            ["ALPHA\nBRAVO\nCHARLIE", "A\nB\nC", "First one\nSecond one\nThird one"]]

    def draw(c) -> None:
        grid_table(c, 60, 300, XS, rows, rows_h=[20, 60], hline=False)

    pdf, page = page_of(draw)
    try:
        ts = tables(regions(page, [mbox((60, 300, 420, 380))], "evidence", monkeypatch))
        assert len(ts) == 1
        assert [r[0] for r in ts[0].table_grid] == ["Reg", "ALPHA", "BRAVO", "CHARLIE"]
        assert ts[0].table_grid[3] == ["CHARLIE", "C", "Third one"]
    finally:
        pdf.close()


def test_notes_row_is_not_part_of_the_grid(monkeypatch) -> None:
    def draw(c) -> None:
        grid_table(c, 60, 300, [*XS[:3], XS[3]], ROWS[:4])
        # a full-width NOTES row under the grid, drawn as a single ruled cell
        c.line(60, top(380), 420, top(380))
        c.line(60, top(400), 420, top(400))
        c.line(60, top(380), 60, top(400))
        c.line(420, top(380), 420, top(400))
        c.drawString(64, top(391), "NOTES: values are examples")

    pdf, page = page_of(draw)
    try:
        ts = tables(regions(page, [mbox((60, 300, 420, 400))], "evidence", monkeypatch))
        assert len(ts) == 1
        flat = " ".join(c or "" for r in ts[0].table_grid for c in r)
        assert "NOTES" not in flat and len(ts[0].table_grid) == 4
        assert ts[0].bbox[3] < 385  # the extent stops above the notes row
    finally:
        pdf.close()


def test_a_last_row_that_starts_with_a_digit_and_has_two_cells_is_kept(monkeypatch) -> None:
    rows = [*ROWS[:4], ["1. step", "10", "Last real row"]]

    def draw(c) -> None:
        grid_table(c, 60, 300, XS, rows)

    pdf, page = page_of(draw)
    try:
        ts = tables(regions(page, [mbox((60, 300, 420, 400))], "evidence", monkeypatch))
        assert len(ts) == 1 and ts[0].table_grid[-1][0] == "1. step"
    finally:
        pdf.close()


# --- group boxes -----------------------------------------------------------------------------


@pytest.mark.parametrize("layout", ["side", "stacked"])
def test_group_box_gives_one_table_per_ruled_table(layout, monkeypatch) -> None:
    def draw(c) -> None:
        if layout == "side":
            # every column ruled: an unruled column beside a lattice makes it a partial lattice
            grid_table(c, 20, 300, [20, 70, 100, 190], ROWS[:4])
            grid_table(c, 210, 300, [210, 260, 290, 380], ROWS[:4])
        else:
            grid_table(c, 60, 300, XS, ROWS[:4])
            grid_table(c, 60, 400, XS, ROWS[:4])

    pdf, page = page_of(draw)
    try:
        box = (20, 300, 380, 380) if layout == "side" else (60, 300, 420, 480)
        ts = tables(regions(page, [mbox(box)], "evidence", monkeypatch))
        assert len(ts) == 2
        assert all(len(t.table_grid) == 4 for t in ts)
    finally:
        pdf.close()


# --- sub-areas fall through to the legacy path -------------------------------------------------


def test_partial_lattice_makes_no_decision(monkeypatch) -> None:
    """A ruled 4 x 2 block with an unruled third column on its own text lines: the model box covers the
    whole table, the ruled block is only part of it."""
    def draw(c) -> None:
        grid_table(c, 60, 300, [60, 160, 240], [["Name", "Value"]] + [[f"Item{i}", f"{i}0"] for i in range(1, 7)], row_h=18)
        c.setFont("Helvetica", 8)
        for i in range(7):
            c.drawString(262, top(300 + 11 + 18 * i), "Meaning" if i == 0 else f"Meaning of item {i}")

    pdf, page = page_of(draw)
    try:
        words = page.extract_words()
        box = (60, 300, 400, 426)
        ds = tr.reconcile(page, words, [box])
        assert ds[0].kind == "none" and ds[0].reason == "partial lattice"
    finally:
        pdf.close()


def test_a_paragraph_beside_a_ruled_table_is_not_a_sub_area(monkeypatch) -> None:
    def draw(c) -> None:
        grid_table(c, 60, 300, [60, 160, 240], ROWS[:4])
        c.setFont("Helvetica", 8)
        for i in range(5):
            c.drawString(262, top(305 + 14 * i), "Some prose that runs beside the table and goes on")

    pdf, page = page_of(draw)
    try:
        ds = tr.reconcile(page, page.extract_words(), [(60, 300, 420, 380)])
        assert ds[0].kind == "ruled"
    finally:
        pdf.close()


# --- not a table -----------------------------------------------------------------------------


def _text_page(lines: list[tuple[float, str, str]]) -> tuple[pdfplumber.PDF, pdfplumber.page.Page]:
    def draw(c) -> None:
        c.setFont("Helvetica", 9)
        for y, a, b in lines:
            c.drawString(70, top(y), a)
            if b:
                c.drawString(100, top(y), b)

    return page_of(draw)


def test_bulleted_list_is_not_a_table(monkeypatch) -> None:
    pdf, page = _text_page([(300 + 14 * i, "-", f"Point number {i} with a few words more") for i in range(5)])
    try:
        ts = tables(regions(page, [mbox((60, 288, 400, 366))], "evidence", monkeypatch))
        assert ts == []
        d = tr.reconcile(page, page.extract_words(), [(60, 288, 400, 366)])[0]
        assert (d.kind, d.not_table) == ("not_table", "list")
    finally:
        pdf.close()


def test_contents_page_is_not_a_table() -> None:
    pdf, page = _text_page([(300 + 14 * i, f"Section {i}", "." * 30 + f" {i * 3 + 1}") for i in range(5)])
    try:
        d = tr.reconcile(page, page.extract_words(), [(60, 288, 400, 366)])[0]
        assert (d.kind, d.not_table) == ("not_table", "toc")
    finally:
        pdf.close()


def test_tagged_prose_is_not_a_table_but_a_term_list_is() -> None:
    long = "text that explains the rule in a good many words so that it counts as prose"

    def tagged(c) -> None:
        c.setFont("Helvetica", 8)
        for i, tag in enumerate(["RULE_A1", "RULE_B2", "RULE_C3"]):
            c.drawString(70, top(300 + 30 * i), tag)
            c.drawString(150, top(300 + 30 * i), long)

    pdf, page = page_of(tagged)
    try:
        d = tr.reconcile(page, page.extract_words(), [(60, 288, 520, 380)])[0]
        assert (d.kind, d.not_table) == ("not_table", "margin_prose")
    finally:
        pdf.close()

    def terms(c) -> None:
        c.setFont("Helvetica", 8)
        for i, term in enumerate(["apple", "banana", "cherry"]):
            c.drawString(70, top(300 + 30 * i), term)
            c.drawString(150, top(300 + 30 * i), long)

    pdf, page = page_of(terms)
    try:
        d = tr.reconcile(page, page.extract_words(), [(60, 288, 520, 380)])[0]
        assert d.kind == "none"
    finally:
        pdf.close()


def test_not_table_box_drops_the_legacy_table_and_blocks_the_aligned_fallback(monkeypatch) -> None:
    pdf, page = _text_page([(300 + 14 * i, "-", f"Point number {i} with a few words more") for i in range(5)])
    try:
        assert tables(regions(page, [mbox((60, 288, 400, 366))], "evidence", monkeypatch)) == []
    finally:
        pdf.close()


# --- floor ---------------------------------------------------------------------------------


def test_ruled_table_whose_text_runs_across_the_columns_is_not_evidence() -> None:
    """Column rules drawn through running text: not the table's grid."""
    def draw(c) -> None:
        c.setFont("Helvetica", 8)
        for i in range(6):
            c.drawString(62, top(311 + 14 * i), "A long sentence of prose that runs across the whole width of the box here")
        c.setLineWidth(0.6)
        for x in (60, 180, 300, 420):
            c.line(x, top(300), x, top(390))
        for y in (300, 390):
            c.line(60, top(y), 420, top(y))
        c.line(60, top(320), 420, top(320))

    pdf, page = page_of(draw)
    try:
        d = tr.reconcile(page, page.extract_words(), [(60, 300, 420, 390)])[0]
        assert d.kind != "ruled"
    finally:
        pdf.close()


def test_page_evidence_failure_keeps_the_legacy_tables(monkeypatch) -> None:
    pdf, page = page_of(simple)
    try:
        box = [mbox(true_box())]
        legacy = [(r.type, r.bbox, r.text) for r in regions(page, box, "legacy", monkeypatch)]
        with patch.object(tr, "page_rules", side_effect=RuntimeError("boom")):
            got = [(r.type, r.bbox, r.text) for r in regions(page, box, "evidence", monkeypatch)]
        assert got == legacy
    finally:
        pdf.close()


def test_ruled_table_that_is_a_bullet_list_is_not_evidence() -> None:
    rows = [["-", f"Point number {i} with a few words more"] for i in range(5)]

    def draw(c) -> None:
        grid_table(c, 60, 300, [60, 80, 400], rows, row_h=16)

    pdf, page = page_of(draw)
    try:
        d = tr.reconcile(page, page.extract_words(), [(60, 300, 400, 380)])[0]
        assert d.kind != "ruled"
    finally:
        pdf.close()


def test_ruled_table_whose_grid_loses_text_is_not_evidence() -> None:
    pdf, page = page_of(simple)
    try:
        with patch.object(ola, "_grid_char_coverage", return_value=0.5):
            d = tr.reconcile(page, page.extract_words(), [true_box()])[0]
        assert d.kind == "none" and d.reason == "lossy"
    finally:
        pdf.close()


def test_words_of_a_not_table_box_are_kept_from_the_aligned_table_fallback(monkeypatch) -> None:
    pdf, page = _text_page([(300 + 14 * i, "-", f"Point number {i} with a few words more") for i in range(5)])
    seen: list = []
    real = ola._detect_aligned_tables

    def spy(*args: object, **kwargs: object) -> object:
        seen.append(kwargs["existing"])
        return real(*args, **kwargs)

    try:
        with patch.object(ola, "_detect_aligned_tables", side_effect=spy):
            regions(page, [mbox((60, 288, 400, 366))], "evidence", monkeypatch)
        assert any(r.bbox == (60.0, 288.0, 400.0, 366.0) or tuple(round(v) for v in r.bbox) == (60, 288, 400, 366)
                   for r in seen[0])
    finally:
        pdf.close()


def _notes_inside_an_unruled_table(c) -> None:
    """Ten aligned rows, two short bullet notes in small type, ten more rows: the notes are too few
    words for the lossy-table check to see them if an aligned table encloses them."""
    y = 300.0
    c.setFont("Helvetica", 8)
    for row in [("Region", "2021", "2022")] + [(f"Area{i}", f"{i}.4", f"{i}.1") for i in range(9)]:
        for x, cell in zip((72, 250, 400), row):
            c.drawString(x, top(y), cell)
        y += 12
    c.setFont("Helvetica", 6)
    for i in range(2):
        c.drawString(260, top(y), f"- Note {i}")
        y += 7
    c.setFont("Helvetica", 8)
    y += 2
    for row in [(f"Zone{i}", f"{i}.0", f"{i}.5") for i in range(10)]:
        for x, cell in zip((72, 250, 400), row):
            c.drawString(x, top(y), cell)
        y += 12


def test_the_words_of_a_not_table_box_inside_an_aligned_table_stay_text(monkeypatch) -> None:
    pdf, page = page_of(_notes_inside_an_unruled_table)
    try:
        notes = [w for w in page.extract_words() if w["text"] == "Note"]
        box = (255.0, min(w["top"] for w in notes) - 2, 370.0, max(w["bottom"] for w in notes) + 2)
        rs = regions(page, [mbox(box)], "evidence", monkeypatch)
        assert [r.text for r in rs if r.type != LayoutRegionType.TABLE and "Note 0" in (r.text or "")]
        assert not any(ola._word_center_in_bbox(w, t.bbox) for w in notes for t in tables(rs))
        assert [t.table_grid[1] for t in tables(rs)] == [["Area0", "0.4", "0.1"], ["Zone1", "1.0", "1.5"]]
    finally:
        pdf.close()


def _callout_below(c) -> None:
    grid_table(c, 60, 300, XS, ROWS[:4])
    c.line(60, top(380), 420, top(380))
    c.line(60, top(420), 420, top(420))
    c.line(60, top(380), 60, top(420))
    c.line(420, top(380), 420, top(420))
    c.drawString(64, top(395), "IMPORTANT: a callout the ruled finder joins to the table")


def test_rows_below_the_model_box_are_not_in_the_grid(monkeypatch) -> None:
    pdf, page = page_of(_callout_below)
    try:
        ts = tables(regions(page, [mbox((60, 300, 420, 380))], "evidence", monkeypatch))
        assert len(ts) == 1
        assert len(ts[0].table_grid) == 4 and "IMPORTANT" not in " ".join(c or "" for r in ts[0].table_grid for c in r)
        assert ts[0].bbox[3] < 384
    finally:
        pdf.close()


def test_rows_inside_the_model_box_stay_in_the_grid(monkeypatch) -> None:
    pdf, page = page_of(_callout_below)
    try:
        ts = tables(regions(page, [mbox((60, 300, 420, 420))], "evidence", monkeypatch))
        assert len(ts) == 1 and len(ts[0].table_grid) == 5
    finally:
        pdf.close()


def test_notes_row_is_cut_when_a_band_of_the_table_was_split(monkeypatch) -> None:
    rows = [["Reg", "Field", "Description"],
            ["ALPHA\nBRAVO\nCHARLIE", "A\nB\nC", "First one\nSecond one\nThird one"],
            ["DELTA", "D", "Fourth one"]]

    def draw(c) -> None:
        grid_table(c, 60, 300, XS, rows, rows_h=[20, 60, 20], hline=True)
        c.line(60, top(420), 420, top(420))
        c.line(60, top(440), 420, top(440))
        c.line(60, top(420), 60, top(440))
        c.line(420, top(420), 420, top(440))
        c.drawString(64, top(431), "NOTE: split bands and a notes row")

    pdf, page = page_of(draw)
    try:
        ts = tables(regions(page, [mbox((60, 300, 420, 440))], "evidence", monkeypatch))
        assert len(ts) == 1
        flat = " ".join(c or "" for r in ts[0].table_grid for c in r)
        assert "NOTE" not in flat and "DELTA" in flat
    finally:
        pdf.close()


def test_legacy_table_in_the_box_but_outside_the_ruled_table_stays() -> None:
    from app.modules.parsers.pdf.opencv_layout_analyzer import LayoutRegion

    ruled = LayoutRegion(type=LayoutRegionType.TABLE, bbox=(60, 300, 420, 380), table_grid=[["a", "b"], ["c", "d"]])
    other = LayoutRegion(type=LayoutRegionType.TABLE, bbox=(100, 440, 400, 520), table_grid=[["x", "y"], ["z", "w"]])
    old = LayoutRegion(type=LayoutRegionType.TABLE, bbox=(60, 300, 420, 400), table_grid=[["old"]])
    d = tr.Decision((60, 300, 420, 540), "ruled", [ruled])
    out, suppressed = tr.apply([old, other], [d])
    assert other in out and old not in out and ruled in out and suppressed == []


def test_a_table_boxed_in_two_parts_is_one_ruled_table_and_not_cut(monkeypatch) -> None:
    pdf, page = page_of(lambda c: grid_table(c, 60, 300, XS, ROWS))
    try:
        upper, lower = (60, 300, 420, 360), (60, 360, 420, 420)
        ds = tr.reconcile(page, page.extract_words(), [upper, lower])
        assert [d.kind for d in ds].count("ruled") == 1
        ruled = next(d for d in ds if d.kind == "ruled")
        assert len(ruled.tables[0].table_grid) == len(ROWS)
        assert next(d for d in ds if d.kind != "ruled").reason == "ruled table used by another box"
    finally:
        pdf.close()


def _shaded_by_line(c: canvas.Canvas) -> None:
    """Two records; the key cell spans each record, the right column carries a rule under every text line."""
    xs = [60.0, 160.0, 420.0]
    c.setLineWidth(0.6)
    ys = [300.0, 320.0, 380.0, 440.0]
    for y in ys:
        c.line(xs[0], top(y), xs[2], top(y))
    for x in xs:
        c.line(x, top(ys[0]), x, top(ys[-1]))
    c.setFont("Helvetica", 8)
    c.drawString(64, top(313), "Tasks")
    c.drawString(164, top(313), "Outcomes")
    for rec, (y0, key) in enumerate(((320.0, "TASK I-1"), (380.0, "TASK I-2"))):
        c.drawString(64, top(y0 + 12), key)
        for i in range(5):
            y = y0 + 12 * (i + 1)
            c.drawString(164, top(y - 2), f"Outcome line {i} of record {rec}")
            if i < 4:
                c.line(xs[1], top(y), xs[2], top(y))


def test_a_table_shaded_line_by_line_is_read_with_its_real_rows(monkeypatch) -> None:
    pdf, page = page_of(_shaded_by_line)
    try:
        assert len(page.find_tables()[0].rows) > 6  # the finder sees a row at every line
        ts = tables(regions(page, [mbox((60, 300, 420, 440))], "evidence", monkeypatch))
        assert len(ts) == 1
        g = ts[0].table_grid
        assert [len(r) for r in g] == [2, 2, 2]
        assert g[1][0].startswith("TASK I-1") and "record 0" in g[1][1] and "record 1" not in g[1][1]
        assert g[2][0].startswith("TASK I-2") and "Outcome line 4 of record 1" in g[2][1]
    finally:
        pdf.close()


def test_a_table_with_one_stray_row_edge_is_not_redrawn(monkeypatch) -> None:
    def draw(c: canvas.Canvas) -> None:
        grid_table(c, 60, 300, XS, ROWS[:4])
        c.line(160, top(310), 240, top(310))  # one short rule inside a cell

    pdf, page = page_of(draw)
    try:
        t = page.find_tables()[0]
        ws = page.extract_words()
        h, v = tr.page_rules(page)
        assert tr.drawn_rows_and_columns(t, ws, h, v) is None
    finally:
        pdf.close()


def _region(kind: LayoutRegionType, bbox: tuple[float, float, float, float], text: str = "", *, evidence: bool = False) -> ola.LayoutRegion:
    return ola.LayoutRegion(type=kind, bbox=bbox, text=text, from_evidence=evidence)


def test_a_caption_line_is_never_folded_into_a_table_read_by_the_order_of_evidence() -> None:
    table_box = (60.0, 300.0, 420.0, 400.0)
    caption_box = (60.0, 284.0, 300.0, 296.0)
    for gate in (ola._table_proximity_neighbor_allowed, ola._table_overlap_with_large_neighbor_allowed):
        legacy_table = _region(LayoutRegionType.TABLE, table_box)
        evidence_table = _region(LayoutRegionType.TABLE, table_box, evidence=True)
        caption = _region(LayoutRegionType.TEXT, caption_box, "Table 5-54. Boot parameters (continued)")
        body = _region(LayoutRegionType.TEXT, (60.0, 402.0, 100.0, 410.0), "Register values are listed below.")
        above = _region(LayoutRegionType.TEXT, caption_box, "PSHUFLW Shuffle Packed Low Words")
        assert gate(legacy_table, caption)  # the legacy flow folds it in
        assert not gate(evidence_table, caption) and not gate(caption, evidence_table)
        assert not gate(evidence_table, above)  # nor any text ending above the table: the header is read from the grid
        assert gate(legacy_table, body)
        assert not gate(evidence_table, body)  # nor text starting below it: the grid already ends where the table does
        inside = _region(LayoutRegionType.TEXT, (60.0, 350.0, 100.0, 360.0), "Value")
        assert gate(evidence_table, inside)  # text inside the table is not affected


def test_a_note_below_a_table_read_by_the_order_of_evidence_stays_a_sibling() -> None:
    table = ola.LayoutRegion(type=LayoutRegionType.TABLE, bbox=(60.0, 300.0, 420.0, 400.0), text="a b",
                             table_grid=[["a", "b"], ["c", "d"]], from_evidence=True, table_q=0.9)
    note = _region(LayoutRegionType.TEXT, (60.0, 401.0, 160.0, 409.0), "Values are examples.")
    out = ola._resolve_overlaps([table, note])
    assert len(out) == 2
    kept = next(r for r in out if r.type == LayoutRegionType.TABLE)
    assert kept.table_grid == [["a", "b"], ["c", "d"]] and kept.bbox == (60.0, 300.0, 420.0, 400.0)


def _key_spans_rows_with_row_rules_right_of_it(c: canvas.Canvas) -> None:
    """A key cell spans four rows; the rules between the rows start at the second column; every row has text in two columns."""
    xs = [60.0, 160.0, 240.0, 420.0]
    c.setLineWidth(0.6)
    for y in (300, 480):
        c.line(xs[0], top(y), xs[3], top(y))
    for y in (330, 360, 390, 420, 450):
        c.line(xs[1], top(y), xs[3], top(y))
    for x in xs:
        c.line(x, top(300), x, top(480))
    c.setFont("Helvetica", 8)
    c.drawString(64, top(315), "Group A")
    for i in range(6):
        c.drawString(164, top(315 + 30 * i), f"Value {i}")
        c.drawString(244, top(315 + 30 * i), f"Description of value {i}")


def test_a_table_whose_rows_have_text_in_several_columns_is_not_redrawn(monkeypatch) -> None:
    pdf, page = page_of(_key_spans_rows_with_row_rules_right_of_it)
    try:
        t = max(page.find_tables(), key=lambda t: t.bbox[3] - t.bbox[1])
        assert len(t.rows) >= 6
        h, v = tr.page_rules(page)
        own = [w for w in page.extract_words() if tr._in_box(w, tuple(t.bbox))]
        assert tr.drawn_rows_and_columns(t, own, h, v) is None
        ts = [r for r in regions(page, [mbox((60, 300, 420, 480))], "evidence", monkeypatch) if r.type == LayoutRegionType.TABLE]
        assert len(ts) == 1 and len(ts[0].table_grid) >= 6
    finally:
        pdf.close()


def _title_in_the_header_band(c: canvas.Canvas) -> None:
    xs = [60.0, 160.0, 240.0, 420.0]
    c.setLineWidth(0.6)
    for y in (300, 330, 350, 370, 390):
        c.line(xs[0], top(y), xs[3], top(y))
    for x in xs:
        c.line(x, top(300), x, top(390))
    c.setFont("Helvetica", 8)
    c.drawString(64, top(309), "PSHUFLW Shuffle Packed Low Words")  # a title running over two cells
    for x, t in zip((64, 164, 244), ("Opcode", "Op/En", "Description")):
        c.drawString(x, top(322), t)
    for r in range(3):
        for x, t in zip((64, 164, 244), (f"Row{r}", "A", f"Does thing {r}")):
            c.drawString(x, top(343 + 20 * r), t)


def test_a_title_line_set_in_the_header_band_is_not_a_header_label(monkeypatch) -> None:
    pdf, page = page_of(_title_in_the_header_band)
    try:
        ts = [r for r in regions(page, [mbox((60, 300, 420, 390))], "evidence", monkeypatch) if r.type == LayoutRegionType.TABLE]
        assert len(ts) == 1
        assert ts[0].table_grid[0] == ["Opcode", "Op/En", "Description"]
        assert [r[0] for r in ts[0].table_grid[1:]] == ["Row0", "Row1", "Row2"]
    finally:
        pdf.close()


def test_a_header_row_read_as_several_grid_rows_keeps_its_grid_and_drops_no_title() -> None:
    # Row 0 read as a header band plus its first line (row_of [0, 0, ...]): the title check does not apply.
    grid = [["Year", "2012"], ["Total", "2,647"], ["Other", "1"]]
    assert tr.drop_title_line(None, grid, [0, 0, 1], []) == (grid, [])  # type: ignore[arg-type]


def test_notes_is_a_whole_word() -> None:
    assert tr.NOTES.match("NOTE: values") and tr.NOTES.match("Notes: values") and tr.NOTES.match("NOTES")
    assert not tr.NOTES.match("Notebook models")


def test_a_bridging_rule_joins_every_span_it_touches() -> None:
    assert tr._merge([[100.0, 300.0, 340.0], [100.0, 360.0, 400.0], [102.0, 335.0, 365.0]]) == [[100.0, 300.0, 400.0]]
    assert tr._merge([[100.0, 300.0, 340.0], [100.0, 360.0, 400.0]]) == [[100.0, 300.0, 340.0], [100.0, 360.0, 400.0]]


@pytest.mark.parametrize(("other", "rows"), [
    ((500.0, 390.0, 580.0, 430.0), 5), ((60.0, 395.0, 420.0, 430.0), 6),
    ((60.0, 404.0, 420.0, 420.0), 6),  # starts inside the row and holds most of it
    ((60.0, 380.0, 420.0, 403.0), 5),  # reaches only 3 pt into the row
], ids=["beside", "over", "inside_the_row", "past_the_rule"])
def test_only_a_box_over_the_trailing_row_keeps_it_in_the_table(other, rows) -> None:
    # the model box ends above the last row; a box beside it does not keep the row, one over it does
    pdf, page = page_of(lambda c: grid_table(c, 60, 300, XS, ROWS))
    try:
        t = max(page.find_tables(), key=lambda t: t.bbox[3] - t.bbox[1])
        h, v = tr.page_rules(page)
        box = (60.0, 300.0, 420.0, 400.0)
        region, _, why = tr.ruled_table(t, page.extract_words(), v, box, [box, other], h)
        assert region is not None, why
        assert len(region.table_grid) == rows
    finally:
        pdf.close()


def test_a_group_box_never_reuses_a_table_another_box_took() -> None:
    def draw(c) -> None:
        grid_table(c, 60, 300, XS, ROWS[:4])
        grid_table(c, 60, 400, XS, ROWS[:4])

    pdf, page = page_of(draw)
    try:
        exact = (60.0, 300.0, 420.0, 380.0)
        group = (60.0, 300.0, 420.0, 480.0)
        decisions = tr.reconcile(page, page.extract_words(), [group, exact])
        first = [r for d in decisions for r in d.tables if ola._iou(r.bbox, exact) > 0.8]
        assert len(first) == 1
    finally:
        pdf.close()


def test_a_not_table_box_drops_only_the_legacy_tables_it_mostly_covers() -> None:
    from app.modules.parsers.pdf.opencv_layout_analyzer import LayoutRegion

    # the box covers 30 % of the first table (and the table 75 % of the box): the table stays
    beside = LayoutRegion(type=LayoutRegionType.TABLE, bbox=(50, 0, 150, 100), table_grid=[["a", "b"], ["c", "d"]])
    inside = LayoutRegion(type=LayoutRegionType.TABLE, bbox=(41, 2, 79, 98), table_grid=[["e", "f"], ["g", "h"]])
    d = tr.Decision((40, 0, 80, 100), "not_table", not_table="list")
    out, suppressed = tr.apply([beside, inside], [d])
    assert beside in out and inside not in out and suppressed == [(40, 0, 80, 100)]


@pytest.mark.parametrize("ruled_first", [True, False])
def test_a_not_table_box_never_removes_a_ruled_replacement_whatever_the_order(ruled_first: bool) -> None:
    from app.modules.parsers.pdf.opencv_layout_analyzer import LayoutRegion

    old = LayoutRegion(type=LayoutRegionType.TABLE, bbox=(60, 300, 420, 400), table_grid=[["old"]])
    # the ruled table's own bounds reach past its box; a list box below covers 60 % of it and none of the legacy table
    ruled = LayoutRegion(type=LayoutRegionType.TABLE, bbox=(60, 300, 420, 500), table_grid=[["a", "b"], ["c", "d"]])
    ruled_d = tr.Decision((60, 300, 420, 380), "ruled", [ruled])
    list_d = tr.Decision((60, 380, 420, 560), "not_table", not_table="list")
    decisions = [ruled_d, list_d] if ruled_first else [list_d, ruled_d]
    out, suppressed = tr.apply([old], decisions)
    assert out == [ruled] and suppressed == [list_d.box]


def test_a_not_table_box_never_drops_a_table_another_box_accepted() -> None:
    from app.modules.parsers.pdf.opencv_layout_analyzer import LayoutRegion

    # a ruled table reaching past its model box, and a list box over most of it (85 % of the table is in the box)
    legacy = LayoutRegion(type=LayoutRegionType.TABLE, bbox=(0, 0, 130, 100), table_grid=[["a", "b"], ["c", "d"]])
    table = LayoutRegion(type=LayoutRegionType.TABLE, bbox=(0, 0, 130, 100), table_grid=[["a", "b"], ["c", "d"]],
                         from_evidence=True)
    ruled = tr.Decision((0, 0, 100, 100), "ruled", [table])
    a_list = tr.Decision((20, 0, 150, 100), "not_table", not_table="list")
    for decisions in ([ruled, a_list], [a_list, ruled]):
        out, suppressed = tr.apply([legacy], decisions)
        assert out == [table], [d.kind for d in decisions]
        assert suppressed == [(20, 0, 150, 100)]


def test_overlapping_evidence_tables_keep_the_stronger_evidence_whatever_the_order() -> None:
    from app.modules.parsers.pdf.opencv_layout_analyzer import LayoutRegion

    old = LayoutRegion(type=LayoutRegionType.TABLE, bbox=(0, 0, 100, 100), table_grid=[["a", "b"], ["c", "d"]])
    elsewhere = LayoutRegion(type=LayoutRegionType.TABLE, bbox=(0, 250, 100, 330), table_grid=[["e", "f"], ["g", "h"]])
    lattice = LayoutRegion(type=LayoutRegionType.TABLE, bbox=(0, 0, 100, 100), table_grid=[["a", "b"], ["c", "d"]],
                           from_evidence=True)
    # 60 % of the lattice lies in the text tier's table: the same page area (``_boxes_overlap``)
    text = LayoutRegion(type=LayoutRegionType.TABLE, bbox=(0, 40, 100, 350), table_grid=[["x", "y"], ["z", "w"]],
                        from_evidence=True, table_q=0.9)
    ruled = tr.Decision((0, 0, 100, 100), "ruled", [lattice])
    tier = tr.Decision((0, 40, 100, 350), "text_tier", [text])
    for decisions in ([ruled, tier], [tier, ruled]):
        out, _ = tr.apply([old, elsewhere], decisions)
        # the text tier's table loses to the lattice, so it replaces nothing: the legacy table it alone overlaps stays
        assert lattice in out and text not in out and elsewhere in out and old not in out


def test_the_score_of_a_ruled_table_describes_the_published_grid() -> None:
    from app.modules.parsers.pdf import table_quality

    # one band split into three records, and a last row below the model box that is cut
    rows = [["Reg", "Field", "Description"],
            ["ALPHA\nBRAVO\nCHARLIE", "A\nB\nC", "First one\nSecond one\nThird one"],
            ["DELTA", "D", "Fourth one"],
            ["ECHO", "E", "A callout below the box"]]
    pdf, page = page_of(lambda c: grid_table(c, 60, 300, XS, rows, rows_h=[20, 60, 20, 20]))
    try:
        t = max(page.find_tables(), key=lambda t: t.bbox[3] - t.bbox[1])
        h, v = tr.page_rules(page)
        box = (60.0, 300.0, 420.0, 400.0)
        scored: list = []
        real = table_quality.features

        def spy(c: table_quality.Cand, words: list, *a: object, **kw: object) -> dict:
            scored.append((c, words))
            return real(c, words, *a, **kw)

        with patch.object(table_quality, "features", side_effect=spy):
            region, _, why = tr.ruled_table(t, page.extract_words(), v, box, [box], h)
        assert region is not None, why
        assert [r[0] for r in region.table_grid] == ["Reg", "ALPHA", "BRAVO", "CHARLIE", "DELTA"]
        assert region.table_q is not None
        cand, words = scored[-1]
        assert cand.bbox == region.bbox, "scored over the published extent, not the drawn table with the cut row"
        assert not any("ECHO" in str(w["text"]) for w in words)
        assert len(cand.rows) == len(cand.cells) == 3  # the drawn rows kept: header, the split band, DELTA
        assert cand.cells[1][0][2] == "ALPHA\nBRAVO\nCHARLIE"  # a drawn row holds the text of its records
    finally:
        pdf.close()


@pytest.mark.parametrize("gap", [1.5, -3.0], ids=["near", "overlapping"])
def test_a_table_read_by_the_order_of_evidence_is_never_merged_with_a_neighbouring_table(gap: float) -> None:
    accepted = ola.LayoutRegion(type=LayoutRegionType.TABLE, bbox=(60.0, 300.0, 200.0, 400.0), text="a b",
                                table_grid=[["a", "b"], ["c", "d"]], from_evidence=True, table_q=0.9)
    other = ola.LayoutRegion(type=LayoutRegionType.TABLE, bbox=(200.0 + gap, 300.0, 330.0, 400.0), text="e f",
                             table_grid=[["e", "f"], ["g", "h"]])
    for order in ([accepted, other], [other, accepted]):
        out = ola._resolve_overlaps(list(order))
        assert len(out) == 2
        kept = next(r for r in out if r.from_evidence)
        assert kept.table_grid == [["a", "b"], ["c", "d"]] and kept.table_q == 0.9 and kept.bbox == accepted.bbox
    # two legacy tables that close still merge, as before
    legacy = ola.LayoutRegion(type=LayoutRegionType.TABLE, bbox=accepted.bbox, text="a b", table_grid=[["a", "b"], ["c", "d"]])
    assert len(ola._resolve_overlaps([legacy, other])) == 1


def test_a_background_fill_draws_no_rules_but_an_outline_and_a_thin_bar_do() -> None:
    """pdfplumber gives every rectangle four edges; two stacked fills would read as three row rules."""
    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=letter)
    c.setFillGray(0.9)
    c.rect(50, 600, 400, 40, stroke=0, fill=1)  # two stacked full-width fills (top 152-192, 192-232)
    c.rect(50, 560, 400, 40, stroke=0, fill=1)
    c.rect(50, 300, 400, 100, stroke=1, fill=0)  # an outline (top 392-492)
    c.rect(50, 200, 400, 1.5, stroke=0, fill=1)  # a thin filled bar (top ~591)
    c.showPage()
    c.save()
    pdf = pdfplumber.open(BytesIO(buf.getvalue()))
    try:
        hs, vs = tr.page_rules(pdf.pages[0])
        ys = sorted(round(y) for y, _a, _b in hs)
        assert ys == [392, 492, 591]
        assert sorted(round(x) for x, _a, _b in vs) == [50, 450]  # the outline's sides only
    finally:
        pdf.close()


def test_the_score_of_a_ruled_table_leaves_out_the_rows_and_columns_the_trim_drops() -> None:
    from app.modules.parsers.pdf import table_quality

    xs = [60.0, 160.0, 240.0, 330.0, 420.0]
    rows = [["Name", "Value", "", "Meaning"], ["Item1", "10", "", "First"], ["", "", "", ""],
            ["Item2", "20", "", "Second"], ["Item3", "30", "", "Third"]]
    pdf, page = page_of(lambda c: grid_table(c, 60, 300, xs, rows))
    try:
        t = max(page.find_tables(), key=lambda t: t.bbox[3] - t.bbox[1])
        h, v = tr.page_rules(page)
        box = (60.0, 300.0, 420.0, 400.0)
        scored: list = []
        real = table_quality.features

        def spy(c: table_quality.Cand, words: list, *a: object, **kw: object) -> dict:
            scored.append(c)
            return real(c, words, *a, **kw)

        with patch.object(table_quality, "features", side_effect=spy):
            region, _, why = tr.ruled_table(t, page.extract_words(), v, box, [box], h)
        assert region is not None, why
        assert [len(r) for r in region.table_grid] == [3] * 4
        cand = scored[-1]
        assert cand.grid == region.table_grid
        assert cand.ncols == 3 and len(cand.rows) == 4
        assert all(len(r) == 3 for r in cand.cells), "the empty drawn column is not scored"
        assert cand.f is not None and cand.f["empty"] == 0
    finally:
        pdf.close()


def test_rules_beside_the_box_do_not_widen_its_extent() -> None:
    hrules = [(y, 110.0, 380.0) for y in (100.0, 120.0, 140.0, 160.0)] + [(y, 0.0, 50.0) for y in (100.0, 120.0, 140.0, 160.0)]
    extent, ys = tr.extent_by_rules((60.0, 90.0, 420.0, 170.0), [], hrules)
    assert len(ys) == 4
    assert extent[0] == pytest.approx(109.0) and extent[2] == pytest.approx(381.0)


def test_a_group_box_over_two_partial_lattices_makes_no_decision() -> None:
    def partial(c, y0: float) -> None:
        grid_table(c, 60, y0, [60, 160, 240], [["Name", "Value"]] + [[f"Item{i}", f"{i}0"] for i in range(1, 7)], row_h=18)
        c.setFont("Helvetica", 8)
        for i in range(7):
            c.drawString(262, top(y0 + 11 + 18 * i), "Meaning" if i == 0 else f"Meaning of item {i}")

    pdf, page = page_of(lambda c: (partial(c, 300), partial(c, 450)))
    try:
        ds = tr.reconcile(page, page.extract_words(), [(60, 300, 400, 576)])
        assert ds[0].kind == "none" and ds[0].reason == "partial lattice in a group"
        assert not ds[0].tables
    finally:
        pdf.close()


def _legacy_table(bbox: tuple[float, float, float, float], name: str) -> ola.LayoutRegion:
    return ola.LayoutRegion(type=LayoutRegionType.TABLE, bbox=bbox, text=name, table_grid=[[name, "b"], ["c", "d"]])


def _decide_with(monkeypatch, *, ruled_rows: bool, legacy: list, kept: dict) -> tr.Decision:
    """``decide_box`` over a stubbed page: the new candidate scores 0.9; ``kept`` maps a legacy region's text to the
    candidate re-read from it (None: it cannot be re-read), named ``strong`` when it shows a strong defect."""
    from app.modules.parsers.pdf import table_quality, table_tiers

    box = (0.0, 0.0, 300.0, 100.0)
    words = [{"text": t, "x0": x, "x1": x + 20.0, "top": y, "bottom": y + 8.0}
             for y in (10.0, 30.0, 50.0, 70.0) for t, x in (("key", 10.0), ("val", 150.0))]
    hrules = [(y, 0.0, 300.0) for y in (5.0, 25.0, 45.0, 65.0, 85.0)] if ruled_rows else []

    def cand(name: str) -> table_quality.Cand:
        return table_quality.Cand(name, 2, [(0.0, 50.0), (50.0, 100.0)], [[(0.0, 300.0, "x")]] * 2, 2,
                                  [["x", "y"], ["z", "w"]], box)

    qs = {"new": 0.9, "strong": 0.5, "clean": 0.5, "better": 0.95}
    monkeypatch.setattr(table_quality, "features", lambda c, *a, **kw: {"name": c.name})
    monkeypatch.setattr(table_quality, "quality", lambda f: qs[f["name"]])
    monkeypatch.setattr(table_quality, "defects", lambda c, *a, **kw: {"strong": c.name == "strong"})
    monkeypatch.setattr(table_tiers, "ruled_rows", lambda *a, **kw: (cand("new"), ""))
    monkeypatch.setattr(table_tiers, "text_alignment", lambda *a, **kw: [] if ruled_rows else [cand("new")])
    monkeypatch.setattr(tr, "legacy_candidate", lambda page, r, w, h: cand(kept[r.text]) if kept[r.text] else None)
    return tr.decide_box(None, 600.0, 800.0, box, words, [], hrules, [], [box], set(), legacy)


@pytest.mark.parametrize("ruled_rows", [True, False], ids=["tier2", "text_tier"])
def test_every_legacy_table_a_decision_would_replace_is_compared(ruled_rows, monkeypatch) -> None:
    # the closest legacy table could be replaced; a second one under the same extent could not: under tier 2 it
    # scores higher than the new grid, under the text tier it shows no strong defect
    closest = _legacy_table((0.0, 0.0, 300.0, 60.0), "A")
    second = _legacy_table((0.0, 50.0, 300.0, 100.0), "B")
    kept: dict = {"A": "strong", "B": "strong"}
    d = _decide_with(monkeypatch, ruled_rows=ruled_rows, legacy=[closest, second], kept=kept)
    assert d.kind == ("ruled_rows" if ruled_rows else "text_tier"), "both can be replaced"
    kept["B"] = "better" if ruled_rows else "clean"
    d = _decide_with(monkeypatch, ruled_rows=ruled_rows, legacy=[closest, second], kept=kept)
    assert d.kind == "none" and not d.tables, d.reason


def test_tier_2_replaces_a_legacy_grid_that_cannot_be_re_read_and_the_text_tier_keeps_it(monkeypatch) -> None:
    legacy = [_legacy_table((0.0, 0.0, 300.0, 100.0), "A")]
    assert _decide_with(monkeypatch, ruled_rows=True, legacy=legacy, kept={"A": None}).kind == "ruled_rows"
    d = _decide_with(monkeypatch, ruled_rows=False, legacy=legacy, kept={"A": None})
    assert d.kind == "none" and not d.tables


def test_a_page_evidence_failure_is_logged_without_its_text(monkeypatch, caplog) -> None:
    pdf, page = page_of(simple)
    try:
        with caplog.at_level(logging.WARNING), patch.object(tr, "page_rules", side_effect=RuntimeError("Item1 secret cell text")):
            ds = tr.reconcile(page, page.extract_words(), [true_box()])
        assert [d.reason for d in ds] == ["page evidence failed"]
        failure_line(caplog.records, "table_evidence.page_failed", "internal", logging.WARNING,
                     "secret cell text", handler="reconcile")
    finally:
        pdf.close()


def test_a_table_evidence_failure_is_logged_without_its_text(monkeypatch, caplog) -> None:
    pdf, page = page_of(simple)
    try:
        box = [mbox(true_box())]
        legacy = [(r.type, r.bbox, r.text) for r in regions(page, box, "legacy", monkeypatch)]
        with caplog.at_level(logging.WARNING), patch.object(tr, "reconcile", side_effect=RuntimeError("Item1 secret cell text")):
            got = [(r.type, r.bbox, r.text) for r in regions(page, box, "evidence", monkeypatch)]
        assert got == legacy
        failure_line(caplog.records, "table_evidence.failed", "internal", logging.WARNING,
                     "secret cell text", handler="_apply_table_evidence")
    finally:
        pdf.close()


def test_the_shadow_log_has_one_entry_per_box_evidence_decides(monkeypatch, caplog) -> None:
    """A lower-scoring box over the same table is set aside before any decision, in both modes (docs/indexing-service.md)."""
    pdf, page = page_of(simple)
    try:
        b = true_box()
        boxes = [mbox(b), ((b[0] / W, (b[1] + 4) / H, b[2] / W, (b[3] + 4) / H), 0.6)]
        with caplog.at_level(logging.INFO, logger=ola.logger.name):
            regions(page, boxes, "shadow", monkeypatch)
        logged = [r.args[0] for r in caplog.records if r.getMessage().startswith("table evidence (shadow)")]
        assert len(logged) == 1 and len(logged[0]) == 1
    finally:
        pdf.close()


def _outline(c: canvas.Canvas, x: float, y: float, w: float, h: float, *, stroke: int, fill: int) -> None:
    """A rectangle drawn as a path with an extra vertex on its lower side: pdfplumber reads it as a curve, not a
    rect."""
    p = c.beginPath()
    p.moveTo(x, y)
    p.lineTo(x + w / 2, y)
    p.lineTo(x + w, y)
    p.lineTo(x + w, y + h)
    p.lineTo(x, y + h)
    p.close()
    c.drawPath(p, stroke=stroke, fill=fill)


def _tiles(c: canvas.Canvas, as_curves: bool = False) -> None:
    """Four touching background fills, 150 x 100 pt, no stroke, one word in each: no rule anywhere."""
    for i, (x, y) in enumerate([(100, 500), (250, 500), (100, 400), (250, 400)]):
        c.setFillGray(0.85)
        if as_curves:
            _outline(c, x, y, 150, 100, stroke=0, fill=1)
        else:
            c.rect(x, y, 150, 100, stroke=0, fill=1)
        c.setFillGray(0)
        c.setFont("Helvetica", 10)
        c.drawString(x + 60, y + 45, f"Tile{i}")


@pytest.mark.parametrize("as_curves", [False, True], ids=["rects", "curves"])
def test_touching_background_fills_are_no_ruled_table(as_curves) -> None:
    pdf, page = page_of(lambda c: _tiles(c, as_curves))
    try:
        assert len(page.curves if as_curves else page.rects) == 4
        (lattice,) = page.find_tables()  # the default finder reads the fills' outlines as a 2 x 2 lattice
        assert len(lattice.rows) == 2
        assert tr.drawn_lattices(page, *tr.page_rules(page)) == []
        (d,) = tr.reconcile(page, page.extract_words(), [(100.0, top(600), 400.0, top(400))])
        assert d.kind != "ruled" and not d.tables
    finally:
        pdf.close()


def test_a_grid_of_strokes_or_of_thin_filled_bars_is_a_drawn_lattice() -> None:
    def bars(c: canvas.Canvas) -> None:
        c.setFillGray(0)
        for y in (300, 320, 340, 360):
            c.rect(60, top(y) - 0.5, 360, 1.0, stroke=0, fill=1)
        for x in XS:
            c.rect(x - 0.5, top(360), 1.0, 60, stroke=0, fill=1)
        c.setFont("Helvetica", 8)
        for r in range(3):
            for k in range(3):
                c.drawString(XS[k] + 4, top(300 + 20 * r + 11), f"r{r}c{k}")

    def curve_strokes(c: canvas.Canvas) -> None:
        for r in range(3):
            for k in range(len(XS) - 1):
                _outline(c, XS[k], top(300 + 20 * (r + 1)), XS[k + 1] - XS[k], 20, stroke=1, fill=0)
        c.setFont("Helvetica", 8)
        for r in range(3):
            for k in range(len(XS) - 1):
                c.drawString(XS[k] + 4, top(300 + 20 * r + 11), f"r{r}c{k}")

    def curve_bars(c: canvas.Canvas) -> None:
        c.setFillGray(0)
        for y in (300, 320, 340, 360):
            _outline(c, 60, top(y) - 0.5, 360, 1.0, stroke=0, fill=1)
        for x in XS:
            _outline(c, x - 0.5, top(360), 1.0, 60, stroke=0, fill=1)
        c.setFont("Helvetica", 8)
        for r in range(3):
            for k in range(3):
                c.drawString(XS[k] + 4, top(300 + 20 * r + 11), f"r{r}c{k}")

    for draw, n_rows in ((simple, len(ROWS)), (bars, 3), (curve_strokes, 3), (curve_bars, 3)):
        pdf, page = page_of(draw)
        try:
            (lattice,) = tr.drawn_lattices(page, *tr.page_rules(page))
            assert len(lattice.rows) == n_rows and len(lattice.rows[0].cells) == len(XS) - 1
            assert lattice.bbox == pytest.approx(page.find_tables()[0].bbox, abs=1.0)
        finally:
            pdf.close()


def test_a_fill_beside_a_ruled_grid_does_not_join_its_lattice(monkeypatch) -> None:
    def fill_beside(c: canvas.Canvas) -> None:
        grid_table(c, 60, 300, XS, ROWS)
        c.setFillGray(0.85)
        c.rect(420, top(340), 80, 40, stroke=0, fill=1)

    pdf, page = page_of(fill_beside)
    try:
        assert page.find_tables()[0].bbox[2] == pytest.approx(500.0)  # the default finder joins the fill to the grid
        (lattice,) = tr.drawn_lattices(page, *tr.page_rules(page))
        assert lattice.bbox == pytest.approx((60.0, 300.0, 420.0, 300.0 + 20 * len(ROWS)), abs=1.0)
        (t,) = tables(regions(page, [mbox(true_box())], "evidence", monkeypatch))
        assert t.from_evidence and t.table_grid == ROWS
    finally:
        pdf.close()


@pytest.mark.parametrize("scores", [(0.9, 0.8, 0.7), (0.7, 0.9, 0.8)])
def test_near_duplicate_model_boxes_keep_one_box_for_the_evidence_path(scores, monkeypatch) -> None:
    """heron has no NMS: one table reported three times, each copy at least 0.9 inside the other two."""
    monkeypatch.setenv(tr.ENV_MODE, "evidence")
    copies = [(100.0, 100.0, 400.0, 300.0), (101.0, 100.0, 400.0, 301.0), (100.0, 101.0, 401.0, 300.0)]
    pdf, page = page_of(lambda c: c.drawString(60, top(60), "page"))
    try:
        seen: list[list] = []
        with patch.object(tr, "reconcile", side_effect=lambda _p, _w, kept, _l: seen.append(kept) or []):
            ola._apply_table_evidence(page, W, H, [], [], [(mbox(b)[0], s) for b, s in zip(copies, scores)])
        (kept,) = seen
        assert len(kept) == 1
        best = copies[scores.index(max(scores))]
        assert kept[0] == pytest.approx(best)
    finally:
        pdf.close()


def test_a_group_box_is_dropped_and_its_tables_and_copies_stay() -> None:
    group = (60.0, 100.0, 500.0, 400.0)
    a, b = (60.0, 100.0, 500.0, 240.0), (60.0, 260.0, 500.0, 400.0)
    copy = (61.0, 100.0, 500.0, 241.0)
    assert ola._without_group_boxes([group, a, b], lambda x: x) == [a, b]
    assert ola._without_group_boxes([group, (60.0, 100.0, 501.0, 401.0), a, b], lambda x: x) == [a, b]
    assert ola._without_group_boxes([a, copy], lambda x: x) == [a, copy]  # deduplicated later, by score


def test_a_group_box_is_dropped_when_one_of_its_tables_fills_most_of_it() -> None:
    """The upper table covers 91.7% of the group, so the group lies 0.9 inside it too; the lower table, apart from the
    upper one, still makes the box a group of two tables."""
    group = (60.0, 100.0, 500.0, 700.0)
    upper, lower = (60.0, 100.0, 500.0, 650.0), (60.0, 665.0, 500.0, 700.0)
    assert ola._without_group_boxes([group, upper, lower], lambda x: x) == [upper, lower]
    upper_copy = (61.0, 100.0, 500.0, 651.0)
    assert ola._without_group_boxes([group, upper, upper_copy, lower], lambda x: x) == [upper, upper_copy, lower]
