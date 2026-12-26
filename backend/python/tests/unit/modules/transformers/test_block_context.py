"""A block is indexed under its record's title, the headings above it and its table's caption; it is stored as itself."""

from __future__ import annotations

import re
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.documents import Document

from app.models.blocks import (
    Block,
    BlockGroup,
    BlocksContainer,
    BlockSubType,
    BlockType,
    CitationMetadata,
    DataFormat,
    GroupType,
    TableMetadata,
)
from app.modules.transformers import vectorstore as vsmod
from app.modules.transformers.block_context import block_contexts
from app.modules.transformers.transformer import ReconciliationContext
from tests.unit.modules.transformers.test_vectorstore_deep import _make_vectorstore
from tests.unit.modules.transformers.test_write_work_counts import World, make_store


def _md(index: int, text: str, sub_type: BlockSubType | None = None) -> Block:
    return Block(index=index, type=BlockType.TEXT, format=DataFormat.MARKDOWN, data=text, sub_type=sub_type)


def _row(index: int, text: str, group: int = 0) -> Block:
    return Block(index=index, type=BlockType.TABLE_ROW, format=DataFormat.JSON, parent_index=group,
                 data={"row_natural_language_text": text})


def test_a_terse_block_gets_the_record_title_and_the_headings_above_it() -> None:
    blocks = [
        _md(0, "# Study protocol\nType: protocol"),
        _md(1, "## Dosing\nThe dose is given weekly."),
        _md(2, "### Key parameters"),
        _md(3, "Washout: 16 weeks."),
        _md(4, "## Safety"),
        _md(5, "No events."),
    ]
    by_block, _ = block_contexts("Saltrimab protocol SAL-157.md", blocks, [])
    assert by_block[0] == "Saltrimab protocol SAL-157.md"
    assert by_block[3] == "Saltrimab protocol SAL-157.md > Study protocol > Dosing > Key parameters"
    assert by_block[5] == "Saltrimab protocol SAL-157.md > Study protocol > Safety", "a sibling heading closes the one before"


def test_a_heading_that_repeats_the_title_is_left_out() -> None:
    blocks = [_md(0, "# Saltrimab Investigator's Brochure (SAL-157)\nType: brochure"), _md(1, "Washout: 16 weeks.")]
    by_block, _ = block_contexts("Saltrimab Investigators Brochure (SAL-157) [011].md", blocks, [])
    assert by_block[1] == "Saltrimab Investigators Brochure (SAL-157) [011].md"


def test_a_heading_without_a_level_is_a_sibling_and_a_cited_section_wins() -> None:
    blocks = [
        _md(0, "## Overview"),
        Block(index=1, type=BlockType.TEXT, format=DataFormat.TXT, data="Background", sub_type=BlockSubType.HEADING),
        _md(2, "Plain text."),
        Block(index=3, type=BlockType.TEXT, format=DataFormat.TXT, data="x",
              citation_metadata=CitationMetadata(section_title="settings.retention.days")),
        Block(index=4, type=BlockType.TEXT, format=DataFormat.TXT, data="# of patients: 30"),
    ]
    by_block, _ = block_contexts(None, blocks, [])
    assert by_block[2] == "Background"
    assert by_block[3] == "settings.retention.days"
    assert 5 not in by_block and by_block[4] == "Background", "a '#' in plain text opens no section"


def test_a_row_gets_the_caption_and_only_the_columns_its_text_leaves_out() -> None:
    table = BlockGroup(index=0, type=GroupType.TABLE, name="Key parameters, SAL-157",
                       table_metadata=TableMetadata(column_names=["Parameter", "Value", "Unit"], captions=["Table 3"]))
    blocks = [_md(0, "## Design"), _row(1, "Parameter: Washout, Value: 16"), _row(2, "Table 3 Parameter: Dose, Value: 250")]
    by_block, by_group = block_contexts("SAL-157 brochure", blocks, [table])
    assert by_block[1] == "SAL-157 brochure > Design > Table 3 > Key parameters, SAL-157 > Unit"
    assert by_block[2] == "SAL-157 brochure > Design > Key parameters, SAL-157 > Unit"
    assert by_group[0] == "SAL-157 brochure > Design > Table 3 > Key parameters, SAL-157"


def test_no_title_and_no_heading_gives_no_context() -> None:
    assert block_contexts("", [_md(0, "text")], []) == ({}, {})
    assert block_contexts(MagicMock(), [_md(0, "text")], []) == ({}, {}), "a record name that is not text is ignored"


def _record(blocks: list[Block], groups: list[BlockGroup] | None = None, name: str = "Saltrimab brochure SAL-157") -> MagicMock:
    # No md5: no copy can share its points, so its name may lead them.
    return MagicMock(id="rec-1", virtual_record_id="vr-1", org_id="org-1", record_name=name, md5_hash=None,
                     semantic_metadata=None, block_containers=BlocksContainer(blocks=blocks, block_groups=groups or []))


@pytest.mark.asyncio
async def test_the_embedded_text_carries_the_context_and_the_stored_text_stays_the_block() -> None:
    blocks = [_md(0, "## Key parameters"), _md(1, "Washout: 16 weeks.")]
    vs = _make_vectorstore()
    vs.get_embedding_model_instance = AsyncMock(return_value=False)
    vs._create_embeddings = AsyncMock()
    record = _record(blocks)

    await vs.index_documents(record.block_containers, "org-1", "rec-1", "vr-1", record=record)

    washout = [d for d in vs._create_embeddings.call_args[0][0] if d.metadata["blockIndex"] == 1]
    assert [d.page_content for d in washout] == ["Washout: 16 weeks."]
    assert vsmod._indexed_text(washout[0]) == "Saltrimab brochure SAL-157 > Key parameters\nWashout: 16 weeks."
    assert blocks[1].data == "Washout: 16 weeks."


@pytest.mark.asyncio
async def test_a_changed_block_keeps_the_context_of_its_unchanged_heading() -> None:
    blocks = [_md(0, "## Key parameters"), _md(1, "Washout: 16 weeks.")]
    vs = _make_vectorstore()
    vs.get_embedding_model_instance = AsyncMock(return_value=False)
    vs._process_document_chunks = AsyncMock()
    vs.delete_blocks_by_ids = AsyncMock()
    record = _record(blocks)
    ctx = MagicMock(record=record, reconciliation_context=ReconciliationContext(
        blocks_to_index_ids={blocks[1].id}, block_ids_to_delete=set()))

    await vs.apply(ctx)

    [doc] = vs._process_document_chunks.call_args[0][0]
    assert vsmod._indexed_text(doc) == "Saltrimab brochure SAL-157 > Key parameters\nWashout: 16 weeks."


def test_a_text_that_leaves_no_room_goes_without(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PIPESHUB_EMBED_TOKEN_LIMIT", "40")
    short = Document(page_content="Washout: 16 weeks.", metadata={"blockType": "text", "blockIndex": 0, "isBlockGroup": False})
    long = Document(page_content="word " * 40, metadata={"blockType": "text", "blockIndex": 0, "isBlockGroup": False})
    code = Document(page_content="x = 1", metadata={"blockType": "code", "blockIndex": 0, "isBlockGroup": False})
    container = BlocksContainer(blocks=[_md(0, "Washout: 16 weeks.")], block_groups=[])
    vsmod._add_index_context([short, long, code], "SAL-157 brochure", container, None)
    assert short.metadata[vsmod._INDEX_CONTEXT] == "SAL-157 brochure"
    assert vsmod._INDEX_CONTEXT not in long.metadata
    assert vsmod._INDEX_CONTEXT not in code.metadata, "a code unit carries its own context line"


def test_a_long_context_is_cut_to_its_budget() -> None:
    doc = Document(page_content="Washout: 16 weeks.", metadata={"blockType": "text", "blockIndex": 0, "isBlockGroup": False})
    container = BlocksContainer(blocks=[_md(0, "Washout: 16 weeks.")], block_groups=[])
    vsmod._add_index_context([doc], " ".join(f"word{i}" for i in range(400)), container, None)
    assert vsmod._token_len(doc.metadata[vsmod._INDEX_CONTEXT]) <= vsmod._CONTEXT_MAX_TOKENS


@pytest.mark.usefixtures("bound_org")
async def test_dense_and_sparse_embed_the_context_but_the_point_stores_only_the_block() -> None:
    world = World()
    vs = make_store(world)
    dense: list[str] = []
    sparse: list[str] = []

    async def embed(texts: list[str], record_id: str, witnessed: list | None = None, **_kw: object) -> list[list[float]]:
        dense.extend(texts)
        return [[0.5] * 8 for _ in texts]

    async def bm25(texts: list[str]) -> list[None]:
        sparse.extend(texts)
        return [None] * len(texts)

    vs._embed_documents_with_retry = AsyncMock(side_effect=embed)
    vs._compute_sparse_embeddings = AsyncMock(side_effect=bm25)
    meta = {"blockId": "b1", "virtualRecordId": "vr-1", "orgId": "org-1", "isBlock": True}
    plain = Document(page_content="Washout: 16 weeks.", metadata=dict(meta))
    with_context = Document(page_content="Washout: 16 weeks.", metadata={**meta, vsmod._INDEX_CONTEXT: "SAL-157 brochure"})

    await vs._write_and_verify([with_context], "rec-1", "c")

    assert dense == sparse == ["SAL-157 brochure\nWashout: 16 weeks."]
    [point] = world.stored.values()
    assert point.payload["page_content"] == "Washout: 16 weeks."
    assert vsmod._INDEX_CONTEXT not in point.payload["metadata"]
    assert point.id == vsmod.deterministic_point_id(plain.metadata, plain.page_content), "the point id does not move"


# --- Round 5: the product's own parsers, spreadsheets, shared points, the token budget ------------------------------

_CHAPTERS_MD = (
    "# Chapter 1 Dosing\n\nIntro.\n\n## 1.2 Saltrimab dose\n\nWeekly.\n\n### 1.2.1 Key parameters\n\n- Washout: 16 weeks.\n\n"
    "# Appendix B Safety\n\n| Parameter | Value |\n|---|---|\n| SAEs | 3 |\n\n## B.1 Deaths\n### B.1.1 Listing\n\nNone reported.\n"
)


def _paths(container: BlocksContainer, name: str | None = "Brochure") -> tuple[dict[int, str], list[Block]]:
    by_block, _ = block_contexts(name, container.blocks, container.block_groups)
    return by_block, container.blocks


def test_the_markdown_parser_keeps_each_heading_level() -> None:
    """A heading followed by a list, table or another heading is emitted on its own; it must keep its level, or the path
    drops its parents or keeps a parent from another chapter."""
    from app.modules.parsers.markdown.markdown_to_blocks import (
        convert_markdown_to_blocks,
    )

    by_block, blocks = _paths(convert_markdown_to_blocks(_CHAPTERS_MD))
    washout = next(b.index for b in blocks if b.data == "Washout: 16 weeks.")
    row = next(b.index for b in blocks if b.type == BlockType.TABLE_ROW)
    # The parser merges a heading into the paragraph after it; that block's own heading is in its text.
    listing = next(b.index for b in blocks if b.data == "### B.1.1 Listing\nNone reported.")
    assert by_block[washout] == "Brochure > Chapter 1 Dosing > 1.2 Saltrimab dose > 1.2.1 Key parameters"
    assert by_block[row] == "Brochure > Appendix B Safety"
    assert by_block[listing] == "Brochure > Appendix B Safety > B.1 Deaths"
    assert all("#" not in str(b.data) for b in blocks if b.sub_type == BlockSubType.HEADING), "the level is not in the text"


def test_the_html_parser_keeps_each_heading_level() -> None:
    from app.modules.parsers.html_parser.html_to_blocks import HtmlToBlocksConverter

    html = ("<h1>Chapter 1 Dosing</h1><p>Intro.</p><h2>1.2 Saltrimab dose</h2><p>Weekly.</p><h3>1.2.1 Key parameters</h3>"
            "<ul><li>Washout: 16 weeks.</li></ul><h1>Appendix B Safety</h1><table><tr><th>Parameter</th><th>Value</th></tr>"
            "<tr><td>SAEs</td><td>3</td></tr></table>")
    by_block, blocks = _paths(HtmlToBlocksConverter().convert(html))
    washout = next(b.index for b in blocks if isinstance(b.data, str) and "Washout" in b.data)
    row = next(b.index for b in blocks if b.type == BlockType.TABLE_ROW)
    assert by_block[washout] == "Brochure > Chapter 1 Dosing > 1.2 Saltrimab dose > 1.2.1 Key parameters"
    assert by_block[row] == "Brochure > Appendix B Safety"


def test_a_docling_section_header_carries_its_level() -> None:
    """DOCX and PDF go through Docling, whose section headers carry a level; without it they were plain text."""
    from app.utils.converters.docling_doc_to_blocks import heading_level_of

    assert heading_level_of({"label": "section_header", "level": 2}) == 2
    assert heading_level_of({"label": "section_header"}) == 1
    assert heading_level_of({"label": "title"}) == 0
    assert heading_level_of({"label": "text"}) is None
    blocks = [Block(index=0, type=BlockType.TEXT, format=DataFormat.TXT, data="Dosing", heading_level=1),
              Block(index=1, type=BlockType.TEXT, format=DataFormat.TXT, data="Key parameters", heading_level=2),
              Block(index=2, type=BlockType.TEXT, format=DataFormat.TXT, data="Washout: 16 weeks.")]
    assert block_contexts(None, blocks, [])[0][2] == "Dosing > Key parameters"


def test_a_heading_is_dropped_only_when_it_repeats_the_title_on_token_boundaries() -> None:
    blocks = [_md(0, "## Dose\nx"), _md(1, "250 mg")]
    assert block_contexts("Overdose guidance SAL-157", blocks, [])[0][1] == "Overdose guidance SAL-157 > Dose"
    blocks = [_md(0, "## 1\nx"), _md(1, "250 mg")]
    assert block_contexts("Overdose guidance SAL-157", blocks, [])[0][1] == "Overdose guidance SAL-157 > 1"
    blocks = [_md(0, "# Saltrimab Investigator's Brochure (SAL-157)\nx"), _md(1, "250 mg")]
    assert block_contexts("Saltrimab Investigators Brochure (SAL-157) [011].md", blocks, [])[0][1] == (
        "Saltrimab Investigators Brochure (SAL-157) [011].md")


def test_a_spreadsheet_row_gets_its_sheet_name_and_headers() -> None:
    """The Excel, xls and CSV parsers keep the sheet on a SHEET group and the headers in the table's data."""
    sheet = BlockGroup(index=0, name="Spares", type=GroupType.SHEET, data={"sheet_name": "Spares", "table_count": 1})
    table = BlockGroup(index=1, name=None, type=GroupType.TABLE, parent_index=0,
                       table_metadata=TableMetadata(num_of_rows=1, num_of_cols=3, num_of_cells=3),
                       data={"column_headers": ["Part", "Bin", "Unit cost"], "sheet_name": "Spares", "sheet_number": 1})
    row = Block(index=0, type=BlockType.TABLE_ROW, parent_index=1,
                data={"row_natural_language_text": "Rosemere bearing is kept in B-14 at 4.20.", "sheet_name": "Spares"})
    csv_table = BlockGroup(index=2, type=GroupType.TABLE, data={"column_headers": ["Part", "Bin"]})
    csv_row = Block(index=1, type=BlockType.TABLE_ROW, parent_index=2, data={"row_natural_language_text": "Part: Axle, Bin: C-2"})
    by_block, by_group = block_contexts("registry.xlsx", [row, csv_row], [sheet, table, csv_table])
    assert by_block[0] == "registry.xlsx > Spares > Part, Bin, Unit cost"
    assert by_block[1] == "registry.xlsx", "headers already in the row are not repeated"
    assert by_group[1] == "registry.xlsx > Spares"


async def _embedded_texts(record: MagicMock) -> list[str]:
    vs = _make_vectorstore()
    vs.get_embedding_model_instance = AsyncMock(return_value=False)
    vs._create_embeddings = AsyncMock()
    await vs.index_documents(record.block_containers, "org-1", record.id, "vr-1", record=record)
    return sorted(vsmod._indexed_text(d) for d in vs._create_embeddings.call_args[0][0])


@pytest.mark.asyncio
async def test_a_point_twin_copies_can_share_carries_no_record_name() -> None:
    """A copy with the same bytes takes its twin's points, so a point of a record that can have twins is embedded
    from its content alone, never under the record's name."""
    def container() -> BlocksContainer:
        return BlocksContainer(blocks=[_md(0, "## Key parameters"), _md(1, "Washout: 16 weeks.")], block_groups=[])

    first = MagicMock(id="rec-a", record_name="Confidential reorg plan Lisbon.md", md5_hash="5d41402a",
                      semantic_metadata=None, block_containers=container())
    alone = MagicMock(id="rec-b", record_name="zz weekly notes.md", md5_hash="5d41402a",
                      semantic_metadata=None, block_containers=container())
    shared, own = await _embedded_texts(first), await _embedded_texts(alone)
    assert shared == own
    words = {w.casefold() for w in re.findall(r"\w+", "Confidential reorg plan Lisbon.md")}
    assert not words & {w.casefold() for text in shared for w in re.findall(r"\w+", text)}
    assert "Key parameters\nWashout: 16 weeks." in shared


@pytest.mark.asyncio
async def test_a_record_that_cannot_have_twins_keeps_its_name() -> None:
    record = MagicMock(id="rec-c", record_name="Saltrimab brochure SAL-157", md5_hash=None, semantic_metadata=None,
                       block_containers=BlocksContainer(blocks=[_md(0, "Washout: 16 weeks.")], block_groups=[]))
    assert await _embedded_texts(record) == ["Saltrimab brochure SAL-157\nWashout: 16 weeks."]


def test_batches_are_sized_with_the_context() -> None:
    """A provider bounded by characters or tokens sees the context too: without it a batch could pass its budget."""
    meta = {"blockType": "text", "blockIndex": 0, "isBlockGroup": False, vsmod._INDEX_CONTEXT: "word " * 40}
    docs = [Document(page_content="Washout: 16 weeks.", metadata=dict(meta)) for _ in range(4)]
    one = len(vsmod._indexed_text(docs[0]))
    assert [len(b) for _, b in vsmod._batch_documents_by_size(docs, 10, one * 2)] == [2, 2]
    tokens = vsmod._token_len(vsmod._indexed_text(docs[0]))
    assert [len(b) for _, b in vsmod._batch_documents_by_tokens(docs, 10, tokens * 2)] == [2, 2]


@pytest.mark.asyncio
async def test_a_repacked_batch_counts_the_context() -> None:
    from app.services.llm_gateway.rate_bucket import RepackNeeded

    vs = _make_vectorstore()
    doc = Document(page_content="Washout: 16 weeks.", metadata={vsmod._INDEX_CONTEXT: "word " * 40})
    seen: list[int] = []

    def parts(items: list, limit: int, dimension: str, *, tokens_of: object) -> list:
        seen.extend(tokens_of(d) for d in items)
        return []

    with patch.object(vsmod.embed_admission, "repack_parts", side_effect=parts):
        await vs._embed_repacked([doc], [None], RepackNeeded(10, "tokens"), "rec-1", "c", None, None, MagicMock())
    assert seen == [vsmod._token_len(vsmod._indexed_text(doc))]


def test_an_image_description_gets_the_context() -> None:
    doc = Document(page_content="A bar chart of enrolment by site.", metadata={"blockType": "image", "blockIndex": 1,
                                                                             "isBlockGroup": False})
    container = BlocksContainer(blocks=[_md(0, "## Enrolment"), Block(index=1, type=BlockType.IMAGE, data={"uri": "x"})],
                                block_groups=[])
    vsmod._add_index_context([doc], None, container, None)
    assert doc.metadata[vsmod._INDEX_CONTEXT] == "Enrolment"


def test_pdf_headings_are_levelled_by_font_size() -> None:
    """The text-layer PDF reader marks headings by weight or size but names no level: size ranks them."""
    from app.modules.parsers.pdf.pdfplumber_opencv_processor import set_heading_levels

    chapter, section, minor, other_chapter = (Block(index=i, type=BlockType.TEXT, data=t, sub_type=BlockSubType.HEADING)
                                              for i, t in enumerate(["1 Dosing", "1.2 Dose", "Key parameters", "2 Safety"]))
    set_heading_levels([(chapter, 18.0), (section, 14.04), (minor, 11.0), (other_chapter, 17.98)])
    assert [chapter.heading_level, section.heading_level, minor.heading_level, other_chapter.heading_level] == [1, 2, 3, 1]
    washout = Block(index=4, type=BlockType.TEXT, data="Washout: 16 weeks.")
    assert block_contexts(None, [chapter, section, minor, washout], [])[0][4] == "1 Dosing > 1.2 Dose > Key parameters"


def _parsed(kind: str, name: str) -> BlocksContainer:
    if kind.startswith("json"):
        from app.modules.parsers.json.json_parser import JSONParser

        if kind == "json-array":
            return JSONParser().parse_data([{"part": "axle", "bin": "C-2"}, {"part": "hub", "bin": "C-3"}], name)
        return JSONParser().parse_data({"timeout": 30, "retries": 4, "db": {"host": "db-1", "port": 5432}}, name)
    from app.modules.parsers.yaml.structural_yaml_parser import StructuralYAMLParser

    text = "timeout: 30\nretries: 4\ndb:\n  host: db-1\n  port: {{ port }}\n"
    return StructuralYAMLParser().parse_text(text, name, None).container


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["json", "json-array", "yaml"])
async def test_twin_copies_of_a_structured_file_embed_the_same_text(kind: str) -> None:
    """A parser that fell back to the record name for a section (top-level JSON and YAML values) put the name in the
    context of points a twin with another name shares."""
    secret = "Confidential reorg plan Lisbon"

    def record(name: str) -> MagicMock:
        return MagicMock(id="rec", record_name=name, md5_hash="5d41402a", semantic_metadata=None,
                         block_containers=_parsed(kind, name))

    ext = kind.split("-")[0]
    first, alone = await _embedded_texts(record(f"{secret}.{ext}")), await _embedded_texts(record(f"zz weekly notes.{ext}"))
    assert first == alone
    words = {w.casefold() for w in re.findall(r"\w+", secret)}
    assert not words & {w.casefold() for text in first for w in re.findall(r"\w+", text)}, first


@pytest.mark.asyncio
async def test_the_pdf_reader_levels_its_headings_when_it_builds_blocks() -> None:
    """Through ``create_blocks`` itself, not only the helper: a larger heading sits above a smaller one."""
    from app.modules.parsers.pdf.pdfplumber_opencv_processor import (
        LayoutRegion,
        LayoutRegionType,
        ParsedPageData,
        PDFPlumberOpenCVProcessor,
    )

    def text(y: int, value: str, size: float) -> LayoutRegion:
        return LayoutRegion(type=LayoutRegionType.TEXT, bbox=(0, y, 300, y + 20), text=value, font_size=size)

    regions = [text(0, "1 Dosing", 18.0), text(40, "1.2 Key parameters", 14.0),
               *(text(80 + 30 * i, f"Body line {i} of the dosing section.", 10.0) for i in range(5))]
    page = ParsedPageData(page_number=1, width=612.0, height=792.0, regions=regions)
    container = await PDFPlumberOpenCVProcessor(logger=MagicMock(), config=MagicMock()).create_blocks([page])
    levels = {b.data: b.heading_level for b in container.blocks if b.sub_type == BlockSubType.HEADING}
    assert levels == {"1 Dosing": 1, "1.2 Key parameters": 2}


def test_a_document_title_stays_above_its_sections() -> None:
    """A Docling title is level 0: the first section header must not pop it off the path."""
    blocks = [Block(index=0, type=BlockType.TEXT, format=DataFormat.TXT, data="Study report SAL-157", heading_level=0),
              Block(index=1, type=BlockType.TEXT, format=DataFormat.TXT, data="Dosing", heading_level=1),
              Block(index=2, type=BlockType.TEXT, format=DataFormat.TXT, data="Washout: 16 weeks.")]
    assert block_contexts(None, blocks, [])[0][2] == "Study report SAL-157 > Dosing"


def test_the_level_on_the_block_wins_over_a_heading_mark() -> None:
    blocks = [_md(0, "# Chapter 1"), Block(index=1, type=BlockType.TEXT, format=DataFormat.MARKDOWN, data="# Key parameters",
                                           heading_level=2), _md(2, "Washout: 16 weeks.")]
    assert block_contexts(None, blocks, [])[0][2] == "Chapter 1 > Key parameters"


@pytest.mark.parametrize("source", ["sheet group", "table data"])
def test_a_row_finds_its_sheet_from_either_source(source: str) -> None:
    sheet = BlockGroup(index=0, name="Spares", type=GroupType.SHEET)
    data = {"column_headers": ["Part", "Bin"]} | ({"sheet_name": "Spares"} if source == "table data" else {})
    table = BlockGroup(index=1, type=GroupType.TABLE, parent_index=0 if source == "sheet group" else None, data=data)
    row = Block(index=0, type=BlockType.TABLE_ROW, parent_index=1, data={"row_natural_language_text": "Part: Axle, Bin: C-2"})
    groups = [sheet, table] if source == "sheet group" else [table]
    assert block_contexts(None, [row], groups)[0][0] == "Spares"


@pytest.mark.asyncio
async def test_a_code_snippet_in_a_shared_document_is_not_headed_by_the_record() -> None:
    """A snippet with no named group above it was led by the record's name and path, in its stored text."""
    secret = "Confidential reorg plan Lisbon"

    def record(name: str) -> MagicMock:
        snippet = Block(index=0, type=BlockType.TEXT, sub_type=BlockSubType.CODE, format=DataFormat.CODE,
                        data="def washout_weeks():\n    return 16\n")
        return MagicMock(id="rec", record_name=name, external_record_id=f"/{name}", md5_hash="5d41402a",
                         semantic_metadata=None, block_containers=BlocksContainer(blocks=[snippet], block_groups=[]))

    first, alone = await _embedded_texts(record(f"{secret}.md")), await _embedded_texts(record("zz weekly notes.md"))
    assert first == alone
    words = {w.casefold() for w in re.findall(r"\w+", secret)}
    assert not words & {w.casefold() for text in first for w in re.findall(r"\w+", text)}, first


def test_a_heading_merged_with_its_paragraph_is_not_filed_under_the_peer_section_before_it() -> None:
    from app.modules.parsers.markdown.markdown_to_blocks import (
        convert_markdown_to_blocks,
    )

    container = convert_markdown_to_blocks("# Dosing\nWeekly.\n\n# Safety\nNo events.\n")
    by_block, _ = block_contexts("Brochure", container.blocks, container.block_groups)
    safety = next(b.index for b in container.blocks if "No events." in b.data)
    assert by_block[safety] == "Brochure", by_block


def test_a_heading_block_carries_its_ancestors_not_the_sibling_it_replaces() -> None:
    blocks = [_md(0, "# Guide"), _md(1, "## Setup"), _md(2, "Install."), _md(3, "## Usage\nRun it.")]
    by_block, _ = block_contexts("Manual", blocks, [])
    assert by_block[3] == "Manual > Guide"


def test_the_html_document_title_stays_above_every_h1() -> None:
    from app.modules.parsers.html_parser.html_to_blocks import HtmlToBlocksConverter

    container = HtmlToBlocksConverter().convert(
        "<html><head><title>SAL157 study</title></head><body><h1>Dosing</h1><ul><li>16 weeks</li></ul></body></html>"
    )
    title = next(b for b in container.blocks if b.data == "SAL157 study")
    assert title.heading_level == 0
    by_block, _ = block_contexts(None, container.blocks, container.block_groups)
    item = next(b.index for b in container.blocks if "16 weeks" in (b.data or ""))
    assert by_block[item] == "SAL157 study > Dosing", by_block


def test_the_context_line_is_left_off_when_the_models_own_count_says_it_does_not_fit() -> None:
    def count(texts: list[str]) -> list[int]:
        return [40 + len(text) for text in texts]  # 40 prompt tokens, one token a character

    text = "x" * 50  # 90 tokens on its own: fits a 100-token window
    blocks = [_md(0, "# Heading twelve"), _md(1, text)]
    docs = [Document(page_content=text, metadata={"blockType": "text", "blockIndex": 1, "isBlockGroup": False})]
    calls: list[int] = []

    def counted(texts: list[str]) -> list[int]:
        calls.append(len(texts))
        return count(texts)

    vsmod._add_index_context(docs, None, BlocksContainer(blocks=blocks, block_groups=[]), vsmod._Window(100, counted))
    assert vsmod._INDEX_CONTEXT not in docs[0].metadata  # with "Heading twelve\n": 65 characters (cl100k fits), 105 tokens
    assert calls == [1]
    roomy = [Document(page_content=text, metadata={"blockType": "text", "blockIndex": 1, "isBlockGroup": False})]
    vsmod._add_index_context(roomy, None, BlocksContainer(blocks=blocks, block_groups=[]), vsmod._Window(200, count))
    assert roomy[0].metadata[vsmod._INDEX_CONTEXT] == "Heading twelve"
