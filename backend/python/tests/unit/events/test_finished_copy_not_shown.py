"""A finished duplicate whose stored copy does not name the content it has now: its id is not taken, on any way into the reuse.

The counterpart of the tests that use ``finished_copies_are_of_the_content``: here the stored copy is read and compared for real."""
from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from app.config.constants.arangodb import ProgressStatus
from app.events.events import within_dedup_budget
from app.exceptions.storage_exceptions import StoredRecordTooLargeError
from app.modules.indexing.vrid_guard import guard_virtual_record
from app.modules.transformers.blob_storage import StorageDocumentNotFoundError
from tests.support.in_memory_vector_db import InMemoryVectorDBService
from tests.support.vrid_race_world import ORG, OWN, V, World, bind_leases
from tests.unit.events.test_events import (
    _copy,
    _make_event_processor,
    _make_multi_collection_event_processor,
    _record_attach,
    _twin,
)

MD5 = "abc"  # what ``_twin`` and ``_copy`` have
#: Stored before copies named a checksum, stored from a source that sent none, of earlier content, and not there at all.
NOT_SHOWN = [{}, {"md5_hash": None}, {"md5_hash": "of the earlier content"}, None]


def _stores(ep: Any, **heads: Any) -> AsyncMock:  # noqa: ANN401
    async def head(vrid: str, _org: str, *, head_only: bool) -> dict[str, Any] | None:
        assert head_only, "the question does not need the text"
        return heads[vrid.replace("-", "_")]

    read = ep.processor.sink_orchestrator.blob_storage.get_record_from_storage = AsyncMock(side_effect=head)
    return read


@pytest.mark.parametrize("head", NOT_SHOWN)
async def test_the_same_collection_twin_is_not_attached_to(head: dict[str, Any] | None) -> None:
    ep, _, _, gp = _make_event_processor()
    steps, _, sync = _record_attach(ep, gp, [[_twin()]])
    _stores(ep, vr_1=head)
    with sync:
        decision = await ep._check_duplicate_by_md5(b"x", _copy())
    assert (decision.skip_indexing, decision.virtual_record_id, decision.rebuild_shared_vrid) == (False, None, False)
    assert steps == [("find",)], "nothing of the twin was written"


async def test_the_same_collection_twin_whose_copy_names_the_content_is_attached_to() -> None:
    """The control, with the same store."""
    ep, _, _, gp = _make_event_processor()
    steps, _, sync = _record_attach(ep, gp, [[_twin()]])
    _stores(ep, vr_1={"md5_hash": MD5})
    with sync:
        decision = await ep._check_duplicate_by_md5(b"x", _copy())
    assert (decision.skip_indexing, decision.virtual_record_id, steps[-1]) == (True, "vr-1", ("status", "r1"))


async def test_the_next_twin_with_a_copy_of_the_content_is_taken() -> None:
    ep, _, _, gp = _make_event_processor()
    steps, _, sync = _record_attach(ep, gp, [[_twin(), _twin(_key="same-copy"), _twin(_key="other", virtualRecordId="vr-2")]])
    read = _stores(ep, vr_1={}, vr_2={"md5_hash": MD5})
    with sync:
        decision = await ep._check_duplicate_by_md5(b"x", _copy())
    assert (decision.skip_indexing, decision.virtual_record_id) == (True, "vr-2")
    assert ("edges", "other->r1") in steps
    assert read.await_count == 2, "a copy is asked about once, however many files share it"


@pytest.mark.parametrize("head", NOT_SHOWN)
async def test_the_id_of_a_twin_in_another_collection_is_not_taken(head: dict[str, Any] | None) -> None:
    ep, gp = _make_multi_collection_event_processor()
    gp.find_duplicate_records.return_value = [_twin(connectorName="GOOGLE_DRIVE")]
    _stores(ep, vr_1=head)
    decision = await ep._check_duplicate_by_md5(b"x", _copy(connectorName="SLACK"))
    assert (decision.skip_indexing, decision.virtual_record_id) == (False, None)
    assert not any("virtualRecordId" in call.args[2] for call in gp.update_node.await_args_list)
    gp.copy_document_relationships.assert_not_awaited()


async def test_a_twin_that_finishes_while_the_record_is_put_in_line_is_asked_too() -> None:
    ep, _, _, gp = _make_event_processor()
    steps, _, sync = _record_attach(ep, gp, [[_twin(indexingStatus=ProgressStatus.IN_PROGRESS.value, processingStartedAt=2**53)]])
    # Read again, the twin has finished and names the content this record has, so only its stored copy tells them apart.
    finished = _twin(md5Checksum=ep._hash_for_dedup(b"x", "FILE", None))
    gp.get_document = AsyncMock(side_effect=lambda key, *_a, **_k: finished if key == "twin" else _copy())
    read = _stores(ep, vr_1={"md5_hash": "of the earlier content"})
    with sync:
        decision = await ep._check_duplicate_by_md5(b"x", _copy())
    read.assert_awaited()
    assert (decision.skip_indexing, decision.virtual_record_id) == (False, None), "it runs itself; it does not wait for a finished file"
    assert not [step for step in steps if step[0] in ("identity", "edges", "sync")]


async def test_an_empty_twin_has_no_copy_to_ask_about() -> None:
    ep, _, _, gp = _make_event_processor()
    _, fields_of, sync = _record_attach(ep, gp, [[_twin(indexingStatus=ProgressStatus.EMPTY.value)]])
    read = _stores(ep)
    with sync, patch("app.events.events.get_epoch_timestamp_in_ms", return_value=100):
        decision = await ep._check_duplicate_by_md5(b"x", _copy(virtualRecordId="own"))
    assert decision.skip_indexing is True
    assert fields_of[("status", "r1")]["indexingStatus"] == ProgressStatus.EMPTY.value
    read.assert_not_awaited()


@pytest.mark.parametrize("error", [StoredRecordTooLargeError("too large"), StorageDocumentNotFoundError()])
async def test_a_copy_that_can_never_be_read_is_not_shared_and_the_record_runs_itself(error: Exception) -> None:
    ep, _, _, gp = _make_event_processor()
    steps, _, sync = _record_attach(ep, gp, [[_twin()]])
    ep.processor.sink_orchestrator.blob_storage.get_record_from_storage = AsyncMock(side_effect=error)
    with sync:
        decision = await ep._check_duplicate_by_md5(b"x", _copy())
    assert (decision.skip_indexing, decision.virtual_record_id, steps) == (False, None, [("find",)])


async def test_a_copy_that_cannot_be_read_fails_the_attempt_and_writes_nothing() -> None:
    ep, _, _, gp = _make_event_processor()
    steps, _, sync = _record_attach(ep, gp, [[_twin()]])
    ep.processor.sink_orchestrator.blob_storage.get_record_from_storage = AsyncMock(side_effect=ConnectionError("storage"))
    with sync, pytest.raises(ConnectionError):
        await ep._check_duplicate_by_md5(b"x", _copy())
    assert steps == [("find",)]


@pytest.mark.parametrize("head", NOT_SHOWN)
async def test_under_the_guard_the_twin_keeps_its_points_and_the_record_its_id(monkeypatch: pytest.MonkeyPatch, head: dict[str, Any] | None) -> None:
    bind_leases(monkeypatch, "distributed")
    world = World(InMemoryVectorDBService())
    await world.seed()
    read = world.ep.processor.sink_orchestrator.blob_storage.get_record_from_storage = AsyncMock(return_value=head)
    decision = await world.attach()
    read.assert_awaited_once()
    assert decision is None, "the caller asks the next duplicate"
    assert (world.dup()["virtualRecordId"], world.dup()["indexingStatus"] == "COMPLETED") == (OWN, False)
    assert len(world.points_of(V)) == 3
    assert world.stranded() == []


@pytest.mark.parametrize("mode", ["distributed", "local"])
async def test_a_read_that_never_answers_ends_with_the_budget_and_leaves_nothing_behind(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    monkeypatch.setenv("INDEXING_DEDUP_STEP_TIMEOUT_SECONDS", "0.1")
    bind_leases(monkeypatch, mode)
    world = World(InMemoryVectorDBService())
    await world.seed()
    before, asked = {k: dict(r) for k, r in world.graph.records.items()}, asyncio.Event()

    async def never(*_: object, **__: object) -> None:
        asked.set()
        await asyncio.Event().wait()

    world.ep.processor.sink_orchestrator.blob_storage.get_record_from_storage = never
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(within_dedup_budget(world.attach()), timeout=30)
    assert asked.is_set()
    assert world.graph.records == before, "nothing was written"
    async with asyncio.timeout(5), guard_virtual_record("the next one", ORG, V, wait_s=1):
        pass  # free again
