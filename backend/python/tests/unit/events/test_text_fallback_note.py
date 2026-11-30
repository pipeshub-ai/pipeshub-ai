"""A record indexed as plain text carries the note; a later clean parse drops it."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.parsing.text_fallback import indexed_as_text_note
from tests.unit.events.test_orchestrator_flow import (
    _indexing_sink,
    _make_event_processor,
    _service_parsing_client,
)

NOTE = indexed_as_text_note("json")


async def _persist(ep, doc: dict, note: str | None) -> dict:
    ep.update_record_fields = AsyncMock(return_value=True)
    await ep._persist_parsing_completed(doc, None, None, note)
    return ep.update_record_fields.await_args.args[1]


@pytest.mark.asyncio
async def test_the_note_is_written_with_the_parsing_status() -> None:
    ep = _make_event_processor(parsing_client=MagicMock(), extraction_client=MagicMock(), sink_orchestrator=MagicMock())
    fields = await _persist(ep, {"_key": "r"}, NOTE)
    assert fields["indexingNote"] == NOTE
    assert fields["parsingStatus"] == "COMPLETED"


@pytest.mark.asyncio
async def test_a_clean_parse_clears_its_own_old_note_only() -> None:
    ep = _make_event_processor(parsing_client=MagicMock(), extraction_client=MagicMock(), sink_orchestrator=MagicMock())
    assert (await _persist(ep, {"_key": "r", "indexingNote": NOTE}, None))["indexingNote"] is None
    other = await _persist(ep, {"_key": "r", "indexingNote": "Indexed before the 500-page limit"}, None)
    assert "indexingNote" not in other


@pytest.mark.asyncio
async def test_the_service_path_hands_the_parsers_note_to_the_status_write() -> None:
    client = _service_parsing_client()
    client.parse.return_value.metadata = {"indexing_note": NOTE}
    ep = _make_event_processor(parsing_client=client, extraction_client=MagicMock(), sink_orchestrator=_indexing_sink())
    ep._persist_parsing_completed = AsyncMock()  # type: ignore[method-assign]
    _ = [e async for e in ep._orchestrate_via_services(
        record_id="rec-1", org_id="org-1", virtual_record_id="v-1", record_name="c.json", mime_type="application/json",
        extension="json", event_type="newRecord", prev_virtual_record_id=None, file_content=b"{", content_rev="rev-a",
    )]
    assert ep._persist_parsing_completed.await_args.args[3] == NOTE
