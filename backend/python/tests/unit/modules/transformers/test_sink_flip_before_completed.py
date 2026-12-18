"""A record is marked indexed only after the writes that can be handed back for the weight precision.

The entity points of a record are written by ``index`` after its vectors. A flip there must leave the record
unfinished, so its redelivery runs again, instead of ``COMPLETED``, which a redelivery treats as already indexed.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.exceptions.indexing_exceptions import RecordDeletedError
from app.modules.transformers import sink_orchestrator as sink_module
from app.modules.transformers.stored_write import COW
from app.modules.transformers.transformer import TransformContext
from app.services.featureflag.platform_settings import ArtifactSettings
from app.services.messaging.precision_flip import PrecisionFlip
from tests.unit.modules.transformers.test_sink_orchestrator_projection import (
    _record,
    _sink,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _settings():  # noqa: ANN202
    with patch.object(sink_module, "artifact_settings", AsyncMock(return_value=ArtifactSettings(COW, "g"))), \
            patch.object(sink_module, "is_artifact_write_enabled", AsyncMock(return_value=True)), \
            patch.object(sink_module, "projection_enabled", return_value=False):
        yield


async def test_the_entity_points_are_written_before_the_record_is_marked_indexed() -> None:
    orch = _sink("NOT_STARTED")
    order: list[str] = []
    orch._sync_record_identity_entities = AsyncMock(side_effect=lambda ctx, reads=None: order.append("entities"))
    orch._update_indexing_status = AsyncMock(side_effect=lambda ctx, *_: order.append("status") or True)
    await orch.index(TransformContext(record=_record()))
    assert order == ["entities", "status"]


async def test_a_flip_in_the_entity_sync_leaves_the_record_unfinished() -> None:
    orch = _sink("NOT_STARTED")
    orch._sync_record_identity_entities = AsyncMock(side_effect=PrecisionFlip("the index holds fp32"))
    with pytest.raises(PrecisionFlip):
        await orch.index(TransformContext(record=_record()))
    orch._update_indexing_status.assert_not_awaited()  # nothing wrote COMPLETED, so the redelivery indexes again
    orch._save_reconciliation_metadata.assert_not_awaited()


async def test_a_record_deleted_while_it_was_indexed_loses_the_entity_point_it_just_got() -> None:
    orch = _sink("NOT_STARTED")
    orch.entity_vector_store = MagicMock(delete_entity=AsyncMock())
    orch._update_indexing_status = AsyncMock(return_value=False)
    with pytest.raises(RecordDeletedError):
        await orch.index(TransformContext(record=_record()))
    orch.entity_vector_store.delete_entity.assert_awaited_once_with("org-1", "record", "rec-1")


async def test_the_identity_reads_start_while_the_vectors_are_written_and_are_used_after() -> None:
    orch = _sink("NOT_STARTED")
    orch.entity_vector_store = MagicMock(upsert_entities_batch=AsyncMock(return_value=MagicMock(failed=0)))
    orch._sync_record_identity_entities = type(orch)._sync_record_identity_entities.__get__(orch)
    started: list[str] = []

    async def group(_id: str) -> dict:
        started.append("group")
        return {"groupName": "Team"}

    async def people(_rid: str, _org: str) -> list:
        started.append("people")
        return []

    orch.graph_provider.get_record_group_by_id = AsyncMock(side_effect=group)
    orch.graph_provider.get_record_people = AsyncMock(side_effect=people)

    async def apply(_ctx: TransformContext) -> bool:
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert started == ["group", "people"], "the reads were not started before the vectors finished"
        return True

    orch.vector_store.apply = AsyncMock(side_effect=apply)
    record = _record()
    record.record_group_id = "grp-1"
    await orch.index(TransformContext(record=record))
    assert orch.graph_provider.get_record_group_by_id.await_count == 1  # read once, not again after the vectors
    assert orch.graph_provider.get_record_people.await_count == 1
    written = orch.entity_vector_store.upsert_entities_batch.await_args.args[0]
    assert {e.entity_type.value for e in written} == {"record", "record_group"}


async def test_the_identity_reads_are_cancelled_when_the_vectors_fail() -> None:
    orch = _sink("NOT_STARTED")
    orch.entity_vector_store = MagicMock()
    gate = asyncio.Event()  # never set: only a cancel ends the read

    async def slow(*_a: object) -> None:
        await gate.wait()

    orch.graph_provider.get_record_people = AsyncMock(side_effect=slow)
    orch.vector_store.apply = AsyncMock(side_effect=RuntimeError("embedding failed"))
    with pytest.raises(RuntimeError):
        await orch.index(TransformContext(record=_record()))
    await asyncio.sleep(0)
    assert not [t for t in asyncio.all_tasks() if "slow" in repr(t) and not t.done()]


async def test_a_flip_in_the_entity_sync_cancels_the_prefetched_reads() -> None:
    orch = _sink("NOT_STARTED")
    orch.entity_vector_store = MagicMock()
    orch._sync_record_identity_entities = AsyncMock(side_effect=PrecisionFlip("the index holds fp32"))
    gate = asyncio.Event()  # never set
    seen: list[asyncio.Future] = []

    async def slow(*_a: object) -> None:
        await gate.wait()

    real = orch._start_identity_reads

    def spy(record):  # noqa: ANN202
        reads = real(record)
        seen.append(reads.people)
        return reads

    orch._start_identity_reads = spy
    orch.graph_provider.get_record_people = AsyncMock(side_effect=slow)
    with pytest.raises(PrecisionFlip):
        await orch.index(TransformContext(record=_record()))
    await asyncio.sleep(0)
    assert seen and seen[0].cancelled()


async def test_the_metadata_is_stamped_with_the_run_that_wrote_the_stored_copy_and_completed_it() -> None:
    """CIT-3b prerequisite: the saved reconciliation metadata names the run's stored write and the lastIndexTimestamp its
    COMPLETED write stores, so a reader can tell it from metadata another run left behind."""
    from app.modules.reconciliation.service import INDEX_RUN
    from app.modules.transformers.stored_write import STORED_WRITE
    from app.modules.transformers.transformer import ReconciliationContext

    orch = _sink("NOT_STARTED")
    orch._save_reconciliation_metadata = type(orch)._save_reconciliation_metadata.__get__(orch)
    orch._update_indexing_status = type(orch)._update_indexing_status.__get__(orch)
    orch.graph_provider.update_node_fields_if = AsyncMock(return_value=True)
    ctx = TransformContext(record=_record())
    ctx.reconciliation_context = ReconciliationContext(new_metadata={"hash_to_block_ids": {"h": ["b1"]}})
    clock = iter(range(1_000, 2_000))  # every read of the clock a new time: the stamp must be the one COMPLETED stores
    with patch.object(sink_module, "notify_record_indexed", AsyncMock()), \
            patch.object(sink_module, "get_epoch_timestamp_in_ms", lambda: next(clock)):
        await orch.index(ctx)

    saved = orch.blob_storage.save_reconciliation_metadata.await_args
    completed = orch.graph_provider.update_node_fields_if.await_args.args[2]
    assert saved.args[3][INDEX_RUN] == {
        "virtualRecordId": "vr-1",
        "indexedAt": completed["lastIndexTimestamp"],
        "storedRun": ctx.settings[STORED_WRITE].run,
    }
    assert saved.args[3]["hash_to_block_ids"] == {"h": ["b1"]}
    assert INDEX_RUN not in ctx.reconciliation_context.new_metadata  # the run's own copy is not changed
    assert saved.kwargs["require_mapping"] is True
    assert orch.blob_storage.save_reconciliation_metadata.await_count == 1


async def test_a_replacement_copy_whose_commit_is_refused_releases_the_metadata_saved_under_it() -> None:
    """The metadata is saved under the new copy before the commit; a refused commit releases that copy, and the release purges
    its ``metadata_<vrid>`` document by name. Saved after the commit, it would outlive the release."""
    from app.exceptions.indexing_exceptions import SupersededRun
    from app.modules.indexing import keep_old_copy
    from app.modules.reconciliation.service import INDEX_RUN
    from app.modules.transformers.transformer import ReconciliationContext
    from tests.support.swap_world import FakeGraph, committer

    order: list[tuple[str, str]] = []
    graph = FakeGraph({"rec-1": {"orgId": "org-1", "virtualRecordId": "old", "indexingStatus": "FAILED", "pendingVirtualRecordId": "vr-1"}})
    swap, _ = committer(graph)
    swap._release_unheld = AsyncMock(side_effect=lambda org, vrid: order.append(("release", vrid)))
    orch = _sink("NOT_STARTED")
    orch.swap = swap
    orch._save_reconciliation_metadata = type(orch)._save_reconciliation_metadata.__get__(orch)
    orch._update_indexing_status = type(orch)._update_indexing_status.__get__(orch)
    orch.blob_storage.save_reconciliation_metadata = AsyncMock(side_effect=lambda org, rec, vrid, *_a, **_k: order.append(("save", vrid)))
    ctx = TransformContext(record=_record())
    ctx.reconciliation_context = ReconciliationContext(new_metadata={"pointedBlocks": ["b1"]})
    run = keep_old_copy.SwapRun("rec-1", "org-1", "old", "vr-1", False)
    with patch.object(keep_old_copy, "current_swap", return_value=run), pytest.raises(SupersededRun):
        await orch.index(ctx)

    assert order == [("save", "vr-1"), ("release", "vr-1")]
    assert INDEX_RUN in orch.blob_storage.save_reconciliation_metadata.await_args.args[3]
