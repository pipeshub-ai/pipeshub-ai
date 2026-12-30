"""A passage with no real place in its file carries no position in its citation metadata.

A record summary (or the record page) is about the whole file, and a spreadsheet block with no row or sheet number
says nothing of where it is. Neither may default to sheet 1, row 1: a client would open that row, which does not hold
the cited text, and cite codes (`<id>.<page>.<block>.<sheet>.`) would name a place the passage is not at.
"""
from __future__ import annotations

import pytest

from app.utils.chat_helpers import get_enhanced_metadata

NO_PLACE = (None, [], [None])


def _record(extension: str) -> dict:
    return {"id": "r-1", "virtual_record_id": "v-1", "extension": extension, "record_name": f"f.{extension}",
            "block_containers": {"blocks": [], "block_groups": []}}


@pytest.mark.parametrize("extension", ["xlsx", "xlsm", "tsv", "csv", "pdf", "pptx", "docx"])
def test_a_record_summary_hit_names_no_page_row_or_sheet(extension: str) -> None:
    meta = {"recordId": "r-1", "virtualRecordId": "v-1", "blockType": "record_summary", "isRecordSummary": True,
            "extension": extension, "blockText": "This document lists items ..."}
    md = get_enhanced_metadata(_record(extension), None, meta)
    assert md.get("blockNum") in NO_PLACE, md.get("blockNum")
    assert md.get("pageNum") in NO_PLACE, md.get("pageNum")
    assert md.get("sheetNum") is None, md.get("sheetNum")
    assert not md.get("sheetName"), md.get("sheetName")


@pytest.mark.parametrize("extension", ["xlsx", "tsv", "csv"])
@pytest.mark.parametrize("data", ["raw row text", {"table_summary": "a sheet's table"}])
def test_a_spreadsheet_block_without_a_row_number_names_no_row(extension: str, data: object) -> None:
    block = {"index": 5, "type": "table_row", "data": data, "citation_metadata": None}
    md = get_enhanced_metadata(_record(extension), block, {"extension": extension})
    assert md["blockNum"] in NO_PLACE, md["blockNum"]
    assert md.get("sheetNum") is None, md.get("sheetNum")


def test_a_spreadsheet_row_keeps_its_row_and_sheet() -> None:
    block = {"index": 5, "type": "table_row", "citation_metadata": None,
             "data": {"row_natural_language_text": "r", "row_number": 4, "sheet_name": "Q1", "sheet_number": 2}}
    md = get_enhanced_metadata(_record("xlsx"), block, {"extension": "xlsx"})
    assert (md["blockNum"], md["sheetName"], md["sheetNum"]) == ([4], "Q1", 2)
    assert get_enhanced_metadata(_record("csv"), block, {"extension": "csv"})["blockNum"] == [3]


def test_a_place_the_caller_names_is_kept() -> None:
    md = get_enhanced_metadata(_record("xlsx"), None, {"extension": "xlsx", "blockNum": [7], "sheetNum": 3,
                                                        "sheetName": "S"})
    assert (md["blockNum"], md["sheetNum"], md["sheetName"]) == ([7], 3, "S")


def _workbook_record() -> dict:
    # The real table-group call passes meta={} (chat_helpers: get_enhanced_metadata(rec, group, {})): the extension then
    # comes from the record's mime type.
    return {**_record("xlsx"), "mime_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}


@pytest.mark.parametrize(("sheet_number", "sheet_name"), [(2, "Stock"), (1, "S")])
def test_the_excel_parsers_sheet_table_group_names_its_sheet_and_no_row(sheet_number: int, sheet_name: str) -> None:
    """The parser's table group carries its sheet (excel_parser.py): a real place, so it is kept; it names no row, and
    sheet 1 is that sheet, not the old sheet 1 row 1 default."""
    group = {"index": 0, "type": "table", "citation_metadata": None,
             "data": {"table_summary": "Stock by lot", "column_headers": ["Lot", "Qty"],
                      "sheet_number": sheet_number, "sheet_name": sheet_name}}
    md = get_enhanced_metadata(_workbook_record(), group, {})
    assert md.get("blockNum") in NO_PLACE, md.get("blockNum")
    assert (md.get("sheetNum"), md.get("sheetName")) == (sheet_number, sheet_name)
