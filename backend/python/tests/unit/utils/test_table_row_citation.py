"""A Docling table row is cited with a box around its own cells, not the whole table's box."""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.models.blocks import BlockType, CitationMetadata, Point
from app.utils.converters.docling_doc_to_blocks import (
    DOCLING_REF_NODE,
    DoclingDocToBlocksConverter,
    table_row_citation,
)
from app.utils.table_enrichment import TableEnrichmentResult

PAGE_W, PAGE_H = 600.0, 800.0
TABLE_BOX = [Point(x=0.1, y=0.1), Point(x=0.9, y=0.1), Point(x=0.9, y=0.9), Point(x=0.1, y=0.9)]


def _cell(text: str, left: float, top: float, right: float, bottom: float, origin: str = "TOPLEFT", row_span: int = 1) -> dict:
    return {"text": text, "row_span": row_span, "bbox": {"l": left, "t": top, "r": right, "b": bottom, "coord_origin": origin}}


def _table_citation() -> CitationMetadata:
    return CitationMetadata(page_number=3, bounding_boxes=TABLE_BOX)


def _ys(citation: CitationMetadata) -> list[float]:
    return sorted({round(p.y, 4) for p in citation.bounding_boxes})


def _xs(citation: CitationMetadata) -> list[float]:
    return sorted({round(p.x, 4) for p in citation.bounding_boxes})


def test_row_box_is_the_union_of_its_cells_top_left_origin() -> None:
    row = [_cell("0xFB0", 60, 200, 150, 220), _cell("mtopi", 160, 198, 400, 222)]
    c = table_row_citation(_table_citation(), row, PAGE_W, PAGE_H)
    assert c.page_number == 3
    assert _xs(c) == [round(60 / PAGE_W, 4), round(400 / PAGE_W, 4)]
    assert _ys(c) == [round(198 / PAGE_H, 4), round(222 / PAGE_H, 4)]


def test_row_box_bottom_left_origin_is_flipped_to_the_page() -> None:
    # In PDF coordinates (origin bottom-left) a row near the top of the page has large y values.
    row = [_cell("a", 60, 600, 150, 580, origin="BOTTOMLEFT"), _cell("b", 160, 602, 400, 578, origin="BOTTOMLEFT")]
    c = table_row_citation(_table_citation(), row, PAGE_W, PAGE_H)
    assert _ys(c) == [round((PAGE_H - 602) / PAGE_H, 4), round((PAGE_H - 578) / PAGE_H, 4)]


def test_cell_merged_down_several_rows_does_not_stretch_the_row() -> None:
    row = [_cell("group", 20, 100, 55, 400, row_span=5), _cell("x", 60, 200, 150, 220)]
    c = table_row_citation(_table_citation(), row, PAGE_W, PAGE_H)
    assert _ys(c) == [round(200 / PAGE_H, 4), round(220 / PAGE_H, 4)]


@pytest.mark.parametrize(
    "row,w,h",
    [
        ([{"text": "no box"}], PAGE_W, PAGE_H),  # cells without a position
        ([_cell("only merged", 20, 100, 55, 400, row_span=3)], PAGE_W, PAGE_H),
        (None, PAGE_W, PAGE_H),  # grid shorter than the descriptions
        ([_cell("x", 60, 200, 150, 220)], 0, PAGE_H),  # page size unknown
        ([_cell("x", 60, 200, 150, 220, origin="TOPLEFT"), _cell("y", 1, 1, 2, 2, origin="BOTTOMLEFT")], PAGE_W, PAGE_H),
    ],
)
def test_falls_back_to_the_table_citation(row: list | None, w: float, h: float) -> None:
    table = _table_citation()
    assert table_row_citation(table, row, w, h) is table


def test_row_reaching_outside_the_table_cites_the_table() -> None:
    # The table box spans x 0.1..0.9; this row's cells reach x = 590/600, past it.
    row = [_cell("a", 60, 200, 150, 220), _cell("b", 160, 200, 590, 220)]
    table = _table_citation()
    assert table_row_citation(table, row, PAGE_W, PAGE_H) is table


def test_no_table_citation_stays_none() -> None:
    assert table_row_citation(None, [_cell("x", 1, 1, 2, 2)], PAGE_W, PAGE_H) is None


@pytest.mark.asyncio
async def test_converted_rows_each_get_their_own_box() -> None:
    header = [_cell("Number", 60, 100, 150, 120), _cell("Name", 160, 100, 400, 120)]
    row1 = [_cell("0xFB0", 60, 130, 150, 150), _cell("mtopi", 160, 130, 400, 150)]
    row2 = [_cell("0x300", 60, 160, 150, 180), _cell("mstatus", 160, 160, 400, 180)]
    doc_dict = {
        "body": {"children": [{DOCLING_REF_NODE: "#/tables/0"}]},
        "tables": [{
            "self_ref": "#/tables/0", "name": "CSRs",
            "data": {"table_cells": header + row1 + row2, "grid": [header, row1, row2], "num_rows": 3, "num_cols": 2},
            "prov": [{"page_no": 3, "bbox": {"l": 50, "t": 90, "r": 410, "b": 190, "coord_origin": "TOPLEFT"}}],
            "captions": [], "footnotes": [],
        }],
        "texts": [],
        "pages": {"3": {"size": {"width": PAGE_W, "height": PAGE_H}}},
    }
    doc = MagicMock()
    doc.export_to_dict.return_value = doc_dict
    enrichment = TableEnrichmentResult(summary="CSRs", headers=["Number", "Name"], header_row_count=1,
                                       descriptions=["0xFB0 is mtopi", "0x300 is mstatus"])
    converter = DoclingDocToBlocksConverter(MagicMock(), MagicMock())
    with patch("app.utils.converters.docling_doc_to_blocks.indexing_llm_or_none", AsyncMock(return_value=MagicMock())), \
         patch("app.utils.converters.docling_doc_to_blocks.enrich_tables", AsyncMock(return_value=[enrichment])):
        result = await converter._process_content_in_order(doc)

    rows = [b for b in result.blocks if b.type == BlockType.TABLE_ROW]
    assert [r.citation_metadata.page_number for r in rows] == [3, 3]
    assert _ys(rows[0].citation_metadata) == [round(130 / PAGE_H, 4), round(150 / PAGE_H, 4)]
    assert _ys(rows[1].citation_metadata) == [round(160 / PAGE_H, 4), round(180 / PAGE_H, 4)]
    table_ys = _ys(result.block_groups[0].citation_metadata)
    assert table_ys == [round(90 / PAGE_H, 4), round(190 / PAGE_H, 4)]


@pytest.mark.asyncio
async def test_a_page_number_override_keeps_row_boxes() -> None:
    # A one-page document converted as page 7 of a larger file: its size is under pages["1"].
    row1 = [_cell("0xFB0", 60, 130, 150, 150), _cell("mtopi", 160, 130, 400, 150)]
    row2 = [_cell("0x300", 60, 160, 150, 180), _cell("mstatus", 160, 160, 400, 180)]
    doc_dict = {
        "body": {"children": [{DOCLING_REF_NODE: "#/tables/0"}]},
        "tables": [{
            "self_ref": "#/tables/0", "name": "CSRs",
            "data": {"table_cells": row1 + row2, "grid": [row1, row2], "num_rows": 2, "num_cols": 2},
            "prov": [{"page_no": 1, "bbox": {"l": 50, "t": 120, "r": 410, "b": 190, "coord_origin": "TOPLEFT"}}],
            "captions": [], "footnotes": [],
        }],
        "texts": [],
        "pages": {"1": {"size": {"width": PAGE_W, "height": PAGE_H}}},
    }
    doc = MagicMock()
    doc.export_to_dict.return_value = doc_dict
    enrichment = TableEnrichmentResult(summary="CSRs", headers=[], header_row_count=0,
                                       descriptions=["0xFB0 is mtopi", "0x300 is mstatus"])
    converter = DoclingDocToBlocksConverter(MagicMock(), MagicMock())
    with patch("app.utils.converters.docling_doc_to_blocks.indexing_llm_or_none", AsyncMock(return_value=MagicMock())), \
         patch("app.utils.converters.docling_doc_to_blocks.enrich_tables", AsyncMock(return_value=[enrichment])):
        result = await converter._process_content_in_order(doc, page_number=7)

    rows = [b for b in result.blocks if b.type == BlockType.TABLE_ROW]
    assert [r.citation_metadata.page_number for r in rows] == [7, 7]
    assert _ys(rows[0].citation_metadata) == [round(130 / PAGE_H, 4), round(150 / PAGE_H, 4)]
