"""A block is indexed under its record's title, the headings above it and its table's caption; it is stored as itself."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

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
    return MagicMock(id="rec-1", virtual_record_id="vr-1", org_id="org-1", record_name=name, semantic_metadata=None,
                     block_containers=BlocksContainer(blocks=blocks, block_groups=groups or []))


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
