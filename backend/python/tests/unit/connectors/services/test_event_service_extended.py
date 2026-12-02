"""Extended tests for EventService covering uncovered lines.

Targets:
- Lines 216-217: delete action dispatching
- Lines 354-355: sync point deletion failure (exception path)
- Line 466: _reindex_task_key with various argument combinations
- Lines 599-600: _run_reindex record_id mode dispatching
- Lines 609-613: _run_reindex record_group_id mode dispatching
- Lines 617-624: _run_reindex status-only mode dispatching
"""

import asyncio
import logging
from collections.abc import Coroutine
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

from app.config.constants.arangodb import Connectors, ProgressStatus
from app.connectors.services.event_service import EventService
from app.exceptions.non_retryable import NonRetryableError
from app.models.entities import FileRecord, RecordType
from tests.support.config_double import bridge_cas
from tests.unit.connectors.services.coordinator_stub import installed_stub, spawned


@pytest.fixture(autouse=True)
def _one_request_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keys these tests can name: each delete request's entry is stored as ``r``."""
    monkeypatch.setattr("app.connectors.services.connector_intents.uuid4", lambda: SimpleNamespace(hex="r"))

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def stub_lease_manager():
    with installed_stub() as stub:
        yield stub


@pytest.fixture
def mock_logger():
    return MagicMock(spec=logging.Logger)


@pytest.fixture
def mock_graph_provider():
    gp = AsyncMock()
    gp.batch_upsert_nodes = AsyncMock()
    gp.get_document = AsyncMock(return_value=None)
    gp.delete_sync_points_by_connector_id = AsyncMock(return_value=(5, True))
    gp.delete_connector_sync_edges = AsyncMock(return_value=(3, True))
    gp.delete_connector_instance = AsyncMock(return_value={
        "success": True, "virtual_record_ids": [], "deleted_records_count": 0,
    })
    gp.get_records_by_parent_record = AsyncMock(return_value=[])
    gp.get_records_by_record_group = AsyncMock(return_value=[])
    gp.get_records_by_status = AsyncMock(return_value=[])
    gp.update_indexing_status_for_record_ids = AsyncMock()
    gp.update_node = AsyncMock()
    return gp


@pytest.fixture
def mock_container():
    container = MagicMock()
    # update_config goes through the double's own set_config, so a test that makes set_config fail sees it.
    container.config_service.return_value = bridge_cas(AsyncMock())
    container.messaging_producer = AsyncMock()
    container.messaging_producer.send_message = AsyncMock()
    container.connector_notification_service.return_value = MagicMock()
    return container


@pytest.fixture
def service(mock_logger, mock_container, mock_graph_provider):
    return EventService(mock_logger, mock_container, mock_graph_provider)


def _make_mock_record(record_id="r1", is_placeholder=False, indexing_status="NOT_STARTED"):
    rec = MagicMock()
    rec.id = record_id
    rec.is_placeholder = is_placeholder
    rec.indexing_status = indexing_status
    return rec


# ===========================================================================
# Lines 216-217: process_event dispatches "delete" action
# ===========================================================================



async def _drain_storage_releases() -> None:
    from app.connectors.services import event_service
    while event_service._storage_release_tasks:
        await asyncio.gather(*list(event_service._storage_release_tasks))

class TestProcessEventDeleteAction:
    @pytest.mark.asyncio
    async def test_delete_action_dispatched(self, service):
        """process_event routes 'connector.delete' to _handle_delete."""
        with patch.object(service, "_handle_delete", new_callable=AsyncMock, return_value=True) as mock_del:
            result = await service.process_event("gmail.delete", {
                "orgId": "org1", "connectorId": "c1",
            })
            assert result is True
            mock_del.assert_awaited_once_with("gmail", {
                "orgId": "org1", "connectorId": "c1",
            })

    @pytest.mark.asyncio
    async def test_unknown_action_is_terminal(self, service):
        """Unknown action raises NonRetryableError; the consumer logs it, the service does not log it again."""
        with pytest.raises(NonRetryableError, match="unknown_action"):
            await service.process_event("gmail.unknown_action", {})
        service.logger.error.assert_not_called()


# ===========================================================================
# Lines 354-355: sync point deletion raises exception
# ===========================================================================


class TestSyncPointDeletionException:
    @pytest.mark.asyncio
    async def test_sync_point_deletion_exception_continues(self, service, stub_lease_manager):
        """Exception during sync point deletion logs error and continues sync."""
        mock_conn = AsyncMock()
        mock_conn.run_sync = AsyncMock()
        mock_conn.app = MagicMock()
        mock_conn.app.get_app_name.return_value = MagicMock(name="gmail")

        service.graph_provider.delete_sync_points_by_connector_id = AsyncMock(
            side_effect=Exception("db error")
        )
        service.graph_provider.delete_connector_sync_edges = AsyncMock(return_value=(0, True))

        with patch.object(service, "_ensure_connector", new_callable=AsyncMock, return_value=mock_conn), \
             patch.object(service, "_get_connector", return_value=mock_conn), \
             patch.object(stub_lease_manager, "spawn", AsyncMock(side_effect=spawned)):

            result = await service._handle_start_sync("gmail", {
                "orgId": "org1",
                "connectorId": "c1",
                "fullSync": True,
            })

            assert result is True
            service.logger.error.assert_called()


# ===========================================================================
# Line 466: _reindex_task_key
# ===========================================================================


class TestReindexTaskKey:
    def test_key_with_record_id(self):
        key = EventService._reindex_task_key("c1", "r1", None, 3, None, None)
        assert key == "reindex:c1:r1:3:*:"

    def test_key_with_record_group_id(self):
        key = EventService._reindex_task_key("c1", None, "rg1", 0, "user1", None)
        assert key == "reindex:c1:rg1:0:user1:"

    def test_key_with_status_filters(self):
        key = EventService._reindex_task_key("c1", None, None, 0, None, ["FAILED", "AUTO_INDEX_OFF"])
        assert key == "reindex:c1:*:0:*:AUTO_INDEX_OFF,FAILED"

    def test_key_all_none(self):
        key = EventService._reindex_task_key("c1", None, None, 0, None, None)
        assert key == "reindex:c1:*:0:*:"


# ===========================================================================
# Lines 599-600, 609-613, 617-624: _run_reindex dispatch modes
# ===========================================================================


class TestRunReindexModes:

    @pytest.mark.asyncio
    async def test_record_id_mode(self, service):
        """Mode 1: reindex by record_id calls get_records_by_parent_record."""
        connector = AsyncMock()
        connector.reindex_records = AsyncMock()

        service.graph_provider.get_records_by_parent_record = AsyncMock(return_value=[])

        await service._run_reindex(
            connector=connector,
            connector_name="gmail",
            connector_id="c1",
            org_id="org1",
            record_id="r1",
            record_group_id=None,
            depth=2,
            user_key=None,
            status_filters=None,
        )

        service.graph_provider.get_records_by_parent_record.assert_awaited_once()
        args = service.graph_provider.get_records_by_parent_record.call_args
        assert args.kwargs["parent_record_id"] == "r1"
        assert args.kwargs["depth"] == 2

    @pytest.mark.asyncio
    async def test_record_group_mode(self, service):
        """Mode 2: reindex by record_group_id calls get_records_by_record_group."""
        connector = AsyncMock()
        connector.reindex_records = AsyncMock()

        service.graph_provider.get_records_by_record_group = AsyncMock(return_value=[])

        await service._run_reindex(
            connector=connector,
            connector_name="gmail",
            connector_id="c1",
            org_id="org1",
            record_id=None,
            record_group_id="rg1",
            depth=0,
            user_key="u1",
            status_filters=None,
        )

        service.graph_provider.get_records_by_record_group.assert_awaited_once()
        args = service.graph_provider.get_records_by_record_group.call_args
        assert args.kwargs["record_group_id"] == "rg1"

    @pytest.mark.asyncio
    async def test_status_only_mode(self, service):
        """Mode 3: reindex by status filters calls get_records_by_status."""
        connector = AsyncMock()
        connector.reindex_records = AsyncMock()

        service.graph_provider.get_records_by_status = AsyncMock(return_value=[])

        await service._run_reindex(
            connector=connector,
            connector_name="gmail",
            connector_id="c1",
            org_id="org1",
            record_id=None,
            record_group_id=None,
            depth=0,
            user_key=None,
            status_filters=["FAILED"],
        )

        service.graph_provider.get_records_by_status.assert_awaited_once()
        args = service.graph_provider.get_records_by_status.call_args
        assert args.kwargs["status_filters"] == ["FAILED"]
        assert args.kwargs["is_placeholder"] is False

    @pytest.mark.asyncio
    async def test_an_explicit_password_protected_filter_is_reindexed(self, service) -> None:
        """The default selection is FAILED only; asking for PASSWORD_PROTECTED by name works,
        for when the source file has lost its password."""
        connector = AsyncMock()
        connector.reindex_records = AsyncMock()
        locked = _make_mock_record("r1")
        service.graph_provider.get_records_by_status = AsyncMock(side_effect=[[locked], []])

        await service._run_reindex(
            connector=connector, connector_name="gmail", connector_id="c1", org_id="org1",
            record_id=None, record_group_id=None, depth=0, user_key=None,
            status_filters=["PASSWORD_PROTECTED"],
        )

        first = service.graph_provider.get_records_by_status.call_args_list[0]
        assert first.kwargs["status_filters"] == ["PASSWORD_PROTECTED"]
        assert first.kwargs["exclude_statuses"] == [ProgressStatus.IN_PROGRESS.value]
        connector.reindex_records.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_reindex_processes_batch(self, service):
        """When records are returned, they are processed and status updated."""
        connector = AsyncMock()
        connector.reindex_records = AsyncMock()

        rec1 = _make_mock_record("r1")
        rec2 = _make_mock_record("r2")

        # Return two records then empty to end the loop
        service.graph_provider.get_records_by_status = AsyncMock(
            side_effect=[[rec1, rec2], []]
        )

        await service._run_reindex(
            connector=connector,
            connector_name="gmail",
            connector_id="c1",
            org_id="org1",
            record_id=None,
            record_group_id=None,
            depth=0,
            user_key=None,
            status_filters=["FAILED"],
        )

        service.graph_provider.update_indexing_status_for_record_ids.assert_awaited_once_with(
            ["r1", "r2"], ProgressStatus.NOT_STARTED.value
        )
        connector.reindex_records.assert_awaited_once()
        # Verify indexing_status was cleared in memory
        assert rec1.indexing_status == ProgressStatus.NOT_STARTED.value
        assert rec2.indexing_status == ProgressStatus.NOT_STARTED.value

    @pytest.mark.asyncio
    async def test_reindex_marks_folders_completed_not_pending(self, service) -> None:
        """A folder is set COMPLETED, not NOT_STARTED: connectors may never publish it."""
        connector = AsyncMock()
        connector.reindex_records = AsyncMock()

        folder = FileRecord(
            id="dir", record_name="src", record_type=RecordType.FILE,
            external_record_id="repo/src", version=0, origin="CONNECTOR",
            connector_name="GITHUB", connector_id="c1", is_file=False,
            indexing_status=ProgressStatus.COMPLETED.value,
        )
        file_rec = _make_mock_record("f1", indexing_status=ProgressStatus.COMPLETED.value)
        service.graph_provider.get_records_by_status = AsyncMock(side_effect=[[folder, file_rec], []])

        await service._run_reindex(
            connector=connector, connector_name="github", connector_id="c1", org_id="org1",
            record_id=None, record_group_id=None, depth=0, user_key=None,
            status_filters=[ProgressStatus.COMPLETED.value],
        )

        update = service.graph_provider.update_indexing_status_for_record_ids
        assert update.await_args_list == [
            call(["f1"], ProgressStatus.NOT_STARTED.value),
            call(["dir"], ProgressStatus.COMPLETED.value),
        ]
        assert folder.indexing_status == ProgressStatus.COMPLETED.value
        assert file_rec.indexing_status == ProgressStatus.NOT_STARTED.value
        connector.reindex_records.assert_awaited_once_with([folder, file_rec])

    @pytest.mark.asyncio
    async def test_reindex_skips_placeholder_records(self, service):
        """Placeholder records are filtered out after fetch."""
        connector = AsyncMock()
        connector.reindex_records = AsyncMock()

        placeholder = _make_mock_record("r1", is_placeholder=True)
        real_rec = _make_mock_record("r2", is_placeholder=False)

        service.graph_provider.get_records_by_status = AsyncMock(
            side_effect=[[placeholder, real_rec], []]
        )

        await service._run_reindex(
            connector=connector,
            connector_name="gmail",
            connector_id="c1",
            org_id="org1",
            record_id=None,
            record_group_id=None,
            depth=0,
            user_key=None,
            status_filters=None,
        )

        # Only the real record should be passed to reindex_records
        call_args = connector.reindex_records.call_args[0][0]
        assert len(call_args) == 1
        assert call_args[0].id == "r2"

    @pytest.mark.asyncio
    async def test_reindex_continues_on_all_placeholder_batch(self, service):
        """When a batch contains only placeholders, the loop continues with the cursor."""
        connector = AsyncMock()
        connector.reindex_records = AsyncMock()

        # First batch: 100 placeholders (full batch size triggers continuation)
        placeholders = [_make_mock_record(f"p{i}", is_placeholder=True) for i in range(100)]
        # Second batch: empty => terminates
        service.graph_provider.get_records_by_status = AsyncMock(
            side_effect=[placeholders, []]
        )

        await service._run_reindex(
            connector=connector,
            connector_name="gmail",
            connector_id="c1",
            org_id="org1",
            record_id=None,
            record_group_id=None,
            depth=0,
            user_key=None,
            status_filters=None,
        )

        # reindex_records should not have been called since all were placeholders
        connector.reindex_records.assert_not_awaited()


# ===========================================================================
# _handle_delete: success and failure paths
# ===========================================================================


class TestHandleDelete:

    @pytest.mark.asyncio
    async def test_delete_missing_fields_returns_false(self, service):
        """Missing orgId or connectorId returns False."""
        result = await service._handle_delete("gmail", {"orgId": "org1"})
        assert result is False

        result = await service._handle_delete("gmail", {"connectorId": "c1"})
        assert result is False

    @pytest.mark.asyncio
    async def test_delete_success_publishes_bulk_delete(self, service):
        """Successful delete publishes bulkDeleteRecords for virtual record IDs."""
        service.graph_provider.delete_connector_instance = AsyncMock(return_value={
            "success": True,
            "virtual_record_ids": ["vr1", "vr2"],
            "deleted_records_count": 2,
        })

        with patch("app.connectors.services.event_service.reindex_task_manager") as mock_rtm:
            mock_rtm.cancel_by_prefix = AsyncMock()

            result = await service._handle_delete("gmail", {
                "orgId": "org1",
                "connectorId": "c1",
                "previousIsActive": True,
            })

        assert result is True
        # The record cleanup, then the entity cleanup.
        assert service.app_container.messaging_producer.send_message.await_count == 2

    @pytest.mark.asyncio
    async def test_deleting_a_local_repository_connector_removes_its_mirror_and_then_the_connector(self, service, tmp_path, monkeypatch) -> None:
        """The pushed files go with the connector: they are found from the owner and the repository key in its config."""
        from app.connectors.sources.local_repo import store

        monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
        key = "repo-key-0001"
        repo = store.Repo("org1", "u1", key)
        repo.save_meta(name="shop", connectorId="c1")
        repo.store([{"path": "a.py", "sha256": __import__("hashlib").sha256(b"x").hexdigest(), "content": "x"}])
        other = store.Repo("org1", "u1", "repo-key-0002")
        other.save_meta(name="other")
        service.graph_provider.get_document = AsyncMock(return_value={"createdBy": "u1"})
        service.app_container.config_service.return_value.get_config = AsyncMock(
            return_value={"sync": {"customValues": {store.REPO_KEY: key}}})
        service.graph_provider.delete_connector_instance = AsyncMock(return_value={"success": True})
        payload = {"orgId": "org1", "connectorId": "c1", "connectorType": "Local Repository"}

        with patch("app.connectors.services.event_service.reindex_task_manager") as mock_rtm:
            mock_rtm.cancel_by_prefix = AsyncMock()
            assert await service._handle_delete("localrepository", payload) is True

        assert not repo.dir.exists()
        assert other.exists()  # another repository of the same user is not touched
        service.graph_provider.delete_connector_instance.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_delete_that_runs_late_does_not_remove_the_files_of_a_repository_registered_again(self, service, tmp_path, monkeypatch) -> None:
        from app.connectors.sources.local_repo import store

        monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
        key = "repo-key-0001"
        repo = store.Repo("org1", "u1", key)
        repo.save_meta(name="shop", connectorId="c-new")  # the same key, registered again after c1 was deleted through the API
        service.graph_provider.get_document = AsyncMock(return_value={"createdBy": "u1"})
        service.app_container.config_service.return_value.get_config = AsyncMock(
            return_value={"sync": {"customValues": {store.REPO_KEY: key}}})
        service.graph_provider.delete_connector_instance = AsyncMock(return_value={"success": True})
        with patch("app.connectors.services.event_service.reindex_task_manager") as mock_rtm:
            mock_rtm.cancel_by_prefix = AsyncMock()
            assert await service._handle_delete("localrepository", {"orgId": "org1", "connectorId": "c1", "connectorType": "Local Repository"}) is True
        assert repo.exists()

    @pytest.mark.asyncio
    async def test_a_delete_whose_owner_cannot_be_read_is_aborted_and_the_connector_put_back(self, service, tmp_path, monkeypatch) -> None:
        from app.connectors.sources.local_repo import store

        monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
        repo = store.Repo("org1", "u1", "repo-key-0001")
        repo.save_meta(name="shop", connectorId="c1")
        service.graph_provider.get_document = AsyncMock(side_effect=RuntimeError("graph down"))
        service.graph_provider.batch_upsert_nodes = AsyncMock()
        service.app_container.config_service.return_value.get_config = AsyncMock(
            return_value={"sync": {"customValues": {store.REPO_KEY: "repo-key-0001"}}})
        with patch("app.connectors.services.event_service.reindex_task_manager") as mock_rtm:
            mock_rtm.cancel_by_prefix = AsyncMock()
            result = await service._handle_delete("localrepository", {"orgId": "org1", "connectorId": "c1", "connectorType": "Local Repository"})
        assert result is False and repo.exists()
        service.graph_provider.delete_connector_instance.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("config", [{"sync": {"customValues": {}}}, None])
    async def test_a_connector_with_no_owner_or_no_key_on_record_has_its_mirror_found_by_connector_id(self, service, tmp_path, monkeypatch, config) -> None:
        from app.connectors.sources.local_repo import store

        monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
        mine = store.Repo("org1", "u1", "repo-key-0001")
        mine.save_meta(name="shop", connectorId="c1")
        theirs = store.Repo("org1", "u2", "repo-key-0001")  # the same key under another user, another connector
        theirs.save_meta(name="shop", connectorId="c2")
        elsewhere = store.Repo("org2", "u1", "repo-key-0001")  # another org
        elsewhere.save_meta(name="shop", connectorId="c1")
        service.graph_provider.get_document = AsyncMock(return_value={})  # an old record: no createdBy
        service.app_container.config_service.return_value.get_config = AsyncMock(return_value=config)
        service.graph_provider.delete_connector_instance = AsyncMock(return_value={"success": True})
        with patch("app.connectors.services.event_service.reindex_task_manager") as mock_rtm:
            mock_rtm.cancel_by_prefix = AsyncMock()
            assert await service._handle_delete("localrepository", {"orgId": "org1", "connectorId": "c1", "connectorType": "Local Repository"}) is True
        assert not mine.exists() and theirs.exists() and elsewhere.exists()

    @pytest.mark.asyncio
    async def test_a_connector_of_another_type_never_touches_a_mirror(self, service, tmp_path, monkeypatch) -> None:
        from app.connectors.sources.local_repo import store

        monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
        repo = store.Repo("org1", "u1", "repo-key-0001")
        repo.save_meta(name="shop", connectorId="c1")
        service.graph_provider.get_document = AsyncMock(return_value={"createdBy": "u1"})
        service.app_container.config_service.return_value.get_config = AsyncMock(
            return_value={"sync": {"customValues": {store.REPO_KEY: "repo-key-0001"}}})
        with patch("app.connectors.services.event_service.reindex_task_manager") as mock_rtm:
            mock_rtm.cancel_by_prefix = AsyncMock()
            await service._handle_delete("gmail", {"orgId": "org1", "connectorId": "c1", "connectorType": "Gmail"})
        assert repo.exists()

    @pytest.mark.asyncio
    async def test_a_mirror_that_cannot_be_removed_fails_the_delete_before_the_connector_goes_and_puts_it_back(self, service, tmp_path, monkeypatch, mock_logger) -> None:
        """Failing here keeps the connector (back from DELETING) so the delete can be asked for again; after the graph rows are gone nothing could."""
        from app.connectors.sources.local_repo import store

        monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
        store.Repo("org1", "u1", "repo-key-0001").save_meta(name="shop", connectorId="c1")
        service.graph_provider.get_document = AsyncMock(return_value={"createdBy": "u1"})
        service.app_container.config_service.return_value.get_config = AsyncMock(
            return_value={"sync": {"customValues": {store.REPO_KEY: "repo-key-0001"}}})
        service.graph_provider.batch_upsert_nodes = AsyncMock()
        with patch("app.connectors.services.event_service.reindex_task_manager") as mock_rtm, \
             patch.object(store.shutil, "rmtree", side_effect=PermissionError("denied")):
            mock_rtm.cancel_by_prefix = AsyncMock()
            result = await service._handle_delete("localrepository", {"orgId": "org1", "connectorId": "c1", "connectorType": "Local Repository"})
        assert result is False
        service.graph_provider.delete_connector_instance.assert_not_awaited()  # the connector is still there
        service.graph_provider.batch_upsert_nodes.assert_awaited()  # its status is reverted from DELETING
        assert any("could not be removed" in str(c) for c in mock_logger.error.call_args_list)

    @pytest.mark.asyncio
    async def test_a_deleted_connector_frees_its_queue_lane_after_its_cleanup_events(
        self, service
    ) -> None:
        """Freed after, so the cleanup events still go to the lane its earlier
        events are on."""
        order: list[str] = []
        service.app_container.messaging_producer.send_message = AsyncMock(
            side_effect=lambda **kwargs: order.append(kwargs["message"]["eventType"])
        )

        async def freed(_logger, connector_id) -> None:
            order.append(f"free:{connector_id}")

        with patch("app.connectors.services.event_service.reindex_task_manager") as mock_rtm, \
             patch(
                 "app.connectors.services.event_service.free_lane_of_deleted_connector",
                 side_effect=freed,
             ):
            mock_rtm.cancel_by_prefix = AsyncMock()
            result = await service._handle_delete("gmail", {"orgId": "org1", "connectorId": "c1"})

        assert result is True
        assert order[-1] == "free:c1"
        assert len(order) > 1

    @pytest.mark.asyncio
    async def test_a_connector_whose_delete_failed_keeps_its_queue_lane(self, service) -> None:
        service.graph_provider.delete_connector_instance = AsyncMock(
            return_value={"success": False, "error": "boom"}
        )
        # Still there after the failed delete; a connector that reads as gone has its lane freed.
        service.graph_provider.get_document = AsyncMock(return_value={"type": "Gmail"})
        with patch("app.connectors.services.event_service.reindex_task_manager") as mock_rtm, \
             patch(
                 "app.connectors.services.event_service.free_lane_of_deleted_connector",
                 new_callable=AsyncMock,
             ) as free:
            mock_rtm.cancel_by_prefix = AsyncMock()
            await service._handle_delete("gmail", {"orgId": "org1", "connectorId": "c1"})

        free.assert_not_awaited()

    async def _delete_with_helper(self, service, helper):
        with patch("app.connectors.services.event_service.reindex_task_manager") as mock_rtm, \
             patch("app.connectors.services.event_service.StorageCleanupHelper", return_value=helper):
            mock_rtm.cancel_by_prefix = AsyncMock()
            result = await service._handle_delete("gmail", {"orgId": "org1", "connectorId": "c1"})
        await _drain_storage_releases()
        return result

    @pytest.mark.asyncio
    async def test_the_delete_returns_before_its_storage_release_finishes(self, service):
        release_may_finish = asyncio.Event()

        async def release(*_a):
            from app.connectors.core.base.data_processor.storage_cleanup import (
                StorageReleaseResult,
            )
            await release_may_finish.wait()
            return StorageReleaseResult(completed=True)

        helper = AsyncMock()
        helper.release_connector_storage = AsyncMock(side_effect=release)
        service.graph_provider.delete_connector_instance = AsyncMock(return_value={"success": True})
        with patch("app.connectors.services.event_service.reindex_task_manager") as mock_rtm, \
             patch("app.connectors.services.event_service.StorageCleanupHelper", return_value=helper):
            mock_rtm.cancel_by_prefix = AsyncMock()
            assert await asyncio.wait_for(
                service._handle_delete("gmail", {"orgId": "org1", "connectorId": "c1"}), timeout=5,
            ) is True

        helper.close.assert_not_awaited()
        release_may_finish.set()
        await _drain_storage_releases()
        helper.release_connector_storage.assert_awaited_once_with("org1", "c1")
        helper.close.assert_awaited_once()

    @staticmethod
    def _helper(calls, completed=True):
        from app.connectors.core.base.data_processor.storage_cleanup import (
            StorageReleaseResult,
        )

        helper = AsyncMock()
        helper.release_connector_storage = AsyncMock(
            side_effect=lambda *a: calls.append("release") or StorageReleaseResult(completed=completed)
        )
        return helper

    @pytest.mark.asyncio
    async def test_storage_is_released_after_the_graph_delete_and_its_intent_cleared(
        self, service, mock_container,
    ):
        calls = []
        config = mock_container.config_service.return_value
        config.set_config = AsyncMock(side_effect=lambda key, _v: calls.append(key) or True)
        bridge_cas(config)
        config.list_keys_in_directory = AsyncMock(side_effect=lambda prefix: [f"{prefix}r"] if "/pending/" in prefix else [])
        config.get_config = AsyncMock(side_effect=lambda key, *_a, **_k: {"orgId": "org1", "connectorId": "c1", "requestedAt": 1} if "/pending/org1/" in key else None)
        config.delete_config = AsyncMock(side_effect=lambda key: calls.append(f"clear:{key}") or True)
        service.graph_provider.delete_connector_instance = AsyncMock(
            side_effect=lambda **kw: calls.append("graph") or {"success": True}
        )
        helper = self._helper(calls)

        assert await self._delete_with_helper(service, helper) is True

        assert [c for c in calls if "/services/connectors/" not in c][:5] == [
            "/services/entityCleanup/pending/org1/c1/r",
            "/services/storageRelease/pending/org1/c1/r",
            "/services/lateWriteSweep/pending/org1/c1/r",
            "graph",
            "release",
        ]
        assert "clear:/services/storageRelease/pending/org1/c1/r" in calls
        helper.release_connector_storage.assert_awaited_once_with("org1", "c1")
        helper.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_an_unfinished_release_keeps_its_intent_and_does_not_fail_the_delete(
        self, service, mock_container,
    ):
        config = mock_container.config_service.return_value
        # The release intent as stored: a failed release counts its attempt on the intent that is there now.
        config.get_config = AsyncMock(return_value={"orgId": "org1", "connectorId": "c1"})
        service.graph_provider.delete_connector_instance = AsyncMock(return_value={"success": True})

        assert await self._delete_with_helper(service, self._helper([], completed=False)) is True

        cleared = [c.args[0] for c in config.delete_config.await_args_list]
        assert "/services/storageRelease/pending/org1/c1/r" not in cleared
        key, intent = config.set_config.await_args.args
        assert key == "/services/storageRelease/pending/org1/c1/r" and intent["attempts"] == 1

    @pytest.mark.asyncio
    async def test_a_release_that_raises_does_not_fail_the_delete(self, service):
        helper = AsyncMock()
        helper.release_connector_storage = AsyncMock(side_effect=RuntimeError("storage down"))
        service.graph_provider.delete_connector_instance = AsyncMock(return_value={"success": True})

        assert await self._delete_with_helper(service, helper) is True
        helper.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_no_graph_delete_without_a_recorded_storage_intent(self, service, mock_container):
        config = mock_container.config_service.return_value
        config.set_config = AsyncMock(side_effect=lambda key, _v: "storageRelease" not in key)
        bridge_cas(config)
        helper = self._helper([])

        assert await self._delete_with_helper(service, helper) is False

        service.graph_provider.delete_connector_instance.assert_not_called()
        helper.release_connector_storage.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_delete_failure_reverts_status(self, service):
        """Failed graph DB delete reverts connector status."""
        service.graph_provider.get_document = AsyncMock(return_value={"_key": "c1", "status": "DELETING"})
        service.graph_provider.delete_connector_instance = AsyncMock(return_value={
            "success": False,
            "error": "test failure",
        })

        with patch("app.connectors.services.event_service.reindex_task_manager") as mock_rtm:
            mock_rtm.cancel_by_prefix = AsyncMock()

            result = await service._handle_delete("gmail", {
                "orgId": "org1",
                "connectorId": "c1",
                "previousIsActive": True,
            })

        assert result is False
        # Should have tried to revert status
        service.graph_provider.batch_upsert_nodes.assert_awaited()


class TestStageReruns:
    def test_the_task_key_keeps_a_stage_rerun_apart_from_a_reindex(self) -> None:
        assert EventService._reindex_task_key("c1", None, None, 0, None, ["FAILED"], ["classify"]) == (
            "reindex:c1:*:0:*:FAILED:stages=classify"
        )
        assert EventService._reindex_task_key("c1", None, None, 0, None, ["FAILED"]) == "reindex:c1:*:0:*:FAILED"

    @pytest.mark.asyncio
    async def test_a_stage_rerun_selects_by_the_stage_status_and_republishes_only_the_stage(self, service) -> None:
        connector = AsyncMock()
        connector.data_entities_processor.reindex_existing_records = AsyncMock()
        records = [_make_mock_record("r1"), _make_mock_record("r2")]
        service.graph_provider.get_records_by_status = AsyncMock(return_value=records)
        service.graph_provider.update_indexing_status_for_record_ids = AsyncMock()
        # r2 has no revision (indexed before revisions existed), so its event says so;
        # r3 left the selection before its revision was read, so it is not re-run.
        records.append(_make_mock_record("r3"))
        service.graph_provider.get_record_content_revs = AsyncMock(return_value={"r1": "rev-a", "r2": None})

        await service._run_reindex(
            connector=connector, connector_name="gmail", connector_id="c1", org_id="org1",
            record_id=None, record_group_id=None, depth=0, user_key=None,
            status_filters=["FAILED"], stages=["classify"],
        )

        kwargs = service.graph_provider.get_records_by_status.call_args.kwargs
        assert (kwargs["status_field"], kwargs["status_filters"]) == ("extractionStatus", ["FAILED"])
        service.graph_provider.get_record_content_revs.assert_awaited_once_with(
            ["r1", "r2", "r3"], status_field="extractionStatus", statuses=["FAILED"],
            exclude_indexing_statuses=[ProgressStatus.IN_PROGRESS.value],
        )
        # Each record carries the revision it holds while still selected, so one re-indexed since is left alone.
        connector.data_entities_processor.reindex_existing_records.assert_awaited_once_with(
            records[:2], stages=["classify"], stage_revisions={"r1": "rev-a", "r2": None}
        )
        connector.reindex_records.assert_not_awaited()
        service.graph_provider.update_indexing_status_for_record_ids.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_page_that_left_the_selection_republishes_nothing(self, service) -> None:
        connector = AsyncMock()
        connector.data_entities_processor.reindex_existing_records = AsyncMock()
        service.graph_provider.get_records_by_status = AsyncMock(return_value=[_make_mock_record("r1")])
        service.graph_provider.get_record_content_revs = AsyncMock(return_value={})

        await service._run_reindex(
            connector=connector, connector_name="gmail", connector_id="c1", org_id="org1",
            record_id=None, record_group_id=None, depth=0, user_key=None,
            status_filters=["FAILED"], stages=["classify"],
        )

        connector.data_entities_processor.reindex_existing_records.assert_not_awaited()

    @staticmethod
    def _stage_rerun_graph(service, pages: list) -> None:
        service.graph_provider.get_stage_states_with_records = AsyncMock(side_effect=pages)
        service.graph_provider.get_typed_records_batch = AsyncMock(
            side_effect=lambda keys, **_: {k: _make_mock_record(k) for k in keys}
        )
        service.graph_provider.get_records_by_status = AsyncMock()
        service.graph_provider.update_indexing_status_for_record_ids = AsyncMock()

    @staticmethod
    async def _rerun_entities(service, connector, statuses: list[str]) -> None:
        await service._run_reindex(
            connector=connector, connector_name="gmail", connector_id="c1", org_id="org1",
            record_id=None, record_group_id=None, depth=0, user_key=None,
            status_filters=statuses, stages=["entities"],
        )

    @pytest.mark.asyncio
    async def test_a_stage_without_a_record_field_is_selected_by_its_stage_state(self, service) -> None:
        connector = AsyncMock()
        connector.data_entities_processor.reindex_existing_records = AsyncMock()
        self._stage_rerun_graph(
            service, [[("vr1:rev-a:entities", ["r1"]), ("vr2:rev-b:entities", []), ("vr3:rev-c:entities", ["r3"])]]
        )

        await self._rerun_entities(service, connector, ["FAILED"])

        service.graph_provider.get_stage_states_with_records.assert_awaited_once_with(
            "org1", "c1", "entities", "FAILED", limit=100, after_key=None,
            exclude_indexing_statuses=[ProgressStatus.IN_PROGRESS.value],
        )
        # A record the indexer is working on is never selected; a failed batch read raises.
        service.graph_provider.get_typed_records_batch.assert_awaited_once_with(["r1", "r3"], raise_on_error=True)
        republished = connector.data_entities_processor.reindex_existing_records.await_args
        assert [r.id for r in republished.args[0]] == ["r1", "r3"]
        # Each record carries the revision it was selected on, so a record re-indexed since is left alone.
        assert republished.kwargs == {"stages": ["entities"], "stage_revisions": {"r1": "rev-a", "r3": "rev-c"}}
        service.graph_provider.get_records_by_status.assert_not_awaited()
        service.graph_provider.update_indexing_status_for_record_ids.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_stage_state_selection_pages_on_the_last_state_key(self, service) -> None:
        connector = AsyncMock()
        connector.data_entities_processor.reindex_existing_records = AsyncMock()
        first = [(f"vr{i:03d}:rev:entities", [f"r{i:03d}"]) for i in range(100)]
        self._stage_rerun_graph(service, [first, [("vr100:rev:entities", [])]])

        await self._rerun_entities(service, connector, ["FAILED"])

        calls = service.graph_provider.get_stage_states_with_records.await_args_list
        assert [c.kwargs["after_key"] for c in calls] == [None, "vr099:rev:entities"]
        # A page whose states have no qualifying record still advances; nothing is republished for it.
        assert connector.data_entities_processor.reindex_existing_records.await_count == 1

    @pytest.mark.asyncio
    async def test_each_status_gets_its_own_pass(self, service) -> None:
        connector = AsyncMock()
        connector.data_entities_processor.reindex_existing_records = AsyncMock()
        self._stage_rerun_graph(service, [[("vr1:rev:entities", ["r1"])], [("vr2:rev:entities", ["r2"])]])

        await self._rerun_entities(service, connector, ["FAILED", "SKIPPED", "FAILED"])

        calls = service.graph_provider.get_stage_states_with_records.await_args_list
        assert [(c.args[3], c.kwargs["after_key"]) for c in calls] == [("FAILED", None), ("SKIPPED", None)]

    @pytest.mark.asyncio
    async def test_a_page_whose_records_cannot_be_read_fails_the_run(self, service) -> None:
        connector = AsyncMock()
        connector.data_entities_processor.reindex_existing_records = AsyncMock()
        self._stage_rerun_graph(service, [[("vr1:rev:entities", ["r1"])]])
        service.graph_provider.get_typed_records_batch = AsyncMock(side_effect=ConnectionError("graph down"))

        with pytest.raises(ConnectionError):
            await self._rerun_entities(service, connector, ["FAILED"])
        connector.data_entities_processor.reindex_existing_records.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_plain_reindex_still_selects_by_indexing_status(self, service) -> None:
        connector = AsyncMock()
        service.graph_provider.get_records_by_status = AsyncMock(return_value=[])
        await service._run_reindex(
            connector=connector, connector_name="gmail", connector_id="c1", org_id="org1",
            record_id=None, record_group_id=None, depth=0, user_key=None, status_filters=["FAILED"],
        )
        assert service.graph_provider.get_records_by_status.call_args.kwargs["status_field"] == "indexingStatus"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("payload", [
        {"orgId": "o1", "connectorId": "c1", "recordId": "r1", "stages": ["classify"]},
        {"orgId": "o1", "connectorId": "c1", "stages": ["embed"]},
        {"orgId": "o1", "connectorId": "c1", "stages": ["classify", "entities"]},
        {"orgId": "o1", "connectorId": "c1", "stages": "classify"},
        {"orgId": "o1", "connectorId": "c1", "stages": []},
    ])
    async def test_stage_reruns_are_connector_wide_and_name_known_stages(self, service, payload) -> None:
        """A payload fault: redelivering the same event cannot make it valid."""
        service._ensure_connector = AsyncMock()
        with pytest.raises(NonRetryableError):
            await service._handle_reindex("gmail", payload)
        service._ensure_connector.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("extra", "expected"),
        [({}, "reindex:c1:*:0:*:FAILED"), ({"stages": ["classify"]}, "reindex:c1:*:0:*:FAILED:stages=classify")],
        ids=["indexing", "classification"],
    )
    async def test_a_connector_wide_reindex_without_filters_selects_only_failed(self, service, extra, expected) -> None:
        """The panels' "Reindex failed" buttons send no filter and rely on this default: a record that needs
        a password is not a failure, and a retry cannot help it."""
        from unittest.mock import patch

        connector = MagicMock()
        connector.app.get_app_name.return_value.name = "GOOGLE_DRIVE"
        service._ensure_connector = AsyncMock(return_value=connector)
        keys: list[str] = []

        async def start_if_idle(key: str, coro: Coroutine[object, object, object]) -> object:
            keys.append(key)
            coro.close()
            return object()

        with patch("app.connectors.services.event_service.reindex_task_manager") as manager:
            manager.start_if_idle = start_if_idle
            assert await service._handle_reindex("gmail", {"orgId": "o1", "connectorId": "c1", **extra}) is True
        assert keys == [expected]
        assert "PASSWORD_PROTECTED" not in keys[0]

    @pytest.mark.asyncio
    async def test_a_kb_stage_rerun_without_filters_retries_only_failures(self, service) -> None:
        from unittest.mock import patch

        connector = MagicMock()
        connector.app.get_app_name.return_value.name = "KNOWLEDGE_BASE"
        service._ensure_connector = AsyncMock(return_value=connector)
        keys: list[str] = []

        async def start_if_idle(key: str, coro: Coroutine[object, object, object]) -> object:
            keys.append(key)
            coro.close()
            return object()

        with patch("app.connectors.services.event_service.reindex_task_manager") as manager:
            manager.start_if_idle = start_if_idle
            ok = await service._handle_reindex(
                Connectors.KNOWLEDGE_BASE.value.lower(), {"orgId": "o1", "connectorId": "kb1", "stages": ["classify"]}
            )
        assert ok is True
        assert keys == ["reindex:kb1:*:0:*:FAILED:stages=classify"]
