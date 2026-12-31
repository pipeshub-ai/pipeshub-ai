"""A Word file with a picture or chart Docling could not read says so on its record, on both indexing paths; a chart it
could read is indexed as text."""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from docling_core.types.doc.base import Size
from docling_core.types.doc.document import (
    DoclingDocument,
    DocumentOrigin,
    ImageRef,
    NodeItem,
    PictureClassificationMetaField,
    PictureClassificationPrediction,
    PictureMeta,
    TableCell,
    TableData,
    TabularChartMetaField,
)
from docling_core.types.doc.labels import (
    DocItemLabel,
    GroupLabel,
    PictureClassificationLabel,
)

from app.models.blocks import BlockType
from app.modules.parsers.chart_table_text import CHART_BLOCK_CHARS, MAX_CHART_ROWS
from app.modules.parsers.pdf.docling_processor import DoclingProcessor
from app.modules.parsers.unread_pictures import unread_pictures_metadata
from app.services.parsing.client import ParsingClient
from app.services.parsing.interface import ParserProvider
from app.services.parsing.text_fallback import (
    INDEXING_NOTE_KEY,
    is_clearable_parse_note,
)
from app.utils.user_errors import unread_pictures_note
from tests.unit.events.test_processor import (
    _base_record_dict,
    _collect,
    _make_processor,
)

NOTE = unread_pictures_note()
WORD_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
DECK_MIME = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
PIXEL = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="


def _document(mimetype: str, *, pictures: list[bool]) -> DoclingDocument:
    """A document as Docling hands it over: one paragraph, and a picture per entry, with its image or without."""
    doc = DoclingDocument(name="file", origin=DocumentOrigin(mimetype=mimetype, binary_hash=1, filename="file"))
    doc.add_text(label=DocItemLabel.TEXT, text="Some text.")
    for readable in pictures:
        image = ImageRef(mimetype="image/png", dpi=72, size=Size(width=1, height=1), uri=PIXEL) if readable else None
        doc.add_picture(image=image)
    return doc


def _table(rows: list[list[str]]) -> TableData:
    cells = [
        TableCell(text=text, start_row_offset_idx=r, end_row_offset_idx=r + 1, start_col_offset_idx=c, end_col_offset_idx=c + 1)
        for r, row in enumerate(rows) for c, text in enumerate(row)
    ]
    return TableData(num_rows=len(rows), num_cols=len(rows[0]) if rows else 0, table_cells=cells)


CHART_ROWS = [["", "Sales"], ["Q1", "4.3"], ["Q2", "2.5"]]


def _add_chart(
    doc: DoclingDocument, rows: list[list[str]] | None, *, title: str | None = None, parent: NodeItem | None = None,
) -> None:
    """A native chart as Docling's Word reader hands it over: classified, with its numbers when it could read them."""
    prediction = PictureClassificationPrediction(class_name=PictureClassificationLabel.BAR_CHART)
    doc.add_picture(image=None, parent=parent).meta = PictureMeta(
        classification=PictureClassificationMetaField(predictions=[prediction]),
        tabular_chart=TabularChartMetaField(title=title, chart_data=_table(rows)) if rows is not None else None,
    )


def _docling() -> DoclingProcessor:
    return DoclingProcessor(logging.getLogger(__name__), None)


@pytest.mark.parametrize(("rows", "pictures", "noted"), [
    (CHART_ROWS, [], False),
    (CHART_ROWS, [False], True),  # the chart was read, the picture beside it was not
    (None, [], True),
    ([], [], True),
    ([["", "Sales"], ["Q1", ""]], [], True),  # names, and no value
])
async def test_a_chart_is_noted_only_without_values(rows: list[list[str]] | None, pictures: list[bool], noted: bool) -> None:
    doc = _document(WORD_MIME, pictures=pictures)
    _add_chart(doc, rows)
    container = await _docling().create_blocks(doc)
    assert unread_pictures_metadata(doc, container) == ({INDEXING_NOTE_KEY: NOTE} if noted else {})


async def test_a_word_charts_values_are_indexed_as_text() -> None:
    doc = _document(WORD_MIME, pictures=[])
    _add_chart(doc, CHART_ROWS, title="Sales by quarter")
    doc.add_text(label=DocItemLabel.TEXT, text="After the chart.")
    blocks = (await _docling().create_blocks(doc)).blocks

    assert [block.index for block in blocks] == [0, 1, 2, 3]
    assert [block.type for block in blocks] == [BlockType.TEXT, BlockType.IMAGE, BlockType.TEXT, BlockType.TEXT]
    assert blocks[2].data == (
        "Chart: Sales by quarter (bar chart)\n| Category | Sales |\n| --- | --- |\n| Q1 | 4.3 |\n| Q2 | 2.5 |"
    )
    assert blocks[3].data == "After the chart."


async def test_a_charts_text_stays_in_the_pictures_group() -> None:
    doc = _document(WORD_MIME, pictures=[])
    group = doc.add_group(label=GroupLabel.INLINE)
    doc.add_text(label=DocItemLabel.TEXT, text="Before the chart.", parent=group)
    _add_chart(doc, CHART_ROWS, parent=group)
    container = await _docling().create_blocks(doc)

    assert [block.type for block in container.blocks] == [BlockType.TEXT, BlockType.TEXT, BlockType.IMAGE, BlockType.TEXT]
    assert [block.parent_index for block in container.blocks] == [None, 0, 0, 0]
    assert [(r.start, r.end) for r in container.block_groups[0].children.block_ranges] == [(1, 3)]


async def test_a_long_word_chart_says_how_many_rows_are_indexed() -> None:
    doc = _document(WORD_MIME, pictures=[])
    _add_chart(doc, [["", "Sales"], *([str(i), "1"] for i in range(MAX_CHART_ROWS + 5))])
    blocks = (await _docling().create_blocks(doc)).blocks

    assert all(len(block.data) <= CHART_BLOCK_CHARS for block in blocks if block.type == BlockType.TEXT)
    assert blocks[-1].data.endswith(f"Only the first {MAX_CHART_ROWS} of this chart's {MAX_CHART_ROWS + 5} rows are indexed.")


async def test_a_decks_chart_gets_no_second_text() -> None:
    doc = _document(DECK_MIME, pictures=[])
    _add_chart(doc, CHART_ROWS)
    blocks = (await _docling().create_blocks(doc)).blocks
    assert [block.type for block in blocks] == [BlockType.TEXT, BlockType.IMAGE]


def test_a_later_parse_may_clear_the_note() -> None:
    assert is_clearable_parse_note(NOTE)


@pytest.mark.parametrize(("pictures", "noted"), [([], False), ([True], False), ([False], True), ([True, False], True)])
async def test_the_in_process_path_notes_the_record(pictures: list[bool], noted: bool) -> None:
    proc, _, graph, _ = _make_processor()
    graph.get_document.return_value = _base_record_dict(mimeType=WORD_MIME)
    graph.update_node = AsyncMock(return_value=True)
    proc.docling_processor = MagicMock(
        parse_document=AsyncMock(return_value=_document(WORD_MIME, pictures=pictures)),
        create_blocks=_docling().create_blocks,
    )
    with patch("app.events.processor.IndexingPipeline") as pipeline:
        pipeline.return_value = MagicMock(apply=AsyncMock())
        events = await _collect(proc.process_docx_document("a.docx", "rec-1", 1, "upload", "org-1", b"docx", "vr-1"))

    assert [e.event for e in events] == ["parsing_complete", "indexing_complete"]
    notes = [c.args[2]["indexingNote"] for c in graph.update_node.await_args_list if "indexingNote" in c.args[2]]
    assert notes == ([NOTE] if noted else [])
    assert ("rec-1" in proc.fallback_noted) is noted  # so the end of the run keeps the note it just wrote


@pytest.mark.parametrize(("mimetype", "pictures", "noted"), [
    (WORD_MIME, [True, False], True),
    (WORD_MIME, [True], False),
    # A deck's chart is a picture without an image too, and its text is indexed beside it.
    (DECK_MIME, [False], False),
])
async def test_the_parsing_service_path_hands_over_the_note(mimetype: str, pictures: list[bool], noted: bool) -> None:
    body = {
        "success": True, "block_container": None, "provider_used": "docling", "metadata": {"record_name": "file"},
        "raw_document": _document(mimetype, pictures=pictures).model_dump_json(),
    }
    answer = httpx.Response(200, json=body, request=httpx.Request("POST", "http://parsing/api/v1/parse"))
    client = ParsingClient(service_url="http://parsing:8092", max_retries=1)
    with (
        patch.object(client, "_post_multipart", new=AsyncMock(return_value=answer)),
        patch.object(client, "_get_docling_processor", return_value=_docling()),
    ):
        result = await client.parse(file_content=b"x", record_name="file", provider=ParserProvider.DOCLING)

    assert result.metadata.get(INDEXING_NOTE_KEY) == (NOTE if noted else None)
    assert result.metadata["record_name"] == "file"
