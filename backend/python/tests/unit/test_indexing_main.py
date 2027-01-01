"""Comprehensive unit tests for app.indexing_main module."""

import asyncio
import contextlib
import os
import threading
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import (
    CollectionNames,
    EventTypes,
    OriginTypes,
    ProgressStatus,
)
from app.services.graph_db.common.record_visibility import RecordVisibility
from app.services.messaging.config import MessageBrokerType
from app.services.messaging.worker_loop import WorkerLoop
from app.utils.error_class import error_text
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.support.settle import settle

if TYPE_CHECKING:
    from collections.abc import Iterator

    from app.services.messaging.retry_manager import RetryManager


# What start_kafka_consumers reads from the record consumer config besides passing it to the factory.
RECORD_CONFIG = SimpleNamespace(group_id="records_consumer_group", topics=["record-events"])


@pytest.fixture(autouse=True)
def _no_precision_check_task():  # noqa: ANN202
    """The weight-precision check polls the embedding server in the background; these tests have none."""
    with patch("app.indexing_main.start_precision_check", new=AsyncMock(return_value=(None, MagicMock()))):
        yield


@pytest.fixture(autouse=True)
def _no_inherited_worker_healthcheck_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("UVICORN_WORKER_HEALTHCHECK_TIMEOUT_SECONDS", raising=False)


@pytest.fixture(autouse=True)
def _no_fleet_redis(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests stand in for the services' collaborators; the fleet Redis binding is exercised, unpatched, in
    tests/unit/services/messaging/test_fleet_state_startup.py and the spend integration tests."""
    from unittest.mock import AsyncMock, MagicMock

    monkeypatch.setattr("app.indexing_main._bind_fleet_state", AsyncMock(return_value=MagicMock()))
    # With no fleet bound, the hold leader that start_kafka_consumers spawns would fail on FleetBreaker(None). That
    # task is detached, so its error was logged by whichever later test the garbage collector ran in.
    monkeypatch.setattr("app.indexing_main._run_provider_hold_leader", AsyncMock())



@pytest.fixture(autouse=True)
def _no_heap_freeze() -> "Iterator[MagicMock]":
    """The lifespan freezes the process's heap for good; a test worker's heap stays collectable."""
    with patch("app.indexing_main.freeze_startup_heap") as freeze:
        yield freeze


@pytest.fixture(autouse=True)
def disable_distributed_concurrency_by_default(monkeypatch):
    monkeypatch.setenv("DISTRIBUTED_INDEXING_CONCURRENCY", "false")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_container():  # noqa: ANN202
    """Build a mock IndexingAppContainer with common providers.

    Includes a default kafka_consumers entry with a mock retry producer so
    recover_in_progress_records() tests have something to publish to
    without each test having to wire it up individually. Tests that need to
    assert against send_event should read it back via
    ``mock_container.kafka_consumers[0][2]``.
    """
    container = MagicMock()
    container.logger.return_value = MagicMock()
    mock_config_service = MagicMock()
    mock_config_service.get_config = AsyncMock(return_value={})
    mock_config_service.close = AsyncMock()
    container.config_service.return_value = mock_config_service
    container.graph_provider = AsyncMock()
    container.connector_off_filter = AsyncMock(return_value=None)
    mock_producer = AsyncMock()
    mock_producer.send_event = AsyncMock(return_value=True)
    mock_consumer = MagicMock()
    mock_consumer.concurrency_manager = None
    mock_consumer.retry_manager = None
    mock_consumer.disposition_sink = None
    mock_consumer._run_on_main_loop = None
    container.kafka_consumers = [("record", mock_consumer, mock_producer)]
    container.pipeline_runtime.return_value = _stage_runtime()
    return container


def _stage_runtime() -> MagicMock:
    """A pipeline runtime with one stage, as the container provides it."""
    runtime = MagicMock()
    runtime.registry.names.return_value = ("classify",)
    runtime.registry.topic_for.side_effect = lambda name: f"pipeline.{name}"
    runtime.stage_limits = {"classify": 2}
    return runtime


def _lookup_record_by_key(gp, doc_id):
    """Echo back whatever get_nodes_by_filters was configured to return for
    this _key (forcing indexingStatus to IN_PROGRESS), so the recovery
    status recheck (see fix-recovery-staleness) sees the same fields
    (version, virtualRecordId, connectorId, origin, ...) the initial scan
    did, instead of a bare stub that would silently drop them."""
    records = gp.get_nodes_by_filters.return_value
    if isinstance(records, list):
        for candidate in records:
            if candidate.get("_key") == doc_id:
                return {**candidate, "indexingStatus": ProgressStatus.IN_PROGRESS.value}
    return {"_key": doc_id, "indexingStatus": ProgressStatus.IN_PROGRESS.value}


def _document_lookup(gp, connector=None):
    """Build a get_document side_effect that answers the RECORDS status
    recheck the same way the default does, but overrides the APPS
    (connector-active check) lookup — for tests exercising the connector
    path without having to duplicate the record echo logic."""
    async def _lookup(doc_id, collection, **_kwargs):
        if collection == CollectionNames.RECORDS.value:
            return _lookup_record_by_key(gp, doc_id)
        return connector
    return _lookup


def _make_graph_provider():
    """Build a mock graph_provider.

    get_document defaults to answering the RECORDS status recheck by
    echoing back the matching get_nodes_by_filters record (recovery always
    re-fetches before resetting a record — see fix-recovery-staleness), and
    the connector (APPS) lookup with None. Tests exercising the
    connector-check path override get_document via _document_lookup().
    """
    gp = MagicMock()
    gp.ensure_pipeline_schema = AsyncMock()
    gp.get_nodes_by_filters = AsyncMock(return_value=[])
    gp.batch_update_nodes = AsyncMock(return_value=True)

    async def default_get_document(doc_id, collection, **_kwargs):
        if collection == CollectionNames.RECORDS.value:
            return _lookup_record_by_key(gp, doc_id)
        return None

    gp.get_document = AsyncMock(side_effect=default_get_document)
    gp.update_node = AsyncMock(return_value=True)

    async def get_documents_paginated(*_args, **_kwargs):
        records = await gp.get_nodes_by_filters()
        filters = _kwargs.get("filters") or {}
        if "parsingStatus" in filters:
            return [
                record
                for record in records
                if record.get("parsingStatus") == filters["parsingStatus"]
            ]
        if "indexingStatus" in filters:
            # Rows configured for the IN_PROGRESS scan carry no status of their own.
            return [
                record
                for record in records
                if record.get("indexingStatus", ProgressStatus.IN_PROGRESS.value)
                == filters["indexingStatus"]
            ]
        return records

    gp.get_documents_paginated = AsyncMock(side_effect=get_documents_paginated)
    gp.get_all_orgs = AsyncMock(return_value=[{"_key": "org-1"}])
    return gp


class _FakeConcurrencyManager:
    def __init__(self, owners=None):
        self.owners = dict(owners or {})

    async def try_acquire(self, pool, owner, _limit, _lease_seconds):
        if pool in self.owners and self.owners[pool] != owner:
            return False
        self.owners[pool] = owner
        return True

    async def renew(self, pool, owner, _lease_seconds):
        return self.owners.get(pool) == owner

    async def release(self, pool, owner):
        if self.owners.get(pool) == owner:
            self.owners.pop(pool)


# ---------------------------------------------------------------------------
# get_initialized_container
# ---------------------------------------------------------------------------
class TestGetInitializedContainer:
    """Tests for get_initialized_container()."""

    async def test_first_call_initializes(self):
        """First call runs initialize_container and wires."""
        mock_container = _make_container()

        with (
            patch("app.indexing_main.container", mock_container),
            patch("app.indexing_main.initialize_container", new_callable=AsyncMock) as mock_init,
            patch("app.indexing_main.container_lock", asyncio.Lock()),
        ):
            func = self._get_fresh_function()
            if hasattr(func, "initialized"):
                delattr(func, "initialized")

            result = await func()
            mock_init.assert_awaited_once_with(mock_container)
            mock_container.wire.assert_called_once()
            assert result is mock_container

    async def test_subsequent_calls_skip_initialization(self):
        """Second call does not re-initialize."""
        mock_container = _make_container()

        with (
            patch("app.indexing_main.container", mock_container),
            patch("app.indexing_main.initialize_container", new_callable=AsyncMock) as mock_init,
            patch("app.indexing_main.container_lock", asyncio.Lock()),
        ):
            func = self._get_fresh_function()
            if hasattr(func, "initialized"):
                delattr(func, "initialized")

            await func()
            await func()
            mock_init.assert_awaited_once()

    async def test_double_check_inside_lock_skips_if_already_initialized(self):
        """When 'initialized' is set between outer and inner hasattr check, inner check skips init."""
        mock_container = _make_container()

        func = self._get_fresh_function()

        # Create a custom lock that sets 'initialized' before releasing to the inner check.
        # This simulates: outer hasattr returns False, we acquire lock, but another coroutine
        # already finished init (set the flag) before we do the inner check.
        class RiggedLock:
            """A lock that sets func.initialized=True during __aenter__,
            simulating that another coroutine finished init while we waited."""
            async def __aenter__(self):
                func.initialized = True
                return self
            async def __aexit__(self, *args):
                pass

        with (
            patch("app.indexing_main.container", mock_container),
            patch("app.indexing_main.initialize_container", new_callable=AsyncMock) as mock_init,
            patch("app.indexing_main.container_lock", RiggedLock()),
        ):
            # Clear the flag INSIDE the patch context, right before calling
            if hasattr(func, "initialized"):
                delattr(func, "initialized")

            # The outer check sees no 'initialized', enters lock context.
            # RiggedLock sets 'initialized' in __aenter__.
            # Inner hasattr check sees 'initialized' => skips init.
            result = await func()
            mock_init.assert_not_awaited()
            assert result is mock_container

    def _get_fresh_function(self):
        """Import the function fresh."""
        from app.indexing_main import get_initialized_container
        return get_initialized_container


# ---------------------------------------------------------------------------
# recover_in_progress_records
# ---------------------------------------------------------------------------
class TestRecoverInProgressRecords:
    """Tests for recover_in_progress_records().

    Recovery is lightweight: it resets a stuck record to QUEUED and
    republishes an event to Kafka via the retry producer, rather than
    running the indexing pipeline inline. These tests assert against
    graph_provider.update_node (the reset) and the mock producer's
    send_event (the republish), not against a pipeline handler.
    """

    async def test_no_records_to_recover(self):
        """No records returns immediately."""
        from app.indexing_main import recover_in_progress_records

        mock_container = _make_container()
        gp = _make_graph_provider()
        gp.get_nodes_by_filters = AsyncMock(return_value=[])

        await recover_in_progress_records(mock_container, gp)

        producer = mock_container.kafka_consumers[0][2]
        producer.send_event.assert_not_awaited()

    async def test_fresh_in_progress_record_is_not_recovered(self):
        from app.indexing_main import recover_in_progress_records

        mock_container = _make_container()
        gp = _make_graph_provider()
        gp.get_nodes_by_filters = AsyncMock(
            return_value=[
                {
                    "_key": "r1",
                    "indexingStatus": ProgressStatus.IN_PROGRESS.value,
                    "processingStartedAt": int(time.time() * 1000),
                }
            ]
        )

        await recover_in_progress_records(mock_container, gp)

        gp.update_node.assert_not_awaited()
        mock_container.kafka_consumers[0][2].send_event.assert_not_awaited()

    async def test_active_record_lease_is_not_recovered(self):
        from app.indexing_main import recover_in_progress_records

        mock_container = _make_container()
        mock_container.kafka_consumers[0][1].concurrency_manager = (
            _FakeConcurrencyManager({"record:r1": "active-worker"})
        )
        gp = _make_graph_provider()
        gp.get_nodes_by_filters = AsyncMock(
            return_value=[
                {
                    "_key": "r1",
                    "indexingStatus": ProgressStatus.IN_PROGRESS.value,
                    "processingStartedAt": 0,
                }
            ]
        )

        await recover_in_progress_records(mock_container, gp)

        gp.update_node.assert_not_awaited()
        mock_container.kafka_consumers[0][2].send_event.assert_not_awaited()

    async def test_unowned_fresh_record_is_not_recovered_within_lease_window(self):
        """A Redis flush can wipe every lease while a worker is still
        genuinely mid-processing — an unowned lease alone must not be enough
        to recover a record whose processingStartedAt is still within one
        lease interval (see fix-recovery-staleness)."""
        from app.indexing_main import recover_in_progress_records

        mock_container = _make_container()
        mock_container.kafka_consumers[0][1].concurrency_manager = (
            _FakeConcurrencyManager()
        )
        gp = _make_graph_provider()
        gp.get_nodes_by_filters = AsyncMock(
            return_value=[
                {
                    "_key": "r1",
                    "recordName": "active.pdf",
                    "indexingStatus": ProgressStatus.IN_PROGRESS.value,
                    "processingStartedAt": int(time.time() * 1000),
                }
            ]
        )

        await recover_in_progress_records(mock_container, gp)

        gp.update_node.assert_not_awaited()
        mock_container.kafka_consumers[0][2].send_event.assert_not_awaited()

    async def test_recovery_skips_record_that_completed_mid_scan(self):
        """The status recheck before reset is unconditional (not just in
        distributed mode) — a record that finishes between the initial
        stale scan and the recheck a few records later must not be reset
        back to QUEUED and reindexed (see fix-recovery-staleness)."""
        from app.indexing_main import recover_in_progress_records

        mock_container = _make_container()
        gp = _make_graph_provider()
        old_started_at = int((time.time() - 200) * 1000)
        gp.get_nodes_by_filters = AsyncMock(
            return_value=[
                {
                    "_key": "r1",
                    "recordName": "finished.pdf",
                    "indexingStatus": ProgressStatus.IN_PROGRESS.value,
                    "processingStartedAt": old_started_at,
                }
            ]
        )

        async def get_document_race(doc_id, collection, **_kwargs):
            if collection == CollectionNames.RECORDS.value:
                # By the time recovery re-fetches it, the record has already
                # completed on its own — the stale scan above is now stale.
                return {
                    "_key": doc_id,
                    "recordName": "finished.pdf",
                    "indexingStatus": ProgressStatus.COMPLETED.value,
                }
            return None

        gp.get_document = AsyncMock(side_effect=get_document_race)

        await recover_in_progress_records(mock_container, gp)

        gp.update_node.assert_not_awaited()
        mock_container.kafka_consumers[0][2].send_event.assert_not_awaited()

    async def test_unowned_old_record_is_recovered_with_distributed_lock(self):
        """Once processingStartedAt is older than one lease interval, an
        unowned record is recovered even in distributed mode."""
        from app.indexing_main import recover_in_progress_records

        mock_container = _make_container()
        mock_container.kafka_consumers[0][1].concurrency_manager = (
            _FakeConcurrencyManager()
        )
        gp = _make_graph_provider()
        old_started_at = int((time.time() - 200) * 1000)
        gp.get_nodes_by_filters = AsyncMock(
            return_value=[
                {
                    "_key": "r1",
                    "recordName": "orphaned.pdf",
                    "indexingStatus": ProgressStatus.IN_PROGRESS.value,
                    "processingStartedAt": old_started_at,
                }
            ]
        )
        # get_document defaults to echoing back the matching
        # get_nodes_by_filters record (see _lookup_record_by_key).

        await recover_in_progress_records(mock_container, gp)

        gp.update_node.assert_awaited_once()
        mock_container.kafka_consumers[0][2].send_event.assert_awaited_once()

    async def test_large_stale_backlog_leaves_only_active_leases_in_progress(self):
        from app.indexing_main import recover_in_progress_records

        mock_container = _make_container()
        records = {
            f"r{index:03d}": {
                "_key": f"r{index:03d}",
                "recordName": f"record-{index}.pdf",
                "origin": "UPLOAD",
                "indexingStatus": ProgressStatus.IN_PROGRESS.value,
            }
            for index in range(170)
        }
        active_ids = set(list(records)[:10])
        manager = _FakeConcurrencyManager(
            {f"record:{record_id}": "active-worker" for record_id in active_ids}
        )
        mock_container.kafka_consumers[0][1].concurrency_manager = manager

        gp = _make_graph_provider()

        async def get_page(
            _collection,
            *,
            skip,
            limit,
            filters,
            **_kwargs,
        ):
            field, value = next(iter(filters.items()))
            matching = sorted(
                (
                    record
                    for record in records.values()
                    if record.get(field) == value
                ),
                key=lambda record: record["_key"],
            )
            return matching[skip : skip + limit]

        async def update_record(record_id, _collection, fields):
            records[record_id].update(fields)
            return True

        gp.get_documents_paginated = AsyncMock(side_effect=get_page)
        gp.get_document = AsyncMock(
            side_effect=lambda record_id, _collection: records.get(record_id)
        )
        gp.update_node = AsyncMock(side_effect=update_record)

        await recover_in_progress_records(mock_container, gp)

        remaining = {
            record_id
            for record_id, record in records.items()
            if record["indexingStatus"] == ProgressStatus.IN_PROGRESS.value
        }
        assert remaining == active_ids
        assert mock_container.kafka_consumers[0][2].send_event.await_count == 160

    async def test_expired_processing_lease_is_recovered(self, monkeypatch):
        from app.indexing_main import recover_in_progress_records

        monkeypatch.setenv("STALE_INDEXING_RECOVERY_AFTER_SECONDS", "10")
        mock_container = _make_container()
        gp = _make_graph_provider()
        gp.get_nodes_by_filters = AsyncMock(
            return_value=[
                {
                    "_key": "r1",
                    "recordName": "expired.pdf",
                    "indexingStatus": ProgressStatus.IN_PROGRESS.value,
                    "processingStartedAt": int((time.time() - 11) * 1000),
                }
            ]
        )

        await recover_in_progress_records(mock_container, gp)

        gp.update_node.assert_awaited_once()
        mock_container.kafka_consumers[0][2].send_event.assert_awaited_once()

    async def test_no_producer_available_leaves_records_in_progress(self):
        """Without a retry producer, recovery skips re-queueing entirely."""
        from app.indexing_main import recover_in_progress_records

        mock_container = _make_container()
        mock_container.kafka_consumers = []
        gp = _make_graph_provider()

        in_progress = [{"_key": "r1", "recordName": "test.pdf", "version": 0, "orgId": "org1"}]
        gp.get_nodes_by_filters = AsyncMock(return_value=in_progress)

        await recover_in_progress_records(mock_container, gp)

        gp.update_node.assert_not_awaited()

    async def test_in_progress_record_requeued_successfully(self):
        """A stuck record is reset to QUEUED and republished."""
        from app.indexing_main import recover_in_progress_records

        mock_container = _make_container()
        gp = _make_graph_provider()

        in_progress = [{"_key": "r1", "recordName": "test.pdf", "version": 0, "orgId": "org1"}]
        gp.get_nodes_by_filters = AsyncMock(return_value=in_progress)

        await recover_in_progress_records(mock_container, gp)

        gp.update_node.assert_awaited_once()
        reset_args = gp.update_node.await_args
        assert reset_args.args[0] == "r1"
        assert reset_args.args[2]["indexingStatus"] == ProgressStatus.QUEUED.value
        assert reset_args.args[2]["extractionStatus"] == ProgressStatus.NOT_STARTED.value

        producer = mock_container.kafka_consumers[0][2]
        producer.send_event.assert_awaited_once()
        send_kwargs = producer.send_event.await_args.kwargs
        assert send_kwargs["topic"] == "record-events"
        assert send_kwargs["payload"]["recordId"] == "r1"
        assert send_kwargs["key"] == "r1"

    async def test_recoveries_of_one_version_share_a_retry_budget(self) -> None:
        """A fresh tracking id per recovery gave a record that always hung a new budget each time."""
        from app.indexing_main import recover_in_progress_records

        mock_container = _make_container()
        gp = _make_graph_provider()
        gp.get_nodes_by_filters = AsyncMock(
            return_value=[{"_key": "r1", "recordName": "big.pdf", "version": 4, "orgId": "org1"}]
        )

        await recover_in_progress_records(mock_container, gp)
        await recover_in_progress_records(mock_container, gp)

        producer = mock_container.kafka_consumers[0][2]
        tracking_ids = {
            call.kwargs["payload"]["_retry_tracking_id"] for call in producer.send_event.await_args_list
        }
        assert tracking_ids == {"stale-recovery:r1:4"}

    async def test_recovered_event_names_its_connector_so_it_goes_to_that_connectors_lane(
        self,
    ) -> None:
        """Without it every recovered record shared the default lane, where one
        connector's recovered backlog sat in front of everyone else's."""
        from app.indexing_main import recover_in_progress_records

        mock_container = _make_container()
        gp = _make_graph_provider()
        gp.get_document = AsyncMock(
            side_effect=_document_lookup(gp, connector={"_key": "gitlab-1", "isActive": True})
        )
        in_progress = [
            {
                "_key": "r1",
                "recordName": "README.md",
                "version": 0,
                "orgId": "org1",
                "connectorId": "gitlab-1",
                "origin": "CONNECTOR",
            }
        ]
        gp.get_nodes_by_filters = AsyncMock(return_value=in_progress)

        await recover_in_progress_records(mock_container, gp)

        producer = mock_container.kafka_consumers[0][2]
        producer.send_event.assert_awaited_once()
        assert producer.send_event.await_args.kwargs["payload"]["connectorId"] == "gitlab-1"

    async def test_in_progress_record_reindex_when_version_gt_zero_and_virtual_record_id(self):
        """Record with version > 0 and virtualRecordId is treated as REINDEX_RECORD."""
        from app.indexing_main import recover_in_progress_records

        mock_container = _make_container()
        gp = _make_graph_provider()

        in_progress = [{
            "_key": "r1",
            "recordName": "test.pdf",
            "version": 2,
            "orgId": "org1",
            "virtualRecordId": "vr1",
        }]
        gp.get_nodes_by_filters = AsyncMock(return_value=in_progress)

        await recover_in_progress_records(mock_container, gp)

        producer = mock_container.kafka_consumers[0][2]
        assert producer.send_event.await_args.kwargs["event_type"] == "reindexRecord"

    async def test_in_progress_record_new_record_when_version_zero(self):
        """Record with version 0 is treated as NEW_RECORD."""
        from app.indexing_main import recover_in_progress_records

        mock_container = _make_container()
        gp = _make_graph_provider()

        in_progress = [{
            "_key": "r1",
            "recordName": "test.pdf",
            "version": 0,
            "orgId": "org1",
            "virtualRecordId": "vr1",
        }]
        gp.get_nodes_by_filters = AsyncMock(return_value=in_progress)

        await recover_in_progress_records(mock_container, gp)

        producer = mock_container.kafka_consumers[0][2]
        assert producer.send_event.await_args.kwargs["event_type"] == "newRecord"

    async def test_in_progress_record_new_record_when_no_virtual_record_id(self):
        """Record with version > 0 but no virtualRecordId is treated as NEW_RECORD."""
        from app.indexing_main import recover_in_progress_records

        mock_container = _make_container()
        gp = _make_graph_provider()

        in_progress = [{
            "_key": "r1",
            "recordName": "test.pdf",
            "version": 3,
            "orgId": "org1",
        }]
        gp.get_nodes_by_filters = AsyncMock(return_value=in_progress)

        await recover_in_progress_records(mock_container, gp)

        producer = mock_container.kafka_consumers[0][2]
        assert producer.send_event.await_args.kwargs["event_type"] == "newRecord"

    async def test_connector_not_found_skips_record(self):
        """A deleted connector leaves no stale IN_PROGRESS marker."""
        from app.indexing_main import recover_in_progress_records

        mock_container = _make_container()
        gp = _make_graph_provider()

        in_progress = [{
            "_key": "r1",
            "recordName": "test.pdf",
            "connectorId": "c1",
            "origin": "CONNECTOR",
        }]
        gp.get_nodes_by_filters = AsyncMock(return_value=in_progress)
        # RECORDS lookup (status recheck) still finds it IN_PROGRESS by
        # default; only the APPS (connector) lookup returns None here.
        gp.get_document = AsyncMock(side_effect=_document_lookup(gp, connector=None))

        await recover_in_progress_records(mock_container, gp)

        # The stranded-record sweep runs in the same pass and re-sees this row,
        # because the stub returns a static page rather than reflecting the
        # update. Assert the recovery write itself rather than a call count.
        updates = gp.update_node.await_args_list[0].args[2]
        assert updates["parsingStatus"] == ProgressStatus.AUTO_INDEX_OFF.value
        assert updates["indexingStatus"] == ProgressStatus.AUTO_INDEX_OFF.value
        assert updates["extractionStatus"] == ProgressStatus.AUTO_INDEX_OFF.value
        producer = mock_container.kafka_consumers[0][2]
        producer.send_event.assert_not_awaited()

    async def test_inactive_connector_skips_and_updates_record(self):
        """Record with inactive connector is skipped and status set to AUTO_INDEX_OFF."""
        from app.indexing_main import recover_in_progress_records

        mock_container = _make_container()
        gp = _make_graph_provider()

        in_progress = [{
            "_key": "r1",
            "recordName": "test.pdf",
            "connectorId": "c1",
            "origin": "CONNECTOR",
        }]
        gp.get_nodes_by_filters = AsyncMock(return_value=in_progress)
        gp.get_document = AsyncMock(
            side_effect=_document_lookup(gp, connector={"isActive": False})
        )

        await recover_in_progress_records(mock_container, gp)

        # The stranded-record sweep runs in the same pass and re-sees this row,
        # because the stub returns a static page rather than reflecting the
        # update. Assert the recovery write itself rather than a call count.
        updates = gp.update_node.await_args_list[0].args[2]
        assert updates["parsingStatus"] == ProgressStatus.AUTO_INDEX_OFF.value
        assert updates["indexingStatus"] == ProgressStatus.AUTO_INDEX_OFF.value
        assert updates["extractionStatus"] == ProgressStatus.AUTO_INDEX_OFF.value
        producer = mock_container.kafka_consumers[0][2]
        producer.send_event.assert_not_awaited()

    async def test_failed_status_reset_does_not_republish(self):
        """Single-instance fallback resets before publishing."""
        from app.indexing_main import recover_in_progress_records

        mock_container = _make_container()
        gp = _make_graph_provider()
        gp.get_nodes_by_filters = AsyncMock(
            side_effect=[
                [{"_key": "r1", "recordName": "test.pdf", "origin": "UPLOAD"}],
                [],
            ]
        )
        gp.update_node = AsyncMock(return_value=False)

        await recover_in_progress_records(mock_container, gp)

        producer = mock_container.kafka_consumers[0][2]
        producer.send_event.assert_not_awaited()

    async def test_distributed_recovery_publishes_before_status_reset(self):
        from app.indexing_main import recover_in_progress_records

        mock_container = _make_container()
        mock_container.kafka_consumers[0][1].concurrency_manager = (
            _FakeConcurrencyManager()
        )
        gp = _make_graph_provider()
        gp.get_nodes_by_filters = AsyncMock(
            return_value=[
                {
                    "_key": "r1",
                    "recordName": "test.pdf",
                    "origin": "UPLOAD",
                    "indexingStatus": ProgressStatus.IN_PROGRESS.value,
                }
            ]
        )
        gp.get_document = AsyncMock(
            return_value={
                "_key": "r1",
                "recordName": "test.pdf",
                "origin": "UPLOAD",
                "indexingStatus": ProgressStatus.IN_PROGRESS.value,
            }
        )
        gp.update_node = AsyncMock(return_value=False)

        await recover_in_progress_records(mock_container, gp)

        mock_container.kafka_consumers[0][2].send_event.assert_awaited_once()

    async def test_recovery_rechecks_status_after_acquiring_record_lease(
        self,
    ) -> None:
        from app.indexing_main import recover_in_progress_records

        mock_container = _make_container()
        mock_container.kafka_consumers[0][1].concurrency_manager = (
            _FakeConcurrencyManager()
        )
        gp = _make_graph_provider()
        gp.get_nodes_by_filters = AsyncMock(
            return_value=[
                {
                    "_key": "r1",
                    "indexingStatus": ProgressStatus.IN_PROGRESS.value,
                }
            ]
        )
        gp.get_document = AsyncMock(
            return_value={
                "_key": "r1",
                "indexingStatus": ProgressStatus.COMPLETED.value,
            }
        )

        await recover_in_progress_records(mock_container, gp)

        gp.update_node.assert_not_awaited()
        mock_container.kafka_consumers[0][2].send_event.assert_not_awaited()

    async def test_recovery_publishes_on_coordination_loop(self) -> None:
        from contextvars import ContextVar

        from app.indexing_main import recover_in_progress_records

        on_coordination_loop = ContextVar(
            "on_coordination_loop",
            default=False,
        )

        async def run_coordinated(coro) -> object:
            token = on_coordination_loop.set(True)
            try:
                return await coro
            finally:
                on_coordination_loop.reset(token)

        class LoopBoundProducer:
            def __init__(self) -> None:
                self.send_count = 0

            async def send_event(self, **_kwargs) -> None:
                assert on_coordination_loop.get()
                self.send_count += 1

        mock_container = _make_container()
        consumer = mock_container.kafka_consumers[0][1]
        consumer.concurrency_manager = _FakeConcurrencyManager()
        consumer._run_on_main_loop = run_coordinated
        producer = LoopBoundProducer()
        mock_container.kafka_consumers = [("record", consumer, producer)]
        gp = _make_graph_provider()
        gp.get_nodes_by_filters = AsyncMock(
            return_value=[
                {
                    "_key": "r1",
                    "recordName": "test.pdf",
                    "origin": "UPLOAD",
                    "indexingStatus": ProgressStatus.IN_PROGRESS.value,
                }
            ]
        )
        gp.get_document = AsyncMock(
            return_value={
                "_key": "r1",
                "recordName": "test.pdf",
                "origin": "UPLOAD",
                "indexingStatus": ProgressStatus.IN_PROGRESS.value,
            }
        )

        await recover_in_progress_records(mock_container, gp)

        assert producer.send_count == 1

    async def test_active_connector_processes_record(self):
        """Record with active connector is reset and republished normally."""
        from app.indexing_main import recover_in_progress_records

        mock_container = _make_container()
        gp = _make_graph_provider()

        in_progress = [{
            "_key": "r1",
            "recordName": "test.pdf",
            "connectorId": "c1",
            "origin": "CONNECTOR",
            "version": 0,
            "orgId": "org1",
        }]
        gp.get_nodes_by_filters = AsyncMock(return_value=in_progress)
        gp.get_document = AsyncMock(
            side_effect=_document_lookup(gp, connector={"isActive": True})
        )

        await recover_in_progress_records(mock_container, gp)

        gp.update_node.assert_awaited_once()
        producer = mock_container.kafka_consumers[0][2]
        producer.send_event.assert_awaited_once()

    async def test_record_processing_exception(self):
        """Exception processing a single record (e.g. republish failure) is caught."""
        from app.indexing_main import recover_in_progress_records

        mock_container = _make_container()
        gp = _make_graph_provider()
        producer = mock_container.kafka_consumers[0][2]
        producer.send_event = AsyncMock(side_effect=RuntimeError("kafka publish error"))

        in_progress = [{"_key": "r1", "recordName": "test.pdf", "version": 0, "orgId": "org1"}]
        gp.get_nodes_by_filters = AsyncMock(return_value=in_progress)

        # Should not raise
        await recover_in_progress_records(mock_container, gp)

        assert gp.update_node.await_count == 2
        restored = gp.update_node.await_args_list[-1].args[2]
        assert restored["indexingStatus"] == ProgressStatus.IN_PROGRESS.value
        assert restored["processingStartedAt"] == 0

    async def test_top_level_exception_caught(self):
        """Top-level exception during recovery is caught and logged."""
        from app.indexing_main import recover_in_progress_records

        mock_container = _make_container()
        gp = _make_graph_provider()
        gp.get_nodes_by_filters = AsyncMock(side_effect=RuntimeError("db connection error"))

        # Should not raise
        await recover_in_progress_records(mock_container, gp)

    async def test_record_without_connector_origin_processes_directly(self):
        """Record with origin != CONNECTOR skips connector check."""
        from app.indexing_main import recover_in_progress_records

        mock_container = _make_container()
        gp = _make_graph_provider()

        in_progress = [{
            "_key": "r1",
            "recordName": "test.pdf",
            "connectorId": "c1",
            "origin": "UPLOAD",
            "version": 0,
            "orgId": "org1",
        }]
        gp.get_nodes_by_filters = AsyncMock(return_value=in_progress)

        await recover_in_progress_records(mock_container, gp)

        # get_document is called once for the unconditional status recheck,
        # but the connector-existence check is skipped since origin is
        # UPLOAD, not CONNECTOR.
        # Points repair, later in the pass, also reads the org node: only the record reads count here.
        assert [c.args for c in gp.get_document.await_args_list if c.args[1] == CollectionNames.RECORDS.value] == [
            ("r1", CollectionNames.RECORDS.value)
        ]
        producer = mock_container.kafka_consumers[0][2]
        producer.send_event.assert_awaited_once()

    async def test_record_without_connector_id_processes_directly(self):
        """Record without connectorId skips connector check."""
        from app.indexing_main import recover_in_progress_records

        mock_container = _make_container()
        gp = _make_graph_provider()

        in_progress = [{
            "_key": "r1",
            "recordName": "test.pdf",
            "origin": "CONNECTOR",
            "version": 0,
            "orgId": "org1",
        }]
        gp.get_nodes_by_filters = AsyncMock(return_value=in_progress)

        await recover_in_progress_records(mock_container, gp)

        # get_document is called once for the unconditional status recheck,
        # but the connector-existence check is skipped since connectorId is
        # missing.
        # Points repair, later in the pass, also reads the org node: only the record reads count here.
        assert [c.args for c in gp.get_document.await_args_list if c.args[1] == CollectionNames.RECORDS.value] == [
            ("r1", CollectionNames.RECORDS.value)
        ]
        producer = mock_container.kafka_consumers[0][2]
        producer.send_event.assert_awaited_once()


# ---------------------------------------------------------------------------
# start_kafka_consumers (indexing)
# ---------------------------------------------------------------------------
class TestRecoverCutShortEnrichment:
    """An indexed record whose enrichment never ended holds its duplicates QUEUED.

    Its start time is kept through enrichment, so it ages like any stale record;
    it stays searchable and is republished so the handler finishes it.
    """

    @staticmethod
    def _graph(records, connector=None, connector_read_fails=False) -> tuple[MagicMock, dict]:
        gp = MagicMock()
        by_key = {r["_key"]: r for r in records}

        async def paginated(*_a, filters=None, **_k) -> list[dict]:
            (field, value), = ((k, v) for k, v in (filters or {}).items() if k != "orgId")
            return [dict(r) for r in by_key.values() if r.get(field) == value]

        async def get_document(doc_id, collection, *, raise_on_error=False, **_k) -> dict | None:
            if collection == CollectionNames.APPS.value:
                if connector_read_fails:
                    # Both providers log a failed read and answer None unless asked to raise.
                    if raise_on_error:
                        raise ConnectionError("graph unavailable")
                    return None
                return connector
            row = by_key.get(doc_id)
            return dict(row) if row else None

        async def update_node(doc_id, _collection, fields) -> bool:
            by_key[doc_id].update(fields)
            return True

        gp.get_documents_paginated = AsyncMock(side_effect=paginated)
        gp.get_document = AsyncMock(side_effect=get_document)
        gp.update_node = AsyncMock(side_effect=update_node)
        gp.get_nodes_by_filters = AsyncMock(return_value=[])
        gp.get_all_orgs = AsyncMock(return_value=[{"_key": "org-1"}])
        return gp, by_key

    @staticmethod
    def _twin(started_at) -> dict:
        return {
            "_key": "twin", "recordName": "q3.pdf", "orgId": "org-1", "origin": "UPLOAD",
            "virtualRecordId": "vr-1", "version": 0,
            "indexingStatus": ProgressStatus.COMPLETED.value,
            "parsingStatus": ProgressStatus.COMPLETED.value,
            "extractionStatus": ProgressStatus.IN_PROGRESS.value,
            "processingStartedAt": started_at,
        }

    async def test_a_stale_one_is_republished_and_stays_searchable(self) -> None:
        from app.indexing_main import recover_in_progress_records

        container = _make_container()
        gp, rows = self._graph([self._twin(0)])

        await recover_in_progress_records(container, gp)

        producer = container.kafka_consumers[0][2]
        producer.send_event.assert_awaited_once()
        assert producer.send_event.await_args.kwargs["payload"]["recordId"] == "twin"
        assert rows["twin"]["indexingStatus"] == ProgressStatus.COMPLETED.value
        assert rows["twin"]["processingStartedAt"] > 0, "kept off the next scans while the event waits"

    async def test_the_scan_and_each_follow_up_run_in_the_orgs_context(self) -> None:
        from app.core.org_context import current_org_id
        from app.indexing_main import recover_in_progress_records

        container = _make_container()
        gp, rows = self._graph([self._twin(0)])
        seen: list[tuple[str, str]] = []
        paginated, update = gp.get_documents_paginated.side_effect, gp.update_node.side_effect

        async def recording_paginated(*a: object, **k: object) -> list[dict]:
            seen.append(("scan", current_org_id()))
            assert k["filters"]["orgId"] == "org-1"
            return await paginated(*a, **k)

        async def recording_update(*a: object, **k: object) -> bool:
            seen.append(("update", current_org_id()))
            return await update(*a, **k)

        gp.get_documents_paginated.side_effect, gp.update_node.side_effect = recording_paginated, recording_update

        await recover_in_progress_records(container, gp)

        assert {o for _, o in seen} == {"org-1"} and {"scan", "update"} <= {k for k, _ in seen}

    async def test_a_stuck_record_of_an_inactive_org_is_still_recovered(self) -> None:
        from app.indexing_main import recover_in_progress_records

        container = _make_container()
        gp, rows = self._graph([self._twin(0)])

        async def orgs(*, active: bool = True, is_external: bool = False, **_: object) -> list[dict]:
            # Listed only when inactive orgs are asked for; an external organization is never an org to recover.
            return [{"_key": "org-1"}] if (active, is_external) == (False, False) else []

        gp.get_all_orgs = AsyncMock(side_effect=orgs)

        await recover_in_progress_records(container, gp)

        container.kafka_consumers[0][2].send_event.assert_awaited_once()

    async def test_a_failed_connector_read_never_turns_it_auto_index_off(self) -> None:
        from app.indexing_main import recover_in_progress_records

        container = _make_container()
        twin = {**self._twin(0), "origin": OriginTypes.CONNECTOR.value, "connectorId": "conn-1"}
        gp, rows = self._graph([twin], connector_read_fails=True)

        await recover_in_progress_records(container, gp)

        assert rows["twin"]["indexingStatus"] == ProgressStatus.COMPLETED.value
        assert rows["twin"]["extractionStatus"] == ProgressStatus.IN_PROGRESS.value
        container.kafka_consumers[0][2].send_event.assert_awaited_once()

    async def test_a_removed_connector_is_left_to_the_handler_to_release_the_copies(self) -> None:
        from app.indexing_main import recover_in_progress_records

        container = _make_container()
        twin = {**self._twin(0), "origin": OriginTypes.CONNECTOR.value, "connectorId": "conn-1"}
        gp, rows = self._graph([twin], connector=None)

        await recover_in_progress_records(container, gp)

        assert rows["twin"]["indexingStatus"] == ProgressStatus.COMPLETED.value, "still searchable"
        container.kafka_consumers[0][2].send_event.assert_awaited_once()

    async def test_a_failed_connector_read_leaves_a_stale_record_for_the_next_pass(self) -> None:
        from app.indexing_main import recover_in_progress_records

        container = _make_container()
        stale = {
            "_key": "r1", "recordName": "a.pdf", "orgId": "org-1", "version": 0,
            "origin": OriginTypes.CONNECTOR.value, "connectorId": "conn-1",
            "indexingStatus": ProgressStatus.IN_PROGRESS.value, "processingStartedAt": 0,
        }
        gp, rows = self._graph([stale], connector_read_fails=True)

        await recover_in_progress_records(container, gp)

        assert rows["r1"]["indexingStatus"] == ProgressStatus.IN_PROGRESS.value, "not AUTO_INDEX_OFF on a blip"
        container.kafka_consumers[0][2].send_event.assert_not_awaited()

    async def test_a_live_enrichment_is_left_alone(self) -> None:
        from app.indexing_main import recover_in_progress_records

        container = _make_container()
        gp, rows = self._graph([self._twin(get_epoch_timestamp_in_ms())])

        await recover_in_progress_records(container, gp)

        container.kafka_consumers[0][2].send_event.assert_not_awaited()
        assert rows["twin"]["extractionStatus"] == ProgressStatus.IN_PROGRESS.value


class TestStartKafkaConsumers:
    """Tests for start_kafka_consumers()."""

    @pytest.fixture(autouse=True)
    def _no_record_title_consumer(self) -> "Iterator[None]":
        # Wired and tested in tests/unit/modules/indexing/test_record_title_wiring.py; here it would take
        # a consumer from the factory fakes these tests queue up for the record and stage consumers.
        with patch("app.indexing_main._start_record_title_consumer", new_callable=AsyncMock):
            yield

    async def test_success_non_neo4j(self) -> None:
        """Record consumer is started successfully for non-neo4j data store."""
        from app.indexing_main import start_kafka_consumers

        mock_container = _make_container()
        mock_consumer = MagicMock()
        mock_consumer.start = AsyncMock()
        
        mock_producer = MagicMock()
        mock_producer.initialize = AsyncMock()
        priority_consumer = MagicMock(start=AsyncMock())
        stage_consumer = MagicMock(start=AsyncMock())
        follower_consumer = MagicMock(start=AsyncMock())
        admin = MagicMock(ensure_topics_exist=AsyncMock())

        with (
            patch("app.indexing_main.get_message_broker_type", return_value=MessageBrokerType.KAFKA),
            patch("app.indexing_main.MessagingUtils._get_redis_config", new_callable=AsyncMock, return_value=MagicMock()),
            patch("app.indexing_main.MessagingFactory.create_retry_manager", return_value=MagicMock(initialize=AsyncMock())),
            patch("app.indexing_main.MessagingUtils.create_producer_config_from_service", new_callable=AsyncMock, return_value={}),
            patch("app.indexing_main.MessagingFactory.create_producer", return_value=mock_producer),
            patch("app.indexing_main.MessagingUtils.create_record_consumer_config", new_callable=AsyncMock, return_value=RECORD_CONFIG),
            patch("app.indexing_main.KafkaUtils.create_record_message_handler", new_callable=AsyncMock, return_value=MagicMock()),
            patch("app.indexing_main.MessagingFactory.create_consumer", side_effect=[mock_consumer, priority_consumer, stage_consumer, follower_consumer]) as create_consumer,
            patch("app.indexing_main.MessagingUtils.create_consumer_config", new_callable=AsyncMock, return_value={}),
            patch("app.indexing_main.MessagingFactory.create_admin", return_value=admin),
            patch.dict("os.environ", {"DATA_STORE": "arangodb"}),
        ):
            consumers = await start_kafka_consumers(mock_container)

        assert len(consumers) == 4
        assert consumers[0][0] == "record"
        assert consumers[0][1] == mock_consumer
        assert consumers[0][2] == mock_producer
        # The priority and stage consumers share the retry producer, which the record entry owns and closes.
        assert consumers[1] == ("record-events-priority", priority_consumer, None)
        assert consumers[2] == ("pipeline.classify", stage_consumer, None)
        assert consumers[3] == ("pipeline-followers", follower_consumer, None)
        assert [call.args[0] for call in admin.ensure_topics_exist.await_args_list] == [
            ["record-events-priority"], ["pipeline.classify", "pipeline-followers"],
        ]
        runtime = mock_container.pipeline_runtime.return_value
        runtime.publisher.bind.assert_called_once()
        assert runtime.publisher.bind.call_args.args[0] is mock_producer
        priority_kwargs = create_consumer.call_args_list[1].kwargs
        assert priority_kwargs["priority_lane"].heavy_limit == 1 and priority_kwargs["priority_lane"].light_limit == 3
        assert priority_kwargs["disposition_sink"] is not runtime.handler  # the record handler, as the record consumer has
        assert "stage_admission" not in priority_kwargs
        priority_consumer.start.assert_awaited_once()
        stage_kwargs = create_consumer.call_args_list[2].kwargs
        assert stage_kwargs["stage_admission"].stage == "classify"
        assert stage_kwargs["stage_admission"].limit == 2
        assert stage_kwargs["disposition_sink"] is runtime.handler
        stage_consumer.start.assert_awaited_once_with(runtime.handler)
        # Every consumer runs its handlers on one shared worker loop.
        worker = create_consumer.call_args_list[0].kwargs["worker"]
        assert isinstance(worker, WorkerLoop)
        assert priority_kwargs["worker"] is worker
        assert create_consumer.call_args_list[2].kwargs["worker"] is worker
        # The follower consumer shares the record consumer's write gates (records and followers together never
        # exceed the record-side concurrency), and the follower handler is built with no admission of its own.
        follower_kwargs = create_consumer.call_args_list[3].kwargs
        record_kwargs = create_consumer.call_args_list[0].kwargs
        assert follower_kwargs["concurrency_manager"] is record_kwargs["concurrency_manager"]
        assert follower_kwargs["governor"] is record_kwargs["governor"]
        assert follower_kwargs["worker"] is worker
        assert "stage_admission" not in follower_kwargs
        follower_consumer.start.assert_awaited_once_with(runtime.followers)

    async def test_success_neo4j(self) -> None:
        """Startup under Neo4j is now ordinary.

        This used to close the graph driver on the main loop and reconnect it
        onto the consumer's worker loop, with four guard clauses around it,
        because one driver cannot serve two loops. `Neo4jClient` keys its
        driver by loop now, so there is nothing here to special-case.
        """
        from app.indexing_main import start_kafka_consumers

        mock_container = _make_container()
        mock_container._graph_provider = MagicMock()

        mock_consumer = MagicMock()
        mock_consumer.start = AsyncMock()
        mock_consumer.initialize = AsyncMock()

        mock_producer = MagicMock()
        mock_producer.initialize = AsyncMock()
        priority_consumer = MagicMock(start=AsyncMock())
        stage_consumer = MagicMock(start=AsyncMock())
        follower_consumer = MagicMock(start=AsyncMock())
        admin = MagicMock(ensure_topics_exist=AsyncMock())

        with (
            patch("app.indexing_main.get_message_broker_type", return_value=MessageBrokerType.KAFKA),
            patch("app.indexing_main.MessagingUtils._get_redis_config", new_callable=AsyncMock, return_value=MagicMock()),
            patch("app.indexing_main.MessagingFactory.create_retry_manager", return_value=MagicMock(initialize=AsyncMock())),
            patch("app.indexing_main.MessagingUtils.create_producer_config_from_service", new_callable=AsyncMock, return_value={}),
            patch("app.indexing_main.MessagingFactory.create_producer", return_value=mock_producer),
            patch("app.indexing_main.MessagingUtils.create_record_consumer_config", new_callable=AsyncMock, return_value=RECORD_CONFIG),
            patch("app.indexing_main.KafkaUtils.create_record_message_handler", new_callable=AsyncMock, return_value=MagicMock()),
            patch("app.indexing_main.MessagingFactory.create_consumer", side_effect=[mock_consumer, priority_consumer, stage_consumer, follower_consumer]) as create_consumer,
            patch("app.indexing_main.MessagingUtils.create_consumer_config", new_callable=AsyncMock, return_value={}),
            patch("app.indexing_main.MessagingFactory.create_admin", return_value=admin),
            patch.dict("os.environ", {"DATA_STORE": "neo4j"}),
        ):
            consumers = await start_kafka_consumers(mock_container)

        assert len(consumers) == 4
        assert consumers[0][0] == "record"
        assert consumers[0][1] == mock_consumer
        assert consumers[0][2] == mock_producer
        # The priority and stage consumers share the retry producer, which the record entry owns and closes.
        assert consumers[1] == ("record-events-priority", priority_consumer, None)
        assert consumers[2] == ("pipeline.classify", stage_consumer, None)
        assert consumers[3] == ("pipeline-followers", follower_consumer, None)
        assert [call.args[0] for call in admin.ensure_topics_exist.await_args_list] == [
            ["record-events-priority"], ["pipeline.classify", "pipeline-followers"],
        ]
        runtime = mock_container.pipeline_runtime.return_value
        runtime.publisher.bind.assert_called_once()
        assert runtime.publisher.bind.call_args.args[0] is mock_producer
        priority_kwargs = create_consumer.call_args_list[1].kwargs
        assert priority_kwargs["priority_lane"].heavy_limit == 1 and priority_kwargs["priority_lane"].light_limit == 3
        assert priority_kwargs["disposition_sink"] is not runtime.handler  # the record handler, as the record consumer has
        assert "stage_admission" not in priority_kwargs
        priority_consumer.start.assert_awaited_once()
        stage_kwargs = create_consumer.call_args_list[2].kwargs
        assert stage_kwargs["stage_admission"].stage == "classify"
        assert stage_kwargs["stage_admission"].limit == 2
        assert stage_kwargs["disposition_sink"] is runtime.handler
        stage_consumer.start.assert_awaited_once_with(runtime.handler)
        # Every consumer runs its handlers on one shared worker loop.
        worker = create_consumer.call_args_list[0].kwargs["worker"]
        assert isinstance(worker, WorkerLoop)
        assert priority_kwargs["worker"] is worker
        assert create_consumer.call_args_list[2].kwargs["worker"] is worker

    async def test_connector_off_filter_reaches_the_record_consumer(self) -> None:
        """The container's filter is what lets the consumer settle a turned-off
        connector's backlog as it is read; built but not passed, it does nothing."""
        from app.indexing_main import start_kafka_consumers

        mock_container = _make_container()
        connector_off_filter = MagicMock()
        mock_container.connector_off_filter = AsyncMock(return_value=connector_off_filter)
        mock_consumer = MagicMock(start=AsyncMock())

        with (
            patch("app.indexing_main.get_message_broker_type", return_value=MessageBrokerType.REDIS),
            patch("app.indexing_main.MessagingUtils._get_redis_config", new_callable=AsyncMock, return_value=MagicMock()),
            patch("app.indexing_main.MessagingFactory.create_retry_manager", return_value=MagicMock(initialize=AsyncMock())),
            patch("app.indexing_main.MessagingUtils.create_producer_config_from_service", new_callable=AsyncMock, return_value={}),
            patch("app.indexing_main.MessagingFactory.create_producer", return_value=MagicMock(initialize=AsyncMock())),
            patch("app.indexing_main.MessagingUtils.create_record_consumer_config", new_callable=AsyncMock, return_value=RECORD_CONFIG),
            patch("app.indexing_main.KafkaUtils.create_record_message_handler", new_callable=AsyncMock, return_value=MagicMock()),
            patch("app.indexing_main.MessagingFactory.create_consumer", return_value=mock_consumer) as create_consumer,
            patch("app.indexing_main.MessagingUtils.create_consumer_config", new_callable=AsyncMock, return_value={}),
            patch("app.indexing_main.MessagingFactory.create_admin", return_value=MagicMock(ensure_topics_exist=AsyncMock())),
        ):
            await start_kafka_consumers(mock_container)

        # The first consumer is the record consumer; the stage consumers follow it.
        assert create_consumer.call_args_list[0].kwargs["connector_off_filter"] is connector_off_filter

    async def test_the_vector_store_can_queue_a_membership_sync_before_records_are_read(self) -> None:
        """Unbound, a membership resync that a store outage stopped is dropped."""
        from app.indexing_main import start_kafka_consumers
        from app.modules.transformers.vectorstore import VectorStore

        VectorStore.membership_sync_publisher = None
        producer = MagicMock(initialize=AsyncMock(), send_event=AsyncMock(return_value=True))
        bound_at_start: list[bool] = []

        async def start(_handler: object) -> None:
            publisher = VectorStore.membership_sync_publisher
            bound_at_start.append(publisher is not None and publisher.bound)

        with (
            patch("app.indexing_main.get_message_broker_type", return_value=MessageBrokerType.REDIS),
            patch("app.indexing_main.MessagingUtils._get_redis_config", new_callable=AsyncMock, return_value=MagicMock()),
            patch("app.indexing_main.MessagingFactory.create_retry_manager", return_value=MagicMock(initialize=AsyncMock())),
            patch("app.indexing_main.MessagingUtils.create_producer_config_from_service", new_callable=AsyncMock, return_value={}),
            patch("app.indexing_main.MessagingFactory.create_producer", return_value=producer),
            patch("app.indexing_main.MessagingUtils.create_record_consumer_config", new_callable=AsyncMock, return_value=RECORD_CONFIG),
            patch("app.indexing_main.KafkaUtils.create_record_message_handler", new_callable=AsyncMock, return_value=MagicMock()),
            patch("app.indexing_main.MessagingFactory.create_consumer", return_value=MagicMock(start=start)),
            patch("app.indexing_main.MessagingUtils.create_consumer_config", new_callable=AsyncMock, return_value={}),
            patch("app.indexing_main.MessagingFactory.create_admin", return_value=MagicMock(ensure_topics_exist=AsyncMock())),
        ):
            await start_kafka_consumers(_make_container())

        assert bound_at_start[0] is True
        assert VectorStore.membership_sync_publisher is not None
        await VectorStore.membership_sync_publisher.send_event("record-events", "syncVectorMembership", {}, "vr-1")
        producer.send_event.assert_awaited_once_with("record-events", "syncVectorMembership", {}, "vr-1")

    async def test_the_precision_filter_reaches_the_record_and_priority_consumers(self) -> None:
        """Built but not passed, the check hands nothing back: the record and priority consumers must get it."""
        from app.indexing_main import start_kafka_consumers

        mock_container = _make_container()
        precision_filter = MagicMock()
        record_consumer = MagicMock(start=AsyncMock())
        priority_consumer = MagicMock(start=AsyncMock())
        stage_consumer = MagicMock(start=AsyncMock())
        follower_consumer = MagicMock(start=AsyncMock())

        with (
            patch("app.indexing_main.start_precision_check", new=AsyncMock(return_value=(precision_filter, MagicMock()))) as started,
            patch("app.indexing_main.get_message_broker_type", return_value=MessageBrokerType.KAFKA),
            patch("app.indexing_main.MessagingUtils._get_redis_config", new_callable=AsyncMock, return_value=MagicMock()),
            patch("app.indexing_main.MessagingFactory.create_retry_manager", return_value=MagicMock(initialize=AsyncMock())),
            patch("app.indexing_main.MessagingUtils.create_producer_config_from_service", new_callable=AsyncMock, return_value={}),
            patch("app.indexing_main.MessagingFactory.create_producer", return_value=MagicMock(initialize=AsyncMock())),
            patch("app.indexing_main.MessagingUtils.create_record_consumer_config", new_callable=AsyncMock, return_value=RECORD_CONFIG),
            patch("app.indexing_main.KafkaUtils.create_record_message_handler", new_callable=AsyncMock, return_value=MagicMock()),
            patch("app.indexing_main.MessagingFactory.create_consumer", side_effect=[record_consumer, priority_consumer, stage_consumer, follower_consumer]) as create_consumer,
            patch("app.indexing_main.MessagingUtils.create_consumer_config", new_callable=AsyncMock, return_value={}),
            patch("app.indexing_main.MessagingFactory.create_admin", return_value=MagicMock(ensure_topics_exist=AsyncMock())),
            patch.dict("os.environ", {"DATA_STORE": "neo4j"}),
        ):
            await start_kafka_consumers(mock_container)

        started.assert_awaited_once()
        assert started.await_args.args[0] is mock_container
        assert create_consumer.call_args_list[0].kwargs["precision_filter"] is precision_filter
        assert create_consumer.call_args_list[1].kwargs["precision_filter"] is precision_filter

    async def test_stage_lease_pools_are_sized_for_every_worker_process(self) -> None:
        """As the record leases are (#4216): one worker's share would cap the cluster at it."""
        from app.indexing_main import start_kafka_consumers

        mock_container = _make_container()
        mock_consumer = MagicMock(start=AsyncMock())

        with (
            patch.dict("os.environ", {"INDEXING_UVICORN_WORKERS": "3", "DATA_STORE": "arangodb"}),
            patch("app.indexing_main.get_message_broker_type", return_value=MessageBrokerType.REDIS),
            patch("app.indexing_main.MessagingUtils._get_redis_config", new_callable=AsyncMock, return_value=MagicMock()),
            patch("app.indexing_main.MessagingFactory.create_retry_manager", return_value=MagicMock(initialize=AsyncMock())),
            patch("app.indexing_main.MessagingUtils.create_producer_config_from_service", new_callable=AsyncMock, return_value={}),
            patch("app.indexing_main.MessagingFactory.create_producer", return_value=MagicMock(initialize=AsyncMock())),
            patch("app.indexing_main.MessagingUtils.create_record_consumer_config", new_callable=AsyncMock, return_value=RECORD_CONFIG),
            patch("app.indexing_main.KafkaUtils.create_record_message_handler", new_callable=AsyncMock, return_value=MagicMock()),
            patch("app.indexing_main.MessagingFactory.create_consumer", return_value=mock_consumer) as create_consumer,
            patch("app.indexing_main.MessagingUtils.create_consumer_config", new_callable=AsyncMock, return_value={}),
            patch("app.indexing_main.MessagingFactory.create_admin", return_value=MagicMock(ensure_topics_exist=AsyncMock())),
        ):
            await start_kafka_consumers(mock_container)

        admissions = [c.kwargs["stage_admission"] for c in create_consumer.call_args_list[1:] if "stage_admission" in c.kwargs]
        assert admissions and all(admission.workers == 3 for admission in admissions)
        # The priority lane's lease pools are sized for them too.
        (lane,) = [c.kwargs["priority_lane"] for c in create_consumer.call_args_list[1:] if "priority_lane" in c.kwargs]
        assert lane.workers == 3

    async def test_the_shared_leases_are_bound_before_the_record_consumer_starts(self) -> None:
        """A record can be handled as soon as its consumer starts: with the leases bound later, the guard of its
        virtual record was a lock of this process only, and other processes were not excluded."""
        from app.indexing_main import start_kafka_consumers
        from app.modules.indexing.vrid_guard import guard_virtual_record
        from app.modules.pipeline.leases import RecordLeases

        mock_container = _make_container()
        leases = RecordLeases()
        mock_container.pipeline_runtime.return_value.record_leases = leases
        manager = MagicMock(
            initialize=AsyncMock(),
            try_acquire=AsyncMock(return_value=True),
            renew=AsyncMock(return_value=True),
            release=AsyncMock(return_value=True),
        )
        at_start: dict[str, object] = {}

        async def record_consumer_starts(_handler: object) -> None:
            async with guard_virtual_record("test", "org-1", "vr-1") as handle:
                at_start["lease"] = handle
            at_start["sink_leases"] = create_consumer.call_args_list[0].kwargs["disposition_sink"].record_leases

        consumers = [
            MagicMock(start=AsyncMock(side_effect=record_consumer_starts)),
            *(MagicMock(start=AsyncMock()) for _ in range(3)),
        ]

        with (
            patch.dict("os.environ", {"DISTRIBUTED_INDEXING_CONCURRENCY": "true", "DATA_STORE": "arangodb"}),
            patch("app.indexing_main.get_message_broker_type", return_value=MessageBrokerType.KAFKA),
            patch("app.indexing_main.MessagingUtils._get_redis_config", new_callable=AsyncMock, return_value=MagicMock()),
            patch("app.indexing_main.MessagingFactory.create_retry_manager", return_value=MagicMock(initialize=AsyncMock())),
            patch("app.indexing_main.MessagingFactory.create_lease_manager", return_value=manager),
            patch("app.indexing_main.MessagingUtils.create_producer_config_from_service", new_callable=AsyncMock, return_value={}),
            patch("app.indexing_main.MessagingFactory.create_producer", return_value=MagicMock(initialize=AsyncMock())),
            patch("app.indexing_main.MessagingUtils.create_record_consumer_config", new_callable=AsyncMock, return_value=RECORD_CONFIG),
            patch("app.indexing_main.KafkaUtils.create_record_message_handler", new_callable=AsyncMock, return_value=MagicMock()),
            patch("app.indexing_main.MessagingFactory.create_consumer", side_effect=consumers) as create_consumer,
            patch("app.indexing_main.MessagingUtils.create_consumer_config", new_callable=AsyncMock, return_value={}),
            patch("app.indexing_main.MessagingFactory.create_admin", return_value=MagicMock(ensure_topics_exist=AsyncMock())),
        ):
            await start_kafka_consumers(mock_container)

        assert at_start["lease"] is not None, "the guard fell back to its process-local lock"
        assert manager.try_acquire.await_args.args[0] == "record:vrid:org-1:vr-1"
        assert at_start["sink_leases"] is leases

    async def test_distributed_concurrency_failure_aborts_startup(self) -> None:
        """Redis is a startup requirement: an unreachable one fails the boot.

        The RetryManager ping just above needs the same Redis, so degrading to
        node-local limits here could never actually keep the service running.
        """
        from app.indexing_main import start_kafka_consumers

        mock_container = _make_container()
        mock_manager = MagicMock()
        mock_manager.initialize = AsyncMock(side_effect=RuntimeError("redis down"))
        mock_manager.cleanup = AsyncMock()

        with (
            patch.dict("os.environ", {"DISTRIBUTED_INDEXING_CONCURRENCY": "true", "DATA_STORE": "arangodb"}),
            patch("app.indexing_main.get_message_broker_type", return_value=MessageBrokerType.KAFKA),
            patch("app.indexing_main.MessagingUtils._get_redis_config", new_callable=AsyncMock, return_value=MagicMock()),
            patch("app.indexing_main.MessagingFactory.create_retry_manager", return_value=MagicMock(initialize=AsyncMock(), cleanup=AsyncMock())),
            patch("app.indexing_main.MessagingUtils.create_record_consumer_config", new_callable=AsyncMock, return_value=RECORD_CONFIG),
            patch("app.indexing_main.MessagingFactory.create_lease_manager", return_value=mock_manager),
        ):
            with pytest.raises(RuntimeError, match="redis down"):
                await start_kafka_consumers(mock_container)

    async def test_error_cleans_up_started_consumers(self) -> None:
        """Error starting consumers cleans up any already started."""
        from app.indexing_main import start_kafka_consumers

        mock_container = _make_container()
        mock_consumer = MagicMock()
        mock_consumer.start = AsyncMock()
        mock_consumer.stop = AsyncMock()
        
        mock_producer = MagicMock()
        mock_producer.initialize = AsyncMock()
        mock_producer.cleanup = AsyncMock()

        with (
            patch("app.indexing_main.get_message_broker_type", return_value=MessageBrokerType.KAFKA),
            patch("app.indexing_main.MessagingUtils._get_redis_config", new_callable=AsyncMock, return_value=MagicMock()),
            patch("app.indexing_main.MessagingFactory.create_retry_manager", return_value=MagicMock(initialize=AsyncMock())),
            patch("app.indexing_main.MessagingUtils.create_producer_config_from_service", new_callable=AsyncMock, return_value={}),
            patch("app.indexing_main.MessagingFactory.create_producer", return_value=mock_producer),
            patch("app.indexing_main.MessagingUtils.create_record_consumer_config", new_callable=AsyncMock, return_value=RECORD_CONFIG),
            patch("app.indexing_main.KafkaUtils.create_record_message_handler", new_callable=AsyncMock, side_effect=RuntimeError("handler fail")),
            patch("app.indexing_main.MessagingFactory.create_consumer", return_value=mock_consumer),
            patch.dict("os.environ", {"DATA_STORE": "arangodb"}),
        ):
            with pytest.raises(RuntimeError, match="handler fail"):
                await start_kafka_consumers(mock_container)

    async def test_cleanup_error_during_consumer_cleanup(self) -> None:
        """Cleanup error is logged but original error still propagated."""
        from app.indexing_main import start_kafka_consumers

        mock_container = _make_container()
        mock_consumer = MagicMock()
        mock_consumer.start = AsyncMock()
        mock_consumer.stop = AsyncMock(side_effect=RuntimeError("cleanup fail"))
        
        mock_producer = MagicMock()
        mock_producer.initialize = AsyncMock()
        mock_producer.cleanup = AsyncMock()

        call_count = 0

        async def start_side_effect(handler):
            nonlocal call_count
            call_count += 1
            raise RuntimeError("start fail")

        mock_consumer.start = AsyncMock(side_effect=start_side_effect)

        with (
            patch("app.indexing_main.get_message_broker_type", return_value=MessageBrokerType.KAFKA),
            patch("app.indexing_main.MessagingUtils._get_redis_config", new_callable=AsyncMock, return_value=MagicMock()),
            patch("app.indexing_main.MessagingFactory.create_retry_manager", return_value=MagicMock(initialize=AsyncMock())),
            patch("app.indexing_main.MessagingUtils.create_producer_config_from_service", new_callable=AsyncMock, return_value={}),
            patch("app.indexing_main.MessagingFactory.create_producer", return_value=mock_producer),
            patch("app.indexing_main.MessagingUtils.create_record_consumer_config", new_callable=AsyncMock, return_value=RECORD_CONFIG),
            patch("app.indexing_main.KafkaUtils.create_record_message_handler", new_callable=AsyncMock, return_value=MagicMock()),
            patch("app.indexing_main.MessagingFactory.create_consumer", return_value=mock_consumer),
            patch("app.indexing_main.MessagingFactory.create_admin", return_value=MagicMock(ensure_topics_exist=AsyncMock())),
            patch("app.indexing_main.MessagingUtils.create_consumer_config", new_callable=AsyncMock, return_value={}),
            patch.dict("os.environ", {"DATA_STORE": "arangodb"}),
        ):
            with pytest.raises(RuntimeError, match="start fail"):
                await start_kafka_consumers(mock_container)

class TestStageTopicsUnavailable:
    """A broker that cannot create the stage topics must not stop records being indexed."""

    async def test_the_record_consumer_runs_and_stages_start_once_the_topics_exist(self) -> None:
        from app.indexing_main import start_kafka_consumers

        mock_container = _make_container()
        record_consumer = MagicMock(start=AsyncMock())
        priority_consumer = MagicMock(start=AsyncMock())
        stage_consumer = MagicMock(start=AsyncMock())
        follower_consumer = MagicMock(start=AsyncMock())
        producer = MagicMock(initialize=AsyncMock())
        denied = RuntimeError("TopicAuthorizationFailedError")
        # The priority topic first; then the stage topics are refused twice.
        admin = MagicMock(ensure_topics_exist=AsyncMock(side_effect=[None, denied, denied, None]))
        runtime = mock_container.pipeline_runtime.return_value

        with (
            patch("app.indexing_main.get_message_broker_type", return_value=MessageBrokerType.KAFKA),
            patch("app.indexing_main.MessagingUtils._get_redis_config", new_callable=AsyncMock, return_value=MagicMock()),
            patch("app.indexing_main.MessagingFactory.create_retry_manager", return_value=MagicMock(initialize=AsyncMock())),
            patch("app.indexing_main.MessagingUtils.create_producer_config_from_service", new_callable=AsyncMock, return_value={}),
            patch("app.indexing_main.MessagingFactory.create_producer", return_value=producer),
            patch("app.indexing_main.MessagingUtils.create_record_consumer_config", new_callable=AsyncMock, return_value=RECORD_CONFIG),
            patch("app.indexing_main.KafkaUtils.create_record_message_handler", new_callable=AsyncMock, return_value=MagicMock()),
            patch("app.indexing_main.MessagingFactory.create_consumer", side_effect=[record_consumer, priority_consumer, stage_consumer, follower_consumer]),
            patch("app.indexing_main.MessagingUtils.create_consumer_config", new_callable=AsyncMock, return_value={}),
            patch("app.indexing_main.MessagingFactory.create_admin", return_value=admin),
            patch("app.indexing_main._start_record_title_consumer", new_callable=AsyncMock),
            patch("app.indexing_main._TOPIC_RETRY_FIRST_S", 0.0),
            patch.dict("os.environ", {"DATA_STORE": "arangodb"}),
        ):
            consumers = await start_kafka_consumers(mock_container)

            assert [entry[0] for entry in consumers] == ["record", "record-events-priority"]
            record_consumer.start.assert_awaited_once()
            # Unbound, a claim stays QUEUED for the sweeper instead of waiting on a missing topic.
            runtime.publisher.bind.assert_not_called()
            await mock_container.stage_startup_task

        assert admin.ensure_topics_exist.await_count == 4
        assert consumers[2] == ("pipeline.classify", stage_consumer, None)
        assert consumers[3] == ("pipeline-followers", follower_consumer, None)
        runtime.publisher.bind.assert_called_once()
        assert runtime.publisher.bind.call_args.args[0] is producer
        stage_consumer.start.assert_awaited_once_with(runtime.handler)

    async def test_a_failed_stage_start_is_retried_without_running_a_stage_twice(self) -> None:
        from app.indexing_main import start_kafka_consumers

        mock_container = _make_container()
        runtime = mock_container.pipeline_runtime.return_value
        runtime.registry.names.return_value = ("classify", "entities")
        runtime.stage_limits = {"classify": 2, "entities": 2}
        record_consumer = MagicMock(start=AsyncMock())
        priority_consumer = MagicMock(start=AsyncMock())
        classify_first = MagicMock(start=AsyncMock(), stop=AsyncMock())
        entities_first = MagicMock(start=AsyncMock(side_effect=RuntimeError("broker blip")), stop=AsyncMock())
        classify, entities = MagicMock(start=AsyncMock()), MagicMock(start=AsyncMock())
        follower = MagicMock(start=AsyncMock())
        admin = MagicMock(ensure_topics_exist=AsyncMock(side_effect=[None, RuntimeError("denied"), None, None]))

        with (
            patch("app.indexing_main.get_message_broker_type", return_value=MessageBrokerType.KAFKA),
            patch("app.indexing_main.MessagingUtils._get_redis_config", new_callable=AsyncMock, return_value=MagicMock()),
            patch("app.indexing_main.MessagingFactory.create_retry_manager", return_value=MagicMock(initialize=AsyncMock())),
            patch("app.indexing_main.MessagingUtils.create_producer_config_from_service", new_callable=AsyncMock, return_value={}),
            patch("app.indexing_main.MessagingFactory.create_producer", return_value=MagicMock(initialize=AsyncMock())),
            patch("app.indexing_main.MessagingUtils.create_record_consumer_config", new_callable=AsyncMock, return_value=RECORD_CONFIG),
            patch("app.indexing_main.KafkaUtils.create_record_message_handler", new_callable=AsyncMock, return_value=MagicMock()),
            patch(
                "app.indexing_main.MessagingFactory.create_consumer",
                side_effect=[record_consumer, priority_consumer, classify_first, entities_first, classify, entities, follower],
            ),
            patch("app.indexing_main.MessagingUtils.create_consumer_config", new_callable=AsyncMock, return_value={}),
            patch("app.indexing_main.MessagingFactory.create_admin", return_value=admin),
            patch("app.indexing_main._start_record_title_consumer", new_callable=AsyncMock),
            patch("app.indexing_main._TOPIC_RETRY_FIRST_S", 0.0),
            patch.dict("os.environ", {"DATA_STORE": "arangodb"}),
        ):
            consumers = await start_kafka_consumers(mock_container)
            await mock_container.stage_startup_task

        # The first start failed half-way: what it started is stopped and dropped, then all start.
        classify_first.stop.assert_awaited_once()
        entities_first.stop.assert_awaited_once()
        assert [(entry[0], entry[1]) for entry in consumers] == [
            ("record", record_consumer), ("record-events-priority", priority_consumer),
            ("pipeline.classify", classify), ("pipeline.entities", entities), ("pipeline-followers", follower),
        ]
        classify.start.assert_awaited_once()
        entities.start.assert_awaited_once()

    async def test_shutdown_cancels_a_stage_start_still_waiting_for_its_topics(self) -> None:
        from app.indexing_main import stop_kafka_consumers

        container = _make_container()
        container.kafka_consumers = []
        container.worker_loop = None
        waiting = asyncio.create_task(asyncio.sleep(3600))
        container.stage_startup_task = waiting

        await stop_kafka_consumers(container)

        assert waiting.cancelled()


class TestPriorityTopicUnavailable:
    """A broker that cannot create the priority topic must not stop records being indexed."""

    async def test_the_record_consumer_runs_and_the_priority_consumer_starts_once_its_topic_exists(self) -> None:
        from app.indexing_main import start_kafka_consumers

        mock_container = _make_container()
        runtime = mock_container.pipeline_runtime.return_value
        runtime.registry.names.return_value = ()
        runtime.registry.topic_for.side_effect = lambda name: f"pipeline.{name}"
        record_consumer = MagicMock(start=AsyncMock())
        priority_consumer = MagicMock(start=AsyncMock())
        follower_consumer = MagicMock(start=AsyncMock())
        denied = RuntimeError("TopicAuthorizationFailedError")
        # Refused at startup and once more in the background, then created; the stage topics have none.
        admin = MagicMock(ensure_topics_exist=AsyncMock(side_effect=[denied, denied, None, None]))

        with (
            patch("app.indexing_main.get_message_broker_type", return_value=MessageBrokerType.KAFKA),
            patch("app.indexing_main.MessagingUtils._get_redis_config", new_callable=AsyncMock, return_value=MagicMock()),
            patch("app.indexing_main.MessagingFactory.create_retry_manager", return_value=MagicMock(initialize=AsyncMock())),
            patch("app.indexing_main.MessagingUtils.create_producer_config_from_service", new_callable=AsyncMock, return_value={}),
            patch("app.indexing_main.MessagingFactory.create_producer", return_value=MagicMock(initialize=AsyncMock())),
            patch("app.indexing_main.MessagingUtils.create_record_consumer_config", new_callable=AsyncMock, return_value=RECORD_CONFIG),
            patch("app.indexing_main.KafkaUtils.create_record_message_handler", new_callable=AsyncMock, return_value=MagicMock()),
            patch("app.indexing_main.MessagingFactory.create_consumer", side_effect=[record_consumer, follower_consumer, priority_consumer]),
            patch("app.indexing_main.MessagingUtils.create_consumer_config", new_callable=AsyncMock, return_value={}),
            patch("app.indexing_main.MessagingFactory.create_admin", return_value=admin),
            patch("app.indexing_main._TOPIC_RETRY_FIRST_S", 0.0),
            patch.dict("os.environ", {"DATA_STORE": "arangodb"}),
        ):
            consumers = await start_kafka_consumers(mock_container)

            # The follower consumer is not a stage and does not wait for the priority topic.
            assert [entry[0] for entry in consumers[:2]] == ["record", "pipeline-followers"]
            record_consumer.start.assert_awaited_once()
            await mock_container.priority_startup_task

        assert consumers[-1] == ("record-events-priority", priority_consumer, None)
        priority_consumer.start.assert_awaited_once()

    async def test_shutdown_cancels_a_priority_start_still_waiting_for_its_topic(self) -> None:
        from app.indexing_main import stop_kafka_consumers

        container = _make_container()
        container.kafka_consumers = []
        container.worker_loop = None
        waiting = asyncio.create_task(asyncio.sleep(3600))
        container.priority_startup_task = waiting

        await stop_kafka_consumers(container)

        assert waiting.cancelled()


class TestPipelineSchemaWait:
    async def test_startup_retries_until_the_schema_is_in_place(self) -> None:
        from app.indexing_main import _ensure_pipeline_schema

        graph = MagicMock()
        missing = RuntimeError("could not apply the schema of collection 'records'")
        graph.ensure_pipeline_schema = AsyncMock(side_effect=[missing, missing, None])

        with patch("app.indexing_main.asyncio.sleep", new_callable=AsyncMock) as sleep:
            await _ensure_pipeline_schema(graph, MagicMock())

        assert graph.ensure_pipeline_schema.await_count == 3
        assert [call.args[0] for call in sleep.await_args_list] == [2.0, 4.0]

    async def test_the_lifespan_ensures_the_schema_before_any_consumer_starts(self) -> None:
        from app.indexing_main import lifespan

        order: list[str] = []
        mock_container = _make_container()
        graph = _make_graph_provider()
        graph.ensure_pipeline_schema = AsyncMock(side_effect=lambda: order.append("schema"))
        mock_container._graph_provider = graph

        async def start_consumers(*_args: object) -> list[object]:
            order.append("consumers")
            return []

        mock_app = MagicMock()
        mock_app.state = MagicMock()
        with (
            patch("app.indexing_main.get_initialized_container", new_callable=AsyncMock, return_value=mock_container),
            patch("app.indexing_main.recover_in_progress_records", new_callable=AsyncMock),
            patch("app.indexing_main.start_kafka_consumers", new_callable=AsyncMock, side_effect=start_consumers),
            patch("app.indexing_main.stop_kafka_consumers", new_callable=AsyncMock),
        ):
            async with lifespan(mock_app):
                pass

        assert order == ["schema", "consumers"]


class TestStopKafkaConsumers:
    """Tests for stop_kafka_consumers()."""

    async def test_stops_all_consumers(self):
        """All consumers are stopped and list is cleared."""
        from app.indexing_main import stop_kafka_consumers

        mock_container = _make_container()
        c1 = MagicMock()
        c1.stop = AsyncMock()
        mock_container.kafka_consumers = [("record", c1)]

        await stop_kafka_consumers(mock_container)

        c1.stop.assert_awaited_once()
        assert mock_container.kafka_consumers == []

    async def test_empty_consumers_list(self):
        """No error when consumers list is empty."""
        from app.indexing_main import stop_kafka_consumers

        mock_container = _make_container()
        mock_container.kafka_consumers = []

        await stop_kafka_consumers(mock_container)

    async def test_no_kafka_consumers_attr(self):
        """No error when kafka_consumers attribute does not exist."""
        from app.indexing_main import stop_kafka_consumers

        class Container:
            pass
        c = Container()
        c.logger = MagicMock(return_value=MagicMock())

        await stop_kafka_consumers(c)

    async def test_error_stopping_consumer_continues(self):
        """Error stopping one consumer does not prevent stopping others."""
        from app.indexing_main import stop_kafka_consumers

        mock_container = _make_container()
        c1 = MagicMock()
        c1.stop = AsyncMock(side_effect=RuntimeError("stop fail"))
        c2 = MagicMock()
        c2.stop = AsyncMock()
        mock_container.kafka_consumers = [("record", c1), ("entity", c2)]

        await stop_kafka_consumers(mock_container)
        c2.stop.assert_awaited_once()
        assert mock_container.kafka_consumers == []


# ---------------------------------------------------------------------------
# lifespan
# ---------------------------------------------------------------------------
class TestLifespan:
    """Tests for lifespan() context manager."""

    async def test_startup_and_shutdown(self, _no_heap_freeze: MagicMock):
        """Full lifespan cycle."""
        from app.indexing_main import lifespan
        from app.modules.parsers import parse_pool

        mock_container = _make_container()
        mock_gp = _make_graph_provider()
        mock_container._graph_provider = mock_gp

        mock_app = MagicMock()
        mock_app.state = MagicMock()

        with (
            patch("app.indexing_main.get_initialized_container", new_callable=AsyncMock, return_value=mock_container),
            patch("app.indexing_main.recover_in_progress_records", new_callable=AsyncMock),
            patch("app.indexing_main.start_kafka_consumers", new_callable=AsyncMock, return_value=[("record", MagicMock())]),
            patch("app.indexing_main.stop_kafka_consumers", new_callable=AsyncMock) as mock_stop,
        ):
            async with lifespan(mock_app):
                assert mock_app.container is mock_container
                assert mock_app.state.graph_provider is mock_gp
                assert parse_pool._State.governor is not None
                # Started up: the heap built so far is left out of every later gen-2 collection.
                _no_heap_freeze.assert_called_once()

            mock_stop.assert_awaited_once()
            mock_container.config_service().close.assert_awaited()
            # A governor left behind makes the next submit in this process start a new pool.
            assert parse_pool._State.governor is None
            assert parse_pool._State.pool is None

    async def test_the_lifespan_claims_a_cell_publishes_its_stats_and_releases_it(self, tmp_path) -> None:
        """The product's own wiring, not a support app: claim at start, a stats file every tick, release at stop."""
        import json
        from pathlib import Path

        from app.capacity import cells
        from app.indexing_main import lifespan

        directory = tmp_path / "cells"
        mock_container = _make_container()
        mock_container._graph_provider = _make_graph_provider()
        mock_app = MagicMock()
        mock_app.state = MagicMock()
        with (
            patch("app.indexing_main.get_initialized_container", new_callable=AsyncMock, return_value=mock_container),
            patch("app.indexing_main.recover_in_progress_records", new_callable=AsyncMock),
            patch("app.indexing_main.start_kafka_consumers", new_callable=AsyncMock, return_value=[]),
            patch("app.indexing_main.stop_kafka_consumers", new_callable=AsyncMock),
            patch("app.indexing_main._indexing_worker_count", return_value=2),
            patch("app.indexing_main.cells_directory", return_value=directory),
        ):
            async with lifespan(mock_app):
                claim = mock_app.state.cell_claim
                assert claim is not None and claim.index == 0 and claim.directory == directory
                for _ in range(100):  # the first tick writes at once
                    if (directory / "0.json").exists():
                        break
                    await asyncio.sleep(0.05)
                body = json.loads((directory / "0.json").read_text())
                assert body["cell"] == 0 and body["pid"] == os.getpid() and "stats" in body
                assert cells.read_cells(Path(directory), 2).cells[0]["status"] == "healthy"
                task = mock_app.state.cell_task
            assert task.cancelled() or task.done()
            assert not cells._slot_held(directory, 0), "the claim was not released at shutdown"
        assert cells._PROCESS == []

    async def test_a_worker_that_finds_no_free_cell_retries_warns_once_and_keeps_trying(self, tmp_path) -> None:

        from app.capacity.cells import CLAIM_ATTEMPTS
        from app.indexing_main import _start_cell

        mock_container = _make_container()
        app = MagicMock()
        with (
            patch("app.indexing_main.container", mock_container),
            patch("app.indexing_main._indexing_worker_count", return_value=2),
            patch("app.indexing_main.cells_directory", return_value=tmp_path),
            patch("app.indexing_main.process_claim", return_value=None) as claim,
            patch("app.indexing_main.CLAIM_BACKOFF_S", 0.0),
            patch("app.indexing_main.spawn_detached") as spawn,
            patch("app.indexing_main._claim_and_publish", new=MagicMock()),
        ):
            await _start_cell(app, MagicMock())
        assert claim.call_count == CLAIM_ATTEMPTS
        assert app.state.cell_claim is None
        spawn.assert_called_once()  # the claim goes on in the background
        assert spawn.call_args.kwargs["name"] == "cell-claim"
        assert mock_container.logger().warning.call_count == 1

    async def test_a_replacement_worker_claims_the_index_the_old_worker_releases(self, tmp_path) -> None:
        """Every index is held at start-up (the worker being replaced still holds its own). The
        replacement must serve at once, then claim and publish when the old worker lets go."""
        import asyncio

        from app.capacity import cells
        from app.indexing_main import _start_cell, _stop_cell

        directory = tmp_path / "cells"
        old = cells.claim_cell(directory, 1)
        assert old is not None
        mock_container = _make_container()
        app = MagicMock()
        published = asyncio.Event()

        async def publish(claim, _governor) -> None:
            published.set()
            await asyncio.sleep(3600)

        with (
            patch("app.indexing_main.container", mock_container),
            patch("app.indexing_main.cells_directory", return_value=directory),
            patch("app.indexing_main.CLAIM_BACKOFF_S", 0.001),
            patch("app.indexing_main._CELL_CLAIM_RETRY_MAX_S", 0.01),
            patch("app.indexing_main._publish_cell_stats", new=publish),
            patch("app.indexing_main._indexing_worker_count", return_value=2),
            patch("app.indexing_main.adopt_claim") as adopt,
        ):
            # Two workers so that the claim path is taken; the directory is sized to the one index the old
            # worker holds, and the test releases it below.
            with patch("app.indexing_main.process_claim", wraps=lambda d, n: cells.process_claim(d, 1)):
                try:
                    await _start_cell(app, MagicMock())
                    assert app.state.cell_claim is None and app.state.cell_task is not None
                    assert not published.is_set()
                    old.release()
                    await asyncio.wait_for(published.wait(), 5)
                    assert app.state.cell_claim is not None and app.state.cell_claim.index == 0
                    adopt.assert_called_once_with(0)  # a late claim places the process on its node
                    _stop_cell(app)
                    assert not cells._slot_held(directory, 0), "the late claim was not released at shutdown"
                finally:  # on failure too: no task and no claim may outlive the test
                    _stop_cell(app)
                    task = app.state.cell_task
                    if isinstance(task, asyncio.Task):
                        await asyncio.gather(task, return_exceptions=True)
                    old.release()
                    cells._PROCESS.clear()

    async def test_no_sleep_follows_the_last_failed_attempt(self, tmp_path) -> None:
        from app.capacity.cells import CLAIM_ATTEMPTS
        from app.indexing_main import _start_cell

        app = MagicMock()
        with (
            patch("app.indexing_main.container", _make_container()),
            patch("app.indexing_main._indexing_worker_count", return_value=2),
            patch("app.indexing_main.cells_directory", return_value=tmp_path),
            patch("app.indexing_main.process_claim", return_value=None),
            patch("app.indexing_main.asyncio.sleep", new=AsyncMock()) as sleep,
            patch("app.indexing_main.spawn_detached") as spawn,  # the background claimant is not started here
            patch("app.indexing_main._claim_and_publish", new=MagicMock()),
        ):
            await _start_cell(app, MagicMock())
        assert sleep.await_count == CLAIM_ATTEMPTS - 1
        spawn.assert_called_once()

    async def test_an_unsafe_cells_directory_is_not_retried_and_logs_one_warning_naming_the_cause(self, tmp_path, caplog) -> None:
        import logging

        from app.capacity import cells
        from app.indexing_main import _start_cell

        directory = tmp_path / "cells"
        directory.mkdir()
        directory.chmod(0o777)
        cells._warned.clear()
        app = MagicMock()
        mock_container = _make_container()
        with (
            patch("app.indexing_main.container", mock_container),
            patch("app.indexing_main._indexing_worker_count", return_value=2),
            patch("app.indexing_main.cells_directory", return_value=directory),
            patch("app.indexing_main.asyncio.sleep", new=AsyncMock()) as sleep,
            caplog.at_level(logging.WARNING),
        ):
            await _start_cell(app, MagicMock())
        # Only the cell code's own records: caplog also holds whatever the process logs meanwhile (a collected task).
        warnings = [r.getMessage() for r in caplog.records if r.name == cells._log.name and r.levelno >= logging.WARNING]
        assert len(warnings) == 1 and "writable by others" in warnings[0], warnings
        assert mock_container.logger().warning.call_count == 0
        assert sleep.await_count == 0
        assert app.state.cell_claim is None and app.state.cell_task is None

    async def test_a_claim_that_fails_at_first_is_retried_and_published(self, tmp_path) -> None:
        from app.capacity.cells import claim_cell
        from app.indexing_main import _start_cell

        mock_container = _make_container()
        real = claim_cell(tmp_path / "cells", 2)
        outcomes = [None, None, real]
        app = MagicMock()
        with (
            patch("app.indexing_main.container", mock_container),
            patch("app.indexing_main._indexing_worker_count", return_value=2),
            patch("app.indexing_main.cells_directory", return_value=tmp_path / "cells"),
            patch("app.indexing_main.process_claim", side_effect=outcomes),
            patch("app.indexing_main.CLAIM_BACKOFF_S", 0.0),
            patch("app.indexing_main.spawn_detached") as spawn,
            patch("app.indexing_main._publish_cell_stats", new=MagicMock()),
        ):
            await _start_cell(app, MagicMock())
        assert app.state.cell_claim is real
        spawn.assert_called_once()
        assert mock_container.logger().warning.call_count == 0
        real.release()

    async def test_the_class_units_backfill_runs_on_the_record_consumers_loop_on_every_store(self) -> None:
        """It embeds through the consumers' VectorStore, whose clients belong to their loop, so it is
        scheduled there on ArangoDB too, not only on Neo4j."""
        from app.indexing_main import _all_org_ids, lifespan

        mock_container = _make_container()
        mock_container._graph_provider = _make_graph_provider()
        mock_app = MagicMock()
        mock_app.state = MagicMock()
        consumer_loop = MagicMock(name="record consumer loop")
        scheduled = []

        def schedule(coro: object, loop: object) -> MagicMock:
            scheduled.append((coro, loop))
            if hasattr(coro, "close"):
                coro.close()
            return MagicMock(done=MagicMock(return_value=True))

        backfill = MagicMock(return_value="class-units-run")
        with (
            patch("app.indexing_main.get_initialized_container", new_callable=AsyncMock, return_value=mock_container),
            patch("app.indexing_main.recover_in_progress_records", new_callable=AsyncMock),
            patch("app.indexing_main.start_kafka_consumers", new_callable=AsyncMock, return_value=[("record", MagicMock())]),
            patch("app.indexing_main.stop_kafka_consumers", new_callable=AsyncMock),
            patch("app.indexing_main.record_consumer_loop", return_value=consumer_loop),
            patch("app.indexing_main.asyncio.run_coroutine_threadsafe", side_effect=schedule),
            patch("app.indexing_main.asyncio.wrap_future", new_callable=AsyncMock),
            patch("app.indexing_main.run_class_units_backfill", backfill),
            patch.dict("os.environ", {"DATA_STORE": "arangodb"}),
        ):
            async with lifespan(mock_app):
                pass
        assert ("class-units-run", consumer_loop) in scheduled
        backfill.assert_called_once_with(mock_container, mock_container._graph_provider, _all_org_ids)

    async def test_graph_provider_fallback(self):
        """When _graph_provider is not set, it falls back to graph_provider()."""
        from app.indexing_main import lifespan

        mock_container = _make_container()
        mock_container._graph_provider = None
        mock_gp = _make_graph_provider()
        mock_container.graph_provider = AsyncMock(return_value=mock_gp)

        mock_app = MagicMock()
        mock_app.state = MagicMock()

        with (
            patch("app.indexing_main.get_initialized_container", new_callable=AsyncMock, return_value=mock_container),
            patch("app.indexing_main.recover_in_progress_records", new_callable=AsyncMock),
            patch("app.indexing_main.start_kafka_consumers", new_callable=AsyncMock, return_value=[]),
            patch("app.indexing_main.stop_kafka_consumers", new_callable=AsyncMock),
        ):
            async with lifespan(mock_app):
                assert mock_app.state.graph_provider is mock_gp

    async def test_recovery_failure_does_not_raise(self):
        """Recovery failure does not prevent startup."""
        from app.indexing_main import lifespan

        mock_container = _make_container()
        mock_container._graph_provider = _make_graph_provider()

        mock_app = MagicMock()
        mock_app.state = MagicMock()

        with (
            patch("app.indexing_main.get_initialized_container", new_callable=AsyncMock, return_value=mock_container),
            patch("app.indexing_main.recover_in_progress_records", new_callable=AsyncMock, side_effect=RuntimeError("recovery fail")),
            patch("app.indexing_main.start_kafka_consumers", new_callable=AsyncMock, return_value=[]),
            patch("app.indexing_main.stop_kafka_consumers", new_callable=AsyncMock),
        ):
            async with lifespan(mock_app):
                pass  # Should not raise

    async def test_kafka_consumer_failure_raises(self):
        """If Kafka consumers fail to start, the lifespan raises."""
        from app.indexing_main import lifespan

        mock_container = _make_container()
        mock_container._graph_provider = _make_graph_provider()

        mock_app = MagicMock()
        mock_app.state = MagicMock()

        with (
            patch("app.indexing_main.get_initialized_container", new_callable=AsyncMock, return_value=mock_container),
            patch("app.indexing_main.recover_in_progress_records", new_callable=AsyncMock),
            patch("app.indexing_main.start_kafka_consumers", new_callable=AsyncMock, side_effect=RuntimeError("kafka fail")),
        ):
            with pytest.raises(RuntimeError, match="kafka fail"):
                async with lifespan(mock_app):
                    pass

    async def test_shutdown_stop_consumers_error_caught(self):
        """Error stopping consumers during shutdown is caught."""
        from app.indexing_main import lifespan

        mock_container = _make_container()
        mock_container._graph_provider = _make_graph_provider()

        mock_app = MagicMock()
        mock_app.state = MagicMock()

        with (
            patch("app.indexing_main.get_initialized_container", new_callable=AsyncMock, return_value=mock_container),
            patch("app.indexing_main.recover_in_progress_records", new_callable=AsyncMock),
            patch("app.indexing_main.start_kafka_consumers", new_callable=AsyncMock, return_value=[]),
            patch("app.indexing_main.stop_kafka_consumers", new_callable=AsyncMock, side_effect=RuntimeError("stop fail")),
        ):
            async with lifespan(mock_app):
                pass  # Shutdown should not raise

    async def test_shutdown_config_service_close_error_caught(self):
        """Error closing config service during shutdown is caught."""
        from app.indexing_main import lifespan

        mock_container = _make_container()
        mock_container._graph_provider = _make_graph_provider()
        mock_container.config_service.return_value.close = AsyncMock(side_effect=RuntimeError("close fail"))

        mock_app = MagicMock()
        mock_app.state = MagicMock()

        with (
            patch("app.indexing_main.get_initialized_container", new_callable=AsyncMock, return_value=mock_container),
            patch("app.indexing_main.recover_in_progress_records", new_callable=AsyncMock),
            patch("app.indexing_main.start_kafka_consumers", new_callable=AsyncMock, return_value=[]),
            patch("app.indexing_main.stop_kafka_consumers", new_callable=AsyncMock),
        ):
            async with lifespan(mock_app):
                pass  # Shutdown should not raise


# ---------------------------------------------------------------------------
# health_check (indexing)
# ---------------------------------------------------------------------------
def _make_health_request(governor=None, pipeline_runtime=None):
    """Build a minimal mock Request exposing app.state.governor and
    app.state.pipeline_runtime, which health_check reads (see
    app/indexing_main.py's /health route)."""
    request = MagicMock()
    request.app.state = MagicMock()
    if governor is None:
        del request.app.state.governor
    else:
        request.app.state.governor = governor
    if pipeline_runtime is None:
        del request.app.state.pipeline_runtime
    else:
        request.app.state.pipeline_runtime = pipeline_runtime
    return request


class TestRedisEvictionPolicyWiring:
    """The start-up check reads the Redis the replay set uses, and /health reports what it found."""

    @pytest.fixture(autouse=True)
    def _reset(self) -> "Iterator[None]":
        from app.modules.indexing import replay_set

        replay_set._eviction_warning = None
        yield
        replay_set._eviction_warning = None

    @staticmethod
    def _redis(policy: str) -> MagicMock:
        redis = MagicMock()
        redis.info = AsyncMock(return_value={"maxmemory_policy": policy})
        redis.aclose = AsyncMock()
        return redis

    async def test_the_check_reads_the_config_services_redis_and_closes_it(self) -> None:
        from app.indexing_main import _check_redis_eviction_policy
        from app.modules.indexing import replay_set

        container = MagicMock()
        redis = self._redis("volatile-lru")
        with patch(
            "app.services.vector_db.rebuild_state.redis_from_config_service", AsyncMock(return_value=redis)
        ) as factory:
            await _check_redis_eviction_policy(container, MagicMock())

        factory.assert_awaited_once_with(container.config_service())
        redis.info.assert_awaited_once_with("memory")
        redis.aclose.assert_awaited_once()
        assert "volatile-lru" in (replay_set.eviction_policy_warning() or "")

    async def test_an_allkeys_policy_stops_the_start(self) -> None:
        from app.indexing_main import _check_redis_eviction_policy
        from app.modules.indexing.replay_set import UnsafeEvictionPolicyError

        redis = self._redis("allkeys-lru")
        with patch(
            "app.services.vector_db.rebuild_state.redis_from_config_service", AsyncMock(return_value=redis)
        ), pytest.raises(UnsafeEvictionPolicyError):
            await _check_redis_eviction_policy(MagicMock(), MagicMock())
        redis.aclose.assert_awaited_once()

    async def test_an_unreachable_redis_does_not_stop_the_start(self) -> None:
        from app.indexing_main import _check_redis_eviction_policy
        from app.modules.indexing import replay_set

        with patch(
            "app.services.vector_db.rebuild_state.redis_from_config_service", AsyncMock(side_effect=OSError("down"))
        ):
            await _check_redis_eviction_policy(MagicMock(), MagicMock())

        assert replay_set.eviction_policy_warning() is None

    async def test_health_reports_the_warning_only_when_there_is_one(self) -> None:
        import json

        from app.indexing_main import _check_redis_eviction_policy, health_check

        with patch("app.indexing_main.get_epoch_timestamp_in_ms", return_value=1):
            assert "redis" not in json.loads((await health_check(_make_health_request())).body)
            with patch(
                "app.services.vector_db.rebuild_state.redis_from_config_service",
                AsyncMock(return_value=self._redis("volatile-lru")),
            ):
                await _check_redis_eviction_policy(MagicMock(), MagicMock())
            body = json.loads((await health_check(_make_health_request())).body)

        assert "volatile-lru" in body["redis"]["evictionPolicyWarning"]


class TestIndexingHealthCheck:
    """Tests for health_check() endpoint."""

    async def test_health_check_success(self):
        """Health check returns healthy status."""
        from app.indexing_main import health_check

        with patch("app.indexing_main.get_epoch_timestamp_in_ms", return_value=1234567890):
            result = await health_check(_make_health_request())

        assert result.status_code == 200
        assert result.body is not None

    async def test_health_check_includes_timestamp(self):
        """Health check response includes timestamp."""
        import json

        from app.indexing_main import health_check

        with patch("app.indexing_main.get_epoch_timestamp_in_ms", return_value=1234567890):
            result = await health_check(_make_health_request())

        body = json.loads(result.body)
        assert body["status"] == "healthy"
        assert body["timestamp"] == 1234567890

    async def test_health_check_reports_graph_call_aggregates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """``graph_calls``: per statement count, percentiles and the server/pool/client split."""
        import json

        from app.indexing_main import health_check
        from app.utils import graph_call_metrics

        monkeypatch.setenv("GRAPH_CALL_METRICS", "on")      # whatever the developer's environment says
        graph_call_metrics.reset()
        with graph_call_metrics.graph_call("neo4j", "probe", name="health_probe") as call:
            call.note_server(3.0, 1.0)
        try:
            with patch("app.indexing_main.get_epoch_timestamp_in_ms", return_value=1234567890):
                result = await health_check(_make_health_request())
        finally:
            graph_call_metrics.reset()

        (row,) = json.loads(result.body)["graph_calls"]["statements"]
        assert row["statement"].endswith("#health_probe") and row["server_ms"] == 3.0 and row["pool_ms"] == 1.0
        assert {"p50_ms", "p95_ms", "p99_ms", "client_ms", "count"} <= set(row)

    async def test_health_check_includes_governor_stats(self):
        """When a governor is present on app.state, its stats are surfaced
        (see Phase 1/6 of the adaptive-concurrency plan)."""
        import json

        from app.indexing_main import health_check

        mock_governor = MagicMock()
        mock_governor.stats.return_value = {"ceilings": {"index": 5}}

        with patch("app.indexing_main.get_epoch_timestamp_in_ms", return_value=1234567890):
            result = await health_check(_make_health_request(governor=mock_governor))

        body = json.loads(result.body)
        assert body["resource_governor"] == {"ceilings": {"index": 5}}

    async def test_governor_stats_run_off_the_event_loop(self) -> None:
        """stats() can wait up to a second on the lane mutex; it must not hold the loop
        nor queue behind parse work on the default executor."""
        import threading

        from app.indexing_main import health_check

        seen: list[str] = []
        mock_governor = MagicMock()
        mock_governor.stats.side_effect = lambda: seen.append(threading.current_thread().name) or {}

        with patch("app.indexing_main.get_epoch_timestamp_in_ms", return_value=1234567890):
            await health_check(_make_health_request(governor=mock_governor))

        # Its own threads: the default executor also runs parse work.
        assert seen and seen[0].startswith("health-stats")

    @pytest.mark.parametrize("failure", [None, SystemExit("worker loop killed")])
    async def test_health_check_is_unhealthy_once_the_worker_loop_died(self, failure) -> None:
        """Its consumers stopped themselves, so the node no longer indexes and the probe must
        say so; it names the exception type but never echoes its text."""
        import json

        from app.indexing_main import health_check

        worker = MagicMock(spec=WorkerLoop)
        worker.failure = failure
        mock_container = MagicMock()
        mock_container.worker_loop = worker
        mock_container.kafka_consumers = []

        with (
            patch("app.indexing_main.container", mock_container),
            patch("app.indexing_main.get_epoch_timestamp_in_ms", return_value=1),
        ):
            result = await health_check(_make_health_request())

        body = json.loads(result.body)
        if failure is None:
            assert result.status_code == 200
            assert body["status"] == "healthy"
            assert "worker_loop_failure" not in body
        else:
            assert result.status_code == 503
            assert body["status"] == "unhealthy"
            assert body["worker_loop_failure"] == "SystemExit"
            assert "worker loop killed" not in bytes(result.body).decode()

    async def test_the_queue_lane_view_is_included_once_upkeep_has_run(self) -> None:
        import json

        from app.indexing_main import health_check
        from app.modules.indexing.lane_upkeep import LaneReport

        report = LaneReport(
            topic="record-events",
            updated_at_ms=5,
            lane_count=8,
            backlog_read=True,
            lanes=[{"lane": 0, "stream": "record-events.0"}],
        )
        with patch("app.indexing_main.last_lane_report", return_value=report):
            result = await health_check(_make_health_request())

        body = json.loads(result.body)
        assert body["lanes"]["laneCount"] == 8
        assert body["lanes"]["lanes"] == [{"lane": 0, "stream": "record-events.0"}]

    async def test_no_lane_view_before_upkeep_has_run(self) -> None:
        import json

        from app.indexing_main import health_check

        with patch("app.indexing_main.last_lane_report", return_value=None):
            result = await health_check(_make_health_request())

        assert "lanes" not in json.loads(result.body)

    async def test_stats_failures_are_not_echoed(self):
        """Still healthy; the exceptions go to the log and the payload says only that stats are unavailable."""
        import json

        from app.indexing_main import health_check

        governor_error = RuntimeError("SENTINEL /sys/fs/cgroup/memory.max")
        dispatch_error = RuntimeError("SENTINEL redis://:hunter2@10.0.0.5:6379")
        mock_governor = MagicMock()
        mock_governor.stats.side_effect = governor_error
        consumer = MagicMock()
        consumer.dispatch_stats.side_effect = dispatch_error
        consumer.admission_explain = None

        with patch("app.indexing_main.get_epoch_timestamp_in_ms", return_value=1234567890), patch(
            "app.indexing_main.container"
        ) as mock_container, patch("app.indexing_main.open_circuits", return_value=[]):
            mock_container.kafka_consumers = [("record", consumer)]
            result = await health_check(_make_health_request(governor=mock_governor))

        assert result.status_code == 200
        body = json.loads(result.body)
        # Slot stats are counters only, so nothing an exception says can reach them.
        assert all(isinstance(v, (int, float)) for v in body.pop("indexing_llm").values())
        assert set(body.pop("llm_gateway")) == {"limit", "in_use", "waiting", "providers"}
        assert set(body.pop("llm_wire_hooks")) == {"unhooked", "warning"}
        assert set(body.pop("graph_calls")) >= {"enabled", "calls", "statements", "background"}
        assert "SENTINEL" not in json.dumps(body.pop("spool"))
        assert body == {
            "status": "healthy",
            "timestamp": 1234567890,
            "resource_governor": {"error": "unavailable"},
            "dispatch": {"record": {"error": "unavailable"}},
            "openCircuits": [],
        }
        assert [c.args for c in mock_container.logger.return_value.warning.call_args_list] == [
            ("Resource governor stats failed: %s", error_text(governor_error)),
            ("Dispatch stats failed for %s: %s", "record", error_text(dispatch_error)),
        ]

    async def test_health_check_includes_pipeline_stages(self) -> None:
        """The stage runtime reports each stage's topic, limit and outcomes."""
        import json

        from app.indexing_main import health_check

        runtime = MagicMock()
        runtime.stats.return_value = {"publisher_bound": True, "stages": {"classify": {"topic": "pipeline.classify"}}}

        with patch("app.indexing_main.get_epoch_timestamp_in_ms", return_value=1234567890):
            result = await health_check(_make_health_request(pipeline_runtime=runtime))

        body = json.loads(result.body)
        assert body["stages"]["stages"]["classify"]["topic"] == "pipeline.classify"

    async def test_health_check_reports_the_llm_gateway(self) -> None:
        import json

        from app.indexing_main import health_check

        with patch("app.indexing_main.get_epoch_timestamp_in_ms", return_value=1234567890):
            result = await health_check(_make_health_request())

        gateway = json.loads(result.body)["llm_gateway"]
        assert gateway["limit"] >= 1 and gateway["in_use"] >= 0 and isinstance(gateway["providers"], dict)

    async def test_health_check_survives_a_failing_stage_report(self) -> None:
        import json

        from app.indexing_main import health_check

        runtime = MagicMock()
        runtime.stats.side_effect = RuntimeError("boom")

        with patch("app.indexing_main.get_epoch_timestamp_in_ms", return_value=1234567890):
            result = await health_check(_make_health_request(pipeline_runtime=runtime))

        assert result.status_code == 200
        assert json.loads(result.body)["stages"] == {"error": "unavailable"}

    async def test_health_check_general_exception(self):
        """Health check returns 500 when get_epoch_timestamp_in_ms raises on first call."""
        from app.indexing_main import health_check

        mock_ts = MagicMock(side_effect=[RuntimeError("timestamp error"), 9999999])
        with patch("app.indexing_main.get_epoch_timestamp_in_ms", mock_ts):
            result = await health_check(_make_health_request())

        assert result.status_code == 500

    async def test_health_check_exception_is_not_echoed(self):
        """The exception goes to the log; the unauthenticated caller gets fixed text."""
        import json

        from app.indexing_main import health_check

        mock_ts = MagicMock(side_effect=[RuntimeError("SENTINEL timestamp error"), 9999999])
        with patch("app.indexing_main.get_epoch_timestamp_in_ms", mock_ts), patch(
            "app.indexing_main.container"
        ) as mock_container:
            result = await health_check(_make_health_request())

        assert result.status_code == 500
        assert json.loads(result.body) == {
            "status": "unhealthy",
            "error": "Health check failed",
            "timestamp": 9999999,
        }
        mock_container.logger.return_value.exception.assert_called_once_with("Health check failed")


# ---------------------------------------------------------------------------
# lag monitor on the main loop; /health reports both loops
# ---------------------------------------------------------------------------
class TestMainLoopLagMonitor:
    """The governor, /health, broker I/O and (off Neo4j) the background loops run on the main loop, so it is watched
    like the worker loop, and /health reports both."""

    @staticmethod
    def _lifespan_patches(mock_container: MagicMock) -> "contextlib.ExitStack":
        stack = contextlib.ExitStack()
        stack.enter_context(patch("app.indexing_main.get_initialized_container", new_callable=AsyncMock, return_value=mock_container))
        stack.enter_context(patch("app.indexing_main.recover_in_progress_records", new_callable=AsyncMock))
        stack.enter_context(patch("app.indexing_main.start_kafka_consumers", new_callable=AsyncMock, return_value=[]))
        stack.enter_context(patch("app.indexing_main.stop_kafka_consumers", new_callable=AsyncMock))
        return stack

    @pytest.mark.parametrize("exit_with", [None, RuntimeError("serving failed"), asyncio.CancelledError()])
    async def test_the_lifespan_watches_the_main_loop_while_serving_and_always_stops(
        self, exit_with: BaseException | None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Registered for the running loop (so a vector call it held is excused), stopped however the lifespan exits."""
        from app.indexing_main import lifespan
        from app.modules.parsers import parse_pool
        from app.utils import loop_lag_monitor

        monkeypatch.delenv("INDEXING_LOOP_LAG_WARN_SECONDS", raising=False)
        # An exceptional exit skips the lifespan's shutdown, which is what clears the parse pool's governor.
        monkeypatch.setattr(parse_pool._State, "governor", parse_pool._State.governor)
        mock_container = _make_container()
        mock_container._graph_provider = _make_graph_provider()
        mock_app = MagicMock()
        mock_app.state = SimpleNamespace()
        seen: list[loop_lag_monitor.LoopLagMonitor] = []

        with self._lifespan_patches(mock_container), contextlib.suppress(RuntimeError, asyncio.CancelledError):
            async with lifespan(mock_app):
                monitor = loop_lag_monitor._monitors.get(threading.get_ident())
                assert isinstance(monitor, loop_lag_monitor.LoopLagMonitor)
                assert monitor.name == "indexing-main"
                assert monitor._loop is asyncio.get_running_loop()
                assert mock_app.state.main_loop_lag_monitor is monitor
                seen.append(monitor)
                task = monitor._task
                assert task is not None and not task.done()
                if exit_with is not None:
                    raise exit_with

        assert seen, "the lifespan never served"
        assert threading.get_ident() not in loop_lag_monitor._monitors
        assert seen[0]._stop.is_set()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        assert task.done()

    async def test_no_main_loop_monitor_when_the_lag_monitor_is_off(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Guard: INDEXING_LOOP_LAG_WARN_SECONDS=0 turns off both loops' monitors, and /health has no key for it."""
        import json

        from app.indexing_main import health_check, lifespan
        from app.utils import loop_lag_monitor

        monkeypatch.setenv("INDEXING_LOOP_LAG_WARN_SECONDS", "0")
        mock_container = _make_container()
        mock_container._graph_provider = _make_graph_provider()
        mock_app = MagicMock()
        mock_app.state = SimpleNamespace()

        with self._lifespan_patches(mock_container):
            async with lifespan(mock_app):
                assert threading.get_ident() not in loop_lag_monitor._monitors
                assert getattr(mock_app.state, "main_loop_lag_monitor", None) is None
                request = _make_health_request()
                request.app.state.main_loop_lag_monitor = getattr(mock_app.state, "main_loop_lag_monitor", None)
                with patch("app.indexing_main.container") as health_container:
                    health_container.kafka_consumers = []
                    body = json.loads((await health_check(request)).body)

        assert "main_loop_lag" not in body
        assert "worker_loop_lag" not in body

    async def test_health_reports_the_main_loop_lag(self) -> None:
        import json

        from app.indexing_main import health_check
        from app.utils.loop_lag_monitor import LoopLagMonitor

        monitor = LoopLagMonitor(MagicMock(), "indexing-main", clock=lambda: 100.0)
        monitor.observe(1.5)
        monitor.observe(0.2)
        request = _make_health_request()
        request.app.state.main_loop_lag_monitor = monitor
        with patch("app.indexing_main.container") as mock_container:
            mock_container.kafka_consumers = []
            body = json.loads((await health_check(request)).body)

        assert body["main_loop_lag"] == monitor.stats()
        assert body["main_loop_lag"]["max_lag_s"] == 1.5
        assert body["main_loop_lag"]["late_wakeups"] == 1

    async def test_health_reports_the_worker_loop_lag_on_the_postgres_broker(self) -> None:
        """PgMessagingConsumer exposes no monitor of its own; the shared worker loop has one, reported as the other
        brokers report it."""
        import json

        from app.indexing_main import health_check
        from app.services.messaging.postgres.consumer import PgMessagingConsumer
        from app.utils.loop_lag_monitor import LoopLagMonitor

        worker = WorkerLoop(MagicMock())
        worker.lag_monitor = LoopLagMonitor(MagicMock(), "indexing-worker", clock=lambda: 100.0)
        worker.lag_monitor.observe(2.0)
        consumer = MagicMock(spec=PgMessagingConsumer)
        assert not hasattr(consumer, "loop_lag_monitor")
        with patch("app.indexing_main.container") as mock_container:
            mock_container.kafka_consumers = [("record", consumer, None)]
            mock_container.worker_loop = worker
            body = json.loads((await health_check(_make_health_request())).body)

        assert body["worker_loop_lag"] == {"record": worker.lag_monitor.stats()}
        assert body["worker_loop_lag"]["record"]["max_lag_s"] == 2.0

    async def test_a_consumers_own_monitor_is_reported_under_its_name(self) -> None:
        """Guard: Kafka and Redis Streams consumers expose the loop's monitor themselves; the shape is unchanged."""
        import json

        from app.indexing_main import health_check
        from app.utils.loop_lag_monitor import LoopLagMonitor

        own = LoopLagMonitor(MagicMock(), "indexing-worker", clock=lambda: 100.0)
        own.observe(3.0)
        consumer = SimpleNamespace(loop_lag_monitor=own)
        worker = WorkerLoop(MagicMock())
        worker.lag_monitor = LoopLagMonitor(MagicMock(), "other", clock=lambda: 100.0)
        with patch("app.indexing_main.container") as mock_container:
            mock_container.kafka_consumers = [("record", consumer, None)]
            mock_container.worker_loop = worker
            body = json.loads((await health_check(_make_health_request())).body)

        assert body["worker_loop_lag"] == {"record": own.stats()}


# ---------------------------------------------------------------------------
# run
# ---------------------------------------------------------------------------
class TestRun:
    """Tests for run() function."""

    def test_run_default_args(self):
        """run() invokes uvicorn with default arguments."""
        from app.indexing_main import run

        with patch("app.indexing_main.uvicorn.run") as mock_uvicorn:
            run()

        mock_uvicorn.assert_called_once_with(
            "app.indexing_main:app",
            host="0.0.0.0",
            port=8091,
            log_level="info",
            access_log=False,
            reload=True,
            workers=1,
            timeout_worker_healthcheck=60,
        )

    def test_run_custom_args(self):
        """run() passes custom arguments to uvicorn."""
        from app.indexing_main import run

        with patch("app.indexing_main.uvicorn.run") as mock_uvicorn:
            run(host="127.0.0.1", port=9000, reload=False)

        mock_uvicorn.assert_called_once_with(
            "app.indexing_main:app",
            host="127.0.0.1",
            port=9000,
            log_level="info",
            access_log=False,
            reload=False,
            workers=1,
            timeout_worker_healthcheck=60,
        )


# ---------------------------------------------------------------------------
# Module-level code
# ---------------------------------------------------------------------------
class TestModuleLevelCode:
    """Tests for module-level attributes."""

    def test_the_request_line_sits_just_inside_the_request_context(self) -> None:
        from app.api.middlewares.request_context import RequestContextMiddleware
        from app.api.middlewares.request_log import RequestLogMiddleware
        from app.indexing_main import app

        classes = [m.cls for m in app.user_middleware]
        assert classes.index(RequestContextMiddleware) + 1 == classes.index(RequestLogMiddleware)

    def test_app_is_fastapi_instance(self):
        """The module-level app is a FastAPI instance."""
        from fastapi import FastAPI

        from app.indexing_main import app
        assert isinstance(app, FastAPI)

    def test_container_lock_is_asyncio_lock(self):
        """The module-level container_lock is an asyncio.Lock."""
        from app.indexing_main import container_lock
        assert isinstance(container_lock, asyncio.Lock)


# ---------------------------------------------------------------------------
# Additional tests to cover missing branches
# ---------------------------------------------------------------------------

class TestStartKafkaConsumersCleanupPath:
    """Cover the consumer cleanup loop (lines 291-296) which runs when
    consumers have been appended to the list before an error occurs."""

    async def test_cleanup_stops_appended_consumer_on_later_error(self):
        """Manually inject a consumer into the list, then force error in the cleanup path."""
        from app.indexing_main import start_kafka_consumers

        mock_container = _make_container()
        mock_consumer = MagicMock()
        mock_consumer.start = AsyncMock()
        mock_consumer.stop = AsyncMock()

        # We need the consumer to be appended (line 284) before an error.
        # In the current code, append happens after start() succeeds.
        # The error at line 288 catches and iterates consumers.
        # For a single-consumer flow, the error must happen after append but
        # before return. One way: make create_record_message_handler
        # succeed first (so start is called) but make start raise AFTER
        # consumers.append is reached.
        # Actually: record_kafka_consumer.start is at line 283, append at 284.
        # If start succeeds, append happens, then return at 287 is reached.
        # We need an error between 284 and 287 - there is none in the
        # normal flow. However, we can test the cleanup path by monkey-patching.

        # Approach: patch the consumers list to already contain an item,
        # then trigger the error. We'll make the consumer creation succeed
        # but message_handler fail, which happens before start/append.
        # So we need to inject directly.

        mock_gp = MagicMock()
        mock_gp.client = MagicMock()
        mock_container._graph_provider = mock_gp

        mock_worker_loop = MagicMock()
        mock_worker_loop.is_running.return_value = True

        mock_consumer.initialize = AsyncMock()
        mock_consumer.worker_loop = mock_worker_loop
        
        mock_producer = MagicMock()
        mock_producer.initialize = AsyncMock()
        mock_producer.cleanup = AsyncMock()

        # Make start succeed (line 283) so consumer is appended (line 284)
        # Then make the second handler call fail - but there's only one consumer.
        # We actually need to cause an error INSIDE the try block after append.
        # Since append is immediately followed by logger.info and then return,
        # we make logger.info raise.
        call_count = 0
        original_info = mock_container.logger().info

        def info_side_effect(msg, *args, **kwargs):
            nonlocal call_count
            call_count += 1
            if "Record message consumer started" in str(msg):
                raise RuntimeError("post-append error")
            return original_info(msg, *args, **kwargs)

        mock_container.logger().info = MagicMock(side_effect=info_side_effect)

        def discard_reconnect(coro, _loop):
            coro.close()
            future = asyncio.get_event_loop().create_future()
            future.set_result(None)
            return future

        with (
            patch("app.indexing_main.get_message_broker_type", return_value=MessageBrokerType.KAFKA),
            patch("app.indexing_main.MessagingUtils._get_redis_config", new_callable=AsyncMock, return_value=MagicMock()),
            patch("app.indexing_main.MessagingFactory.create_retry_manager", return_value=MagicMock(initialize=AsyncMock())),
            patch("app.indexing_main.MessagingUtils.create_producer_config_from_service", new_callable=AsyncMock, return_value={}),
            patch("app.indexing_main.MessagingFactory.create_producer", return_value=mock_producer),
            patch("app.indexing_main.MessagingUtils.create_record_consumer_config", new_callable=AsyncMock, return_value=RECORD_CONFIG),
            patch("app.indexing_main.KafkaUtils.create_record_message_handler", new_callable=AsyncMock, return_value=MagicMock()),
            patch("app.indexing_main.MessagingFactory.create_consumer", return_value=mock_consumer),
            patch("app.indexing_main.MessagingFactory.create_admin", return_value=MagicMock(ensure_topics_exist=AsyncMock())),
            patch("app.indexing_main.MessagingUtils.create_consumer_config", new_callable=AsyncMock, return_value={}),
            patch("app.indexing_main._start_record_title_consumer", new_callable=AsyncMock),
            patch.dict("os.environ", {"DATA_STORE": "neo4j"}),
            patch(
                "app.indexing_main.asyncio.run_coroutine_threadsafe",
                side_effect=discard_reconnect,
            ),
            patch("app.indexing_main.asyncio.wrap_future", new_callable=AsyncMock),
        ):
            with pytest.raises(RuntimeError, match="post-append error"):
                await start_kafka_consumers(mock_container)

        # Consumer should have been stopped during cleanup (lines 292-296)
        mock_consumer.stop.assert_awaited()


class TestRunWorkersWarning:
    """Cover the workers>1 + reload warning path (lines 424-430)."""

    def test_workers_gt_one_with_reload_warns(self):
        """When reload=True and workers>1, a RuntimeWarning is issued and workers resets to 1."""
        import warnings

        from app.indexing_main import run

        with (
            patch("app.indexing_main.uvicorn.run") as mock_uvicorn,
            patch.dict("os.environ", {"INDEXING_UVICORN_WORKERS": "4"}),
        ):
            with warnings.catch_warnings(record=True) as w:
                warnings.simplefilter("always")
                run(reload=True)

            # Check that the warning was issued
            runtime_warnings = [x for x in w if issubclass(x.category, RuntimeWarning)]
            assert len(runtime_warnings) >= 1
            assert "not compatible with reload=True" in str(runtime_warnings[0].message)

            # Workers should have been reset to 1
            mock_uvicorn.assert_called_once_with(
                "app.indexing_main:app",
                host="0.0.0.0",
                port=8091,
                log_level="info",
                access_log=False,
                reload=True,
                workers=1,
                timeout_worker_healthcheck=60,
            )

    def test_workers_gt_one_without_reload(self):
        """When reload=False and workers>1, no warning and workers is used as-is."""
        from app.indexing_main import run

        with (
            patch("app.indexing_main.uvicorn.run") as mock_uvicorn,
            patch.dict("os.environ", {"INDEXING_UVICORN_WORKERS": "4"}),
        ):
            run(reload=False)

        mock_uvicorn.assert_called_once_with(
            "app.indexing_main:app",
            host="0.0.0.0",
            port=8091,
            log_level="info",
            access_log=False,
            reload=False,
            workers=4,
            timeout_worker_healthcheck=60,
        )

    def test_workers_from_env_default(self):
        """When INDEXING_UVICORN_WORKERS env is not set, defaults to 1."""
        import os as _os

        from app.indexing_main import run

        env = _os.environ.copy()
        env.pop("INDEXING_UVICORN_WORKERS", None)

        with (
            patch("app.indexing_main.uvicorn.run") as mock_uvicorn,
            patch.dict("os.environ", env, clear=True),
        ):
            run(reload=False)

        mock_uvicorn.assert_called_once()
        assert mock_uvicorn.call_args.kwargs.get("workers", mock_uvicorn.call_args[1].get("workers")) == 1


class TestTheRecoveryPassWiresTheLostHandoffWalk:
    """the stranded sweep gets the stage ingress' own hand-off check, and losing the stage runtime is loud.
    it gets a time budget that is its share of the recovery interval, and a store for its place that is the cluster's
    key-value store."""

    @staticmethod
    async def _pass(monkeypatch, resolve, orgs=("org-1",)) -> tuple[list[dict[str, object]], MagicMock]:
        from app.indexing_main import recover_in_progress_records

        calls: list[dict[str, object]] = []

        async def fake_sweep(**kwargs) -> int:
            calls.append(kwargs)
            return 0

        monkeypatch.setattr("app.indexing_main._republish_stranded_records", fake_sweep)
        monkeypatch.setattr("app.indexing_main._resolve_pipeline_runtime", resolve)
        monkeypatch.setattr("app.indexing_main._all_org_ids", AsyncMock(return_value=list(orgs)))
        container = _make_container()
        logger = MagicMock()
        container.logger = MagicMock(return_value=logger)
        gp = _make_graph_provider()
        gp.get_nodes_by_filters = AsyncMock(return_value=[])
        await recover_in_progress_records(container, gp)
        return calls, logger

    async def test_the_sweep_is_given_the_ingress_check(self, monkeypatch) -> None:
        runtime = MagicMock()
        calls, _logger = await self._pass(monkeypatch, AsyncMock(return_value=runtime))
        assert calls[0]["handoff_lost"] == runtime.ingress.handoff_lost

    async def test_a_stage_runtime_that_cannot_be_resolved_is_a_warning(self, monkeypatch) -> None:
        calls, logger = await self._pass(monkeypatch, AsyncMock(side_effect=RuntimeError("no runtime")))
        assert calls[0]["handoff_lost"] is None
        assert any("lost-hand-off walk" in str(c.args[0]) for c in logger.warning.call_args_list)

    async def test_the_walk_gets_the_whole_share_of_the_interval(self, monkeypatch) -> None:
        from app.indexing_main import (
            HANDOFF_WALK_SHARE,
            ConfigWalkStore,
            messaging_env,
        )

        calls, _logger = await self._pass(monkeypatch, AsyncMock(return_value=MagicMock()))
        interval = max(1.0, messaging_env.stale_recovery_interval_seconds)
        assert [c["org_id"] for c in calls] == ["org-1"]
        assert calls[0]["handoff_budget_seconds"] == pytest.approx(interval * HANDOFF_WALK_SHARE)
        assert "handoff_pass" not in calls[0]
        assert isinstance(calls[0]["handoff_walk_store"], ConfigWalkStore)


class TestRecoverInProgressRecordsAdditional:
    """Additional tests targeting the inner branch at line 136->145
    (record_id None check when connector is inactive)."""

    async def test_inactive_connector_record_id_none(self):
        """When connector is inactive and record has _key=None, update_node is skipped (line 136->145)."""
        from app.indexing_main import recover_in_progress_records

        mock_container = _make_container()
        gp = _make_graph_provider()

        # Record with _key=None
        in_progress = [{
            "_key": None,
            "recordName": "test.pdf",
            "connectorId": "c1",
            "origin": "CONNECTOR",
        }]
        gp.get_nodes_by_filters = AsyncMock(return_value=in_progress)
        gp.get_document = AsyncMock(return_value={"isActive": False})

        await recover_in_progress_records(mock_container, gp)

        # update_node should NOT be called because record_id is None
        gp.update_node.assert_not_awaited()
        producer = mock_container.kafka_consumers[0][2]
        producer.send_event.assert_not_awaited()


# ---------------------------------------------------------------------------
# Queued/stranded records on disabled connectors
# ---------------------------------------------------------------------------


def _sweep_graph(pages, active_ids):
    """Graph stub paging by indexingStatus, with a fixed set of live connectors.

    The pagination signature is spelled out rather than absorbed by **kwargs so a
    caller using the wrong keyword fails here. AsyncMock accepts anything, which
    is how `offset=` shipped against providers whose parameter is `skip=`.
    """
    graph = AsyncMock()

    async def _paged(
        collection,
        skip=0,
        limit=50,
        filters=None,
        sort_field=None,
        transaction=None,
        raise_on_error=False,
        after_key=None,
        return_fields=None,
    ):
        if skip:
            return []
        rows = pages.get((filters or {}).get("indexingStatus"), [])
        connector = (filters or {}).get("connectorId")
        rows = [r for r in rows if connector is None or r.get("connectorId") == connector]
        return sorted((r for r in rows if not after_key or r["_key"] > after_key), key=lambda r: r["_key"])[:limit]

    graph.get_documents_paginated = AsyncMock(side_effect=_paged)

    # The stranded sweep's keyset read: the org's waiting records of one connector in key order after the cursor. The signature is spelled out so a
    # caller that pages by offset, or without the connector, fails here.
    async def _waiting(org_id, connector_id, status, after_key, limit, count_foreign=True) -> list[dict]:
        rows = [r for r in pages.get(status, []) if r.get("connectorId") == connector_id and (not after_key or r["_key"] > after_key)]
        return sorted(rows, key=lambda r: r["_key"])[:limit]

    graph.get_waiting_record_page = AsyncMock(side_effect=_waiting)

    async def _split(org_id, kind, status, connector_id, bound, after, limit):
        from tests.support.waiting_split_reference import split_page

        return split_page([{**r, "orgId": r.get("orgId", org_id)} for r in pages.get(status, [])], org_id, kind, status, connector_id, bound, after, limit)

    graph.get_waiting_split_page = AsyncMock(side_effect=_split)
    connectors = sorted({r["connectorId"] for rows in pages.values() for r in rows if r.get("connectorId")} | set(active_ids))
    graph.get_org_apps = AsyncMock(return_value=[{"_key": c} for c in connectors])
    graph.get_document = AsyncMock(
        side_effect=lambda key, collection, **_kwargs: {"isActive": key in active_ids}
    )
    graph.update_node = AsyncMock()
    # The claim is a compare-and-set on the row the scan read; tests that look at the claim look at ``update_node`` (its fields).

    async def _claim(key, collection, updates, expected, *_a, **_k) -> bool:
        return await graph.update_node(key, collection, updates)

    graph.update_node_fields_if_match = AsyncMock(side_effect=_claim)
    return graph


class TestSweepStrandedRecordsOnInactiveConnectors:
    @pytest.mark.asyncio
    async def test_a_connector_that_cannot_be_read_is_not_treated_as_deleted(self):
        """The sweep parks records as AUTO_INDEX_OFF, which nothing undoes.

        A deleted connector and an unreadable graph used to give the same
        answer, so a graph restart could park healthy records permanently --
        under a status that reads as somebody's deliberate setting rather than
        a failure, so nobody would go looking.
        """
        from app.indexing_main import _sweep_queued_records_for_inactive_connectors

        graph = _sweep_graph(
            {ProgressStatus.QUEUED.value: [{"_key": "r1", "connectorId": "live", "origin": "CONNECTOR"}]},
            active_ids=set(),
        )
        async def unreadable_graph(*_args, raise_on_error: bool = False, **_kwargs):
            # What the providers do: swallow and answer None unless asked not
            # to. A double that raised either way would pass whether or not the
            # sweep asks for the truth, which is the whole change.
            if raise_on_error:
                raise RuntimeError("graph is restarting")
            return None

        graph.get_document = AsyncMock(side_effect=unreadable_graph)

        swept = await _sweep_queued_records_for_inactive_connectors(
            graph_provider=graph, logger=MagicMock(), page_size=100,
            org_id="org-1",
        )

        assert swept == 0
        graph.update_node.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_unreadable_connector_is_asked_about_once_per_pass(self):
        """Not once per record.

        On Neo4j a restart surfaces only after the 30s connection-acquisition
        timeout, so re-asking for each of a hundred records on a page would hold
        recovery for the best part of an hour and keep hammering the database
        that is trying to come back. The verdict is remembered for the pass and
        rebuilt on the next tick.
        """
        from app.indexing_main import _sweep_queued_records_for_inactive_connectors

        graph = _sweep_graph(
            {
                ProgressStatus.QUEUED.value: [
                    {"_key": f"r{n}", "connectorId": "live", "origin": "CONNECTOR"}
                    for n in range(5)
                ]
            },
            active_ids=set(),
        )

        async def unreadable_graph(*_args, raise_on_error: bool = False, **_kwargs):
            if raise_on_error:
                raise RuntimeError("graph is restarting")
            return None

        graph.get_document = AsyncMock(side_effect=unreadable_graph)

        swept = await _sweep_queued_records_for_inactive_connectors(
            graph_provider=graph, logger=MagicMock(), page_size=100,
            org_id="org-1",
        )

        assert swept == 0
        assert graph.get_document.await_count == 1, (
            "the connector was read once per record rather than once per pass"
        )

    @pytest.mark.asyncio
    async def test_queued_records_on_disabled_connector_are_moved(self):
        """QUEUED rows are invisible to the main stale scan.

        It filters on IN_PROGRESS, and a QUEUED row has no processingStartedAt
        to age out, so without this sweep they sit in QUEUED for ever.
        """
        from app.indexing_main import _sweep_queued_records_for_inactive_connectors

        graph = _sweep_graph(
            {
                ProgressStatus.QUEUED.value: [
                    {"_key": "q1", "connectorId": "dead", "origin": "CONNECTOR"}
                ]
            },
            active_ids=set(),
        )

        swept = await _sweep_queued_records_for_inactive_connectors(
            graph_provider=graph, logger=MagicMock(), page_size=100,
            org_id="org-1",
        )

        assert swept == 1
        key, collection, fields = graph.update_node.await_args.args
        assert key == "q1"
        assert collection == CollectionNames.RECORDS.value
        assert fields["indexingStatus"] == ProgressStatus.AUTO_INDEX_OFF.value
        assert fields["processingStartedAt"] is None

    @pytest.mark.asyncio
    async def test_live_connector_records_are_left_alone(self):
        """A queued row on a live connector may still have a message in the
        broker; re-marking it would fight the pipeline."""
        from app.indexing_main import _sweep_queued_records_for_inactive_connectors

        graph = _sweep_graph(
            {
                ProgressStatus.QUEUED.value: [
                    {"_key": "q1", "connectorId": "live", "origin": "CONNECTOR"}
                ]
            },
            active_ids={"live"},
        )

        swept = await _sweep_queued_records_for_inactive_connectors(
            graph_provider=graph, logger=MagicMock(), page_size=100,
            org_id="org-1",
        )

        assert swept == 0
        graph.update_node.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_recently_started_in_progress_is_not_yanked(self):
        """A row inside the lease window may still be owned by a worker."""
        from app.indexing_main import _sweep_queued_records_for_inactive_connectors

        future_ms = 9_999_999_999_999
        graph = _sweep_graph(
            {
                ProgressStatus.IN_PROGRESS.value: [
                    {
                        "_key": "p1",
                        "connectorId": "dead",
                        "origin": "CONNECTOR",
                        "processingStartedAt": future_ms,
                    }
                ]
            },
            active_ids=set(),
        )

        swept = await _sweep_queued_records_for_inactive_connectors(
            graph_provider=graph, logger=MagicMock(), page_size=100,
            org_id="org-1",
        )

        assert swept == 0
        graph.update_node.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_aged_in_progress_on_dead_connector_is_moved(self):
        """Past the lease window nothing in flight can succeed: the connector is
        already out of connectors_map, so waiting the full ~32 min stale window
        just leaves it looking stuck."""
        from app.indexing_main import _sweep_queued_records_for_inactive_connectors

        graph = _sweep_graph(
            {
                ProgressStatus.IN_PROGRESS.value: [
                    {
                        "_key": "p1",
                        "connectorId": "dead",
                        "origin": "CONNECTOR",
                        "processingStartedAt": 1,
                    }
                ]
            },
            active_ids=set(),
        )

        swept = await _sweep_queued_records_for_inactive_connectors(
            graph_provider=graph, logger=MagicMock(), page_size=100,
            org_id="org-1",
        )

        assert swept == 1

    @pytest.mark.asyncio
    async def test_missing_connector_instance_counts_as_inactive(self):
        from app.indexing_main import _sweep_queued_records_for_inactive_connectors

        graph = _sweep_graph(
            {
                ProgressStatus.QUEUED.value: [
                    {"_key": "q1", "connectorId": "gone", "origin": "CONNECTOR"}
                ]
            },
            active_ids=set(),
        )
        graph.get_document = AsyncMock(return_value=None)

        swept = await _sweep_queued_records_for_inactive_connectors(
            graph_provider=graph, logger=MagicMock(), page_size=100,
            org_id="org-1",
        )

        assert swept == 1

    @pytest.mark.asyncio
    async def test_non_connector_records_are_ignored(self):
        """KB/upload records have no connector to be disabled."""
        from app.indexing_main import _sweep_queued_records_for_inactive_connectors

        graph = _sweep_graph(
            {
                ProgressStatus.QUEUED.value: [
                    {"_key": "kb1", "connectorId": "kb-1", "origin": "UPLOAD"}
                ]
            },
            active_ids=set(),
        )

        swept = await _sweep_queued_records_for_inactive_connectors(
            graph_provider=graph, logger=MagicMock(), page_size=100,
            org_id="org-1",
        )

        assert swept == 0
        graph.update_node.assert_not_awaited()


# ---------------------------------------------------------------------------
# Orphaned virtual-record mappings
# ---------------------------------------------------------------------------


def _orphan_graph(mappings, records_by_vrid, trashed_by_vrid=None):
    """Graph stub paging virtualRecordToDocIdMapping.

    Signature spelled out for the same reason as _sweep_graph: AsyncMock would
    happily accept a misspelled pagination keyword.
    """
    graph = AsyncMock()
    state = {"rows": [{"orgId": "o1", **row} for row in mappings]}  # a mapping row names its org

    async def _paged(
        collection,
        skip=0,
        limit=50,
        filters=None,
        sort_field=None,
        transaction=None,
        raise_on_error=False,
    ):
        return state["rows"][skip : skip + limit]

    graph.get_documents_paginated = AsyncMock(side_effect=_paged)

    # The keyset read of the mapping walks: rows after the cursor key, in the providers' order, which compares `_key` as a string
    # (vr1 < vr10 < vr2), as the stores' `_key > @after SORT _key` does.
    async def _mappings_page(org_id, after_key, limit) -> list[dict]:
        rows = sorted(state["rows"], key=lambda row: row["_key"])
        return [row for row in rows if after_key is None or row["_key"] > after_key][:limit]

    graph.get_virtual_record_mappings_page = AsyncMock(side_effect=_mappings_page)

    async def _in_use(vrids, *, visibility=RecordVisibility.LIVE, transaction=None):
        # As the providers answer: LIVE and DELETED are separate sets, and a
        # failure raises rather than answering empty.
        held = (trashed_by_vrid or {}) if visibility is RecordVisibility.DELETED else records_by_vrid
        assert visibility in (RecordVisibility.LIVE, RecordVisibility.DELETED)
        return {vrid for vrid in vrids if held.get(vrid)}

    graph.get_virtual_record_ids_in_use = AsyncMock(side_effect=_in_use)
    # One read per page: a per-VRID read here is the N+1 the sweep left behind.
    graph.get_records_by_virtual_record_id = AsyncMock(
        side_effect=AssertionError("the sweep reads a page of VRIDs at once")
    )
    return graph


def _scanned_vrids(graph) -> list[str]:
    return [
        vrid
        for c in graph.get_virtual_record_ids_in_use.await_args_list
        if c.kwargs.get("visibility", RecordVisibility.LIVE) is RecordVisibility.LIVE
        for vrid in c.args[0]
    ]


class TestSweepOrphanedVirtualRecordMappings:
    @pytest.fixture(autouse=True)
    def _reset_cursor(self):
        """The scan cursor is module state that persists across ticks."""
        import app.indexing_main as m

        m._orphan_sweep_cursor = {}
        yield
        m._orphan_sweep_cursor = {}

    @pytest.mark.asyncio
    async def test_rows_left_by_an_incomplete_drop_are_reclaimed(self):
        """The backstop `purge_connector` relies on when its scan is bounded.

        A drop whose VRID scan hit the point cap forgets only the ids it read,
        leaving the rest of the mapping rows behind. Those are not stranded:
        this sweep enumerates the mapping collection itself, so it never needs
        the dropped collection to find them — which is why the drop proceeds
        rather than refusing and leaving the whole collection in place.
        """
        from app.indexing_main import _sweep_orphaned_virtual_record_mappings

        # The connector's records went with it, so nothing references these.
        unscanned = [{"_key": "vr-beyond-the-cap-1"}, {"_key": "vr-beyond-the-cap-2"}]
        graph = _orphan_graph(unscanned, records_by_vrid={})
        pipeline = AsyncMock()
        pipeline.rewrite_or_delete_vector_membership = AsyncMock(return_value="deleted")

        swept = await _sweep_orphaned_virtual_record_mappings(
            graph_provider=graph,
            pipeline=pipeline,
            logger=MagicMock(),
            page_size=100,
            org_id="org-1",
        )

        assert swept == 2
        assert [
            c.args[0] for c in pipeline.rewrite_or_delete_vector_membership.await_args_list
        ] == ["vr-beyond-the-cap-1", "vr-beyond-the-cap-2"]

    @pytest.mark.asyncio
    async def test_content_held_by_a_trashed_record_is_left_for_the_purge(self) -> None:
        """Its vectors went at soft delete; releasing the mapping row here would
        also remove the stored content of a record that can still be restored."""
        from app.indexing_main import _sweep_orphaned_virtual_record_mappings

        graph = _orphan_graph(
            [{"_key": "vr-trashed"}, {"_key": "vr-abandoned"}],
            records_by_vrid={},
            trashed_by_vrid={"vr-trashed": ["rec-in-trash"]},
        )
        pipeline = AsyncMock()
        pipeline.rewrite_or_delete_vector_membership = AsyncMock(return_value="deleted")

        swept = await _sweep_orphaned_virtual_record_mappings(
            graph_provider=graph, pipeline=pipeline, logger=MagicMock(), page_size=100,
            org_id="org-1",
        )

        assert swept == 1
        pipeline.rewrite_or_delete_vector_membership.assert_awaited_once_with("vr-abandoned")

    @pytest.mark.asyncio
    async def test_vrid_with_no_records_is_cleaned_up(self):
        """The abandoned side of an N:1 split.

        The record is repointed at the new VRID before the old one is cleaned
        up, so a failed cleanup leaves vectors no record can reach — and the
        membership backfill walks records, so it cannot reach them either.
        """
        from app.indexing_main import _sweep_orphaned_virtual_record_mappings

        graph = _orphan_graph([{"_key": "vr-abandoned"}], records_by_vrid={})
        pipeline = AsyncMock()
        pipeline.rewrite_or_delete_vector_membership = AsyncMock(return_value="deleted")

        swept = await _sweep_orphaned_virtual_record_mappings(
            graph_provider=graph,
            pipeline=pipeline,
            logger=MagicMock(),
            page_size=100,
            org_id="org-1",
        )

        assert swept == 1
        pipeline.rewrite_or_delete_vector_membership.assert_awaited_once_with(
            "vr-abandoned"
        )

    @pytest.mark.asyncio
    async def test_vrid_still_referenced_is_never_touched(self):
        """Deleting a live VRID's points would silently drop it from search."""
        from app.indexing_main import _sweep_orphaned_virtual_record_mappings

        graph = _orphan_graph(
            [{"_key": "vr-live"}], records_by_vrid={"vr-live": [{"_key": "r1"}]}
        )
        pipeline = AsyncMock()

        swept = await _sweep_orphaned_virtual_record_mappings(
            graph_provider=graph,
            pipeline=pipeline,
            logger=MagicMock(),
            page_size=100,
            org_id="org-1",
        )

        assert swept == 0
        pipeline.rewrite_or_delete_vector_membership.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_one_failed_cleanup_does_not_abort_the_rest(self):
        from app.indexing_main import _sweep_orphaned_virtual_record_mappings

        graph = _orphan_graph(
            [{"_key": "vr-bad"}, {"_key": "vr-good"}], records_by_vrid={}
        )
        pipeline = AsyncMock()

        async def _cleanup(vrid):
            if vrid == "vr-bad":
                raise RuntimeError("qdrant down")
            return "deleted"

        pipeline.rewrite_or_delete_vector_membership = AsyncMock(side_effect=_cleanup)

        swept = await _sweep_orphaned_virtual_record_mappings(
            graph_provider=graph,
            pipeline=pipeline,
            logger=MagicMock(),
            page_size=100,
            org_id="org-1",
        )

        assert swept == 1
        assert pipeline.rewrite_or_delete_vector_membership.await_count == 2

    @pytest.mark.asyncio
    async def test_scan_is_bounded_and_resumes_where_it_stopped(self):
        """A full scan per tick would be a standing N+1 for a rare payoff.

        Each tick walks a bounded slice; the next one picks up the cursor rather
        than re-walking the head of the collection for ever.
        """
        import app.indexing_main as m

        rows = [{"_key": f"vr{i}"} for i in range(40)]
        graph = _orphan_graph(rows, records_by_vrid={r["_key"]: [{}] for r in rows})
        pipeline = AsyncMock()

        await m._sweep_orphaned_virtual_record_mappings(
            graph_provider=graph, pipeline=pipeline, logger=MagicMock(), page_size=5,
            org_id="org-1",
        )

        scanned = m.ORPHAN_SCAN_MAX_PAGES_PER_TICK * 5
        in_key_order = sorted(r["_key"] for r in rows)       # the stores compare `_key` as a string: vr1, vr10, ..., vr2
        assert _scanned_vrids(graph) == in_key_order[:scanned]
        assert graph.get_virtual_record_ids_in_use.await_count == m.ORPHAN_SCAN_MAX_PAGES_PER_TICK
        assert m._orphan_sweep_cursor == {"org-1": in_key_order[scanned - 1]}      # the key the walk stopped after, not a count

        graph.get_virtual_record_ids_in_use.reset_mock()
        await m._sweep_orphaned_virtual_record_mappings(
            graph_provider=graph, pipeline=pipeline, logger=MagicMock(), page_size=5,
            org_id="org-1",
        )

        assert _scanned_vrids(graph)[0] == in_key_order[scanned]

    @pytest.mark.asyncio
    async def test_a_page_is_checked_in_one_read_per_visibility(self) -> None:
        """One graph read per page for live holders and one for trashed ones,
        whatever the page size: on Neo4j each read is a millisecond of the
        indexing loop, and a per-mapping read cost a full page of them."""
        from app.indexing_main import _sweep_orphaned_virtual_record_mappings

        rows = [{"_key": f"vr{i}"} for i in range(50)]
        graph = _orphan_graph(
            rows,
            records_by_vrid={f"vr{i}": ["r"] for i in range(0, 50, 2)},
            trashed_by_vrid={"vr1": ["in-trash"]},
        )
        pipeline = AsyncMock()
        pipeline.rewrite_or_delete_vector_membership = AsyncMock(return_value="deleted")

        swept = await _sweep_orphaned_virtual_record_mappings(
            graph_provider=graph, pipeline=pipeline, logger=MagicMock(), page_size=100,
            org_id="org-1",
        )

        assert graph.get_virtual_record_ids_in_use.await_count == 2
        live_call, trash_call = graph.get_virtual_record_ids_in_use.await_args_list
        assert live_call.args[0] == sorted(r["_key"] for r in rows)        # in the stores' string order of `_key`
        assert trash_call.args[0] == sorted(f"vr{i}" for i in range(1, 50, 2))
        assert trash_call.kwargs["visibility"] is RecordVisibility.DELETED
        assert swept == 24
        cleaned = [c.args[0] for c in pipeline.rewrite_or_delete_vector_membership.await_args_list]
        assert cleaned == sorted(f"vr{i}" for i in range(3, 50, 2))

    @pytest.mark.asyncio
    async def test_a_failed_read_cleans_up_nothing(self) -> None:
        """An unanswered read is not "nothing references these"."""
        from app.indexing_main import _sweep_orphaned_virtual_record_mappings

        graph = _orphan_graph([{"_key": "vr-a"}, {"_key": "vr-b"}], records_by_vrid={})
        graph.get_virtual_record_ids_in_use = AsyncMock(side_effect=RuntimeError("neo4j down"))
        pipeline = AsyncMock()

        swept = await _sweep_orphaned_virtual_record_mappings(
            graph_provider=graph, pipeline=pipeline, logger=MagicMock(), page_size=100,
            org_id="org-1",
        )

        assert swept == 0
        pipeline.rewrite_or_delete_vector_membership.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_cursor_wraps_at_the_end_of_the_collection(self):
        """Without the wrap the sweep would stick past the tail and never
        revisit rows that became orphans in the meantime."""
        import app.indexing_main as m

        rows = [{"_key": "vr-live"}]
        graph = _orphan_graph(rows, records_by_vrid={"vr-live": [{}]})

        await m._sweep_orphaned_virtual_record_mappings(
            graph_provider=graph, pipeline=AsyncMock(), logger=MagicMock(), page_size=5,
            org_id="org-1",
        )

        assert m._orphan_sweep_cursor == {"org-1": ""}


class TestOrphanSweepWhileAnotherOrgHoldsTheVrid:
    """The real orphan path on the in-memory store, which answers the hold check the way
    the scroll does on Qdrant, OpenSearch and Redis: the swept org's records and points
    are gone, another org still has points on the same virtual record."""

    @pytest.fixture
    def world(self, monkeypatch) -> dict:
        import app.indexing_main as m
        from app.services.vector_db import membership
        from app.services.vector_db.collection_locator import StaticCollectionLocator
        from app.services.vector_db.models import VectorPoint
        from tests.support.in_memory_vector_db import InMemoryVectorDBService

        monkeypatch.setattr(membership, "EMPTY_CONFIRM_DELAY_SECONDS", 0)
        monkeypatch.setattr(membership, "_shared_row_kept", set())
        monkeypatch.setattr(m, "_orphan_sweep_cursor", {})
        monkeypatch.setattr(m, "_orphan_kept_until", {}, raising=False)

        vdb = InMemoryVectorDBService()
        vdb.collections["records"] = {
            "b-1": VectorPoint(
                id="b-1", dense_vector=[1.0],
                payload={"metadata": {"orgId": "org-b", "virtualRecordId": "vr-shared"}},
            )
        }
        deletes: list[str] = []
        delete_points = vdb.delete_points

        async def _spy_delete(**kwargs) -> None:
            deletes.append(kwargs["collection_name"])
            await delete_points(**kwargs)

        vdb.delete_points = _spy_delete

        graph = _orphan_graph([], records_by_vrid={})
        rows = [{"_key": "vr-shared", "orgId": "o1"}]

        async def _page(org_id, after_key, limit) -> list[dict]:
            # Each org reads only its own mapping rows, as on PostgreSQL where every org has its own row.
            return [r for r in rows if r["orgId"] == org_id and r["_key"] > (after_key or "")][:limit]

        graph.get_virtual_record_mappings_page = AsyncMock(side_effect=_page)
        graph.get_records_by_virtual_record_id = AsyncMock(return_value=[])
        released: list[str] = []

        async def _release(vrids) -> None:
            released.extend(vrids)

        async def _cleanup(vrid) -> str:
            return await membership.rewrite_or_delete_virtual_record(
                vdb, StaticCollectionLocator(["records"]), graph, vrid, MagicMock(),
                release_mapping=_release,
            )

        pipeline = MagicMock()
        pipeline.rewrite_or_delete_vector_membership = AsyncMock(side_effect=_cleanup)

        async def sweep(org_id: str = "o1") -> int:
            return await m._sweep_orphaned_virtual_record_mappings(
                graph_provider=graph, pipeline=pipeline, logger=MagicMock(), page_size=100,
                org_id=org_id,
            )

        return {"vdb": vdb, "deletes": deletes, "released": released, "sweep": sweep, "rows": rows}

    @pytest.mark.asyncio
    async def test_a_held_vrid_is_not_counted_and_not_redone_every_tick(self, world) -> None:
        first = await world["sweep"]()
        second = await world["sweep"]()

        assert (first, second) == (0, 0), "a kept mapping is not a cleaned-up orphan"
        assert world["deletes"] == ["records"], "the second tick repeated the delete"
        assert world["released"] == []
        assert "b-1" in world["vdb"].collections["records"]

    @pytest.mark.asyncio
    async def test_the_mapping_is_released_once_the_other_org_lets_go(self, world, monkeypatch) -> None:
        import time

        import app.indexing_main as m

        class _Clock:
            """The sweep's clock only; the event loop keeps the real one."""

            now = 1000.0

            def monotonic(self) -> float:
                return self.now

            def __getattr__(self, name: str):  # noqa: ANN204 - the rest of the time module
                return getattr(time, name)

        clock = _Clock()
        monkeypatch.setattr(m, "time", clock)

        assert await world["sweep"]() == 0
        del world["vdb"].collections["records"]["b-1"]

        clock.now = 1000.0 + 3600 - 0.001
        assert await world["sweep"]() == 0, "inside the hour's back-off the row is not rechecked"
        assert world["released"] == []

        clock.now = 1000.0 + 3600
        assert await world["sweep"]() == 1
        assert world["released"] == ["vr-shared"]
        assert m._orphan_kept_until == {}

    @pytest.mark.asyncio
    async def test_one_orgs_kept_row_does_not_hold_back_another_orgs_row(self, world) -> None:
        """Two orgs each have their own mapping row for the same id, and a third org still holds points."""
        from app.services.vector_db.models import VectorPoint

        world["rows"].append({"_key": "vr-shared", "orgId": "o2"})
        for org in ("o1", "o2"):
            world["vdb"].collections["records"][f"{org}-1"] = VectorPoint(
                id=f"{org}-1", dense_vector=[1.0],
                payload={"metadata": {"orgId": org, "virtualRecordId": "vr-shared"}},
            )

        assert await world["sweep"]("o1") == 0
        assert await world["sweep"]("o2") == 0

        assert set(world["vdb"].collections["records"]) == {"b-1"}, "o2's points stayed behind o1's back-off"
        assert world["deletes"] == ["records", "records"]
        assert world["released"] == []


# ===================================================================
# _republish_stranded_records
# ===================================================================


def _stranded_env(after_seconds=3600.0):
    """Set the sweep's threshold; 0 disables it entirely (default is 3600).

    Patches the environment rather than the property because messaging_env
    re-reads os.getenv on every access by design.
    """
    return patch.dict(
        os.environ,
        {"STRANDED_RECORD_REPUBLISH_AFTER_SECONDS": str(after_seconds)},
    )


async def _run_stranded(graph, producer=None, concurrency_manager=None, read_backlog=None, logger=None):
    from app.indexing_main import _republish_stranded_records

    async def run_coordination(coro):
        return await coro

    return await _republish_stranded_records(
        graph_provider=graph,
        logger=logger or MagicMock(),
        producer=producer or AsyncMock(),
        run_coordination=run_coordination,
        concurrency_manager=concurrency_manager,
        page_size=100,
        read_backlog=read_backlog,
        org_id="org-1",
    )


def _lanes(oldest_waiting_ms: dict[str, float], lanes_for_event=None) -> AsyncMock:
    """A broker that answers: per lane, when its oldest unfinished event was published."""
    from app.services.messaging.lanes.backlog import LaneBacklog

    return AsyncMock(return_value=LaneBacklog("record-events", oldest_waiting_ms, lanes_for_event))


def _sweep_summary(logger: MagicMock) -> dict[str, int]:
    """The counters from the sweep's one summary line."""
    lines = [c.args for c in logger.log.call_args_list if "Stranded-record sweep" in c.args[1]]
    assert len(lines) == 1, f"expected one summary line per pass, got {len(lines)}"
    _level, _message, considered, still_queued, republished, backed_off, _note = lines[0]
    return {
        "considered": considered,
        "still_queued": still_queued,
        "republished": republished,
        "backed_off": backed_off,
    }


class TestRepublishStrandedRecords:
    """The net for records whose event was lost.

    A row on a live connector is invisible to both other sweeps: the stale scan
    filters on IN_PROGRESS, and the connector sweep only touches connectors that
    are gone. That gap is how records sat in QUEUED for ever after their event
    was discarded.
    """

    @staticmethod
    def _old_record(**overrides):
        record = {
            "_key": "r1",
            "connectorId": "live",
            "origin": "CONNECTOR",
            "recordName": "PA-1 Something",
            "orgId": "org-1",
            "version": 0,
            "updatedAtTimestamp": 1,  # epoch ms — far older than any cutoff
        }
        record.update(overrides)
        return record

    @pytest.mark.asyncio
    async def test_disabled_by_default(self):
        graph = _sweep_graph(
            {ProgressStatus.QUEUED.value: [self._old_record()]}, active_ids={"live"}
        )
        producer = AsyncMock()

        with _stranded_env(0.0):
            assert await _run_stranded(graph, producer) == 0

        producer.send_event.assert_not_awaited()
        graph.get_documents_paginated.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_republishes_a_stranded_row_on_a_live_connector(self):
        graph = _sweep_graph(
            {ProgressStatus.QUEUED.value: [self._old_record()]}, active_ids={"live"}
        )
        producer = AsyncMock()

        with _stranded_env():
            assert await _run_stranded(graph, producer) == 1

        kwargs = producer.send_event.await_args.kwargs
        assert kwargs["payload"]["recordId"] == "r1"
        assert kwargs["event_type"] == EventTypes.NEW_RECORD.value
        assert kwargs["key"] == "r1"

    @pytest.mark.asyncio
    async def test_an_already_indexed_row_reindexes_instead(self):
        """A record with a version and a VRID has been indexed before."""
        graph = _sweep_graph(
            {
                ProgressStatus.QUEUED.value: [
                    self._old_record(version=2, virtualRecordId="vr-1")
                ]
            },
            active_ids={"live"},
        )
        producer = AsyncMock()

        with _stranded_env():
            await _run_stranded(graph, producer)

        assert (
            producer.send_event.await_args.kwargs["event_type"]
            == EventTypes.REINDEX_RECORD.value
        )

    @pytest.mark.asyncio
    async def test_a_recently_touched_row_is_left_alone(self):
        """Its event may legitimately still be queued behind a backlog."""
        graph = _sweep_graph(
            {
                ProgressStatus.QUEUED.value: [
                    self._old_record(updatedAtTimestamp=get_epoch_timestamp_in_ms())
                ]
            },
            active_ids={"live"},
        )
        producer = AsyncMock()

        with _stranded_env():
            assert await _run_stranded(graph, producer) == 0

        producer.send_event.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_inactive_connector_rows_belong_to_the_other_sweep(self):
        graph = _sweep_graph(
            {ProgressStatus.QUEUED.value: [self._old_record()]}, active_ids=set()
        )
        producer = AsyncMock()

        with _stranded_env():
            assert await _run_stranded(graph, producer) == 0

        producer.send_event.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [ProgressStatus.QUEUED.value, ProgressStatus.NOT_STARTED.value])
    async def test_a_placeholder_is_never_republished(self, status: str) -> None:
        """A stub ancestor has no content: the connector answers 422 to its
        stream, so a resend only burns retries and ends the stub FAILED."""
        graph = _sweep_graph(
            {
                status: [
                    self._old_record(isPlaceholder=True),
                    self._old_record(_key="r2"),
                ]
            },
            active_ids={"live"},
        )
        producer = AsyncMock()

        with _stranded_env():
            assert await _run_stranded(graph, producer) == 1

        assert [c.kwargs["payload"]["recordId"] for c in producer.send_event.await_args_list] == ["r2"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [ProgressStatus.QUEUED.value, ProgressStatus.NOT_STARTED.value])
    async def test_an_internal_connector_record_is_never_republished(self, status: str) -> None:
        """A web crawl stores a page's parent folders as internal HTML files. Their save publishes
        no event, so none was lost, and a resend would fetch an address that may not exist."""
        graph = _sweep_graph(
            {
                status: [
                    self._old_record(isInternal=True, recordType="FILE", mimeType="text/html"),
                    self._old_record(_key="r2", isInternal=False, recordType="FILE", mimeType="text/html"),
                ]
            },
            active_ids={"live"},
        )
        producer = AsyncMock()

        with _stranded_env():
            assert await _run_stranded(graph, producer) == 1

        assert [c.kwargs["payload"]["recordId"] for c in producer.send_event.await_args_list] == ["r2"]

    @pytest.mark.asyncio
    @staticmethod
    def _with_twins(graph: AsyncMock, *twins: dict, apps: dict | None = None) -> AsyncMock:
        """The holders of vr-1: the parked record r1 and ``twins``. ``apps`` overrides an app's document."""
        records = {t["_key"]: t for t in twins}
        apps = apps or {}

        async def get_document(key: str, collection: str, **_kwargs: object) -> dict | None:
            if collection == CollectionNames.RECORDS.value:
                return records.get(key)
            if key in apps:
                return apps[key]
            return {"isActive": key == "live" or key == "twin-connector"}

        graph.get_document = AsyncMock(side_effect=get_document)
        graph.get_records_by_virtual_record_id = AsyncMock(return_value=["r1", *records])
        return graph

    def _parked_graph(self, *twins: dict, apps: dict | None = None) -> AsyncMock:
        graph = _sweep_graph(
            {ProgressStatus.QUEUED.value: [self._old_record(md5Checksum="abc", virtualRecordId="vr-1")]},
            active_ids={"live"},
        )
        return self._with_twins(graph, *twins, apps=apps)

    @staticmethod
    def _twin(status: str, connector_id: str = "twin-connector", **fields: object) -> dict:
        return {"_key": "t1", "orgId": "org-1", "connectorId": connector_id, "indexingStatus": status, **fields}

    @pytest.mark.asyncio
    async def test_a_dedup_parked_duplicate_is_left_to_its_twin(self) -> None:
        """A record parked behind an in-flight md5 twin is legitimately QUEUED.

        It is released when the twin completes, not by re-publishing it.
        """
        graph = self._parked_graph(self._twin(ProgressStatus.IN_PROGRESS.value))
        producer = AsyncMock()

        with _stranded_env():
            assert await _run_stranded(graph, producer) == 0

        producer.send_event.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "twin_fields",
        [
            pytest.param({"indexingStatus": ProgressStatus.COMPLETED.value, "extractionStatus": ProgressStatus.COMPLETED.value},
                         id="finished"),
            pytest.param({"indexingStatus": ProgressStatus.FAILED.value}, id="failed"),
            pytest.param({"indexingStatus": ProgressStatus.EMPTY.value}, id="empty"),
            pytest.param({"indexingStatus": ProgressStatus.COMPLETED.value, "extractionStatus": ProgressStatus.IN_PROGRESS.value,
                          "processingStartedAt": 1}, id="enrichment-abandoned-long-ago"),
        ],
    )
    async def test_a_parked_copy_whose_twin_is_done_is_sent(self, twin_fields: dict) -> None:
        """Promotion runs once, when the twin's processing ends: a twin that is done never releases
        the copy again. The re-send's dedup reuses a finished twin rather than indexing it twice."""
        graph = self._parked_graph({**self._twin(ProgressStatus.QUEUED.value), "virtualRecordId": "vr-1", **twin_fields})
        producer = AsyncMock()

        with _stranded_env():
            assert await _run_stranded(graph, producer) == 1

    @pytest.mark.asyncio
    async def test_a_duplicate_the_promotion_left_queued_for_its_parser_is_sent(self) -> None:
        """The finished twin read another parser than the parked copy's, so its promotion left the copy QUEUED. That copy waits for
        its own event or for this sweep (``STRANDED_RECORD_REPUBLISH_AFTER_SECONDS``); the twin never releases it again."""
        from app.modules.pipeline import parser_identity as pi

        twin = {
            **self._twin(ProgressStatus.COMPLETED.value), "virtualRecordId": "vr-1", "extractionStatus": ProgressStatus.COMPLETED.value,
            "mimeType": "text/plain", "recordName": "a.txt", "recordType": "FILE", "lastIndexTimestamp": 5,
            pi.IDENTITY_FIELD: "inproc:txt@1", pi.IDENTITY_AT_FIELD: 5, pi.IDENTITY_VRID_FIELD: "vr-1",
        }
        parked = {"_key": "r1", "mimeType": "text/markdown", "recordName": "b.md", "recordType": "FILE"}
        with pytest.MonkeyPatch.context() as mp:
            mp.setenv("RECORD_PARSER_IDENTITY_WRITE", "true")
            assert pi.plan_promotions(twin, [parked], {"r1": {"extension": "md"}}, at=9, vrid="vr-1") == {}
        graph = self._parked_graph(twin)
        producer = AsyncMock()

        with _stranded_env():
            assert await _run_stranded(graph, producer) == 1

        assert [c.kwargs["payload"]["recordId"] for c in producer.send_event.await_args_list] == ["r1"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "twin_fields",
        [
            pytest.param({"extractionStatus": ProgressStatus.QUEUED.value}, id="classify-stage-owns-it"),
            pytest.param({"extractionStatus": ProgressStatus.IN_PROGRESS.value, "processingStartedAt": 10**15},
                         id="enrichment-running"),
        ],
    )
    async def test_a_parked_copy_whose_twin_is_still_enriching_is_sent(self, twin_fields: dict) -> None:
        """An indexed twin's enrichment promotes nothing: only its indexing does. The copy is sent, and the
        re-send attaches it to the finished twin."""
        graph = self._parked_graph(
            {**self._twin(ProgressStatus.COMPLETED.value), "virtualRecordId": "vr-1", **twin_fields}
        )
        producer = AsyncMock()

        with _stranded_env():
            assert await _run_stranded(graph, producer) == 1

    @pytest.mark.asyncio
    async def test_a_parked_copy_whose_twin_was_deleted_is_sent(self) -> None:
        """Its twin went with its connector before its enrichment ended, so nothing will
        release it: it is sent like any stranded record, to be indexed on its own."""
        graph = self._parked_graph()
        producer = AsyncMock()

        with _stranded_env():
            assert await _run_stranded(graph, producer) == 1

        producer.send_event.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_parked_copy_whose_twin_is_held_for_a_delete_stays_parked(self) -> None:
        """A delete can be put back, and the twin's completion then releases the copy."""
        graph = self._parked_graph(
            self._twin(ProgressStatus.QUEUED.value),
            apps={"twin-connector": {"isActive": False, "status": "DELETING"}},
        )
        producer = AsyncMock()

        with _stranded_env():
            assert await _run_stranded(graph, producer) == 0

        producer.send_event.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_copies_left_with_no_twin_but_each_other_are_sent(self) -> None:
        """Only QUEUED copies on live connectors are left: none can release another."""
        graph = self._parked_graph(self._twin(ProgressStatus.QUEUED.value))
        producer = AsyncMock()

        with _stranded_env():
            assert await _run_stranded(graph, producer) == 1

    @pytest.mark.asyncio
    async def test_a_twin_in_another_org_or_the_trash_does_not_keep_a_copy_parked(self) -> None:
        graph = self._parked_graph(
            self._twin(ProgressStatus.COMPLETED.value, orgId="org-2"),
            {**self._twin(ProgressStatus.IN_PROGRESS.value), "_key": "t2", "isDeleted": True},
        )
        producer = AsyncMock()

        with _stranded_env():
            assert await _run_stranded(graph, producer) == 1

    @pytest.mark.asyncio
    async def test_a_parked_copy_whose_twins_cannot_be_read_stays_parked(self) -> None:
        graph = self._parked_graph()
        graph.get_records_by_virtual_record_id = AsyncMock(side_effect=ConnectionError("graph unavailable"))
        producer = AsyncMock()

        with _stranded_env():
            assert await _run_stranded(graph, producer) == 0

    @pytest.mark.asyncio
    async def test_uploads_are_not_swept(self):
        """Only connector-origin records are re-published from here."""
        graph = _sweep_graph(
            {ProgressStatus.QUEUED.value: [self._old_record(origin="UPLOAD")]},
            active_ids={"live"},
        )
        producer = AsyncMock()

        with _stranded_env():
            assert await _run_stranded(graph, producer) == 0

        producer.send_event.assert_not_awaited()

    @staticmethod
    def _restored_upload(**overrides) -> dict:
        return TestRepublishStrandedRecords._old_record(**{
            "origin": "UPLOAD",
            "connectorName": "KB",
            "md5Checksum": "abc",
            "virtualRecordId": "vr-1",
            "restoredAtTimestamp": 1,
            **overrides,
        })

    @pytest.mark.asyncio
    async def test_a_restored_upload_whose_reindex_was_lost_is_reindexed(self) -> None:
        """Its restore committed, then the publish was lost; nothing else would queue it."""
        graph = _sweep_graph(
            {ProgressStatus.NOT_STARTED.value: [self._restored_upload()]}, active_ids={"live"}
        )
        producer = AsyncMock()

        with _stranded_env():
            assert await _run_stranded(graph, producer) == 1

        kwargs = producer.send_event.await_args.kwargs
        assert (kwargs["event_type"], kwargs["payload"]["recordId"]) == (EventTypes.REINDEX_RECORD.value, "r1")
        assert kwargs["payload"]["virtualRecordId"] == "vr-1"
        assert "vectorDbOnly" not in kwargs["payload"]

    @pytest.mark.asyncio
    async def test_a_restored_upload_that_was_indexed_is_re_embedded_from_storage(self) -> None:
        graph = _sweep_graph(
            {ProgressStatus.NOT_STARTED.value: [self._restored_upload(hasIndexedCopy=True)]}, active_ids={"live"}
        )
        producer = AsyncMock()

        with _stranded_env():
            assert await _run_stranded(graph, producer) == 1

        kwargs = producer.send_event.await_args.kwargs
        assert kwargs["event_type"] == EventTypes.REINDEX_RECORD.value
        assert kwargs["payload"]["vectorDbOnly"] is True

    @pytest.mark.asyncio
    async def test_a_restored_upload_replaced_since_its_index_is_reindexed_from_source(self) -> None:
        record = self._restored_upload(hasIndexedCopy=True, externalRevisionId="2000", lastIndexTimestamp=1000)
        graph = _sweep_graph({ProgressStatus.NOT_STARTED.value: [record]}, active_ids={"live"})
        producer = AsyncMock()

        with _stranded_env():
            assert await _run_stranded(graph, producer) == 1

        assert "vectorDbOnly" not in producer.send_event.await_args.kwargs["payload"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status, overrides", [
        (ProgressStatus.NOT_STARTED.value, {"restoredAtTimestamp": None}),
        (ProgressStatus.NOT_STARTED.value, {"isDeleted": True}),
        (ProgressStatus.QUEUED.value, {}),
    ], ids=["never restored", "in the trash again", "parked behind a twin"])
    async def test_other_uploads_are_still_left_alone(self, status, overrides) -> None:
        graph = _sweep_graph({status: [self._restored_upload(**overrides)]}, active_ids={"live"})
        producer = AsyncMock()

        with _stranded_env():
            assert await _run_stranded(graph, producer) == 0

        producer.send_event.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_republishing_marks_the_row(self):
        """Publishing changes nothing about the record on its own.

        Without a marker the row stays eligible and every sweep tick sends
        another copy of the same event — worst exactly when the consumer is
        backlogged, which is the case this sweep exists for.
        """
        graph = _sweep_graph(
            {ProgressStatus.QUEUED.value: [self._old_record()]}, active_ids={"live"}
        )
        producer = AsyncMock()

        with _stranded_env():
            await _run_stranded(graph, producer)

        key, collection, fields = graph.update_node.await_args.args
        assert key == "r1"
        assert collection == CollectionNames.RECORDS.value
        assert "lastRepublishedAt" in fields
        # updatedAtTimestamp means "when the record last changed" and belongs
        # to the connectors; a recovery sweep must not move it.
        assert "updatedAtTimestamp" not in fields

    @pytest.mark.asyncio
    async def test_a_fresh_queue_stamp_outweighs_a_source_system_updated_at(self) -> None:
        """A Jira issue last edited a year ago, synced a minute ago, is not stranded.

        Connectors may fill updatedAtTimestamp with source-system time, so aged
        on that alone every freshly synced row was sent a second event.
        """
        graph = _sweep_graph(
            {
                ProgressStatus.QUEUED.value: [
                    self._old_record(queuedAtTimestamp=get_epoch_timestamp_in_ms())
                ]
            },
            active_ids={"live"},
        )
        producer = AsyncMock()

        with _stranded_env():
            assert await _run_stranded(graph, producer) == 0

        producer.send_event.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_resave_does_not_hide_a_lost_event(self) -> None:
        """A sync rewrites updatedAtTimestamp on every save, changed or not, and sends
        nothing for a record already queued. Aged on it, a record on a source synced
        more often than the minimum age would never be re-sent."""
        graph = _sweep_graph(
            {
                ProgressStatus.QUEUED.value: [
                    self._old_record(queuedAtTimestamp=1, updatedAtTimestamp=get_epoch_timestamp_in_ms())
                ]
            },
            active_ids={"live"},
        )
        producer = AsyncMock()

        with _stranded_env():
            assert await _run_stranded(graph, producer) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stamp", ["not-a-number", "inf", "-inf", "nan", 10**400])
    async def test_a_malformed_queue_stamp_falls_back_to_the_row_clock(self, stamp: object) -> None:
        """An unreadable queue stamp is not a clock: the row is aged on updatedAt as a
        row without one would be, instead of having no clock and never being looked at."""
        graph = _sweep_graph(
            {ProgressStatus.QUEUED.value: [self._old_record(queuedAtTimestamp=stamp)]},
            active_ids={"live"},
        )
        producer = AsyncMock()

        with _stranded_env():
            assert await _run_stranded(graph, producer) == 1

    @pytest.mark.asyncio
    async def test_a_stale_queue_stamp_is_still_recovered(self) -> None:
        graph = _sweep_graph(
            {ProgressStatus.NOT_STARTED.value: [self._old_record(queuedAtTimestamp=1)]},
            active_ids={"live"},
        )
        producer = AsyncMock()

        with _stranded_env():
            assert await _run_stranded(graph, producer) == 1

    def test_a_non_finite_queue_stamp_does_not_reset_the_republish_count(self) -> None:
        from app.indexing_main import _republishes_since_queued

        record = {"lastRepublishedAt": 100.0, "queuedAtTimestamp": "inf", "republishCount": 3}
        assert _republishes_since_queued(record) == 3

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("stamps", "resend"),
        [
            ({}, 1),  # never re-sent: a first recovery
            ({"queuedAtTimestamp": 1, "lastRepublishedAt": 2, "republishCount": 2}, 3),  # re-sent twice since it was queued
        ],
    )
    async def test_the_republish_line_says_which_resend_it_is(self, stamps: dict, resend: int) -> None:
        """The line's age alone fits both a first re-send held back by a backlog and a later one after a back-off."""
        graph = _sweep_graph({ProgressStatus.QUEUED.value: [self._old_record(**stamps)]}, active_ids={"live"})
        logger = MagicMock()

        with _stranded_env():
            assert await _run_stranded(graph, AsyncMock(), logger=logger) == 1

        lines = [c.args[0] % c.args[1:] for c in logger.warning.call_args_list if c.args[0].startswith("Re-published stranded record")]
        assert len(lines) == 1
        assert lines[0].startswith("Re-published stranded record r1 (")
        assert f"re-send {resend} since it was queued" in lines[0]
        claims = [c.args[2] for c in graph.update_node.call_args_list if len(c.args) > 2 and "republishCount" in c.args[2]]
        assert claims and claims[-1]["republishCount"] == resend

    @pytest.mark.asyncio
    @pytest.mark.parametrize("clock", ["inf", "nan"])
    async def test_a_non_finite_republish_clock_does_not_block_recovery(self, clock: str) -> None:
        graph = _sweep_graph(
            {ProgressStatus.QUEUED.value: [self._old_record(queuedAtTimestamp=1, lastRepublishedAt=clock)]},
            active_ids={"live"},
        )
        producer = AsyncMock()

        with _stranded_env():
            assert await _run_stranded(graph, producer) == 1

    @pytest.mark.asyncio
    async def test_a_malformed_clock_does_not_hide_a_stale_one(self) -> None:
        graph = _sweep_graph(
            {
                ProgressStatus.QUEUED.value: [
                    self._old_record(updatedAtTimestamp="not-a-number", queuedAtTimestamp=1)
                ]
            },
            active_ids={"live"},
        )
        producer = AsyncMock()

        with _stranded_env():
            assert await _run_stranded(graph, producer) == 1

    @pytest.mark.asyncio
    async def test_a_recently_republished_row_is_skipped(self):
        """At most one republish per threshold window, per record."""
        graph = _sweep_graph(
            {
                ProgressStatus.QUEUED.value: [
                    self._old_record(lastRepublishedAt=get_epoch_timestamp_in_ms())
                ]
            },
            active_ids={"live"},
        )
        producer = AsyncMock()

        with _stranded_env():
            assert await _run_stranded(graph, producer) == 0

        producer.send_event.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_old_republish_does_not_block_a_retry(self):
        """A second lost event is still recoverable once the window passes."""
        graph = _sweep_graph(
            {ProgressStatus.QUEUED.value: [self._old_record(lastRepublishedAt=1)]},
            active_ids={"live"},
        )
        producer = AsyncMock()

        with _stranded_env():
            assert await _run_stranded(graph, producer) == 1

    @pytest.mark.asyncio
    async def test_a_contended_record_lease_skips_the_row(self):
        """Somebody is working on it after all."""
        graph = _sweep_graph(
            {ProgressStatus.QUEUED.value: [self._old_record()]}, active_ids={"live"}
        )
        producer = AsyncMock()
        manager = AsyncMock()
        manager.try_acquire = AsyncMock(return_value=False)

        with _stranded_env():
            assert await _run_stranded(graph, producer, manager) == 0

        producer.send_event.assert_not_awaited()
        manager.release.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_the_record_lease_is_always_released(self):
        graph = _sweep_graph(
            {ProgressStatus.QUEUED.value: [self._old_record()]}, active_ids={"live"}
        )
        producer = AsyncMock()
        producer.send_event = AsyncMock(side_effect=Exception("broker down"))
        manager = AsyncMock()
        manager.try_acquire = AsyncMock(return_value=True)

        with _stranded_env():
            assert await _run_stranded(graph, producer, manager) == 0

        manager.release.assert_awaited_once_with("record:r1", ANY)


class TestRepublishClaimIsWrittenBeforeTheSend:
    """The republish marker is a durable claim taken *before* the send.

    Written after the send, a Neo4j failure following a successful Redis send
    left `lastRepublishedAt` unset, so the record stayed eligible and was
    re-sent every 60s tick until the consumer moved it out of
    QUEUED/NOT_STARTED -- and the 60s loop passes no concurrency_manager, so
    nothing else bounded it. Under a backlog that inflates the very backlog
    delaying the consumer. Claiming first means a record can never be sent
    without a persisted claim, which caps it at one send per interval.
    """

    @staticmethod
    def _row():
        return TestRepublishStrandedRecords._old_record()

    @pytest.mark.asyncio
    async def test_a_failed_claim_write_sends_nothing(self):
        graph = _sweep_graph(
            {ProgressStatus.QUEUED.value: [self._row()]}, active_ids={"live"}
        )
        graph.update_node = AsyncMock(return_value=False)
        producer = AsyncMock()

        with _stranded_env():
            assert await _run_stranded(graph, producer) == 0

        producer.send_event.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_raising_claim_write_sends_nothing(self):
        graph = _sweep_graph(
            {ProgressStatus.QUEUED.value: [self._row()]}, active_ids={"live"}
        )
        graph.update_node = AsyncMock(side_effect=RuntimeError("neo4j down"))
        producer = AsyncMock()

        with _stranded_env():
            assert await _run_stranded(graph, producer) == 0

        producer.send_event.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_the_claim_is_persisted_before_the_send(self):
        graph = _sweep_graph(
            {ProgressStatus.QUEUED.value: [self._row()]}, active_ids={"live"}
        )
        order: list[str] = []
        graph.update_node = AsyncMock(side_effect=lambda *a, **k: order.append("claim") or True)
        producer = AsyncMock()
        producer.send_event = AsyncMock(side_effect=lambda **k: order.append("send") or True)

        with _stranded_env():
            assert await _run_stranded(graph, producer) == 1

        assert order == ["claim", "send"]
        claim_fields = graph.update_node.await_args_list[0].args[2]
        assert isinstance(claim_fields["lastRepublishedAt"], int)

    @pytest.mark.asyncio
    async def test_a_failed_send_clears_the_claim_so_the_next_tick_retries(self):
        graph = _sweep_graph(
            {ProgressStatus.QUEUED.value: [self._row()]}, active_ids={"live"}
        )
        graph.update_node = AsyncMock(return_value=True)
        producer = AsyncMock()
        producer.send_event = AsyncMock(side_effect=RuntimeError("redis down"))

        with _stranded_env():
            assert await _run_stranded(graph, producer) == 0

        writes = [c.args[2] for c in graph.update_node.await_args_list]
        assert len(writes) == 2
        assert isinstance(writes[0]["lastRepublishedAt"], int)   # the claim
        assert writes[0]["republishCount"] == 1
        # Put back as it was, so the send that never happened costs no back-off.
        assert writes[1] == {"lastRepublishedAt": None, "republishCount": 0}

    @pytest.mark.asyncio
    async def test_a_failed_send_keeps_the_back_off_already_earned(self) -> None:
        """Undoing the claim must not erase the re-sends that did go out."""
        two_hours_ago = get_epoch_timestamp_in_ms() - 2 * HOUR_MS - 1000
        row = TestRepublishStrandedRecords._old_record(
            lastRepublishedAt=two_hours_ago, republishCount=1
        )
        graph = _sweep_graph({ProgressStatus.QUEUED.value: [row]}, active_ids={"live"})
        graph.update_node = AsyncMock(return_value=True)
        producer = AsyncMock()
        producer.send_event = AsyncMock(side_effect=RuntimeError("redis down"))

        with _stranded_env():
            assert await _run_stranded(graph, producer) == 0

        writes = [c.args[2] for c in graph.update_node.await_args_list]
        assert writes[0]["republishCount"] == 2
        assert writes[1] == {"lastRepublishedAt": two_hours_ago, "republishCount": 1}


HOUR_MS = 3600 * 1000
ALLOWANCE_MS = 5 * 60 * 1000


class TestRepublishOnlyWhatTheQueueHasPassed:
    """A record waiting behind a backlog is as old as one whose event was lost.

    Aged alone, every healthy record still in line was sent another copy each
    hour once the consumer fell more than an hour behind, and each copy made
    the backlog longer: about 185,000 duplicate events for about 43,000 GitLab
    records in a day. The broker knows which is which, so the sweep asks it.
    """

    @staticmethod
    def _queued(hours_ago: float, **overrides) -> dict:
        return TestRepublishStrandedRecords._old_record(
            queuedAtTimestamp=get_epoch_timestamp_in_ms() - int(hours_ago * HOUR_MS),
            **overrides,
        )

    @pytest.mark.asyncio
    async def test_older_work_still_on_the_lane_means_the_event_has_not_been_reached(self) -> None:
        record = self._queued(3)
        graph = _sweep_graph({ProgressStatus.QUEUED.value: [record]}, active_ids={"live"})
        producer = AsyncMock()
        # The consumer is still working through events published five hours ago.
        backlog = _lanes({"record-events.3": get_epoch_timestamp_in_ms() - 5 * HOUR_MS})

        with _stranded_env():
            assert await _run_stranded(graph, producer, read_backlog=backlog) == 0

        producer.send_event.assert_not_awaited()
        graph.update_node.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_work_only_a_stopped_consumer_holds_does_not_keep_the_record_waiting(self) -> None:
        """A replaced process left entries from weeks ago pending on the lane. They
        wait for a reclaim; the record's own event is not behind them."""
        from app.services.messaging.lanes.backlog import LaneBacklog, StalePending

        record = self._queued(3)
        graph = _sweep_graph({ProgressStatus.QUEUED.value: [record]}, active_ids={"live"})
        producer = AsyncMock()
        weeks_ago = get_epoch_timestamp_in_ms() - 400 * HOUR_MS
        backlog = AsyncMock(return_value=LaneBacklog(
            "record-events",
            {"record-events.3": weeks_ago},
            oldest_live_ms={},
            stale={"record-events.3": StalePending({"gone": (2000, 400 * HOUR_MS)}, weeks_ago)},
        ))

        with _stranded_env():
            assert await _run_stranded(graph, producer, read_backlog=backlog) == 1

        producer.send_event.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_live_work_behind_a_stopped_consumers_entries_still_keeps_it_waiting(self) -> None:
        from app.services.messaging.lanes.backlog import LaneBacklog

        record = self._queued(3)
        graph = _sweep_graph({ProgressStatus.QUEUED.value: [record]}, active_ids={"live"})
        producer = AsyncMock()
        now = get_epoch_timestamp_in_ms()
        backlog = AsyncMock(return_value=LaneBacklog(
            "record-events",
            {"record-events.3": now - 400 * HOUR_MS},
            oldest_live_ms={"record-events.3": now - 5 * HOUR_MS},
        ))

        with _stranded_env():
            assert await _run_stranded(graph, producer, read_backlog=backlog) == 0

        producer.send_event.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_lane_that_has_moved_past_the_record_means_its_event_is_not_coming(self) -> None:
        record = self._queued(3)
        graph = _sweep_graph({ProgressStatus.QUEUED.value: [record]}, active_ids={"live"})
        producer = AsyncMock()
        # Everything published up to an hour ago has been dealt with.
        backlog = _lanes({"record-events.3": get_epoch_timestamp_in_ms() - HOUR_MS})

        with _stranded_env():
            assert await _run_stranded(graph, producer, read_backlog=backlog) == 1

        producer.send_event.assert_awaited_once()
        assert producer.send_event.await_args.kwargs["payload"]["recordId"] == "r1"

    @pytest.mark.asyncio
    async def test_an_empty_queue_means_its_event_is_not_coming(self) -> None:
        graph = _sweep_graph({ProgressStatus.QUEUED.value: [self._queued(3)]}, active_ids={"live"})
        producer = AsyncMock()

        with _stranded_env():
            assert await _run_stranded(graph, producer, read_backlog=_lanes({})) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("offset_ms, republished", [
        (-1000, 0),
        (ALLOWANCE_MS - 1000, 0),
        (ALLOWANCE_MS + 1000, 1),
    ], ids=["published just before", "within the clock allowance", "past the clock allowance"])
    async def test_the_two_clocks_are_allowed_to_disagree_a_little(self, offset_ms: int, republished: int) -> None:
        """The record is stamped by one host before its event is stamped by another.

        An event at the head of the lane that is a little *newer* than the
        record's queue time may well be the record's own.
        """
        record = self._queued(3)
        graph = _sweep_graph({ProgressStatus.QUEUED.value: [record]}, active_ids={"live"})
        backlog = _lanes({"record-events.3": record["queuedAtTimestamp"] + offset_ms})

        with _stranded_env():
            assert await _run_stranded(graph, AsyncMock(), read_backlog=backlog) == republished

    @pytest.mark.asyncio
    async def test_only_the_lanes_the_event_could_be_on_are_asked(self) -> None:
        """Another connector's backlog must not hold up recovering this record."""
        record = self._queued(3)
        graph = _sweep_graph({ProgressStatus.QUEUED.value: [record]}, active_ids={"live"})
        long_ago = get_epoch_timestamp_in_ms() - 50 * HOUR_MS
        seen: list[dict] = []

        def lanes_for_event(payload: dict) -> set[str]:
            seen.append(dict(payload))
            return {"record-events.3"}

        backlog = _lanes({"record-events.6": long_ago}, lanes_for_event)

        with _stranded_env():
            assert await _run_stranded(graph, AsyncMock(), read_backlog=backlog) == 1

        # Asked with the payload that will be published, so the lane is the one
        # the re-sent event would be routed to.
        assert seen[0]["connectorId"] == "live"
        assert seen[0]["recordId"] == "r1"

    @pytest.mark.asyncio
    async def test_the_broker_is_read_once_per_pass_however_many_records(self) -> None:
        records = [self._queued(3, _key=f"r{i}") for i in range(40)]
        graph = _sweep_graph({ProgressStatus.QUEUED.value: records}, active_ids={"live"})
        backlog = _lanes({"record-events.3": get_epoch_timestamp_in_ms() - 5 * HOUR_MS})

        with _stranded_env():
            assert await _run_stranded(graph, AsyncMock(), read_backlog=backlog) == 0

        backlog.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_the_broker_is_not_read_when_no_record_is_old_enough(self) -> None:
        graph = _sweep_graph({ProgressStatus.QUEUED.value: [self._queued(0.5)]}, active_ids={"live"})
        backlog = _lanes({})

        with _stranded_env():
            assert await _run_stranded(graph, AsyncMock(), read_backlog=backlog) == 0

        backlog.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_threshold_zero_still_disables_it_without_touching_the_broker(self) -> None:
        graph = _sweep_graph({ProgressStatus.QUEUED.value: [self._queued(3)]}, active_ids={"live"})
        producer = AsyncMock()
        backlog = _lanes({})

        with _stranded_env(0.0):
            assert await _run_stranded(graph, producer, read_backlog=backlog) == 0

        producer.send_event.assert_not_awaited()
        backlog.assert_not_awaited()
        graph.get_documents_paginated.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_republished_record_is_then_judged_from_its_republish_time(self) -> None:
        """Its new event is on the lane now, behind whatever was published meanwhile."""
        now = get_epoch_timestamp_in_ms()
        record = self._queued(9, lastRepublishedAt=now - 3 * HOUR_MS, republishCount=1)
        graph = _sweep_graph({ProgressStatus.QUEUED.value: [record]}, active_ids={"live"})
        producer = AsyncMock()
        # Past the original queue time, not yet past the re-sent event.
        backlog = _lanes({"record-events.3": now - 4 * HOUR_MS})

        with _stranded_env():
            assert await _run_stranded(graph, producer, read_backlog=backlog) == 0

        producer.send_event.assert_not_awaited()


class TestRepublishBackOff:
    """Each re-send of the same record doubles the wait before the next.

    This is the whole of the rule on a pass where the broker cannot be read,
    and a bound on everything else: no record is re-sent every period for ever.
    """

    @staticmethod
    def _resent(hours_ago: float, count: int | None, **overrides) -> dict:
        fields = {
            "queuedAtTimestamp": 1,
            "lastRepublishedAt": get_epoch_timestamp_in_ms() - int(hours_ago * HOUR_MS),
            **overrides,
        }
        if count is not None:
            fields["republishCount"] = count
        return TestRepublishStrandedRecords._old_record(**fields)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("count, hours_ago, republished", [
        (1, 1.5, 0),
        (1, 2.5, 1),
        (2, 3.5, 0),
        (2, 4.5, 1),
        (3, 7.5, 0),
        (3, 8.5, 1),
        (5, 23.5, 0),
        (5, 24.5, 1),
        (40, 24.5, 1),
    ], ids=[
        "second waits two hours", "second goes after two", "third waits four hours",
        "third goes after four", "fourth waits eight hours", "fourth goes after eight",
        "the wait stops growing at a day", "and goes after a day", "however many times",
    ])
    async def test_the_wait_doubles_with_each_resend_up_to_a_day(
        self, count: int, hours_ago: float, republished: int
    ) -> None:
        graph = _sweep_graph(
            {ProgressStatus.QUEUED.value: [self._resent(hours_ago, count)]}, active_ids={"live"}
        )
        producer = AsyncMock()

        with _stranded_env():
            assert await _run_stranded(graph, producer) == republished

        assert producer.send_event.await_count == republished

    @pytest.mark.asyncio
    async def test_each_resend_is_counted_on_the_record(self) -> None:
        graph = _sweep_graph(
            {ProgressStatus.QUEUED.value: [self._resent(2.5, 1)]}, active_ids={"live"}
        )

        with _stranded_env():
            assert await _run_stranded(graph, AsyncMock()) == 1

        claim = graph.update_node.await_args_list[0].args[2]
        assert claim["republishCount"] == 2
        assert isinstance(claim["lastRepublishedAt"], int)

    @pytest.mark.asyncio
    async def test_an_unreadable_broker_falls_back_to_age_and_back_off(self) -> None:
        """First re-send at the minimum age, the second only after twice as long."""
        first = TestRepublishStrandedRecords._old_record(_key="first", queuedAtTimestamp=1)
        waiting = self._resent(1.5, 1, _key="resent-90-minutes-ago")
        due = self._resent(2.5, 1, _key="resent-150-minutes-ago")
        graph = _sweep_graph(
            {ProgressStatus.QUEUED.value: [first, waiting, due]}, active_ids={"live"}
        )
        producer = AsyncMock()
        logger = MagicMock()
        unreadable = AsyncMock(side_effect=ConnectionError("broker down"))

        with _stranded_env():
            assert await _run_stranded(graph, producer, read_backlog=unreadable, logger=logger) == 2

        sent = [c.kwargs["payload"]["recordId"] for c in producer.send_event.await_args_list]
        assert sent == ["first", "resent-150-minutes-ago"]
        # Asked once and reported once, not once per record.
        unreadable.assert_awaited_once()
        unreadable_warnings = [
            c.args for c in logger.warning.call_args_list if "backlog" in c.args[0]
        ]
        assert len(unreadable_warnings) == 1
        assert "broker down" in str(unreadable_warnings[0][-1])

    @pytest.mark.asyncio
    async def test_the_back_off_holds_even_when_the_queue_has_moved_on(self) -> None:
        """A re-sent event the consumer dropped again is not re-sent every period."""
        graph = _sweep_graph(
            {ProgressStatus.QUEUED.value: [self._resent(1.5, 1)]}, active_ids={"live"}
        )
        producer = AsyncMock()
        backlog = _lanes({})

        with _stranded_env():
            assert await _run_stranded(graph, producer, read_backlog=backlog) == 0

        producer.send_event.assert_not_awaited()
        backlog.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_being_queued_again_starts_the_count_over(self) -> None:
        """Re-sends from an earlier wait say nothing about this one."""
        now = get_epoch_timestamp_in_ms()
        record = TestRepublishStrandedRecords._old_record(
            lastRepublishedAt=now - 30 * HOUR_MS,
            republishCount=5,
            queuedAtTimestamp=now - int(1.5 * HOUR_MS),
        )
        graph = _sweep_graph({ProgressStatus.QUEUED.value: [record]}, active_ids={"live"})

        with _stranded_env():
            assert await _run_stranded(graph, AsyncMock()) == 1

        assert graph.update_node.await_args_list[0].args[2]["republishCount"] == 1

    @pytest.mark.asyncio
    async def test_a_row_resent_before_the_counter_existed_counts_as_resent_once(self) -> None:
        graph = _sweep_graph(
            {ProgressStatus.QUEUED.value: [self._resent(1.5, None)]}, active_ids={"live"}
        )
        producer = AsyncMock()

        with _stranded_env():
            assert await _run_stranded(graph, producer) == 0

        producer.send_event.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_longer_minimum_age_is_never_shortened_by_the_cap(self) -> None:
        """An operator who set two days keeps two days between re-sends."""
        graph = _sweep_graph(
            {ProgressStatus.QUEUED.value: [self._resent(30, 3)]}, active_ids={"live"}
        )
        producer = AsyncMock()

        with _stranded_env(2 * 24 * 3600.0):
            assert await _run_stranded(graph, producer) == 0

        producer.send_event.assert_not_awaited()


class TestRateLimitedRecordsAreSentWhenTheirWaitEnds:
    """A record the handler put back in line because its source rate-limited
    it. Its event was acknowledged, so the sweep sends it once its
    ``retryNotBefore`` has passed: not before, not on the stranded rules."""

    @staticmethod
    def _waiting(now: int, **overrides: object) -> dict:
        fields = {
            "queuedAtTimestamp": now - 30 * 60_000,
            "retryNotBefore": now - 1000,
            "rateLimitedSince": now - 30 * 60_000,
            **overrides,
        }
        return TestRepublishStrandedRecords._old_record(**fields)

    @pytest.mark.asyncio
    async def test_sent_once_due_though_younger_than_the_minimum_age(self) -> None:
        now = get_epoch_timestamp_in_ms()
        graph = _sweep_graph({ProgressStatus.QUEUED.value: [self._waiting(now)]}, active_ids={"live"})
        producer = AsyncMock()

        with _stranded_env():
            assert await _run_stranded(graph, producer) == 1

        assert producer.send_event.await_args.kwargs["payload"]["recordId"] == "r1"
        claim = graph.update_node.await_args_list[0].args[2]
        # No stranded back-off; the pending-wait flag goes with the claim; retryNotBefore is the handler's own state and is never written here.
        assert set(claim) == {"lastRepublishedAt", "deferralPending"} and claim["deferralPending"] is None
        assert claim["lastRepublishedAt"] >= now

    @pytest.mark.asyncio
    async def test_a_record_set_aside_for_a_hold_is_sent_once_the_hold_ended(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app import plugins
        from app.modules.indexing.rate_limit_deferral import set_aside_updates
        from app.services.messaging.work_hold import WORK_HOLD

        hold = AsyncMock()
        monkeypatch.setitem(plugins._capabilities, WORK_HOLD, hold)
        old = TestRepublishStrandedRecords._old_record()
        row = {**old, **set_aside_updates(old, now_ms=get_epoch_timestamp_in_ms() - 120_000)}
        producer = AsyncMock()
        with _stranded_env():
            for held, sent in ((True, 0), (False, 1)):
                hold.held.return_value = held
                graph = _sweep_graph({ProgressStatus.QUEUED.value: [row]}, active_ids={"live"})
                assert await _run_stranded(graph, producer) == sent
        producer.send_event.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_record_handed_back_for_a_providers_wait_is_not_sent_before_it_ends(self) -> None:
        """``deferredUntilMs``: the record carries a provider's wait; the sweep leaves it to the broker's delayed message."""
        now = get_epoch_timestamp_in_ms()
        row = self._waiting(
            now, deferredUntilMs=now + HOUR_MS, retryNotBefore=None, rateLimitedSince=None, queuedAtTimestamp=now - 3 * HOUR_MS
        )
        graph = _sweep_graph({ProgressStatus.QUEUED.value: [row]}, active_ids={"live"})
        producer = AsyncMock()

        with _stranded_env():
            assert await _run_stranded(graph, producer) == 0

        producer.send_event.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_wait_set_while_the_sweep_was_looking_is_seen_under_the_lease(self) -> None:
        """The scan's snapshot has no wait; by the time the sweep holds the record's lease the consumer has handed it back for
        one. The record is read again before the claim is written or the event is sent."""
        now = get_epoch_timestamp_in_ms()
        row = self._waiting(now, retryNotBefore=None, rateLimitedSince=None, queuedAtTimestamp=now - 3 * HOUR_MS)
        graph = _sweep_graph({ProgressStatus.QUEUED.value: [row]}, active_ids={"live"})
        previous = graph.get_document.side_effect

        async def get_document(key, collection, **kwargs) -> dict:
            if collection == CollectionNames.RECORDS.value:
                return {**row, "deferredUntilMs": now + HOUR_MS}
            return previous(key, collection, **kwargs)

        graph.get_document = AsyncMock(side_effect=get_document)
        producer = AsyncMock()

        with _stranded_env():
            assert await _run_stranded(graph, producer) == 0

        producer.send_event.assert_not_awaited()
        graph.update_node.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failed_reread_under_the_lease_is_not_taken_for_no_wait(self) -> None:
        """A graph error reads as ``None`` unless the read is told to raise: the sweep must skip the record, not send another
        event while the broker may still hold the delayed one."""
        now = get_epoch_timestamp_in_ms()
        row = self._waiting(now, retryNotBefore=None, rateLimitedSince=None, queuedAtTimestamp=now - 3 * HOUR_MS)
        graph = _sweep_graph({ProgressStatus.QUEUED.value: [row]}, active_ids={"live"})
        previous = graph.get_document.side_effect

        async def get_document(key, collection, **kwargs) -> dict | None:
            if collection == CollectionNames.RECORDS.value:
                if kwargs.get("raise_on_error"):
                    raise ConnectionError("graph unavailable")
                return None  # what a provider answers for an unreadable record when not asked to raise
            return previous(key, collection, **kwargs)

        graph.get_document = AsyncMock(side_effect=get_document)
        producer = AsyncMock()

        with _stranded_env():
            assert await _run_stranded(graph, producer) == 0

        producer.send_event.assert_not_awaited()
        graph.update_node.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_not_sent_before_its_time(self) -> None:
        now = get_epoch_timestamp_in_ms()
        row = self._waiting(now, retryNotBefore=now + HOUR_MS, queuedAtTimestamp=1)
        graph = _sweep_graph({ProgressStatus.QUEUED.value: [row]}, active_ids={"live"})
        producer = AsyncMock()
        logger = MagicMock()

        with _stranded_env():
            assert await _run_stranded(graph, producer, logger=logger) == 0

        producer.send_event.assert_not_awaited()
        assert any("waiting out their source's rate limit" in c.args[0] for c in logger.info.call_args_list)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("offset", "sent"), [(-1000, 1), (HOUR_MS, 0)])
    async def test_an_oversized_queue_time_does_not_stop_the_sweep_or_the_wait(self, offset: int, sent: int) -> None:
        now = get_epoch_timestamp_in_ms()
        row = self._waiting(now, retryNotBefore=now + offset, queuedAtTimestamp=10**400)
        graph = _sweep_graph({ProgressStatus.QUEUED.value: [row]}, active_ids={"live"})
        producer = AsyncMock()

        with _stranded_env():
            assert await _run_stranded(graph, producer) == sent

    @pytest.mark.asyncio
    async def test_neither_the_queue_nor_the_duplicate_rule_holds_it_back(self) -> None:
        """Its own event is gone, and an earlier index left it an md5 and a vrid."""
        now = get_epoch_timestamp_in_ms()
        row = self._waiting(now, md5Checksum="abc", virtualRecordId="vr-1", version=1)
        graph = _sweep_graph({ProgressStatus.QUEUED.value: [row]}, active_ids={"live"})
        producer = AsyncMock()
        backlog = _lanes({"lane": now - 5 * HOUR_MS}, lambda payload: {"lane"})

        with _stranded_env():
            assert await _run_stranded(graph, producer, read_backlog=backlog) == 1

        assert producer.send_event.await_args.kwargs["event_type"] == EventTypes.REINDEX_RECORD.value
        backlog.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_inactive_connectors_record_is_left_to_its_own_sweep(self) -> None:
        now = get_epoch_timestamp_in_ms()
        graph = _sweep_graph({ProgressStatus.QUEUED.value: [self._waiting(now)]}, active_ids=set())
        producer = AsyncMock()

        with _stranded_env():
            assert await _run_stranded(graph, producer) == 0

        producer.send_event.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failed_send_puts_the_claim_back_for_the_next_pass(self) -> None:
        now = get_epoch_timestamp_in_ms()
        graph = _sweep_graph({ProgressStatus.QUEUED.value: [self._waiting(now)]}, active_ids={"live"})
        graph.update_node = AsyncMock(return_value=True)
        producer = AsyncMock()
        producer.send_event = AsyncMock(side_effect=RuntimeError("redis down"))

        with _stranded_env():
            assert await _run_stranded(graph, producer) == 0

        writes = [c.args[2] for c in graph.update_node.await_args_list]
        assert writes[1] == {"lastRepublishedAt": None, "deferralPending": None}      # put back as the row had them (the wait stays pending)

    @pytest.mark.asyncio
    async def test_once_sent_it_is_an_ordinary_waiting_record(self) -> None:
        now = get_epoch_timestamp_in_ms()
        row = self._waiting(now, lastRepublishedAt=now - 500)
        graph = _sweep_graph({ProgressStatus.QUEUED.value: [row]}, active_ids={"live"})
        producer = AsyncMock()

        with _stranded_env():
            assert await _run_stranded(graph, producer) == 0

        producer.send_event.assert_not_awaited()


class TestStrandedSweepSummary:
    @pytest.mark.asyncio
    async def test_one_line_per_pass_counts_what_happened_to_each_record(self) -> None:
        now = get_epoch_timestamp_in_ms()

        def row(key: str, connector: str, **fields) -> dict:
            return TestRepublishStrandedRecords._old_record(_key=key, connectorId=connector, **fields)

        records = [
            row("behind-1", "busy", queuedAtTimestamp=now - 3 * HOUR_MS),
            row("behind-2", "busy", queuedAtTimestamp=now - 3 * HOUR_MS),
            row("lost", "idle", queuedAtTimestamp=now - 3 * HOUR_MS),
            row("resent", "idle", queuedAtTimestamp=1, lastRepublishedAt=now - int(1.5 * HOUR_MS), republishCount=1),
            row("fresh", "idle", queuedAtTimestamp=now - 60_000),
            row("upload", "idle", origin="UPLOAD", queuedAtTimestamp=now - 3 * HOUR_MS),
        ]
        graph = _sweep_graph({ProgressStatus.QUEUED.value: records}, active_ids={"busy", "idle"})
        producer = AsyncMock()
        logger = MagicMock()
        backlog = _lanes(
            {"busy-lane": now - 5 * HOUR_MS},
            lambda payload: {"busy-lane"} if payload["connectorId"] == "busy" else {"idle-lane"},
        )

        with _stranded_env():
            assert await _run_stranded(graph, producer, read_backlog=backlog, logger=logger) == 1

        # Too young, and an upload: neither is the sweep's to consider.
        assert _sweep_summary(logger) == {
            "considered": 4, "still_queued": 2, "republished": 1, "backed_off": 1,
        }
        assert producer.send_event.await_args.kwargs["payload"]["recordId"] == "lost"

    @pytest.mark.asyncio
    async def test_an_unreadable_queue_is_said_on_the_summary_line(self) -> None:
        graph = _sweep_graph(
            {ProgressStatus.QUEUED.value: [TestRepublishStrandedRecords._old_record()]},
            active_ids={"live"},
        )
        logger = MagicMock()

        with _stranded_env():
            await _run_stranded(
                graph, read_backlog=AsyncMock(side_effect=TimeoutError("slow")), logger=logger
            )

        assert "queue not readable" in logger.log.call_args.args[-1]


class TestRecoveryAsksTheRecordConsumerForItsBacklog:
    @pytest.mark.asyncio
    async def test_the_sweep_reads_the_backlog_of_the_record_topic_from_the_consumer(self) -> None:
        from app.indexing_main import recover_in_progress_records
        from app.services.messaging.lanes.backlog import LaneBacklog

        now = get_epoch_timestamp_in_ms()
        container = _make_container()
        consumer = container.kafka_consumers[0][1]
        consumer.lane_backlog = AsyncMock(
            return_value=LaneBacklog("record-events", {"record-events.3": now - 5 * HOUR_MS})
        )
        behind = TestRepublishStrandedRecords._old_record(queuedAtTimestamp=now - 3 * HOUR_MS)

        async def _paged(
            collection, skip=0, limit=50, filters=None, sort_field=None, raise_on_error=False, after_key=None
        ) -> list[dict]:
            if collection != CollectionNames.RECORDS.value or skip:
                return []
            return [behind] if (filters or {}).get("indexingStatus") == ProgressStatus.QUEUED.value else []

        graph = AsyncMock()
        graph.get_documents_paginated = AsyncMock(side_effect=_paged)
        graph.get_org_apps = AsyncMock(return_value=[{"_key": behind["connectorId"]}])
        graph.get_waiting_record_page = AsyncMock(
            side_effect=lambda org_id, connector_id, status, after_key, limit, count_foreign=True: (
                [behind] if status == ProgressStatus.QUEUED.value and not after_key else []
            )
        )
        graph.get_document = AsyncMock(return_value={"isActive": True})
        graph.get_all_orgs = AsyncMock(return_value=[{"_key": "org-1"}])

        with _stranded_env():
            await recover_in_progress_records(container, graph)

        consumer.lane_backlog.assert_awaited_once_with("record-events")
        container.kafka_consumers[0][2].send_event.assert_not_awaited()


def _graph_with_orgs(*orgs: str) -> AsyncMock:
    graph = AsyncMock()
    graph.get_all_orgs = AsyncMock(return_value=[{"_key": o} for o in orgs])
    return graph


class TestLaneUpkeepInTheRecoveryPass:
    async def test_the_backlog_is_read_once_and_shared(self) -> None:
        from app.indexing_main import _read_once

        read = AsyncMock(return_value="backlog")
        once = _read_once(read)

        assert (await once(), await once()) == ("backlog", "backlog")
        read.assert_awaited_once()

    async def test_a_failed_read_fails_every_caller_the_same_way_without_reading_again(self) -> None:
        from app.indexing_main import _read_once

        read = AsyncMock(side_effect=ConnectionError("broker down"))
        once = _read_once(read)

        for _ in range(2):
            with pytest.raises(ConnectionError):
                await once()
        read.assert_awaited_once()

    async def test_with_hashing_upkeep_does_nothing(self) -> None:
        from app.indexing_main import _upkeep_lanes

        read = AsyncMock()
        with patch("app.indexing_main.lane_assignments_in_use", return_value=None), \
             patch("app.indexing_main.run_lane_upkeep", new_callable=AsyncMock) as upkeep:
            await _upkeep_lanes(
                graph_provider=_graph_with_orgs("org-1"), read_backlog=read, logger=MagicMock(),
            )

        upkeep.assert_not_awaited()
        read.assert_not_awaited()

    async def test_upkeep_gets_the_backlog_or_none_and_never_fails_the_pass(self) -> None:
        from app.indexing_main import _upkeep_lanes

        assignments = MagicMock()
        logger = MagicMock()
        with patch("app.indexing_main.lane_assignments_in_use", return_value=assignments), \
             patch(
                 "app.indexing_main.run_lane_upkeep",
                 new_callable=AsyncMock,
                 side_effect=RuntimeError("redis gone"),
             ) as upkeep:
            await _upkeep_lanes(
                graph_provider=_graph_with_orgs("org-2"),
                read_backlog=AsyncMock(side_effect=ConnectionError("broker down")),
                logger=logger,
            )

        assert upkeep.await_args.kwargs["backlog"] is None
        assert upkeep.await_args.kwargs["assignments"] is assignments
        assert upkeep.await_args.kwargs["org_ids"] == ["org-2"]      # the organisations are listed when the upkeep runs, not before the stale scan
        logger.warning.assert_called_once()


class TestSharedWorkerLoopShutdown:
    async def test_the_worker_loop_closes_after_every_consumer(self) -> None:
        from app.indexing_main import stop_kafka_consumers

        container = _make_container()
        order: list[str] = []
        consumer = MagicMock()
        consumer.stop = AsyncMock(side_effect=lambda: order.append("consumer"))
        container.kafka_consumers = [("record", consumer, None)]
        worker = MagicMock(spec=WorkerLoop)
        worker.aclose = AsyncMock(side_effect=lambda: order.append("worker"))
        container.worker_loop = worker

        await stop_kafka_consumers(container)

        assert order == ["consumer", "worker"]
        assert container.worker_loop is None


class TestSharedConsumerResourcesCloseLast:
    async def test_shared_resources_close_only_after_every_consumer_stops(self) -> None:
        """A stage consumer still stopping renews leases and re-queues through them."""
        from app.indexing_main import stop_kafka_consumers

        container = _make_container()
        order: list[str] = []
        leases = MagicMock()
        leases.cleanup = AsyncMock(side_effect=lambda: order.append("leases"))
        producer = MagicMock()
        producer.cleanup = AsyncMock(side_effect=lambda: order.append("producer"))
        record = MagicMock(concurrency_manager=leases, retry_manager=None)
        record.stop = AsyncMock(side_effect=lambda: order.append("record"))
        stage = MagicMock(concurrency_manager=leases, retry_manager=None)
        stage.stop = AsyncMock(side_effect=lambda: order.append("stage"))
        container.kafka_consumers = [("record", record, producer), ("pipeline.classify", stage, None)]
        container.worker_loop = None

        await stop_kafka_consumers(container)

        assert order == ["record", "stage", "leases", "producer"]

    async def test_a_resource_the_caller_owns_is_closed_once(self) -> None:
        from app.indexing_main import _stop_consumers_then_shared_resources

        shared = MagicMock()
        shared.cleanup = AsyncMock()
        consumer = MagicMock(concurrency_manager=shared, retry_manager=None)
        consumer.stop = AsyncMock()

        await _stop_consumers_then_shared_resources(
            [("record", consumer, None)], MagicMock(), also_close=(shared, None)
        )

        shared.cleanup.assert_awaited_once()

    async def test_the_consumers_drain_together_and_the_shared_resources_close_after_the_last(self) -> None:
        """Each consumer drains for up to SHUTDOWN_TASK_TIMEOUT: one after another, four of them outlast the
        process monitor's wait and the records still running are killed and counted as crashes."""
        from app.indexing_main import _stop_consumers_then_shared_resources

        order: list[str] = []
        stage_draining = asyncio.Event()
        tracker = MagicMock()
        tracker.cleanup = AsyncMock(side_effect=lambda: order.append("tracker"))

        async def record_stop() -> None:
            await settle(stage_draining.wait())  # returns only once the stage consumer drains alongside it
            order.append("record")

        async def stage_stop() -> None:
            stage_draining.set()
            order.append("stage")

        record = MagicMock(concurrency_manager=None, retry_manager=tracker, stop=record_stop)
        stage = MagicMock(concurrency_manager=None, retry_manager=tracker, stop=stage_stop)

        await _stop_consumers_then_shared_resources([("record", record), ("pipeline.classify", stage)], MagicMock())

        assert order == ["stage", "record", "tracker"]  # "record" only once "stage" had started, while it waited

    async def test_a_consumer_that_fails_to_stop_does_not_keep_the_others_running(self) -> None:
        from app.indexing_main import _stop_consumers_then_shared_resources

        logger = MagicMock()
        broken = MagicMock(concurrency_manager=None, retry_manager=None, stop=AsyncMock(side_effect=RuntimeError("x")))
        healthy = MagicMock(concurrency_manager=None, retry_manager=None, stop=AsyncMock())

        await _stop_consumers_then_shared_resources([("record", broken), ("priority", healthy)], logger)

        healthy.stop.assert_awaited_once()
        assert logger.error.call_args.args[1] == "record"

    async def test_a_cancel_from_one_consumers_stop_still_propagates_once_the_others_stopped(self) -> None:
        from app.indexing_main import _stop_consumers_then_shared_resources

        cancelled = MagicMock(concurrency_manager=None, retry_manager=None, stop=AsyncMock(side_effect=asyncio.CancelledError))
        healthy = MagicMock(concurrency_manager=None, retry_manager=None, stop=AsyncMock())

        with pytest.raises(asyncio.CancelledError):
            await _stop_consumers_then_shared_resources([("record", cancelled), ("priority", healthy)], MagicMock())
        healthy.stop.assert_awaited_once()


class TestWorkerLoopClosesAfterItsClients:
    async def test_the_lifespan_can_keep_the_worker_loop_for_the_clients_bound_to_it(self) -> None:
        from app.indexing_main import stop_kafka_consumers

        container = _make_container()
        consumer = MagicMock()
        consumer.stop = AsyncMock()
        container.kafka_consumers = [("record", consumer, None)]
        worker = MagicMock(spec=WorkerLoop)
        worker.aclose = AsyncMock()
        container.worker_loop = worker

        await stop_kafka_consumers(container, close_worker_loop=False)

        consumer.stop.assert_awaited_once()
        worker.aclose.assert_not_awaited()
        assert container.worker_loop is worker


class TestPipelineStageSweep:
    """The stage sweep reclaims abandoned running jobs with or without distributed concurrency."""

    async def _sweep(self, manager: object) -> AsyncMock:
        from app.indexing_main import (
            _STAGE_IN_PROGRESS_SWEEP_MS,
            _sweep_pipeline_stages,
        )

        container = MagicMock()
        runtime = _stage_runtime()
        runtime.coordinator.sweep = AsyncMock(return_value=MagicMock(republished=0, reclaimed=1, scanned=1))
        container.pipeline_runtime.return_value = runtime
        assert await _sweep_pipeline_stages(container, manager, MagicMock()) == 1  # type: ignore[arg-type]
        assert runtime.coordinator.sweep.await_args.kwargs["in_progress_older_than_ms"] == _STAGE_IN_PROGRESS_SWEEP_MS
        return runtime.coordinator.sweep

    async def test_without_a_lease_manager_running_jobs_are_reclaimed_on_age(self) -> None:
        sweep = await self._sweep(None)
        assert sweep.await_args.kwargs["is_job_active"] is None

    async def test_with_a_lease_manager_a_held_job_lease_keeps_the_job(self) -> None:
        manager = MagicMock(try_acquire=AsyncMock(return_value=False), release=AsyncMock())
        sweep = await self._sweep(manager)
        assert await sweep.await_args.kwargs["is_job_active"]("job-1") is True


class TestRecoveryBudget:
    """Recovery stops handing back a record that keeps failing, and has the handler end it."""

    MAX_ATTEMPTS = 3
    BACKSTOP = 4
    TRACKING_ID = "stale-recovery:r1:2"

    @pytest.fixture
    def tracker(self) -> "RetryManager":
        pytest.importorskip("fakeredis.aioredis")
        from fakeredis.aioredis import FakeRedis

        from app.services.messaging.retry_manager import RetryManager

        return RetryManager(MagicMock(), redis_client=FakeRedis())

    @pytest.fixture(autouse=True)
    def limits(self) -> "Iterator[None]":
        with patch("app.modules.indexing.recovery_budget.messaging_env") as env:
            env.max_delivery_attempts = self.MAX_ATTEMPTS
            env.redis_max_deliveries = self.BACKSTOP
            yield

    @staticmethod
    def _stuck(tracker: "RetryManager | None", **fields: object) -> tuple[MagicMock, MagicMock, AsyncMock]:
        record = {"_key": "r1", "recordName": "big.pdf", "version": 2, "orgId": "org1", **fields}
        container = _make_container()
        consumer = container.kafka_consumers[0][1]
        consumer.retry_manager = tracker
        sink = AsyncMock()
        consumer.disposition_sink = sink
        gp = _make_graph_provider()
        gp.get_nodes_by_filters = AsyncMock(return_value=[record])
        return container, gp, sink

    async def test_a_record_whose_recovered_attempts_failed_is_ended_by_the_handler(self, tracker) -> None:
        from app.indexing_main import recover_in_progress_records

        container, gp, sink = self._stuck(tracker)
        for _ in range(self.MAX_ATTEMPTS):
            await tracker.increment_and_check(self.TRACKING_ID, self.MAX_ATTEMPTS)

        await recover_in_progress_records(container, gp)

        container.kafka_consumers[0][2].send_event.assert_not_awaited()
        sink.on_recovery_exhausted.assert_awaited_once_with("r1", resume_enrichment=False)
        gp.update_node.assert_not_awaited()

    async def test_a_record_that_never_got_to_fail_is_ended_at_the_hand_back_limit(self, tracker) -> None:
        """Attempts that died before their failure was counted are still bounded."""
        from app.indexing_main import recover_in_progress_records

        container, gp, sink = self._stuck(tracker)
        producer = container.kafka_consumers[0][2]

        for _ in range(self.BACKSTOP + 2):
            await recover_in_progress_records(container, gp)

        assert producer.send_event.await_count == self.BACKSTOP
        assert await tracker.get_handbacks(self.TRACKING_ID) == self.BACKSTOP
        assert sink.on_recovery_exhausted.await_count == 2

    async def test_a_pass_that_cannot_publish_spends_nothing(self, tracker) -> None:
        """The record was never handed back, so it must not be given up for it."""
        from app.indexing_main import recover_in_progress_records

        container, gp, sink = self._stuck(tracker)
        container.kafka_consumers[0][2].send_event = AsyncMock(side_effect=ConnectionError("broker down"))

        for _ in range(self.BACKSTOP + 2):
            await recover_in_progress_records(container, gp)

        assert await tracker.get_handbacks(self.TRACKING_ID) == 0
        sink.on_recovery_exhausted.assert_not_awaited()

    async def test_with_record_leases_a_failed_status_write_still_counts_the_hand_back(self, tracker) -> None:
        """With leases the event is published before the status write: once out, it counts."""
        from app.indexing_main import recover_in_progress_records

        container, gp, sink = self._stuck(tracker, processingStartedAt=0)
        container.kafka_consumers[0][1].concurrency_manager = _FakeConcurrencyManager()
        gp.update_node = AsyncMock(side_effect=RuntimeError("graph write failed"))
        producer = container.kafka_consumers[0][2]

        for _ in range(self.BACKSTOP + 2):
            await recover_in_progress_records(container, gp)

        assert producer.send_event.await_count == self.BACKSTOP
        assert sink.on_recovery_exhausted.await_count == 2

    async def test_deliveries_the_consumer_counts_do_not_spend_hand_backs(self, tracker) -> None:
        """A consumer counts every delivery of the tracking id before it runs."""
        from app.indexing_main import recover_in_progress_records

        container, gp, sink = self._stuck(tracker)
        for _ in range(self.BACKSTOP * 2):
            await tracker.record_delivery(self.TRACKING_ID)

        await recover_in_progress_records(container, gp)

        container.kafka_consumers[0][2].send_event.assert_awaited_once()
        sink.on_recovery_exhausted.assert_not_awaited()

    async def test_an_indexed_record_only_ends_its_enrichment(self, tracker) -> None:
        from app.indexing_main import recover_in_progress_records

        container, gp, sink = self._stuck(
            tracker,
            indexingStatus=ProgressStatus.COMPLETED.value,
            extractionStatus=ProgressStatus.IN_PROGRESS.value,
            processingStartedAt=0,
        )

        async def enrichment_still_running(doc_id: str, collection: str, **_kwargs: object) -> dict | None:
            if collection == CollectionNames.RECORDS.value:
                return {**gp.get_nodes_by_filters.return_value[0]}
            return None

        gp.get_document = AsyncMock(side_effect=enrichment_still_running)
        for _ in range(self.MAX_ATTEMPTS):
            await tracker.increment_and_check(self.TRACKING_ID, self.MAX_ATTEMPTS)

        await recover_in_progress_records(container, gp)

        sink.on_recovery_exhausted.assert_awaited_once_with("r1", resume_enrichment=True)

    async def test_a_success_in_between_gives_the_record_a_new_budget(self, tracker) -> None:
        from app.indexing_main import recover_in_progress_records

        container, gp, sink = self._stuck(tracker)
        for _ in range(self.MAX_ATTEMPTS):
            await tracker.increment_and_check(self.TRACKING_ID, self.MAX_ATTEMPTS)
        await tracker.record_handback(self.TRACKING_ID)
        await tracker.clear(self.TRACKING_ID)

        await recover_in_progress_records(container, gp)

        container.kafka_consumers[0][2].send_event.assert_awaited_once()
        sink.on_recovery_exhausted.assert_not_awaited()

    async def test_a_new_version_of_the_record_has_its_own_budget(self, tracker) -> None:
        from app.indexing_main import recover_in_progress_records

        container, gp, sink = self._stuck(tracker, version=3)
        for _ in range(self.MAX_ATTEMPTS):
            await tracker.increment_and_check(self.TRACKING_ID, self.MAX_ATTEMPTS)

        await recover_in_progress_records(container, gp)

        container.kafka_consumers[0][2].send_event.assert_awaited_once()

    async def test_without_a_retry_tracker_recovery_always_requeues(self) -> None:
        from app.indexing_main import recover_in_progress_records

        container, gp, sink = self._stuck(None)

        for _ in range(self.BACKSTOP + 2):
            await recover_in_progress_records(container, gp)

        assert container.kafka_consumers[0][2].send_event.await_count == self.BACKSTOP + 2
        sink.on_recovery_exhausted.assert_not_awaited()

    async def test_without_a_sink_to_end_it_recovery_keeps_requeueing(self, tracker) -> None:
        from app.indexing_main import recover_in_progress_records

        container, gp, _sink = self._stuck(tracker)
        container.kafka_consumers[0][1].disposition_sink = None
        for _ in range(self.MAX_ATTEMPTS):
            await tracker.increment_and_check(self.TRACKING_ID, self.MAX_ATTEMPTS)

        await recover_in_progress_records(container, gp)

        container.kafka_consumers[0][2].send_event.assert_awaited_once()


class TestStopKafkaConsumersClosesRecordHandler:
    async def test_record_handler_redis_is_released(self) -> None:
        """The handler caches one Redis client for edge-build coordination;
        shutdown has to release it."""
        from app.indexing_main import stop_kafka_consumers

        mock_container = _make_container()
        mock_container.kafka_consumers = []
        handler = MagicMock()
        handler.aclose = AsyncMock()
        mock_container.record_event_handler = handler

        await stop_kafka_consumers(mock_container)

        handler.aclose.assert_awaited_once()

    async def test_a_container_without_a_handler_is_fine(self) -> None:
        from app.indexing_main import stop_kafka_consumers

        class Container:
            pass
        c = Container()
        c.logger = MagicMock(return_value=MagicMock())

        await stop_kafka_consumers(c)


class TestSweepsRunUnderEachOrganisation:
    """The sweeps after the record scan read and write under the organisation they are given, and none runs without one."""

    @staticmethod
    def _graph(orgs: dict[str, list[dict]]) -> AsyncMock:
        from app.core.org_context import current_org_id

        seen: list[tuple[str, str]] = []
        graph = AsyncMock()
        graph.seen = seen
        graph.get_all_orgs = AsyncMock(return_value=[{"_key": o} for o in orgs])

        async def paged(collection, skip=0, limit=50, filters=None, sort_field=None, raise_on_error=False, **_: object) -> list[dict]:
            org = current_org_id()          # raises, as the PostgreSQL store does, when no organisation is bound
            seen.append((collection, org))
            if skip:
                return []
            return [r for r in orgs[org] if r["orgId"] == (filters or {}).get("orgId") and r.get("indexingStatus") == (filters or {}).get("indexingStatus")]

        graph.get_documents_paginated = AsyncMock(side_effect=paged)
        graph.get_document = AsyncMock(return_value={"isActive": False})
        graph.get_org_apps = AsyncMock(return_value=[{"_key": "c"}])

        async def waiting(org_id, connector_id, status, after_key, limit, count_foreign=True) -> list[dict]:
            seen.append(("waiting", current_org_id()))
            return [r for r in orgs[current_org_id()] if r["orgId"] == org_id and r["connectorId"] == connector_id and r.get("indexingStatus") == status]

        graph.get_waiting_record_page = AsyncMock(side_effect=waiting)

        async def update_node(key, collection, fields, *a, **k: object) -> bool:
            seen.append(("update:" + key, current_org_id()))
            return True

        graph.update_node = AsyncMock(side_effect=update_node)
        return graph

    @pytest.mark.asyncio
    async def test_the_inactive_connector_sweep_updates_each_record_under_its_own_org(self) -> None:
        from app.core.org_context import for_org
        from app.indexing_main import _sweep_queued_records_for_inactive_connectors

        rec = lambda o: {"_key": f"r-{o}", "orgId": o, "connectorId": "c", "origin": "CONNECTOR", "indexingStatus": "QUEUED"}  # noqa: E731
        graph = self._graph({"o1": [rec("o1")], "o2": [rec("o2")]})
        for org in ("o1", "o2"):
            with for_org(org, job="test"):
                assert await _sweep_queued_records_for_inactive_connectors(graph_provider=graph, logger=MagicMock(), page_size=10, org_id=org) == 1
        updates = {(k, o) for k, o in graph.seen if k.startswith("update:")}
        assert updates == {("update:r-o1", "o1"), ("update:r-o2", "o2")}

    @pytest.mark.asyncio
    async def test_a_sweep_without_an_org_context_reads_nothing(self) -> None:
        from app.core.org_context import MissingOrgContext
        from app.indexing_main import _sweep_queued_records_for_inactive_connectors

        graph = self._graph({"o1": []})
        with pytest.raises(MissingOrgContext):
            await _sweep_queued_records_for_inactive_connectors(graph_provider=graph, logger=MagicMock(), page_size=10, org_id="o1")

    @pytest.mark.asyncio
    async def test_the_orphan_sweep_keeps_a_cursor_for_each_org(self) -> None:
        import app.indexing_main as m
        from app.core.org_context import for_org

        m._orphan_sweep_cursor = {}
        mapping = lambda o, i: {"_key": f"v{o}{i}", "orgId": o}  # noqa: E731
        calls: list[tuple[str, str | None]] = []

        async def paged(org_id, after_key, limit) -> list[dict]:
            from app.core.org_context import current_org_id
            calls.append((current_org_id(), after_key))
            return [mapping(org_id, i) for i in range(limit)] if not after_key else []

        graph = AsyncMock()
        graph.get_virtual_record_mappings_page = AsyncMock(side_effect=paged)
        graph.get_virtual_record_ids_in_use = AsyncMock(side_effect=lambda v, **k: set(v))
        for org in ("o1", "o2"):
            with for_org(org, job="test"):
                await m._sweep_orphaned_virtual_record_mappings(graph_provider=graph, pipeline=MagicMock(), logger=MagicMock(), page_size=3, org_id=org)
        assert set(m._orphan_sweep_cursor) == {"o1", "o2"}
        assert all(o in ("o1", "o2") for o, _ in calls)
        m._orphan_sweep_cursor = {}

    @pytest.mark.asyncio
    async def test_lane_upkeep_reads_every_orgs_connectors_and_frees_only_a_lane_found_in_none(self) -> None:
        from app.modules.indexing import lane_upkeep

        apps = {"o1": [{"_key": "c1", "type": "SLACK", "scope": "team", "orgId": "o1"}], "o2": [{"_key": "c2", "type": "SLACK", "scope": "team", "orgId": "o2"}]}

        async def paged(collection, skip=0, limit=50, filters=None, **_: object) -> list[dict]:
            from app.core.org_context import current_org_id
            org = current_org_id()
            return [] if skip else [a for a in apps[org] if a["orgId"] == filters["orgId"]]

        graph = AsyncMock()
        graph.get_documents_paginated = AsyncMock(side_effect=paged)
        found = await lane_upkeep._read_apps(graph, MagicMock(), ["o1", "o2"])
        assert set(found) == {"c1", "c2"}
        assert await lane_upkeep._read_apps(graph, MagicMock(), []) is None      # no organisation to read under: nothing is freed


class TestOnePassFailingForAnOrganisationDoesNotStopTheOthers:
    @pytest.mark.asyncio
    async def test_a_sweep_that_raises_for_one_org_still_runs_for_the_later_ones(self) -> None:
        from app.indexing_main import recover_in_progress_records

        container = _make_container()
        graph = _graph_with_orgs("org-a", "org-b")
        graph.get_documents_paginated = AsyncMock(return_value=[])
        seen: list[str] = []

        async def sweep(*, org_id: str, **_: object) -> int:
            seen.append(org_id)
            if org_id == "org-a":
                raise RuntimeError("a provider bug")
            return 0

        with patch("app.indexing_main._sweep_queued_records_for_inactive_connectors", side_effect=sweep), _stranded_env():
            await recover_in_progress_records(container, graph)

        assert seen == ["org-a", "org-b"]


class TestAFailedOrganisationListingIsNotAnEmptyInstall:
    @pytest.mark.asyncio
    async def test_the_listing_asks_the_store_to_raise(self) -> None:
        from app.indexing_main import _all_org_ids

        graph = _graph_with_orgs("org-a")
        assert await _all_org_ids(graph) == ["org-a"]
        assert all(c.kwargs.get("raise_on_error") is True for c in graph.get_all_orgs.await_args_list)

    @pytest.mark.asyncio
    async def test_a_pass_whose_listing_fails_says_so_and_does_not_raise(self) -> None:
        from app.indexing_main import recover_in_progress_records

        graph = _graph_with_orgs("org-a")
        graph.get_all_orgs = AsyncMock(side_effect=RuntimeError("graph unavailable"))
        graph.get_documents_paginated = AsyncMock(return_value=[])
        sweep = AsyncMock(return_value=0)
        container = _make_container()
        with patch("app.indexing_main._sweep_queued_records_for_inactive_connectors", sweep), _stranded_env():
            await recover_in_progress_records(container, graph)
        sweep.assert_not_awaited()
        assert any("could not be listed" in str(c.args[0]) for c in container.logger.return_value.warning.call_args_list)


class TestOneOrganisationsStaleScanFailingDoesNotStopTheOthers:
    @pytest.mark.asyncio
    async def test_the_scan_of_the_next_organisation_and_the_later_passes_still_run(self) -> None:
        from app.indexing_main import recover_in_progress_records

        container = _make_container()
        graph = _graph_with_orgs("org-a", "org-b")
        scanned: list[str] = []

        async def read(collection: str, *, filters: dict | None = None, **_: object) -> list[dict]:
            org = (filters or {}).get("orgId")
            if filters and filters.get("indexingStatus") == "IN_PROGRESS":
                scanned.append(org)
                if org == "org-a":
                    raise RuntimeError("a graph read failed")
            return []

        graph.get_documents_paginated = AsyncMock(side_effect=read)
        queued = AsyncMock(return_value=0)
        with patch("app.indexing_main._sweep_queued_records_for_inactive_connectors", queued), _stranded_env():
            await recover_in_progress_records(container, graph)

        assert scanned == ["org-a", "org-b"]
        assert [c.kwargs["org_id"] for c in queued.await_args_list] == ["org-a", "org-b"]


class TestMappingsThatNameNoOrganisation:
    @staticmethod
    def _graph(pages: list[list[dict]], *, in_use: set[str] | None = None, trashed: set[str] | None = None) -> AsyncMock:
        graph = AsyncMock()
        graph.get_virtual_record_mappings_page = AsyncMock(side_effect=lambda org_id, after_key, limit: pages.pop(0))

        async def used(vrids: list[str], *, visibility: object = None) -> set[str]:
            return (trashed or set()) & set(vrids) if visibility is not None else (in_use or set()) & set(vrids)

        graph.get_virtual_record_ids_in_use = AsyncMock(side_effect=used)
        return graph

    @staticmethod
    def _pipeline(owners: dict[str, set[str]], outcomes: dict[str, str] | None = None) -> tuple[MagicMock, list[tuple[str, str | None]]]:
        from app.core import org_context

        cleaned: list[tuple[str, str | None]] = []
        pipeline = MagicMock()
        pipeline.orgs_holding_points = AsyncMock(side_effect=lambda vrid: owners.get(vrid, set()))
        pipeline.release_orphan_mapping = AsyncMock(return_value=True)

        async def rewrite(vrid: str) -> str:
            cleaned.append((vrid, org_context.current_org_id()))
            return (outcomes or {}).get(vrid, "deleted")

        pipeline.rewrite_or_delete_vector_membership = rewrite
        return pipeline, cleaned

    @pytest.mark.asyncio
    async def test_each_owning_organisations_points_are_cleaned_for_that_virtual_record_only_and_the_row_goes_with_the_last(self) -> None:
        import app.indexing_main as m

        m._unscoped_mapping_cursor = ""
        page = [{"_key": "bare"}, {"_key": "scoped", "orgId": "o1"}, {"_key": "marked", "orgNotResolved": True}, {"_key": "used"}, {"_key": "trash"}, {"_key": "empty"}]
        graph = self._graph([page], in_use={"used"}, trashed={"trash"})
        pipeline, cleaned = self._pipeline({"bare": {"o2", "o1"}, "used": {"o1"}, "trash": {"o1"}})
        swept = await m._clean_mappings_without_org(graph_provider=graph, pipeline=pipeline, logger=MagicMock(), page_size=10)
        assert cleaned == [("bare", "o1"), ("bare", "o2")]               # only that virtual record, once under each owner
        pipeline.release_orphan_mapping.assert_awaited_once_with("empty")      # no points left: the row goes at once
        assert swept == 2

    @pytest.mark.asyncio
    async def test_a_row_another_organisation_still_holds_points_of_is_kept(self) -> None:
        import app.indexing_main as m

        m._unscoped_mapping_cursor = ""
        pipeline, cleaned = self._pipeline({"bare": {"o1", "o2"}}, {"bare": "kept"})
        swept = await m._clean_mappings_without_org(graph_provider=self._graph([[{"_key": "bare"}]]), pipeline=pipeline, logger=MagicMock(), page_size=10)
        assert cleaned == [("bare", "o1"), ("bare", "o2")] and swept == 0

    @pytest.mark.asyncio
    async def test_a_mapping_that_cannot_be_cleaned_does_not_stop_the_others(self) -> None:
        import app.indexing_main as m

        m._unscoped_mapping_cursor = ""
        pipeline, cleaned = self._pipeline({"good": {"o1"}})
        pipeline.orgs_holding_points = AsyncMock(side_effect=[RuntimeError("points unreadable"), {"o1"}])
        logger = MagicMock()
        swept = await m._clean_mappings_without_org(graph_provider=self._graph([[{"_key": "bad"}, {"_key": "good"}]]), pipeline=pipeline, logger=logger, page_size=10)
        assert cleaned == [("good", "o1")] and swept == 1 and logger.error.call_count == 1

    @pytest.mark.asyncio
    async def test_the_recovery_pass_reaches_the_rows_that_name_no_organisation(self) -> None:
        """Through the real entry point: the per-organisation scan never lists such a row, so this fails if the unscoped pass stops being run."""
        import app.indexing_main as m
        from app.indexing_main import recover_in_progress_records

        m._unscoped_mapping_cursor = ""
        container = _make_container()
        pipeline, cleaned = self._pipeline({"bare": {"org-a"}})
        container.indexing_pipeline = MagicMock(return_value=pipeline)
        graph = _graph_with_orgs("org-a")

        async def mappings(org_id: str | None, after_key: str | None, limit: int) -> list[dict]:
            return [{"_key": "bare"}] if org_id is None and not after_key else []

        graph.get_virtual_record_mappings_page = AsyncMock(side_effect=mappings)
        graph.get_documents_paginated = AsyncMock(return_value=[])
        graph.get_virtual_record_ids_in_use = AsyncMock(return_value=set())
        with _stranded_env():
            await recover_in_progress_records(container, graph)
        assert cleaned == [("bare", "org-a")]

    @pytest.mark.asyncio
    async def test_a_store_that_keeps_every_row_under_an_org_has_none_to_look_for(self) -> None:
        import app.indexing_main as m
        from app.core.org_context import SystemContextNotAllowed

        m._unscoped_mapping_cursor = ""
        graph = AsyncMock()
        graph.get_virtual_record_mappings_page = AsyncMock(side_effect=SystemContextNotAllowed("x"))
        pipeline, cleaned = self._pipeline({})
        logger = MagicMock()
        assert await m._clean_mappings_without_org(graph_provider=graph, pipeline=pipeline, logger=logger, page_size=10) == 0
        assert cleaned == [] and logger.warning.call_count == 0 and logger.error.call_count == 0


class TestRefreshIntentRecovery:
    """Stale recovery and a Force reindex request held on the record (``modules/indexing/refresh_intent``)."""

    @staticmethod
    def _request() -> dict:
        from app.modules.indexing import refresh_intent as ri
        from app.utils.time_conversion import get_epoch_timestamp_in_ms

        return ri.intent_fields("req-1", get_epoch_timestamp_in_ms() - 1000)

    async def test_a_recovered_record_that_holds_a_request_is_sent_as_that_refresh(self) -> None:
        from app.indexing_main import recover_in_progress_records

        container = _make_container()
        gp = _make_graph_provider()
        gp.get_nodes_by_filters = AsyncMock(return_value=[
            {"_key": "r1", "recordName": "a.pdf", "version": 2, "virtualRecordId": "v1", "orgId": "org1", **self._request()},
        ])
        await recover_in_progress_records(container, gp)
        payload = container.kafka_consumers[0][2].send_event.await_args.kwargs["payload"]
        assert (payload["forceReindex"], payload["refreshPaidOutputs"], payload["refreshIntentId"]) == (True, True, "req-1")
        assert payload["refreshFromIntent"] is True

    async def test_a_recovered_record_without_a_request_is_sent_plain(self) -> None:
        from app.indexing_main import recover_in_progress_records

        container = _make_container()
        gp = _make_graph_provider()
        gp.get_nodes_by_filters = AsyncMock(return_value=[{"_key": "r1", "recordName": "a.pdf", "version": 2, "orgId": "org1"}])
        await recover_in_progress_records(container, gp)
        payload = container.kafka_consumers[0][2].send_event.await_args.kwargs["payload"]
        assert "refreshPaidOutputs" not in payload and "refreshIntentId" not in payload

    async def _connector_off(self, connector: dict | None, **fields: object) -> MagicMock:
        from app.indexing_main import recover_in_progress_records

        container = _make_container()
        gp = _make_graph_provider()
        gp.update_node_fields_if_match = AsyncMock(return_value=True)
        gp.get_nodes_by_filters = AsyncMock(return_value=[
            {"_key": "r1", "recordName": "a.pdf", "connectorId": "c1", "origin": "CONNECTOR", **fields},
        ])
        gp.get_document = AsyncMock(side_effect=_document_lookup(gp, connector=connector))
        await recover_in_progress_records(container, gp)
        return gp

    @pytest.mark.parametrize("connector", [{"isActive": False}, None], ids=["off", "removed"])
    async def test_a_connector_off_ends_the_request_without_writing_the_fields_into_the_status_write(
        self, connector: dict | None,
    ) -> None:
        from app.modules.indexing import refresh_intent as ri

        gp = await self._connector_off(connector, **self._request())
        updates = gp.update_node.await_args_list[0].args[2]
        assert updates["indexingStatus"] == ProgressStatus.AUTO_INDEX_OFF.value
        assert ri.ID_FIELD not in updates and ri.AT_FIELD not in updates      # never nulls: a closed schema refuses them
        call = gp.update_node_fields_if_match.await_args_list[0]
        assert call.args[3] == {ri.ID_FIELD: "req-1"} and tuple(call.kwargs["unset"]) == ri.CLEARED_FIELDS

    @pytest.mark.parametrize("connector", [{"isActive": False}, None], ids=["off", "removed"])
    async def test_a_connector_off_for_a_record_with_no_request_adds_no_field_and_no_clear(
        self, connector: dict | None,
    ) -> None:
        from app.modules.indexing import refresh_intent as ri

        gp = await self._connector_off(connector)
        updates = gp.update_node.await_args_list[0].args[2]
        assert ri.ID_FIELD not in updates and ri.AT_FIELD not in updates
        gp.update_node_fields_if_match.assert_not_awaited()
