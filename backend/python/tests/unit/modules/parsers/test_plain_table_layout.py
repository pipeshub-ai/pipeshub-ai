"""Where the header is in a table read without a model (plain_table_layout)."""

from __future__ import annotations

import random
from datetime import datetime

import pytest

from app.modules.parsers.plain_table_layout import PlainLayout, is_number, plain_layout


def _layout(rows: list[list[object]]) -> PlainLayout:
    return plain_layout(rows, max(len(r) for r in rows))


def test_an_ordinary_table_keeps_its_first_row_as_the_header() -> None:
    layout = _layout([["Name", "City", "Amount"], ["Asha", "Pune", 1200], ["Ben", "Lagos", 850]])
    assert (layout.caption, layout.header_start, layout.header_rows, layout.headers) == ("", 0, 1, ["Name", "City", "Amount"])


def test_title_rows_above_the_header_become_the_caption() -> None:
    layout = _layout([
        ["Quarterly Sales Report 2024", None, None],
        ["Prepared by Finance", None, None],
        [None, None, None],
        ["Region", "Quarter", "Revenue"],
        ["EU", "Q1", 1000],
    ])
    assert layout.caption == "Quarterly Sales Report 2024. Prepared by Finance"
    assert (layout.header_start, layout.data_start, layout.headers) == (3, 4, ["Region", "Quarter", "Revenue"])


def test_leading_blank_rows_are_skipped_before_the_header() -> None:
    layout = _layout([[None, None], ["", " "], ["Name", "City"], ["Asha", "Pune"]])
    assert (layout.caption, layout.header_start, layout.headers) == ("", 2, ["Name", "City"])


def test_a_single_value_with_nothing_under_a_wide_row_is_not_a_title() -> None:
    # nothing below the two-value row: no table to caption, so today's reading stays
    layout = _layout([["Only note", None], ["a", "b"]])
    assert (layout.caption, layout.header_start, layout.headers) == ("", 0, ["Only note", None])


def test_a_merged_two_row_header_is_joined_over_its_columns() -> None:
    layout = _layout([
        ["Department", "2023", None, "2024", None],
        [None, "Budget", "Actual", "Budget", "Actual"],
        ["Sales", 100, 90, 120, 130],
    ])
    assert layout.header_rows == 2
    assert layout.data_start == 2
    assert layout.headers == ["Department", "2023 Budget", "2023 Actual", "2024 Budget", "2024 Actual"]


def test_title_and_two_row_header_together() -> None:
    layout = _layout([
        ["Budget by year", None, None],
        ["Team", "2024", None],
        [None, "Plan", "Spent"],
        ["Ops", "10", "12"],  # numbers as a delimited file holds them
    ])
    assert (layout.caption, layout.header_start, layout.header_rows) == ("Budget by year", 1, 2)
    assert layout.headers == ["Team", "2024 Plan", "2024 Spent"]


@pytest.mark.parametrize(
    "rows",
    [
        # a blank header cell over a data row with numbers is a data row
        [["Name", None, "Amount"], ["Asha", 3, 1200], ["Ben", 4, 850]],
        # a text row under a gap, with no numbers under it, is data too
        [["Name", None, "City"], ["Asha", "x", "Pune"], ["Ben", "y", "Lagos"]],
    ],
    ids=["numbers-under-gap", "all-text"],
)
def test_a_header_with_a_gap_over_ordinary_rows_stays_one_row(rows: list[list[object]]) -> None:
    assert _layout(rows).header_rows == 1


def test_a_key_value_sheet_has_no_header() -> None:
    layout = _layout([["Company", "Acme Pumps Ltd"], ["Founded", 1999], ["Headquarters", "Pune"], ["Employees", 420]])
    assert layout.key_value
    assert layout.data_start == 0


@pytest.mark.parametrize(
    "rows",
    [
        [["Month", "Revenue"], ["Jan", 100], ["Feb", 200], ["Mar", 150]],  # one kind of value under a header
        [["Region", "Manager"], ["EU", "Ines"], ["US", "Owen"], ["APAC", "Mei"]],
        [["Name", "Alice"], ["Age", 30]],  # too few rows to tell
        [["Year", "Value"], [2021, "x"], [2022, 5], [2023, "y"]],  # numbers as labels
        [["A", "1"], ["A", "x"], ["B", 2]],  # repeated labels
    ],
    ids=["month-revenue", "all-text", "two-rows", "numeric-labels", "repeated-labels"],
)
def test_two_column_tables_with_a_header_are_not_key_value(rows: list[list[object]]) -> None:
    assert not _layout(rows).key_value


@pytest.mark.parametrize(
    ("value", "expected"),
    [(1200, True), (0.5, True), ("1,200", True), ("12.5%", True), ("$99", True),
     (datetime(2024, 1, 1), True),  # noqa: DTZ001 - a sheet date has no zone
     ("Q1", False), ("", False), (None, False), (True, False), ("-", False)],
)
def test_what_counts_as_a_number(value: object, expected: bool) -> None:
    assert is_number(value) is expected


# ----------------------------------------------------------------------------- when unsure, the first row is the header


def test_a_two_column_table_with_placeholder_values_keeps_its_header() -> None:
    layout = _layout([["Product", "Price"], ["Widget-1", 42], ["Widget-2", "N/A"], ["Widget-3", 175], ["Widget-4", "-"]])
    assert (layout.key_value, layout.header_start, layout.headers) == (False, 0, ["Product", "Price"])


def test_placeholders_under_distinct_labels_are_not_the_words_of_a_key_value_sheet() -> None:
    """Only the placeholder rule decides here: the labels are distinct and short, and "N/A" and "-" are not facts."""
    layout = _layout([["Fruit", "Price"], ["Apple", 4], ["Pear", "N/A"], ["Plum", 7], ["Fig", "-"], ["Kiwi", 9]])
    assert not layout.key_value


def test_a_two_column_table_with_one_stray_text_value_keeps_its_header() -> None:
    layout = _layout([["Item", "Qty"], ["a", 4], ["b", 7], ["c", 9], ["d", 2], ["e", "call us"]])
    assert not layout.key_value


def test_a_header_with_one_label_over_a_table_of_numbers_is_not_a_title() -> None:
    layout = _layout([["Employee", None, None], ["P3551", 8, 94], ["P6046", 7, 10], ["P1200", 3, 55]])
    assert (layout.caption, layout.header_start, layout.headers) == ("", 0, ["Employee", None, None])


def test_a_title_over_a_text_only_table_is_left_as_the_header() -> None:
    layout = _layout([["Staff list", None], ["Name", "City"], ["Asha", "Pune"], ["Ben", "Lagos"]])
    assert (layout.caption, layout.header_start) == ("", 0)


def test_a_first_data_row_of_text_under_a_header_gap_stays_a_row() -> None:
    layout = _layout([["Name", None, "Score"], ["Asha", "Rao", "absent"], ["Ben", "Ode", 85], ["Chen", "Li", 91]])
    assert (layout.header_rows, layout.data_start) == (1, 1)


def test_the_cloud_layout_is_the_first_row_with_a_value() -> None:
    from app.modules.parsers.plain_table_layout import first_row_layout

    layout = first_row_layout([[None, None], ["Quarterly sales", None], ["Region", "Revenue"], ["EU", 10]], 2)
    assert (layout.caption, layout.header_start, layout.header_rows, layout.headers) == (
        "", 1, 1, ["Quarterly sales", None],
    )


def _phone_list(seed: int, names: list[str] | None = None) -> list[list[object]]:
    """A contact list whose phone column mixes numbers, "+91 …" text and "ext 77" (one kind of value, several ways)."""
    rng = random.Random(seed)
    names = names or [f"Person {i}" for i in range(8)]
    phones = [rng.choice([f"+91 98{rng.randint(10, 9999)}", rng.randint(10, 9999), f"ext {rng.randint(1, 99)}"]) for _ in names]
    return [["Name", "Phone"], *[[n, p] for n, p in zip(names, phones, strict=True)]]


@pytest.mark.parametrize("seed", [58123, 1, 2, 3, 4, 5])
def test_a_contact_list_with_phones_written_several_ways_keeps_its_header(seed: int) -> None:
    layout = _layout(_phone_list(seed))
    assert (layout.key_value, layout.headers) == (False, ["Name", "Phone"])


@pytest.mark.parametrize("seed", [58123, 1, 2])
def test_distinct_names_over_one_kind_of_value_keep_their_header(seed: int) -> None:
    """Only the values decide here: the names are distinct, short and share no pattern."""
    names = ["Asha", "Ben", "Chen", "Dara", "Eli", "Fay", "Gus", "Hana"]
    rows = [["Name", "Phone"], *[[n, v] for n, v in zip(names, [4521, "+91 98 1234", "ext 7", 880, "ext 12", 91, 77, 3], strict=True)]]
    assert not _layout(rows).key_value
    assert not _layout(_phone_list(seed, names)).key_value


def test_labels_that_repeat_one_pattern_down_a_list_are_not_key_value() -> None:
    """Only the labels decide here: the values mix numbers and plain words as a profile's do."""
    values = ["Pune", 1999, "Active", 420, "Pune", 12, "Mumbai", 7]
    assert not _layout([[f"Site {i}", v] for i, v in enumerate(values)]).key_value
    sentences = ["The pump at the north station was serviced in spring", "Valve replacement waited for parts from the supplier",
                 "Night shift reported a pressure drop near the intake", "Inspection found corrosion on the outflow pipe joints",
                 "Contractor quote arrived after the budget review closed", "New gaskets fitted on both standby pumps this week",
                 "Flow meter readings drifted until it was recalibrated", "Spare motor stored in the east warehouse for now"]
    assert all(len(t) > 40 for t in sentences)  # each over the label length, none sharing a pattern
    assert not _layout([[t, v] for t, v in zip(sentences, values, strict=True)]).key_value


def test_a_profile_with_an_address_and_placeholders_is_still_key_value() -> None:
    rows = [["Company", "Acme Pumps"], ["Founded", 1999], ["CEO", "N/A"], ["City", "Pune"], ["Address", "12 Main St"],
            ["Staff", 420], ["Revenue", "1,200,000"], ["Sector", "Industrial"]]
    assert _layout(rows).key_value


def test_a_sample_of_blank_rows_has_no_header_and_does_not_fail() -> None:
    """Whitespace-only rows read as blank: a sample of them (and nothing else) keeps the default, never an index error."""
    from app.modules.parsers.plain_table_layout import plain_layout

    layout = plain_layout([[" ", "  "]] * 10, 2)

    assert layout.caption == "" and layout.headers == [" ", "  "]


async def test_whitespace_rows_above_a_sheet_s_table_are_layout_not_its_header() -> None:
    from unittest.mock import MagicMock

    from app.modules.parsers.excel.excel_parser import ExcelParser
    from tests.unit.modules.parsers.real_files.file_matrix import make_xlsx

    parser = ExcelParser(MagicMock(), MagicMock())
    parser.load_workbook_from_binary(make_xlsx({"S": [[" ", " "]] * 10 + [["Name", "Hours"], ["Ana", 3], ["Ben", 5]]}))

    container = await parser.create_blocks_plain()

    rows = [b.data["row_natural_language_text"] for b in container.blocks if b.type.value == "table_row"]
    assert "Name: Ana, Hours: 3" in rows


async def test_a_styled_empty_cell_far_below_a_table_adds_no_rows() -> None:
    """A table of three rows with one styled empty cell at J5000: the sheet's extent reaches row 5000, but the empty
    rows become no cells or blocks in a Private mode."""
    import io
    from unittest.mock import MagicMock

    from openpyxl import Workbook
    from openpyxl.styles import PatternFill

    from app.modules.parsers.excel.excel_parser import ExcelParser

    book = Workbook()
    sheet = book.active
    for row in (["Name", "Hours"], ["Ana", 3], ["Ben", 5]):
        sheet.append(row)
    sheet["J5000"].fill = PatternFill("solid", fgColor="FFFF00")
    buffer = io.BytesIO()
    book.save(buffer)
    parser = ExcelParser(MagicMock(), MagicMock())
    parser.load_workbook_from_binary(buffer.getvalue())

    container = await parser.create_blocks_plain()

    rows = [b for b in container.blocks if b.type.value == "table_row"]
    assert len(rows) == 2


async def test_an_empty_merge_far_below_a_table_adds_no_rows_and_a_merged_value_row_counts() -> None:
    """An empty merge down to row 5000 keeps the sheet's extent: its rows become no cells or blocks. A row whose only
    content is a merged range's value is a row of the table."""
    import io
    from unittest.mock import MagicMock

    from openpyxl import Workbook

    from app.modules.parsers.excel.excel_parser import ExcelParser

    book = Workbook()
    sheet = book.active
    for row in (["Name", "Hours"], ["Ana", 3], ["Ben", 5], ["Team A", None]):
        sheet.append(row)
    sheet.append([None, None])
    sheet.merge_cells("A4:A5")  # row 5 holds only the merge's value
    sheet.merge_cells("J10:J5000")
    buffer = io.BytesIO()
    book.save(buffer)
    parser = ExcelParser(MagicMock(), MagicMock())
    parser.load_workbook_from_binary(buffer.getvalue())

    data = parser._process_sheet(parser.workbook.active, table_cap=10, private=True)

    assert [row[0]["row"] for row in data["data"]] == [2, 3, 4, 5]
    assert (data["rows_indexed"], data["rows_total"]) == (4, 4)

