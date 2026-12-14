"""The parsing-service path writes the row cap's note on the record, as the in-process path does, and a later
version under the cap drops it."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from app.models.blocks import BlockGroup, BlocksContainer, DataFormat, GroupType
from tests.unit.events.test_orchestrator_flow import (
    _indexing_sink,
    _make_event_processor,
    _service_parsing_client,
)

CUT = {"indexed": 20000, "total": 440000, "where": ""}


def _container(cut: bool) -> BlocksContainer:
    data = {"table_summary": "x", "column_headers": ["A"], **({"row_cap": CUT} if cut else {})}
    return BlocksContainer(blocks=[], block_groups=[BlockGroup(index=0, type=GroupType.TABLE, format=DataFormat.JSON, data=data)])


async def _note_handed_to_the_status_write(cut: bool) -> object:
    client = _service_parsing_client()
    client.parse.return_value.block_container = _container(cut)
    client.parse.return_value.metadata = {}
    ep = _make_event_processor(parsing_client=client, extraction_client=MagicMock(), sink_orchestrator=_indexing_sink())
    ep._persist_parsing_completed = AsyncMock()  # type: ignore[method-assign]
    _ = [e async for e in ep._orchestrate_via_services(
        record_id="rec-1", org_id="org-1", virtual_record_id="v-1", record_name="big.csv", mime_type="text/csv",
        extension="csv", event_type="newRecord", prev_virtual_record_id=None, file_content=b"A\n1\n", content_rev="rev-a",
    )]
    return ep._persist_parsing_completed.await_args.args[3]


async def test_the_service_path_hands_the_row_cap_note_to_the_status_write() -> None:
    assert await _note_handed_to_the_status_write(cut=True) == (
        "Indexed the first 20,000 of 440,000 rows. Split the file into smaller files to index the rest."
    )


async def test_a_table_under_the_cap_hands_no_note() -> None:
    assert await _note_handed_to_the_status_write(cut=False) is None


async def test_a_later_version_under_the_cap_clears_the_old_note_and_leaves_others() -> None:
    ep = _make_event_processor(parsing_client=MagicMock(), extraction_client=MagicMock(), sink_orchestrator=MagicMock())
    ep.update_record_fields = AsyncMock(return_value=True)
    old = "Indexed the first 20,000 of 440,000 rows. Split the file into smaller files to index the rest."

    await ep._persist_parsing_completed({"_key": "r", "indexingNote": old}, None, None, None)
    assert ep.update_record_fields.await_args.args[1]["indexingNote"] is None

    await ep._persist_parsing_completed({"_key": "r", "indexingNote": "Indexed before the 500-page limit"}, None, None, None)
    assert "indexingNote" not in ep.update_record_fields.await_args.args[1]
