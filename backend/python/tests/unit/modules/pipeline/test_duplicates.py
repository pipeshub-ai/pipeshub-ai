"""QueuedCopies: a record's QUEUED md5 copies are released when its enrichment ends."""

import logging
from unittest.mock import ANY, AsyncMock, patch

import pytest

from app.modules.pipeline.duplicates import QueuedCopies, QueuedCopiesNotReleasedError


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
    graph.update_queued_duplicates_status.assert_awaited_once_with("rec-1", "COMPLETED", "vr-1", entities_owed=False, promoted_ids=ANY)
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
    reconciler.return_value.reconcile.assert_awaited_once_with("rec-1", "vr-1")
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
    copies = QueuedCopies(graph, None, logging.getLogger("t"))
    on_promoted = AsyncMock()
    copies.bind_copies_promoted(on_promoted)
    with patch("app.modules.pipeline.duplicates.DuplicateReconciler") as reconciler, patch(
        "app.modules.pipeline.duplicates.notify_record_indexed", AsyncMock()
    ):
        reconciler.return_value.reconcile = AsyncMock(return_value=True)
        await copies.release(["rec-1"])
    on_promoted.assert_awaited_once_with("rec-1", "vr-1")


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

    record = {"indexingStatus": "COMPLETED", "extractionStatus": "COMPLETED", "virtualRecordId": "vr-1"}
    for trigger, looked in ((ReleaseTrigger.INDEX_END, False), (ReleaseTrigger.ENRICHMENT_END, True)):
        graph = _graph(record, promoted=0)
        has_copies = AsyncMock(return_value=True)
        steps = ReleaseSteps(reconcile=AsyncMock(), has_copies=has_copies, arm_pending=AsyncMock())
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
    graph.update_queued_duplicates_status.assert_awaited_once_with("rec-1", "COMPLETED", "vr-1", entities_owed=True, promoted_ids=ANY)
