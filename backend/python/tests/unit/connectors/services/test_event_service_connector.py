"""Unit tests for app.connectors.services.event_service.EventService.

Covers:
- __init__: attributes
- _update_app_status: status only, isLocked only, both
- _get_connector: from container attr, from connectors_map, not found
- _store_connector: in container attr, in connectors_map (new + existing)
- _ensure_connector: found in memory, not in DB, not active, init success, init failure
- process_event: invalid format, init, start, resync, reindex, delete, unknown, exception
- _handle_init: success, no orgId, factory fails, init fails, exception
- _handle_start_sync: no orgId, decline-if-running, normal sync, full sync (success, lock fail, prep fail, unlock fail)
- run_sync_task (sync_runner): start/IDLE status writes, errors, cancellation
- _handle_reindex: missing orgId/connectorId, by recordId, by recordGroupId, by status, batch paging
- _handle_delete: missing ids, success, graph fails with revert, config delete fail, kafka fail
"""

import asyncio
import contextlib
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.base.connector.connector_service import connector_sync_lock
from app.connectors.core.constants import ConnectorStateKeys
from app.connectors.core.sync.sync_coordinator import LocalSyncCoordinator
from app.connectors.core.sync.task_manager import reindex_task_manager
from app.connectors.services import event_service as event_service_module
from app.connectors.services.event_service import EventService, evict_cached_connector
from app.exceptions.non_retryable import NonRetryableError
from app.services.graph_db.interface.graph_db_provider import AccessCheck
from app.utils.logger import log_record_fields
from tests.support.config_double import bridge_cas
from tests.unit.connectors.services.coordinator_stub import (
    at_capacity,
    current,
    current_coordinator,
    declined,
    held_elsewhere,
    installed_stub,
    spawned,
)
from tests.unit.connectors.services.local_run_stub import end_local_run, local_run


@pytest.fixture(autouse=True)
def _one_request_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keys these tests can name: each delete request's entry is stored as ``r``."""
    monkeypatch.setattr("app.connectors.services.connector_intents.uuid4", lambda: SimpleNamespace(hex="r"))


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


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
    gp.delete_connector_instance = AsyncMock(return_value={"success": True, "virtual_record_ids": [], "deleted_records_count": 0})
    gp.get_records_by_parent_record = AsyncMock(return_value=[])
    gp.get_records_by_record_group = AsyncMock(return_value=[])
    gp.get_records_by_status = AsyncMock(return_value=[])
    return gp


@pytest.fixture
def mock_container():
    container = MagicMock()
    # update_config goes through the double's own set_config, so a test that makes set_config fail sees it.
    container.config_service.return_value = bridge_cas(AsyncMock())
    container.messaging_producer = AsyncMock()
    container.messaging_producer.send_message = AsyncMock()
    return container


@pytest.fixture(autouse=True)
def stub_lease_manager():
    with installed_stub() as stub:
        yield stub


@pytest.fixture
def service(mock_logger, mock_container, mock_graph_provider):
    return EventService(mock_logger, mock_container, mock_graph_provider)


# ===========================================================================
# __init__
# ===========================================================================


class TestInit:
    def test_attributes(self, service, mock_logger, mock_container, mock_graph_provider):
        assert service.logger is mock_logger
        assert service.app_container is mock_container
        assert service.graph_provider is mock_graph_provider


# ===========================================================================
# _update_app_status
# ===========================================================================


class TestUpdateAppStatus:
    @pytest.mark.asyncio
    async def test_status_only(self, service):
        await service._update_app_status("conn1", status="SYNCING")
        service.graph_provider.batch_upsert_nodes.assert_awaited_once()
        call_args = service.graph_provider.batch_upsert_nodes.call_args[0][0][0]
        assert call_args["status"] == "SYNCING"
        assert "isLocked" not in call_args

    @pytest.mark.asyncio
    async def test_locked_only(self, service):
        await service._update_app_status("conn1", is_locked=True)
        call_args = service.graph_provider.batch_upsert_nodes.call_args[0][0][0]
        assert call_args["isLocked"] is True
        assert "status" not in call_args

    @pytest.mark.asyncio
    async def test_both(self, service):
        await service._update_app_status("conn1", status="IDLE", is_locked=False)
        call_args = service.graph_provider.batch_upsert_nodes.call_args[0][0][0]
        assert call_args["status"] == "IDLE"
        assert call_args["isLocked"] is False


# What ArangoDB raised when the sync task wrote the app document at the same
# moment as the full-sync prep released its lock (nightly run, 20 Oct 2026).
_ARANGO_WRITE_CONFLICT = (
    "Batch insert failed with 1 error(s): Item 0: [1200] write-write conflict"
)


def _arango_conflicts(gp) -> None:
    """Classify errors as the real ArangoDB provider does."""
    from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider

    gp.is_write_conflict = ArangoHTTPProvider.__new__(ArangoHTTPProvider).is_write_conflict


def _upserted_locks(gp) -> list:
    return [
        args[0][0]["isLocked"]
        for name, args, _kwargs in gp.mock_calls
        if name == "batch_upsert_nodes" and "isLocked" in args[0][0]
    ]


_SLEEP = "app.connectors.services.event_service.asyncio.sleep"


class TestReleaseFullSyncLock:
    """The release lost a write-write conflict to the sync task's own start
    write, the lock stayed set after the sync ended, and every toggle, filter
    change and delete of the connector answered 409."""

    @pytest.mark.asyncio
    async def test_a_conflict_is_retried_on_a_connector_that_is_still_there(self, service) -> None:
        gp = service.graph_provider
        _arango_conflicts(gp)
        gp.batch_upsert_nodes = AsyncMock(side_effect=Exception(_ARANGO_WRITE_CONFLICT))
        gp.get_document = AsyncMock(return_value={"id": "c1", "status": "FULL_SYNCING", "isLocked": True})
        gp.update_node = AsyncMock(return_value=True)
        with patch(_SLEEP, new_callable=AsyncMock):
            assert await service._release_full_sync_lock("c1") is True

        gp.batch_upsert_nodes.assert_awaited_once()
        assert gp.get_document.await_args.kwargs["raise_on_error"] is True
        key, collection, updates = gp.update_node.await_args.args
        assert (key, collection, updates["isLocked"]) == ("c1", CollectionNames.APPS.value, False)
        assert "status" not in updates

    @pytest.mark.asyncio
    @pytest.mark.parametrize("doc", [None, {"id": "c1", "status": "DELETING", "isLocked": True}])
    async def test_a_deleted_or_deleting_connector_is_not_written_again(self, service, doc) -> None:
        gp = service.graph_provider
        _arango_conflicts(gp)
        gp.batch_upsert_nodes = AsyncMock(side_effect=Exception(_ARANGO_WRITE_CONFLICT))
        gp.get_document = AsyncMock(return_value=doc)
        gp.update_node = AsyncMock(return_value=True)
        with patch(_SLEEP, new_callable=AsyncMock):
            assert await service._release_full_sync_lock("c1") is False

        gp.batch_upsert_nodes.assert_awaited_once()
        gp.update_node.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failed_read_is_raised_not_taken_as_deleted(self, service) -> None:
        gp = service.graph_provider
        _arango_conflicts(gp)
        gp.batch_upsert_nodes = AsyncMock(side_effect=Exception(_ARANGO_WRITE_CONFLICT))
        gp.get_document = AsyncMock(side_effect=Exception("503 Service Unavailable"))
        gp.update_node = AsyncMock(return_value=True)
        with patch(_SLEEP, new_callable=AsyncMock), pytest.raises(Exception, match="503"):
            await service._release_full_sync_lock("c1")

        gp.batch_upsert_nodes.assert_awaited_once()
        gp.update_node.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_any_other_failure_is_raised_without_a_retry(self, service) -> None:
        gp = service.graph_provider
        _arango_conflicts(gp)
        gp.batch_upsert_nodes = AsyncMock(side_effect=Exception("connection refused"))
        gp.get_document = AsyncMock()
        with patch(_SLEEP, new_callable=AsyncMock), pytest.raises(Exception, match="connection refused"):
            await service._release_full_sync_lock("c1")

        gp.get_document.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_conflict_that_never_clears_is_raised_in_the_end(self, service) -> None:
        from app.connectors.services import event_service as module

        gp = service.graph_provider
        _arango_conflicts(gp)
        gp.batch_upsert_nodes = AsyncMock(side_effect=Exception(_ARANGO_WRITE_CONFLICT))
        gp.get_document = AsyncMock(return_value={"id": "c1", "status": "FULL_SYNCING"})
        gp.update_node = AsyncMock(side_effect=Exception(_ARANGO_WRITE_CONFLICT))
        with patch(_SLEEP, new_callable=AsyncMock), pytest.raises(Exception, match="write-write conflict"):
            await service._release_full_sync_lock("c1")

        assert gp.update_node.await_count == module._LOCK_RELEASE_RETRIES

    @pytest.mark.asyncio
    async def test_full_sync_start_releases_the_lock_after_a_conflict(self, service) -> None:
        gp = service.graph_provider
        _arango_conflicts(gp)
        gp.batch_upsert_nodes = AsyncMock(side_effect=[True, Exception(_ARANGO_WRITE_CONFLICT)])
        gp.get_document = AsyncMock(side_effect=[None, None, {"id": "c1", "status": "FULL_SYNCING", "isLocked": True}])
        gp.update_node = AsyncMock(return_value=True)
        mock_conn = AsyncMock()
        with patch.object(service, "_ensure_connector", new_callable=AsyncMock, return_value=mock_conn), \
             patch.object(service, "_get_connector", return_value=mock_conn), \
             patch(_SLEEP, new_callable=AsyncMock), \
             current_coordinator() as mock_stm:
            mock_stm.spawn = AsyncMock(side_effect=spawned)
            result = await service._handle_start_sync("gmail", {
                "orgId": "org1", "connectorId": "c1", "fullSync": True
            })

        assert result is True
        assert _upserted_locks(gp) == [True, False]
        assert gp.update_node.await_args.args[2]["isLocked"] is False

    @pytest.mark.asyncio
    async def test_a_lock_set_that_collides_is_not_retried_and_runs_no_prep(self, service) -> None:
        """The winner may be the delete route's DELETING or stop's IDLE repair;
        writing FULL_SYNCING over it and deleting sync points would undo it.
        Refused, the event is redelivered and meets the DELETING check."""
        gp = service.graph_provider
        _arango_conflicts(gp)
        gp.batch_upsert_nodes = AsyncMock(side_effect=Exception(_ARANGO_WRITE_CONFLICT))
        mock_conn = AsyncMock()
        with patch.object(service, "_ensure_connector", new_callable=AsyncMock, return_value=mock_conn), \
             patch.object(service, "_get_connector", return_value=mock_conn), \
             patch(_SLEEP, new_callable=AsyncMock), \
             current_coordinator() as mock_stm:
            result = await service._handle_start_sync("gmail", {
                "orgId": "org1", "connectorId": "c1", "fullSync": True
            })

        assert result is False
        gp.batch_upsert_nodes.assert_awaited_once()
        gp.delete_sync_points_by_connector_id.assert_not_awaited()
        mock_stm.spawn.assert_not_awaited()


# ===========================================================================
# _get_connector / _store_connector
# ===========================================================================


class TestGetConnector:
    def test_from_container_attr(self, service):
        mock_conn = MagicMock()
        service.app_container.conn1_connector = MagicMock(return_value=mock_conn)
        result = service._get_connector("conn1")
        assert result is mock_conn

    def test_from_connectors_map(self, service):
        mock_conn = MagicMock()
        service.app_container.connectors_map = {"conn1": mock_conn}
        # Make sure the container doesn't have the attr
        delattr(service.app_container, "conn1_connector") if hasattr(service.app_container, "conn1_connector") else None
        # Mock hasattr for the connector_key
        original_hasattr = hasattr

        result = service._get_connector("conn1")
        assert result is mock_conn

    def test_not_found(self, service):
        # Ensure neither method finds the connector
        spec_container = MagicMock(spec=[])
        service.app_container = spec_container
        result = service._get_connector("nonexistent")
        assert result is None


class TestStoreConnector:
    @pytest.mark.asyncio
    async def test_store_in_container_attr(self, service):
        mock_provider = MagicMock()
        # The provider is called to read the previous instance; return an
        # AsyncMock so the cleanup path runs for real instead of raising a
        # TypeError that the handler swallows.
        mock_provider.return_value = AsyncMock()
        service.app_container.conn1_connector = mock_provider
        mock_conn = MagicMock()

        with patch("app.connectors.services.event_service._running_here", return_value=False):
            await service._store_connector("conn1", mock_conn)

        mock_provider.override.assert_called_once()

    @pytest.mark.asyncio
    async def test_store_in_connectors_map_new(self, service):
        spec_container = MagicMock(spec=[])
        service.app_container = spec_container
        mock_conn = MagicMock()
        await service._store_connector("conn1", mock_conn)
        assert service.app_container.connectors_map["conn1"] is mock_conn

    @pytest.mark.asyncio
    async def test_store_in_connectors_map_existing(self, service):
        spec_container = MagicMock(spec=[])
        spec_container.connectors_map = {}
        service.app_container = spec_container
        mock_conn = MagicMock()
        await service._store_connector("conn1", mock_conn)
        assert service.app_container.connectors_map["conn1"] is mock_conn

    @pytest.mark.asyncio
    async def test_replacing_an_instance_closes_the_old_one(self, service):
        """A superseded instance still owns an open connection pool."""
        spec_container = MagicMock(spec=[])
        previous = AsyncMock()
        spec_container.connectors_map = {"conn1": previous}
        service.app_container = spec_container

        with patch("app.connectors.services.event_service._running_here", return_value=False):
            await service._store_connector("conn1", MagicMock())

        previous.cleanup.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_does_not_close_an_instance_whose_sync_is_running(self, service):
        """cleanup() nulls the client and data source, so closing mid-sync would
        kill the running sync; leaking the pool is the lesser evil."""
        spec_container = MagicMock(spec=[])
        previous = AsyncMock()
        spec_container.connectors_map = {"conn1": previous}
        service.app_container = spec_container

        with patch("app.connectors.services.event_service._running_here", return_value=True):
            await service._store_connector("conn1", MagicMock())

        previous.cleanup.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_does_not_close_an_instance_a_reindex_is_using(self, service) -> None:
        """A stage reindex publishes through the previous instance's processor;
        disposing it would close that producer mid-reindex."""
        spec_container = MagicMock(spec=[])
        previous = AsyncMock()
        spec_container.connectors_map = {"conn1": previous}
        service.app_container = spec_container

        with patch("app.connectors.services.event_service._running_here", return_value=False), \
             patch("app.connectors.services.event_service._reindexing_here", return_value=True), \
             patch("app.connectors.services.event_service.dispose_connector",
                   new_callable=AsyncMock) as dispose:
            await service._store_connector("conn1", MagicMock())

        dispose.assert_not_awaited()


class TestEvictCachedConnector:
    @pytest.mark.asyncio
    async def test_disposes_an_idle_connector(self) -> None:
        connector = AsyncMock()
        container = MagicMock(spec=[])
        container.connectors_map = {"conn1": connector}

        with local_run(running=False):
            await evict_cached_connector(container, "conn1", MagicMock())

        assert "conn1" not in container.connectors_map
        connector.cleanup.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_drops_a_busy_connector_and_disposes_it_after_the_run(self) -> None:
        """The running sync keeps its own reference; cleanup() would close its client."""
        connector = AsyncMock()
        container = MagicMock(spec=[])
        container.connectors_map = {"conn1": connector}

        with local_run() as run:
            await evict_cached_connector(container, "conn1", MagicMock())
            await asyncio.sleep(0)

            assert "conn1" not in container.connectors_map
            connector.cleanup.assert_not_awaited()
            await end_local_run(run)

        connector.cleanup.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_cleanup_error_still_drops_the_connector(self) -> None:
        connector = AsyncMock()
        connector.cleanup.side_effect = RuntimeError("boom")
        container = MagicMock(spec=[])
        container.connectors_map = {"conn1": connector}

        with local_run(running=False):
            await evict_cached_connector(container, "conn1", MagicMock())

        assert "conn1" not in container.connectors_map

    @pytest.mark.asyncio
    async def test_nothing_cached_is_a_no_op(self) -> None:
        await evict_cached_connector(MagicMock(spec=[]), "conn1", MagicMock())


class TestEvictWaitsOnlyForRunsLiveAtEviction:
    """The deferred dispose waits for the runs that held the evicted instance, not later ones."""

    @staticmethod
    def _cached(connector: AsyncMock) -> MagicMock:
        container = MagicMock(spec=[])
        container.connectors_map = {"conn1": connector}
        return container

    @staticmethod
    async def _settle() -> None:
        await asyncio.gather(*event_service_module._evict_tasks)

    @pytest.mark.asyncio
    async def test_old_run_ending_disposes_even_while_a_new_run_holds_the_id(self) -> None:
        coordinator = LocalSyncCoordinator(logging.getLogger("test"))
        connector = AsyncMock()
        _, old = await coordinator.begin("conn1")

        with patch.object(event_service_module, "get_coordinator", return_value=coordinator):
            await evict_cached_connector(self._cached(connector), "conn1", MagicMock())
            await asyncio.sleep(0)
            connector.cleanup.assert_not_awaited()

            await coordinator.end(old)
            _, new = await coordinator.begin("conn1")
            await self._settle()

        assert coordinator.is_running_here("conn1")
        connector.cleanup.assert_awaited_once()
        await coordinator.end(new)

    @pytest.mark.asyncio
    async def test_an_idle_connector_is_disposed_at_once(self) -> None:
        coordinator = LocalSyncCoordinator(logging.getLogger("test"))
        connector = AsyncMock()

        with patch.object(event_service_module, "get_coordinator", return_value=coordinator):
            await evict_cached_connector(self._cached(connector), "conn1", MagicMock())

        connector.cleanup.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_old_reindex_ending_disposes_even_while_a_new_one_runs(self) -> None:
        connector = AsyncMock()
        finish_old, finish_new = asyncio.Event(), asyncio.Event()
        await reindex_task_manager.start_if_idle("reindex:conn1:old", finish_old.wait())

        with patch.object(event_service_module, "get_coordinator", return_value=None):
            await evict_cached_connector(self._cached(connector), "conn1", MagicMock())
            await asyncio.sleep(0)
            connector.cleanup.assert_not_awaited()

            await reindex_task_manager.start_if_idle("reindex:conn1:new", finish_new.wait())
            finish_old.set()
            await self._settle()

        connector.cleanup.assert_awaited_once()
        finish_new.set()
        await reindex_task_manager.cancel_by_prefix("reindex:conn1:")

    @pytest.mark.asyncio
    async def test_a_failed_reindex_still_releases_the_dispose(self) -> None:
        connector = AsyncMock()
        release = asyncio.Event()

        async def _fails() -> None:
            await release.wait()
            raise RuntimeError("reindex failed")

        await reindex_task_manager.start_if_idle("reindex:conn1:x", _fails())
        with patch.object(event_service_module, "get_coordinator", return_value=None):
            await evict_cached_connector(self._cached(connector), "conn1", MagicMock())
            release.set()
            await self._settle()

        connector.cleanup.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_deferred_cleanup_error_is_logged_not_raised(self) -> None:
        coordinator = LocalSyncCoordinator(logging.getLogger("test"))
        connector = AsyncMock()
        connector.cleanup.side_effect = RuntimeError("boom")
        logger = MagicMock()
        _, lease = await coordinator.begin("conn1")

        with patch.object(event_service_module, "get_coordinator", return_value=coordinator):
            await evict_cached_connector(self._cached(connector), "conn1", logger)
            await coordinator.end(lease)
            await self._settle()

        logger.error.assert_called_once()
        assert "boom" in logger.error.call_args.args[0]


# ===========================================================================
# _ensure_connector
# ===========================================================================


class TestEnsureConnector:
    @pytest.mark.asyncio
    async def test_already_in_memory(self, service):
        mock_conn = MagicMock()
        with patch.object(service, "_get_connector", return_value=mock_conn):
            result = await service._ensure_connector("gmail", "conn1")
            assert result is mock_conn

    @pytest.mark.asyncio
    async def test_not_in_db(self, service):
        service.graph_provider.get_document = AsyncMock(return_value=None)
        with patch.object(service, "_get_connector", return_value=None):
            result = await service._ensure_connector("gmail", "conn1")
            assert result is None

    @pytest.mark.asyncio
    async def test_not_active(self, service):
        service.graph_provider.get_document = AsyncMock(return_value={"isActive": False})
        with patch.object(service, "_get_connector", return_value=None):
            result = await service._ensure_connector("gmail", "conn1")
            assert result is None

    @pytest.mark.asyncio
    async def test_init_success(self, service):
        service.graph_provider.get_document = AsyncMock(return_value={"orgId": "org1", "isActive": True})
        mock_conn = MagicMock()
        with patch.object(service, "_get_connector", return_value=None), \
             patch.object(service, "_store_connector") as mock_store, \
             patch("app.connectors.services.event_service.ConnectorFactory") as mock_factory, \
             patch("app.connectors.services.event_service.GraphDataStore"):
            mock_factory.initialize_connector = AsyncMock(return_value=mock_conn)
            result = await service._ensure_connector("gmail", "conn1")
            assert result is mock_conn
            mock_store.assert_called_once()

    @pytest.mark.asyncio
    async def test_init_failure(self, service):
        service.graph_provider.get_document = AsyncMock(return_value={"orgId": "org1", "isActive": True})
        with patch.object(service, "_get_connector", return_value=None), \
             patch("app.connectors.services.event_service.ConnectorFactory") as mock_factory, \
             patch("app.connectors.services.event_service.GraphDataStore"):
            mock_factory.initialize_connector = AsyncMock(return_value=None)
            result = await service._ensure_connector("gmail", "conn1")
            assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, service):
        service.graph_provider.get_document = AsyncMock(side_effect=Exception("db fail"))
        with patch.object(service, "_get_connector", return_value=None):
            with pytest.raises(Exception, match="db fail"):
                await service._ensure_connector("gmail", "conn1")


    @pytest.mark.asyncio
    @pytest.mark.parametrize(("stored", "links", "built_for"), [
        ({}, ["org2"], "org2"), ({}, [], None), ({}, ["org1", "org2"], None), ({"orgId": "nobody"}, ["org1"], None),
    ])
    async def test_a_connector_is_built_for_its_own_org_or_not_at_all(
        self, service, stored: dict, links: list[str], built_for: str | None,
    ) -> None:
        """Without an org the factory would take the first one."""
        service.graph_provider.get_document = AsyncMock(return_value={"_key": "c1", "isActive": True, **stored})
        service.graph_provider.get_edges_to_node = AsyncMock(return_value=[{"from_id": org} for org in links])
        with patch.object(service, "_get_connector", return_value=None), patch.object(service, "_store_connector"), \
             patch("app.connectors.services.event_service.ConnectorFactory") as mock_factory, \
             patch("app.connectors.services.event_service.GraphDataStore"):
            mock_factory.initialize_connector = AsyncMock(return_value=MagicMock())
            if built_for:
                await service._ensure_connector("gmail", "c1")
                assert mock_factory.initialize_connector.await_args.kwargs["org_id"] == built_for
            else:
                with pytest.raises(ValueError, match="no organization's"):
                    await service._ensure_connector("gmail", "c1")
                mock_factory.initialize_connector.assert_not_awaited()


class TestAnEventActsOnlyOnAConnectorOfItsOrg:
    """An init or reindex event names an org and a connector; a sync's start is in ``TestHandleStartSync``."""

    async def _handle(self, service, action: str) -> tuple[bool, AsyncMock]:
        built = AsyncMock(return_value=None)
        with patch("app.connectors.services.event_service.ConnectorFactory") as mock_factory, \
             patch("app.connectors.services.event_service.GraphDataStore"), patch.object(service, "_ensure_connector", built):
            mock_factory.create_connector = built
            return await service.process_event(f"gmail.{action}", {"orgId": "org1", "connectorId": "c1"}), built

    @pytest.mark.asyncio
    @pytest.mark.parametrize("action", ["init", "reindex"])
    @pytest.mark.parametrize(("stored", "links"), [({"orgId": "org2"}, []), ({"orgId": "nobody"}, ["org1"]), ({}, ["org1", "org2"]), ({}, ["org2"]), ({}, [])])
    async def test_another_orgs_or_nobodys_is_not_built(self, service, action: str, stored: dict, links: list[str]) -> None:
        service.graph_provider.get_document = AsyncMock(return_value={"_key": "c1", "isActive": True, **stored})
        service.graph_provider.get_edges_to_node = AsyncMock(return_value=[{"from_id": org} for org in links])
        acked, built = await self._handle(service, action)
        assert acked is True
        built.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("action", ["init", "reindex"])
    @pytest.mark.parametrize(("stored", "links"), [({"orgId": "org1"}, []), ({}, ["org1"])])
    async def test_the_orgs_own_is_built(self, service, action: str, stored: dict, links: list[str]) -> None:
        service.graph_provider.get_document = AsyncMock(return_value={"_key": "c1", "isActive": True, **stored})
        service.graph_provider.get_edges_to_node = AsyncMock(return_value=[{"from_id": org} for org in links])
        _, built = await self._handle(service, action)
        built.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("action", ["init", "reindex"])
    @pytest.mark.parametrize("failing", ["get_document", "get_edges_to_node"])
    async def test_a_failed_read_is_delivered_again(self, service, action: str, failing: str) -> None:
        async def fail(*_a: object, raise_on_error: bool = False, **_k: object) -> None:
            if raise_on_error:
                raise RuntimeError("graph down")

        service.graph_provider.get_document = AsyncMock(return_value={"_key": "c1", "isActive": True})
        setattr(service.graph_provider, failing, AsyncMock(side_effect=fail))
        acked, built = await self._handle(service, action)
        assert acked is False
        built.assert_not_awaited()
        service.logger.error.assert_not_called()      # the failed read is the event's one line, not "not found"


class TestGetOrInitConnector:
    @pytest.mark.asyncio
    async def test_delegates_to_ensure_connector(self, service):
        mock_conn = MagicMock()
        with patch.object(service, "_ensure_connector", AsyncMock(return_value=mock_conn)) as ensure:
            result = await service.get_or_init_connector("kb", "kb1")
        assert result is mock_conn
        ensure.assert_awaited_once_with("kb", "kb1")

    @pytest.mark.asyncio
    async def test_returns_none_when_connector_cannot_be_built(self, service):
        service.graph_provider.get_document = AsyncMock(return_value=None)
        with patch.object(service, "_get_connector", return_value=None):
            assert await service.get_or_init_connector("kb", "kb1") is None

# ===========================================================================
# process_event
# ===========================================================================


class TestProcessEvent:
    @pytest.mark.asyncio
    async def test_invalid_format(self, service):
        with pytest.raises(NonRetryableError, match="nodotshere"):
            await service.process_event("nodotshere", {})

    @pytest.mark.asyncio
    async def test_init_event(self, service):
        with patch.object(service, "_handle_init", new_callable=AsyncMock, return_value=True) as mock_init:
            result = await service.process_event("gmail.init", {"orgId": "org1"})
            assert result is True
            mock_init.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_start_event(self, service):
        with patch.object(service, "_handle_start_sync", new_callable=AsyncMock, return_value=True) as mock_start:
            result = await service.process_event("gmail.start", {"orgId": "org1"})
            assert result is True

    @pytest.mark.asyncio
    async def test_resync_event(self, service):
        with patch.object(service, "_handle_start_sync", new_callable=AsyncMock, return_value=True) as mock_resync:
            result = await service.process_event("gmail.resync", {"orgId": "org1"})
            assert result is True

    @pytest.mark.asyncio
    async def test_reindex_event(self, service):
        with patch.object(service, "_handle_reindex", new_callable=AsyncMock, return_value=True):
            result = await service.process_event("gmail.reindex", {"orgId": "org1"})
            assert result is True

    @pytest.mark.asyncio
    async def test_delete_event(self, service):
        with patch.object(service, "_handle_delete", new_callable=AsyncMock, return_value=True):
            result = await service.process_event("gmail.delete", {"orgId": "org1"})
            assert result is True

    @pytest.mark.asyncio
    async def test_unknown_action(self, service):
        with pytest.raises(NonRetryableError, match="unknown_action"):
            await service.process_event("gmail.unknown_action", {})

    @pytest.mark.asyncio
    async def test_extra_segment_cannot_pick_the_action(self, service):
        with patch.object(service, "_handle_delete", new_callable=AsyncMock) as mock_delete, \
             patch.object(service, "_handle_start_sync", new_callable=AsyncMock) as mock_sync:
            with pytest.raises(NonRetryableError):
                await service.process_event("web.delete.resync", {"orgId": "org1", "connectorId": "c1"})
        mock_delete.assert_not_awaited()
        mock_sync.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_exception(self, service):
        with patch.object(service, "_handle_init", new_callable=AsyncMock, side_effect=Exception("boom")):
            with pytest.raises(Exception, match="boom"):
                await service.process_event("gmail.init", {})

    @pytest.mark.asyncio
    async def test_connector_name_with_spaces(self, service):
        with patch.object(service, "_handle_init", new_callable=AsyncMock, return_value=True):
            result = await service.process_event("Google Drive.init", {"orgId": "org1"})
            assert result is True


# ===========================================================================
# _handle_init
# ===========================================================================


class TestHandleInit:
    _APP_DOC = {"_key": "c1", "orgId": "org1", "scope": "personal", "createdBy": "user-1"}

    @pytest.mark.asyncio
    async def test_success(self, service):
        mock_conn = AsyncMock()
        mock_conn.init = AsyncMock(return_value=True)
        service.graph_provider.get_document = AsyncMock(return_value=self._APP_DOC)
        with patch("app.connectors.services.event_service.ConnectorFactory") as mock_factory, \
             patch("app.connectors.services.event_service.GraphDataStore"), \
             patch.object(service, "_store_connector"):
            mock_factory.create_connector = AsyncMock(return_value=mock_conn)
            result = await service._handle_init("gmail", {"orgId": "org1", "connectorId": "c1"})
            assert result is True

    @pytest.mark.asyncio
    async def test_no_org_id(self, service):
        result = await service._handle_init("gmail", {"connectorId": "c1"})
        assert result is False

    @pytest.mark.asyncio
    async def test_factory_fails(self, service):
        service.graph_provider.get_document = AsyncMock(return_value=self._APP_DOC)
        with patch("app.connectors.services.event_service.ConnectorFactory") as mock_factory, \
             patch("app.connectors.services.event_service.GraphDataStore"):
            mock_factory.create_connector = AsyncMock(return_value=None)
            result = await service._handle_init("gmail", {"orgId": "org1", "connectorId": "c1"})
            assert result is False

    @pytest.mark.asyncio
    async def test_init_returns_false(self, service):
        mock_conn = AsyncMock()
        mock_conn.init = AsyncMock(return_value=False)
        service.graph_provider.get_document = AsyncMock(return_value=self._APP_DOC)
        with patch("app.connectors.services.event_service.ConnectorFactory") as mock_factory, \
             patch("app.connectors.services.event_service.GraphDataStore"):
            mock_factory.create_connector = AsyncMock(return_value=mock_conn)
            result = await service._handle_init("gmail", {"orgId": "org1", "connectorId": "c1"})
            assert result is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("init", [
        AsyncMock(return_value=False),
        AsyncMock(side_effect=OSError("share unreachable")),
    ], ids=["returns_false", "raises"])
    async def test_failed_init_disposes_the_connector(self, service, init) -> None:
        """The factory hands the connector an open processor; a redelivered init
        event builds another, so each failure must close its own."""
        mock_conn = AsyncMock()
        mock_conn.init = init
        service.graph_provider.get_document = AsyncMock(return_value=self._APP_DOC)
        with patch("app.connectors.services.event_service.ConnectorFactory") as mock_factory, \
             patch("app.connectors.services.event_service.GraphDataStore"), \
             patch("app.connectors.services.event_service.dispose_connector",
                   new_callable=AsyncMock) as dispose:
            mock_factory.create_connector = AsyncMock(return_value=mock_conn)
            if init.side_effect is None:
                assert await service._handle_init("gmail", {"orgId": "org1", "connectorId": "c1"}) is False
            else:
                with pytest.raises(OSError):
                    await service._handle_init("gmail", {"orgId": "org1", "connectorId": "c1"})

        dispose.assert_awaited_once_with(mock_conn)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("inserted", [False, True], ids=["before_insert", "after_insert"])
    async def test_a_store_failure_disposes_only_an_uncached_connector(self, service, inserted) -> None:
        """Failing before the cache holds it leaves no one to close it; once
        cached, closing it would break the tasks that pick it up."""
        mock_conn = AsyncMock()
        mock_conn.init = AsyncMock(return_value=True)
        service.app_container = MagicMock(spec=["connector_notification_service"])
        service.app_container.connectors_map = {}
        service.graph_provider.get_document = AsyncMock(return_value=self._APP_DOC)

        async def store(connector_id, connector) -> None:
            if inserted:
                service.app_container.connectors_map[connector_id] = connector
            raise RuntimeError("cache")

        with patch("app.connectors.services.event_service.ConnectorFactory") as mock_factory, \
             patch("app.connectors.services.event_service.GraphDataStore"), \
             patch.object(service, "_store_connector", side_effect=store), \
             patch.object(service, "_config_service_for", return_value=AsyncMock()), \
             patch("app.connectors.services.event_service.dispose_connector",
                   new_callable=AsyncMock) as dispose:
            mock_factory.create_connector = AsyncMock(return_value=mock_conn)
            with pytest.raises(RuntimeError, match="cache"):
                await service._handle_init("gmail", {"orgId": "org1", "connectorId": "c1"})

        if inserted:
            dispose.assert_not_awaited()
        else:
            dispose.assert_awaited_once_with(mock_conn)

def _close_then_raise(key, coro):
    """start_if_idle owns the coroutine, so a raising stub must still close it
    or the test emits 'coroutine was never awaited'."""
    coro.close()
    raise Exception("schedule failed")


# ===========================================================================
# _handle_start_sync
# ===========================================================================


class TestHandleStartSync:
    @pytest.mark.asyncio
    async def test_no_org_id(self, service):
        result = await service._handle_start_sync("gmail", {"connectorId": "c1"})
        assert result is False

    @pytest.mark.asyncio
    async def test_normal_sync(self, service):
        mock_conn = AsyncMock()
        mock_conn.run_sync = AsyncMock()
        with patch.object(service, "_ensure_connector", new_callable=AsyncMock, return_value=mock_conn), \
             patch.object(service, "_get_connector", return_value=mock_conn), \
             patch.object(service, "_update_app_status", new_callable=AsyncMock), \
             current_coordinator() as mock_stm:
            mock_stm.is_running_here.return_value = False
            mock_stm.spawn = AsyncMock(side_effect=spawned)
            result = await service._handle_start_sync("gmail", {"orgId": "org1", "connectorId": "c1"})
            assert result is True

    @pytest.mark.asyncio
    async def test_scheduled_sync_is_ignored_while_one_is_running(self, service):
        """A tick landing mid-sync must not cancel it.

        start_sync cancels and restarts, so a sync slower than its own interval
        could be killed and restarted for ever and never finish. The request is
        declined and acknowledged instead.
        """
        mock_conn = AsyncMock()
        mock_conn.run_sync = AsyncMock()
        with patch.object(service, "_ensure_connector", new_callable=AsyncMock, return_value=mock_conn), \
             patch.object(service, "_get_connector", return_value=mock_conn), \
             patch.object(service, "_update_app_status", new_callable=AsyncMock), \
             current_coordinator() as mock_stm:
            mock_stm.spawn = AsyncMock(side_effect=declined)  # already running

            result = await service._handle_start_sync(
                "gmail", {"orgId": "org1", "connectorId": "c1"}
            )

        # Acknowledged: the work is already in flight, so redelivering would
        # only repeat the decision.
        assert result is True
        mock_stm.spawn.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_declined_sync_is_recorded_for_re_issue(self, service):
        """A declined request must not be silently dropped.

        Declining is only safe if the intent survives: the running sync hands the
        request back from its finalizer. Without this the connector can be left
        never syncing at all — the tick that would have started it was thrown
        away because one was in flight.
        """
        mock_conn = AsyncMock()
        mock_conn.run_sync = AsyncMock()
        with patch.object(service, "_ensure_connector", new_callable=AsyncMock, return_value=mock_conn), \
             patch.object(service, "_get_connector", return_value=mock_conn), \
             patch.object(service, "_update_app_status", new_callable=AsyncMock), \
             patch.object(service, "_persist_pending_resync", new_callable=AsyncMock) as mock_persist, \
             current_coordinator() as mock_stm:
            mock_stm.spawn = AsyncMock(side_effect=declined)  # already running

            result = await service._handle_start_sync(
                "gmail", {"orgId": "org1", "connectorId": "c1"}
            )

        assert result is True
        mock_persist.assert_awaited_once_with("c1")

    @pytest.mark.asyncio
    async def test_declined_full_sync_keeps_the_full_sync_intent(self, service):
        """A declined *full* sync must come back as a full sync, not a normal one."""
        mock_conn = AsyncMock()
        mock_conn.run_sync = AsyncMock()
        with patch.object(service, "_ensure_connector", new_callable=AsyncMock, return_value=mock_conn), \
             patch.object(service, "_get_connector", return_value=mock_conn), \
             patch.object(service, "_update_app_status", new_callable=AsyncMock), \
             patch.object(service, "_persist_pending_resync", new_callable=AsyncMock) as mock_persist, \
             current_coordinator() as mock_stm:
            mock_stm.spawn = AsyncMock(side_effect=declined)

            result = await service._handle_start_sync(
                "gmail", {"orgId": "org1", "connectorId": "c1", "fullSync": True}
            )

        assert result is True
        mock_persist.assert_awaited_once_with("c1", full_sync=True)

    @pytest.mark.asyncio
    async def test_full_sync_success(self, service):
        mock_conn = AsyncMock()
        mock_conn.run_sync = AsyncMock()
        with patch.object(service, "_ensure_connector", new_callable=AsyncMock, return_value=mock_conn), \
             patch.object(service, "_get_connector", return_value=mock_conn), \
             patch.object(service, "_update_app_status", new_callable=AsyncMock), \
             current_coordinator() as mock_stm:
            mock_stm.is_running_here.return_value = False
            mock_stm.spawn = AsyncMock(side_effect=spawned)
            result = await service._handle_start_sync("gmail", {
                "orgId": "org1", "connectorId": "c1", "fullSync": True
            })
            assert result is True

    @pytest.mark.asyncio
    async def test_full_sync_lock_fails(self, service):
        mock_conn = AsyncMock()
        with patch.object(service, "_ensure_connector", new_callable=AsyncMock, return_value=mock_conn), \
             patch.object(service, "_get_connector", return_value=mock_conn), \
             patch.object(service, "_update_app_status", new_callable=AsyncMock, side_effect=Exception("lock fail")):
            result = await service._handle_start_sync("gmail", {
                "orgId": "org1", "connectorId": "c1", "fullSync": True
            })
            assert result is False

    @pytest.mark.asyncio
    async def test_connector_not_found(self, service):
        # Apps doc is now fetched before init so disabled connectors can be skipped
        with patch.object(service, "_ensure_connector", new_callable=AsyncMock, return_value=None), \
             patch.object(service, "_get_connector", return_value=None):
            result = await service._handle_start_sync("gmail", {"orgId": "org1", "connectorId": "c1"})
            assert result is False
            # Before the sync is admitted, and again once it is.
            read = call(document_key="c1", collection=CollectionNames.APPS.value, raise_on_error=True)
            assert service.graph_provider.get_document.await_args_list == [read, read]

    @pytest.mark.asyncio
    async def test_start_sync_skips_inactive_connector(self, service):
        service.graph_provider.get_document = AsyncMock(
            return_value={"_key": "c1", ConnectorStateKeys.IS_ACTIVE: False, ConnectorStateKeys.IS_AUTHENTICATED: False}
        )
        with patch.object(service, "_ensure_connector", new_callable=AsyncMock) as mock_ensure:
            result = await service._handle_start_sync("gmail", {"orgId": "org1", "connectorId": "c1"})
            # Acked, not redelivered: disabled is a deliberate state, so False
            # would stall the partition behind a connector that will never run.
            assert result is True
            mock_ensure.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_start_sync_skips_unauthenticated_connector(self, service):
        """isAuthenticated=False alone (e.g. dead refresh token) must also skip."""
        service.graph_provider.get_document = AsyncMock(
            return_value={"_key": "c1", ConnectorStateKeys.IS_ACTIVE: True, ConnectorStateKeys.IS_AUTHENTICATED: False}
        )
        with patch.object(service, "_ensure_connector", new_callable=AsyncMock) as mock_ensure:
            result = await service._handle_start_sync("gmail", {"orgId": "org1", "connectorId": "c1"})
            # Acked, not redelivered: disabled is a deliberate state, so False
            # would stall the partition behind a connector that will never run.
            assert result is True
            mock_ensure.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("stored", "links"), [({"orgId": "org2"}, []), ({"orgId": "nobody"}, ["org1"]), ({}, ["org1", "org2"]), ({}, ["org2"]), ({}, [])])
    async def test_start_sync_skips_a_connector_that_is_not_the_orgs(self, service, stored: dict, links: list[str]) -> None:
        service.graph_provider.get_document = AsyncMock(return_value={"_key": "c1", ConnectorStateKeys.IS_ACTIVE: True, **stored})
        service.graph_provider.get_edges_to_node = AsyncMock(return_value=[{"from_id": org} for org in links])
        with patch.object(service, "_ensure_connector", new_callable=AsyncMock) as mock_ensure:
            assert await service._handle_start_sync("gmail", {"orgId": "org1", "connectorId": "c1"}) is True
            mock_ensure.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("state", ["free", "at_capacity", "held_elsewhere"])
    @pytest.mark.parametrize(("stored", "links", "dropped"), [
        ({"orgId": "org2"}, [], False),                 # another org's: its queue entry is that org's own
        ({}, ["org2"], False),
        ({"orgId": "nobody"}, ["org1"], True),          # nobody's: no org may run it, and every drain would publish it again
        ({}, ["org1", "org2"], True),
        ({}, [], True),
    ])
    async def test_a_refused_sync_leaves_the_owners_queue_entry_alone(
        self, service, state: str, stored: dict, links: list[str], dropped: bool,
    ) -> None:
        service.graph_provider.get_document = AsyncMock(return_value={
            "_key": "c1", ConnectorStateKeys.IS_ACTIVE: True, "status": "QUEUED", ConnectorStateKeys.PENDING_RESYNC: True, **stored,
        })
        service.graph_provider.get_edges_to_node = AsyncMock(return_value=[{"from_id": org} for org in links])
        service.graph_provider.update_node = AsyncMock()
        admitted = {"free": contextlib.nullcontext, "at_capacity": at_capacity, "held_elsewhere": held_elsewhere}[state]
        with admitted(), patch.object(service, "_ensure_connector", new_callable=AsyncMock) as mock_ensure:
            assert await service._handle_start_sync("gmail", {"orgId": "org1", "connectorId": "c1", "fullSync": True}) is True
            mock_ensure.assert_not_awaited()
        written = [c.args[2] for c in service.graph_provider.update_node.await_args_list]
        assert [(w.get("status"), w.get(ConnectorStateKeys.PENDING_RESYNC)) for w in written] == ([("IDLE", False)] if dropped else [])

    @pytest.mark.asyncio
    async def test_start_sync_runs_a_connector_that_only_the_org_links(self, service) -> None:
        service.graph_provider.get_document = AsyncMock(return_value={"_key": "c1", ConnectorStateKeys.IS_ACTIVE: True})
        service.graph_provider.get_edges_to_node = AsyncMock(return_value=[{"from_id": "org1"}])
        with patch.object(service, "_ensure_connector", new_callable=AsyncMock, return_value=None) as mock_ensure:
            await service._handle_start_sync("gmail", {"orgId": "org1", "connectorId": "c1"})
            mock_ensure.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_connector_that_cannot_be_read_is_not_synced_and_the_event_is_delivered_again(self, service) -> None:
        """A store answers a failed read with None unless it is asked to raise; None would skip the check of whose it is."""
        async def read(*_a: object, raise_on_error: bool = False, **_k: object) -> None:
            if raise_on_error:
                raise RuntimeError("graph down")

        service.graph_provider.get_document = AsyncMock(side_effect=read)
        with patch.object(service, "_ensure_connector", new_callable=AsyncMock) as mock_ensure:
            assert await service._handle_start_sync("gmail", {"orgId": "org1", "connectorId": "c1"}) is False
            service.graph_provider.get_document = AsyncMock(return_value={"_key": "c1", ConnectorStateKeys.IS_ACTIVE: True})
            service.graph_provider.get_edges_to_node = AsyncMock(side_effect=RuntimeError("graph down"))
            assert await service._handle_start_sync("gmail", {"orgId": "org1", "connectorId": "c1"}) is False
            mock_ensure.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_start_sync_proceeds_for_active_connector(self, service):
        service.graph_provider.get_document = AsyncMock(
            return_value={"_key": "c1", "orgId": "org1", ConnectorStateKeys.IS_ACTIVE: True, ConnectorStateKeys.IS_AUTHENTICATED: True}
        )
        with patch.object(service, "_ensure_connector", new_callable=AsyncMock, return_value=None) as mock_ensure, \
             patch.object(service, "_get_connector", return_value=None):
            result = await service._handle_start_sync("gmail", {"orgId": "org1", "connectorId": "c1"})
            mock_ensure.assert_awaited_once()
            assert result is False

    @pytest.mark.asyncio
    async def test_pending_full_sync_triggers_full_sync(self, service):
        """Verify that pendingFullSync from connector doc triggers full sync even if payload is false."""

        mock_conn = AsyncMock()
        mock_conn.run_sync = AsyncMock()
        
        # Mock connector document with pendingFullSync=True
        connector_doc = {
            "_key": "c1",
            "orgId": "org1",
            ConnectorStateKeys.PENDING_FULL_SYNC: True
        }
        service.graph_provider.get_document = AsyncMock(return_value=connector_doc)
        service.graph_provider.update_node = AsyncMock()
        
        with patch.object(service, "_ensure_connector", new_callable=AsyncMock, return_value=mock_conn), \
             patch.object(service, "_get_connector", return_value=mock_conn), \
             patch.object(service, "_update_app_status", new_callable=AsyncMock), \
             current_coordinator() as mock_stm:
            mock_stm.is_running_here.return_value = False
            mock_stm.spawn = AsyncMock(side_effect=spawned)
            
            # Call with fullSync=False in payload, but pendingFullSync=True in doc
            result = await service._handle_start_sync("gmail", {
                "orgId": "org1", "connectorId": "c1", "fullSync": False
            })
            
            assert result is True
            
            # Verify get_document was called to fetch connector doc
            # Before the sync is admitted, and again once it is.
            read = call(document_key="c1", collection=CollectionNames.APPS.value, raise_on_error=True)
            assert service.graph_provider.get_document.await_args_list == [read, read]
            
            # Verify full sync path was taken (delete sync points called)
            service.graph_provider.delete_sync_points_by_connector_id.assert_awaited_once_with(
                connector_id="c1"
            )
            # Links are not deleted up front any more: a sync cut off partway
            # left everything it had not reached readable by nobody.
            service.graph_provider.delete_connector_sync_edges.assert_not_awaited()
            
            # The sync task clears pendingFullSync in its first status write. A
            # second write from here raced it on the same app doc.
            service.graph_provider.update_node.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_manual_full_sync_without_pending_skips_flag_clear(self, service):
        """Manual fullSync with no pendingFullSync in DB should not write pendingFullSync=False."""

        mock_conn = AsyncMock()
        mock_conn.run_sync = AsyncMock()

        connector_doc = {
            "_key": "c1",
            "orgId": "org1",
            ConnectorStateKeys.PENDING_FULL_SYNC: False,
        }
        service.graph_provider.get_document = AsyncMock(return_value=connector_doc)
        service.graph_provider.update_node = AsyncMock()

        with patch.object(service, "_ensure_connector", new_callable=AsyncMock, return_value=mock_conn), \
             patch.object(service, "_get_connector", return_value=mock_conn), \
             patch.object(service, "_update_app_status", new_callable=AsyncMock), \
             current_coordinator() as mock_stm:
            mock_stm.is_running_here.return_value = False
            mock_stm.spawn = AsyncMock(side_effect=spawned)

            result = await service._handle_start_sync("gmail", {
                "orgId": "org1",
                "connectorId": "c1",
                "fullSync": True,
            })

            assert result is True
            mock_stm.spawn.assert_awaited_once()
            service.graph_provider.update_node.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_pending_full_sync_not_cleared_on_prep_failure(self, service):
        """Verify that pendingFullSync is NOT cleared if full sync prep fails catastrophically.

        Sync point deletion errors are caught and logged (prep continues); use start_sync failure
        to hit the outer prep except block (same as losing the race before clearing pending).
        """

        mock_conn = AsyncMock()
        
        # Mock connector document with pendingFullSync=True
        connector_doc = {
            "_key": "c1",
            "orgId": "org1",
            ConnectorStateKeys.PENDING_FULL_SYNC: True
        }
        service.graph_provider.get_document = AsyncMock(return_value=connector_doc)
        service.graph_provider.update_node = AsyncMock()
        
        with patch.object(service, "_ensure_connector", new_callable=AsyncMock, return_value=mock_conn), \
             patch.object(service, "_get_connector", return_value=mock_conn), \
             patch.object(service, "_update_app_status", new_callable=AsyncMock), \
             current_coordinator() as mock_stm:
            mock_stm.is_running_here.return_value = False
            mock_stm.spawn = AsyncMock(side_effect=_close_then_raise)
            
            result = await service._handle_start_sync("gmail", {
                "orgId": "org1", "connectorId": "c1", "fullSync": False
            })
            
            assert result is False
            
            # Verify pendingFullSync was NOT cleared since prep failed
            # update_node should not have been called with pendingFullSync=False
            for call in service.graph_provider.update_node.call_args_list:
                kwargs = call[1]
                updates = kwargs.get("node_updates") if kwargs else None
                if updates is None and call[0]:
                    # Positional: update_node(key, collection, node_updates)
                    if len(call[0]) >= 3:
                        updates = call[0][2]
                if isinstance(updates, dict) and updates.get(ConnectorStateKeys.PENDING_FULL_SYNC) is not None:
                    pytest.fail("pendingFullSync should not be cleared on prep failure")

    @pytest.mark.asyncio
    async def test_no_pending_full_sync_normal_sync(self, service):
        """Verify that normal sync works when no pendingFullSync flag is set."""

        mock_conn = AsyncMock()
        mock_conn.run_sync = AsyncMock()
        
        # Mock connector document without pendingFullSync
        connector_doc = {
            "_key": "c1",
            "orgId": "org1",
        }
        service.graph_provider.get_document = AsyncMock(return_value=connector_doc)
        service.graph_provider.update_node = AsyncMock()
        
        with patch.object(service, "_ensure_connector", new_callable=AsyncMock, return_value=mock_conn), \
             patch.object(service, "_get_connector", return_value=mock_conn), \
             patch.object(service, "_update_app_status", new_callable=AsyncMock), \
             current_coordinator() as mock_stm:
            mock_stm.is_running_here.return_value = False
            mock_stm.spawn = AsyncMock(side_effect=spawned)
            
            result = await service._handle_start_sync("gmail", {
                "orgId": "org1", "connectorId": "c1", "fullSync": False
            })
            
            assert result is True
            mock_stm.spawn.assert_awaited_once()
            
            # Verify normal sync path was taken (delete NOT called)
            service.graph_provider.delete_sync_points_by_connector_id.assert_not_awaited()
            service.graph_provider.delete_connector_sync_edges.assert_not_awaited()
            
            # Verify pendingFullSync was NOT cleared (not in full sync path)
            service.graph_provider.update_node.assert_not_awaited()


# ===========================================================================
# run_sync_task
# ===========================================================================


def _written_statuses(gp) -> list:
    """Status writes in order: the start status is an upsert, the final IDLE a
    non-creating update, so it cannot resurrect a connector deleted meanwhile."""
    out = []
    for name, args, _kwargs in gp.mock_calls:
        if name == "batch_upsert_nodes":
            out.append(args[0][0]["status"])
        elif name == "update_node" and isinstance(args[2], dict) and "status" in args[2]:
            out.append(args[2]["status"])
    return out


class TestRunSyncTask:
    """run_sync_task replaced EventService._run_sync_and_clear_status.

    The status writes moved inside the task so a cancelled task can no longer
    overwrite its successor's status, so these assert on the graph provider
    rather than on a service method.
    """

    @pytest.mark.asyncio
    async def test_writes_start_then_idle(self):
        from app.config.constants.arangodb import AppStatus
        from app.connectors.core.sync.sync_runner import run_sync_task

        gp, logger = AsyncMock(), MagicMock()
        conn = AsyncMock()
        conn.run_sync = AsyncMock()

        await run_sync_task(conn, "c1", gp, logger)

        conn.run_sync.assert_awaited_once()
        written = _written_statuses(gp)
        assert written == [AppStatus.SYNCING.value, AppStatus.IDLE.value]

    @pytest.mark.asyncio
    async def test_start_status_is_configurable(self):
        from app.config.constants.arangodb import AppStatus
        from app.connectors.core.sync.sync_runner import run_sync_task

        gp, logger = AsyncMock(), MagicMock()
        conn = AsyncMock()
        conn.run_sync = AsyncMock()

        await run_sync_task(
            conn, "c1", gp, logger, start_status=AppStatus.FULL_SYNCING.value
        )

        first = gp.batch_upsert_nodes.await_args_list[0].args[0][0]
        assert first["status"] == AppStatus.FULL_SYNCING.value

    @pytest.mark.asyncio
    async def test_idle_is_written_even_when_sync_raises(self):
        from app.config.constants.arangodb import AppStatus
        from app.connectors.core.sync.sync_runner import run_sync_task

        gp, logger = AsyncMock(), MagicMock()
        conn = AsyncMock()
        conn.run_sync = AsyncMock(side_effect=RuntimeError("sync fail"))

        with pytest.raises(RuntimeError, match="sync fail"):
            await run_sync_task(conn, "c1", gp, logger)

        written = _written_statuses(gp)
        assert written[-1] == AppStatus.IDLE.value

    @pytest.mark.asyncio
    async def test_an_unrecorded_start_stops_the_run(self):
        from app.connectors.core.sync.sync_runner import run_sync_task

        gp, logger = AsyncMock(), MagicMock()
        gp.batch_upsert_nodes = AsyncMock(side_effect=Exception("db down"))
        conn = AsyncMock()
        conn.run_sync = AsyncMock()

        # A reindex sees a sync by its start time, so a run whose start is not recorded must not write.
        with patch("app.connectors.core.sync.sync_runner.asyncio.sleep", new=AsyncMock()), pytest.raises(RuntimeError):
            await run_sync_task(conn, "c1", gp, logger)
        conn.run_sync.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_cancellation_still_writes_idle(self):
        """The IDLE write runs as a shielded detached task precisely so a
        cancel landing during unwind cannot leave the connector stuck SYNCING."""

        from app.config.constants.arangodb import AppStatus
        from app.connectors.core.sync.sync_runner import run_sync_task

        gp, logger = AsyncMock(), MagicMock()
        started = asyncio.Event()

        async def _blocked():
            started.set()
            await asyncio.sleep(30)

        conn = AsyncMock()
        conn.run_sync = _blocked

        task = asyncio.create_task(run_sync_task(conn, "c1", gp, logger))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        await asyncio.sleep(0.05)  # let the detached cleanup land
        written = _written_statuses(gp)
        assert AppStatus.IDLE.value in written

    @pytest.mark.asyncio
    async def test_skipped_sync_clears_status_without_persisting_error(self, caplog):
        from app.config.constants.arangodb import AppStatus
        from app.connectors.core.base.connector.connector_service import (
            ConnectorSyncSkippedError,
        )
        from app.connectors.core.constants import ConnectorErrorCodes
        from app.connectors.core.sync.sync_runner import run_sync_task

        gp, logger = AsyncMock(), logging.getLogger("test.skipped_sync")
        caplog.set_level(logging.DEBUG, logger="test.skipped_sync")
        conn = AsyncMock()
        conn.run_sync = AsyncMock(
            side_effect=ConnectorSyncSkippedError(
                ConnectorErrorCodes.DESKTOP_OFFLINE, "asleep"
            )
        )

        # A skip is not a crash: it must not propagate, and the only writes
        # are the status transitions. Presence is read live by the UI.
        await run_sync_task(conn, "c1", gp, logger)

        assert _written_statuses(gp) == [
            AppStatus.SYNCING.value,
            AppStatus.IDLE.value,
        ]
        ends = [r for r in caplog.records if r.getMessage() == "sync_run.end"]
        assert len(ends) == 1 and ends[0].levelno == logging.INFO
        fields = log_record_fields(ends[0])
        assert fields["outcome"] == "skipped" and fields["reason"] == ConnectorErrorCodes.DESKTOP_OFFLINE
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


# ===========================================================================
# _handle_reindex
# ===========================================================================


class TestHandleReindex:
    @pytest.mark.asyncio
    async def test_missing_org_id(self, service):
        with pytest.raises(NonRetryableError):
            await service._handle_reindex("gmail", {"connectorId": "c1"})

    @pytest.mark.asyncio
    async def test_missing_connector_id(self, service):
        result = await service._handle_reindex("gmail", {"orgId": "org1"})
        assert result is False

    @pytest.mark.asyncio
    async def test_connector_not_found(self, service):
        with patch.object(service, "_ensure_connector", new_callable=AsyncMock, return_value=None):
            result = await service._handle_reindex("gmail", {"orgId": "org1", "connectorId": "c1"})
            assert result is False

    @pytest.mark.asyncio
    async def test_by_record_id(self, service):
        mock_conn = AsyncMock()
        mock_conn.app = MagicMock()
        mock_app_name = MagicMock()
        mock_app_name.name = "GMAIL"
        mock_conn.app.get_app_name.return_value = mock_app_name
        mock_conn.reindex_records = AsyncMock()

        service.graph_provider.get_records_by_parent_record = AsyncMock(return_value=[])

        with patch.object(service, "_ensure_connector", new_callable=AsyncMock, return_value=mock_conn), \
             patch("app.connectors.services.event_service.Connectors") as mock_connectors:
            mock_connectors.GMAIL = MagicMock()
            result = await service._handle_reindex("gmail", {
                "orgId": "org1", "connectorId": "c1", "recordId": "r1", "depth": 1
            })
            assert result is True

    @pytest.mark.asyncio
    async def test_by_record_group_id(self, service):
        mock_conn = AsyncMock()
        mock_conn.app = MagicMock()
        mock_app_name = MagicMock()
        mock_app_name.name = "GMAIL"
        mock_conn.app.get_app_name.return_value = mock_app_name
        mock_conn.reindex_records = AsyncMock()

        service.graph_provider.get_records_by_record_group = AsyncMock(return_value=[])

        with patch.object(service, "_ensure_connector", new_callable=AsyncMock, return_value=mock_conn), \
             patch("app.connectors.services.event_service.Connectors") as mock_connectors:
            mock_connectors.GMAIL = MagicMock()
            result = await service._handle_reindex("gmail", {
                "orgId": "org1", "connectorId": "c1", "recordGroupId": "rg1"
            })
            assert result is True

    @pytest.mark.asyncio
    async def test_by_status_filters(self, service):
        mock_conn = AsyncMock()
        mock_conn.app = MagicMock()
        mock_app_name = MagicMock()
        mock_app_name.name = "GMAIL"
        mock_conn.app.get_app_name.return_value = mock_app_name
        mock_conn.reindex_records = AsyncMock()

        service.graph_provider.get_records_by_status = AsyncMock(return_value=[])

        with patch.object(service, "_ensure_connector", new_callable=AsyncMock, return_value=mock_conn), \
             patch("app.connectors.services.event_service.Connectors") as mock_connectors:
            mock_connectors.GMAIL = MagicMock()
            result = await service._handle_reindex("gmail", {
                "orgId": "org1", "connectorId": "c1", "statusFilters": ["FAILED"]
            })
            assert result is True

    @pytest.mark.asyncio
    async def test_schedules_background_task_and_returns_immediately(self, service):
        """_handle_reindex must hand off and return, never page inline.

        The Kafka poll loop awaits this handler, so doing the work here would stall
        polling and get the consumer evicted.
        """
        mock_conn = AsyncMock()
        mock_conn.app = MagicMock()
        mock_app_name = MagicMock()
        mock_app_name.name = "GMAIL"
        mock_conn.app.get_app_name.return_value = mock_app_name
        mock_conn.reindex_records = AsyncMock()

        service.graph_provider.get_records_by_status = AsyncMock(side_effect=[[], []])

        with patch.object(service, "_ensure_connector", new_callable=AsyncMock, return_value=mock_conn), \
             patch("app.connectors.services.event_service.Connectors") as mock_connectors, \
             patch.object(reindex_task_manager, "start_if_idle", new_callable=AsyncMock) as mock_start:
            mock_connectors.GMAIL = MagicMock()
            result = await service._handle_reindex("gmail", {
                "orgId": "org1", "connectorId": "c1"
            })

            assert result is True
            mock_start.assert_awaited_once()
            # Nothing may have been fetched on the handler's own thread of control.
            service.graph_provider.get_records_by_status.assert_not_awaited()
            # Close the coroutine start_if_idle was handed but never ran.
            mock_start.await_args.args[1].close()

    @pytest.mark.asyncio
    async def test_duplicate_event_does_not_restart_running_reindex(self, service):
        """A redelivered event must collapse onto the in-flight task, not restart it."""
        mock_conn = AsyncMock()
        mock_conn.app = MagicMock()
        mock_app_name = MagicMock()
        mock_app_name.name = "GMAIL"
        mock_conn.app.get_app_name.return_value = mock_app_name

        with patch.object(service, "_ensure_connector", new_callable=AsyncMock, return_value=mock_conn), \
             patch("app.connectors.services.event_service.Connectors") as mock_connectors, \
             patch.object(reindex_task_manager, "start_if_idle", new_callable=AsyncMock, return_value=None) as mock_start:
            mock_connectors.GMAIL = MagicMock()
            result = await service._handle_reindex("gmail", {
                "orgId": "org1", "connectorId": "c1"
            })

            # Still True: the event is handled, so Kafka must commit it.
            assert result is True
            mock_start.assert_awaited_once()
            mock_start.await_args.args[1].close()

    @pytest.mark.asyncio
    async def test_run_reindex_of_a_group_keeps_only_children_the_user_may_access(self, service) -> None:
        """The providers' user filter is the old model; with the batch access
        check the children are filtered through it instead."""
        mock_conn = AsyncMock()
        mock_conn.reindex_records = AsyncMock()
        batch = [MagicMock(id=rid, is_placeholder=False) for rid in ("open", "restricted")]
        service.graph_provider.get_records_by_record_group = AsyncMock(side_effect=[batch, []])
        service.graph_provider.check_access = AsyncMock(
            return_value=AccessCheck(node_ids=frozenset({"open"})),
        )
        service.graph_provider.update_indexing_status_for_record_ids = AsyncMock()

        await service._run_reindex(
            connector=mock_conn, connector_name="confluence", connector_id="c1", org_id="org1",
            record_id=None, record_group_id="rg-1", depth=1, user_key="user-key", status_filters=None,
        )

        assert service.graph_provider.get_records_by_record_group.await_args.kwargs["user_key"] is None
        service.graph_provider.check_access.assert_awaited_once_with(
            "user-key", "org1", node_ids=["open", "restricted"],
        )
        reindexed = mock_conn.reindex_records.await_args.args[0]
        assert [r.id for r in reindexed] == ["open"]

    @pytest.mark.asyncio
    async def test_run_reindex_pages_with_keyset_cursor(self, service):
        """_run_reindex walks batches by cursor and stops on a short batch."""
        mock_conn = AsyncMock()
        mock_conn.reindex_records = AsyncMock()

        batch1 = [MagicMock(id=f"rec-{i:03d}", is_placeholder=False) for i in range(50)]  # < batch_size
        service.graph_provider.get_records_by_status = AsyncMock(side_effect=[batch1, []])
        service.graph_provider.update_indexing_status_for_record_ids = AsyncMock()

        await service._run_reindex(
            connector=mock_conn,
            connector_name="gmail",
            connector_id="c1",
            org_id="org1",
            record_id=None,
            record_group_id=None,
            depth=0,
            user_key=None,
            status_filters=["FAILED"],
        )

        mock_conn.reindex_records.assert_awaited_once()
        # A short batch ends the walk without a second fetch.
        assert service.graph_provider.get_records_by_status.await_count == 1


    @pytest.mark.asyncio
    async def test_run_reindex_stops_as_a_failure_when_a_page_cannot_be_read(self, service):
        """A failed page must not look like "reached the end".

        The records already flipped to NOT_STARTED in this run would never be
        handed to the connector, and the run would still log as completed.
        """
        from app.exceptions.graph_db_exceptions import GraphQueryError

        mock_conn = AsyncMock()
        mock_conn.reindex_records = AsyncMock()

        batch1 = [MagicMock(id=f"rec-{i:03d}", is_placeholder=False) for i in range(100)]
        service.graph_provider.get_records_by_status = AsyncMock(
            side_effect=[batch1, GraphQueryError("db down")]
        )
        service.graph_provider.update_indexing_status_for_record_ids = AsyncMock()

        with pytest.raises(GraphQueryError):
            await service._run_reindex(
                connector=mock_conn,
                connector_name="gmail",
                connector_id="c1",
                org_id="org1",
                record_id=None,
                record_group_id=None,
                depth=0,
                user_key=None,
                status_filters=["FAILED"],
            )

        assert mock_conn.reindex_records.await_count == 1
        assert not any(
            "Completed reindex" in str(call)
            for call in service.logger.info.call_args_list
        )

    @pytest.mark.asyncio
    async def test_unknown_connector_name(self, service):
        mock_conn = AsyncMock()
        mock_conn.app = MagicMock()
        mock_app_name = MagicMock()
        mock_app_name.name = "UNKNOWN_CONNECTOR"
        mock_conn.app.get_app_name.return_value = mock_app_name
        mock_conn.reindex_records = AsyncMock()

        with patch.object(service, "_ensure_connector", new_callable=AsyncMock, return_value=mock_conn), \
             patch("app.connectors.services.event_service.Connectors") as mock_connectors:
            # Make getattr return None
            mock_connectors.UNKNOWN_CONNECTOR = None
            type(mock_connectors).UNKNOWN_CONNECTOR = None
            result = await service._handle_reindex("gmail", {
                "orgId": "org1", "connectorId": "c1"
            })
            assert result is False


# ===========================================================================
# _handle_delete
# ===========================================================================


class TestHandleDelete:
    @pytest.mark.asyncio
    async def test_missing_ids(self, service):
        result = await service._handle_delete("gmail", {"orgId": "org1"})
        assert result is False

    @pytest.mark.asyncio
    async def test_success_no_records(self, service):
        with current_coordinator() as mock_stm:
            mock_stm.cancel_sync = AsyncMock()
            config_svc = AsyncMock()
            config_svc.delete_config = AsyncMock()
            service.app_container.config_service.return_value = config_svc
            result = await service._handle_delete("gmail", {
                "orgId": "org1", "connectorId": "c1"
            })
            assert result is True

    @pytest.mark.asyncio
    async def test_success_with_records(self, service):
        service.graph_provider.delete_connector_instance = AsyncMock(return_value={
            "success": True, "virtual_record_ids": ["vr1", "vr2"], "deleted_records_count": 2
        })
        with current_coordinator() as mock_stm:
            mock_stm.cancel_sync = AsyncMock()
            config_svc = AsyncMock()
            config_svc.delete_config = AsyncMock()
            service.app_container.config_service.return_value = config_svc
            result = await service._handle_delete("gmail", {
                "orgId": "org1", "connectorId": "c1"
            })
            assert result is True
            # The record cleanup, then the entity cleanup.
            sent = [c.kwargs["message"]["eventType"]
                    for c in service.app_container.messaging_producer.send_message.await_args_list]
            assert sent == ["bulkDeleteRecords", "deleteConnectorEntities"]

    @pytest.mark.asyncio
    async def test_graph_delete_fails_reverts(self, service):
        service.graph_provider.get_document = AsyncMock(return_value={"_key": "c1", "status": "DELETING"})
        service.graph_provider.delete_connector_instance = AsyncMock(return_value={
            "success": False, "error": "DB error"
        })
        with current_coordinator() as mock_stm:
            mock_stm.cancel_sync = AsyncMock()
            result = await service._handle_delete("gmail", {
                "orgId": "org1", "connectorId": "c1", "previousIsActive": True
            })
            # Put back and done: False would have the event delivered again and delete the connector that was kept.
            assert result is True
            assert service.graph_provider.batch_upsert_nodes.await_count >= 1

    @pytest.mark.asyncio
    async def test_a_partial_delete_whose_next_read_fails_is_not_put_back(self, service) -> None:
        app = {"_key": "c1", "status": "DELETING"}
        service.graph_provider.get_document = AsyncMock(side_effect=[app, ConnectionError("store down"), app])
        service.graph_provider.delete_connector_instance = AsyncMock(return_value={"success": False, "partial": True, "error": "x"})
        with current_coordinator():
            assert await service._handle_delete("gmail", {"orgId": "org1", "connectorId": "c1", "previousIsActive": True}) is False
        service.graph_provider.batch_upsert_nodes.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_delete_event_naming_another_org_changes_nothing(self, service) -> None:
        service.graph_provider.get_document = AsyncMock(return_value={"_key": "c1", "status": "DELETING", "orgId": "org2"})
        service.graph_provider.delete_connector_instance = AsyncMock()
        with current_coordinator() as coordinator:
            result = await service._handle_delete("gmail", {"orgId": "org1", "connectorId": "c1", "previousIsActive": True})
        assert result is False
        service.graph_provider.delete_connector_instance.assert_not_awaited()
        service.graph_provider.batch_upsert_nodes.assert_not_awaited()
        service.app_container.config_service().set_config.assert_not_called()
        coordinator.cancel_and_wait.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_delete_that_stopped_part_way_stays_deleting(self, service) -> None:
        """Part of the connector and its grants are gone: reverting the status would show an active connector nobody can open."""
        service.graph_provider.get_document = AsyncMock(return_value={"_key": "c1", "status": "DELETING"})
        service.graph_provider.delete_connector_instance = AsyncMock(return_value={"success": False, "partial": True, "error": "worker killed"})
        with current_coordinator() as mock_stm:
            mock_stm.cancel_sync = AsyncMock()
            result = await service._handle_delete("gmail", {"orgId": "org1", "connectorId": "c1", "previousIsActive": True})
        assert result is False
        service.graph_provider.batch_upsert_nodes.assert_not_awaited()
        service.app_container.messaging_producer.send_message.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_connector_the_graph_delete_already_removed_is_acked_not_recreated(self, service):
        service.graph_provider.delete_connector_instance = AsyncMock(return_value={
            "success": False, "error": "Connector instance c1 not found"
        })
        config_svc = AsyncMock()
        service.app_container.config_service.return_value = config_svc
        with current_coordinator() as mock_stm:
            mock_stm.cancel_sync = AsyncMock()
            result = await service._handle_delete("gmail", {
                "orgId": "org1", "connectorId": "c1", "previousIsActive": True
            })
        assert result is True
        service.graph_provider.batch_upsert_nodes.assert_not_awaited()
        # Its credentials and storage are left to the release its intent keeps: only the delete's own lease goes.
        assert [c.args[0] for c in config_svc.delete_config.await_args_list] == ["/services/connectors/c1/deleteLease"]

    async def _delete_gone(self, service, pre_read: dict | None) -> tuple[bool, AsyncMock]:
        """The cascade's answer is lost and the connector then reads as gone; *pre_read* is the app read before it."""
        service.graph_provider.get_document = AsyncMock(side_effect=[pre_read, None, None])
        service.graph_provider.delete_connector_instance = AsyncMock(return_value={"success": False, "error": "reply lost"})
        with current_coordinator() as mock_stm, patch.object(
            event_service_module, "free_lane_of_deleted_connector", new_callable=AsyncMock,
        ) as free:
            mock_stm.cancel_sync = AsyncMock()
            result = await service._handle_delete("drive", {"orgId": "org1", "connectorId": "c1"})
        return result, free

    @pytest.mark.parametrize("pre_read,name", [
        ({"type": "Drive", "vectorMembershipBackfilled": True}, "Drive"),
        (None, None),  # a redelivery whose first delivery removed the app
    ])
    @pytest.mark.asyncio
    async def test_a_connector_that_is_gone_still_has_its_vectors_cleaned(self, service, pre_read, name) -> None:
        result, free = await self._delete_gone(service, pre_read)
        assert result is True
        sent = [(c.kwargs["message"]["eventType"], c.kwargs["message"]["payload"])
                for c in service.app_container.messaging_producer.send_message.await_args_list]
        assert sent == [
            ("deleteConnectorEmbeddings", {"orgId": "org1", "connectorId": "c1", "connectorName": name, "recordGroupIds": []}),
            ("deleteConnectorEntities", {"orgId": "org1", "connectorId": "c1", "connectorName": name, "recordGroupIds": None}),
        ]
        free.assert_awaited_once_with(service.logger, "c1")
        service.logger.error.assert_not_called()

    @pytest.mark.parametrize("flags", [{}, {"vectorMembershipBackfilled": True, "vectorMembershipBackfillExhausted": True}])
    @pytest.mark.asyncio
    async def test_a_gone_connector_whose_points_are_untagged_says_they_persist(self, service, flags) -> None:
        result, _ = await self._delete_gone(service, {"type": "Drive", **flags})
        assert result is True
        errors = [c.args[0] for c in service.logger.error.call_args_list]
        assert errors == ["Connector predates the membership arrays; its untagged embeddings may persist"]

    @pytest.mark.asyncio
    async def test_a_failed_pre_read_still_cleans_a_gone_connector(self, service) -> None:
        service.graph_provider.get_document = AsyncMock(side_effect=[ConnectionError("store down"), None, None, None])
        service.graph_provider.delete_connector_instance = AsyncMock(return_value={"success": False, "error": "reply lost"})
        with current_coordinator() as mock_stm, patch.object(event_service_module, "free_lane_of_deleted_connector", new_callable=AsyncMock):
            mock_stm.cancel_sync = AsyncMock()
            assert await service._handle_delete("drive", {"orgId": "org1", "connectorId": "c1"}) is True
        calls = service.app_container.messaging_producer.send_message.await_args_list
        assert [(c.kwargs["topic"], c.kwargs["message"]["eventType"]) for c in calls] == [
            ("record-events", "deleteConnectorEmbeddings"), ("record-events", "deleteConnectorEntities")]

    @pytest.mark.asyncio
    async def test_an_id_only_another_org_holds_changes_nothing_where_reads_are_scoped_by_org(self, service) -> None:
        from app.core.org_context import current_or_system, for_org

        async def scoped(*_a: object, **_kw: object) -> dict | None:
            return {"_key": "c1", "orgId": "org2"} if current_or_system().kind == "system" else None

        service.graph_provider.get_document = AsyncMock(side_effect=scoped)
        service.graph_provider.delete_connector_instance = AsyncMock()
        with current_coordinator() as coordinator, for_org("org1", job="t"):
            assert await service._handle_delete("drive", {"orgId": "org1", "connectorId": "c1"}) is False
        coordinator.cancel_and_wait.assert_not_called()
        service.graph_provider.delete_connector_instance.assert_not_awaited()
        service.app_container.messaging_producer.send_message.assert_not_awaited()
        service.app_container.config_service().set_config.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_connector_that_cannot_be_read_is_not_deleted(self, service) -> None:
        service.graph_provider.get_document = AsyncMock(side_effect=ConnectionError("store down"))
        service.graph_provider.delete_connector_instance = AsyncMock()
        with current_coordinator():
            assert await service._handle_delete("drive", {"orgId": "org1", "connectorId": "c1"}) is False
        service.graph_provider.delete_connector_instance.assert_not_awaited()
        service.graph_provider.batch_upsert_nodes.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_gone_connector_whose_cleanup_publish_fails_is_still_acked(self, service) -> None:
        service.app_container.messaging_producer.send_message = AsyncMock(side_effect=RuntimeError("broker down"))
        result, free = await self._delete_gone(service, {"type": "Drive", "vectorMembershipBackfilled": True})
        assert result is True
        free.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_failure_after_the_graph_delete_committed_is_acked_without_a_revert(self, service):
        service.graph_provider.delete_connector_instance = AsyncMock(return_value={"success": True})
        with current_coordinator() as mock_stm, patch(
            "app.connectors.services.event_service.build_connector_cleanup_events",
            side_effect=RuntimeError("after the graph delete"),
        ):
            mock_stm.cancel_sync = AsyncMock()
            result = await service._handle_delete("gmail", {
                "orgId": "org1", "connectorId": "c1", "previousIsActive": True
            })
        assert result is True
        service.graph_provider.batch_upsert_nodes.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_revert_whose_read_fails_writes_nothing(self, service):
        service.graph_provider.delete_connector_instance = AsyncMock(return_value={
            "success": False, "error": "DB error"
        })
        service.graph_provider.get_document = AsyncMock(side_effect=RuntimeError("graph down"))
        with current_coordinator() as mock_stm:
            mock_stm.cancel_sync = AsyncMock()
            result = await service._handle_delete("gmail", {
                "orgId": "org1", "connectorId": "c1", "previousIsActive": True
            })
        assert result is False
        service.graph_provider.batch_upsert_nodes.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_kafka_publish_fails(self, service):
        service.graph_provider.delete_connector_instance = AsyncMock(return_value={
            "success": True, "virtual_record_ids": ["vr1"], "deleted_records_count": 1
        })
        service.app_container.messaging_producer.send_message = AsyncMock(side_effect=Exception("kafka down"))
        with current_coordinator() as mock_stm:
            mock_stm.cancel_sync = AsyncMock()
            config_svc = AsyncMock()
            config_svc.delete_config = AsyncMock()
            service.app_container.config_service.return_value = config_svc
            # Should still succeed (kafka failure is non-fatal for delete)
            result = await service._handle_delete("gmail", {
                "orgId": "org1", "connectorId": "c1"
            })
            assert result is True

    @pytest.mark.asyncio
    async def test_entity_cleanup_is_published_with_the_graph_record_groups(self, service):
        """The groups are gone from the graph after deletion, so they travel in
        the event; the indexing service runs the cleanup and retries it (KG-45)."""
        service.graph_provider.delete_connector_instance = AsyncMock(return_value={
            "success": True, "virtual_record_ids": [], "record_group_ids": ["rg-1"],
        })
        store = AsyncMock()
        service.app_container.entity_vector_store = AsyncMock(return_value=store)
        with current_coordinator() as mock_stm:
            mock_stm.cancel_sync = AsyncMock()
            service.app_container.config_service.return_value = AsyncMock()
            await service._handle_delete("gmail", {"orgId": "org1", "connectorId": "c1"})

        store.delete_entities_by_connector.assert_not_awaited()
        sent = [c.kwargs["message"] for c in service.app_container.messaging_producer.send_message.await_args_list]
        (event,) = [m for m in sent if m["eventType"] == "deleteConnectorEntities"]
        assert event["payload"]["orgId"] == "org1" and event["payload"]["connectorId"] == "c1"
        assert event["payload"]["recordGroupIds"] == ["rg-1"]


    @pytest.mark.asyncio
    async def test_the_entity_cleanup_intent_is_recorded_before_the_graph_delete(self, service):
        """A lost deleteConnectorEntities would otherwise leave the points for
        good: nothing else knows the deleted connector existed."""
        calls: list[str] = []
        config_svc = AsyncMock()

        async def record(key, value):
            calls.append(f"intent:{key}:{value['orgId']}")
            return True

        async def delete_graph(**kwargs):
            calls.append("graph-delete")
            return {"success": True, "virtual_record_ids": []}

        config_svc.set_config = AsyncMock(side_effect=record)
        bridge_cas(config_svc)
        service.graph_provider.delete_connector_instance = AsyncMock(side_effect=delete_graph)
        service.app_container.config_service.return_value = config_svc
        with current_coordinator() as mock_stm:
            mock_stm.cancel_sync = AsyncMock()
            assert await service._handle_delete("gmail", {"orgId": "org1", "connectorId": "c1"}) is True
        assert calls[:4] == [
            "intent:/services/entityCleanup/pending/org1/c1/r:org1",
            "intent:/services/storageRelease/pending/org1/c1/r:org1",
            "intent:/services/lateWriteSweep/pending/org1/c1/r:org1",
            "graph-delete",
        ]

    @pytest.mark.asyncio
    async def test_the_late_write_intent_keeps_the_groups_read_before_the_graph_delete(self, service) -> None:
        """Late links carry a record group and no connector, and the groups go with the delete."""
        written: dict[str, dict] = {}
        config_svc = AsyncMock()
        config_svc.get_config = AsyncMock(return_value=None)
        config_svc.set_config = AsyncMock(side_effect=lambda key, value: written.__setitem__(key, value) or True)
        bridge_cas(config_svc)
        service.graph_provider.get_nodes_by_filters = AsyncMock(return_value=[{"_key": "rg-1"}, {"_key": "rg-2"}])
        service.graph_provider.delete_connector_instance = AsyncMock(return_value={"success": True, "virtual_record_ids": []})
        service.app_container.config_service.return_value = config_svc
        with current_coordinator() as mock_stm:
            mock_stm.cancel_sync = AsyncMock()
            assert await service._handle_delete("gmail", {"orgId": "org1", "connectorId": "c1"}) is True

        assert written["/services/lateWriteSweep/pending/org1/c1/r"]["recordGroupIds"] == ["rg-1", "rg-2"]
        assert service.graph_provider.get_nodes_by_filters.await_args.kwargs["filters"] == {"connectorId": "c1"}

    @pytest.mark.asyncio
    async def test_groups_that_cannot_be_read_refuse_the_delete(self, service) -> None:
        """Deleted without them, the links indexing writes late would never be swept."""
        written: dict[str, dict] = {}
        service.graph_provider.get_document = AsyncMock(return_value={"_key": "c1", "status": "DELETING"})
        config_svc = AsyncMock()
        config_svc.get_config = AsyncMock(return_value=None)
        config_svc.set_config = AsyncMock(side_effect=lambda key, value: written.__setitem__(key, value) or True)
        bridge_cas(config_svc)
        service.graph_provider.get_nodes_by_filters = AsyncMock(side_effect=RuntimeError("timeout"))
        service.graph_provider.delete_connector_instance = AsyncMock()
        service.app_container.config_service.return_value = config_svc
        with current_coordinator() as mock_stm:
            mock_stm.cancel_sync = AsyncMock()
            assert await service._handle_delete("gmail", {"orgId": "org1", "connectorId": "c1"}) is True  # put back

        assert "/services/lateWriteSweep/pending/org1/c1/r" not in written
        service.graph_provider.delete_connector_instance.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_graph_delete_without_a_recorded_intent(self, service):
        service.graph_provider.get_document = AsyncMock(return_value={"_key": "c1", "status": "DELETING"})
        config_svc = AsyncMock()
        config_svc.set_config = AsyncMock(return_value=False)
        bridge_cas(config_svc)
        service.app_container.config_service.return_value = config_svc
        service.graph_provider.delete_connector_instance = AsyncMock()
        with current_coordinator() as mock_stm:
            mock_stm.cancel_sync = AsyncMock()
            result = await service._handle_delete(
                "gmail", {"orgId": "org1", "connectorId": "c1", "previousIsActive": True},
            )
        assert result is True
        service.graph_provider.delete_connector_instance.assert_not_awaited()
        assert service.graph_provider.batch_upsert_nodes.await_count >= 1  # status reverted


# ===========================================================================
# _config_service_for
# ===========================================================================


class TestConfigServiceFor:
    _APP_DOC = {
        "_key": "c1", "isActive": True, "orgId": "org-doc", "scope": "team", "createdBy": "user-1",
    }

    def test_config_service_for_defaults_to_container_service(self, service):
        assert service._config_service_for("org1") is service.app_container.config_service.return_value

    @pytest.mark.asyncio
    async def test_auto_initialize_uses_config_service_for_doc_org(self, service):
        service.graph_provider.get_document = AsyncMock(return_value=self._APP_DOC)
        org_config = MagicMock(name="org_config")
        with patch.object(service, "_config_service_for", return_value=org_config) as config_for, \
             patch.object(service, "_store_connector"), \
             patch("app.connectors.services.event_service.ConnectorFactory") as mock_factory, \
             patch("app.connectors.services.event_service.GraphDataStore"):
            mock_factory.initialize_connector = AsyncMock(return_value=MagicMock())
            await service._auto_initialize_connector("gmail", "c1")

        config_for.assert_called_once_with("org-doc")
        assert mock_factory.initialize_connector.await_args.kwargs["config_service"] is org_config

    @pytest.mark.asyncio
    async def test_init_event_uses_config_service_for_payload_org(self, service):
        mock_conn = AsyncMock()
        mock_conn.init = AsyncMock(return_value=True)
        service.graph_provider.get_document = AsyncMock(return_value=self._APP_DOC)
        org_config = MagicMock(name="org_config")
        with patch.object(service, "_config_service_for", return_value=org_config) as config_for, \
             patch.object(service, "_store_connector"), \
             patch("app.connectors.services.event_service.ConnectorFactory") as mock_factory, \
             patch("app.connectors.services.event_service.GraphDataStore"):
            mock_factory.create_connector = AsyncMock(return_value=mock_conn)
            result = await service._handle_init("gmail", {"orgId": "org-doc", "connectorId": "c1"})

        assert result is True
        config_for.assert_called_once_with("org-doc")
        assert mock_factory.create_connector.await_args.kwargs["config_service"] is org_config

    @pytest.mark.asyncio
    async def test_delete_event_deletes_config_through_org_service(self, service):
        from app.connectors.services import event_service

        org_config = AsyncMock()
        release = AsyncMock(return_value=True)
        with current_coordinator() as mock_stm, \
             patch.object(service, "_config_service_for", return_value=org_config) as config_for, \
             patch.object(event_service, "release_connector_storage", release):
            mock_stm.cancel_sync = AsyncMock()
            result = await service._handle_delete("gmail", {"orgId": "org1", "connectorId": "c1"})
            while event_service._storage_release_tasks:
                await asyncio.gather(*list(event_service._storage_release_tasks))

        assert result is True
        config_for.assert_called_once_with("org1")
        assert release.await_args.kwargs["org_config_service"] is org_config
        org_config.delete_config.assert_not_awaited()
        dropped = service.app_container.config_service.return_value.delete_config.await_args_list
        assert [c.args[0] for c in dropped] == ["/services/connectors/c1/deleteLease"]  # the delete's lease, not the config
        # Cleanup intents are service-wide: the reconcilers read them back.
        written = [c.args[0] for c in service.app_container.config_service.return_value.set_config.await_args_list]
        assert written[:2] == ["/services/entityCleanup/pending/org1/c1/r", "/services/storageRelease/pending/org1/c1/r"]


class TestConnectorClassComesFromStoredType:
    """The event name can come from a request body; the instance's stored type picks the class."""

    _APP_DOC = {
        "_key": "c1", "isActive": True, "orgId": "org1", "scope": "team",
        "createdBy": "user-1", "type": "Google Drive",
    }

    @pytest.mark.asyncio
    async def test_init_event_with_another_name_builds_the_stored_type(self, service) -> None:
        mock_conn = AsyncMock()
        mock_conn.init = AsyncMock(return_value=True)
        service.graph_provider.get_document = AsyncMock(return_value=self._APP_DOC)
        with patch.object(service, "_store_connector"), \
             patch("app.connectors.services.event_service.ConnectorFactory") as mock_factory, \
             patch("app.connectors.services.event_service.GraphDataStore"):
            mock_factory.create_connector = AsyncMock(return_value=mock_conn)
            await service._handle_init("slack", {"orgId": "org1", "connectorId": "c1"})

        assert mock_factory.create_connector.await_args.kwargs["name"] == "googledrive"
        service.logger.warning.assert_called()

    @pytest.mark.asyncio
    async def test_auto_init_with_another_name_builds_the_stored_type(self, service) -> None:
        service.graph_provider.get_document = AsyncMock(return_value=self._APP_DOC)
        with patch.object(service, "_store_connector"), \
             patch("app.connectors.services.event_service.ConnectorFactory") as mock_factory, \
             patch("app.connectors.services.event_service.GraphDataStore"):
            mock_factory.initialize_connector = AsyncMock(return_value=MagicMock())
            await service._auto_initialize_connector("slack", "c1")

        assert mock_factory.initialize_connector.await_args.kwargs["name"] == "googledrive"

    @pytest.mark.asyncio
    async def test_matching_name_builds_without_a_warning(self, service) -> None:
        service.graph_provider.get_document = AsyncMock(return_value=self._APP_DOC)
        with patch.object(service, "_store_connector"), \
             patch("app.connectors.services.event_service.ConnectorFactory") as mock_factory, \
             patch("app.connectors.services.event_service.GraphDataStore"):
            mock_factory.initialize_connector = AsyncMock(return_value=MagicMock())
            await service._auto_initialize_connector("googledrive", "c1")

        assert mock_factory.initialize_connector.await_args.kwargs["name"] == "googledrive"
        service.logger.warning.assert_not_called()

    @pytest.mark.asyncio
    async def test_instance_without_a_stored_type_keeps_the_event_name(self, service) -> None:
        doc = {k: v for k, v in self._APP_DOC.items() if k != "type"}
        service.graph_provider.get_document = AsyncMock(return_value=doc)
        with patch.object(service, "_store_connector"), \
             patch("app.connectors.services.event_service.ConnectorFactory") as mock_factory, \
             patch("app.connectors.services.event_service.GraphDataStore"):
            mock_factory.initialize_connector = AsyncMock(return_value=MagicMock())
            await service._auto_initialize_connector("gmail", "c1")

        assert mock_factory.initialize_connector.await_args.kwargs["name"] == "gmail"


# ===========================================================================
# Lease acquisition in the start path
# ===========================================================================


class _RecordingLeaseManager:
    """Records admission order. `lease=None` means "someone else holds it"."""

    def __init__(self, calls: list, lease=None, raises: Exception | None = None) -> None:
        from unittest.mock import AsyncMock, MagicMock

        self._calls = calls
        self._lease = lease
        self._raises = raises
        self.released: list = []
        # The real spawn() assigns lease.task, and the finalizer keys the
        # release off that -- not off the return value.
        async def _spawn(lease, coro):
            coro.close()
            lease.task = MagicMock(name="task")
            return lease.task

        self.spawn = AsyncMock(side_effect=_spawn)
        self.is_running_here = MagicMock(return_value=False)
        self.is_running = AsyncMock(return_value=False)
        self.cancel_and_wait = AsyncMock()
        self.reports_liveness = False

    async def try_claim_org(self, org_id) -> bool:
        return True

    async def begin(self, connector_id, *, org_id=None, message_ts_ms=None):
        from app.connectors.core.sync.sync_coordinator import Admission

        self._calls.append("begin")
        if self._raises:
            raise self._raises
        if self._lease is None:
            return Admission.HELD_ELSEWHERE, None
        return Admission.GRANTED, self._lease

    async def end(self, lease) -> bool:
        self._calls.append("end")
        self.released.append(lease)
        return True

    def running_count(self) -> int:
        return 0


class TestStartSyncLease:
    @pytest.mark.asyncio
    async def test_acquire_precedes_connector_init_and_the_destructive_prep(
        self, service
    ) -> None:
        """The ordering regression most likely to be reintroduced.

        _ensure_connector costs seconds of OAuth and HTTP, and the full-sync
        prep *deletes sync points*. Both were previously unguarded, so two
        workers could wipe the same connector's sync points before either
        checked whether the other was running.
        """
        from app.connectors.core.sync.sync_coordinator import SyncLease

        calls: list = []
        manager = _RecordingLeaseManager(calls, lease=SyncLease("c1", "tok", 1))

        async def _ensure(*_a, **_k):
            calls.append("_ensure_connector")
            return AsyncMock()

        async def _delete_points(**_k):
            calls.append("delete_sync_points")
            return (5, True)

        service.graph_provider.delete_sync_points_by_connector_id = _delete_points

        with patch(
            "app.connectors.services.event_service.get_coordinator",
            return_value=manager,
        ), patch.object(service, "_ensure_connector", side_effect=_ensure), \
             patch.object(service, "_update_app_status", new_callable=AsyncMock):
            await service._handle_start_sync(
                "gmail", {"orgId": "o1", "connectorId": "c1", "fullSync": True}
            )

        assert calls.index("begin") < calls.index("_ensure_connector")
        assert calls.index("begin") < calls.index("delete_sync_points")

    @pytest.mark.asyncio
    async def test_declined_lease_acks_without_touching_the_graph(self, service) -> None:
        """Returning False would redeliver the event and stall the partition
        behind a connector that is syncing perfectly well elsewhere."""
        calls: list = []
        manager = _RecordingLeaseManager(calls, lease=None)

        with patch(
            "app.connectors.services.event_service.get_coordinator",
            return_value=manager,
        ), patch.object(service, "_ensure_connector", new_callable=AsyncMock) as ensure:
            result = await service._handle_start_sync(
                "gmail", {"orgId": "o1", "connectorId": "c1"}
            )

        assert result is True
        ensure.assert_not_awaited()
        service.graph_provider.batch_upsert_nodes.assert_not_awaited()
        # The request is remembered even for a plain resync, so the running
        # sync can hand it back rather than it being acked and forgotten.
        service.graph_provider.update_node.assert_awaited_once()
        assert service.graph_provider.update_node.call_args[0][2] == {
            ConnectorStateKeys.PENDING_RESYNC: True
        }

    @pytest.mark.asyncio
    async def test_declined_full_sync_preserves_the_intent(self, service) -> None:
        """Both intents are carried only by this event; losing either loses the
        request. pendingResync is what gets the sync re-issued at all;
        pendingFullSync is what keeps it a *full* sync when it is."""
        manager = _RecordingLeaseManager([], lease=None)
        service.graph_provider.update_node = AsyncMock()

        with patch(
            "app.connectors.services.event_service.get_coordinator",
            return_value=manager,
        ):
            result = await service._handle_start_sync(
                "gmail", {"orgId": "o1", "connectorId": "c1", "fullSync": True}
            )

        assert result is True
        service.graph_provider.update_node.assert_awaited_once()
        assert service.graph_provider.update_node.call_args[0][2] == {
            ConnectorStateKeys.PENDING_RESYNC: True,
            ConnectorStateKeys.PENDING_FULL_SYNC: True,
        }

    @pytest.mark.asyncio
    async def test_redis_failure_fails_closed(self, service) -> None:
        """Today's guard logs a DB error and starts anyway. This must not.

        False redelivers the event, so the sync is retried rather than run
        concurrently with one already in flight elsewhere.
        """
        manager = _RecordingLeaseManager([], raises=RuntimeError("redis down"))

        with patch(
            "app.connectors.services.event_service.get_coordinator",
            return_value=manager,
        ), patch.object(service, "_ensure_connector", new_callable=AsyncMock) as ensure:
            result = await service._handle_start_sync(
                "gmail", {"orgId": "o1", "connectorId": "c1"}
            )

        assert result is False
        ensure.assert_not_awaited()
        service.graph_provider.batch_upsert_nodes.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_manager_refuses_rather_than_running_unguarded(self, service) -> None:
        with patch(
            "app.connectors.services.event_service.get_coordinator",
            return_value=None,
        ), patch.object(service, "_ensure_connector", new_callable=AsyncMock) as ensure:
            result = await service._handle_start_sync(
                "gmail", {"orgId": "o1", "connectorId": "c1"}
            )

        assert result is False
        ensure.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_lease_released_when_no_task_is_spawned(self, service) -> None:
        """Only the spawned task releases; every other exit path must do it here
        or the connector stays un-startable for a full TTL."""
        from app.connectors.core.sync.sync_coordinator import SyncLease

        lease = SyncLease("c1", "tok", 1)
        manager = _RecordingLeaseManager([], lease=lease)

        with patch(
            "app.connectors.services.event_service.get_coordinator",
            return_value=manager,
        ), patch.object(
            service, "_ensure_connector", new_callable=AsyncMock, return_value=None
        ):
            result = await service._handle_start_sync(
                "gmail", {"orgId": "o1", "connectorId": "c1"}
            )

        assert result is False
        assert manager.released == [lease]

    @pytest.mark.asyncio
    async def test_lease_not_released_when_handed_to_a_task(self, service) -> None:
        """run_sync_task's shielded finalizer owns the release from here on."""
        from app.connectors.core.sync.sync_coordinator import SyncLease

        manager = _RecordingLeaseManager([], lease=SyncLease("c1", "tok", 1))

        with patch(
            "app.connectors.services.event_service.get_coordinator",
            return_value=manager,
        ), patch.object(
            service, "_ensure_connector", new_callable=AsyncMock, return_value=AsyncMock()
        ):
            result = await service._handle_start_sync(
                "gmail", {"orgId": "o1", "connectorId": "c1"}
            )

        assert result is True
        assert manager.released == []


# ===========================================================================
# connector cache bound
# ===========================================================================


class TestFullSyncDoesNotDestroyARunningSyncsState:
    """The full-sync prep deletes sync points and sync edges.

    It used to run before admission, so a full sync requested against a
    connector that was already syncing wiped its incremental checkpoints and
    then declined to run anything, leaving nothing to rebuild them.

    `begin()` now runs first and is the whole protection: the prep is
    unreachable without the claim, and holding the claim means nothing else is
    syncing this connector. A second guard here would only ever see *its own*
    claim and decline every full sync -- which is exactly what it did.
    """

    @pytest.mark.asyncio
    async def test_prep_never_runs_without_admission(self, service) -> None:
        """Admission refused -> the destructive prep must not have run."""
        calls: list = []
        # lease=None means someone else holds it: HELD_ELSEWHERE.
        manager = _RecordingLeaseManager(calls, lease=None)

        async def _delete_points(**_k):
            calls.append("delete_sync_points")
            return (5, True)

        async def _delete_edges(**_k):
            calls.append("delete_sync_edges")
            return (5, True)

        service.graph_provider.delete_sync_points_by_connector_id = _delete_points
        service.graph_provider.delete_connector_sync_edges = _delete_edges
        service._persist_pending_resync = AsyncMock()

        with patch(
            "app.connectors.services.event_service.get_coordinator",
            return_value=manager,
        ), patch.object(service, "_ensure_connector", new_callable=AsyncMock), \
                patch.object(service, "_update_app_status", new_callable=AsyncMock):
            ok = await service._handle_start_sync(
                "gmail", {"orgId": "o1", "connectorId": "c1", "fullSync": True}
            )

        assert "delete_sync_points" not in calls
        assert "delete_sync_edges" not in calls
        # Acked so the event is not redelivered, and recorded so it is re-issued.
        assert ok is True
        service._persist_pending_resync.assert_awaited()

    @pytest.mark.asyncio
    async def test_prep_runs_once_admitted(self, service) -> None:
        """Granted -> nothing else holds it, so the prep is safe to run."""
        from app.connectors.core.sync.sync_coordinator import SyncLease

        calls: list = []
        manager = _RecordingLeaseManager(calls, lease=SyncLease("c1", "tok", 1))

        async def _delete_points(**_k):
            calls.append("delete_sync_points")
            return (5, True)

        async def _delete_edges(**_k):
            calls.append("delete_sync_edges")
            return (5, True)

        service.graph_provider.delete_sync_points_by_connector_id = _delete_points
        service.graph_provider.delete_connector_sync_edges = _delete_edges

        with patch(
            "app.connectors.services.event_service.get_coordinator",
            return_value=manager,
        ), patch.object(service, "_ensure_connector", new_callable=AsyncMock), \
                patch.object(service, "_update_app_status", new_callable=AsyncMock):
            ok = await service._handle_start_sync(
                "gmail", {"orgId": "o1", "connectorId": "c1", "fullSync": True}
            )

        assert ok is True
        assert "delete_sync_points" in calls



class TestConnectorCacheIsBounded:
    """An unbounded cache OOM-killed three of four workers at 120 connectors.

    Each entry is an initialised connector — client sessions, credentials,
    config — and nothing evicted them, so a worker grew to 3.2 GB RSS and
    throughput fell from 55 rec/s to 9.
    """

    class _Container:
        """A plain object, not a MagicMock.

        MagicMock answers hasattr() for anything, so `<id>_connector` always
        looks present and the store takes the DI-override branch instead of the
        cache it is meant to exercise.
        """

    def _connector(self) -> MagicMock:
        c = MagicMock()
        c.cleanup = AsyncMock()
        return c

    def _with_cache(self, service):
        container = self._Container()
        container.connectors_map = {}
        service.app_container = container
        return container

    @pytest.mark.asyncio
    async def test_cache_stays_within_the_limit(self, service, mock_container, monkeypatch) -> None:
        monkeypatch.setenv("CONNECTOR_CACHE_MAX", "3")
        mock_container = self._with_cache(service)

        with current_coordinator() as stm:
            stm.is_running_here.return_value = False
            for i in range(10):
                await service._store_connector(f"c{i}", self._connector())

        assert len(mock_container.connectors_map) == 3

    @pytest.mark.asyncio
    async def test_evicts_least_recently_used_first(self, service, mock_container, monkeypatch) -> None:
        monkeypatch.setenv("CONNECTOR_CACHE_MAX", "2")
        mock_container = self._with_cache(service)

        with current_coordinator() as stm:
            stm.is_running_here.return_value = False
            await service._store_connector("a", self._connector())
            await service._store_connector("b", self._connector())
            service._get_connector("a")          # touch: a is now newest
            await service._store_connector("c", self._connector())

        assert "b" not in mock_container.connectors_map
        assert set(mock_container.connectors_map) == {"a", "c"}

    @pytest.mark.asyncio
    async def test_a_connector_mid_sync_is_never_evicted(self, service, mock_container, monkeypatch) -> None:
        """Evicting it would pull the client out from under a running sync."""
        monkeypatch.setenv("CONNECTOR_CACHE_MAX", "1")
        mock_container = self._with_cache(service)

        with current_coordinator() as stm:
            stm.is_running_here.side_effect = lambda cid: cid == "busy"
            await service._store_connector("busy", self._connector())
            await service._store_connector("idle", self._connector())

        assert "busy" in mock_container.connectors_map

    @pytest.mark.asyncio
    async def test_a_connector_linking_a_new_user_is_not_evicted(
        self, service, mock_container, monkeypatch
    ) -> None:
        """Linking a new user holds the connector's sync lock without being a sync."""
        monkeypatch.setenv("CONNECTOR_CACHE_MAX", "1")
        mock_container = self._with_cache(service)
        linking = self._connector()

        with current_coordinator() as stm:
            stm.is_running_here.return_value = False
            await service._store_connector("linking", linking)
            async with connector_sync_lock("linking"):
                await service._store_connector("other", self._connector())

        await asyncio.sleep(0)
        assert "linking" in mock_container.connectors_map
        linking.cleanup.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_the_connector_just_stored_is_not_the_one_evicted(
        self, service, mock_container, monkeypatch
    ) -> None:
        """With every other entry busy, the new one was evicted -- and closed --
        before the caller that stored it (a reindex, say) could use it."""
        monkeypatch.setenv("CONNECTOR_CACHE_MAX", "1")
        mock_container = self._with_cache(service)
        fresh = self._connector()

        with current_coordinator() as stm:
            stm.is_running_here.side_effect = lambda cid: cid == "busy"
            await service._store_connector("busy", self._connector())
            await service._store_connector("fresh", fresh)

        await asyncio.sleep(0)
        assert mock_container.connectors_map.get("fresh") is fresh
        fresh.cleanup.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_connector_being_reindexed_is_not_evicted(
        self, service, mock_container, monkeypatch
    ) -> None:
        monkeypatch.setenv("CONNECTOR_CACHE_MAX", "1")
        mock_container = self._with_cache(service)
        reindexing = self._connector()

        with current_coordinator() as stm, patch.object(
            reindex_task_manager, "active_keys", return_value=["reindex:r1:all"]
        ):
            stm.is_running_here.return_value = False
            await service._store_connector("r1", reindexing)
            await service._store_connector("other", self._connector())

        await asyncio.sleep(0)
        assert "r1" in mock_container.connectors_map
        reindexing.cleanup.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_eviction_closes_the_connector(self, service, mock_container, monkeypatch) -> None:
        """Dropping the reference alone would leak sockets instead of memory."""
        monkeypatch.setenv("CONNECTOR_CACHE_MAX", "1")
        self._with_cache(service)
        doomed = self._connector()

        with current_coordinator() as stm:
            stm.is_running_here.return_value = False
            await service._store_connector("old", doomed)
            await service._store_connector("new", self._connector())

        await asyncio.sleep(0)  # let the detached cleanup task run
        doomed.cleanup.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_zero_disables_the_bound(self, service, mock_container, monkeypatch) -> None:
        monkeypatch.setenv("CONNECTOR_CACHE_MAX", "0")
        mock_container = self._with_cache(service)

        with current_coordinator() as stm:
            stm.is_running_here.return_value = False
            for i in range(20):
                await service._store_connector(f"c{i}", self._connector())

        assert len(mock_container.connectors_map) == 20


class TestSyncConcurrencyLimit:
    """Requests past the limit are queued, not dropped and not silently idle."""

    @pytest.mark.asyncio
    async def test_at_capacity_queues_without_taking_a_lease(
        self, service, stub_lease_manager
    ) -> None:
        from app.config.constants.arangodb import AppStatus

        service.graph_provider.get_document = AsyncMock(return_value={"id": "c1", "orgId": "o1", "status": "IDLE", "isActive": True})
        service.graph_provider.update_node_fields_if_match = AsyncMock(return_value=True)

        with at_capacity(), patch.object(
            current(), "spawn", new_callable=AsyncMock
        ) as spawn, patch.object(
            service, "_ensure_connector", new_callable=AsyncMock
        ) as ensure:
            ok = await service._handle_start_sync(
                "gmail", {"orgId": "o1", "connectorId": "c1"}
            )

        assert ok is True
        spawn.assert_not_awaited()
        # The queue decision must come before the expensive connector build.
        ensure.assert_not_awaited()
        args = service.graph_provider.update_node_fields_if_match.await_args
        assert args.args[2]["status"] == AppStatus.QUEUED.value
        assert args.args[2][ConnectorStateKeys.PENDING_RESYNC] is True
        service.graph_provider.update_node.assert_not_awaited()  # a compare-and-set on the row as read, never a blind write

    @pytest.mark.asyncio
    async def test_no_lease_is_taken_when_there_is_no_room(
        self, service, stub_lease_manager
    ) -> None:
        """Capacity is part of admission, so being full means never holding one.

        This used to acquire, discover the limit, then release — and that gap is
        what let a peer acquire in between and have its SYNCING overwritten by
        our late QUEUED. There is no gap to get wrong now, so the ordering hazard
        is unrepresentable rather than merely guarded against.
        """
        service.graph_provider.update_node = AsyncMock()

        with at_capacity(), patch.object(
            current(), "spawn", new_callable=AsyncMock
        ), patch.object(service, "_ensure_connector", new_callable=AsyncMock):
            await service._handle_start_sync(
                "gmail", {"orgId": "o1", "connectorId": "c1"}
            )

        assert stub_lease_manager.acquired == []
        assert stub_lease_manager.released == []

    @pytest.mark.asyncio
    async def test_a_connector_running_elsewhere_is_declined_not_queued(
        self, service
    ) -> None:
        """HELD_ELSEWHERE and AT_CAPACITY are different answers.

        A connector another worker is syncing must record intent for that worker
        to hand back, not be marked QUEUED — QUEUED would overwrite the SYNCING
        it is actually in, and the reaper only scans SYNCING/FULL_SYNCING so
        nothing would ever correct it. Collapsing the two into one boolean is
        exactly what made that possible.
        """
        from app.connectors.core.sync.sync_coordinator import Admission

        service.graph_provider.update_node = AsyncMock()

        held_elsewhere = MagicMock()
        held_elsewhere.try_claim_org = AsyncMock(return_value=True)
        held_elsewhere.begin = AsyncMock(
            return_value=(Admission.HELD_ELSEWHERE, None)
        )

        with patch(
            "app.connectors.services.event_service.get_coordinator",
            return_value=held_elsewhere,
        ):
            ok = await service._handle_start_sync(
                "gmail", {"orgId": "o1", "connectorId": "c1"}
            )

        assert ok is True
        wrote_queued = [
            c for c in service.graph_provider.update_node.await_args_list
            if len(c.args) > 2 and c.args[2].get("status") == "QUEUED"
        ]
        assert wrote_queued == [], "a connector syncing on another worker was queued"

    @pytest.mark.asyncio
    async def test_queue_entry_is_stamped_so_the_drain_can_recover_it(
        self, service
    ) -> None:
        """The drain treats an unflagged QUEUED connector past a grace window as
        owed again. Without this stamp there is nothing to measure that against."""
        service.graph_provider.get_document = AsyncMock(return_value={"id": "c1", "orgId": "o1", "status": "IDLE", "isActive": True})
        service.graph_provider.update_node_fields_if_match = AsyncMock(return_value=True)

        with at_capacity(), patch.object(current(), "spawn", new_callable=AsyncMock), \
             patch.object(service, "_ensure_connector", new_callable=AsyncMock):
            await service._handle_start_sync(
                "gmail", {"orgId": "o1", "connectorId": "c1"}
            )

        written = service.graph_provider.update_node_fields_if_match.await_args.args[2]
        assert isinstance(written.get("updatedAtTimestamp"), int)
        assert written["updatedAtTimestamp"] > 0

    @pytest.mark.asyncio
    async def test_a_queued_full_sync_stays_a_full_sync(self, service) -> None:
        service.graph_provider.get_document = AsyncMock(return_value={"id": "c1", "orgId": "o1", "status": "IDLE", "isActive": True})
        service.graph_provider.update_node_fields_if_match = AsyncMock(return_value=True)

        with at_capacity(), patch.object(current(), "spawn", new_callable=AsyncMock), \
             patch.object(service, "_ensure_connector", new_callable=AsyncMock):
            await service._handle_start_sync(
                "gmail", {"orgId": "o1", "connectorId": "c1", "fullSync": True}
            )

        written = service.graph_provider.update_node_fields_if_match.await_args.args[2]
        assert written[ConnectorStateKeys.PENDING_FULL_SYNC] is True
