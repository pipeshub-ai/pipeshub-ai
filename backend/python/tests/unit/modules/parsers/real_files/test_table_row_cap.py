"""A Private AI mode indexes the first rows of a very long table (``EXCEL_MAX_TABLE_ROWS_TO_INDEX``, 20,000 by
default) and says so in the table's summary and on the record; cloud indexes every row of a CSV as before."""

from __future__ import annotations

import io
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.models.blocks import BlockType, GroupType
from app.modules.parsers.csv.csv_parser import CSVParser, cap_tables
from app.modules.parsers.excel.excel_parser import ExcelParser
from app.modules.parsers.plain_table_layout import (
    ROW_CAP_ENV,
    is_row_cap_note,
    row_cap_note,
)

from .file_matrix_run import run
from .samples import make_xlsx

pytestmark = pytest.mark.timeout(240)

CAP = 10


@pytest.fixture(autouse=True)
def _small_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ROW_CAP_ENV, str(CAP))


def _csv(rows: int, title: str | None = None) -> bytes:
    head = f"{title},,\n" if title else ""
    return (head + "Entry,Account,Amount\n" + "".join(f"{i},ACC-{i},{i * 3}\n" for i in range(1, rows + 1))).encode()


def _rows(container: object) -> list[str]:
    return [b.data["row_natural_language_text"] for b in container.blocks if b.type == BlockType.TABLE_ROW]  # type: ignore[attr-defined]


def _table(container: object) -> object:
    [table] = [g for g in container.block_groups if g.type == GroupType.TABLE]  # type: ignore[attr-defined]
    return table


async def test_a_long_sheet_is_indexed_up_to_the_cap_and_says_so() -> None:
    parser = ExcelParser(MagicMock(), MagicMock())
    parser.load_workbook_from_binary(make_xlsx({"Ledger": [["Entry", "Amount"], *[[i, i * 3] for i in range(1, 31)]]}))

    container = await parser.create_blocks_plain()

    assert _rows(container) == [f"Entry: {i}, Amount: {i * 3}" for i in range(1, CAP + 1)]
    table = _table(container)
    assert table.data["table_summary"].startswith("Indexed the first 10 of 30 rows. A table with 10 rows")
    assert table.data["row_cap"] == {"indexed": 10, "total": 30, "where": "sheet Ledger"}
    assert row_cap_note(container.block_groups) == (
        "Indexed the first 10 of 30 rows in sheet Ledger. Split the file into smaller files to index the rest."
    )


async def test_a_sheet_under_the_cap_reads_as_before_and_chat_attachments_are_not_capped() -> None:
    small = ExcelParser(MagicMock(), MagicMock())
    small.load_workbook_from_binary(make_xlsx({"S": [["A", "B"], *[[i, i] for i in range(CAP)]]}))
    container = await small.create_blocks_plain()
    assert "row_cap" not in _table(container).data
    assert row_cap_note(container.block_groups) is None

    attachment = ExcelParser(MagicMock(), MagicMock())
    attachment.load_workbook_from_binary(make_xlsx({"S": [["A"], *[[i] for i in range(30)]]}))
    assert len(_rows(await attachment.create_blocks_lightweight())) == 30


def test_a_long_csv_table_is_cut_after_its_header_and_caption() -> None:
    parser = CSVParser(config_service=MagicMock())
    tables = parser.find_tables_in_csv(parser.read_raw_rows(io.StringIO(_csv(30, title="Ledger export").decode())))

    container = parser.build_plain_blocks(cap_tables(tables, CAP))

    assert len(_rows(container)) == CAP
    assert [b.data["row_number"] for b in container.blocks][-1] == 2 + CAP  # caption, header, then 10 rows
    assert _table(container).data["table_summary"].startswith(
        "Ledger export. Indexed the first 10 of 30 rows. A table with 10 rows"
    )


async def test_the_model_path_s_summary_says_the_table_was_cut() -> None:
    from app.modules.parsers.excel.prompt_template import CSVHeaderDetection

    parser = CSVParser(config_service=MagicMock())
    tables = cap_tables(parser.find_tables_in_csv(parser.read_raw_rows(io.StringIO(_csv(30).decode()))), CAP)
    detection = CSVHeaderDetection(has_headers=True, num_header_rows=1, confidence="high", reasoning="row 1")

    with patch.object(parser, "detect_headers_with_llm", AsyncMock(return_value=detection)), \
         patch.object(parser, "get_table_summary", AsyncMock(return_value="Ledger rows.")), \
         patch.object(parser, "get_rows_text", AsyncMock(side_effect=lambda _llm, batch, *_a, **_k: [str(r) for r in batch])):
        container = await parser.get_blocks_from_csv_with_multiple_tables(tables, AsyncMock())

    assert len(_rows(container)) == CAP
    assert _table(container).data["table_summary"] == "Indexed the first 10 of 30 rows. Ledger rows."
    assert _table(container).data["row_cap"]["total"] == 30


@pytest.mark.parametrize(
    ("ext", "content"),
    [("csv", _csv(30)), ("xlsx", make_xlsx({"Ledger": [["Entry", "Amount"], *[[i, i] for i in range(30)]]}))],
    ids=["csv", "xlsx"],
)
async def test_cpu_mode_indexes_the_first_rows_and_notes_it_on_the_record(ext: str, content: bytes) -> None:
    out = await run(ext, None, content)

    assert out["status"] == "COMPLETED"
    assert len(out["rows"]) == CAP
    assert is_row_cap_note(out["record"].get("indexingNote"))
    assert "10 of 30 rows" in out["record"]["indexingNote"]


async def test_cloud_indexes_every_row_of_a_csv_and_writes_no_note() -> None:
    out = await run("csv", None, _csv(30), mode="cloud")

    assert len(out["rows"]) == 30
    assert "indexingNote" not in out["record"]


@pytest.mark.parametrize(
    ("ext", "content"),
    [("csv", _csv(30)), ("xlsx", make_xlsx({"Ledger": [["Entry", "Amount"], *[[i, i] for i in range(30)]]}))],
    ids=["csv", "xlsx"],
)
async def test_a_cloud_org_with_table_summaries_off_keeps_every_row(ext: str, content: bytes) -> None:
    """Turning table summaries off is allowed in cloud too: it reads the rows without a model, and the Private
    modes' row cap does not apply."""
    out = await run(ext, None, content, mode="cloud", overrides={"indexing.tableLlm": False})

    assert out["status"] == "COMPLETED"
    assert len(out["rows"]) == 30
    assert "indexingNote" not in out["record"]


async def test_a_new_version_under_the_cap_drops_the_old_note() -> None:
    old = "Indexed the first 10 of 30 rows. Split the file into smaller files to index the rest."
    out = await run("csv", None, _csv(5), record_fields={"indexingNote": old})

    assert out["record"]["indexingNote"] is None


async def test_another_note_is_left_alone() -> None:
    out = await run("csv", None, _csv(5), record_fields={"indexingNote": "Indexed as plain text."})

    assert out["record"]["indexingNote"] == "Indexed as plain text."


# ----------------------------------------------------------------------------- the Excel model path (gpu modes)


async def _model_path_blocks(private_mode: bool) -> object:
    from app.modules.parsers.excel import excel_parser
    from app.modules.parsers.excel.prompt_template import ExcelHeaderDetection

    parser = ExcelParser(MagicMock(), MagicMock())
    parser.load_workbook_from_binary(make_xlsx({"Ledger": [["Entry", "Amount"], *[[i, i * 3] for i in range(1, 31)]]}))
    detection = ExcelHeaderDetection(has_headers=True, num_header_rows=1, confidence="high", reasoning="row 1")
    with patch.object(excel_parser, "EXCEL_MAX_TABLE_ROWS_TO_INDEX", CAP), \
         patch.object(parser, "detect_excel_headers_with_llm", AsyncMock(return_value=detection)), \
         patch.object(parser, "get_table_summary", AsyncMock(return_value="Ledger entries.")), \
         patch.object(parser, "get_rows_text", AsyncMock(side_effect=lambda rows, *_a, **_k: [str(r) for r in rows])):
        return await parser.create_blocks(AsyncMock(), private_mode=private_mode)


async def test_a_private_mode_s_model_path_says_the_sheet_was_cut() -> None:
    container = await _model_path_blocks(private_mode=True)

    table = _table(container)
    assert table.data["table_summary"] == "Indexed the first 10 of 30 rows. Ledger entries."
    assert table.data["row_cap"] == {"indexed": 10, "total": 30, "where": "sheet Ledger"}
    assert row_cap_note(container.block_groups).startswith("Indexed the first 10 of 30 rows in sheet Ledger.")


async def test_the_cloud_model_path_notes_the_cut_and_leaves_the_summary_alone() -> None:
    container = await _model_path_blocks(private_mode=False)

    table = _table(container)
    assert len([b for b in container.blocks if b.type == BlockType.TABLE_ROW]) == CAP
    assert table.data["table_summary"] == "Ledger entries."
    assert row_cap_note(container.block_groups).startswith("Indexed the first 10 of 30 rows in sheet Ledger.")


@pytest.mark.parametrize(("mode", "noted"), [("gpu_small", True), ("cloud", False)])
async def test_the_indexer_asks_the_model_path_for_the_note_in_the_summary_only_in_a_private_mode(mode: str, noted: bool) -> None:
    from app.events.processor import Processor
    from tests.unit.modules.pipeline.ai_mode_support import FakeAiConfig, use_gate

    use_gate(FakeAiConfig(mode))
    asked: list[bool] = []

    async def create_blocks(self: ExcelParser, _llm: object, *, private_mode: bool = False) -> object:
        asked.append(private_mode)
        from app.models.blocks import BlocksContainer
        return BlocksContainer(blocks=[], block_groups=[])

    with patch("app.events.processor.DoclingClient"), patch("app.events.processor.DoclingProcessor"):
        proc = Processor(
            logger=MagicMock(), config_service=MagicMock(), indexing_pipeline=MagicMock(), graph_provider=AsyncMock(),
            parsers={"xlsx": ExcelParser(MagicMock(), MagicMock())}, document_extractor=MagicMock(),
            sink_orchestrator=MagicMock(),
        )
    proc.graph_provider.get_document = AsyncMock(return_value={"_key": "r1"})
    proc._get_llm_for_role = AsyncMock(return_value=(MagicMock(), {}))  # type: ignore[method-assign]
    proc._convert_record = MagicMock()  # type: ignore[method-assign]
    proc._create_transform_context = MagicMock()  # type: ignore[method-assign]
    proc._pipeline = MagicMock(return_value=MagicMock(apply=AsyncMock()))  # type: ignore[method-assign]
    with patch.object(ExcelParser, "create_blocks", create_blocks):
        async for _ in proc.process_excel_document(
            "a.xlsx", "r1", 1, "KB", "org-1", make_xlsx({"S": [["A"], [1]]}), "v1",
        ):
            pass

    assert asked == [noted]


@pytest.mark.parametrize(("mode", "private"), [("gpu_small", True), ("cloud", False)])
async def test_the_parsing_service_caps_and_notes_with_the_model_only_in_a_private_mode(mode: str, private: bool) -> None:
    from app.core.org_context import for_org
    from tests.unit.modules.pipeline.ai_mode_support import FakeAiConfig, use_gate

    use_gate(FakeAiConfig(mode))
    asked: list[bool] = []

    async def create_blocks(self: ExcelParser, _llm: object, *, private_mode: bool = False) -> object:
        asked.append(private_mode)
        from app.models.blocks import BlocksContainer
        return BlocksContainer(blocks=[], block_groups=[])

    csv = CSVParser(config_service=MagicMock())
    seen: list[int] = []

    async def model_blocks(tables: list, _llm: object) -> object:
        seen.extend(len(t["raw_rows"]) for t in tables)
        from app.models.blocks import BlocksContainer
        return BlocksContainer(blocks=[], block_groups=[])

    llm = AsyncMock(return_value=(MagicMock(), {}))
    with for_org("org-1", job="test"), \
         patch("app.modules.parsers.excel.excel_parser.get_llm_for_role", llm), \
         patch("app.modules.parsers.csv.csv_parser.get_llm_for_role", llm), \
         patch.object(ExcelParser, "create_blocks", create_blocks), \
         patch.object(csv, "get_blocks_from_csv_with_multiple_tables", model_blocks):
        await ExcelParser(MagicMock(), MagicMock()).parse(make_xlsx({"S": [["A"], [1]]}), "a.xlsx")
        await csv.parse(_csv(30), "big.csv")

    assert asked == [private]
    assert seen == [1 + CAP if private else 31]


async def test_blank_rows_count_the_same_way_in_n_and_m() -> None:
    """30 rows with a value and a blank row after every third: the cap counts rows with a value on both sides."""
    rows: list[list[object]] = [["A", "B"]]
    for i in range(1, 31):
        rows.append([i, i])
        if i % 3 == 0:
            rows.append([None, None])

    out = await run("xlsx", None, make_xlsx({"S": rows}))

    assert out["record"]["indexingNote"] == (
        "Indexed the first 10 of 30 rows in sheet S. Split the file into smaller files to index the rest."
    )


def test_a_blank_row_under_a_csv_header_is_no_data_row_for_the_cap() -> None:
    """A blank line right under the header, then exactly the cap's ten rows: every row is kept, and nothing says the
    table was cut. With one more, "the first 10 of 11"."""
    parser = CSVParser(config_service=MagicMock())
    for rows, cut in ((CAP, False), (CAP + 1, True)):
        body = "A,B\n,\n" + "".join(f"{i},x{i}\n" for i in range(1, rows + 1))
        tables = parser.find_tables_in_csv(parser.read_raw_rows(io.StringIO(body)))

        container = parser.build_plain_blocks(cap_tables(tables, CAP))

        assert _rows(container) == [f"A: {i}, B: x{i}" for i in range(1, CAP + 1)]
        summary = _table(container).data["table_summary"]
        assert summary.startswith(f"Indexed the first 10 of {rows} rows.") if cut else "Indexed" not in summary


def test_a_key_value_row_whose_value_is_empty_keeps_its_label() -> None:
    parser = CSVParser(config_service=MagicMock())
    pairs = [("Company", "Acme Pumps Ltd"), ("Founded", "1999"), ("Headquarters", "Pune"), ("Employees", "420"),
             ("Chairman", "Ana Rao"), ("Auditor", "K Shah"), ("Bank", "SBI"), ("Plants", "3"), ("Listed", "2004"),
             ("Exchange", "NSE"), ("Rating", "AA")]
    body = "".join(f"{k},{v}\n" for k, v in pairs) + "Notes,\n"  # past the rows the layout is read from
    tables = parser.find_tables_in_csv(parser.read_raw_rows(io.StringIO(body)))

    container = parser.build_plain_blocks(tables)

    assert any(row.startswith("Notes") for row in _rows(container)), _rows(container)
