"""A newRecord event of a record whose virtual record another record holds writes under an id of its own.

The PDF whose page count is only known late keeps the copy it names until the limit has let it through, so it is driven here
(``support/keep_model.py``); the other routes run on real stores in ``integration/graph_db/test_changed_file_own_copy_real_backends.py``.
"""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.events.events import EventProcessor
from tests.support import keep_model
from tests.support.keep_model import MD5, V1, Model, Unavailable, run_attempt
from tests.unit.events.test_orchestrator_flow import (
    _indexing_sink,
    _make_event_data,
    _make_event_processor,
    _make_parse_result,
)


@pytest.mark.parametrize("koc", [False, True], ids=["in-place", "keeps-old-copy"])
def test_a_shared_pdf_leaves_the_copy_after_the_late_check(koc: bool) -> None:
    held = {"indexingStatus": "COMPLETED", "hasIndexedCopy": True, "virtualRecordId": V1, "md5Checksum": MD5, "coll": "c-a"}
    model = Model({**held, "contentRev": "rev-indexed"}, [held])
    run_attempt(model, payload_vrid=V1, event_type="newRecord", early=Unavailable(), parser_pages=300, crash=None, koc=koc,
                label="pdf", refused=[])
    record = model.records["rec-1"]
    assert record.get("virtualRecordId") != V1 or record.get(keep_model.PENDING_VIRTUAL_RECORD_ID), record


@pytest.mark.parametrize(("holders", "held"), [
    (["rec-1"], False),
    (["rec-1", "rec-2"], True),
    (["rec-2"], True),  # this record stopped holding it since the run read it
    ([], False),  # nobody holds it, this record included: nothing is shared
])
async def test_who_counts_as_another_holder(holders: list[str], held: bool) -> None:
    events = EventProcessor(logging.getLogger("t"), MagicMock(), MagicMock(), MagicMock())
    events.graph_provider.get_records_by_virtual_record_id = AsyncMock(return_value=holders)
    assert await events._held_by_another_record("rec-1", "o", "v") is held


@pytest.mark.parametrize(("checksums", "held"), [
    (["m", "m"], False),
    (["m", "other"], True),
    (["m", None], True),
    (["m"], True),  # one holder's record could not be read back
])
async def test_a_rebuild_counts_a_holder_that_is_not_recorded_with_its_bytes(checksums: list[str | None], held: bool) -> None:
    events = EventProcessor(logging.getLogger("t"), MagicMock(), MagicMock(), MagicMock())
    events.graph_provider.get_records_by_virtual_record_id = AsyncMock(return_value=["rec-1", "rec-2", "rec-3"])
    events.graph_provider.get_nodes_by_field_in = AsyncMock(return_value=[{"md5Checksum": c} for c in checksums])
    assert await events._held_by_another_record("rec-1", "o", "v", same_bytes_md5="m") is held
    assert events.graph_provider.get_nodes_by_field_in.await_args.kwargs["raise_on_error"] is True


async def test_a_failed_holder_read_is_not_read_as_alone() -> None:
    events = EventProcessor(logging.getLogger("t"), MagicMock(), MagicMock(), MagicMock())
    events.graph_provider.get_records_by_virtual_record_id = AsyncMock(side_effect=TimeoutError("graph"))
    with pytest.raises(TimeoutError):
        await events._held_by_another_record("rec-1", "o", "v")
    assert events.graph_provider.get_records_by_virtual_record_id.await_args.kwargs["raise_on_error"] is True


@pytest.mark.parametrize(("holders", "kept"), [(["rec-1"], True), (["rec-1", "rec-2"], False)])
async def test_a_saved_record_keeps_its_vrid_only_while_nobody_else_holds_it(
    monkeypatch: pytest.MonkeyPatch, holders: list[str], kept: bool,
) -> None:
    monkeypatch.setenv("USE_PARSING_SERVICE", "true")
    parsing_client = MagicMock()
    parsing_client.circuit_open = False
    parsing_client.parse = AsyncMock(return_value=_make_parse_result())
    extraction_client = MagicMock()
    extraction_client.classify = AsyncMock(return_value=None)
    events = _make_event_processor(parsing_client=parsing_client, extraction_client=extraction_client, sink_orchestrator=_indexing_sink())
    events.graph_provider.get_records_by_virtual_record_id = AsyncMock(return_value=holders)

    async for _ in events.on_event(_make_event_data()):  # NEW_RECORD carrying "vr-1"
        pass

    written = events.sink_orchestrator.index.await_args.args[0].record.virtual_record_id
    assert (written == "vr-1") is kept
