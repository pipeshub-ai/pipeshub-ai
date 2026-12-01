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


# ---- review threads --------------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_note_without_a_page_count_is_written_only_while_the_revision_is_the_parsed_one() -> None:
    ep = _make_event_processor(parsing_client=MagicMock(), extraction_client=MagicMock(), sink_orchestrator=MagicMock())
    ep.update_record_fields = AsyncMock(return_value=True)
    ep.graph_provider.update_node_if_unchanged = AsyncMock(return_value=True)
    doc = {"_key": "r"}
    await ep._persist_parsing_completed(doc, None, "rev-a", NOTE)
    ep.graph_provider.update_node_if_unchanged.assert_awaited_once()
    args = ep.graph_provider.update_node_if_unchanged.await_args.args
    assert args[2]["indexingNote"] == NOTE and args[4]["contentRev"] == "rev-a"
    ep.update_record_fields.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_stale_note_is_not_written_onto_another_revision() -> None:
    ep = _make_event_processor(parsing_client=MagicMock(), extraction_client=MagicMock(), sink_orchestrator=MagicMock())
    ep.update_record_fields = AsyncMock(return_value=True)
    ep.graph_provider.update_node_if_unchanged = AsyncMock(return_value=False)  # the record moved to revision B
    await ep._persist_parsing_completed({"_key": "r"}, None, "rev-a", NOTE)
    fields = ep.update_record_fields.await_args.args[1]
    assert "indexingNote" not in fields and fields["parsingStatus"] == "COMPLETED"


@pytest.mark.asyncio
async def test_the_in_process_note_survives_a_failed_run_and_is_cleared_by_a_clean_one() -> None:
    from app.events.events import IndexingEvent  # noqa: F401

    ep = _make_event_processor(parsing_client=MagicMock(), extraction_client=MagicMock(), sink_orchestrator=MagicMock())
    ep.update_record_fields = AsyncMock(return_value=True)
    doc = {"_key": "r", "indexingNote": NOTE}
    ep.processor.fallback_noted = set()
    ep.stale_fallback_notes["r"] = doc

    await ep._finish_stale_fallback_note("r", completed=False)
    ep.update_record_fields.assert_not_awaited()  # a run that did not complete keeps the explanation

    ep.stale_fallback_notes["r"] = doc
    await ep._finish_stale_fallback_note("r", completed=True)
    assert ep.update_record_fields.await_args.args[1] == {"indexingNote": None}

    ep.update_record_fields.reset_mock()
    ep.stale_fallback_notes["r"] = doc
    ep.processor.fallback_noted.add("r")  # this run fell back again and wrote a fresh note
    await ep._finish_stale_fallback_note("r", completed=True)
    ep.update_record_fields.assert_not_awaited()
    assert "r" not in ep.processor.fallback_noted


# ---- review threads, round 3 -----------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_service_run_that_falls_back_again_keeps_its_fresh_note() -> None:
    import os
    from unittest.mock import patch

    from tests.unit.events.test_orchestrator_flow import _make_event_data

    client = _service_parsing_client()
    client.parse.return_value.metadata = {"indexing_note": NOTE}
    ep = _make_event_processor(parsing_client=client, extraction_client=MagicMock(), sink_orchestrator=_indexing_sink())
    record = dict(await ep.graph_provider.get_document("rec-1", "records"))
    record.update(indexingNote=NOTE, recordName="a.json", mimeType="application/json")  # left by an earlier fallback
    ep.graph_provider.get_document = AsyncMock(side_effect=lambda *a, **k: dict(record))
    ep.graph_provider.update_node_if_unchanged = AsyncMock(return_value=True)
    with patch.dict(os.environ, {"USE_PARSING_SERVICE": "true"}):
        data = _make_event_data()
        data["payload"].update(extension="json", mimeType="application/json", recordName="a.json", buffer=b'{"a": 1 "b"')
        _ = [e async for e in ep.on_event(data)]

    calls = [*ep.graph_provider.update_node.await_args_list, *ep.graph_provider.update_node_if_unchanged.await_args_list]
    writes = [c.args[2] for c in calls if len(c.args) > 2 and "indexingNote" in c.args[2]]
    assert writes, "the fresh note was never written"
    assert [w["indexingNote"] for w in writes if w["indexingNote"] is None] == [], "a write cleared the fresh note"
    assert NOTE in [w["indexingNote"] for w in writes]
    assert not ep.stale_fallback_notes


@pytest.mark.asyncio
async def test_a_clear_is_written_only_while_the_record_is_on_the_parsed_revision() -> None:
    ep = _make_event_processor(parsing_client=MagicMock(), extraction_client=MagicMock(), sink_orchestrator=MagicMock())
    ep.update_record_fields = AsyncMock(return_value=True)
    ep.graph_provider.update_node_if_unchanged = AsyncMock(return_value=False)  # revision B's fallback wrote its own note
    doc = {"_key": "r", "indexingNote": NOTE}
    await ep._persist_parsing_completed(doc, None, "rev-a", None)
    assert "indexingNote" not in ep.update_record_fields.await_args.args[1]

    ep.update_record_fields.reset_mock()
    ep.graph_provider.update_node_if_unchanged = AsyncMock(return_value=True)  # still on the parsed revision
    await ep._persist_parsing_completed(doc, None, "rev-a", None)
    assert ep.graph_provider.update_node_if_unchanged.await_args.args[2]["indexingNote"] is None
    ep.update_record_fields.assert_not_awaited()
