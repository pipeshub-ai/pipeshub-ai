"""Each table row parsed by the pdfplumber route cites a box around that row, not the whole table.

Found on a 1,208-page CPU manual: clicking the citation of one register row highlighted its whole
table, often most of the page, because every TABLE_ROW block carried the table region's box.
"""

from __future__ import annotations

import io
import logging

import pdfplumber
import pytest
from reportlab.pdfgen import canvas

from app.modules.parsers.pdf.opencv_layout_analyzer import (
    LayoutRegion,
    LayoutRegionType,
    _detect_tables,
    _grid_and_spans_by_projection,
    _known_row_spans,
    _merge_regions,
    _merge_table_currency_columns,
    _reextract_grid_and_spans,
    _reextract_region_payload,
    _remember_row_spans,
    _trim_with_spans,
)
from app.modules.parsers.pdf.pdfplumber_opencv_processor import (
    ParsedPageData,
    PDFPlumberOpenCVProcessor,
)
from app.utils.table_enrichment import TableEnrichmentResult

PAGE_W, PAGE_H = 595.0, 842.0
COLS = (72.0, 200.0, 330.0, 460.0)
ROW_TOPS = (100.0, 120.0, 140.0, 160.0, 180.0)  # four rows, ruled top and bottom


def _ruled_table_pdf(cells: list[tuple[str, str, str]], below: str = "", above: str = "") -> bytes:
    """A fully ruled 4-row, 3-column table; ``cells[i]`` is row i's text; ``below`` sits under the last
    rule and ``above`` over the first one."""
    out = io.BytesIO()
    c = canvas.Canvas(out, pagesize=(PAGE_W, PAGE_H))
    c.setFont("Helvetica", 9)
    c.setLineWidth(0.5)
    for top in ROW_TOPS:
        c.line(COLS[0], PAGE_H - top, COLS[-1], PAGE_H - top)
    for x in COLS:
        c.line(x, PAGE_H - ROW_TOPS[0], x, PAGE_H - ROW_TOPS[-1])
    for top, row in zip(ROW_TOPS, cells):
        for x, text in zip(COLS, row):
            if text:
                c.drawString(x + 4, PAGE_H - top - 14, text)
    if below:
        c.drawString(COLS[0] + 4, PAGE_H - ROW_TOPS[-1] - 9, below)
    if above:
        c.drawString(COLS[0] + 4, PAGE_H - ROW_TOPS[0] + 4, above)
    c.save()
    return out.getvalue()


def _page(pdf: bytes) -> "pdfplumber.page.Page":
    return pdfplumber.open(io.BytesIO(pdf)).pages[0]


def _assert_spans_hold_their_rows(spans: list[tuple[float, float]], tops: tuple[float, ...]) -> None:
    assert len(spans) == len(tops)
    for (top, bottom), row_top in zip(spans, tops):
        assert top == pytest.approx(row_top, abs=1.0)
        assert bottom == pytest.approx(row_top + 20.0, abs=1.0)


class TestGridBuildersKeepRowSpans:
    def test_ruled_table_rows_carry_their_own_spans(self) -> None:
        page = _page(_ruled_table_pdf([
            ("Register", "Offset", "Reset"), ("CR0", "0x00", "0"), ("CR2", "0x08", "0"), ("CR3", "0x0C", "1"),
        ]))
        (table,) = [r for r in _detect_tables(page, PAGE_W, PAGE_H, page.extract_words()) if r.table_grid]
        assert table.table_grid[1][0] == "CR0"
        _assert_spans_hold_their_rows(table.table_row_spans, ROW_TOPS[:4])

    def test_an_empty_row_and_column_dropped_take_their_spans_with_them(self) -> None:
        page = _page(_ruled_table_pdf([
            ("Register", "", "Reset"), ("CR0", "", "0"), ("", "", ""), ("CR3", "", "1"),
        ]))
        (table,) = [r for r in _detect_tables(page, PAGE_W, PAGE_H, page.extract_words()) if r.table_grid]
        assert table.table_grid == [["Register", "Reset"], ["CR0", "0"], ["CR3", "1"]]
        _assert_spans_hold_their_rows(table.table_row_spans, (ROW_TOPS[0], ROW_TOPS[1], ROW_TOPS[3]))

    def test_reextracted_grid_keeps_row_spans(self) -> None:
        page = _page(_ruled_table_pdf([("A", "B", "C"), ("1", "2", "3"), ("4", "5", "6"), ("7", "8", "9")]))
        grid, spans = _reextract_grid_and_spans(page, (COLS[0], ROW_TOPS[0], COLS[-1], ROW_TOPS[-1]), PAGE_W, PAGE_H)
        assert grid[3] == ["7", "8", "9"]
        _assert_spans_hold_their_rows(spans, ROW_TOPS[:4])

    def test_a_word_outside_every_cell_stretches_the_row_it_joins(self) -> None:
        # The region reaches above the first rule; the caption line there is the table's and joins
        # the header row's text, so the header row's box must reach it too.
        page = _page(_ruled_table_pdf([("A", "B", "C"), ("1", "2", "3"), ("4", "5", "6"), ("7", "8", "9")], above="Caption"))
        grid, spans = _reextract_grid_and_spans(page, (COLS[0], ROW_TOPS[0] - 20.0, COLS[-1], ROW_TOPS[-1]), PAGE_W, PAGE_H)
        first = next(i for i, row in enumerate(grid) if any("Caption" in (c or "") for c in row))
        assert spans[first][0] < ROW_TOPS[0] - 5.0
        assert spans[-1] == pytest.approx((ROW_TOPS[3], ROW_TOPS[4]), abs=1.0)

    def test_a_word_below_the_ruled_grid_is_left_out_and_does_not_stretch_the_last_row(self) -> None:
        # A note under the last rule is not the table's text: it stays text, so no row's box reaches it.
        page = _page(_ruled_table_pdf([("A", "B", "C"), ("1", "2", "3"), ("4", "5", "6"), ("7", "8", "9")], below="continued"))
        grid, spans = _reextract_grid_and_spans(page, (COLS[0], ROW_TOPS[0], COLS[-1], ROW_TOPS[-1] + 20.0), PAGE_W, PAGE_H)
        assert not any("continued" in (c or "") for row in grid for c in row)
        assert spans[-1] == pytest.approx((ROW_TOPS[3], ROW_TOPS[4]), abs=1.0)
        assert spans[0] == pytest.approx((ROW_TOPS[0], ROW_TOPS[1]), abs=1.0)

    def test_projection_rows_span_their_words(self) -> None:
        def word(text: str, x0: float, top: float) -> dict[str, object]:
            return {"text": text, "x0": x0, "x1": x0 + 30, "top": top, "bottom": top + 9}

        grid, spans = _grid_and_spans_by_projection([
            word("Name", 72, 100), word("Value", 200, 101), word("a", 72, 120), word("1", 200, 120),
        ])
        assert grid == [["Name", "Value"], ["a", "1"]]
        assert spans == [(100, 110), (120, 129)]

    def test_a_reextracted_merged_table_gets_the_new_grid_spans(self) -> None:
        page = _page(_ruled_table_pdf([("A", "B", "C"), ("1", "2", "3"), ("4", "5", "6"), ("7", "8", "9")]))
        bbox = (COLS[0], ROW_TOPS[0], COLS[-1], ROW_TOPS[-1])
        table = LayoutRegion(type=LayoutRegionType.TABLE, bbox=bbox, table_grid=[["x"]], table_row_spans=[(0.0, 1.0)])
        merged = _merge_regions(table, LayoutRegion(type=LayoutRegionType.TEXT, bbox=bbox, text="note"))
        assert merged.table_row_spans == [(0.0, 1.0)]
        out = _reextract_region_payload(merged, page, page.extract_words(), PAGE_W, PAGE_H)
        assert len(out.table_grid) == 4
        _assert_spans_hold_their_rows(out.table_row_spans, ROW_TOPS[:4])


class TestSpansKeptInStep:
    def test_trim_keeps_the_spans_of_kept_rows(self) -> None:
        grid = [["A", None, "B"], ["", None, " "], ["1", None, "2"]]
        assert _trim_with_spans(grid, [(0, 1), (1, 2), (2, 3)]) == ([["A", "B"], ["1", "2"]], [(0, 1), (2, 3)])

    def test_trim_drops_spans_that_do_not_match_the_grid(self) -> None:
        assert _trim_with_spans([["A"], ["1"]], [(0, 1)]) == ([["A"], ["1"]], None)
        assert _trim_with_spans([["A"], ["1"]], None) == ([["A"], ["1"]], None)

    def test_reused_rows_keep_their_spans_and_rebuilt_rows_lose_them(self) -> None:
        a, b, c = ["a"], ["b"], ["c"]
        known: dict = {}
        _remember_row_spans(known, [a, b, c], [(0, 1), (1, 2), (2, 3)])
        # Stacked candidates and split pieces reuse the row lists.
        assert _known_row_spans(known, [c, a]) == [(2, 3), (0, 1)]
        assert _known_row_spans(known, [a, ["b"]]) is None
        assert _known_row_spans(known, []) is None

    def test_merging_currency_columns_keeps_one_span_per_row(self) -> None:
        region = LayoutRegion(
            type=LayoutRegionType.TABLE, bbox=(0, 0, 100, 30),
            table_grid=[["Item", "", "2022"], ["Cash", "$", "100"], ["Debt", "$", "200"]],
            table_row_spans=[(0, 10), (10, 20), (20, 30)],
        )
        _merge_table_currency_columns(region)
        assert region.table_grid == [["Item", "2022"], ["Cash", "$ 100"], ["Debt", "$ 200"]]
        assert region.table_row_spans == [(0, 10), (10, 20), (20, 30)]


def _boxes(blocks) -> list[tuple[float, float]]:
    """(top, bottom) of each block's citation, in page points."""
    return [
        (b.citation_metadata.bounding_boxes[0].y * PAGE_H, b.citation_metadata.bounding_boxes[2].y * PAGE_H)
        for b in blocks
    ]


class TestRowCitations:
    BBOX = (72.0, 100.0, 460.0, 180.0)
    GRID = [["Register", "Reset"], ["CR0", "0"], ["CR2", "0"], ["CR3", "1"]]
    SPANS = [(100.0, 120.0), (120.0, 140.0), (140.0, 160.0), (160.0, 180.0)]

    async def _rows(self, spans, *, enrichment=None, skip=False) -> tuple[list, object]:
        proc = PDFPlumberOpenCVProcessor(logger=logging.getLogger(__name__), config=None)
        region = LayoutRegion(type=LayoutRegionType.TABLE, bbox=self.BBOX, table_grid=self.GRID, table_row_spans=spans)
        page = ParsedPageData(page_number=7, width=PAGE_W, height=PAGE_H, regions=[region])
        blocks: list = []
        groups: list = []
        await proc._build_table_group(region, page, blocks, groups, skip_llm_enrichment=skip, enrichment=enrichment)
        return blocks, groups[0]

    async def test_rows_after_the_header_cite_their_own_row(self) -> None:
        enrichment = TableEnrichmentResult(header_row_count=1, descriptions=["CR0 resets to 0", "", "CR3 resets to 1"])
        blocks, group = await self._rows(self.SPANS, enrichment=enrichment)
        # The empty description builds no block; the next row still maps to grid row 3.
        assert [b.data["row_number"] for b in blocks] == [1, 3]
        assert _boxes(blocks) == [pytest.approx(self.SPANS[1]), pytest.approx(self.SPANS[3])]
        for b in blocks:
            box = b.citation_metadata.bounding_boxes
            assert b.citation_metadata.page_number == 7
            assert (box[0].x * PAGE_W, box[1].x * PAGE_W) == pytest.approx((72.0, 460.0))
        assert _boxes([group]) == [pytest.approx((100.0, 180.0))]

    async def test_without_a_header_row_every_row_maps_from_row_zero(self) -> None:
        enrichment = TableEnrichmentResult(header_row_count=0, descriptions=["h", "a", "b", "c"])
        blocks, _ = await self._rows(self.SPANS, enrichment=enrichment)
        assert _boxes(blocks) == [pytest.approx(s) for s in self.SPANS]

    async def test_plain_rows_without_llm_skip_the_first_grid_row(self) -> None:
        blocks, _ = await self._rows(self.SPANS, skip=True)
        assert _boxes(blocks) == [pytest.approx(s) for s in self.SPANS[1:]]

    @pytest.mark.parametrize("spans", [None, SPANS[:3]], ids=["unknown", "count-mismatch"])
    async def test_rows_cite_the_table_when_spans_are_unusable(self, spans) -> None:
        blocks, _ = await self._rows(spans, skip=True)
        assert _boxes(blocks) == [pytest.approx((100.0, 180.0))] * 3

    async def test_a_row_outside_the_table_cites_the_table(self) -> None:
        spans = [*self.SPANS[:3], (300.0, 320.0)]
        blocks, _ = await self._rows(spans, skip=True)
        assert _boxes(blocks) == [pytest.approx(self.SPANS[1]), pytest.approx(self.SPANS[2]), pytest.approx((100.0, 180.0))]
