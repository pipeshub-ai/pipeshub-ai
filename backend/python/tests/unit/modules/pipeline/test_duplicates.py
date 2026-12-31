"""QueuedCopies: a record's QUEUED md5 copies are released when its enrichment ends."""

import contextlib
import logging
from collections.abc import AsyncIterator
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, patch

import pytest

from app.modules.indexing.vrid_guard import is_guarded
from app.modules.pipeline import duplicates
from app.modules.pipeline.duplicates import (
    QueuedCopies,
    QueuedCopiesNotReleasedError,
    ReleaseSteps,
    ReleaseTrigger,
    release_queued_copies,
)
from app.modules.transformers.vectorstore import VirtualRecordBusy


def _graph(record: dict[str, object] | None, promoted: int) -> AsyncMock:
    graph = AsyncMock()
    graph.get_document = AsyncMock(return_value=None if record is None else {"orgId": "org-1", **record})
    graph.update_queued_duplicates_status = AsyncMock(return_value=promoted)
    graph.update_node = AsyncMock(return_value=True)
    graph.update_node_fields_if_match = AsyncMock(return_value=True)
    return graph


@pytest.mark.asyncio
async def test_promoted_copies_are_reconciled_and_the_flag_cleared() -> None:
    graph = _graph({"indexingStatus": "COMPLETED", "virtualRecordId": "vr-1", "orgId": "org-1"}, promoted=2)
    copies = QueuedCopies(graph, None, logging.getLogger("t"))
    with patch("app.modules.pipeline.duplicates.DuplicateReconciler") as reconciler, patch(
        "app.modules.pipeline.duplicates.notify_record_indexed", AsyncMock()
    ) as notify:
        reconciler.return_value.reconcile = AsyncMock(return_value=True)
        await copies.release(["rec-1"])
    graph.update_queued_duplicates_status.assert_awaited_once_with("rec-1", "COMPLETED", "vr-1", entities_owed=False, promoted_ids=ANY, run_md5=None)
    graph.update_node_fields_if_match.assert_awaited_once()
    assert graph.update_node_fields_if_match.await_args.args[2] == {"duplicateReconcilePending": False}
    notify.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_promotion_that_did_not_run_raises_for_a_retry() -> None:
    graph = _graph({"indexingStatus": "COMPLETED", "virtualRecordId": "vr-1"}, promoted=-1)
    with pytest.raises(QueuedCopiesNotReleasedError):
        await QueuedCopies(graph, None, logging.getLogger("t")).release(["rec-1"])


@pytest.mark.asyncio
async def test_a_record_not_indexed_releases_nothing() -> None:
    graph = _graph({"indexingStatus": "IN_PROGRESS"}, promoted=0)
    await QueuedCopies(graph, None, logging.getLogger("t")).release(["rec-1"])
    graph.update_queued_duplicates_status.assert_not_awaited()


@pytest.mark.asyncio
async def test_unbound_membership_sync_leaves_the_reconcile_pending() -> None:
    copies = QueuedCopies(AsyncMock(), None, logging.getLogger("t"))
    with pytest.raises(RuntimeError):
        await copies._sync_vector_membership("vr-1")


@pytest.mark.asyncio
async def test_copies_of_a_record_that_waited_for_first_use_are_reconciled() -> None:
    graph = _graph({"indexingStatus": "COMPLETED", "extractionStatus": "COMPLETED", "virtualRecordId": "vr-1"}, promoted=0)
    graph.get_records_by_virtual_record_id = AsyncMock(return_value=["rec-1", "copy-1"])
    with patch("app.modules.pipeline.duplicates.DuplicateReconciler") as reconciler:
        reconciler.return_value.reconcile = AsyncMock(return_value=True)
        await QueuedCopies(graph, None, logging.getLogger("t")).release(["rec-1"])
    reconciler.return_value.reconcile.assert_awaited_once_with("rec-1", "vr-1", only=None, budget_s=duplicates.RECONCILE_SLICE_S)
    # Pending before the copies change, so the recovery sweep finishes a failed reconcile.
    key, _collection, fields, _expected = graph.update_node_fields_if_match.await_args_list[0].args
    assert key == "rec-1" and fields["duplicateReconcilePending"] is True and fields["duplicateReconcileToken"] == 1


@pytest.mark.asyncio
async def test_copies_that_cannot_be_listed_are_left_to_the_sweep_and_the_delivery_fails() -> None:
    graph = _graph({"indexingStatus": "COMPLETED", "extractionStatus": "COMPLETED", "virtualRecordId": "vr-1"}, promoted=0)
    graph.get_records_by_virtual_record_id = AsyncMock(side_effect=ConnectionError("graph unavailable"))
    with pytest.raises(ConnectionError):
        await QueuedCopies(graph, None, logging.getLogger("t")).release(["rec-1"])
    key, _collection, fields, _expected = graph.update_node_fields_if_match.await_args.args
    assert key == "rec-1" and fields["duplicateReconcilePending"] is True


@pytest.mark.asyncio
async def test_a_record_without_copies_reconciles_nothing() -> None:
    graph = _graph({"indexingStatus": "COMPLETED", "extractionStatus": "COMPLETED", "virtualRecordId": "vr-1"}, promoted=0)
    graph.get_records_by_virtual_record_id = AsyncMock(return_value=["rec-1"])
    with patch("app.modules.pipeline.duplicates.DuplicateReconciler") as reconciler:
        await QueuedCopies(graph, None, logging.getLogger("t")).release(["rec-1"])
    reconciler.assert_not_called()


@pytest.mark.asyncio
async def test_promoted_copies_ask_for_their_code_edge_build() -> None:
    """A promoted copy can be its repo's last file; the stage path must ask, as the handler's does."""
    graph = _graph({"indexingStatus": "COMPLETED", "virtualRecordId": "vr-1"}, promoted=1)

    async def promote(*_args: object, promoted_ids: list[str], **_kwargs: object) -> int:
        promoted_ids.append("copy-1")
        return 1

    graph.update_queued_duplicates_status = promote
    copies = QueuedCopies(graph, None, logging.getLogger("t"))
    on_promoted = AsyncMock()
    copies.bind_copies_promoted(on_promoted)
    with patch("app.modules.pipeline.duplicates.DuplicateReconciler") as reconciler, patch(
        "app.modules.pipeline.duplicates.notify_record_indexed", AsyncMock()
    ):
        reconciler.return_value.reconcile = AsyncMock(return_value=True)
        await copies.release(["rec-1"])
    on_promoted.assert_awaited_once_with("rec-1", "vr-1", ["copy-1"])  # named: an EMPTY copy keeps its own id, so the record's leads to none


@pytest.mark.asyncio
async def test_nothing_promoted_asks_for_no_code_edge_build() -> None:
    graph = _graph({"indexingStatus": "COMPLETED", "virtualRecordId": "vr-1"}, promoted=0)
    copies = QueuedCopies(graph, None, logging.getLogger("t"))
    on_promoted = AsyncMock()
    copies.bind_copies_promoted(on_promoted)
    with patch("app.modules.pipeline.duplicates.notify_record_indexed", AsyncMock()):
        await copies.release(["rec-1"])
    on_promoted.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_classify_end_looks_for_first_use_copies_but_the_index_end_does_not() -> None:
    from app.modules.pipeline.duplicates import (
        ReleaseSteps,
        ReleaseTrigger,
        release_queued_copies,
    )

    record = {"orgId": "org-1", "indexingStatus": "COMPLETED", "extractionStatus": "COMPLETED", "virtualRecordId": "vr-1"}
    for trigger, looked in ((ReleaseTrigger.INDEX_END, False), (ReleaseTrigger.ENRICHMENT_END, True)):
        graph = _graph(record, promoted=0)
        has_copies = AsyncMock(return_value=True)
        steps = ReleaseSteps(reconcile=AsyncMock(), has_copies=has_copies, arm_pending=AsyncMock(), sink=None, send_next=AsyncMock())
        await release_queued_copies(graph, "rec-1", record, trigger=trigger, entities_owed=False, steps=steps)
        assert has_copies.await_count == int(looked)
        assert steps.reconcile.await_count == int(looked)


async def test_release_one_skips_trashed_ref() -> None:
    """A reference in the trash is losing its vectors: promoting its copies onto them would leave them COMPLETED with none."""
    graph = _graph({"indexingStatus": "COMPLETED", "virtualRecordId": "vr-1", "isDeleted": True}, promoted=2)
    await QueuedCopies(graph, None, logging.getLogger("t")).release(["rec-1"])
    graph.update_queued_duplicates_status.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("app", [None, {"_key": "conn-1", "status": "DELETING"}], ids=["gone", "deleting"])
async def test_release_one_skips_deleting_connector(app: dict[str, object] | None) -> None:
    record = {"orgId": "org-1", "indexingStatus": "COMPLETED", "virtualRecordId": "vr-1", "connectorId": "conn-1"}
    graph = _graph(record, promoted=2)
    graph.get_document = AsyncMock(side_effect=lambda key, collection, **_k: app if collection == "apps" else record)
    await QueuedCopies(graph, None, logging.getLogger("t")).release(["rec-1"])
    graph.update_queued_duplicates_status.assert_not_awaited()


@pytest.mark.asyncio
async def test_release_one_promotes_under_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """The copies become holders of the virtual record without a point written: like an attach, under its guard."""
    from app.modules.pipeline.leases import RecordLeases
    from app.modules.transformers.vectorstore import VectorStore
    from tests.support.lease_fakes import FakeLeases

    fake = FakeLeases()
    leases = RecordLeases()
    leases.bind(fake)
    monkeypatch.setattr(VectorStore, "vrid_leases", leases)
    held_during: list[dict[str, str]] = []
    graph = _graph({"indexingStatus": "COMPLETED", "virtualRecordId": "vr-1"}, promoted=1)
    graph.update_queued_duplicates_status = AsyncMock(side_effect=lambda *_a, **_k: held_during.append(dict(fake.owner)) or 1)
    copies = QueuedCopies(graph, None, logging.getLogger("t"))
    with patch("app.modules.pipeline.duplicates.DuplicateReconciler") as reconciler, patch(
        "app.modules.pipeline.duplicates.notify_record_indexed", AsyncMock()
    ):
        reconciler.return_value.reconcile = AsyncMock(return_value=True)
        await copies.release(["rec-1"])
    assert list(held_during[0]) == ["record:vrid:org-1:vr-1"]
    assert held_during[0]["record:vrid:org-1:vr-1"].startswith("promote:rec-1")
    assert fake.owner == {}


@pytest.mark.asyncio
async def test_promoted_copies_owe_entities_only_when_the_flag_is_on() -> None:
    graph = _graph({"indexingStatus": "COMPLETED", "virtualRecordId": "vr-1"}, promoted=1)
    copies = QueuedCopies(graph, None, logging.getLogger("t"))
    copies.bind_named_entities_enabled(AsyncMock(return_value=True))
    with patch("app.modules.pipeline.duplicates.DuplicateReconciler") as reconciler, patch(
        "app.modules.pipeline.duplicates.notify_record_indexed", AsyncMock()
    ):
        reconciler.return_value.reconcile = AsyncMock(return_value=True)
        await copies.release(["rec-1"])
    graph.update_queued_duplicates_status.assert_awaited_once_with("rec-1", "COMPLETED", "vr-1", entities_owed=True, promoted_ids=ANY, run_md5=None)


@pytest.mark.parametrize("head", [{}, {"md5_hash": "of the earlier content"}, None])
async def test_waiting_copies_do_not_get_a_stored_copy_that_does_not_name_their_content(head: dict[str, object] | None) -> None:
    """The next one is sent for its own run; nothing is written."""
    record = {"indexingStatus": "COMPLETED", "virtualRecordId": "vr-1", "orgId": "org-1", "md5Checksum": "abc"}
    for stored, given, sent in ((head, [], 1), ({"md5_hash": "abc"}, ["abc"], 0)):
        graph, send_next = _graph(record, promoted=0), AsyncMock()
        sink = SimpleNamespace(blob_storage=SimpleNamespace(get_record_from_storage=AsyncMock(return_value=stored)))
        steps = ReleaseSteps(reconcile=AsyncMock(), has_copies=AsyncMock(), arm_pending=AsyncMock(), sink=sink, send_next=send_next)
        await release_queued_copies(graph, "rec-1", record, trigger=ReleaseTrigger.INDEX_END, entities_owed=False, steps=steps)
        calls = [call.kwargs["run_md5"] for call in graph.update_queued_duplicates_status.await_args_list]
        assert (calls, send_next.await_count) == (given, sent)


async def test_a_stored_copy_is_read_only_when_a_copy_waits_and_a_failed_read_is_retried() -> None:
    record = {"indexingStatus": "COMPLETED", "virtualRecordId": "vr-1", "orgId": "org-1", "md5Checksum": "abc"}
    graph, read = _graph(record, promoted=0), AsyncMock(side_effect=ConnectionError("storage"))
    sink = SimpleNamespace(blob_storage=SimpleNamespace(get_record_from_storage=read))
    steps = ReleaseSteps(reconcile=AsyncMock(), has_copies=AsyncMock(), arm_pending=AsyncMock(), sink=sink, send_next=AsyncMock())
    release = {"trigger": ReleaseTrigger.INDEX_END, "entities_owed": False, "steps": steps}
    graph.find_next_queued_duplicate = AsyncMock(return_value=None)
    assert await release_queued_copies(graph, "rec-1", record, **release) == 0
    read.assert_not_awaited()
    graph.find_next_queued_duplicate = AsyncMock(return_value={"_key": "rec-2"})
    with pytest.raises(QueuedCopiesNotReleasedError):
        await release_queued_copies(graph, "rec-1", record, **release)
    graph.update_queued_duplicates_status.assert_not_awaited()


@pytest.mark.parametrize("trigger", list(ReleaseTrigger))
async def test_waiting_copies_take_the_id_under_its_guard(trigger: ReleaseTrigger) -> None:
    """From the look at the stored copy to the write, whoever releases: a run that stores other content under the id takes the same guard."""
    record = {"indexingStatus": "COMPLETED", "virtualRecordId": "vr-1", "orgId": "org-1", "md5Checksum": "abc"}
    guarded: list[bool] = []

    def step(result: object) -> AsyncMock:
        def seen(*_: object, **__: object) -> object:
            guarded.append(is_guarded("org-1", "vr-1"))
            return result

        return AsyncMock(side_effect=seen)

    graph = _graph(record, promoted=0)
    graph.update_queued_duplicates_status = step(0)
    sink = SimpleNamespace(blob_storage=SimpleNamespace(get_record_from_storage=step({"md5_hash": "abc"})))
    steps = ReleaseSteps(reconcile=AsyncMock(), has_copies=AsyncMock(return_value=False), arm_pending=AsyncMock(), sink=sink, send_next=AsyncMock())
    await release_queued_copies(graph, "rec-1", record, trigger=trigger, entities_owed=False, steps=steps)
    assert guarded == [True, True]


@pytest.mark.parametrize(("lost", "promoted", "sent"), [("before", 0, 1), ("after", 0, 1), ("after", 1, 0)])
async def test_a_busy_id_sends_the_next_copy_and_keeps_what_was_promoted(
    monkeypatch: pytest.MonkeyPatch, lost: str, promoted: int, sent: int,
) -> None:
    """The finished record's own message is not handed back for it."""
    record = {"indexingStatus": "COMPLETED", "virtualRecordId": "vr-1", "orgId": "org-1", "md5Checksum": "abc"}

    @contextlib.asynccontextmanager
    async def guard(*_: object) -> AsyncIterator[None]:
        if lost == "after":
            yield None
        raise VirtualRecordBusy("held by another record")

    monkeypatch.setattr(duplicates, "guard_virtual_record", guard)
    graph, send_next, reconcile = _graph(record, promoted=promoted), AsyncMock(), AsyncMock()
    sink = SimpleNamespace(blob_storage=SimpleNamespace(get_record_from_storage=AsyncMock(return_value={"md5_hash": "abc"})))
    steps = ReleaseSteps(reconcile=reconcile, has_copies=AsyncMock(), arm_pending=AsyncMock(), sink=sink, send_next=send_next)
    assert await release_queued_copies(graph, "rec-1", record, trigger=ReleaseTrigger.INDEX_END, entities_owed=False, steps=steps) == promoted
    assert (send_next.await_count, reconcile.await_count) == (sent, promoted)
