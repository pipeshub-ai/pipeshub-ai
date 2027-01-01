"""A record with tables still indexes when no AI model is set up.

The config service below returns no AI models config, so the real ``get_llm_for_role``
raises ``LLMNotConfiguredError`` exactly as it does on an instance nobody has configured.
"""

from __future__ import annotations

import io
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import openpyxl
import pytest
from docling_core.types.doc.document import DoclingDocument

from app.models.blocks import (
    BlockGroupChildren,
    BlocksContainer,
    BlockType,
    GroupType,
    TableRowMetadata,
)
from app.modules.parsers.csv.csv_parser import CSVParser
from app.modules.parsers.excel.excel_parser import ExcelParser
from app.modules.parsers.html_parser.docling_html_parser import DoclingHtmlParser
from app.modules.parsers.html_parser.html_to_blocks import HtmlToBlocksConverter
from app.modules.parsers.pdf.docling_processor import DoclingProcessor
from app.utils import table_enrichment
from app.utils.llm import LLMNotConfiguredError, LLMUnavailableError, get_llm_for_role
from app.utils.table_enrichment import enhance_tables_with_llm

_TABLE_HTML = (
    "<html><body><h1>Team</h1><table>"
    "<tr><th>Name</th><th>Role</th></tr>"
    "<tr><td>Priya</td><td>Lead</td></tr>"
    "<tr><td>Sam</td><td>Engineer</td></tr>"
    "</table></body></html>"
)


@pytest.fixture(autouse=True)
def _fresh_docling_converter():  # noqa: ANN202
    from app.modules.parsers.pdf import docling_processor

    docling_processor._get_converter.cache_clear()
    yield
    docling_processor._get_converter.cache_clear()


def _unconfigured_config_service() -> MagicMock:
    config_service = MagicMock()
    config_service.get_config = AsyncMock(return_value={})
    return config_service


def _row_texts(container: BlocksContainer) -> list[str]:
    return [
        b.data["row_natural_language_text"]
        for b in container.blocks
        if b.type == BlockType.TABLE_ROW
        and not (b.table_row_metadata and b.table_row_metadata.is_header)
    ]


@pytest.mark.asyncio
async def test_the_config_service_stub_really_has_no_model() -> None:
    with pytest.raises(LLMNotConfiguredError):
        await get_llm_for_role(_unconfigured_config_service(), "indexing")


@pytest.mark.asyncio
async def test_block_tables_index_with_plain_text_when_no_model_is_set_up() -> None:
    container = HtmlToBlocksConverter().convert(_TABLE_HTML)
    logger = MagicMock()

    stats = await enhance_tables_with_llm(container, _unconfigured_config_service(), logger)

    (group,) = [g for g in container.block_groups if g.type == GroupType.TABLE]
    assert group.data["table_summary"] == "A table with 2 rows and columns: Name, Role."
    assert group.data["column_headers"] == ["Name", "Role"]
    assert _row_texts(container) == ["Name: Priya, Role: Lead", "Name: Sam, Role: Engineer"]
    assert stats.failed == 0
    # One line per record, not one per table or row.
    no_model_lines = [c for c in logger.info.call_args_list if "No AI model" in str(c)]
    assert len(no_model_lines) == 1


@pytest.mark.asyncio
async def test_a_header_row_names_the_columns_when_no_model_is_set_up() -> None:
    """Connector block parsers keep the header as a row and join cells with a delimiter."""
    container = HtmlToBlocksConverter().convert(_TABLE_HTML)
    (group,) = [g for g in container.block_groups if g.type == GroupType.TABLE]
    rows = [b for b in container.blocks if b.type == BlockType.TABLE_ROW]
    header = rows[0].model_copy(
        update={"data": {"cells": ["Name", "Role"]}, "table_row_metadata": TableRowMetadata(is_header=True)}
    )
    for row in rows:
        row.data["row_natural_language_text"] = "|".join(row.data["cells"])
    container.blocks.insert(rows[0].index, header)
    for i, block in enumerate(container.blocks):
        block.index = i
    group.children = BlockGroupChildren()
    for block in container.blocks:
        if block.type == BlockType.TABLE_ROW:
            group.children.add_block_index(block.index)
    group.data = {"table_summary": "", "column_headers": []}

    await enhance_tables_with_llm(container, _unconfigured_config_service(), MagicMock())

    assert group.data["column_headers"] == ["Name", "Role"]
    assert _row_texts(container) == ["Name: Priya, Role: Lead", "Name: Sam, Role: Engineer"]


@pytest.mark.asyncio
async def test_parser_row_text_is_kept_when_no_column_names_are_known() -> None:
    container = HtmlToBlocksConverter().convert(_TABLE_HTML)
    (group,) = [g for g in container.block_groups if g.type == GroupType.TABLE]
    group.data["column_headers"] = []
    group.table_metadata.column_names = []
    for block in container.blocks:
        if block.type == BlockType.TABLE_ROW:
            block.data["row_natural_language_text"] = "|".join(block.data["cells"])

    await enhance_tables_with_llm(container, _unconfigured_config_service(), MagicMock())

    assert _row_texts(container) == ["Priya|Lead", "Sam|Engineer"]
    assert group.data["table_summary"] == "A table with 2 rows and columns: unnamed columns."


@pytest.mark.asyncio
async def test_a_configured_model_that_fails_every_table_still_fails_the_record() -> None:
    container = HtmlToBlocksConverter().convert(_TABLE_HTML)
    failing = AsyncMock(side_effect=RuntimeError("provider down"))

    with patch.object(table_enrichment, "invoke_with_structured_output_and_reflection", failing):
        with pytest.raises(RuntimeError, match="All 1 tables failed") as raised:
            await enhance_tables_with_llm(
                container, _unconfigured_config_service(), MagicMock(), llm=MagicMock()
            )
    # The model's own error is kept, so the record's reason can name it.
    assert str(raised.value.__cause__) == "provider down"


@pytest.mark.asyncio
async def test_a_model_that_only_answers_badly_indexes_tables_as_plain_text() -> None:
    from pydantic import BaseModel
    from pydantic import ValidationError as _VE

    class _Shape(BaseModel):
        a: int

    try:
        _Shape.model_validate_json("not json")
    except _VE as e:
        bad = e
    container = HtmlToBlocksConverter().convert(_TABLE_HTML)
    failing = AsyncMock(side_effect=bad)

    with patch.object(table_enrichment, "invoke_with_structured_output_and_reflection", failing):
        stats = await enhance_tables_with_llm(
            container, _unconfigured_config_service(), MagicMock(), llm=MagicMock()
        )
    assert stats.attempted == stats.failed == 1


@pytest.mark.asyncio
async def test_a_model_that_cannot_be_built_still_raises() -> None:
    container = HtmlToBlocksConverter().convert(_TABLE_HTML)
    broken = AsyncMock(side_effect=ValueError("No LLM found"))

    with patch("app.utils.llm.get_llm_for_role", broken):
        with pytest.raises(LLMUnavailableError) as raised:  # an outage of the model, never the file's fault
            await enhance_tables_with_llm(container, _unconfigured_config_service(), MagicMock())
    assert str(raised.value.__cause__) == "No LLM found"


@pytest.mark.asyncio
async def test_docling_tables_index_with_plain_text_when_no_model_is_set_up() -> None:
    log = logging.getLogger("no-model-docling")
    parsed = await DoclingHtmlParser(log, None).parse(_TABLE_HTML.encode(), "t.html")
    doc = DoclingDocument.model_validate_json(parsed.raw_document)

    container = await DoclingProcessor(logger=log, config=_unconfigured_config_service()).create_blocks(doc)

    (group,) = [g for g in container.block_groups if g.type == GroupType.TABLE]
    assert group.data["table_summary"].startswith("A table with ")
    rows = _row_texts(container)
    assert any("Priya" in r and "Lead" in r for r in rows)
    assert any("Sam" in r and "Engineer" in r for r in rows)


def _parse_error() -> Exception:
    from pydantic import BaseModel
    from pydantic import ValidationError as _VE

    class _Shape(BaseModel):
        a: int

    try:
        _Shape.model_validate_json("not json")
    except _VE as e:
        return e
    raise AssertionError("expected a ValidationError")


def _raised_while_handling_a_bad_answer(error: Exception) -> Exception:
    """What the reflection helper raises: a retry's call error, inside ``except parse_error``."""
    try:
        try:
            raise _parse_error()
        except Exception:
            raise error  # noqa: B904 - the implicit context is the point
    except Exception as e:
        assert e.__context__ is not None and e.__cause__ is None
        return e


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [TimeoutError("reflection timed out"), ConnectionError("provider down")],
    ids=["timeout", "outage"],
)
async def test_a_call_that_fails_after_a_bad_answer_still_fails_the_record(error: Exception) -> None:
    # The bad first answer is only the context of the failed retry; the retry's own failure decides.
    raised = _raised_while_handling_a_bad_answer(error)
    container = HtmlToBlocksConverter().convert(_TABLE_HTML)

    with patch.object(
        table_enrichment, "invoke_with_structured_output_and_reflection", AsyncMock(side_effect=raised),
    ), pytest.raises(RuntimeError, match="All 1 tables failed") as info:
        await enhance_tables_with_llm(container, _unconfigured_config_service(), MagicMock(), llm=MagicMock())
    assert info.value.__cause__ is raised


@pytest.mark.asyncio
async def test_an_error_of_unknown_kind_raised_from_a_bad_answer_still_fails_the_record() -> None:
    try:
        raise RuntimeError("classification failed") from _parse_error()
    except RuntimeError as e:
        wrapped = e
    container = HtmlToBlocksConverter().convert(_TABLE_HTML)

    with patch.object(
        table_enrichment, "invoke_with_structured_output_and_reflection", AsyncMock(side_effect=wrapped),
    ), pytest.raises(RuntimeError, match="All 1 tables failed"):
        await enhance_tables_with_llm(container, _unconfigured_config_service(), MagicMock(), llm=MagicMock())


@pytest.mark.asyncio
async def test_a_runaway_reply_raised_from_its_parse_error_is_a_bad_answer() -> None:
    from app.utils.streaming import OversizedNumberError

    try:
        raise OversizedNumberError("a number too long to read") from _parse_error()
    except OversizedNumberError as e:
        runaway = e
    container = HtmlToBlocksConverter().convert(_TABLE_HTML)

    with patch.object(
        table_enrichment, "invoke_with_structured_output_and_reflection", AsyncMock(side_effect=runaway),
    ):
        stats = await enhance_tables_with_llm(container, _unconfigured_config_service(), MagicMock(), llm=MagicMock())
    assert stats.attempted == stats.failed == 1


async def test_a_workbook_formatted_far_below_its_data_is_indexed_without_its_empty_rows() -> None:
    book, out = openpyxl.Workbook(), io.BytesIO()
    for row in (["Name", "Role"], ["Priya", "Lead"]):
        book.active.append(row)
    book.active["A5000"].font = openpyxl.styles.Font(bold=True)
    book.save(out)

    container = (
        await ExcelParser(logging.getLogger("t"), _unconfigured_config_service()).parse(out.getvalue(), "team.xlsx")
    ).block_container

    assert len(_row_texts(container)) == 1


@pytest.mark.parametrize("extension", ["csv", "xlsx"])
async def test_a_spreadsheet_keeps_every_row_and_its_headers(extension: str) -> None:
    config_service = _unconfigured_config_service()
    if extension == "csv":
        parser, content = CSVParser(config_service), b"Name,Role\nPriya,Lead\nSam,Engineer\n"
    else:
        book, out = openpyxl.Workbook(), io.BytesIO()
        for row in (["Name", "Role"], ["Priya", "Lead"], ["Sam", "Engineer"]):
            book.active.append(row)
        book.save(out)
        parser, content = ExcelParser(logging.getLogger("t"), config_service), out.getvalue()

    container = (await parser.parse(content, f"team.{extension}")).block_container

    texts = _row_texts(container)
    assert len(texts) == 2
    for text, cells in zip(texts, (("Name", "Priya", "Role", "Lead"), ("Name", "Sam", "Role", "Engineer")), strict=True):
        assert all(cell in text for cell in cells), text
    [table] = [g for g in container.block_groups if g.type == GroupType.TABLE]
    assert "2 rows" in table.data["table_summary"]
