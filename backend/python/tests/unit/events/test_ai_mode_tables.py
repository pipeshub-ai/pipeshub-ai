"""Tables under an AI mode that turns table summaries by the model off (``table_llm``).

Excel and CSV are indexed as plain row text with their headers and a summary written without the model; tables in
documents get the plain enrichment. No model is built. With cloud or no mode, every path is today's.
"""

from __future__ import annotations

import io
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from openpyxl import Workbook

from app.config.constants.arangodb import ExtensionTypes
from app.core.org_context import for_org
from app.models.blocks import BlockType, GroupType
from app.modules.parsers.csv.csv_parser import CSVParser
from app.modules.parsers.excel.excel_parser import ExcelParser
from app.utils.llm import LLMNotConfiguredError
from tests.unit.modules.pipeline.ai_mode_support import FakeAiConfig, use_gate

ORG = "org-1"
ROWS = [["Product", "Price", "Region"], ["Kelpie K5", 1200, "EU"], ["Kelpie K3", 800, "US"], ["Dingo D1", 450, "EU"]]
CSV_BYTES = "\n".join(",".join(str(c) for c in row) for row in ROWS).encode()



def _no_model(*_args: object, **_kwargs: object) -> Any:  # noqa: ANN401
    raise AssertionError("a model was built while the AI mode turns table summaries off")


def _xlsx_bytes(rows: list[list[object]]) -> bytes:
    wb = Workbook()
    for row in rows:
        wb.active.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _processor(parsers: dict[str, Any]) -> tuple[Any, list[Any]]:
    from app.events.processor import Processor

    with patch("app.events.processor.DoclingClient"), patch("app.events.processor.DoclingProcessor"):
        proc = Processor(
            logger=MagicMock(), config_service=MagicMock(), indexing_pipeline=MagicMock(),
            graph_provider=AsyncMock(), parsers=parsers, document_extractor=MagicMock(), sink_orchestrator=MagicMock(),
        )
    proc.graph_provider.get_document = AsyncMock(return_value={"_key": "rec-1"})
    records: list[Any] = []

    def convert(_doc: object) -> Any:  # noqa: ANN401
        record = MagicMock()
        records.append(record)
        return record

    proc._convert_record = convert  # type: ignore[method-assign]
    proc._create_transform_context = MagicMock()  # type: ignore[method-assign]
    pipeline = MagicMock()
    pipeline.apply = AsyncMock()
    proc._pipeline = MagicMock(return_value=pipeline)  # type: ignore[method-assign]
    return proc, records


def _rows_text(container: Any) -> list[str]:  # noqa: ANN401
    return [b.data["row_natural_language_text"] for b in container.blocks if b.type == BlockType.TABLE_ROW]


def _assert_plain_table(container: Any) -> None:  # noqa: ANN401
    texts = _rows_text(container)
    assert len(texts) == 3
    assert "Kelpie K5" in texts[0] and "Price" in texts[0]
    [table] = [g for g in container.block_groups if g.type == GroupType.TABLE]
    assert table.data["table_summary"] == "A table with 3 rows and columns: Product, Price, Region."


async def _drain(gen: Any) -> None:  # noqa: ANN401
    async for _ in gen:
        pass


async def test_excel_cpu_plain_rows() -> None:
    use_gate(FakeAiConfig("cpu"))
    proc, records = _processor({ExtensionTypes.XLSX.value: ExcelParser(MagicMock(), MagicMock())})
    with patch("app.events.processor.get_llm_for_role", side_effect=_no_model):
        await _drain(proc.process_excel_document("b.xlsx", "rec-1", 1, "upload", ORG, _xlsx_bytes(ROWS), "vr-1"))
    _assert_plain_table(records[0].block_containers)


async def test_csv_cpu_plain_rows() -> None:
    use_gate(FakeAiConfig("cpu"))
    proc, records = _processor({ExtensionTypes.CSV.value: CSVParser(config_service=MagicMock())})
    # The delimited path has no org argument: it reads the org bound to the work, as the consumer binds it.
    with patch("app.events.processor.get_llm_for_role", side_effect=_no_model), for_org(ORG, job="test"):
        await _drain(proc.process_delimited_document("b.csv", "rec-1", CSV_BYTES, "vr-1"))
    _assert_plain_table(records[0].block_containers)


@pytest.mark.parametrize("mode", ["no gate", None, "cloud", "gpu_small"])
async def test_excel_and_csv_cloud_take_the_llm_path(mode: str | None) -> None:
    if mode != "no gate":
        use_gate(FakeAiConfig(mode))
    llm = MagicMock()
    sentinel = MagicMock()
    proc, records = _processor({
        ExtensionTypes.XLSX.value: ExcelParser(MagicMock(), MagicMock()),
        ExtensionTypes.CSV.value: CSVParser(config_service=MagicMock()),
    })
    with patch("app.events.processor.get_llm_for_role", AsyncMock(return_value=(llm, {}))) as built, \
         patch.object(ExcelParser, "create_blocks", AsyncMock(return_value=sentinel)) as excel_llm, \
         patch.object(CSVParser, "get_blocks_from_csv_with_multiple_tables", AsyncMock(return_value=sentinel)) as csv_llm:
        await _drain(proc.process_excel_document("b.xlsx", "rec-1", 1, "upload", ORG, _xlsx_bytes(ROWS), "vr-1"))
        with for_org(ORG, job="test"):
            await _drain(proc.process_delimited_document("b.csv", "rec-2", CSV_BYTES, "vr-2"))
    assert built.await_count == 2
    # A Private mode that keeps the table model also asks for the row cap's note; cloud's call is unchanged.
    if mode == "gpu_small":
        excel_llm.assert_awaited_once_with(llm, private_mode=True)
    else:
        excel_llm.assert_awaited_once_with(llm)
    assert csv_llm.await_args.args[1] is llm
    assert [r.block_containers for r in records] == [sentinel, sentinel]


async def test_excel_and_csv_with_no_model_set_up_are_plain_rows_not_a_failed_record() -> None:
    use_gate(FakeAiConfig("cloud"))
    proc, records = _processor({
        ExtensionTypes.XLSX.value: ExcelParser(MagicMock(), MagicMock()),
        ExtensionTypes.CSV.value: CSVParser(config_service=MagicMock()),
    })
    with patch("app.events.processor.get_llm_for_role", AsyncMock(side_effect=LLMNotConfiguredError)):
        await _drain(proc.process_excel_document("b.xlsx", "rec-1", 1, "upload", ORG, _xlsx_bytes(ROWS), "vr-1"))
        with for_org(ORG, job="test"):
            await _drain(proc.process_delimited_document("b.csv", "rec-2", CSV_BYTES, "vr-2"))
    assert len(records) == 2
    for record in records:
        _assert_plain_table(record.block_containers)


@pytest.mark.parametrize("how", ["flag", "cpu org"])
async def test_service_parsers_honour_skip(how: str) -> None:
    """The parsing service's own Excel and CSV parsers: ``skip_table_enrichment`` (which indexing sends when the mode
    turns table summaries off), or a cpu org bound to the request, builds plain rows without a model."""
    use_gate(FakeAiConfig("cpu" if how == "cpu org" else "cloud"))
    config = {"skip_table_enrichment": True} if how == "flag" else {}
    with patch("app.utils.llm.get_llm_for_role", side_effect=_no_model), \
         for_org(ORG, job="test"):
        excel = await ExcelParser(MagicMock(), MagicMock()).parse(_xlsx_bytes(ROWS), "b.xlsx", config)
        csv = await CSVParser(config_service=MagicMock()).parse(CSV_BYTES, "b.csv", config)
    _assert_plain_table(excel.block_container)
    _assert_plain_table(csv.block_container)


async def test_document_tables_have_no_model_in_cpu() -> None:
    """Docling and pdfplumber tables: no model is built, so every table gets the plain enrichment."""
    from app.utils.table_enrichment import indexing_llm_or_none

    use_gate(FakeAiConfig("cpu"))
    with patch("app.utils.llm.get_llm_for_role", side_effect=_no_model), for_org(ORG, job="test"):
        assert await indexing_llm_or_none(MagicMock(), MagicMock()) is None


@pytest.mark.parametrize("mode", ["no gate", "cloud"])
async def test_document_tables_build_the_model_in_cloud(mode: str) -> None:
    from app.utils.table_enrichment import indexing_llm_or_none

    if mode != "no gate":
        use_gate(FakeAiConfig(mode))
    llm = MagicMock()
    with patch("app.utils.llm.get_llm_for_role", AsyncMock(return_value=(llm, {}))), \
         patch("app.utils.table_enrichment.remember_cache"), for_org(ORG, job="test"):
        assert await indexing_llm_or_none(MagicMock(), MagicMock()) is llm


async def test_pdfplumber_tables_skip_enrichment_in_cpu() -> None:
    from app.modules.parsers.pdf import pdfplumber_opencv_processor as module

    use_gate(FakeAiConfig("cpu"))
    processor = module.PDFPlumberOpenCVProcessor.__new__(module.PDFPlumberOpenCVProcessor)
    processor.logger, processor.config = MagicMock(), MagicMock()
    region = MagicMock(type=module.LayoutRegionType.TABLE, table_grid=[["a", "b"], ["1", "2"]])
    page = MagicMock(page_number=1, regions=[region])
    built: list[bool] = []

    async def build(_region: object, _page: object, _blocks: object, _groups: object, **kwargs: Any) -> None:  # noqa: ANN401
        built.append(kwargs["skip_llm_enrichment"])

    processor._build_table_group = build  # type: ignore[method-assign]
    with patch("app.utils.llm.get_llm_for_role", side_effect=_no_model), \
         patch.object(module, "body_font_size", return_value=10.0), \
         patch.object(module, "running_noise", return_value=set()), for_org(ORG, job="test"):
        await processor.create_blocks([page])
    assert built == [True]


SEMICOLON_CSV = b"Name;Qty;City\nAsha;4;Pune\nBen;7;Leeds\nChen;9;Lyon\n"


@pytest.mark.parametrize("in_worker", [False, True], ids=["in-process", "parse-worker"])
@pytest.mark.parametrize("mode", ["cloud", None, "gpu_small"])
async def test_every_mode_finds_another_separator_in_a_comma_file(mode: str | None, in_worker: bool) -> None:
    """A semicolon file is read by its semicolons, below and above the size a parse worker reads."""
    async def inline(fn: Any, *args: Any, **_kwargs: Any) -> Any:  # noqa: ANN401
        return fn(*args)

    use_gate(FakeAiConfig(mode))
    proc, _records = _processor({ExtensionTypes.CSV.value: CSVParser(config_service=MagicMock())})
    with patch("app.events.processor.get_llm_for_role", AsyncMock(return_value=(MagicMock(), {}))), \
         patch("app.events.processor.parse_pool.should_offload", return_value=in_worker), \
         patch("app.modules.parsers.csv.csv_parser.parse_pool.submit", side_effect=inline) as submitted, \
         patch.object(CSVParser, "get_blocks_from_csv_with_multiple_tables", AsyncMock(return_value=MagicMock())) as csv_llm, \
         for_org(ORG, job="test"):
        await _drain(proc.process_delimited_document("b.csv", "rec-1", SEMICOLON_CSV, "vr-1"))

    assert submitted.called is in_worker
    [table] = csv_llm.await_args.args[0]
    assert {len(row) for row in table["raw_rows"]} == {3}, table["raw_rows"]
