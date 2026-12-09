"""Register diagrams parsed as table grids get row text that pairs each field with its printed bit labels.

Found on the RISC-V Privileged manual (Figure 8, mstatus for RV64): the bit-number row and the field-name
row were described separately, so the answering model guessed where MDT sits (bit 42 once, bit 43 four times).
"""

from __future__ import annotations

import logging

import pytest

from app.modules.parsers.pdf.opencv_layout_analyzer import (
    LayoutRegion,
    LayoutRegionType,
)
from app.modules.parsers.pdf.pdfplumber_opencv_processor import (
    ParsedPageData,
    PDFPlumberOpenCVProcessor,
)
from app.utils.register_diagram import apply_register_pairs, pair_text, register_pairs
from app.utils.table_enrichment import TableEnrichmentResult

RV64_LABELS = ["47 43", "42", "41", "40", "39", "38", "37", "36", "35", "34", "33", "32"]
RV64_NAMES = ["WPRI", "MDT", "MPELP", "WPRI", "MPV", "GVA", "MBE", "SBE", "SXL[1:0]", "", "UXL[1:0]", ""]
LOW_LABELS = ["15", "11 10", "9", "8", "", "7", "6", "5", "4 3", "0"]
LOW_NAMES = ["WPRI", "MDT", "MPELP", "WPRI", "", "MPV", "GVA", "MBE", "SBE", "WPRI"]


class TestPairText:
    def test_rv64_upper_half(self) -> None:
        assert pair_text(RV64_LABELS, RV64_NAMES) == (
            "WPRI: bits 47:43; MDT: bit 42; MPELP: bit 41; WPRI: bit 40; MPV: bit 39; GVA: bit 38; "
            "MBE: bit 37; SBE: bit 36; SXL[1:0]: bits 35:34; UXL[1:0]: bits 33:32"
        )

    def test_an_edge_label_over_the_next_field_closes_the_field_before(self) -> None:
        # "11 10" sits over MDT, but 11 closes WPRI 15:11; reading it as MDT 11:10 was the stored mistake.
        assert pair_text(LOW_LABELS, LOW_NAMES) == (
            "WPRI: bits 15:11; MDT: bit 10; MPELP: bit 9; WPRI: bit 8; MPV: bit 7; GVA: bit 6; "
            "MBE: bit 5; SBE: bit 4; WPRI: bits 3:0"
        )

    def test_simple_8_bit_register(self) -> None:
        assert pair_text([str(b) for b in range(7, -1, -1)], ["EN", "IE", "RSV", "RSV", "M3", "M2", "M1", "M0"]) == (
            "EN: bit 7; IE: bit 6; RSV: bit 5; RSV: bit 4; M3: bit 3; M2: bit 2; M1: bit 1; M0: bit 0"
        )

    def test_two_field_register_with_range_labels(self) -> None:
        assert pair_text(["31 16", "15 0"], ["HIGH", "LOW"]) == "HIGH: bits 31:16; LOW: bits 15:0"

    def test_name_merged_into_the_first_label_cell(self) -> None:
        assert pair_text(["63 62\nSD", "48"], ["", "WPRI"]) == "SD: bit 63; WPRI: bits 62:48"

    def test_labels_split_across_lines_and_whitespace(self) -> None:
        assert pair_text([" 15\n8 ", "7  0"], ["HI", "LO"]) == "HI: bits 15:8; LO: bits 7:0"

    def test_docling_repeated_spanning_cells_count_once(self) -> None:
        assert pair_text(["15 8", "15 8", "7 0", "7 0"], ["HI", "HI", "LO", "LO"]) == "HI: bits 15:8; LO: bits 7:0"


class TestNotARegisterDiagram:
    @pytest.mark.parametrize(
        ("top", "below"),
        [
            # CSR address table
            (["Number", "Privilege", "Name", "Description"], ["0x300", "MRW", "mstatus", "Machine status register"]),
            (["0x300", "MRW", "mstatus", "Machine status"], ["0x301", "MRW", "misa", "ISA and extensions"]),
            (["768", "MRW", "mstatus"], ["769", "MRW", "misa"]),
            # numeric data tables
            (["24", "16", "8", "0"], ["12", "9", "4", "1"]),
            (["10", "8", "6", "4"], ["3.5", "2.1", "1.0", "0.2"]),
            (["2024", "2023", "2022"], ["Revenue up", "Flat", "Down"]),
            # a numeric first column
            (["1", "Reset", "Clears the register"], ["2", "Enable", "Starts the timer"]),
            # a rating scale: too narrow, and does not end on a byte boundary
            (["5", "4", "3", "2", "1"], ["Excellent", "Good", "Fair", "Poor", "Bad"]),
            (["4", "3", "2", "1", "0"], ["Excellent", "Good", "Fair", "Poor", "Bad"]),
            # increasing numbers
            (["0", "1", "2", "3", "4", "5", "6", "7"], list("ABCDEFGH")),
            # one label cell only
            (["7 0"], ["DATA"]),
            # names that are mostly numbers
            (["15 8", "7 0"], ["0", "1"]),
            # labels that cannot cover the fields contiguously
            (["15", "7"], ["A", "B"]),
        ],
    )
    def test_rejected(self, top: list[str], below: list[str]) -> None:
        assert pair_text(top, below) is None


class TestRegisterPairs:
    def test_grid_with_two_pairs(self) -> None:
        grid = [RV64_LABELS, RV64_NAMES, LOW_LABELS, LOW_NAMES]
        pairs = register_pairs(grid)
        assert sorted(pairs) == [1, 3]
        assert pairs[1][0] == 0 and pairs[3][0] == 2
        assert "MDT: bit 42" in pairs[1][1]

    def test_ordinary_table_has_none(self) -> None:
        assert register_pairs([["Register", "Offset"], ["CR0", "0x00"], ["CR2", "0x08"]]) == {}

    def test_apply_folds_each_pair_into_one_row(self) -> None:
        grid = [["Field", "Bits"], RV64_LABELS, RV64_NAMES]
        pairs = register_pairs(grid)
        texts = apply_register_pairs(["header", "Lists bit indices", "Maps fields"], 0, pairs)
        assert texts[0] == "header"
        assert texts[1] == ""
        assert texts[2] == pairs[2][1]
        assert apply_register_pairs(texts, 0, pairs) == texts

    def test_apply_leaves_other_tables_alone(self) -> None:
        assert apply_register_pairs(["a", "", "c"], 1, {}) == ["a", "", "c"]


async def test_pdfplumber_table_rows_store_the_pairing() -> None:
    page_w, page_h = 595.0, 842.0
    spans = [(100.0, 120.0), (120.0, 140.0), (140.0, 160.0), (160.0, 180.0)]
    grid = [RV64_LABELS, RV64_NAMES, LOW_LABELS, LOW_NAMES]
    region = LayoutRegion(type=LayoutRegionType.TABLE, bbox=(72.0, 100.0, 460.0, 180.0), table_grid=grid, table_row_spans=spans)
    page = ParsedPageData(page_number=39, width=page_w, height=page_h, regions=[region])
    enrichment = TableEnrichmentResult(
        header_row_count=0,
        descriptions=["Lists the bit indices 47-43 to 32", "Maps the register fields", "Lists 15 to 0", "MDT at bits 11-10"],
    )
    blocks: list = []
    groups: list = []
    proc = PDFPlumberOpenCVProcessor(logger=logging.getLogger(__name__), config=None)
    await proc._build_table_group(region, page, blocks, groups, enrichment=enrichment)

    assert [b.data["row_number"] for b in blocks] == [2, 4]
    first, second = (b.data["row_natural_language_text"] for b in blocks)
    # The per-row descriptions are dropped: "MDT at bits 11-10" would contradict the pairing.
    assert first == pair_text(RV64_LABELS, RV64_NAMES)
    assert second == pair_text(LOW_LABELS, LOW_NAMES)
    assert "MDT: bit 10" in second and "11-10" not in second
    # Each pair cites the box over both of its rows.
    boxes = [(b.citation_metadata.bounding_boxes[0].y * page_h, b.citation_metadata.bounding_boxes[2].y * page_h) for b in blocks]
    assert boxes == [pytest.approx((100.0, 140.0)), pytest.approx((140.0, 180.0))]


async def test_pdfplumber_plain_rows_without_llm_store_the_pairing() -> None:
    # Two bands: without the pairing the plain path keys the lower names with the first label row ("42: MDT").
    grid = [RV64_LABELS, RV64_NAMES, LOW_LABELS, LOW_NAMES]
    region = LayoutRegion(type=LayoutRegionType.TABLE, bbox=(72.0, 100.0, 460.0, 180.0), table_grid=grid)
    page = ParsedPageData(page_number=39, width=595.0, height=842.0, regions=[region])
    blocks: list = []
    proc = PDFPlumberOpenCVProcessor(logger=logging.getLogger(__name__), config=None)
    await proc._build_table_group(region, page, blocks, [], skip_llm_enrichment=True)
    texts = [b.data["row_natural_language_text"] for b in blocks]
    assert texts == [pair_text(RV64_LABELS, RV64_NAMES), pair_text(LOW_LABELS, LOW_NAMES)]
    assert texts[1] == "WPRI: bits 15:11; MDT: bit 10; MPELP: bit 9; WPRI: bit 8; MPV: bit 7; GVA: bit 6; MBE: bit 5; SBE: bit 4; WPRI: bits 3:0"


def test_a_cell_holding_two_field_names_is_not_paired() -> None:
    # Privileged manual, hstatus (page 159): the grid merged VTVM and WPRI under "20 19".
    assert pair_text(
        ["31", "23", "22", "21", "20 19", "18", "17", "16"],
        ["WPRI", "", "VTSR", "VTW", "VTVM WPRI", "", "VGEIN", ""],
    ) is None


def test_a_field_spanning_more_than_two_labels_is_not_paired() -> None:
    # pdfplumber leaves a span's continuation cells empty, so WIDE owns 15, 14 and 13.
    assert pair_text(["15", "14", "13", "12", "11", "10", "9", "8"], ["WIDE", "", "", "MED", "", "A", "B", "C"]) is None


def test_fields_spanning_two_labels_each_still_pair() -> None:
    assert pair_text(["15", "14", "13", "12", "11", "10", "9", "8"], ["SXL", "", "UXL", "", "MBE", "", "SBE", ""]) == (
        "SXL: bits 15:14; UXL: bits 13:12; MBE: bits 11:10; SBE: bits 9:8"
    )


def test_a_label_alone_in_its_cell_stays_with_its_field() -> None:
    # B spans 13 and 12 (its continuation cell is empty); the only full reading moves 13 onto A.
    assert pair_text(["15", "13", "12", "11", "10", "9", "8"], ["A", "B", "", "C", "D", "E", "F"]) is None
