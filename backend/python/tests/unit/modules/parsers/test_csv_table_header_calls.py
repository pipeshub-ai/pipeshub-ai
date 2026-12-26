"""One data set split by blank rows must not cost header-detection LLM calls per block.

``find_tables`` ends a table at every all-empty row, so a CSV with blank rows between groups
becomes one table per group, all of the same shape. Each table then cost a header-detection call,
a header-generation call (when headerless) and a summary call, one after another, under a
process-wide LLM cap shared with the classify stage. A same-shape table reuses the decision already
made, and a file asks the model about at most a bounded number of tables; the rest fall back to
deterministic headers.
"""

from unittest.mock import AsyncMock, patch

import pytest

from app.modules.parsers.csv.csv_parser import CSVParser
from app.modules.parsers.csv.table_detection import find_tables
from app.modules.parsers.excel.prompt_template import CSVHeaderDetection
from app.utils.table_enrichment import fallback_table_summary

HEADERLESS = CSVHeaderDetection(has_headers=False, num_header_rows=0, confidence="high", reasoning="data only")


def _blocks(n: int, width: int = 3) -> list[list[str]]:
    rows: list[list[str]] = []
    for b in range(n):
        rows += [[f"v{b}-{r}-{c}" for c in range(width)] for r in range(3)]
        rows.append([""] * width)
    return rows


async def _run(parser: CSVParser, rows: list[list[str]]) -> AsyncMock:
    detect = AsyncMock(return_value=HEADERLESS)
    with patch.object(parser, "detect_headers_with_llm", detect), \
         patch.object(parser, "generate_headers_with_llm", AsyncMock(side_effect=lambda s, n, llm: [f"h{i}" for i in range(n)])), \
         patch.object(parser, "get_table_summary", AsyncMock(return_value="summary")), \
         patch.object(parser, "get_rows_text", AsyncMock(side_effect=lambda llm, rows, *a, **k: ["t"] * len(rows))):
        await parser.get_blocks_from_csv_with_multiple_tables(find_tables(rows), AsyncMock())
    return detect


@pytest.mark.asyncio
async def test_same_shape_blocks_detect_headers_once() -> None:
    parser = CSVParser(config_service=AsyncMock())
    detect = await _run(parser, _blocks(40))
    assert detect.await_count == 1


@pytest.mark.asyncio
async def test_header_calls_per_file_are_bounded() -> None:
    parser = CSVParser(config_service=AsyncMock())
    rows: list[list[str]] = []
    # 40 tables, each of its own shape. Widest first: a table's columns run as far right as any row below it.
    for width in range(40, 0, -1):
        rows += [[f"v{width}-{r}-{c}" for c in range(width)] for r in range(2)]
        rows.append([""] * 40)
    detect = await _run(parser, rows)
    assert detect.await_count <= 10


HEADERS = CSVHeaderDetection(has_headers=True, num_header_rows=1, confidence="high", reasoning="a header row")


async def _blocks_of(parser: CSVParser, rows: list[list[str]], detection: CSVHeaderDetection) -> tuple:
    detect = AsyncMock(return_value=detection)
    summary = AsyncMock(return_value="summary")
    with patch.object(parser, "detect_headers_with_llm", detect), \
         patch.object(parser, "generate_headers_with_llm", AsyncMock(side_effect=lambda s, n, llm: [f"h{i}" for i in range(n)])), \
         patch.object(parser, "get_table_summary", summary), \
         patch.object(parser, "get_rows_text", AsyncMock(side_effect=lambda llm, rows, *a, **k: ["t"] * len(rows))):
        container = await parser.get_blocks_from_csv_with_multiple_tables(find_tables(rows), AsyncMock())
    return container, detect, summary


@pytest.mark.asyncio
async def test_a_real_csv_with_blank_rows_keeps_its_headers() -> None:
    parser = CSVParser(config_service=AsyncMock())
    rows = [
        ["Name", "Age", "City"], ["Ann", "30", "Oslo"], ["Bo", "41", "Rome"], ["Cy", "25", "Lima"],
        ["", "", ""],
        ["Di", "33", "Kyiv"], ["Ed", "52", "Pune"], ["Flo", "29", "Doha"],
        ["", "", ""],
        ["Name", "Age", "City"], ["Gus", "61", "Baku"], ["Hal", "38", "Riga"],
    ]
    container, detect, summary = await _blocks_of(parser, rows, HEADERS)

    assert detect.await_count == 1 and summary.await_count == 1
    assert [g.data["column_headers"] for g in container.block_groups] == [["Name", "Age", "City"]] * 3
    assert [b.data["row_number"] for b in container.blocks] == [2, 3, 4, 6, 7, 8, 11, 12], "no header row is data"


@pytest.mark.asyncio
async def test_same_width_tables_of_different_kinds_are_two_tables() -> None:
    parser = CSVParser(config_service=AsyncMock())
    rows = [
        ["Region", "Units", "Price"], ["North", "10", "2"], ["South", "12", "3"],
        ["", "", ""],
        ["Owner", "Team", "Due"], ["Ann", "Ops", "2025-01-02"], ["Bo", "Dev", "2025-02-03"],
    ]
    _, detect, summary = await _blocks_of(parser, rows, HEADERS)
    assert detect.await_count == 2 and summary.await_count == 2


def _distinct_tables(count: int, last_first_row: list[str] | None = None) -> list[list[str]]:
    """``count`` tables of widths count+1 down to 2, so each has a shape of its own; the last one is 2 wide."""
    rows: list[list[str]] = []
    for n, width in enumerate(range(count + 1, 1, -1)):
        last = n == count - 1
        first = last_first_row if last and last_first_row is not None else [f"c{c}" for c in range(width)]
        rows += [first, [str(c) for c in range(width)]]
        rows.append([""] * (count + 1))
    return rows


@pytest.mark.asyncio
async def test_a_table_past_the_cap_is_decided_without_the_model() -> None:
    parser = CSVParser(config_service=AsyncMock())
    container, detect, summary = await _blocks_of(parser, _distinct_tables(11), HEADERLESS)

    assert detect.await_count == 10 and summary.await_count == 10
    last = container.block_groups[-1]
    assert last.data["column_headers"] == ["c0", "c1"], "a first row of text reads as its header"
    assert last.data["table_summary"] != "summary"


@pytest.mark.asyncio
async def test_a_blank_cell_keeps_the_first_row_from_being_a_header_past_the_cap() -> None:
    parser = CSVParser(config_service=AsyncMock())
    container, _, _ = await _blocks_of(parser, _distinct_tables(11, ["c0", ""]), HEADERLESS)
    assert container.block_groups[-1].data["column_headers"] == ["Column_1", "Column_2"]


@pytest.mark.asyncio
async def test_two_text_tables_with_their_own_headers_stay_two_tables() -> None:
    parser = CSVParser(config_service=AsyncMock())
    rows = [
        ["Name", "Team"], ["Ann", "Ops"], ["Bo", "Dev"],
        ["", ""],
        ["Product", "Vendor"], ["Lamp", "Acme"], ["Desk", "Ikea"],
    ]
    container, detect, summary = await _blocks_of(parser, rows, HEADERS)

    assert detect.await_count == 2 and summary.await_count == 2
    assert [g.data["column_headers"] for g in container.block_groups] == [["Name", "Team"], ["Product", "Vendor"]]
    assert [b.data["row_number"] for b in container.blocks] == [2, 3, 6, 7], "neither header row is data"


@pytest.mark.asyncio
async def test_a_first_row_of_dates_past_the_cap_stays_data() -> None:
    parser = CSVParser(config_service=AsyncMock())
    container, _, _ = await _blocks_of(parser, _distinct_tables(11, ["2025-01-02", "2025-01-03"]), HEADERLESS)
    last = container.block_groups[-1]
    assert last.data["column_headers"] == ["Column_1", "Column_2"]
    assert last.table_metadata.num_of_rows == 2, "the date row is a data row"


@pytest.mark.asyncio
async def test_a_reused_plain_summary_states_its_own_row_count() -> None:
    parser = CSVParser(config_service=AsyncMock())
    rows = _distinct_tables(11)  # the 11th table, past the cap, is c0,c1 over 0,1
    rows += [["5", "6"], ["7", "8"], ["9", "10"], ["", ""]]  # its continuation: 3 rows of numbers
    container, _, _ = await _blocks_of(parser, rows, HEADERLESS)
    last = container.block_groups[-1]
    assert last.data["column_headers"] == ["c0", "c1"]
    assert last.data["table_summary"] == fallback_table_summary(["c0", "c1"], 3)


TWO_HEADER_ROWS = CSVHeaderDetection(has_headers=True, num_header_rows=2, confidence="high", reasoning="two header rows")


@pytest.mark.asyncio
async def test_text_tables_under_two_header_rows_each_stay_two_tables() -> None:
    parser = CSVParser(config_service=AsyncMock())
    rows = [
        ["Staff", "Staff"], ["Name", "Team"], ["Ann", "Ops"], ["Bo", "Dev"],
        ["", ""],
        ["Stock", "Stock"], ["Product", "Vendor"], ["Lamp", "Acme"], ["Desk", "Ikea"],
    ]
    container, detect, summary = await _blocks_of(parser, rows, TWO_HEADER_ROWS)

    assert detect.await_count == 2 and summary.await_count == 2
    assert [b.data["row_number"] for b in container.blocks] == [3, 4, 8, 9], "no header row is data"


@pytest.mark.asyncio
async def test_a_repeated_header_whose_names_collide_keeps_every_column() -> None:
    parser = CSVParser(config_service=AsyncMock())
    rows = [
        ["Name", "Name", "Name_2"], ["a", "b", "c"],
        ["", "", ""],
        ["Name", "Name", "Name_2"], ["d", "e", "f"],
    ]
    container, _, _ = await _blocks_of(parser, rows, HEADERS)

    assert [len(g.data["column_headers"]) for g in container.block_groups] == [3, 3]
    assert len(set(container.block_groups[0].data["column_headers"])) == 3


def test_header_names_made_unique_never_collide() -> None:
    from app.utils.indexing_helpers import deduplicate_headers

    headers = deduplicate_headers(["Name", "Name", "Name_2"])
    assert len(headers) == 3 and len(set(headers)) == 3


@pytest.mark.asyncio
async def test_a_summary_the_model_could_not_write_states_each_blocks_row_count() -> None:
    parser = CSVParser(config_service=AsyncMock())
    rows = [["1", "2"], ["3", "4"], ["5", "6"], ["", ""], ["7", "8"]]  # headerless numbers, then a 1-row continuation
    detect = AsyncMock(return_value=HEADERLESS)
    with patch.object(parser, "detect_headers_with_llm", detect), \
         patch.object(parser, "generate_headers_with_llm", AsyncMock(side_effect=lambda s, n, llm: ["a", "b"])), \
         patch("app.services.paid_calls.table_sites.call_summary_model", AsyncMock(side_effect=RuntimeError("model down"))), \
         patch.object(parser, "get_rows_text", AsyncMock(side_effect=lambda llm, rows, *a, **k: ["t"] * len(rows))):
        container = await parser.get_blocks_from_csv_with_multiple_tables(find_tables(rows), AsyncMock())

    assert detect.await_count == 1
    assert [g.data["table_summary"] for g in container.block_groups] == [
        fallback_table_summary(["a", "b"], 3), fallback_table_summary(["a", "b"], 1),
    ]
