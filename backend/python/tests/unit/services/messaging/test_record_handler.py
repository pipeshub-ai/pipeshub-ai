"""Unit tests for app.services.messaging.kafka.handlers.record.RecordEventHandler."""

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncGenerator, AsyncIterator
from typing import Any
from unittest.mock import (
    ANY,
    AsyncMock,
    MagicMock,
    PropertyMock,
    create_autospec,
    patch,
)

import aiohttp
import pytest

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    EventTypes,
    MimeTypes,
    OriginTypes,
    ProgressStatus,
    RecordTypes,
)
from app.exceptions.indexing_exceptions import (
    BlockContainerValidationError,
    DocumentProcessingError,
    IndexingError,
    VectorStoreError,
)
from app.models.entities import FIELDS_ONLY_RECORD_TYPES, is_fields_only
from app.modules.indexing import deleted_org, run_copy
from app.modules.indexing.connector_off_events import (
    SameBytesSkipPending,
    indexed_checksum_fields,
    note_run_checksum,
)
from app.modules.pipeline import duplicates
from app.modules.pipeline.first_use import first_use_event
from app.services.graph_db.conditions import Cond, holds
from app.services.graph_db.interface.graph_db_provider import (
    copy_enrichment_fields,
)
from app.services.messaging.config import (
    IndexingEvent,
    PipelineEvent,
    PipelineEventData,
    StreamMessage,
)
from app.services.messaging.consumer_concurrency import (
    ParseAdmissionTimeout,
    backstop_give_up_reason,
)
from app.services.messaging.error_classifier import MessageErrorType
from app.services.messaging.kafka.handlers import record as record_module
from app.services.messaging.kafka.handlers.record import (
    DUPLICATE_RECONCILE_PENDING_FIELD,
    RecordEventHandler,
    logged_file_type,
)
from app.services.vector_db.rebuild_state import (
    PHASE_CHECKED,
    PHASE_FAILED,
    PHASE_READY,
)
from app.utils import indexing_timing, user_errors
from app.utils.user_errors import CONNECTOR_OFF, INDEXING_STOPPED
from tests.support.platform_event_capture import event_calls
from tests.support.record_handler import make_record_handler
from tests.support.settle import settle
from tests.unit.attempt_start import attempt_start_via

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_make_handler = make_record_handler


@pytest.fixture(autouse=True)
def _the_organization_is_there(monkeypatch: pytest.MonkeyPatch) -> None:
    """The handler asks once whether a record's organization is deleted and remembers it for a while. Remembered from the start here, so that
    no test's scripted reads depend on which test ran before it."""
    monkeypatch.setitem(deleted_org._cache, "org-1", (float("inf"), False))


async def _collect_noted(handler, event_type, payload) -> tuple[list, dict]:
    """The events, and the facts the handler noted for the record's index.end line."""
    timeline, token = indexing_timing.begin_record(payload.get("recordId"))
    try:
        events = await _collect_events(handler, event_type, payload)
        return events, dict(timeline.facts)
    finally:
        indexing_timing.end_record(timeline, token, outcome="ok")


async def _collect_events(handler, event_type, payload):
    """Collect the events process_event yields, less the announcement of the download.

    START_DOWNLOAD is for the consumer's admission; it says nothing about the
    outcome these tests assert on, and every record now yields one.
    """
    events = []
    async for event in handler.process_event(event_type, payload):
        if event.event != IndexingEvent.START_DOWNLOAD:
            events.append(event)
    return events


# ===================================================================
# process_event -- missing / empty event type
# ===================================================================

class TestProcessEventEdgeCases:
    """Tests for missing event type and missing record_id."""

    @pytest.mark.asyncio
    async def test_missing_event_type_dead_letters_in_one_attempt(self):
        """Terminal, not transient.

        Returning bare made the consumer raise "Handler ended without
        INDEXING_COMPLETE", which classifies as transient — three deliveries of
        a message no retry can fix. It still dead-letters (a producer bug should
        be visible), just immediately.
        """
        from app.exceptions.indexing_exceptions import ProcessingError
        from app.services.messaging.error_classifier import (
            MessageErrorClassifier,
            MessageErrorType,
        )

        handler = _make_handler()
        with pytest.raises(ProcessingError) as exc:
            await _collect_events(handler, "", {"recordId": "r1"})

        assert (
            MessageErrorClassifier.classify_by_exception(exc.value)
            == MessageErrorType.TERMINAL
        )

    @pytest.mark.asyncio
    async def test_none_event_type_dead_letters_in_one_attempt(self):
        from app.exceptions.indexing_exceptions import ProcessingError

        handler = _make_handler()
        with pytest.raises(ProcessingError):
            await _collect_events(handler, None, {"recordId": "r1"})

    @pytest.mark.asyncio
    async def test_missing_record_id_dead_letters_in_one_attempt(self):
        from app.exceptions.indexing_exceptions import ProcessingError

        handler = _make_handler()
        with pytest.raises(ProcessingError):
            await _collect_events(
                handler, EventTypes.NEW_RECORD.value, {"mimeType": "text/plain"}
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("event_type", [EventTypes.UPDATE_RECORD.value, EventTypes.REINDEX_RECORD.value])
async def test_nonreconciled_update_does_not_rewrite_before_work(event_type: str) -> None:
    """The record still holds its vrid, so taking its points out first only rewrote their membership. Nothing
    leaves the vector store before the work: the old points go once the record has moved to its new vrid."""
    handler = _make_handler()
    handler.event_processor.graph_provider.get_document = AsyncMock(
        return_value=_vector_only_graph_doc(virtualRecordId="saved-by-attempt-1")
    )
    pipeline = handler.event_processor.processor.indexing_pipeline
    pipeline.bulk_delete_embeddings = AsyncMock()
    # A folder record is settled as soon as the handler is past the point where the vectors used to go.
    handler.event_processor.graph_provider.get_document = AsyncMock(
        return_value=_vector_only_graph_doc(virtualRecordId="saved-by-attempt-1", isFile=False)
    )

    events = await _collect_events(
        handler,
        event_type,
        {
            "recordId": "rec-1",
            "orgId": "org-1",
            "virtualRecordId": "vrid-in-the-message",
            "mimeType": MimeTypes.XLSX.value,
            "extension": "xlsx",
        },
    )

    assert [e.event for e in events] == [IndexingEvent.PARSING_COMPLETE, IndexingEvent.INDEXING_COMPLETE]
    pipeline.bulk_delete_embeddings.assert_not_awaited()


# ===================================================================
# Bulk delete event
# ===================================================================

class TestBulkDeleteEvent:
    """Tests for bulkDeleteRecords event type."""

    @pytest.mark.asyncio
    async def test_bulk_delete_success(self):
        handler = _make_handler()
        pipeline = handler.event_processor.processor.indexing_pipeline
        pipeline.bulk_delete_embeddings = AsyncMock(
            return_value={"virtual_record_ids_processed": 3}
        )

        payload = {"virtualRecordIds": ["vr1", "vr2", "vr3"]}
        events = await _collect_events(handler, EventTypes.BULK_DELETE_RECORDS.value, payload)

        assert len(events) == 2
        assert events[0].event == "parsing_complete"
        assert events[0].data.record_id == "bulk_delete"
        assert events[0].data.count == 3
        assert events[1].event == "indexing_complete"
        pipeline.bulk_delete_embeddings.assert_awaited_once_with(["vr1", "vr2", "vr3"], org_id=None)

    @pytest.mark.asyncio
    async def test_bulk_delete_empty_list(self):
        handler = _make_handler()
        pipeline = handler.event_processor.processor.indexing_pipeline
        pipeline.bulk_delete_embeddings = AsyncMock(
            return_value={"virtual_record_ids_processed": 0}
        )

        payload = {"virtualRecordIds": []}
        events = await _collect_events(handler, EventTypes.BULK_DELETE_RECORDS.value, payload)

        assert len(events) == 2
        assert events[0].data.count == 0

    @pytest.mark.asyncio
    async def test_a_refused_purge_is_not_acked(self):
        """`bulk_delete_embeddings` reports success=False when no managed
        collection resolved: nothing was deleted, and the mapping rows were
        kept on purpose because they are the only handle the orphan sweeper
        has on those points. Completing the message here would ack that as
        done and strip the handle.
        """
        from app.exceptions.indexing_exceptions import IndexingError

        handler = _make_handler()
        pipeline = handler.event_processor.processor.indexing_pipeline
        pipeline.bulk_delete_embeddings = AsyncMock(
            return_value={"virtual_record_ids_deleted": 0, "success": False}
        )

        with pytest.raises(IndexingError, match="did not complete"):
            await _collect_events(
                handler,
                EventTypes.BULK_DELETE_RECORDS.value,
                {"virtualRecordIds": ["vr1"]},
            )

    @pytest.mark.asyncio
    async def test_a_refused_purge_through_the_connector_path_is_not_acked(self):
        """The VRID purge forwards the same flag, so the connector-scoped
        route must refuse identically."""
        from app.exceptions.indexing_exceptions import IndexingError

        handler = _make_handler()
        pipeline = handler.event_processor.processor.indexing_pipeline
        pipeline.purge_connector_by_virtual_record_ids = AsyncMock(
            return_value={"action": "filtered_delete", "success": False}
        )

        with pytest.raises(IndexingError, match="did not complete"):
            await _collect_events(
                handler,
                EventTypes.BULK_DELETE_RECORDS.value,
                {"virtualRecordIds": ["vr1"], "connectorId": "conn-1"},
            )

    @pytest.mark.asyncio
    async def test_a_drop_result_still_completes(self):
        """The purge's drop and noop results carry no success key at all;
        `.get("success") is False` must not read that absence as failure."""
        handler = _make_handler()
        pipeline = handler.event_processor.processor.indexing_pipeline
        pipeline.purge_connector_by_virtual_record_ids = AsyncMock(
            return_value={"action": "drop_collection", "collections": ["drive_records"]}
        )

        events = await _collect_events(
            handler,
            EventTypes.BULK_DELETE_RECORDS.value,
            {"virtualRecordIds": ["vr1"], "connectorId": "conn-1"},
        )

        assert len(events) == 2

    @pytest.mark.asyncio
    async def test_a_successful_purge_still_completes(self):
        handler = _make_handler()
        pipeline = handler.event_processor.processor.indexing_pipeline
        pipeline.bulk_delete_embeddings = AsyncMock(
            return_value={"virtual_record_ids_processed": 1, "success": True}
        )

        events = await _collect_events(
            handler,
            EventTypes.BULK_DELETE_RECORDS.value,
            {"virtualRecordIds": ["vr1"]},
        )

        assert len(events) == 2

    @pytest.mark.asyncio
    async def test_bulk_delete_with_connector_id_routes_through_the_vrid_purge(self):
        """A connector-scoped payload builds a DeleteContext and goes through
        the registry-driven VRID purge, not the bare bulk_delete_embeddings call.

        This is the *fallback* event: bulkDeleteRecords still means "delete
        exactly these VRIDs", and only deleteConnectorEmbeddings purges by
        membership."""
        from app.services.vector_db.strategy import DeleteContext

        handler = _make_handler()
        pipeline = handler.event_processor.processor.indexing_pipeline
        pipeline.purge_connector_by_virtual_record_ids = AsyncMock(
            return_value={"action": "filtered_delete", "virtual_record_ids_processed": 2}
        )
        pipeline.bulk_delete_embeddings = AsyncMock()

        payload = {
            "virtualRecordIds": ["vr1", "vr2"],
            "connectorId": "conn-1",
            "connectorName": "GOOGLE_DRIVE",
            "orgId": "org-1",
        }
        events = await _collect_events(handler, EventTypes.BULK_DELETE_RECORDS.value, payload)

        assert len(events) == 2
        pipeline.bulk_delete_embeddings.assert_not_awaited()
        pipeline.purge_connector_by_virtual_record_ids.assert_awaited_once()
        call_args = pipeline.purge_connector_by_virtual_record_ids.call_args
        ctx = call_args.args[0]
        assert isinstance(ctx, DeleteContext)
        assert ctx.org_id == "org-1"
        assert ctx.connector_id == "conn-1"
        assert ctx.connector_name == "GOOGLE_DRIVE"
        assert call_args.args[1] == ["vr1", "vr2"]


class TestDeleteConnectorEmbeddingsEvent:
    """Routing for the membership-based connector purge.

    The two cleanup events are told apart by eventType alone. Discriminating on
    a payload key instead would make an old consumer read the connector-scoped
    shape as an empty id list and *ack* it, silently leaving a deleted
    connector's embeddings in place.
    """

    @pytest.mark.asyncio
    async def test_routes_to_the_membership_purge_with_dead_group_ids(self):
        from app.services.vector_db.strategy import DeleteContext

        handler = _make_handler()
        pipeline = handler.event_processor.processor.indexing_pipeline
        pipeline.purge_connector = AsyncMock(
            return_value={"action": "membership_delete", "success": True}
        )
        pipeline.purge_connector_by_virtual_record_ids = AsyncMock()
        pipeline.bulk_delete_embeddings = AsyncMock()

        events = await _collect_events(
            handler,
            EventTypes.DELETE_CONNECTOR_EMBEDDINGS.value,
            {
                "orgId": "org-1",
                "connectorId": "conn-1",
                "connectorName": "GOOGLE_DRIVE",
                "recordGroupIds": ["rg-1", "rg-2"],
            },
        )

        assert len(events) == 2
        pipeline.bulk_delete_embeddings.assert_not_awaited()
        pipeline.purge_connector_by_virtual_record_ids.assert_not_awaited()
        pipeline.purge_connector.assert_awaited_once()
        ctx = pipeline.purge_connector.call_args.args[0]
        assert isinstance(ctx, DeleteContext)
        assert ctx.org_id == "org-1"
        assert ctx.connector_id == "conn-1"
        assert ctx.connector_name == "GOOGLE_DRIVE"
        # The connector's own groups went with it; without them a surviving
        # shared point keeps pointing at groups that no longer exist.
        assert pipeline.purge_connector.call_args.args[1] == ["rg-1", "rg-2"]

    @pytest.mark.asyncio
    async def test_a_payload_carrying_vrids_still_takes_the_membership_path(self):
        """eventType decides, not the keys. A stray virtualRecordIds must not
        silently switch the event back to the id-shipping route."""
        handler = _make_handler()
        pipeline = handler.event_processor.processor.indexing_pipeline
        pipeline.purge_connector = AsyncMock(return_value={"success": True})
        pipeline.purge_connector_by_virtual_record_ids = AsyncMock()

        await _collect_events(
            handler,
            EventTypes.DELETE_CONNECTOR_EMBEDDINGS.value,
            {"connectorId": "conn-1", "virtualRecordIds": ["vr1"]},
        )

        pipeline.purge_connector.assert_awaited_once()
        pipeline.purge_connector_by_virtual_record_ids.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_missing_connector_id_dead_letters_rather_than_retrying(self):
        """A producer bug no retry can fix, so it must classify TERMINAL."""
        from app.exceptions.indexing_exceptions import ProcessingError

        handler = _make_handler()
        pipeline = handler.event_processor.processor.indexing_pipeline
        pipeline.purge_connector = AsyncMock()

        with pytest.raises(ProcessingError, match="connectorId"):
            await _collect_events(
                handler,
                EventTypes.DELETE_CONNECTOR_EMBEDDINGS.value,
                {"orgId": "org-1"},
            )
        pipeline.purge_connector.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_refused_purge_is_not_acked(self):
        from app.exceptions.indexing_exceptions import IndexingError

        handler = _make_handler()
        pipeline = handler.event_processor.processor.indexing_pipeline
        pipeline.purge_connector = AsyncMock(return_value={"success": False})

        with pytest.raises(IndexingError, match="did not complete"):
            await _collect_events(
                handler,
                EventTypes.DELETE_CONNECTOR_EMBEDDINGS.value,
                {"connectorId": "conn-1"},
            )


class TestDeleteConnectorEntitiesEvent:
    """Connector entity cleanup runs here, in a handler that is retried and
    dead-lettered, instead of inline in the connector service (KG-45)."""

    @staticmethod
    def _handler_with_store(store: AsyncMock) -> MagicMock:
        handler = _make_handler()
        handler.event_processor.sink_orchestrator = MagicMock(entity_vector_store=store)
        handler.event_processor.graph_provider.get_taxonomy_entity_membership = AsyncMock(return_value={})
        return handler

    @pytest.mark.asyncio
    async def test_runs_the_cleanup_with_the_payload_groups_and_graph_membership(self) -> None:
        store = AsyncMock()
        handler = self._handler_with_store(store)
        events = await _collect_events(
            handler, EventTypes.DELETE_CONNECTOR_ENTITIES.value,
            {"orgId": "org-1", "connectorId": "conn-1", "recordGroupIds": ["rg-1"]},
        )
        assert len(events) == 2
        kwargs = store.delete_entities_by_connector.await_args.kwargs
        assert (kwargs["org_id"], kwargs["connector_id"], kwargs["record_group_ids"]) == ("org-1", "conn-1", ["rg-1"])
        await kwargs["membership_lookup"]([{"id": "t1", "type": "topic"}])
        handler.event_processor.graph_provider.get_taxonomy_entity_membership.assert_awaited_once_with(
            [{"id": "t1", "type": "topic"}], "org-1",
        )

    @pytest.mark.asyncio
    async def test_unknown_groups_reach_the_store_as_none(self) -> None:
        store = AsyncMock()
        handler = self._handler_with_store(store)
        await _collect_events(
            handler, EventTypes.DELETE_CONNECTOR_ENTITIES.value,
            {"orgId": "org-1", "connectorId": "conn-1", "recordGroupIds": None},
        )
        assert store.delete_entities_by_connector.await_args.kwargs["record_group_ids"] is None

    @pytest.mark.asyncio
    async def test_a_failure_is_retried_not_acked(self) -> None:
        from app.exceptions.indexing_exceptions import IndexingError

        store = AsyncMock()
        store.delete_entities_by_connector = AsyncMock(side_effect=RuntimeError("vector db down"))
        handler = self._handler_with_store(store)
        with pytest.raises(IndexingError, match="conn-1"):
            await _collect_events(
                handler, EventTypes.DELETE_CONNECTOR_ENTITIES.value,
                {"orgId": "org-1", "connectorId": "conn-1", "recordGroupIds": []},
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("payload", [{"orgId": "org-1"}, {"connectorId": "conn-1"}])
    async def test_a_payload_without_ids_dead_letters(self, payload) -> None:
        from app.exceptions.indexing_exceptions import ProcessingError

        store = AsyncMock()
        handler = self._handler_with_store(store)
        with pytest.raises(ProcessingError):
            await _collect_events(handler, EventTypes.DELETE_CONNECTOR_ENTITIES.value, payload)
        store.delete_entities_by_connector.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_without_an_entity_store_the_cleanup_is_retried_not_acked(self) -> None:
        """Acking would leave the deleted connector's points for good."""
        from app.exceptions.indexing_exceptions import IndexingError, ProcessingError

        handler = _make_handler()
        handler.event_processor.sink_orchestrator = None
        with pytest.raises(IndexingError) as raised:
            await _collect_events(
                handler, EventTypes.DELETE_CONNECTOR_ENTITIES.value, {"orgId": "o", "connectorId": "c"},
            )
        assert not isinstance(raised.value, ProcessingError)  # retryable, not terminal

    @pytest.mark.asyncio
    async def test_a_finished_cleanup_clears_its_pending_intent(self) -> None:
        store = AsyncMock()
        handler = self._handler_with_store(store)
        handler.config_service.delete_config = AsyncMock(return_value=True)
        handler.config_service.list_keys_in_directory = AsyncMock(side_effect=lambda prefix: [f"{prefix}r"])
        handler.config_service.get_config = AsyncMock(side_effect=lambda key, *_a, **_k: {"orgId": "o", "connectorId": "c", "requestedAt": 1} if "/pending/o/" in key else None)
        await _collect_events(
            handler, EventTypes.DELETE_CONNECTOR_ENTITIES.value, {"orgId": "o", "connectorId": "c"},
        )
        handler.config_service.delete_config.assert_awaited_once_with("/services/entityCleanup/pending/o/c/r")

    @pytest.mark.asyncio
    async def test_a_delete_recorded_while_the_cleanup_runs_stays_pending(self) -> None:
        prefix = "/services/entityCleanup/pending/o/c/"
        kv = {f"{prefix}first": {"orgId": "o", "connectorId": "c", "requestedAt": 1}}

        async def clean(**_kw: object) -> None:
            kv[f"{prefix}second"] = {"orgId": "o", "connectorId": "c", "requestedAt": 2}

        store = AsyncMock()
        store.delete_entities_by_connector = AsyncMock(side_effect=clean)
        handler = self._handler_with_store(store)
        config = handler.config_service
        config.list_keys_in_directory = AsyncMock(side_effect=lambda directory: [k for k in kv if k.startswith(directory)])
        config.get_config = AsyncMock(side_effect=lambda key, *_a, **_k: kv.get(key))
        config.delete_config = AsyncMock(side_effect=lambda key: kv.pop(key, None) is not None)
        await _collect_events(
            handler, EventTypes.DELETE_CONNECTOR_ENTITIES.value, {"orgId": "o", "connectorId": "c"},
        )
        assert list(kv) == [f"{prefix}second"]

    @pytest.mark.asyncio
    async def test_a_failed_cleanup_keeps_its_pending_intent(self) -> None:
        from app.exceptions.indexing_exceptions import IndexingError

        store = AsyncMock()
        store.delete_entities_by_connector = AsyncMock(side_effect=RuntimeError("down"))
        handler = self._handler_with_store(store)
        handler.config_service.delete_config = AsyncMock(return_value=True)
        with pytest.raises(IndexingError):
            await _collect_events(
                handler, EventTypes.DELETE_CONNECTOR_ENTITIES.value, {"orgId": "o", "connectorId": "c"},
            )
        handler.config_service.delete_config.assert_not_awaited()


class TestSyncVectorMembershipEvent:
    @pytest.mark.asyncio
    async def test_sync_membership_rewrites_and_never_deletes(self):
        """A move must not be able to drop embeddings.

        bulk_delete_embeddings deletes points whenever the graph lookup comes
        back empty, so routing a membership sync through it makes any lookup
        blip destructive.
        """
        handler = _make_handler()
        processor = handler.event_processor
        processor.sync_vector_membership = AsyncMock()
        pipeline = processor.processor.indexing_pipeline
        pipeline.bulk_delete_embeddings = AsyncMock()
        pipeline.delete_points_for_virtual_record = AsyncMock()
        pipeline.rewrite_or_delete_vector_membership = AsyncMock()

        events = await _collect_events(
            handler,
            EventTypes.SYNC_VECTOR_MEMBERSHIP.value,
            {"virtualRecordId": "vr-1", "orgId": "org-1"},
        )

        assert len(events) == 2
        processor.sync_vector_membership.assert_awaited_once_with("vr-1")
        pipeline.bulk_delete_embeddings.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_sync_membership_skips_missing_vrid(self):
        handler = _make_handler()
        processor = handler.event_processor
        processor.sync_vector_membership = AsyncMock()
        pipeline = processor.processor.indexing_pipeline
        pipeline.bulk_delete_embeddings = AsyncMock()
        pipeline.delete_points_for_virtual_record = AsyncMock()

        events = await _collect_events(
            handler,
            EventTypes.SYNC_VECTOR_MEMBERSHIP.value,
            {"orgId": "org-1"},
        )

        assert len(events) == 2
        processor.sync_vector_membership.assert_not_awaited()
        pipeline.bulk_delete_embeddings.assert_not_awaited()


class TestRequestCodeEdges:
    """The publish side: which finished record asks for a repo's edge build."""

    @staticmethod
    def _record(**overrides) -> dict:
        record = {
            "_key": "record-1",
            "connectorName": "GitLab",
            "connectorId": "connector-1",
            "orgId": "org-1",
            "recordGroupId": "repo-1-code-repository",
            "indexingStatus": ProgressStatus.COMPLETED.value,
        }
        record.update(overrides)
        return record

    @staticmethod
    async def _request(handler, record, *, unfinished=False, pending=False, claimed=True) -> tuple:
        graph_provider = handler.event_processor.graph_provider
        graph_provider.get_document = AsyncMock(return_value=record)
        graph_provider.has_nodes_by_filters = AsyncMock(return_value=unfinished)
        graph_provider.get_nodes_by_filters = AsyncMock(
            return_value=[{"lastEdgeBuildAt": 1700, "edgeBuildPending": pending}]
        )
        graph_provider.upsert_sync_point = AsyncMock()

        redis = MagicMock()
        redis.set = AsyncMock(return_value=claimed)
        redis.aclose = AsyncMock()
        with patch(
            "app.services.messaging.kafka.handlers.record.redis_from_config_service",
            AsyncMock(return_value=redis),
        ):
            await handler._request_code_edge_build_if_repo_drained("record-1")
        return graph_provider, redis

    @pytest.mark.asyncio
    async def test_a_drained_repo_asks_for_its_build(self) -> None:
        handler = _make_handler()

        await self._request(handler, self._record())

        handler.producer.send_event.assert_awaited_once_with(
            topic="code-graph-events",
            event_type=EventTypes.BUILD_CODE_EDGES.value,
            payload={
                "orgId": "org-1",
                "connectorId": "connector-1",
                "recordGroupId": "repo-1-code-repository",
            },
            key="repo-1-code-repository",
        )

    @pytest.mark.asyncio
    async def test_a_repo_still_indexing_asks_for_nothing(self) -> None:
        handler = _make_handler()

        await self._request(handler, self._record(), unfinished=True)

        handler.producer.send_event.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failed_last_file_still_asks(self) -> None:
        """The regression the COMPLETED-only trigger had: a repo whose final
        file dies terminally is drained, and nobody else is left to notice."""
        handler = _make_handler()

        await self._request(
            handler, self._record(indexingStatus=ProgressStatus.FAILED.value)
        )

        handler.producer.send_event.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_non_code_record_asks_for_nothing(self) -> None:
        handler = _make_handler()

        await self._request(handler, self._record(connectorName="Slack"))

        handler.producer.send_event.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_the_tail_of_a_repo_asks_only_once(self) -> None:
        """Several of the last files each finish and each see a drained group."""
        handler = _make_handler()

        await self._request(handler, self._record(), claimed=False)

        handler.producer.send_event.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_request_after_the_claimed_build_ran_is_published(self) -> None:
        """B3: the claimed build started and settled inside the window, so nothing in
        flight reads this request; it used to wait for the reconciler's sweep."""
        handler = _make_handler()
        graph_provider = handler.event_processor.graph_provider
        graph_provider.get_document = AsyncMock(return_value=self._record())
        graph_provider.has_nodes_by_filters = AsyncMock(return_value=False)
        graph_provider.get_nodes_by_filters = AsyncMock(return_value=[{
            "edgeBuildStatus": "ready", "edgeBuildPending": False,
            "lastEdgeBuildAt": int(time.time() * 1000) - 5_000,
        }])
        graph_provider.upsert_sync_point = AsyncMock()
        redis = MagicMock()
        redis.set = AsyncMock(return_value=False)
        redis.aclose = AsyncMock()
        with patch(
            "app.services.messaging.kafka.handlers.record.redis_from_config_service",
            AsyncMock(return_value=redis),
        ):
            await handler._request_code_edge_build_if_repo_drained("record-1")

        handler.producer.send_event.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_request_while_the_claimed_build_runs_is_left_to_it(self) -> None:
        """A running build reads the fresh request id when it settles and goes again."""
        handler = _make_handler()
        graph_provider = handler.event_processor.graph_provider
        graph_provider.get_document = AsyncMock(return_value=self._record())
        graph_provider.has_nodes_by_filters = AsyncMock(return_value=False)
        graph_provider.get_nodes_by_filters = AsyncMock(return_value=[{
            "edgeBuildStatus": "building", "edgeBuildPending": False,
            "lastEdgeBuildAt": int(time.time() * 1000) - 5_000,
        }])
        graph_provider.upsert_sync_point = AsyncMock()
        redis = MagicMock()
        redis.set = AsyncMock(return_value=False)
        redis.aclose = AsyncMock()
        with patch(
            "app.services.messaging.kafka.handlers.record.redis_from_config_service",
            AsyncMock(return_value=redis),
        ):
            await handler._request_code_edge_build_if_repo_drained("record-1")

        handler.producer.send_event.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_lost_request_gets_past_the_dedupe_window(self) -> None:
        """Pending with no fresh request stamp: the last ask was lost."""
        handler = _make_handler()

        await self._request(handler, self._record(), pending=True, claimed=False)

        handler.producer.send_event.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_the_tail_after_the_first_ask_is_still_deduped(self) -> None:
        """The first tail record marks the repo pending before publishing, so
        the rest must not read that mark as a lost request -- they still
        record that they asked, but do not publish again."""
        handler = _make_handler()
        graph_provider = handler.event_processor.graph_provider
        graph_provider.get_document = AsyncMock(return_value=self._record())
        graph_provider.has_nodes_by_filters = AsyncMock(return_value=False)
        graph_provider.get_nodes_by_filters = AsyncMock(return_value=[{
            "edgeBuildPending": True,
            "edgeBuildRequestedAt": int(time.time() * 1000),
        }])
        graph_provider.upsert_sync_point = AsyncMock()
        redis = MagicMock()
        redis.set = AsyncMock(return_value=False)
        redis.aclose = AsyncMock()
        with patch(
            "app.services.messaging.kafka.handlers.record.redis_from_config_service",
            AsyncMock(return_value=redis),
        ):
            await handler._request_code_edge_build_if_repo_drained("record-1")

        handler.producer.send_event.assert_not_awaited()
        mark = graph_provider.upsert_sync_point.await_args.kwargs["sync_point_data"]
        assert mark["edgeBuildPending"] is True and mark["edgeBuildRequestId"]

    @pytest.mark.asyncio
    async def test_a_redis_outage_still_leaves_the_repo_marked_owed(self) -> None:
        """The mark used to be written after the Redis claim, so a Redis outage
        left nothing for the reconciler to find (O-4)."""
        handler = _make_handler()
        graph_provider = handler.event_processor.graph_provider
        graph_provider.get_document = AsyncMock(return_value=self._record())
        graph_provider.has_nodes_by_filters = AsyncMock(return_value=False)
        graph_provider.get_nodes_by_filters = AsyncMock(return_value=[])
        graph_provider.upsert_sync_point = AsyncMock()
        with patch(
            "app.services.messaging.kafka.handlers.record.redis_from_config_service",
            AsyncMock(side_effect=ConnectionError("redis down")),
        ):
            await handler._request_code_edge_build_if_repo_drained("record-1")

        mark = graph_provider.upsert_sync_point.await_args.kwargs["sync_point_data"]
        assert mark["edgeBuildPending"] is True
        handler.producer.send_event.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_every_ask_gets_a_new_request_id(self) -> None:
        """A running build tells "asked again" from "the request I started
        under" by this id, not by comparing two services' clocks."""
        handler = _make_handler()
        first, _ = await self._request(handler, self._record())
        a = first.upsert_sync_point.await_args.kwargs["sync_point_data"]["edgeBuildRequestId"]
        second, _ = await self._request(handler, self._record(), claimed=False)
        b = second.upsert_sync_point.await_args.kwargs["sync_point_data"]["edgeBuildRequestId"]
        assert a and b and a != b

    @pytest.mark.asyncio
    async def test_deleting_a_code_file_asks_for_its_repos_build(self) -> None:
        """The record is gone when its delete is handled, so the repo comes
        from the event; deletions used to ask for nothing (R-4)."""
        handler = _make_handler()
        graph_provider = handler.event_processor.graph_provider
        graph_provider.has_nodes_by_filters = AsyncMock(return_value=False)
        graph_provider.get_nodes_by_filters = AsyncMock(return_value=[])
        graph_provider.upsert_sync_point = AsyncMock()
        redis = MagicMock()
        redis.set = AsyncMock(return_value=True)
        redis.aclose = AsyncMock()
        with patch(
            "app.services.messaging.kafka.handlers.record.redis_from_config_service",
            AsyncMock(return_value=redis),
        ):
            await handler._request_code_edge_build_for_deleted({
                "recordId": "record-1", "orgId": "org-1", "connectorId": "connector-1",
                "recordGroupId": "repo-1-code-repository", "connectorName": "GitLab",
            })

        assert graph_provider.upsert_sync_point.await_args.kwargs["sync_point_key"] == (
            "repo-1-code-repository/code-edge-build")
        handler.producer.send_event.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_deleting_a_code_file_whose_names_were_not_kept_asks_for_a_full_build(self) -> None:
        """An incremental build starts from records updated since the last one,
        and a deleted record is not among them (R-3); without the names the
        file defined it cannot find the files that called into it."""
        handler = _make_handler()
        graph_provider = handler.event_processor.graph_provider
        graph_provider.has_nodes_by_filters = AsyncMock(return_value=True)
        graph_provider.get_nodes_by_filters = AsyncMock(return_value=[])
        graph_provider.upsert_sync_point = AsyncMock()
        await handler._request_code_edge_build_for_deleted({
            "recordId": "record-1", "orgId": "org-1", "connectorId": "connector-1",
            "recordGroupId": "repo-1-code-repository", "connectorName": "GitLab",
        })
        # Written even though other files are still indexing: the build that
        # runs when they finish asks only for an incremental one.
        mark = graph_provider.upsert_sync_point.await_args.kwargs["sync_point_data"]
        assert mark["edgeBuildFullRequestId"]
        handler.producer.send_event.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_deleting_a_code_file_whose_names_were_kept_asks_for_an_incremental_build(self) -> None:
        handler = _make_handler()
        graph_provider = handler.event_processor.graph_provider
        graph_provider.has_nodes_by_filters = AsyncMock(return_value=True)
        graph_provider.get_nodes_by_filters = AsyncMock(return_value=[{"syncPointKey": "k"}])
        graph_provider.upsert_sync_point = AsyncMock()
        await handler._request_code_edge_build_for_deleted({
            "recordId": "record-1", "orgId": "org-1", "connectorId": "connector-1",
            "recordGroupId": "repo-1-code-repository", "connectorName": "GitLab",
        })
        assert graph_provider.get_nodes_by_filters.await_args.kwargs["filters"] == {
            "orgId": "org-1", "recordId": "record-1", "syncDataPointType": "codeEdgeDeletedFile",
        }
        for call in graph_provider.upsert_sync_point.await_args_list:
            assert "edgeBuildFullRequestId" not in call.kwargs["sync_point_data"]

    @pytest.mark.asyncio
    async def test_an_unreadable_deleted_file_record_asks_for_a_full_build(self) -> None:
        handler = _make_handler()
        graph_provider = handler.event_processor.graph_provider
        graph_provider.has_nodes_by_filters = AsyncMock(return_value=True)
        graph_provider.get_nodes_by_filters = AsyncMock(side_effect=RuntimeError("graph down"))
        graph_provider.upsert_sync_point = AsyncMock()
        await handler._request_code_edge_build_for_deleted({
            "recordId": "record-1", "orgId": "org-1", "connectorId": "connector-1",
            "recordGroupId": "repo-1-code-repository", "connectorName": "GitLab",
        })
        mark = graph_provider.upsert_sync_point.await_args.kwargs["sync_point_data"]
        assert mark["edgeBuildFullRequestId"]

    @pytest.mark.asyncio
    async def test_an_edited_file_does_not_ask_for_a_full_build(self) -> None:
        handler = _make_handler()
        graph_provider, _ = await self._request(handler, self._record())
        for call in graph_provider.upsert_sync_point.await_args_list:
            assert "edgeBuildFullRequestId" not in call.kwargs["sync_point_data"]

    @pytest.mark.asyncio
    async def test_disabled_code_graph_asks_for_nothing(self, monkeypatch) -> None:
        from app.modules.code_graph import enabled
        monkeypatch.setattr(enabled, "CODE_GRAPH_ENABLED", False)
        handler = _make_handler()
        await handler._request_code_edge_build_for_deleted({
            "recordId": "record-1", "orgId": "org-1", "connectorId": "connector-1",
            "recordGroupId": "repo-1-code-repository", "connectorName": "GitLab",
        })
        handler.event_processor.graph_provider.upsert_sync_point.assert_not_awaited()
        handler.producer.send_event.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_deleting_anything_else_asks_for_nothing(self) -> None:
        handler = _make_handler()
        await handler._request_code_edge_build_for_deleted({
            "recordId": "r", "orgId": "o", "connectorId": "c", "recordGroupId": "g",
            "connectorName": "Slack",
        })
        handler.event_processor.graph_provider.upsert_sync_point.assert_not_awaited()
        handler.producer.send_event.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_abandoned_last_file_still_asks_for_the_build(self) -> None:
        """A discarded message marks its record FAILED, which is terminal: if it
        was the repo's last file, nothing else would ask (O-4)."""
        handler = _make_handler()
        record = self._record(indexingStatus=ProgressStatus.QUEUED.value)
        graph_provider = handler.event_processor.graph_provider
        graph_provider.get_document = AsyncMock(return_value=record)
        graph_provider.compare_and_set_indexing_status = AsyncMock(return_value=True)
        handler._RecordEventHandler__update_document_status = AsyncMock(return_value=record)
        handler._request_code_edge_build_if_repo_drained = AsyncMock()
        message = StreamMessage(eventType="newRecord", payload={"recordId": "record-1"})

        await handler.on_message_abandoned(message, reason="retries exhausted", attempts=3)

        handler._request_code_edge_build_if_repo_drained.assert_awaited_once_with("record-1", record)

    @pytest.mark.asyncio
    async def test_marks_the_repo_as_owed_before_asking(self) -> None:
        """So a request that dies in the broker leaves a mark, not nothing."""
        handler = _make_handler()

        graph_provider, _ = await self._request(handler, self._record())

        kwargs = graph_provider.upsert_sync_point.await_args.kwargs
        assert kwargs["sync_point_key"] == "repo-1-code-repository/code-edge-build"
        assert kwargs["sync_point_data"]["edgeBuildPending"] is True
        assert isinstance(kwargs["sync_point_data"]["edgeBuildRequestedAt"], int)

    @pytest.mark.asyncio
    async def test_a_failure_while_asking_never_reaches_the_record(self) -> None:
        """The record indexed fine; asking for edges must not report otherwise."""
        handler = _make_handler()
        handler.event_processor.graph_provider.get_document = AsyncMock(
            side_effect=RuntimeError("graph down")
        )

        await handler._request_code_edge_build_if_repo_drained("record-1")

        handler.logger.exception.assert_called()

    @pytest.mark.asyncio
    async def test_an_outage_logs_one_traceback_then_one_recovery_line(self) -> None:
        """O-12: one failed request per code file used to log a traceback each."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_document = AsyncMock(side_effect=RuntimeError("graph down"))

        for record_id in ("r1", "r2", "r3"):
            await handler._request_code_edge_build_if_repo_drained(record_id)
        assert handler.logger.exception.call_count == 1
        assert handler._edge_request_failures == 3

        handler._edge_request_succeeded()
        handler.logger.warning.assert_called_once()
        assert "3 failed" in handler.logger.warning.call_args.args[0] % handler.logger.warning.call_args.args[1:]
        assert handler._edge_request_failures == 0

    @pytest.mark.asyncio
    async def test_a_non_code_record_in_hand_costs_no_reads(self) -> None:
        """Every record on the platform reaches this; only code ones may read."""
        handler = _make_handler()
        handler.event_processor.graph_provider.get_document = AsyncMock()

        await handler._request_code_edge_build_if_repo_drained(
            "record-1", self._record(connectorName="Slack")
        )

        handler.event_processor.graph_provider.get_document.assert_not_awaited()
        handler.producer.send_event.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_stale_copy_of_a_code_record_is_re_read(self) -> None:
        """On the failure path the copy in scope predates the status write, so
        one that still reads IN_PROGRESS there may well be terminal by now."""
        handler = _make_handler()
        stale = self._record(indexingStatus=ProgressStatus.IN_PROGRESS.value)

        graph_provider = handler.event_processor.graph_provider
        graph_provider.get_document = AsyncMock(
            return_value=self._record(indexingStatus=ProgressStatus.FAILED.value)
        )
        graph_provider.has_nodes_by_filters = AsyncMock(return_value=False)
        graph_provider.get_nodes_by_filters = AsyncMock(return_value=[])
        graph_provider.upsert_sync_point = AsyncMock()
        redis = MagicMock()
        redis.set = AsyncMock(return_value=True)
        redis.aclose = AsyncMock()
        with patch(
            "app.services.messaging.kafka.handlers.record.redis_from_config_service",
            AsyncMock(return_value=redis),
        ):
            await handler._request_code_edge_build_if_repo_drained("record-1", stale)

        graph_provider.get_document.assert_awaited_once()
        handler.producer.send_event.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_without_a_producer_nothing_is_asked_for(self) -> None:
        handler = _make_handler()
        handler.producer = None
        handler.event_processor.graph_provider.get_document = AsyncMock()

        await handler._request_code_edge_build_if_repo_drained("record-1")

        handler.event_processor.graph_provider.get_document.assert_not_awaited()


def _vector_only_graph_doc(**overrides):
    doc = {
        "_key": "rec-1",
        "id": "rec-1",
        "orgId": "org-1",
        "recordName": "doc.txt",
        "recordType": RecordTypes.FILE.value,
        "externalRecordId": "ext-1",
        "version": 1,
        "origin": OriginTypes.CONNECTOR.value,
        "connectorName": "KB",
        "connectorId": "conn-1",
        "virtualRecordId": "vr-1",
        "mimeType": MimeTypes.PLAIN_TEXT.value,
        "indexingStatus": ProgressStatus.NOT_STARTED.value,
        "extractionStatus": ProgressStatus.NOT_STARTED.value,
        "isFile": True,
    }
    doc.update(overrides)
    return doc


def _blob_with_blocks():
    return {
        "block_containers": {
            "blocks": [{"index": 0, "type": "text", "data": "hello"}],
            "block_groups": [],
        }
    }


class TestDeleteVectorCollectionEvent:
    @pytest.fixture(autouse=True)
    def _persisted_strategy(self, monkeypatch) -> None:
        self.resolve_strategy = AsyncMock(return_value="single")
        monkeypatch.setattr(record_module, "resolve_persisted_strategy_name", self.resolve_strategy)

    @staticmethod
    def _handler_with_vector_store(embedding_size=1024):
        """Handler whose sink exposes a VectorStore-shaped double.

        ``spec=VectorStore`` is the point of the fixture: a bare MagicMock
        accepts any attribute, so a test written against a method that no
        longer exists on the real class would keep passing while production
        raised AttributeError.
        """
        from app.modules.transformers.vectorstore import VectorStore

        handler = _make_handler()
        sink = MagicMock()
        sink.vector_store = MagicMock(spec=VectorStore)
        sink.vector_store.get_embedding_model_instance = AsyncMock(return_value=False)
        sink.vector_store.embedding_size = embedding_size
        sink.vector_store.model_name = "BAAI/bge-m3"
        sink.entity_vector_store = MagicMock(reset_collection=AsyncMock(return_value=True))
        handler.event_processor.sink_orchestrator = sink
        registry = AsyncMock()
        registry.recreate_records_collections = AsyncMock(return_value=["records"])
        handler.event_processor.processor.indexing_pipeline.collection_registry = registry
        return handler, sink, registry

    @pytest.mark.asyncio
    async def test_recreates_every_managed_collection_and_marks_ready(self):
        handler, sink, registry = self._handler_with_vector_store()

        with patch(
            "app.services.messaging.kafka.handlers.record.mark_cleanup_phase",
            new_callable=AsyncMock,
        ) as mark:
            events = await _collect_events(
                handler,
                EventTypes.DELETE_VECTOR_COLLECTION.value,
                {"requestedByOrgId": "org-1"},
            )

        assert [e.event for e in events] == ["parsing_complete", "indexing_complete"]
        sink.entity_vector_store.reset_collection.assert_awaited_once()  # the entity index is reset with the records collections
        registry.release_orphan_pins.assert_awaited_once()
        assert events[0].data.record_id == "delete_vector_collection"
        # The dimension comes from the live model, not the manifest: this event
        # fires precisely because the model (and so the width) changed.
        # The persisted strategy, read fresh: a rebuild is how the strategy is changed, so the collections of the old one are dropped.
        registry.recreate_records_collections.assert_awaited_once_with(
            1024, current_strategy="single", embedding_model="BAAI/bge-m3",
        )
        self.resolve_strategy.assert_awaited_once_with(handler.config_service, handler.logger)
        assert mark.await_args.args[1] == PHASE_READY

    @pytest.mark.asyncio
    async def test_unresolvable_strategy_marks_failed_and_drops_nothing(self) -> None:
        handler, _sink, registry = self._handler_with_vector_store()
        self.resolve_strategy.side_effect = RuntimeError("strategy env contradicts the persisted one")

        with patch(
            "app.services.messaging.kafka.handlers.record.mark_cleanup_phase",
            new_callable=AsyncMock,
        ) as mark, pytest.raises(RuntimeError, match="contradicts"):
            await _collect_events(
                handler,
                EventTypes.DELETE_VECTOR_COLLECTION.value,
                {"requestedByOrgId": "org-1"},
            )

        registry.recreate_records_collections.assert_not_awaited()
        assert mark.await_args.args[1] == PHASE_FAILED

    @pytest.mark.asyncio
    async def test_missing_vector_store_marks_failed(self):
        """The cleanup job polls for a phase; a silent raise makes it wait out
        its whole deadline with no explanation."""
        handler = _make_handler()
        handler.event_processor.sink_orchestrator = None

        with patch(
            "app.services.messaging.kafka.handlers.record.mark_cleanup_phase",
            new_callable=AsyncMock,
        ) as mark, pytest.raises(IndexingError):
            await _collect_events(
                handler,
                EventTypes.DELETE_VECTOR_COLLECTION.value,
                {"requestedByOrgId": "org-1"},
            )

        assert mark.await_args.args[1] == PHASE_FAILED

    @pytest.mark.asyncio
    async def test_rebuild_failure_marks_failed(self):
        handler, _sink, registry = self._handler_with_vector_store()
        registry.recreate_records_collections = AsyncMock(side_effect=Exception("qdrant down"))

        with patch(
            "app.services.messaging.kafka.handlers.record.mark_cleanup_phase",
            new_callable=AsyncMock,
        ) as mark, pytest.raises(Exception, match="qdrant down"):
            await _collect_events(
                handler,
                EventTypes.DELETE_VECTOR_COLLECTION.value,
                {"requestedByOrgId": "org-1"},
            )

        assert mark.await_args.args[1] == PHASE_FAILED

    @pytest.mark.asyncio
    async def test_an_unreadable_manifest_marks_failed_not_ready(self) -> None:
        """With the real registry. The KV store answers a failed read as an
        empty manifest; taken as that, the cleanup logged "Recreated 0
        collection(s)" and marked itself ready with the old vectors still in
        place, after every record had been reset to be indexed again."""
        from tests.unit.services.vector_db.test_collection_registry import (
            _make_config_service,
            _make_registry,
            _make_vdb,
        )

        handler, _sink, _registry = self._handler_with_vector_store()
        vdb = _make_vdb(exists=True, dimension=768)
        handler.event_processor.processor.indexing_pipeline.collection_registry = _make_registry(
            vector_db_service=vdb, config_service=_make_config_service(down=True)
        )

        with patch(
            "app.services.messaging.kafka.handlers.record.mark_cleanup_phase",
            new_callable=AsyncMock,
        ) as mark, pytest.raises(RuntimeError, match="KV store unreachable"):
            await _collect_events(
                handler,
                EventTypes.DELETE_VECTOR_COLLECTION.value,
                {"requestedByOrgId": "org-1"},
            )

        assert [call.args[1] for call in mark.await_args_list] == [PHASE_FAILED]
        vdb.delete_collection.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_unresolvable_dimension_refuses_to_recreate(self):
        """Recreating at the wrong width silently breaks every later upsert."""
        handler, _sink, registry = self._handler_with_vector_store(embedding_size=None)

        with patch(
            "app.services.messaging.kafka.handlers.record.mark_cleanup_phase",
            new_callable=AsyncMock,
        ), pytest.raises(IndexingError):
            await _collect_events(
                handler,
                EventTypes.DELETE_VECTOR_COLLECTION.value,
                {"requestedByOrgId": "org-1"},
            )

        registry.recreate_records_collections.assert_not_awaited()

    @staticmethod
    async def _with_real_registry(handler, *, recorded: int = 768) -> tuple[Any, Any]:
        """The handler on the real registry, over a store holding one records collection."""
        from app.services.vector_db.collection_manifest import ManagedCollection
        from tests.unit.services.vector_db.test_collection_registry import (
            _make_registry,
            _make_vdb,
        )

        vdb = _make_vdb(exists=True, dimension=768)
        registry = _make_registry(vector_db_service=vdb)
        await registry._manifest_store.record(ManagedCollection("records", "records", recorded, registry.strategy_name, "gone/model"))
        handler.event_processor.processor.indexing_pipeline.collection_registry = registry
        return registry, vdb

    @staticmethod
    async def _cleanup_event(handler, **payload) -> tuple[list[str], list[str]]:
        with patch("app.services.messaging.kafka.handlers.record.mark_cleanup_phase", new_callable=AsyncMock) as mark:
            events = await _collect_events(handler, EventTypes.DELETE_VECTOR_COLLECTION.value, payload)
        return [e.event for e in events], [call.args[1] for call in mark.await_args_list]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("client_from_before", [False, True])
    async def test_a_model_that_does_not_answer_does_not_stop_the_cleanup(self, client_from_before) -> None:
        """The model is gone and cannot be replaced while vectors exist, so the cleanup must run without it."""
        handler, sink, _ = self._handler_with_vector_store()
        store = sink.vector_store
        gone = AsyncMock(side_effect=RuntimeError("404: no such model"))
        if client_from_before:  # built while the model was there, so only asking the model shows that it is gone
            store.ask_embedding_model = gone
        else:
            store.get_embedding_model_instance = gone
        registry, vdb = await self._with_real_registry(handler)

        _, phases = await self._cleanup_event(handler)

        assert phases == [PHASE_READY]
        vdb.delete_collection.assert_awaited_once_with("records")
        [entry] = await registry.list_managed_collections(fresh=True)
        assert (entry.embedding_dimension, entry.embedding_model) == (768, None)
        sink.entity_vector_store.reset_collection.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_model_that_does_not_answer_and_a_size_nobody_recorded_drops_nothing(self) -> None:
        handler, sink, _ = self._handler_with_vector_store()
        sink.vector_store.get_embedding_model_instance = AsyncMock(side_effect=RuntimeError("404: no such model"))
        _, vdb = await self._with_real_registry(handler, recorded=0)

        with pytest.raises(VectorStoreError, match="nothing was dropped"):
            await self._cleanup_event(handler)
        vdb.delete_collection.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("store_down", [False, True])
    async def test_asked_whether_the_drop_can_succeed_it_answers_and_drops_nothing(self, store_down) -> None:
        handler, sink, _ = self._handler_with_vector_store()
        _, vdb = await self._with_real_registry(handler)
        if store_down:
            vdb.get_collection_info = AsyncMock(side_effect=ConnectionError("vector store down"))

        events, phases = await self._cleanup_event(handler, checkOnly=True)

        assert phases == [PHASE_FAILED if store_down else PHASE_CHECKED]
        assert events == ["parsing_complete", "indexing_complete"]  # answered either way, so it is not delivered again
        vdb.delete_collection.assert_not_awaited()
        sink.entity_vector_store.reset_collection.assert_not_awaited()


class TestVectorDbOnlyReindex:
    @pytest.mark.asyncio
    async def test_unusable_blob_leaves_existing_vectors_alone(self):
        """A record searchable before the event must not be left with none.

        The blob checks cost nothing and every one of them fails without
        re-embedding, so deleting ahead of them destroys the only copy of
        vectors that a retry cannot rebuild when the blob is genuinely gone.
        """
        handler = _make_handler()
        handler.event_processor.graph_provider.get_document = AsyncMock(
            return_value=_vector_only_graph_doc()
        )
        pipeline = handler.event_processor.processor.indexing_pipeline
        pipeline.delete_points_for_virtual_record = AsyncMock()
        sink = MagicMock()
        sink.blob_storage.get_record_from_storage = AsyncMock(return_value=None)
        sink.index = AsyncMock()
        sink.reproject_named_entities = AsyncMock()
        handler.event_processor.sink_orchestrator = sink

        await _collect_events(
            handler,
            EventTypes.REINDEX_RECORD.value,
            {
                "recordId": "rec-1",
                "orgId": "org-1",
                "virtualRecordId": "vr-1",
                "mimeType": MimeTypes.PLAIN_TEXT.value,
                "forceReindex": True,
                "vectorDbOnly": True,
            },
        )

        pipeline.delete_points_for_virtual_record.assert_not_awaited()
        sink.index.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_transient_blob_error_is_retried_not_burned(self):
        """_fail acknowledges the message, so a storage blip is permanent.

        It writes FAILED and yields both completion events, meaning the broker
        counts the message as handled — one 5xx would burn every record it
        touched for the whole rebuild with nothing to correct it.
        """
        handler = _make_handler()
        handler.event_processor.graph_provider.get_document = AsyncMock(
            return_value=_vector_only_graph_doc()
        )
        pipeline = handler.event_processor.processor.indexing_pipeline
        pipeline.delete_points_for_virtual_record = AsyncMock()
        sink = MagicMock()
        sink.blob_storage.get_record_from_storage = AsyncMock(
            side_effect=TimeoutError("blob storage timed out")
        )
        handler.event_processor.sink_orchestrator = sink

        with pytest.raises(TimeoutError):
            await _collect_events(
                handler,
                EventTypes.REINDEX_RECORD.value,
                {
                    "recordId": "rec-1",
                    "orgId": "org-1",
                    "virtualRecordId": "vr-1",
                    "mimeType": MimeTypes.PLAIN_TEXT.value,
                    "forceReindex": True,
                    "vectorDbOnly": True,
                },
            )

        pipeline.delete_points_for_virtual_record.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_malformed_blocks_do_not_destroy_existing_vectors(self):
        """_blob_has_blocks only checks the container is non-empty.

        A blob that passes it can still fail schema validation, and that
        classifies TERMINAL — so validating after the delete would acknowledge
        a record whose vectors are already gone and never come back to it.
        """
        handler = _make_handler()
        handler.event_processor.graph_provider.get_document = AsyncMock(
            return_value=_vector_only_graph_doc()
        )
        pipeline = handler.event_processor.processor.indexing_pipeline
        pipeline.delete_points_for_virtual_record = AsyncMock()
        sink = MagicMock()
        # Non-empty, so _blob_has_blocks passes, but not a valid BlocksContainer.
        sink.blob_storage.get_record_from_storage = AsyncMock(
            return_value={"block_containers": {"blocks": [{"bogus": object()}]}}
        )
        sink.index = AsyncMock()
        sink.reproject_named_entities = AsyncMock()
        handler.event_processor.sink_orchestrator = sink

        await _collect_events(
            handler,
            EventTypes.REINDEX_RECORD.value,
            {
                "recordId": "rec-1",
                "orgId": "org-1",
                "virtualRecordId": "vr-1",
                "mimeType": MimeTypes.PLAIN_TEXT.value,
                "forceReindex": True,
                "vectorDbOnly": True,
            },
        )

        pipeline.delete_points_for_virtual_record.assert_not_awaited()
        sink.index.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_index_failure_after_delete_is_never_acknowledged(self):
        """Past the delete, acknowledging ends the record's only way back.

        The old points are gone, so a searchable record depends on a successful
        re-run. Even a TERMINAL-classifying error is re-raised so the broker
        redelivers rather than burning the record on the first attempt.
        """
        handler = _make_handler()
        handler.event_processor.graph_provider.get_document = AsyncMock(
            return_value=_vector_only_graph_doc()
        )
        pipeline = handler.event_processor.processor.indexing_pipeline
        pipeline.delete_points_for_virtual_record = AsyncMock()
        sink = MagicMock()
        sink.blob_storage.get_record_from_storage = AsyncMock(
            return_value=_blob_with_blocks()
        )
        # ProcessingError classifies TERMINAL; it must still be re-raised here.
        from app.exceptions.indexing_exceptions import ProcessingError

        sink.index = AsyncMock(side_effect=ProcessingError("terminal-ish"))
        handler.event_processor.sink_orchestrator = sink

        with pytest.raises(ProcessingError):
            await _collect_events(
                handler,
                EventTypes.REINDEX_RECORD.value,
                {
                    "recordId": "rec-1",
                    "orgId": "org-1",
                    "virtualRecordId": "vr-1",
                    "mimeType": MimeTypes.PLAIN_TEXT.value,
                    "forceReindex": True,
                    "vectorDbOnly": True,
                },
            )

        # Carries the record's own context: the delete is scoped to the
        # collection this record writes to, not to "the" collection.
        pipeline.delete_points_for_virtual_record.assert_awaited_once()
        vrid, ctx = pipeline.delete_points_for_virtual_record.await_args.args
        assert vrid == "vr-1"
        assert (ctx.org_id, ctx.connector_id) == ("org-1", "conn-1")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("stored_with_the_blocks", "stamped"),
        [("of-the-blocks", {"md5Checksum": "of-the-blocks"}), (None, {})],
        ids=["checksum", "no-checksum"],
    )
    async def test_the_checksum_stamped_is_the_one_of_the_stored_blocks(
        self, stored_with_the_blocks: str | None, stamped: dict[str, str]
    ) -> None:
        """The record already has the checksum of newer content; blocks stored without a checksum claim nothing."""
        handler = _make_handler()
        handler.event_processor.graph_provider.get_document = AsyncMock(
            return_value={**_vector_only_graph_doc(), "md5Checksum": "of-newer-content"}
        )
        pipeline = handler.event_processor.processor.indexing_pipeline
        pipeline.delete_points_for_virtual_record = AsyncMock()
        sink = MagicMock()
        sink.blob_storage.get_record_from_storage = AsyncMock(
            return_value={**_blob_with_blocks(), "md5_hash": stored_with_the_blocks}
        )
        fields = []
        sink.index = AsyncMock(side_effect=lambda ctx: fields.append(indexed_checksum_fields(ctx.record.id)))
        sink.reproject_named_entities = AsyncMock()
        handler.event_processor.sink_orchestrator = sink

        await _collect_events(
            handler,
            EventTypes.REINDEX_RECORD.value,
            {
                "recordId": "rec-1", "orgId": "org-1", "virtualRecordId": "vr-1",
                "mimeType": MimeTypes.PLAIN_TEXT.value, "forceReindex": True, "vectorDbOnly": True,
            },
        )

        assert fields == [stamped]

    @pytest.mark.asyncio
    async def test_fetches_blob_and_skips_source_download(self):
        handler = _make_handler()
        handler._download_from_signed_url = AsyncMock()
        graph_doc = _vector_only_graph_doc()
        handler.event_processor.graph_provider.get_document = AsyncMock(return_value=graph_doc)
        pipeline = handler.event_processor.processor.indexing_pipeline
        pipeline.bulk_delete_embeddings = AsyncMock()
        pipeline.delete_points_for_virtual_record = AsyncMock()
        sink = MagicMock()
        sink.blob_storage.get_record_from_storage = AsyncMock(return_value=_blob_with_blocks())
        sink.index = AsyncMock()
        sink.reproject_named_entities = AsyncMock()
        handler.event_processor.sink_orchestrator = sink

        with patch(
            "app.services.messaging.kafka.handlers.record.make_api_call",
            new_callable=AsyncMock,
        ) as stream_call:
            events = await _collect_events(
                handler,
                EventTypes.REINDEX_RECORD.value,
                {
                    "recordId": "rec-1",
                    "orgId": "org-1",
                    "virtualRecordId": "vr-1",
                    "mimeType": MimeTypes.PLAIN_TEXT.value,
                    "forceReindex": True,
                    "vectorDbOnly": True,
                },
            )

        assert len(events) == 2
        # Unconditional delete: bulk_delete_embeddings would keep the points,
        # because the record still exists in the graph on a re-embed.
        # Carries the record's own context: the delete is scoped to the
        # collection this record writes to, not to "the" collection.
        pipeline.delete_points_for_virtual_record.assert_awaited_once()
        vrid, ctx = pipeline.delete_points_for_virtual_record.await_args.args
        assert vrid == "vr-1"
        assert (ctx.org_id, ctx.connector_id) == ("org-1", "conn-1")
        pipeline.bulk_delete_embeddings.assert_not_awaited()
        sink.blob_storage.get_record_from_storage.assert_awaited_once_with("vr-1", "org-1")
        sink.index.assert_awaited_once()
        assert sink.index.await_args.args[0].settings["skip_blob"] is True
        # The stored extraction rebuilds the named entities on the same context.
        sink.reproject_named_entities.assert_awaited_once_with(
            sink.index.await_args.args[0], content_rev=graph_doc.get("contentRev")
        )
        handler._download_from_signed_url.assert_not_awaited()
        stream_call.assert_not_awaited()
        assert all(e.event != "start_parsing" for e in events)
        get_document_ids = [
            call.args[0]
            for call in handler.event_processor.graph_provider.get_document.await_args_list
        ]
        # Read once, to hold the event while the connector is being deleted; a rebuild is not
        # gated on the connector being on.
        assert get_document_ids.count("conn-1") == 1

    @pytest.mark.asyncio
    async def test_missing_blob_marks_failed(self):
        handler = _make_handler()
        handler.event_processor.graph_provider.get_document = AsyncMock(
            return_value=_vector_only_graph_doc()
        )
        handler.event_processor.graph_provider.update_node = AsyncMock(return_value=True)
        handler.event_processor.graph_provider.write_attempt_start = attempt_start_via(handler.event_processor.graph_provider)
        pipeline = handler.event_processor.processor.indexing_pipeline
        pipeline.bulk_delete_embeddings = AsyncMock()
        pipeline.delete_points_for_virtual_record = AsyncMock()
        sink = MagicMock()
        sink.blob_storage.get_record_from_storage = AsyncMock(return_value=None)
        sink.index = AsyncMock()
        sink.reproject_named_entities = AsyncMock()
        handler.event_processor.sink_orchestrator = sink

        events = await _collect_events(
            handler,
            EventTypes.REINDEX_RECORD.value,
            {
                "recordId": "rec-1",
                "orgId": "org-1",
                "virtualRecordId": "vr-1",
                "mimeType": MimeTypes.PLAIN_TEXT.value,
                "forceReindex": True,
                "vectorDbOnly": True,
            },
        )

        assert len(events) == 2
        sink.index.assert_not_awaited()
        updates = handler.event_processor.graph_provider.update_node.await_args.args[2]
        assert updates["indexingStatus"] == ProgressStatus.FAILED.value

    @pytest.mark.asyncio
    @pytest.mark.parametrize("write_fails", [False, True])
    async def test_an_unreadable_blob_is_noted_only_once_failed_is_written(self, write_fails) -> None:
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_document = AsyncMock(return_value=_vector_only_graph_doc())
        gp.update_node = AsyncMock(side_effect=ConnectionError("graph down") if write_fails else None, return_value=True)
        gp.write_attempt_start = attempt_start_via(gp)
        pipeline = handler.event_processor.processor.indexing_pipeline
        pipeline.bulk_delete_embeddings = AsyncMock()
        pipeline.delete_points_for_virtual_record = AsyncMock()
        sink = MagicMock()
        sink.blob_storage.get_record_from_storage = AsyncMock(side_effect=DocumentProcessingError("bad stored payload"))  # terminal
        handler.event_processor.sink_orchestrator = sink
        payload = {"recordId": "rec-1", "orgId": "org-1", "virtualRecordId": "vr-1",
                   "mimeType": MimeTypes.PLAIN_TEXT.value, "forceReindex": True, "vectorDbOnly": True}
        timeline, token = indexing_timing.begin_record("rec-1")
        try:
            if write_fails:
                with pytest.raises(ConnectionError, match="graph down"):  # the status write's own error, not the blob's
                    await _collect_events(handler, EventTypes.REINDEX_RECORD.value, payload)
            else:
                await _collect_events(handler, EventTypes.REINDEX_RECORD.value, payload)
            noted = dict(timeline.facts)
        finally:
            indexing_timing.end_record(timeline, token, outcome="ok")
        assert any(
            call.args[2].get("indexingStatus") == ProgressStatus.FAILED.value for call in gp.update_node.await_args_list
        )
        if write_fails:
            assert noted.get("reason") != "stored_content_missing"
        else:
            assert (noted.get("outcome"), noted.get("reason")) == ("skipped", "stored_content_missing")

    @pytest.mark.asyncio
    async def test_missing_virtual_record_id_is_skipped_not_failed(self):
        """No VRID means the record was never indexed, not that anything broke.

        A vector-only reindex re-embeds what is already indexed and deliberately
        does not download or parse sources, so such a record is out of scope.
        Marking it FAILED would misreport a healthy record, never succeed on
        retry, and overwrite the status it actually had — the full per-record
        reindex is what handles these, and it does so successfully.
        """
        handler = _make_handler()
        graph_doc = _vector_only_graph_doc()
        graph_doc.pop("virtualRecordId")
        handler.event_processor.graph_provider.get_document = AsyncMock(
            return_value=graph_doc
        )
        handler.event_processor.graph_provider.update_node = AsyncMock(return_value=True)
        handler.event_processor.graph_provider.write_attempt_start = attempt_start_via(handler.event_processor.graph_provider)
        pipeline = handler.event_processor.processor.indexing_pipeline
        pipeline.bulk_delete_embeddings = AsyncMock()
        pipeline.delete_points_for_virtual_record = AsyncMock()
        sink = MagicMock()
        sink.blob_storage.get_record_from_storage = AsyncMock()
        sink.index = AsyncMock()
        sink.reproject_named_entities = AsyncMock()
        handler.event_processor.sink_orchestrator = sink

        events = await _collect_events(
            handler,
            EventTypes.REINDEX_RECORD.value,
            {
                "recordId": "rec-1",
                "orgId": "org-1",
                "mimeType": MimeTypes.PLAIN_TEXT.value,
                "forceReindex": True,
                "vectorDbOnly": True,
            },
        )

        assert len(events) == 2
        pipeline.bulk_delete_embeddings.assert_not_awaited()
        sink.blob_storage.get_record_from_storage.assert_not_awaited()
        sink.index.assert_not_awaited()
        # Status untouched: the record keeps whatever it legitimately had.
        handler.event_processor.graph_provider.update_node.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_folder_still_short_circuits(self):
        handler = _make_handler()
        handler.event_processor.graph_provider.get_document = AsyncMock(
            return_value=_vector_only_graph_doc(
                mimeType=MimeTypes.FOLDER.value,
                isFile=False,
            )
        )
        handler.event_processor.graph_provider.update_node = AsyncMock(return_value=True)
        handler.event_processor.graph_provider.write_attempt_start = attempt_start_via(handler.event_processor.graph_provider)
        pipeline = handler.event_processor.processor.indexing_pipeline
        pipeline.bulk_delete_embeddings = AsyncMock()
        pipeline.delete_points_for_virtual_record = AsyncMock()
        sink = MagicMock()
        sink.blob_storage.get_record_from_storage = AsyncMock()
        handler.event_processor.sink_orchestrator = sink

        events = await _collect_events(
            handler,
            EventTypes.REINDEX_RECORD.value,
            {
                "recordId": "rec-1",
                "orgId": "org-1",
                "virtualRecordId": "vr-1",
                "mimeType": MimeTypes.FOLDER.value,
                "forceReindex": True,
                "vectorDbOnly": True,
            },
        )

        assert len(events) == 2
        sink.blob_storage.get_record_from_storage.assert_not_awaited()
        updates = handler.event_processor.graph_provider.update_node.await_args.args[2]
        assert updates["indexingStatus"] == ProgressStatus.COMPLETED.value


# ===================================================================
# Delete record event
# ===================================================================

class TestDeleteRecordEvent:
    """Tests for deleteRecord event type."""

    @pytest.mark.asyncio
    async def test_delete_record_success(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_document = AsyncMock(return_value={"_key": "r1", "virtualRecordId": "vr1", "isDeleted": True})
        pipeline = handler.event_processor.processor.indexing_pipeline
        pipeline.bulk_delete_embeddings = AsyncMock(
            return_value={"virtual_record_ids_processed": 1, "success": True}
        )

        payload = {"recordId": "r1", "virtualRecordId": "vr1"}
        events = await _collect_events(handler, EventTypes.DELETE_RECORD.value, payload)

        assert len(events) == 2
        assert events[0].event == "parsing_complete"
        assert events[0].data.record_id == "r1"
        assert events[1].event == "indexing_complete"
        pipeline.bulk_delete_embeddings.assert_awaited_once_with(["vr1"], org_id=None)

    @pytest.mark.asyncio
    async def test_delete_record_no_virtual_record_id(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_document = AsyncMock(return_value={"_key": "r1", "isDeleted": True})
        pipeline = handler.event_processor.processor.indexing_pipeline
        pipeline.bulk_delete_embeddings = AsyncMock(
            return_value={"virtual_record_ids_processed": 0, "success": True}
        )

        payload = {"recordId": "r1"}
        events = await _collect_events(handler, EventTypes.DELETE_RECORD.value, payload)

        assert len(events) == 2
        pipeline.bulk_delete_embeddings.assert_awaited_once_with([None], org_id=None)

    @pytest.mark.asyncio
    async def test_delete_record_also_deletes_record_entity(self):
        """A deleteRecord event must clean up the entities-collection point
        for that record (entityType=record), not just the records-collection
        embeddings."""
        from app.models.entities import EntityType

        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_document = AsyncMock(return_value={"_key": "r1", "virtualRecordId": "vr1", "isDeleted": True})
        handler.event_processor.processor.indexing_pipeline.bulk_delete_embeddings = AsyncMock()
        entity_store = AsyncMock()
        handler.event_processor.sink_orchestrator = MagicMock(entity_vector_store=entity_store)

        payload = {"recordId": "r1", "virtualRecordId": "vr1", "orgId": "org-1"}
        await _collect_events(handler, EventTypes.DELETE_RECORD.value, payload)

        entity_store.delete_entity.assert_awaited_once_with(
            "org-1", EntityType.RECORD.value, "r1"
        )

    @pytest.mark.asyncio
    async def test_delete_record_entity_falls_back_to_record_org_id(self):
        """delete_entity filters on metadata.orgId; an empty one matches no
        point and strands the record's entity."""
        from app.models.entities import EntityType

        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_document = AsyncMock(
            return_value={"_key": "r1", "virtualRecordId": "vr1", "orgId": "org-1", "isDeleted": True}
        )
        handler.event_processor.processor.indexing_pipeline.bulk_delete_embeddings = AsyncMock()
        entity_store = AsyncMock()
        handler.event_processor.sink_orchestrator = MagicMock(entity_vector_store=entity_store)

        payload = {"recordId": "r1", "virtualRecordId": "vr1"}  # no orgId
        await _collect_events(handler, EventTypes.DELETE_RECORD.value, payload)

        entity_store.delete_entity.assert_awaited_once_with(
            "org-1", EntityType.RECORD.value, "r1"
        )

    @pytest.mark.asyncio
    async def test_delete_record_without_an_org_takes_it_from_the_record_before_the_embeddings_go(self) -> None:
        """The embeddings are deleted for one org; an event without its org must not fail
        closed while the record can still name it."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_document = AsyncMock(return_value={"_key": "r1", "orgId": "org-1", "isDeleted": True})
        pipeline = handler.event_processor.processor.indexing_pipeline
        pipeline.bulk_delete_embeddings = AsyncMock()

        await _collect_events(handler, EventTypes.DELETE_RECORD.value, {"recordId": "r1", "virtualRecordId": "vr1"})

        pipeline.bulk_delete_embeddings.assert_awaited_once_with(["vr1"], org_id="org-1")

    @pytest.mark.asyncio
    async def test_delete_record_without_entity_vector_store_still_completes(self):
        """No entity store configured (the default in most deployments/tests)
        must not break the delete — it is a best-effort cleanup."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_document = AsyncMock(return_value={"_key": "r1", "virtualRecordId": "vr1", "isDeleted": True})
        handler.event_processor.processor.indexing_pipeline.bulk_delete_embeddings = AsyncMock()

        payload = {"recordId": "r1", "virtualRecordId": "vr1"}
        events = await _collect_events(handler, EventTypes.DELETE_RECORD.value, payload)

        assert len(events) == 2


class TestDeleteRecordForgetsItsReplaySet:
    """The replay set is keyed by the record id: a delete drops it, and a late delete of an earlier life keeps the new one's."""

    @staticmethod
    async def _run(live: bool) -> "Any":  # noqa: ANN401
        import fakeredis.aioredis

        from app.modules.indexing import replay_set

        redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
        await replay_set.record_delivery(redis, "r1", event_id="e1", delivery_id=None, flags="", completed_at_ms=1)
        handler = _make_handler()
        handler._advisory_redis = AsyncMock(return_value=redis)
        handler.event_processor.processor.indexing_pipeline.bulk_delete_embeddings = AsyncMock()
        row = {"_key": "r1", "orgId": "org-1", "isDeleted": False} if live else None
        handler.event_processor.graph_provider.get_document = AsyncMock(return_value=row)
        with patch("app.services.messaging.kafka.handlers.record.EMPTY_CONFIRM_DELAY_SECONDS", 0), \
                patch("app.services.messaging.kafka.handlers.record.is_live_record", return_value=live):
            await _collect_events(handler, EventTypes.DELETE_RECORD.value, {"recordId": "r1", "virtualRecordId": "vr1"})
        return await redis.keys("messaging:indexed:*")

    @pytest.mark.asyncio
    async def test_a_delete_removes_both_keys(self) -> None:
        assert await self._run(live=False) == []

    @pytest.mark.asyncio
    async def test_a_delete_of_an_earlier_life_keeps_them(self) -> None:
        assert len(await self._run(live=True)) == 2


class TestDeleteRecordSharedCopyHandover:
    """A deleted record may be the one its shared content is filed under; the
    copy is handed to a record that still holds it, and a failed handover is
    retried, since nothing else would move it."""

    PAYLOAD = {"recordId": "r1", "virtualRecordId": "vr1", "orgId": "org-1", "connectorId": "kb-1"}

    @staticmethod
    def _handler() -> "RecordEventHandler":
        handler = _make_handler()
        handler.event_processor.processor.indexing_pipeline.bulk_delete_embeddings = AsyncMock()
        handler.event_processor.graph_provider.get_document = AsyncMock(return_value=None)
        return handler

    @pytest.mark.asyncio
    async def test_the_delete_hands_the_copy_over(self) -> None:
        handler = self._handler()
        with patch("app.services.messaging.kafka.handlers.record.StorageCleanupHelper") as helper_cls:
            helper = helper_cls.return_value
            helper.hand_over_after_record_delete = AsyncMock(return_value=True)
            helper.close = AsyncMock()
            events = await _collect_events(handler, EventTypes.DELETE_RECORD.value, dict(self.PAYLOAD))

        assert len(events) == 2
        helper.hand_over_after_record_delete.assert_awaited_once_with(
            "org-1", "kb-1", "vr1", deleted_record_id="r1"
        )
        helper.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_failed_handover_raises_so_the_delete_is_retried(self) -> None:
        handler = self._handler()
        handler._request_code_edge_build_for_deleted = AsyncMock()
        with patch("app.services.messaging.kafka.handlers.record.StorageCleanupHelper") as helper_cls:
            helper = helper_cls.return_value
            helper.hand_over_after_record_delete = AsyncMock(side_effect=RuntimeError("storage is down"))
            helper.close = AsyncMock()
            with pytest.raises(IndexingError) as raised:
                await _collect_events(handler, EventTypes.DELETE_RECORD.value, dict(self.PAYLOAD))

        assert "storage is down" in str(raised.value.__cause__)
        # A retry runs the whole delete again, so the code-edge build is still asked for.
        handler._request_code_edge_build_for_deleted.assert_awaited_once()
        helper.close.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("missing", ["orgId", "connectorId", "virtualRecordId"])
    async def test_nothing_is_handed_over_without_the_ids_it_needs(self, missing) -> None:
        handler = self._handler()
        payload = {k: v for k, v in self.PAYLOAD.items() if k != missing}
        with patch("app.services.messaging.kafka.handlers.record.StorageCleanupHelper") as helper_cls:
            events = await _collect_events(handler, EventTypes.DELETE_RECORD.value, payload)

        assert len(events) == 2
        helper_cls.assert_not_called()


class TestDeleteRecordTaxonomyCleanup:
    """A deleted knowledge-base record names the taxonomy entities it linked to
    (``taxonomyRefs``); the points no other live record reaches are deleted."""

    REFS = [{"id": "t1", "type": "topic"}, {"id": "c1", "type": "category"}]

    @staticmethod
    def _handler(store: AsyncMock) -> MagicMock:
        handler = _make_handler()
        handler.event_processor.processor.indexing_pipeline.bulk_delete_embeddings = AsyncMock()
        handler.event_processor.sink_orchestrator = MagicMock(entity_vector_store=store)
        # The purge removed the row before the event: nothing live is left under the id.
        handler.event_processor.graph_provider.get_document = AsyncMock(return_value=None)
        return handler

    @staticmethod
    def _payload(**extra: object) -> dict:
        return {"recordId": "r1", "virtualRecordId": "vr1", "orgId": "org-1", **extra}

    @pytest.mark.asyncio
    async def test_named_entities_are_checked_against_the_graph_and_the_unreached_deleted(self) -> None:
        store = AsyncMock()
        handler = self._handler(store)
        gp = handler.event_processor.graph_provider
        gp.get_unreached_taxonomy_entities = AsyncMock(return_value={("topic", "t1")})

        events = await _collect_events(
            handler, EventTypes.DELETE_RECORD.value, self._payload(taxonomyRefs=self.REFS),
        )

        assert [e.event for e in events] == ["parsing_complete", "indexing_complete"]
        store.delete_unreached_entities.assert_awaited_once()
        org_id, refs, lookup = store.delete_unreached_entities.await_args.args
        assert (org_id, refs) == ("org-1", self.REFS)
        # The lookup the store runs under its locks asks the graph, in the record's org.
        assert await lookup([{"id": "t1", "type": "topic"}]) == {("topic", "t1")}
        gp.get_unreached_taxonomy_entities.assert_awaited_once_with([{"id": "t1", "type": "topic"}], "org-1")

    @pytest.mark.asyncio
    async def test_runs_after_the_record_vectors_and_point_are_gone(self) -> None:
        calls: list[str] = []
        store = AsyncMock()
        store.delete_entity.side_effect = lambda *a: calls.append("record point")
        store.delete_unreached_entities.side_effect = lambda *a: calls.append("taxonomy points")
        handler = self._handler(store)
        handler.event_processor.processor.indexing_pipeline.bulk_delete_embeddings.side_effect = (
            lambda *a, **k: calls.append("vectors")
        )

        await _collect_events(handler, EventTypes.DELETE_RECORD.value, self._payload(taxonomyRefs=self.REFS))

        assert calls == ["vectors", "record point", "taxonomy points"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("refs", [None, [], "topic:t1"], ids=["absent", "empty", "malformed"])
    async def test_a_delete_without_refs_cleans_only_the_record_point(self, refs: object) -> None:
        """Connector deletes, and events published before this release, carry none."""
        store = AsyncMock()
        handler = self._handler(store)
        payload = self._payload() if refs is None else self._payload(taxonomyRefs=refs)

        events = await _collect_events(handler, EventTypes.DELETE_RECORD.value, payload)

        assert len(events) == 2
        store.delete_entity.assert_awaited_once()
        store.delete_unreached_entities.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failed_record_point_delete_raises_so_the_event_is_redelivered(self) -> None:
        store = AsyncMock()
        store.delete_entity.side_effect = RuntimeError("vector db down")
        handler = self._handler(store)
        events: list = []

        with pytest.raises(RuntimeError, match="vector db down"):
            events.extend([event async for event in handler.process_event(EventTypes.DELETE_RECORD.value, self._payload())])

        assert events == []
        store.delete_unreached_entities.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failed_cleanup_raises_so_the_consumer_retries(self) -> None:
        store = AsyncMock()
        store.delete_unreached_entities.side_effect = RuntimeError("vector db down")
        handler = self._handler(store)

        with pytest.raises(IndexingError, match="did not complete"):
            await _collect_events(handler, EventTypes.DELETE_RECORD.value, self._payload(taxonomyRefs=self.REFS))

    @pytest.mark.asyncio
    async def test_the_org_falls_back_to_the_record(self) -> None:
        store = AsyncMock()
        handler = self._handler(store)
        handler.event_processor.graph_provider.get_document = AsyncMock(return_value={"orgId": "org-1", "isDeleted": True})
        payload = {"recordId": "r1", "virtualRecordId": "vr1", "taxonomyRefs": self.REFS}

        await _collect_events(handler, EventTypes.DELETE_RECORD.value, payload)

        assert store.delete_unreached_entities.await_args.args[0] == "org-1"

    @pytest.mark.asyncio
    async def test_without_an_org_nothing_is_deleted(self) -> None:
        """Every point is scoped by org; none means no safe delete."""
        store = AsyncMock()
        handler = self._handler(store)
        handler.event_processor.graph_provider.get_document = AsyncMock(return_value=None)
        payload = {"recordId": "r1", "virtualRecordId": "vr1", "taxonomyRefs": self.REFS}

        events = await _collect_events(handler, EventTypes.DELETE_RECORD.value, payload)

        assert len(events) == 2
        store.delete_unreached_entities.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_without_an_entity_store_the_delete_completes(self) -> None:
        handler = _make_handler()
        handler.event_processor.processor.indexing_pipeline.bulk_delete_embeddings = AsyncMock()

        events = await _collect_events(
            handler, EventTypes.DELETE_RECORD.value, self._payload(taxonomyRefs=self.REFS),
        )

        assert len(events) == 2


# ===================================================================
# Record not found in database
# ===================================================================

class TestRecordNotFound:
    """Tests for when record is not found in database."""

    @pytest.mark.asyncio
    async def test_record_not_found_drains_the_message(self):
        """A record can be deleted between publish and consume.

        Yielding nothing made the consumer raise "Handler ended without
        INDEXING_COMPLETE", treat it as transient, and burn all three delivery
        attempts before dead-lettering something no retry could fix.
        """
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_document = AsyncMock(return_value=None)

        payload = {"recordId": "r1", "mimeType": "application/pdf", "extension": "pdf"}
        events = await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        assert [e.event for e in events] == [
            IndexingEvent.PARSING_COMPLETE,
            IndexingEvent.INDEXING_COMPLETE,
        ]

    @pytest.mark.asyncio
    async def test_record_not_found_is_a_skip_not_a_fault(self, caplog) -> None:
        """Deleting a record while its event is queued is normal, so draining
        it must not show up in warning- or error-level alerting: the record's
        index.end says skipped, reason not_found."""
        handler = _make_handler(logger=logging.getLogger("test.p6.record_handler"))
        handler.event_processor.graph_provider.get_document = AsyncMock(return_value=None)

        payload = {"recordId": "r1", "mimeType": "application/pdf", "extension": "pdf"}
        with caplog.at_level(logging.DEBUG, logger="test.p6.record_handler"):
            _, noted = await _collect_noted(handler, EventTypes.NEW_RECORD.value, payload)

        assert (noted.get("outcome"), noted.get("reason")) == ("skipped", "not_found")
        assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == []

    @pytest.mark.asyncio
    async def test_an_unreadable_graph_is_not_drained_as_a_deletion(self):
        """Draining is permanent: the event is gone and the record keeps its
        status, so a document discarded here waits for the stranded sweep an
        hour later. During a graph restart this threw away every record in
        flight -- the nightly saw them still QUEUED after fifteen minutes,
        against a log line reading "not found in database" moments before
        "Failed to connect to Neo4j".
        """
        handler = _make_handler()
        gp = handler.event_processor.graph_provider

        async def unreadable_graph(*_args, raise_on_error: bool = False, **_kwargs):
            # What both providers do: swallow and answer None unless asked not
            # to. A double that raised either way would pass without the fix.
            if raise_on_error:
                raise RuntimeError("graph is restarting")
            return None

        gp.get_document = AsyncMock(side_effect=unreadable_graph)

        payload = {"recordId": "r1", "mimeType": "application/pdf", "extension": "pdf"}
        with pytest.raises(RuntimeError):
            await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

    @pytest.mark.asyncio
    async def test_an_unreadable_connector_is_not_drained_as_a_deletion(self):
        """The same hole one lookup further in. Reading the record can succeed
        and the connector read fail a moment later, and a missing connector
        drains the message exactly like a missing record does.
        """
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "connectorId": "conn-1",
            "origin": OriginTypes.CONNECTOR.value,
            "mimeType": "application/pdf",
        }

        async def unreadable_connector(_doc_id, collection, raise_on_error: bool = False, **_kwargs):
            if collection == CollectionNames.RECORDS.value:
                return record
            if raise_on_error:
                raise RuntimeError("graph is restarting")
            return None

        gp.get_document = AsyncMock(side_effect=unreadable_connector)
        gp.update_queued_duplicates_status = AsyncMock()

        payload = {"recordId": "r1", "mimeType": "application/pdf", "extension": "pdf"}
        with pytest.raises(RuntimeError):
            await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)


class TestSoftDeleteRecordsEvent:
    """Records moved to the trash lose their vectors and nothing else."""

    @pytest.mark.asyncio
    async def test_only_the_vectors_are_removed(self) -> None:
        handler = _make_handler()
        pipeline = handler.event_processor.processor.indexing_pipeline
        pipeline.bulk_delete_embeddings = AsyncMock(return_value={"success": True})
        payload = {"orgId": "o1", "connectorId": "c1", "virtualRecordIds": ["v1", "v2"], "batchId": "b1"}

        events = await _collect_events(handler, EventTypes.SOFT_DELETE_RECORDS.value, payload)

        assert [e.event for e in events] == [IndexingEvent.PARSING_COMPLETE, IndexingEvent.INDEXING_COMPLETE]
        pipeline.bulk_delete_embeddings.assert_awaited_once_with(["v1", "v2"], org_id="o1", keep_mapping=True)
        pipeline.purge_connector_by_virtual_record_ids.assert_not_called()
        pipeline.purge_connector.assert_not_called()
        handler.event_processor.graph_provider.get_document.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_refused_cleanup_is_retried(self) -> None:
        handler = _make_handler()
        handler.event_processor.processor.indexing_pipeline.bulk_delete_embeddings = AsyncMock(
            return_value={"success": False}
        )
        with pytest.raises(IndexingError):
            await _collect_events(
                handler, EventTypes.SOFT_DELETE_RECORDS.value, {"virtualRecordIds": ["v1"], "batchId": "b1"}
            )


class TestRecordInTrash:
    """A record in the trash is drained like a missing one."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("event_type", "extra"),
        [
            (EventTypes.NEW_RECORD.value, {}),
            (EventTypes.UPDATE_RECORD.value, {}),
            (EventTypes.REINDEX_RECORD.value, {"forceReindex": True}),
        ],
    )
    async def test_a_trashed_record_is_drained_without_indexing(self, event_type, extra) -> None:
        """Indexing it would put back the vectors its delete removed."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_document = AsyncMock(
            return_value={
                "_key": "r1",
                "virtualRecordId": "vr1",
                "indexingStatus": ProgressStatus.QUEUED.value,
                "connectorId": "conn-1",
                "origin": OriginTypes.CONNECTOR.value,
                "mimeType": "application/pdf",
                "isDeleted": True,
            }
        )
        pipeline = handler.event_processor.processor.indexing_pipeline

        payload = {"recordId": "r1", "mimeType": "application/pdf", "extension": "pdf", **extra}
        events = await _collect_events(handler, event_type, payload)

        assert [e.event for e in events] == [
            IndexingEvent.PARSING_COMPLETE,
            IndexingEvent.INDEXING_COMPLETE,
        ]
        gp.get_document.assert_awaited_once()
        pipeline.bulk_delete_embeddings.assert_not_called()
        gp.update_node.assert_not_called()
        gp.update_queued_duplicates_status.assert_not_called()


# ===================================================================
# Already indexed records (NEW_RECORD / REINDEX_RECORD)
# ===================================================================

class TestAlreadyIndexed:
    """Tests for records that already have COMPLETED indexing status."""

    @staticmethod
    def _queued_for_classification(handoff_lost: bool) -> tuple[RecordEventHandler, MagicMock]:
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_document = AsyncMock(return_value={
            "orgId": "org-1", "_key": "r1", "virtualRecordId": "vr1", "contentRev": "rev-1", "mimeType": "application/pdf",
            "indexingStatus": ProgressStatus.COMPLETED.value, "extractionStatus": ProgressStatus.QUEUED.value,
        })
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)
        ingress = MagicMock()
        ingress.handoff_lost = AsyncMock(return_value=handoff_lost)
        handler.event_processor.stage_ingress = ingress
        return handler, ingress

    @pytest.mark.asyncio
    async def test_a_record_the_stage_runtime_holds_is_acknowledged(self) -> None:
        handler, ingress = self._queued_for_classification(handoff_lost=False)
        payload = {"recordId": "r1", "virtualRecordId": "vr1", "mimeType": "application/pdf", "extension": "pdf"}
        events, noted = await _collect_noted(handler, EventTypes.NEW_RECORD.value, payload)
        assert [e.event for e in events] == ["parsing_complete", "indexing_complete"]
        assert (noted.get("outcome"), noted.get("reason")) == ("skipped", "already_indexed")
        ingress.handoff_lost.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("indexed", "runs"), [("rev-1", True), ("rev-2", False)])
    async def test_an_edit_saved_while_the_record_was_being_indexed_runs_once(self, indexed: str, runs: bool) -> None:
        handler, _ingress = self._queued_for_classification(handoff_lost=False)
        gp = handler.event_processor.graph_provider
        gp.get_document.return_value |= {"externalRevisionId": "rev-2", "indexedRevisionId": indexed}
        payload = {"recordId": "r1", "virtualRecordId": "vr1", "mimeType": "application/pdf", "extension": "pdf"}
        if runs:
            assert IndexingEvent.START_DOWNLOAD in await self._until_it_starts_work(handler, EventTypes.NEW_RECORD.value, payload)
        else:
            # Every event, also the start of a download, which `_collect_events` leaves out.
            assert [e.event async for e in handler.process_event(EventTypes.NEW_RECORD.value, payload)] == self._ACK

    @pytest.mark.asyncio
    async def test_a_lost_hand_off_runs_the_record_path_again(self) -> None:
        handler, ingress = self._queued_for_classification(handoff_lost=True)
        payload = {"recordId": "r1", "virtualRecordId": "vr1", "mimeType": "application/pdf", "extension": "pdf"}
        # The full path runs into the bare test doubles further on; what matters is
        # that the delivery is not acknowledged as already indexed.
        timeline, token = indexing_timing.begin_record("r1")
        seen = []
        with contextlib.suppress(Exception):
            async for event in handler.process_event(EventTypes.NEW_RECORD.value, payload):
                seen.append(event.event)  # noqa: PERF401 - keeps the events seen before the exception
        noted = dict(timeline.facts)
        indexing_timing.end_record(timeline, token, outcome="ok")
        ingress.handoff_lost.assert_awaited_once()
        assert IndexingEvent.START_DOWNLOAD in seen  # the record path did start
        assert noted.get("reason") != "already_indexed"

    @pytest.mark.asyncio
    async def test_a_failed_release_of_queued_copies_replaces_the_skip_reason(self) -> None:
        handler, _ingress = self._queued_for_classification(handoff_lost=False)
        injected = RuntimeError("copies not released")
        handler._release_queued_copies = AsyncMock(side_effect=injected)
        payload = {"recordId": "r1", "virtualRecordId": "vr1", "mimeType": "application/pdf", "extension": "pdf"}
        timeline, token = indexing_timing.begin_record("r1")
        try:
            with pytest.raises(RuntimeError) as raised:
                await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)
            noted = dict(timeline.facts)
        finally:
            indexing_timing.end_record(timeline, token, outcome="ok")
        assert raised.value is injected
        assert noted.get("reason") == "queued_copies_release_failed"

    _XLSX = {
        "mimeType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "extension": "xlsx",
    }

    def _indexed_xlsx(self, *, handoff_lost: bool) -> tuple[RecordEventHandler, MagicMock]:
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_document = AsyncMock(return_value={
            "orgId": "org-1", "_key": "r1", "virtualRecordId": "vr1", "contentRev": "rev-1", **self._XLSX,
            "indexingStatus": ProgressStatus.COMPLETED.value, "extractionStatus": ProgressStatus.COMPLETED.value,
        })
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)
        ingress = MagicMock()
        ingress.handoff_lost = AsyncMock(return_value=handoff_lost)
        handler.event_processor.stage_ingress = ingress
        pipeline = AsyncMock()
        handler.event_processor.processor.indexing_pipeline = pipeline
        return handler, pipeline

    @pytest.mark.asyncio
    async def test_a_replayed_unforced_reindex_of_an_indexed_xlsx_makes_no_vector_store_call(self) -> None:
        handler, pipeline = self._indexed_xlsx(handoff_lost=False)
        payload = {"recordId": "r1", "virtualRecordId": "vr1", **self._XLSX}

        events = await _collect_events(handler, EventTypes.REINDEX_RECORD.value, payload)

        assert [e.event for e in events] == ["parsing_complete", "indexing_complete"]
        # Neither the embedding delete, nor the point delete, nor any call on the vector store.
        pipeline.bulk_delete_embeddings.assert_not_awaited()
        pipeline.delete_points_for_virtual_record.assert_not_awaited()
        assert pipeline.vector_db_service.mock_calls == []
        assert pipeline.mock_calls == []

    @pytest.mark.asyncio
    async def test_a_lost_hand_off_still_runs_without_taking_the_points_out_first(self) -> None:
        handler, pipeline = self._indexed_xlsx(handoff_lost=True)
        handler.event_processor.on_event = MagicMock(return_value=_async_gen_events([
            {"event": "parsing_complete", "data": {"record_id": "r1"}},
            {"event": "indexing_complete", "data": {"record_id": "r1"}},
        ]))
        payload = {"recordId": "r1", "virtualRecordId": "vr1", "orgId": "org-1", "signedUrl": "https://example.com/f.xlsx", **self._XLSX}

        with patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock, return_value=b"x"):
            await _collect_events(handler, EventTypes.REINDEX_RECORD.value, payload)

        handler.event_processor.on_event.assert_called_once()
        pipeline.bulk_delete_embeddings.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_forced_reindex_of_an_indexed_xlsx_still_runs_without_taking_the_points_out_first(self) -> None:
        handler, pipeline = self._indexed_xlsx(handoff_lost=False)
        handler.event_processor.on_event = MagicMock(return_value=_async_gen_events([
            {"event": "parsing_complete", "data": {"record_id": "r1"}},
            {"event": "indexing_complete", "data": {"record_id": "r1"}},
        ]))
        payload = {"recordId": "r1", "virtualRecordId": "vr1", "orgId": "org-1", "signedUrl": "https://example.com/f.xlsx", "forceReindex": True, **self._XLSX}

        with patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock, return_value=b"x"):
            await _collect_events(handler, EventTypes.REINDEX_RECORD.value, payload)

        handler.event_processor.on_event.assert_called_once()
        pipeline.bulk_delete_embeddings.assert_not_awaited()

    # ---- the replay set: an exact replay of a delivery that completed the record -----------------

    @staticmethod
    async def _until_it_starts_work(handler, event_type: str, payload: dict) -> list[IndexingEvent]:
        """What the handler yields up to the first sign it is about to download: a replay ends before it."""
        seen: list[IndexingEvent] = []
        try:
            async for event in handler.process_event(event_type, payload):
                seen.append(event.event)
                if event.event == IndexingEvent.START_DOWNLOAD:
                    break
        except Exception:  # the full path runs into the bare test doubles
            pass
        return seen

    #: What the handler yields when it acknowledges an event without work.
    _ACK = [IndexingEvent.PARSING_COMPLETE, IndexingEvent.INDEXING_COMPLETE]

    @staticmethod
    async def _completed_by(redis, record_id: str = "r1", *deliveries: tuple[str, str, str]) -> None:
        """Each delivery completed the record in turn, at 1, 2, ...: the last one is the record's ``lastIndexTimestamp``."""
        from app.modules.indexing import replay_set

        for at, (event_id, delivery_id, flags) in enumerate(deliveries, start=1):
            await replay_set.record_delivery(
                redis, record_id, event_id=event_id, delivery_id=delivery_id or None, flags=flags, completed_at_ms=at
            )

    def _completed_record_handler(self, redis, indexed_at: int = 1) -> RecordEventHandler:
        """A handler over a record whose last COMPLETED write was at ``indexed_at``."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_document = AsyncMock(return_value={
            "orgId": "org-1", "_key": "r1", "virtualRecordId": "vr1", "contentRev": "rev-1", "mimeType": "application/pdf",
            "indexingStatus": ProgressStatus.COMPLETED.value, "extractionStatus": ProgressStatus.COMPLETED.value,
            "lastIndexTimestamp": indexed_at,
        })
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)
        handler.event_processor.processor.indexing_pipeline = AsyncMock()
        handler._advisory_redis = AsyncMock(return_value=redis)
        return handler

    @staticmethod
    def _update(**extra: object) -> dict:
        return {"recordId": "r1", "virtualRecordId": "vr1", "mimeType": "application/pdf", "extension": "pdf", **extra}

    @pytest.fixture
    async def redis(self) -> AsyncIterator[Any]:
        import fakeredis.aioredis

        client = fakeredis.aioredis.FakeRedis(decode_responses=True)
        yield client
        await client.aclose()

    @pytest.mark.asyncio
    async def test_a_replayed_update_of_a_completed_delivery_does_no_work(self, redis) -> None:
        await self._completed_by(redis, "r1", ("evt-42", "t-0-42", ""))
        handler = self._completed_record_handler(redis)

        events = await self._until_it_starts_work(
            handler, EventTypes.UPDATE_RECORD.value, self._update(_event_id="evt-42", _delivery_id="t-0-42")
        )

        assert events == self._ACK
        handler.event_processor.processor.indexing_pipeline.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_replay_is_noted_as_a_skip_on_the_end_line(self, redis) -> None:
        await self._completed_by(redis, "r1", ("evt-42", "t-0-42", ""))
        handler = self._completed_record_handler(redis)
        timeline, token = indexing_timing.begin_record("r1")
        try:
            await self._until_it_starts_work(
                handler, EventTypes.UPDATE_RECORD.value, self._update(_event_id="evt-42", _delivery_id="t-0-42")
            )
            assert (timeline.facts.get("outcome"), timeline.facts.get("reason")) == ("skipped", "replayed")
        finally:
            indexing_timing.end_record(timeline, token, outcome="ok")
        # index.end says it: the handler's own line is DEBUG only
        said = {level: [str(c.args) for c in getattr(handler.logger, level).call_args_list] for level in ("debug", "info")}
        assert any("Replay of a delivery" in m for m in said["debug"])
        assert not any("Replay of a delivery" in m for m in said["info"])

    @pytest.mark.asyncio
    async def test_the_replay_is_identified_by_the_envelope_event_id(self, redis) -> None:
        await self._completed_by(redis, "r1", ("evt-9", "t-0-9", ""))
        update = EventTypes.UPDATE_RECORD.value

        # The event id alone is enough (a replay that carries no delivery id).
        handler = self._completed_record_handler(redis)
        assert await self._until_it_starts_work(handler, update, self._update(_event_id="evt-9")) == self._ACK
        # The same event id under another delivery id is not the stored delivery: it runs.
        handler = self._completed_record_handler(redis)
        assert IndexingEvent.START_DOWNLOAD in await self._until_it_starts_work(
            handler, update, self._update(_event_id="evt-9", _delivery_id="t-7-1")
        )

    @pytest.mark.asyncio
    async def test_a_new_event_on_a_reused_delivery_id_runs(self, redis) -> None:
        # After a broker offset reset (a recreated topic, a recreated queue table) a genuine new update can
        # carry a delivery id the set already holds for an older event: it must run, not be skipped.
        await self._completed_by(redis, "r1", ("evt-E1", "t-0-42", ""))
        handler = self._completed_record_handler(redis)

        events = await self._until_it_starts_work(
            handler, EventTypes.UPDATE_RECORD.value, self._update(_event_id="evt-E2", _delivery_id="t-0-42")
        )

        assert IndexingEvent.START_DOWNLOAD in events

    @pytest.mark.asyncio
    async def test_a_delivery_id_alone_never_acknowledges(self, redis) -> None:
        # No envelope, so no event id: nothing was remembered for it and nothing can match it.
        await self._completed_by(redis, "r1", ("evt-E1", "t-0-42", ""))
        handler = self._completed_record_handler(redis)

        events = await self._until_it_starts_work(
            handler, EventTypes.UPDATE_RECORD.value, self._update(_delivery_id="t-0-42")
        )

        assert IndexingEvent.START_DOWNLOAD in events

    @staticmethod
    async def _consumed(message: dict, delivery_id: str) -> dict:
        """What the handler is given for a message a producer sent: the consumer's own opening and stamping."""
        from app.core import envelope
        from app.modules.indexing.embed_resume import stamp_delivery_id

        opened = await envelope.open_envelope("record-events", message, keys=())
        payload = dict(opened.message["payload"])
        stamp_delivery_id(payload, delivery_id, opened.ctx)
        return payload

    @pytest.mark.asyncio
    async def test_an_unsigned_default_install_remembers_and_acknowledges_a_replay(self, redis, monkeypatch) -> None:
        # No signing (the default install): the producer's event id still identifies the event.
        from app.core import envelope

        monkeypatch.delenv("ENVELOPE_SIGN", raising=False)
        sent = envelope.sign_message(
            "record-events", {"eventType": "updateRecord", "payload": self._update(orgId="org-1")}
        )
        payload = await self._consumed(sent, "t-0-42")
        assert payload["_event_id"] == sent["eventId"]
        handler = self._completed_record_handler(redis)

        # The sink remembers the delivery when the run wrote COMPLETED ...
        await handler._replay_ref(payload).remember("r1", 1)
        # ... and the broker redelivers the same message.
        replay = await self._consumed(sent, "t-0-42")
        events = await self._until_it_starts_work(handler, EventTypes.UPDATE_RECORD.value, replay)

        assert events == self._ACK

    @pytest.mark.asyncio
    async def test_a_message_from_an_older_producer_with_no_event_id_runs_normally(self, redis) -> None:
        old = {"eventType": "updateRecord", "payload": self._update(orgId="org-1")}  # no eventId anywhere
        payload = await self._consumed(old, "t-0-42")
        assert "_event_id" not in payload
        handler = self._completed_record_handler(redis)

        await handler._replay_ref(payload).remember("r1", 1)  # nothing is remembered without an event id
        assert await redis.dbsize() == 0
        events = await self._until_it_starts_work(handler, EventTypes.UPDATE_RECORD.value, payload)

        assert IndexingEvent.START_DOWNLOAD in events

    @pytest.mark.asyncio
    async def test_the_replay_guard_applies_only_to_completed_deliveries(self, redis) -> None:
        await self._completed_by(redis, "r1", ("evt-42", "t-0-42", ""))
        update = EventTypes.UPDATE_RECORD.value

        # A different delivery runs.
        handler = self._completed_record_handler(redis)
        assert IndexingEvent.START_DOWNLOAD in await self._until_it_starts_work(
            handler, update, self._update(_event_id="evt-43", _delivery_id="t-0-43")
        )
        # A vector-store rebuild runs.
        handler = self._completed_record_handler(redis)
        assert IndexingEvent.START_DOWNLOAD in await self._until_it_starts_work(
            handler, update, self._update(_event_id="evt-42", _delivery_id="t-0-42", vectorDbOnly=True)
        )
        # Enrichment that was cut short runs.
        handler = self._completed_record_handler(redis)
        handler.event_processor.graph_provider.get_document.return_value["extractionStatus"] = (
            ProgressStatus.IN_PROGRESS.value
        )
        assert IndexingEvent.START_DOWNLOAD in await self._until_it_starts_work(
            handler, update, self._update(_event_id="evt-42", _delivery_id="t-0-42")
        )
        # A record that is not COMPLETED (a newer update is in flight) runs.
        handler = self._completed_record_handler(redis)
        handler.event_processor.graph_provider.get_document.return_value["indexingStatus"] = (
            ProgressStatus.IN_PROGRESS.value
        )
        assert IndexingEvent.START_DOWNLOAD in await self._until_it_starts_work(
            handler, update, self._update(_event_id="evt-42", _delivery_id="t-0-42")
        )
        # A lost hand-off runs.
        handler = self._completed_record_handler(redis)
        ingress = MagicMock()
        ingress.handoff_lost = AsyncMock(return_value=True)
        handler.event_processor.stage_ingress = ingress
        assert IndexingEvent.START_DOWNLOAD in await self._until_it_starts_work(
            handler, update, self._update(_event_id="evt-42", _delivery_id="t-0-42")
        )

    @pytest.mark.asyncio
    async def test_a_completed_forced_reindex_redelivered_is_acknowledged(self, redis) -> None:
        await self._completed_by(redis, "r1", ("evt-50", "t-0-50", "F"))
        handler = self._completed_record_handler(redis)

        events = await self._until_it_starts_work(
            handler, EventTypes.REINDEX_RECORD.value, self._update(_event_id="evt-50", _delivery_id="t-0-50", forceReindex=True)
        )

        assert events == self._ACK
        handler.event_processor.processor.indexing_pipeline.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_replayed_window_of_two_completed_updates_does_no_work(self, redis) -> None:
        # U1 and U2 both completed, then a rebalance replays the window from before U1.
        await self._completed_by(redis, "r1", ("evt-10", "t-0-10", ""), ("evt-15", "t-0-15", ""))
        handler = self._completed_record_handler(redis, indexed_at=2)

        for delivery_id in ("t-0-10", "t-0-15"):
            events = await self._until_it_starts_work(
                handler, EventTypes.UPDATE_RECORD.value, self._update(_event_id=delivery_id.replace("t-0-", "evt-"), _delivery_id=delivery_id)
            )
            assert events == self._ACK, delivery_id

    @pytest.mark.asyncio
    async def test_a_forced_original_runs_after_a_non_forced_recovery_with_the_same_id(self, redis) -> None:
        # Stale recovery republished the interrupted run as a non-forced event carrying its delivery id; it
        # completed. The PEL-reclaimed forced original has that id and asks for more: it runs.
        await self._completed_by(redis, "r1", ("evt-60", "t-0-60", ""))
        handler = self._completed_record_handler(redis)

        events = await self._until_it_starts_work(
            handler, EventTypes.REINDEX_RECORD.value, self._update(_event_id="evt-60", _delivery_id="t-0-60", forceReindex=True)
        )

        assert IndexingEvent.START_DOWNLOAD in events

    @pytest.mark.asyncio
    async def test_a_different_stage_set_runs(self, redis) -> None:
        from app.modules.indexing import replay_set

        flags = replay_set.flags_of({"forceReindex": True, "stages": ["classify"]})
        await self._completed_by(redis, "r1", ("evt-70", "t-0-70", flags))
        handler = self._completed_record_handler(redis)

        events = await self._until_it_starts_work(
            handler, EventTypes.REINDEX_RECORD.value,
            self._update(_event_id="evt-70", _delivery_id="t-0-70", forceReindex=True, stages=["entities"]),
        )

        assert IndexingEvent.START_DOWNLOAD in events

    @pytest.mark.asyncio
    async def test_without_the_set_a_replay_does_what_it_always_did(self, redis, monkeypatch) -> None:
        # The set is an optimisation: absent, evicted, unreachable or switched off, nothing else changes.
        await self._completed_by(redis, "r1", ("evt-42", "t-0-42", ""))
        update = EventTypes.UPDATE_RECORD.value

        # Evicted: the entry is gone.
        await redis.flushall()
        handler = self._completed_record_handler(redis)
        assert IndexingEvent.START_DOWNLOAD in await self._until_it_starts_work(
            handler, update, self._update(_event_id="evt-42", _delivery_id="t-0-42")
        )
        # Unreachable: the read raises.
        broken = MagicMock()
        broken.hgetall = AsyncMock(side_effect=ConnectionError("down"))
        handler = self._completed_record_handler(broken)
        assert IndexingEvent.START_DOWNLOAD in await self._until_it_starts_work(
            handler, update, self._update(_event_id="evt-42", _delivery_id="t-0-42")
        )
        # Switched off, with the entry present.
        await self._completed_by(redis, "r1", ("evt-42", "t-0-42", ""))
        monkeypatch.setenv("REPLAY_SET", "off")
        handler = self._completed_record_handler(redis)
        assert IndexingEvent.START_DOWNLOAD in await self._until_it_starts_work(
            handler, update, self._update(_event_id="evt-42", _delivery_id="t-0-42")
        )

    @pytest.mark.asyncio
    async def test_an_older_update_that_ran_again_makes_the_newer_one_run(self, redis) -> None:
        # U1 then U2 of one record: U1's entry was never written (or was trimmed), U2's was, and a replay
        # of the window follows. U1 is unknown, so it runs again, and it may index U1's bytes (a signed URL
        # names that version). U2 must then run too, or the record is left on U1's content.
        from app.modules.indexing import replay_set

        await replay_set.record_delivery(redis, "r1", event_id="evt-15", delivery_id="t-0-15", flags="", completed_at_ms=2)
        handler = self._completed_record_handler(redis, indexed_at=2)
        assert IndexingEvent.START_DOWNLOAD in await self._until_it_starts_work(
            handler, EventTypes.UPDATE_RECORD.value, self._update(_event_id="evt-10", _delivery_id="t-0-10")
        )

        # U1's run completes the record again; its entry is written, or that write fails as well.
        for remembered in (True, False):
            await redis.flushall()
            await replay_set.record_delivery(redis, "r1", event_id="evt-15", delivery_id="t-0-15", flags="", completed_at_ms=2)
            if remembered:
                await replay_set.record_delivery(
                    redis, "r1", event_id="evt-10", delivery_id="t-0-10", flags="", completed_at_ms=3
                )
            handler = self._completed_record_handler(redis, indexed_at=3)
            events = await self._until_it_starts_work(
                handler, EventTypes.UPDATE_RECORD.value, self._update(_event_id="evt-15", _delivery_id="t-0-15")
            )
            assert IndexingEvent.START_DOWNLOAD in events, f"U1 re-ran (entry written: {remembered}); U2 must run"

    @pytest.mark.asyncio
    async def test_a_replayed_stage_reindex_that_ran_in_full_redrives_nothing(self, redis) -> None:
        # The first delivery found no stage state for the revision and fell back to a full reindex, which
        # completed the record and dispatched every stage. Its replay must not redrive the stages again.
        from app.modules.indexing import replay_set

        payload = self._update(_event_id="evt-80", _delivery_id="t-0-80", forceReindex=True, stages=["classify"])
        await self._completed_by(redis, "r1", ("evt-80", "t-0-80", replay_set.flags_of(payload)))
        handler = self._completed_record_handler(redis)
        ingress = MagicMock()
        ingress.handoff_lost = AsyncMock(return_value=False)
        ingress.redrive = AsyncMock(return_value=["classify"])
        handler.event_processor.stage_ingress = ingress

        events = await self._until_it_starts_work(handler, EventTypes.REINDEX_RECORD.value, payload)

        assert events == [IndexingEvent.PARSING_COMPLETE, IndexingEvent.INDEXING_COMPLETE]
        ingress.redrive.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_new_record_already_completed(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "orgId": "org-1", "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.COMPLETED.value,
            "mimeType": "application/pdf",
        }
        gp.get_document = AsyncMock(return_value=record)
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        payload = {"recordId": "r1", "virtualRecordId": "vr1", "mimeType": "application/pdf", "extension": "pdf"}
        events = await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        assert len(events) == 2
        assert events[0].event == "parsing_complete"
        assert events[1].event == "indexing_complete"

    @pytest.mark.asyncio
    async def test_reindex_record_already_completed(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "orgId": "org-1", "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.COMPLETED.value,
            "mimeType": "application/pdf",
        }
        gp.get_document = AsyncMock(return_value=record)
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        payload = {"recordId": "r1", "virtualRecordId": "vr1", "mimeType": "application/pdf", "extension": "pdf"}
        events = await _collect_events(handler, EventTypes.REINDEX_RECORD.value, payload)

        assert len(events) == 2


    @pytest.mark.asyncio
    @pytest.mark.parametrize("event_type", [EventTypes.NEW_RECORD.value, EventTypes.REINDEX_RECORD.value])
    async def test_a_cut_short_enrichment_is_resumed_and_then_promotes_its_duplicates(self, event_type) -> None:
        """Indexed, enrichment IN_PROGRESS: the handler enriching it was cancelled.

        Acknowledging the redelivery would leave the enrichment unfinished and
        every duplicate parked behind it QUEUED for good.
        """
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "orgId": "org-1", "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.COMPLETED.value,
            "extractionStatus": ProgressStatus.IN_PROGRESS.value,
            "origin": OriginTypes.UPLOAD.value,
            "mimeType": "application/pdf",
        }
        gp.get_document = AsyncMock(side_effect=lambda *_a, **_k: dict(record))
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        async def enrichment_finishes(*_a, **_k) -> AsyncGenerator:
            record["extractionStatus"] = ProgressStatus.COMPLETED.value
            async for event in _async_gen_events([
                {"event": "parsing_complete", "data": {"record_id": "r1"}},
                {"event": "indexing_complete", "data": {"record_id": "r1"}},
            ]):
                yield event

        handler.event_processor.on_event = MagicMock(side_effect=enrichment_finishes)
        payload = {
            "recordId": "r1", "orgId": "org-1", "virtualRecordId": "vr1",
            "mimeType": "application/pdf", "extension": "pdf",
            "signedUrl": "https://example.com/file.pdf",
        }

        with patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock, return_value=b"pdf"):
            await _collect_events(handler, event_type, payload)

        handler.event_processor.on_event.assert_called_once()
        gp.update_queued_duplicates_status.assert_awaited_once_with(
            "r1", ProgressStatus.COMPLETED.value, "vr1", entities_owed=False, promoted_ids=ANY, run_md5=None,
        )


    @pytest.mark.asyncio
    async def test_a_deferred_entity_lookup_is_retried_and_its_last_attempt_keeps_the_record_searchable(
        self,
    ) -> None:
        """Indexing finished, then resolution could not look an entity up (a
        4xx from the store here). Every attempt but the last leaves the
        enrichment IN_PROGRESS for the redelivery; the last ends only the
        enrichment FAILED."""
        from app.exceptions.indexing_exceptions import EntityLookupUnavailableError

        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "orgId": "org-1", "_key": "r1", "virtualRecordId": "vr1", "origin": OriginTypes.UPLOAD.value,
            "indexingStatus": ProgressStatus.QUEUED.value, "mimeType": "application/pdf",
        }
        gp.get_document = AsyncMock(side_effect=lambda *_a, **_k: dict(record))

        async def update_node(_doc_id, _collection, fields) -> bool:
            record.update(fields)
            return True

        gp.update_node = AsyncMock(side_effect=update_node)

        gp.write_attempt_start = attempt_start_via(gp)
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        class _StoreRefused(Exception):
            status_code = 400

        async def indexed_then_deferred(*_a, **_k) -> AsyncGenerator:
            record.update(
                indexingStatus=ProgressStatus.COMPLETED.value,
                extractionStatus=ProgressStatus.IN_PROGRESS.value,
            )
            yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id="r1"))
            raise EntityLookupUnavailableError("lookup could not run") from _StoreRefused()

        handler.event_processor.on_event = MagicMock(side_effect=indexed_then_deferred)
        payload = {
            "recordId": "r1", "orgId": "org-1", "virtualRecordId": "vr1",
            "mimeType": "application/pdf", "extension": "pdf",
            "signedUrl": "https://example.com/file.pdf",
        }

        with patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock, return_value=b"pdf"):
            with pytest.raises(EntityLookupUnavailableError):
                await _collect_events(handler, EventTypes.NEW_RECORD.value, {**payload, "is_final_failure": False})
            assert record["indexingStatus"] == ProgressStatus.COMPLETED.value
            assert record["extractionStatus"] == ProgressStatus.IN_PROGRESS.value

            with pytest.raises(EntityLookupUnavailableError):
                await _collect_events(handler, EventTypes.NEW_RECORD.value, {**payload, "is_final_failure": True})

        assert handler.event_processor.on_event.call_count == 2
        assert record["indexingStatus"] == ProgressStatus.COMPLETED.value, "still searchable"
        assert record["extractionStatus"] == ProgressStatus.FAILED.value

    @staticmethod
    def _record_that_indexes_then_fails(handler, error: Exception, *, indexes: bool = True) -> dict:
        gp = handler.event_processor.graph_provider
        record = {
            "orgId": "org-1", "_key": "r1", "virtualRecordId": "vr1", "origin": OriginTypes.UPLOAD.value,
            "indexingStatus": ProgressStatus.QUEUED.value, "mimeType": "application/pdf",
        }
        gp.get_document = AsyncMock(side_effect=lambda *_a, **_k: dict(record))

        async def update_node(_doc_id, _collection, fields) -> bool:
            record.update(fields)
            return True

        gp.update_node = AsyncMock(side_effect=update_node)

        gp.write_attempt_start = attempt_start_via(gp)
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        async def on_event(*_a, **_k) -> AsyncGenerator:
            record["indexingStatus"] = ProgressStatus.IN_PROGRESS.value
            if indexes:
                record.update(
                    indexingStatus=ProgressStatus.COMPLETED.value,
                    extractionStatus=ProgressStatus.IN_PROGRESS.value,
                )
            yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id="r1"))
            raise error

        handler.event_processor.on_event = MagicMock(side_effect=on_event)
        return record

    _SIGNED_PAYLOAD = {
        "recordId": "r1", "orgId": "org-1", "virtualRecordId": "vr1",
        "mimeType": "application/pdf", "extension": "pdf",
        "signedUrl": "https://example.com/file.pdf", "is_final_failure": True,
    }

    @pytest.mark.asyncio
    async def test_a_final_first_attempt_that_indexed_then_failed_enriching_stays_searchable(self) -> None:
        """No earlier attempt left a resume state (one delivery allowed, or the
        earlier ones failed before indexing): the last attempt indexed the
        record, then its enrichment failed."""
        from app.exceptions.indexing_exceptions import EntityLookupUnavailableError

        handler = _make_handler()
        record = self._record_that_indexes_then_fails(handler, EntityLookupUnavailableError("lookup could not run"))

        with patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock, return_value=b"pdf"):
            with pytest.raises(EntityLookupUnavailableError):
                await _collect_events(handler, EventTypes.NEW_RECORD.value, dict(self._SIGNED_PAYLOAD))

        assert record["indexingStatus"] == ProgressStatus.COMPLETED.value, "still searchable"
        assert record["extractionStatus"] == ProgressStatus.FAILED.value

    @pytest.mark.asyncio
    async def test_a_final_first_attempt_that_failed_while_indexing_is_failed(self) -> None:
        handler = _make_handler()
        record = self._record_that_indexes_then_fails(handler, ConnectionError("vector store down"), indexes=False)

        with patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock, return_value=b"pdf"):
            with pytest.raises(ConnectionError):
                await _collect_events(handler, EventTypes.NEW_RECORD.value, dict(self._SIGNED_PAYLOAD))

        assert record["indexingStatus"] == ProgressStatus.FAILED.value

    @pytest.mark.asyncio
    async def test_a_force_reindex_that_fails_on_its_final_attempt_says_the_record_may_have_no_vectors(self) -> None:
        """A forced run removes the earlier index first: its FAILED reason tells an admin the record may not be searchable."""
        from app.services.messaging.kafka.handlers.record import (
            FORCE_REINDEX_FAILED_NOTE,
        )

        handler = _make_handler()
        record = self._record_that_indexes_then_fails(handler, ConnectionError("vector store down"), indexes=False)
        payload = {**self._SIGNED_PAYLOAD, "forceReindex": True, "refreshPaidOutputs": True}

        with patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock, return_value=b"pdf"):
            with pytest.raises(ConnectionError):
                await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        assert record["indexingStatus"] == ProgressStatus.FAILED.value
        assert FORCE_REINDEX_FAILED_NOTE in (record.get("reason") or "")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("connector", [{"_key": "conn-1", "isActive": False}, None], ids=["inactive", "removed"])
    async def test_a_cut_short_enrichment_on_a_stopped_connector_ends_and_releases_its_copies(
        self, connector
    ) -> None:
        """The record stays searchable; its enrichment ends, so its QUEUED copies are promoted."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        rows = {
            "r1": {
                "_key": "r1", "orgId": "org-1", "md5Checksum": "m1", "virtualRecordId": "vr1",
                "indexingStatus": ProgressStatus.COMPLETED.value,
                "extractionStatus": ProgressStatus.IN_PROGRESS.value,
                "connectorId": "conn-1", "origin": OriginTypes.CONNECTOR.value, "mimeType": "application/pdf",
            },
            "copy": {
                "_key": "copy", "orgId": "org-1", "md5Checksum": "m1", "virtualRecordId": "vr-old",
                "indexingStatus": ProgressStatus.QUEUED.value,
            },
        }

        async def get_document(doc_id, collection, **_k) -> dict | None:
            if collection == CollectionNames.APPS.value:
                return connector
            return dict(rows[doc_id]) if doc_id in rows else None

        async def update_node(doc_id, _collection, fields) -> bool:
            rows[doc_id].update(fields)
            return True

        async def promote(record_id, status, vrid=None, *_a, **_k) -> int:
            fields = copy_enrichment_fields(status, rows[record_id], 0)
            queued = [r for k, r in rows.items() if k != record_id and r.get("indexingStatus") == ProgressStatus.QUEUED.value]
            for r in queued:
                r.update(indexingStatus=status, virtualRecordId=vrid, **fields)
            return len(queued)

        gp.get_document = AsyncMock(side_effect=get_document)
        gp.update_node = AsyncMock(side_effect=update_node)
        gp.write_attempt_start = attempt_start_via(gp)
        gp.update_queued_duplicates_status = AsyncMock(side_effect=promote)
        gp.get_records_by_virtual_record_id = AsyncMock(return_value=[])
        handler.event_processor.on_event = MagicMock()

        payload = {"recordId": "r1", "orgId": "org-1", "virtualRecordId": "vr1", "mimeType": "application/pdf", "extension": "pdf"}
        await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        handler.event_processor.on_event.assert_not_called()
        assert rows["r1"]["indexingStatus"] == ProgressStatus.COMPLETED.value, "still searchable"
        assert rows["r1"]["extractionStatus"] == ProgressStatus.NOT_STARTED.value
        assert rows["copy"]["indexingStatus"] == ProgressStatus.COMPLETED.value
        assert rows["copy"]["virtualRecordId"] == "vr1"


class TestPromotedCodeCopiesAskForTheirRepoBuild:
    """A promoted copy can be its own repo's last file (a fork, a mirror), and
    its promotion is the only status change it gets (R-5)."""

    @staticmethod
    def _handler(rows: dict[str, dict]) -> MagicMock:
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_records_by_virtual_record_id = AsyncMock(return_value=list(rows))
        gp.get_document = AsyncMock(side_effect=lambda key, *_a, **_k: rows.get(key))
        handler._ask_for_code_edge_build = AsyncMock()
        return handler

    @staticmethod
    def _code(key: str, group: str) -> dict:
        return {"_key": key, "orgId": "org-1", "connectorId": "conn-1", "recordGroupId": group,
                "connectorName": "GitHub", "indexingStatus": ProgressStatus.COMPLETED.value}

    @pytest.mark.asyncio
    async def test_each_copys_repo_is_asked_once(self) -> None:
        handler = self._handler({
            "twin": self._code("twin", "repo-a"),
            "fork-1": self._code("fork-1", "repo-b"),
            "fork-2": self._code("fork-2", "repo-b"),
            "doc": {"_key": "doc", "connectorName": "Drive", "indexingStatus": "COMPLETED"},
        })
        await handler.request_code_edge_builds_for_copies("twin", "vr1")
        handler._ask_for_code_edge_build.assert_awaited_once_with("org-1", "conn-1", "repo-b")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [ProgressStatus.COMPLETED.value, ProgressStatus.EMPTY.value])
    async def test_a_release_that_promoted_copies_asks_for_their_builds(self, status: str) -> None:
        """The copies are named: an EMPTY copy keeps its own virtual record, so the twin's id leads to none of them."""
        handler = self._handler({
            "twin": {**self._code("twin", "repo-a"), "indexingStatus": status, "virtualRecordId": "vr1"},
            "fork-1": {**self._code("fork-1", "repo-b"), "indexingStatus": status},
        })
        gp = handler.event_processor.graph_provider
        gp.get_records_by_virtual_record_id = AsyncMock(return_value=["twin"])

        async def promote(*_args: object, promoted_ids: list[str], **_kwargs: object) -> int:
            promoted_ids.append("fork-1")
            return 1

        gp.update_queued_duplicates_status = promote
        handler._reconcile_pending_duplicates = AsyncMock()
        await handler._release_queued_copies("twin")
        handler._ask_for_code_edge_build.assert_awaited_once_with("org-1", "conn-1", "repo-b")

    @pytest.mark.asyncio
    async def test_a_failure_asks_for_the_builds_of_the_copies_that_took_it(self) -> None:
        """They keep their own virtual record: the failed file's id leads to none of them."""
        rows = {"fork-1": self._code("fork-1", "repo-b"), "fork-2": self._code("fork-2", "repo-c")}
        handler = self._handler({key: {**row, "indexingStatus": ProgressStatus.FAILED.value} for key, row in rows.items()})
        gp = handler.event_processor.graph_provider
        gp.get_records_by_virtual_record_id = AsyncMock(return_value=["twin"])

        async def fail_copies(*_args: object, promoted_ids: list[str], **_kwargs: object) -> int:
            promoted_ids.extend(rows)
            return len(rows)

        gp.update_queued_duplicates_status = fail_copies
        for vrid in ("vr1", None):
            handler._ask_for_code_edge_build.reset_mock()
            await handler._propagate_primary_failure_to_queued_duplicates("twin", vrid, "unreadable", run_md5="of-r1")
            asked = {c.args[2] for c in handler._ask_for_code_edge_build.await_args_list}
            assert asked == {"repo-b", "repo-c"}, vrid

    @pytest.mark.asyncio
    async def test_a_failed_lookup_does_not_raise(self) -> None:
        handler = self._handler({})
        handler.event_processor.graph_provider.get_records_by_virtual_record_id = AsyncMock(
            side_effect=ConnectionError("graph down"))
        await handler.request_code_edge_builds_for_copies("twin", "vr1")
        handler._ask_for_code_edge_build.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_one_failed_request_does_not_skip_the_other_repos(self) -> None:
        handler = self._handler({
            "twin": self._code("twin", "repo-a"),
            "fork-1": self._code("fork-1", "repo-b"),
            "fork-2": self._code("fork-2", "repo-c"),
        })
        handler._ask_for_code_edge_build = AsyncMock(side_effect=[ConnectionError("broker down"), None])
        await handler.request_code_edge_builds_for_copies("twin", "vr1")
        asked = {c.args[2] for c in handler._ask_for_code_edge_build.await_args_list}
        assert asked == {"repo-b", "repo-c"}


class TestReleasingQueuedCopies:
    """The copies are QUEUED with their messages acknowledged, so their twin's
    delivery is the only thing that can release them: a release that did not
    happen must fail that delivery, never commit."""

    @staticmethod
    def _graph(handler, twin_extraction, connector=None) -> tuple[dict, dict]:
        gp = handler.event_processor.graph_provider
        rows = {
            "r1": {
                "_key": "r1", "orgId": "org-1", "md5Checksum": "m1", "virtualRecordId": "vr1",
                "indexingStatus": ProgressStatus.COMPLETED.value, "extractionStatus": twin_extraction,
                "connectorId": "conn-1", "origin": OriginTypes.CONNECTOR.value, "mimeType": "application/pdf",
            },
            "copy": {
                "_key": "copy", "orgId": "org-1", "md5Checksum": "m1", "virtualRecordId": "vr-old",
                "indexingStatus": ProgressStatus.QUEUED.value,
            },
        }
        state = {"failing_record_reads": 0, "connector_read_fails": False, "promotion_fails": 0}

        async def get_document(doc_id, collection, *, raise_on_error=False, **_k) -> dict | None:
            failing = (
                state["connector_read_fails"] if collection == CollectionNames.APPS.value
                else state["failing_record_reads"] > 0 and gp.get_document.await_count > 1
            )
            if failing:
                if collection != CollectionNames.APPS.value:
                    state["failing_record_reads"] -= 1
                # Both providers log a failed read and answer None unless asked to raise.
                if raise_on_error:
                    raise ConnectionError("graph unavailable")
                return None
            if collection == CollectionNames.APPS.value:
                return connector
            return dict(rows[doc_id]) if doc_id in rows else None

        async def update_node(doc_id, _collection, fields) -> bool:
            rows[doc_id].update(fields)
            return True

        async def promote(record_id, status, vrid=None, *_a, **_k) -> int:
            if state["promotion_fails"]:
                state["promotion_fails"] -= 1
                return -1
            fields = copy_enrichment_fields(status, rows[record_id], 0)
            queued = [r for k, r in rows.items() if k != record_id and r.get("indexingStatus") == ProgressStatus.QUEUED.value]
            for r in queued:
                r.update(indexingStatus=status, virtualRecordId=vrid, **fields)
            return len(queued)

        gp.get_document = AsyncMock(side_effect=get_document)
        gp.update_node = AsyncMock(side_effect=update_node)
        gp.write_attempt_start = attempt_start_via(gp)
        gp.update_queued_duplicates_status = AsyncMock(side_effect=promote)
        gp.get_records_by_virtual_record_id = AsyncMock(return_value=[])
        return rows, state

    _PAYLOAD = {"recordId": "r1", "orgId": "org-1", "virtualRecordId": "vr1", "mimeType": "application/pdf", "extension": "pdf"}

    @pytest.mark.asyncio
    async def test_a_failed_reread_fails_the_attempt_and_the_redelivery_releases_the_copies(self) -> None:
        handler = _make_handler()
        rows, state = self._graph(handler, ProgressStatus.COMPLETED.value, connector={"isActive": True})
        state["failing_record_reads"] = 1

        with pytest.raises(ConnectionError):
            await _collect_events(handler, EventTypes.NEW_RECORD.value, dict(self._PAYLOAD))
        assert rows["copy"]["indexingStatus"] == ProgressStatus.QUEUED.value

        await _collect_events(handler, EventTypes.NEW_RECORD.value, dict(self._PAYLOAD))
        assert rows["copy"]["indexingStatus"] == ProgressStatus.COMPLETED.value
        assert rows["copy"]["virtualRecordId"] == "vr1"

    @pytest.mark.asyncio
    async def test_a_failed_promotion_fails_the_attempt_so_it_is_redelivered(self) -> None:
        handler = _make_handler()
        rows, state = self._graph(handler, ProgressStatus.COMPLETED.value, connector={"isActive": True})
        state["promotion_fails"] = 1
        handler._reconcile_pending_duplicates = AsyncMock()

        with pytest.raises(IndexingError, match="queued copies"):
            await _collect_events(handler, EventTypes.NEW_RECORD.value, dict(self._PAYLOAD))
        handler._reconcile_pending_duplicates.assert_not_awaited()

        await _collect_events(handler, EventTypes.NEW_RECORD.value, dict(self._PAYLOAD))
        assert rows["copy"]["indexingStatus"] == ProgressStatus.COMPLETED.value

    @pytest.mark.asyncio
    async def test_a_resumed_enrichment_failing_every_attempt_stays_searchable_and_releases_its_copies(self) -> None:
        handler = _make_handler()
        rows, state = self._graph(handler, ProgressStatus.IN_PROGRESS.value)
        state["connector_read_fails"] = True

        with pytest.raises(ConnectionError):
            await _collect_events(
                handler, EventTypes.NEW_RECORD.value, {**self._PAYLOAD, "is_final_failure": True}
            )

        assert rows["r1"]["indexingStatus"] == ProgressStatus.COMPLETED.value, "still searchable"
        assert rows["r1"]["extractionStatus"] == ProgressStatus.FAILED.value
        assert rows["copy"]["indexingStatus"] == ProgressStatus.COMPLETED.value
        # Searchable now; it owes the outcome the revision's follower writes (it never copies the twin's).
        assert rows["copy"]["extractionStatus"] == ProgressStatus.NOT_STARTED.value
        assert rows["copy"]["classifyOwed"] is True

    @pytest.mark.asyncio
    async def test_a_blip_on_the_last_attempts_check_never_fails_a_searchable_record(self) -> None:
        """The check's read fails once; the status write's own read then succeeds."""
        handler = _make_handler()
        rows, state = self._graph(handler, ProgressStatus.IN_PROGRESS.value)
        state["connector_read_fails"] = True
        real_get_document = handler.event_processor.graph_provider.get_document.side_effect
        reads_after_the_attempt = {"n": 0}

        async def get_document(doc_id, collection, *, raise_on_error=False, **kw) -> dict | None:
            if collection == CollectionNames.RECORDS.value and raise_on_error and state["connector_read_fails"] is None:
                reads_after_the_attempt["n"] += 1
                if reads_after_the_attempt["n"] == 1:
                    raise ConnectionError("graph unavailable")
            if collection == CollectionNames.APPS.value and state["connector_read_fails"]:
                state["connector_read_fails"] = None  # the attempt is over; what follows is the finally
                raise ConnectionError("graph unavailable")
            return await real_get_document(doc_id, collection, raise_on_error=raise_on_error, **kw)

        handler.event_processor.graph_provider.get_document = AsyncMock(side_effect=get_document)

        with pytest.raises(ConnectionError):
            await _collect_events(
                handler, EventTypes.NEW_RECORD.value, {**self._PAYLOAD, "is_final_failure": True}
            )

        assert reads_after_the_attempt["n"] >= 1, "the check's read was the one that failed"
        assert rows["r1"]["indexingStatus"] == ProgressStatus.COMPLETED.value, "never FAILED/FAILED"
        assert rows["r1"]["extractionStatus"] in (ProgressStatus.FAILED.value, ProgressStatus.IN_PROGRESS.value)


# ===================================================================
# Connector active/inactive checks
# ===================================================================

class TestConnectorActiveCheck:
    """Tests for connector active/inactive logic."""

    @pytest.mark.asyncio
    async def test_connector_not_found_skips_indexing(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "connectorId": "conn-1",
            "origin": OriginTypes.CONNECTOR.value,
            "mimeType": "application/pdf",
        }

        # The record, the connector for the delete hold (None), the connector for the
        # connector check (None), then the record again for the finally block's status check
        gp.get_document = AsyncMock(side_effect=[record, None, None, record])
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        payload = {"recordId": "r1", "mimeType": "application/pdf", "extension": "pdf"}
        events = await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        assert len(events) == 2
        assert events[0].event == "parsing_complete"
        assert events[1].event == "indexing_complete"

    @pytest.mark.asyncio
    async def test_connector_inactive_skips_indexing(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "extractionStatus": ProgressStatus.NOT_STARTED.value,
            "connectorId": "conn-1",
            "origin": OriginTypes.CONNECTOR.value,
            "mimeType": "application/pdf",
        }
        connector_instance = {"_key": "conn-1", "isActive": False}

        # The record, the connector for the delete hold, the connector for the connector check,
        # __update_document_status, then the finally block's record fetch
        gp.get_document = AsyncMock(side_effect=[record, connector_instance, connector_instance, record, record])
        gp.update_node = AsyncMock(return_value=True)
        gp.write_attempt_start = attempt_start_via(gp)
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        payload = {"recordId": "r1", "mimeType": "application/pdf", "extension": "pdf"}
        events = await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        assert len(events) == 2
        gp.update_node.assert_awaited()

    async def _run_on_active_connector(
        self, record_fields: dict, connector_config: object = None, payload_fields: dict | None = None,
        *, event_type: str = EventTypes.NEW_RECORD.value, active: bool = True, waiting_copy: dict | None = None,
    ) -> MagicMock:
        handler = self.handler = _make_handler()
        # The connector's saved config; an exception is a failed read.
        handler.config_service.get_config = AsyncMock(
            side_effect=connector_config if isinstance(connector_config, Exception) else None,
            return_value=connector_config or {},
        )
        gp = handler.event_processor.graph_provider
        if waiting_copy is None:
            # With the real signature: a call the method does not take fails here too.
            handler._trigger_next_queued_duplicate = create_autospec(handler._trigger_next_queued_duplicate)
            self.trigger_next = handler._trigger_next_queued_duplicate
        else:
            gp.find_next_queued_duplicate = AsyncMock(return_value=waiting_copy)
            gp._create_reindex_event_payload = AsyncMock(return_value={"recordId": waiting_copy["_key"]})
            handler._publish_reindex_event = create_autospec(handler._publish_reindex_event)
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "connectorId": "conn-1",
            "origin": OriginTypes.CONNECTOR.value,
            "mimeType": "application/pdf",
            **record_fields,
        }
        connector_instance = {"_key": "conn-1", "isActive": active}
        gp.get_document = AsyncMock(side_effect=lambda *a, **k: record if a[1] == CollectionNames.RECORDS.value else connector_instance)
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)
        gp.update_node = AsyncMock(return_value=True)
        gp.write_attempt_start = attempt_start_via(gp)
        ep = handler.event_processor
        ep.stage_ingress = self.stages = MagicMock(
            redrive=AsyncMock(return_value=["classify"]), handoff_lost=AsyncMock(return_value=False), owns_record=AsyncMock(return_value=False),
        )
        ep.on_event = MagicMock(return_value=_async_gen_events([
            {"event": "parsing_complete", "data": {"record_id": "r1"}},
            {"event": "indexing_complete", "data": {"record_id": "r1"}},
        ]))
        payload = {"recordId": "r1", "orgId": "org-1", "mimeType": "application/pdf", "extension": "pdf",
                   "signedUrl": "https://example.com/file.pdf", **(payload_fields or {})}
        with patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock, return_value=b"file content"):
            events = await _collect_events(handler, event_type, payload)
        assert [e.event for e in events] == ["parsing_complete", "indexing_complete"]
        return ep.on_event

    @pytest.mark.asyncio
    async def test_a_queued_event_is_not_indexed_after_automatic_indexing_was_turned_off(self) -> None:
        on_event = await self._run_on_active_connector({"indexingStatus": ProgressStatus.AUTO_INDEX_OFF.value})
        on_event.assert_not_called()
        # Its queued copies get their own turn: the finally block releases none from AUTO_INDEX_OFF.
        self.trigger_next.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("reason", [None, INDEXING_STOPPED])
    async def test_a_record_left_out_after_it_was_queued_hands_over_to_its_waiting_copy(self, reason: str | None) -> None:
        on_event = await self._run_on_active_connector(
            {"indexingStatus": ProgressStatus.AUTO_INDEX_OFF.value, "reason": reason, "md5Checksum": "of-the-file"},
            waiting_copy={"_key": "r2", "recordType": "MAIL"},
        )

        on_event.assert_not_called()
        self.handler._publish_reindex_event.assert_awaited_once_with("r2", {"recordId": "r2"})
        # The record stays as it was: automatic indexing off.
        graph = self.handler.event_processor.graph_provider
        assert [call for call in graph.mock_calls if "indexingStatus" in str(call)] == []
        graph.update_queued_duplicates_status.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("payload", [{"forceReindex": True}, {"refreshIntentId": "i1", "forceReindex": True}, {"firstUse": True}])
    async def test_no_event_queued_before_a_record_was_stopped_by_hand_indexes_it(self, payload: dict) -> None:
        on_event = await self._run_on_active_connector(
            {"indexingStatus": ProgressStatus.AUTO_INDEX_OFF.value, "reason": INDEXING_STOPPED}, payload_fields=payload,
        )
        on_event.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_search_does_not_classify_a_record_stopped_by_hand(self) -> None:
        stopped = {"indexingStatus": ProgressStatus.AUTO_INDEX_OFF.value, "reason": INDEXING_STOPPED, "contentRev": "rev-1"}
        event = first_use_event({**stopped, "_key": "r1", "virtualRecordId": "vr1"}, "org-1")
        await self._run_on_active_connector(stopped, payload_fields=event["payload"], event_type=event["eventType"])
        self.stages.redrive.assert_not_awaited()
        await self._run_on_active_connector({**stopped, "reason": None}, payload_fields=event["payload"], event_type=event["eventType"])
        self.stages.redrive.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_turned_off_connector_leaves_a_record_stopped_by_hand_as_it_is(self) -> None:
        """With the reason CONNECTOR_OFF, turning the connector on would index it."""
        off = {"indexingStatus": ProgressStatus.AUTO_INDEX_OFF.value}
        await self._run_on_active_connector({**off, "reason": INDEXING_STOPPED}, active=False)
        assert not self._reasons_written()
        await self._run_on_active_connector({**off, "reason": None}, active=False)
        assert self._reasons_written() == [CONNECTOR_OFF]

    def _reasons_written(self) -> list[str]:
        calls = self.handler.event_processor.graph_provider.update_node.await_args_list
        return [fields["reason"] for call in calls for fields in (*call.args, *call.kwargs.values()) if isinstance(fields, dict) and fields.get("reason")]

    @pytest.mark.asyncio
    async def test_a_record_parked_while_its_connector_was_off_is_still_indexed(self) -> None:
        on_event = await self._run_on_active_connector(
            {"indexingStatus": ProgressStatus.AUTO_INDEX_OFF.value, "reason": CONNECTOR_OFF}
        )
        on_event.assert_called_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("connector_config", [
        {"filters": {"indexing": {"values": {"enable_manual_sync": {
            "key": "enable_manual_sync", "type": "boolean", "operator": "is", "value": True,
        }}}}},
        RuntimeError("config store down"),
    ], ids=["manual", "unreadable"])
    async def test_a_record_parked_while_off_is_not_indexed_while_its_connector_waits_for_manual_indexing(
        self, connector_config: object,
    ) -> None:
        # The stranded sweep is on: it sends the record again once the mode reads (the sweep-off case is below).
        with patch.object(type(record_module.messaging_env), "stranded_record_republish_after_seconds",
                          new_callable=PropertyMock, return_value=3600):
            on_event = await self._run_on_active_connector(
                {"indexingStatus": ProgressStatus.AUTO_INDEX_OFF.value, "reason": CONNECTOR_OFF}, connector_config,
            )
        on_event.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_record_parked_while_off_is_indexed_on_an_unreadable_mode_when_the_stranded_sweep_is_off(self) -> None:
        # Nothing would send it again: the turn-on re-queue marks it QUEUED after it publishes.
        with patch.object(type(record_module.messaging_env), "stranded_record_republish_after_seconds",
                          new_callable=PropertyMock, return_value=0):
            on_event = await self._run_on_active_connector(
                {"indexingStatus": ProgressStatus.AUTO_INDEX_OFF.value, "reason": CONNECTOR_OFF},
                RuntimeError("config store down"),
            )
        on_event.assert_called_once()

    @pytest.mark.asyncio
    async def test_an_event_the_turn_on_sent_on_an_unread_mode_is_indexed_even_when_the_mode_now_reads_manual(self) -> None:
        # The turn-on could not read the mode (sweep off) and sent it as automatic, then marks it QUEUED: held for a
        # manual index here, it would stay QUEUED with no event left to send it.
        manual = {"filters": {"indexing": {"values": {"enable_manual_sync": {
            "key": "enable_manual_sync", "type": "boolean", "operator": "is", "value": True,
        }}}}}
        on_event = await self._run_on_active_connector(
            {"indexingStatus": ProgressStatus.AUTO_INDEX_OFF.value, "reason": CONNECTOR_OFF}, manual,
            payload_fields={"indexingModeUnread": True},
        )
        on_event.assert_called_once()

    @pytest.mark.asyncio
    async def test_connector_active_proceeds_normally(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "connectorId": "conn-1",
            "origin": OriginTypes.CONNECTOR.value,
            "mimeType": "application/pdf",
        }
        connector_instance = {"_key": "conn-1", "isActive": True}

        # get_document calls: record, connector (delete hold), connector (connector check), then final status check
        gp.get_document = AsyncMock(side_effect=[
            record,
            connector_instance,
            connector_instance,
            record,  # final record fetch in finally block
        ])

        ep = handler.event_processor
        ep.on_event = MagicMock(return_value=_async_gen_events([
            {"event": "parsing_complete", "data": {"record_id": "r1"}},
            {"event": "indexing_complete", "data": {"record_id": "r1"}},
        ]))

        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        payload = {
            "recordId": "r1",
            "orgId": "org-1",
            "mimeType": "application/pdf",
            "extension": "pdf",
            "signedUrl": "https://example.com/file.pdf",
        }

        with patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock) as mock_dl:
            mock_dl.return_value = b"file content"
            events, noted = await _collect_noted(handler, EventTypes.NEW_RECORD.value, payload)

        # Should proceed past the connector check and yield events from processor
        assert len(events) == 2
        assert (noted["size_bytes"], noted["extension"], noted["mime_type"]) == (12, "pdf", "application/pdf")

    @pytest.mark.asyncio
    async def test_non_connector_origin_skips_connector_check(self):
        """Records with origin != CONNECTOR skip the connector active check."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "connectorId": "conn-1",
            "origin": OriginTypes.UPLOAD.value,
            "mimeType": "application/pdf",
        }

        # Only the record fetch + final status check - no connector fetch
        gp.get_document = AsyncMock(side_effect=[record, record])
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        ep = handler.event_processor
        ep.on_event = MagicMock(return_value=_async_gen_events([
            {"event": "parsing_complete", "data": {"record_id": "r1"}},
            {"event": "indexing_complete", "data": {"record_id": "r1"}},
        ]))

        payload = {
            "recordId": "r1",
            "orgId": "org-1",
            "mimeType": "application/pdf",
            "extension": "pdf",
            "signedUrl": "https://example.com/file.pdf",
        }

        with patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock) as mock_dl:
            mock_dl.return_value = b"file content"
            events = await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        assert len(events) == 2


# ===================================================================
# Update record event
# ===================================================================

class TestUpdateRecordEvent:
    """Tests for updateRecord event type."""

    @pytest.mark.asyncio
    async def test_update_record_does_not_take_embeddings_out_before_the_work(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        xlsx_mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": xlsx_mime,
        }
        gp.get_document = AsyncMock(side_effect=[record, record])
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        pipeline = handler.event_processor.processor.indexing_pipeline
        pipeline.bulk_delete_embeddings = AsyncMock(
            return_value={"virtual_record_ids_processed": 1, "success": True}
        )

        ep = handler.event_processor
        ep.on_event = MagicMock(return_value=_async_gen_events([
            {"event": "parsing_complete", "data": {"record_id": "r1"}},
            {"event": "indexing_complete", "data": {"record_id": "r1"}},
        ]))

        payload = {
            "recordId": "r1",
            "virtualRecordId": "vr1",
            "orgId": "org-1",
            "mimeType": xlsx_mime,
            "extension": "xlsx",
            "signedUrl": "https://example.com/file.xlsx",
        }

        with patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock) as mock_dl:
            mock_dl.return_value = b"file content"
            events = await _collect_events(handler, EventTypes.UPDATE_RECORD.value, payload)

        ep.on_event.assert_called_once()
        pipeline.bulk_delete_embeddings.assert_not_awaited()
        assert len(events) == 2


# ===================================================================
# Unsupported file types
# ===================================================================

class TestUnsupportedFileType:
    """Tests for unsupported mime types and extensions."""

    @pytest.mark.parametrize(("extension", "mime_type", "logged"), [
        ("PDF", 'application/pdf; name="Jane.pdf"', ("pdf", "application/pdf")),
        (["pdf"], ["application/pdf"], ("unknown", "unknown")),  # a malformed payload is described, never raised on
        (None, None, ("unknown", "unknown")),
        (3, {"x": 1}, ("unknown", "unknown")),
    ], ids=["known", "lists", "none", "other_types"])
    def test_the_logged_file_type_never_raises_on_a_payload_value(self, extension, mime_type, logged) -> None:
        assert tuple(logged_file_type(extension, mime_type).values()) == logged

    @pytest.mark.asyncio
    async def test_an_extension_judged_from_the_name_is_not_logged(self) -> None:
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        name = "Payroll v2.3 Jane Doe notes"
        gp.get_document = AsyncMock(return_value={
            "_key": "r1", "virtualRecordId": "vr1", "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "recordName": name, "mimeType": "application/x-unknown-type",
        })
        gp.update_node = AsyncMock(return_value=True)
        gp.write_attempt_start = attempt_start_via(gp)
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)
        payload = {"recordId": "r1", "recordName": name, "mimeType": f'application/x-unknown-type; name="{name}"'}

        _events, noted = await _collect_noted(handler, EventTypes.NEW_RECORD.value, payload)

        assert noted["reason"] == "unsupported_type"
        assert (noted["extension"], noted["mime_type"]) == ("unknown", "unknown")
        assert "Jane" not in str(noted)

    @pytest.mark.asyncio
    async def test_unsupported_mime_and_extension(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "application/x-unknown-type",
        }
        gp.get_document = AsyncMock(return_value=record)
        gp.update_node = AsyncMock(return_value=True)
        gp.write_attempt_start = attempt_start_via(gp)
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        payload = {
            "recordId": "r1",
            "mimeType": "application/x-unknown-type",
            "extension": "xyz",
        }
        events, noted = await _collect_noted(handler, EventTypes.NEW_RECORD.value, payload)

        assert len(events) == 2
        # An extension the registry does not know is not logged as such: it can be the text after a name's last dot.
        assert (noted["outcome"], noted["reason"], noted["extension"], noted["mime_type"]) == (
            "skipped", "unsupported_type", "unknown", "unknown")
        updates = gp.update_node.await_args_list[0].args[2]
        assert updates["indexingStatus"] == ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value
        assert updates["extractionStatus"] == ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value


    @pytest.mark.asyncio
    async def test_a_skip_whose_status_write_fails_is_not_noted_as_a_skip(self) -> None:
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_document = AsyncMock(return_value={"_key": "r1", "virtualRecordId": "vr1",
                                                  "indexingStatus": ProgressStatus.NOT_STARTED.value,
                                                  "mimeType": "application/x-unknown-type"})
        gp.update_node = AsyncMock(side_effect=ConnectionError("graph down"))
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)
        timeline, token = indexing_timing.begin_record("r1")
        try:
            with pytest.raises(ConnectionError):
                await _collect_events(handler, EventTypes.NEW_RECORD.value,
                                      {"recordId": "r1", "mimeType": "application/x-unknown-type", "extension": "xyz"})
            assert "outcome" not in timeline.facts and "reason" not in timeline.facts
        finally:
            indexing_timing.end_record(timeline, token, outcome="failed")

    @pytest.mark.asyncio
    async def test_a_file_too_large_to_read_is_noted_as_too_large(self) -> None:
        from app.config import file_types

        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_document = AsyncMock(return_value={"_key": "r1", "virtualRecordId": "vr1",
                                                  "indexingStatus": ProgressStatus.NOT_STARTED.value, "mimeType": "text/plain"})
        gp.update_node = AsyncMock(return_value=True)
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)
        refused = file_types.GateDecision(supported=False, judged_extension="log", file_type=None, refusal="too_large",
                                          limited_as="log")
        with patch.object(file_types, "gate_decision", return_value=refused):
            _events, noted = await _collect_noted(
                handler, EventTypes.NEW_RECORD.value, {"recordId": "r1", "mimeType": "text/plain", "extension": "log"},
            )
        assert (noted["outcome"], noted["reason"], noted["extension"]) == ("skipped", "too_large", "log")

    @pytest.mark.asyncio
    async def test_supported_mime_type_passes_check(self):
        """A supported mime type should not trigger the unsupported path."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "application/pdf",
        }
        gp.get_document = AsyncMock(return_value=record)
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        ep = handler.event_processor
        ep.on_event = MagicMock(return_value=_async_gen_events([
            {"event": "parsing_complete", "data": {"record_id": "r1"}},
        ]))

        payload = {
            "recordId": "r1",
            "orgId": "org-1",
            "mimeType": "application/pdf",
            "extension": "pdf",
            "signedUrl": "https://example.com/file.pdf",
        }

        with patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock) as mock_dl:
            mock_dl.return_value = b"content"
            events = await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        # Should have gotten to the processor, not the unsupported path
        assert len(events) == 1
        assert events[0].event == "parsing_complete"

    @pytest.mark.asyncio
    async def test_supported_extension_with_unknown_mime(self):
        """A supported extension should pass even if mime type is unknown."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "unknown",
        }
        gp.get_document = AsyncMock(return_value=record)
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        ep = handler.event_processor
        ep.on_event = MagicMock(return_value=_async_gen_events([
            {"event": "parsing_complete", "data": {"record_id": "r1"}},
        ]))

        payload = {
            "recordId": "r1",
            "orgId": "org-1",
            "mimeType": "unknown",
            "extension": "pdf",
            "signedUrl": "https://example.com/file.pdf",
        }

        with patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock) as mock_dl:
            mock_dl.return_value = b"content"
            events = await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        assert len(events) >= 1

    @pytest.mark.asyncio
    async def test_epub_mime_and_extension_pass_check(self):
        """application/epub+zip + .epub should not trigger the unsupported path."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "application/epub+zip",
        }
        gp.get_document = AsyncMock(return_value=record)
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        ep = handler.event_processor
        ep.on_event = MagicMock(return_value=_async_gen_events([
            {"event": "parsing_complete", "data": {"record_id": "r1"}},
        ]))

        payload = {
            "recordId": "r1",
            "orgId": "org-1",
            "mimeType": "application/epub+zip",
            "extension": "epub",
            "signedUrl": "https://example.com/book.epub",
        }

        with patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock) as mock_dl:
            mock_dl.return_value = b"content"
            events = await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        assert len(events) == 1
        assert events[0].event == "parsing_complete"

    @pytest.mark.asyncio
    async def test_json_mime_and_extension_pass_check(self):
        """application/json + .json should not trigger the unsupported path."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "application/json",
        }
        gp.get_document = AsyncMock(return_value=record)
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        ep = handler.event_processor
        ep.on_event = MagicMock(return_value=_async_gen_events([
            {"event": "parsing_complete", "data": {"record_id": "r1"}},
        ]))

        payload = {
            "recordId": "r1",
            "orgId": "org-1",
            "mimeType": "application/json",
            "extension": "json",
            "signedUrl": "https://example.com/file.json",
        }

        with patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock) as mock_dl:
            mock_dl.return_value = b"content"
            events = await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        assert len(events) == 1
        assert events[0].event == "parsing_complete"

    @pytest.mark.asyncio
    async def test_yaml_extension_passes_check(self):
        """.yaml/.yml extensions should not trigger the unsupported path."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "application/yaml",
        }
        gp.get_document = AsyncMock(return_value=record)
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        ep = handler.event_processor
        ep.on_event = MagicMock(return_value=_async_gen_events([
            {"event": "parsing_complete", "data": {"record_id": "r1"}},
        ]))

        payload = {
            "recordId": "r1",
            "orgId": "org-1",
            "mimeType": "application/yaml",
            "extension": "yaml",
            "signedUrl": "https://example.com/file.yaml",
        }

        with patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock) as mock_dl:
            mock_dl.return_value = b"content"
            events = await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        assert len(events) == 1
        assert events[0].event == "parsing_complete"

    @pytest.mark.asyncio
    async def test_node_x_yaml_mime_passes_check(self):
        """Node's storage layer emits "application/x-yaml" (not MimeTypes.YAML's
        "application/yaml") for .yaml/.yml uploads — both must be accepted."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "application/x-yaml",
        }
        gp.get_document = AsyncMock(side_effect=[record, record])
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        ep = handler.event_processor
        ep.on_event = MagicMock(return_value=_async_gen_events([
            {"event": "parsing_complete", "data": {"record_id": "r1"}},
        ]))

        payload = {
            "recordId": "r1",
            "orgId": "org-1",
            "mimeType": "application/x-yaml",
            "extension": "yml",
            "signedUrl": "https://example.com/file.yml",
        }

        with patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock) as mock_dl:
            mock_dl.return_value = b"content"
            events = await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        assert len(events) == 1
        assert events[0].event == "parsing_complete"


# ===================================================================
# Mime type and extension fallback logic
# ===================================================================

class TestMimeAndExtensionFallback:
    """Tests for mime type and extension derivation logic."""

    @pytest.mark.asyncio
    async def test_unknown_mime_falls_back_to_record_mime(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "application/pdf",
        }
        gp.get_document = AsyncMock(side_effect=[record, record])
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        ep = handler.event_processor
        ep.on_event = MagicMock(return_value=_async_gen_events([
            {"event": "parsing_complete", "data": {"record_id": "r1"}},
        ]))

        payload = {
            "recordId": "r1",
            "orgId": "org-1",
            "mimeType": "unknown",
            "extension": "unknown",
            "signedUrl": "https://example.com/file.pdf",
        }

        with patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock) as mock_dl:
            mock_dl.return_value = b"content"
            events = await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        # Should have derived extension from record's mime type and passed
        assert len(events) >= 1

    @pytest.mark.asyncio
    async def test_extension_derived_from_record_name(self):
        """When extension is unknown, and mime is not gmail, use recordName to derive extension."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "application/x-some-unknown",
        }
        gp.get_document = AsyncMock(side_effect=[record, record])
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        ep = handler.event_processor
        ep.on_event = MagicMock(return_value=_async_gen_events([
            {"event": "parsing_complete", "data": {"record_id": "r1"}},
        ]))

        payload = {
            "recordId": "r1",
            "orgId": "org-1",
            "mimeType": "application/x-some-unknown",
            "extension": "unknown",
            "recordName": "report.pdf",
            "signedUrl": "https://example.com/file.pdf",
        }

        with patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock) as mock_dl:
            mock_dl.return_value = b"content"
            events = await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        # Should have derived extension "pdf" from recordName and passed
        assert len(events) >= 1

    @pytest.mark.asyncio
    async def test_gmail_mime_type_does_not_derive_from_record_name(self):
        """When mime is text/gmail_content, recordName is NOT used for extension fallback."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "text/gmail_content",
        }
        gp.get_document = AsyncMock(side_effect=[record, record])
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        ep = handler.event_processor
        ep.on_event = MagicMock(return_value=_async_gen_events([
            {"event": "parsing_complete", "data": {"record_id": "r1"}},
        ]))

        payload = {
            "recordId": "r1",
            "orgId": "org-1",
            "mimeType": "text/gmail_content",
            "extension": "unknown",
            "recordName": "email.xyz",
            "signedUrl": "https://example.com/email",
        }

        with patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock) as mock_dl:
            mock_dl.return_value = b"content"
            events = await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        # Gmail is a supported mime type, should pass through
        assert len(events) >= 1

    @pytest.mark.asyncio
    async def test_virtual_record_id_falls_back_to_record(self):
        """When virtualRecordId is not in payload, use from database record."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr-from-db",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "application/pdf",
        }
        gp.get_document = AsyncMock(side_effect=[record, record])
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        ep = handler.event_processor
        ep.on_event = MagicMock(return_value=_async_gen_events([
            {"event": "parsing_complete", "data": {"record_id": "r1"}},
        ]))

        payload = {
            "recordId": "r1",
            "orgId": "org-1",
            "mimeType": "application/pdf",
            "extension": "pdf",
            "signedUrl": "https://example.com/file.pdf",
            # No virtualRecordId in payload
        }

        with patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock) as mock_dl:
            mock_dl.return_value = b"content"
            await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        # Should have used virtualRecordId from DB record
        # Verified by the fact that no error occurred


# ===================================================================
# Signed URL download path
# ===================================================================

class TestSignedUrlPath:
    """Tests for signed URL download path."""

    @pytest.mark.asyncio
    async def test_signed_url_success(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "application/pdf",
        }
        gp.get_document = AsyncMock(side_effect=[record, record])
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        ep = handler.event_processor
        ep.on_event = MagicMock(return_value=_async_gen_events([
            {"event": "parsing_complete", "data": {"record_id": "r1"}},
            {"event": "indexing_complete", "data": {"record_id": "r1"}},
        ]))

        payload = {
            "recordId": "r1",
            "virtualRecordId": "vr1",
            "orgId": "org-1",
            "mimeType": "application/pdf",
            "extension": "pdf",
            "signedUrl": "https://example.com/file.pdf",
        }

        with patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock) as mock_dl:
            mock_dl.return_value = b"file content"
            events = await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        assert len(events) == 2
        mock_dl.assert_awaited_once()
        # Verify event processor was called
        ep.on_event.assert_called_once()

    @pytest.mark.asyncio
    async def test_a_record_of_known_size_announces_its_download_before_it_starts(self) -> None:
        """The consumer reserves the record's memory on START_DOWNLOAD, so nothing
        may be downloaded until that event has been taken."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "application/pdf",
            "sizeInBytes": 300 * 1024 * 1024,
        }
        gp.get_document = AsyncMock(side_effect=[record, record])
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)
        handler.event_processor.on_event = MagicMock(return_value=_async_gen_events([
            {"event": "parsing_complete", "data": {"record_id": "r1"}},
            {"event": "indexing_complete", "data": {"record_id": "r1"}},
        ]))
        payload = {
            "recordId": "r1", "virtualRecordId": "vr1", "orgId": "org-1",
            "mimeType": "application/pdf", "extension": "pdf", "signedUrl": "https://example.com/file.pdf",
        }

        with patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock) as mock_dl:
            mock_dl.return_value = b"file content"
            events = handler.process_event(EventTypes.NEW_RECORD.value, payload)
            first = await events.__anext__()
            downloaded_before_it = mock_dl.await_count
            rest = [event async for event in events]

        assert first.event == IndexingEvent.START_DOWNLOAD
        assert first.data.size_bytes == 300 * 1024 * 1024
        assert downloaded_before_it == 0
        mock_dl.assert_awaited_once()
        assert len(rest) == 2

    @pytest.mark.asyncio
    async def test_processing_failure_does_not_retry_via_connector(self) -> None:
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.IN_PROGRESS.value,
            "mimeType": "application/pdf",
        }
        gp.get_document = AsyncMock(return_value=record)
        gp.update_node = AsyncMock(return_value=True)
        gp.write_attempt_start = attempt_start_via(gp)

        async def failing_processor() -> AsyncGenerator[None, None]:
            raise RuntimeError("parsing service unavailable")
            yield

        handler.event_processor.on_event = MagicMock(
            return_value=failing_processor()
        )
        payload = {
            "recordId": "r1",
            "virtualRecordId": "vr1",
            "orgId": "org-1",
            "mimeType": "application/pdf",
            "extension": "pdf",
            "signedUrl": "https://example.com/file.pdf",
            "is_final_failure": False,
        }

        with (
            patch.object(
                handler,
                "_download_from_signed_url",
                new=AsyncMock(return_value=b"file content"),
            ),
            patch(
                "app.services.messaging.kafka.handlers.record.generate_jwt",
                new_callable=AsyncMock,
            ) as mock_jwt,
        ):
            with pytest.raises(RuntimeError, match="parsing service unavailable"):
                await _collect_events(
                    handler,
                    EventTypes.NEW_RECORD.value,
                    payload,
                )

        mock_jwt.assert_not_awaited()
        assert "buffer" not in payload

    @pytest.mark.asyncio
    async def test_signed_url_download_failure_falls_back_to_connector(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "application/pdf",
        }
        gp.get_document = AsyncMock(side_effect=[record, record])
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        ep = handler.event_processor
        ep.on_event = MagicMock(return_value=_async_gen_events([
            {"event": "parsing_complete", "data": {"record_id": "r1"}},
            {"event": "indexing_complete", "data": {"record_id": "r1"}},
        ]))

        payload = {
            "recordId": "r1",
            "virtualRecordId": "vr1",
            "orgId": "org-1",
            "mimeType": "application/pdf",
            "extension": "pdf",
            "signedUrl": "https://example.com/file.pdf",
        }

        with patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock) as mock_dl:
            mock_dl.return_value = None  # returns None -> triggers failure
            with patch("app.services.messaging.kafka.handlers.record.generate_jwt", new_callable=AsyncMock) as mock_jwt:
                mock_jwt.return_value = "fake-token"
                with patch("app.services.messaging.kafka.handlers.record.make_api_call", new_callable=AsyncMock) as mock_api:
                    mock_api.return_value = {"data": b"file bytes"}
                    handler.config_service.get_config = AsyncMock(
                        return_value={"connectors": {"endpoint": "http://localhost:8088"}}
                    )
                    events = await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        assert len(events) == 2

    @pytest.mark.asyncio
    async def test_signed_url_download_returns_none_fallback_path(self):
        """When _download_from_signed_url returns None, it should fall through to connector streaming."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "application/pdf",
        }
        gp.get_document = AsyncMock(side_effect=[record, record])
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        ep = handler.event_processor
        # Return different generators for signed_url path and connector path
        ep.on_event = MagicMock(return_value=_async_gen_events([
            {"event": "parsing_complete", "data": {"record_id": "r1"}},
        ]))

        payload = {
            "recordId": "r1",
            "virtualRecordId": "vr1",
            "orgId": "org-1",
            "mimeType": "application/pdf",
            "extension": "pdf",
            "signedUrl": "https://example.com/file.pdf",
        }

        with patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock) as mock_dl:
            mock_dl.return_value = None
            with patch("app.services.messaging.kafka.handlers.record.generate_jwt", new_callable=AsyncMock) as mock_jwt:
                mock_jwt.return_value = "tok"
                with patch("app.services.messaging.kafka.handlers.record.make_api_call", new_callable=AsyncMock) as mock_api:
                    mock_api.return_value = {"data": b"bytes"}
                    handler.config_service.get_config = AsyncMock(
                        return_value={"connectors": {"endpoint": "http://localhost:8088"}}
                    )
                    events = await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        # The connector fallback should have been used
        assert len(events) >= 1


# ===================================================================
# Connector streaming path (no signed URL)
# ===================================================================

class TestConnectorStreamingPath:
    """Tests for connector streaming fallback path."""

    @pytest.mark.asyncio
    async def test_no_signed_url_uses_connector(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "application/pdf",
        }
        gp.get_document = AsyncMock(side_effect=[record, record])
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        ep = handler.event_processor
        ep.on_event = MagicMock(return_value=_async_gen_events([
            {"event": "parsing_complete", "data": {"record_id": "r1"}},
            {"event": "indexing_complete", "data": {"record_id": "r1"}},
        ]))

        payload = {
            "recordId": "r1",
            "virtualRecordId": "vr1",
            "orgId": "org-1",
            "mimeType": "application/pdf",
            "extension": "pdf",
            # No signedUrl
        }

        with patch("app.services.messaging.kafka.handlers.record.generate_jwt", new_callable=AsyncMock) as mock_jwt:
            mock_jwt.return_value = "fake-token"
            with patch("app.services.messaging.kafka.handlers.record.make_api_call", new_callable=AsyncMock) as mock_api:
                mock_api.return_value = {"data": b"file bytes"}
                handler.config_service.get_config = AsyncMock(
                    return_value={"connectors": {"endpoint": "http://localhost:8088"}}
                )
                events = await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        assert len(events) == 2
        mock_jwt.assert_awaited_once()
        mock_api.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_connector_streaming_error_raises_exception(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "application/pdf",
        }
        gp.get_document = AsyncMock(side_effect=[record, record])
        gp.update_node = AsyncMock(return_value=True)
        gp.write_attempt_start = attempt_start_via(gp)

        handler._trigger_next_queued_duplicate = AsyncMock()

        payload = {
            "recordId": "r1",
            "virtualRecordId": "vr1",
            "orgId": "org-1",
            "mimeType": "application/pdf",
            "extension": "pdf",
        }

        with patch("app.services.messaging.kafka.handlers.record.generate_jwt", new_callable=AsyncMock) as mock_jwt:
            mock_jwt.return_value = "token"
            with patch("app.services.messaging.kafka.handlers.record.make_api_call", new_callable=AsyncMock) as mock_api:
                mock_api.side_effect = Exception("connection refused")
                handler.config_service.get_config = AsyncMock(
                    return_value={"connectors": {"endpoint": "http://localhost:8088"}}
                )
                with pytest.raises(Exception, match="connection refused"):
                    await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)


# ===================================================================
# Error handling in process_event
# ===================================================================

class TestProcessEventErrors:
    """Tests for error handling and the finally block."""

    @pytest.mark.asyncio
    async def test_terminal_error_sets_failed_even_when_is_final_failure_false(self):
        """Terminal errors must set FAILED on first attempt (is_final_failure=False)."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "image/svg+xml",
        }
        # The record read for processing, the final failure's check whether
        # this attempt indexed it, then __update_document_status.
        gp.get_document = AsyncMock(side_effect=[record, record, record])
        gp.update_node = AsyncMock(return_value=True)
        gp.write_attempt_start = attempt_start_via(gp)
        handler._trigger_next_queued_duplicate = AsyncMock()

        # Mock bulk_delete_embeddings for REINDEX_RECORD path
        pipeline = handler.event_processor.processor.indexing_pipeline
        pipeline.bulk_delete_embeddings = AsyncMock()
        pipeline.delete_points_for_virtual_record = AsyncMock()

        ep = handler.event_processor

        def _on_event_returns_failing_gen(event_data):
            return _failing_async_gen(
                DocumentProcessingError(
                    "SVG conversion dependency missing: cairosvg is not installed",
                    details={"dependency": "cairosvg"},
                )
            )

        ep.on_event = _on_event_returns_failing_gen

        payload = {
            "recordId": "r1",
            "virtualRecordId": "vr1",
            "orgId": "org-1",
            "mimeType": "image/svg+xml",
            "extension": "svg",
            # No signedUrl - go straight to connector streaming path
            "is_final_failure": False,
        }

        with patch("app.services.messaging.kafka.handlers.record.generate_jwt", new_callable=AsyncMock) as mock_jwt:
            mock_jwt.return_value = "token"
            with patch("app.services.messaging.kafka.handlers.record.make_api_call", new_callable=AsyncMock) as mock_api:
                mock_api.return_value = {"data": b"<svg></svg>"}
                handler.config_service.get_config = AsyncMock(
                    return_value={"connectors": {"endpoint": "http://localhost:8088"}}
                )
                with patch(
                    "app.services.messaging.kafka.handlers.record.MessageErrorClassifier.classify_by_exception",
                    return_value=MessageErrorType.TERMINAL,
                ):
                    with pytest.raises(DocumentProcessingError):
                        await _collect_events(handler, EventTypes.REINDEX_RECORD.value, payload)

        gp.update_node.assert_awaited()
        updates = gp.update_node.call_args.args[2]
        assert updates["indexingStatus"] == ProgressStatus.FAILED.value
        # The dependency detail stays in the logs; the person sees what to do.
        assert updates["reason"] == user_errors.UNREADABLE_FILE

    @pytest.mark.asyncio
    async def test_a_synced_item_that_fails_is_not_told_to_upload_again(self) -> None:
        """A connector's pull request fails with the reason for a synced item, naming its source."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "connectorId": "conn-1",
            "origin": OriginTypes.CONNECTOR.value,
            "recordType": RecordTypes.PULL_REQUEST.value,
            "connectorName": Connectors.GITHUB_TEAMS.value,
            "mimeType": "text/markdown",
        }
        connector_instance = {"_key": "conn-1", "isActive": True, "name": "GitHub Apache"}
        # The record read for processing, its connector for the delete hold and again for the
        # connector check, the final failure's check whether this attempt indexed it, then
        # __update_document_status.
        gp.get_document = AsyncMock(side_effect=[record, connector_instance, connector_instance, record, record])
        gp.update_node = AsyncMock(return_value=True)
        gp.write_attempt_start = attempt_start_via(gp)
        handler._propagate_primary_failure_to_queued_duplicates = AsyncMock()

        handler.event_processor.on_event = lambda event_data: _failing_async_gen(
            BlockContainerValidationError([], record_id="r1")
        )
        payload = {"recordId": "r1", "virtualRecordId": "vr1", "orgId": "org-1", "is_final_failure": True}

        with patch("app.services.messaging.kafka.handlers.record.generate_jwt", new_callable=AsyncMock) as mock_jwt:
            mock_jwt.return_value = "token"
            with patch("app.services.messaging.kafka.handlers.record.make_api_call", new_callable=AsyncMock) as mock_api:
                mock_api.return_value = {"data": b"# A pull request"}
                handler.config_service.get_config = AsyncMock(
                    return_value={"connectors": {"endpoint": "http://localhost:8088"}}
                )
                with patch(
                    "app.services.messaging.kafka.handlers.record.MessageErrorClassifier.classify_by_exception",
                    return_value=MessageErrorType.TERMINAL,
                ):
                    with pytest.raises(BlockContainerValidationError):
                        await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        updates = gp.update_node.call_args.args[2]
        assert updates["indexingStatus"] == ProgressStatus.FAILED.value
        assert updates["reason"] == user_errors.for_synced_item(
            user_errors.UNREADABLE_FILE, RecordTypes.PULL_REQUEST.value, "GitHub Apache",
            Connectors.GITHUB_TEAMS.value,
        )
        assert "upload" not in updates["reason"]
        # The app refuses Reindex on one GitHub record, so it isn't suggested.
        assert "Reindex" not in updates["reason"]
        # Queued copies are told the same.
        handler._propagate_primary_failure_to_queued_duplicates.assert_awaited_once_with(
            "r1", "vr1", updates["reason"], run_md5=None, status=ProgressStatus.FAILED
        )

    @pytest.mark.asyncio
    async def test_terminal_error_record_not_found_skips_trigger_duplicate(self):
        """When __update_document_status returns None, _trigger_next_queued_duplicate should not be called."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "image/svg+xml",
        }

        # First call: get record for processing (returns record)
        # Second call: __update_document_status tries to get record (returns None - record was deleted)
        gp.get_document = AsyncMock(side_effect=[record, None])
        gp.batch_update_nodes = AsyncMock(return_value=False)
        handler._trigger_next_queued_duplicate = AsyncMock()

        # Mock bulk_delete_embeddings for REINDEX_RECORD path
        pipeline = handler.event_processor.processor.indexing_pipeline
        pipeline.bulk_delete_embeddings = AsyncMock()
        pipeline.delete_points_for_virtual_record = AsyncMock()

        ep = handler.event_processor

        def _on_event_returns_failing_gen(event_data):
            return _failing_async_gen(
                DocumentProcessingError(
                    "SVG conversion dependency missing: cairosvg is not installed",
                    details={"dependency": "cairosvg"},
                )
            )

        ep.on_event = _on_event_returns_failing_gen

        payload = {
            "recordId": "r1",
            "virtualRecordId": "vr1",
            "orgId": "org-1",
            "mimeType": "image/svg+xml",
            "extension": "svg",
            # No signedUrl - go straight to connector streaming path
            "is_final_failure": True,
        }

        with patch("app.services.messaging.kafka.handlers.record.generate_jwt", new_callable=AsyncMock) as mock_jwt:
            mock_jwt.return_value = "token"
            with patch("app.services.messaging.kafka.handlers.record.make_api_call", new_callable=AsyncMock) as mock_api:
                mock_api.return_value = {"data": b"<svg></svg>"}
                handler.config_service.get_config = AsyncMock(
                    return_value={"connectors": {"endpoint": "http://localhost:8088"}}
                )
                with patch(
                    "app.services.messaging.kafka.handlers.record.MessageErrorClassifier.classify_by_exception",
                    return_value=MessageErrorType.TERMINAL,
                ):
                    with pytest.raises(DocumentProcessingError):
                        await _collect_events(handler, EventTypes.REINDEX_RECORD.value, payload)

        # __update_document_status should have been called but returned None
        # So _trigger_next_queued_duplicate should NOT have been called
        handler._trigger_next_queued_duplicate.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_transient_error_skips_failed_when_is_final_failure_false(self):
        """Transient errors on first attempt should not set FAILED."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "application/pdf",
        }
        gp.get_document = AsyncMock(side_effect=[record, record])
        gp.update_node = AsyncMock(return_value=True)
        gp.write_attempt_start = attempt_start_via(gp)

        handler._trigger_next_queued_duplicate = AsyncMock()

        payload = {
            "recordId": "r1",
            "virtualRecordId": "vr1",
            "orgId": "org-1",
            "mimeType": "application/pdf",
            "extension": "pdf",
            "is_final_failure": False,
        }

        with patch("app.services.messaging.kafka.handlers.record.generate_jwt", new_callable=AsyncMock) as mock_jwt:
            mock_jwt.return_value = "token"
            with patch("app.services.messaging.kafka.handlers.record.make_api_call", new_callable=AsyncMock) as mock_api:
                mock_api.side_effect = ConnectionError("connection refused")
                handler.config_service.get_config = AsyncMock(
                    return_value={"connectors": {"endpoint": "http://localhost:8088"}}
                )
                with pytest.raises(Exception, match="connection refused"):
                    await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        for call in gp.batch_update_nodes.call_args_list:
            doc = call[0][0][0]
            assert doc.get("indexingStatus") != ProgressStatus.FAILED.value

    @pytest.mark.asyncio
    async def test_transient_failure_reverts_in_progress_to_queued(self):
        """Transient failure while the record is still IN_PROGRESS reverts it to
        QUEUED so it stops counting against concurrency limits while it waits
        in the Kafka re-queue."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record_in_progress = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.IN_PROGRESS.value,
            "extractionStatus": ProgressStatus.IN_PROGRESS.value,
            "mimeType": "application/pdf",
        }
        # 1st call: initial fetch in process_event; 2nd: revert guard check;
        # 3rd: inside __update_document_status's own fetch.
        gp.get_document = AsyncMock(
            side_effect=[record_in_progress, record_in_progress, record_in_progress]
        )
        gp.batch_update_nodes = AsyncMock(return_value=True)

        payload = {
            "recordId": "r1",
            "virtualRecordId": "vr1",
            "orgId": "org-1",
            "mimeType": "application/pdf",
            "extension": "pdf",
            "is_final_failure": False,
        }

        with patch("app.services.messaging.kafka.handlers.record.generate_jwt", new_callable=AsyncMock) as mock_jwt:
            mock_jwt.return_value = "token"
            with patch("app.services.messaging.kafka.handlers.record.make_api_call", new_callable=AsyncMock) as mock_api:
                mock_api.side_effect = ConnectionError("connection refused")
                handler.config_service.get_config = AsyncMock(
                    return_value={"connectors": {"endpoint": "http://localhost:8088"}}
                )
                with pytest.raises(Exception, match="connection refused"):
                    await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        gp.update_node.assert_awaited_once()
        updates = gp.update_node.await_args[0][2]
        assert updates.get("indexingStatus") == ProgressStatus.QUEUED.value
        assert updates.get("extractionStatus") == ProgressStatus.NOT_STARTED.value
        # Back in line for its retry: restart the clock the stranded sweep ages on.
        assert isinstance(updates.get("queuedAtTimestamp"), int)

    @pytest.mark.asyncio
    async def test_a_records_schema_refusal_inside_a_transaction_is_retried_not_failed(self) -> None:
        """The real handler, first delivery: the indexing write is refused by a narrow records schema (the transaction was
        aborted). The record goes back in line for the redelivery and is not marked FAILED."""
        from app.exceptions.graph_db_exceptions import RecordSchemaNarrowError
        from app.services.graph_db.arango.arango_http_client import ArangoQueryError

        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record_in_progress = {
            "_key": "r1", "virtualRecordId": "vr1", "indexingStatus": ProgressStatus.IN_PROGRESS.value,
            "extractionStatus": ProgressStatus.IN_PROGRESS.value, "mimeType": "application/pdf",
        }
        gp.get_document = AsyncMock(return_value=record_in_progress)
        gp.batch_update_nodes = AsyncMock(return_value=True)
        refusal = ArangoQueryError("Query failed", 400, '{"errorNum":1620}')
        narrow = RecordSchemaNarrowError("the records schema refused a write in transaction 1; it was aborted")
        narrow.__cause__ = refusal
        payload = {"recordId": "r1", "virtualRecordId": "vr1", "orgId": "org-1", "mimeType": "application/pdf",
                   "extension": "pdf", "is_final_failure": False}

        with patch("app.services.messaging.kafka.handlers.record.generate_jwt", new_callable=AsyncMock) as mock_jwt:
            mock_jwt.return_value = "token"
            with patch("app.services.messaging.kafka.handlers.record.make_api_call", new_callable=AsyncMock) as mock_api:
                mock_api.side_effect = narrow
                handler.config_service.get_config = AsyncMock(return_value={"connectors": {"endpoint": "http://localhost:8088"}})
                with pytest.raises(Exception) as caught:  # raised to the consumer, which redelivers
                    await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)
        assert isinstance(caught.value.__cause__, RecordSchemaNarrowError), "the consumer classifies the chain"

        written = [call.args[2] for call in gp.update_node.await_args_list]
        assert all(w.get("indexingStatus") != ProgressStatus.FAILED.value for w in written)
        assert written and written[-1].get("indexingStatus") == ProgressStatus.QUEUED.value

    @pytest.mark.asyncio
    async def test_the_same_refusal_without_the_exception_type_is_marked_failed(self) -> None:
        """The control: the store's bare 400 is a terminal error, and the first delivery marks the record FAILED."""
        from app.services.graph_db.arango.arango_http_client import ArangoQueryError

        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record_in_progress = {
            "_key": "r1", "virtualRecordId": "vr1", "indexingStatus": ProgressStatus.IN_PROGRESS.value,
            "extractionStatus": ProgressStatus.IN_PROGRESS.value, "mimeType": "application/pdf",
        }
        gp.get_document = AsyncMock(return_value=record_in_progress)
        gp.batch_update_nodes = AsyncMock(return_value=True)
        payload = {"recordId": "r1", "virtualRecordId": "vr1", "orgId": "org-1", "mimeType": "application/pdf",
                   "extension": "pdf", "is_final_failure": False}

        with patch("app.services.messaging.kafka.handlers.record.generate_jwt", new_callable=AsyncMock) as mock_jwt:
            mock_jwt.return_value = "token"
            with patch("app.services.messaging.kafka.handlers.record.make_api_call", new_callable=AsyncMock) as mock_api:
                mock_api.side_effect = ArangoQueryError("Query failed", 400, '{"errorNum":1620}')
                handler.config_service.get_config = AsyncMock(return_value={"connectors": {"endpoint": "http://localhost:8088"}})
                with pytest.raises(Exception, match="1620"):
                    await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        written = [call.args[2] for call in gp.update_node.await_args_list]
        assert any(w.get("indexingStatus") == ProgressStatus.FAILED.value for w in written)

    @pytest.mark.asyncio
    async def test_transient_parse_failure_reverts_all_in_progress_statuses(self):
        """A transient failure during the parsing phase resets parsingStatus
        to NOT_STARTED and indexingStatus to QUEUED for the broker retry."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record_parsing = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "parsingStatus": ProgressStatus.IN_PROGRESS.value,
            "indexingStatus": ProgressStatus.IN_PROGRESS.value,
            "extractionStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "application/pdf",
        }
        gp.get_document = AsyncMock(side_effect=[record_parsing, record_parsing])
        gp.batch_update_nodes = AsyncMock(return_value=True)

        payload = {
            "recordId": "r1",
            "virtualRecordId": "vr1",
            "orgId": "org-1",
            "mimeType": "application/pdf",
            "extension": "pdf",
            "is_final_failure": False,
        }

        with patch("app.services.messaging.kafka.handlers.record.generate_jwt", new_callable=AsyncMock) as mock_jwt:
            mock_jwt.return_value = "token"
            with patch("app.services.messaging.kafka.handlers.record.make_api_call", new_callable=AsyncMock) as mock_api:
                mock_api.side_effect = ConnectionError("connection refused")
                handler.config_service.get_config = AsyncMock(
                    return_value={"connectors": {"endpoint": "http://localhost:8088"}}
                )
                with pytest.raises(Exception, match="connection refused"):
                    await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        gp.update_node.assert_awaited_once()
        updates = gp.update_node.await_args[0][2]
        assert updates.get("parsingStatus") == ProgressStatus.NOT_STARTED.value
        assert updates.get("indexingStatus") == ProgressStatus.QUEUED.value

    @pytest.mark.asyncio
    async def test_cancellation_on_the_final_attempt_still_writes_nothing(self):
        """Cancellation is checked before is_final, and this is why.

        is_final_failure is set from the retry count before the handler runs,
        so a record on its last attempt that is then cancelled by a shutdown
        used to take the FAILED branch -- misreporting a record the broker is
        about to redeliver, and clearing the processingStartedAt the stale scan
        needs to recover it.
        """
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_document = AsyncMock(
            return_value={
                "_key": "r1",
                "virtualRecordId": "vr1",
                "parsingStatus": ProgressStatus.IN_PROGRESS.value,
                "indexingStatus": ProgressStatus.IN_PROGRESS.value,
                "mimeType": "application/pdf",
            }
        )
        gp.update_node = AsyncMock(return_value=True)
        gp.write_attempt_start = attempt_start_via(gp)
        gp.batch_update_nodes = AsyncMock(return_value=True)

        entered_processor = asyncio.Event()
        never_complete = asyncio.Event()

        async def blocked_events(_event_data):
            entered_processor.set()
            await never_complete.wait()
            if False:
                yield None

        handler.event_processor.on_event = blocked_events
        payload = {
            "recordId": "r1",
            "virtualRecordId": "vr1",
            "orgId": "org-1",
            "mimeType": "application/pdf",
            "extension": "pdf",
            "signedUrl": "https://example.com/file.pdf",
            # the difference from the test below
            "is_final_failure": True,
        }

        with patch.object(
            handler,
            "_download_from_signed_url",
            new=AsyncMock(return_value=b"pdf"),
        ):
            event_generator = handler.process_event(
                EventTypes.NEW_RECORD.value,
                payload,
            )
            assert (await anext(event_generator)).event == IndexingEvent.START_DOWNLOAD
            processing = asyncio.create_task(anext(event_generator))
            await settle(entered_processor.wait())
            processing.cancel()
            with pytest.raises(asyncio.CancelledError):
                await processing
            await event_generator.aclose()

        gp.update_node.assert_not_awaited()
        gp.batch_update_nodes.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_cancellation_leaves_the_record_in_progress(self):
        """A cancelled record must stay IN_PROGRESS, not fall back to QUEUED.

        The revert-to-QUEUED path exists because the consumer re-queues the
        message; a cancellation schedules no such retry — the broker entry is
        simply left unacknowledged and redelivered. Writing QUEUED here put the
        record in the one state no sweep reconciles, so if the process never
        came back it was stranded for ever. IN_PROGRESS with its
        processingStartedAt intact is what the stale-record scan looks for.
        """
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "parsingStatus": ProgressStatus.IN_PROGRESS.value,
            "indexingStatus": ProgressStatus.IN_PROGRESS.value,
            "extractionStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "application/pdf",
        }
        gp.get_document = AsyncMock(return_value=record)
        gp.update_node = AsyncMock(return_value=True)
        gp.write_attempt_start = attempt_start_via(gp)

        entered_processor = asyncio.Event()
        never_complete = asyncio.Event()

        async def blocked_events(_event_data):
            entered_processor.set()
            await never_complete.wait()
            if False:
                yield None

        handler.event_processor.on_event = blocked_events
        payload = {
            "recordId": "r1",
            "virtualRecordId": "vr1",
            "orgId": "org-1",
            "mimeType": "application/pdf",
            "extension": "pdf",
            "signedUrl": "https://example.com/file.pdf",
            "is_final_failure": False,
        }

        with patch.object(
            handler,
            "_download_from_signed_url",
            new=AsyncMock(return_value=b"pdf"),
        ):
            event_generator = handler.process_event(
                EventTypes.NEW_RECORD.value,
                payload,
            )
            assert (await anext(event_generator)).event == IndexingEvent.START_DOWNLOAD
            processing = asyncio.create_task(anext(event_generator))
            await settle(entered_processor.wait())
            processing.cancel()
            with pytest.raises(asyncio.CancelledError):
                await processing
            await event_generator.aclose()

        gp.update_node.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_transient_failure_after_completed_does_not_downgrade(self):
        """A transient failure in a later step must NOT clobber a status that
        already advanced past IN_PROGRESS (e.g. COMPLETED) back to QUEUED."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record_in_progress = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.IN_PROGRESS.value,
            "mimeType": "application/pdf",
        }
        record_completed = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.COMPLETED.value,
            "mimeType": "application/pdf",
        }
        # 1st call: initial fetch; 2nd: revert guard check sees COMPLETED already
        # written by a step that succeeded before this later failure — no 3rd
        # call, since the guard must skip __update_document_status entirely.
        gp.get_document = AsyncMock(side_effect=[record_in_progress, record_completed])
        gp.batch_update_nodes = AsyncMock(return_value=True)

        payload = {
            "recordId": "r1",
            "virtualRecordId": "vr1",
            "orgId": "org-1",
            "mimeType": "application/pdf",
            "extension": "pdf",
            "is_final_failure": False,
        }

        with patch("app.services.messaging.kafka.handlers.record.generate_jwt", new_callable=AsyncMock) as mock_jwt:
            mock_jwt.return_value = "token"
            with patch("app.services.messaging.kafka.handlers.record.make_api_call", new_callable=AsyncMock) as mock_api:
                mock_api.side_effect = ConnectionError("connection refused")
                handler.config_service.get_config = AsyncMock(
                    return_value={"connectors": {"endpoint": "http://localhost:8088"}}
                )
                with pytest.raises(Exception, match="connection refused"):
                    await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        gp.batch_update_nodes.assert_not_awaited()
        gp.update_node.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_error_updates_document_status_to_failed(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "application/pdf",
        }
        gp.get_document = AsyncMock(return_value=record)
        gp.batch_update_nodes = AsyncMock(return_value=True)
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        payload = {
            "recordId": "r1",
            "virtualRecordId": "vr1",
            "orgId": "org-1",
            "mimeType": "application/pdf",
            "extension": "pdf",
            "is_final_failure": True,
        }

        with patch("app.services.messaging.kafka.handlers.record.generate_jwt", new_callable=AsyncMock) as mock_jwt:
            mock_jwt.return_value = "token"
            with patch("app.services.messaging.kafka.handlers.record.make_api_call", new_callable=AsyncMock) as mock_api:
                # Use DocumentProcessingError which is classified as TERMINAL
                mock_api.side_effect = DocumentProcessingError("download failed")
                handler.config_service.get_config = AsyncMock(
                    return_value={"connectors": {"endpoint": "http://localhost:8088"}}
                )
                with pytest.raises(DocumentProcessingError, match="download failed"):
                    await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        # The finally block should have called __update_document_status
        # which calls get_document and batch_update_nodes
        assert gp.get_document.await_count >= 2
        assert gp.batch_update_nodes.awaited
        gp.update_queued_duplicates_status.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_finally_block_completed_status_updates_queued_duplicates(self):
        """When processing succeeds and status is COMPLETED, update queued duplicates."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record_initial = {
            "orgId": "org-1", "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "application/pdf",
        }
        record_final = {
            "orgId": "org-1", "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.COMPLETED.value,
            "mimeType": "application/pdf",
        }
        gp.get_document = AsyncMock(side_effect=[record_initial, record_final])
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        ep = handler.event_processor
        ep.on_event = MagicMock(return_value=_async_gen_events([
            {"event": "parsing_complete", "data": {"record_id": "r1"}},
            {"event": "indexing_complete", "data": {"record_id": "r1"}},
        ]))

        payload = {
            "recordId": "r1",
            "virtualRecordId": "vr1",
            "orgId": "org-1",
            "mimeType": "application/pdf",
            "extension": "pdf",
            "signedUrl": "https://example.com/file.pdf",
        }

        with patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock) as mock_dl:
            mock_dl.return_value = b"content"
            events = await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        gp.update_queued_duplicates_status.assert_awaited_once_with(
            "r1", ProgressStatus.COMPLETED.value, "vr1", entities_owed=False, promoted_ids=ANY, run_md5=None,
        )

    @pytest.mark.asyncio
    async def test_finally_block_empty_status_updates_queued_duplicates(self):
        """When processing succeeds and status is EMPTY, update queued duplicates."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record_initial = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "application/pdf",
        }
        record_final = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.EMPTY.value,
            "mimeType": "application/pdf",
        }
        gp.get_document = AsyncMock(side_effect=[record_initial, record_final])
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        ep = handler.event_processor
        ep.on_event = MagicMock(return_value=_async_gen_events([
            {"event": "parsing_complete", "data": {"record_id": "r1"}},
        ]))

        payload = {
            "recordId": "r1",
            "virtualRecordId": "vr1",
            "orgId": "org-1",
            "mimeType": "application/pdf",
            "extension": "pdf",
            "signedUrl": "https://example.com/file.pdf",
        }

        with patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock) as mock_dl:
            mock_dl.return_value = b"content"
            await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        gp.update_queued_duplicates_status.assert_awaited_once_with(
            "r1", ProgressStatus.EMPTY.value, "vr1", entities_owed=False, promoted_ids=ANY, run_md5=None
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [ProgressStatus.ENABLE_MULTIMODAL_MODELS, ProgressStatus.FAILED])
    async def test_finally_block_enable_multimodal_triggers_next_duplicate(self, status):
        """When the copy ended unindexed (multimodal needed, or a settled refusal), the next queued duplicate gets its own turn."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record_initial = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "application/pdf",
        }
        record_final = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": status.value,
            "mimeType": "application/pdf",
        }
        gp.get_document = AsyncMock(side_effect=[record_initial, record_final])
        gp.find_next_queued_duplicate = AsyncMock(return_value=None)
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        ep = handler.event_processor
        ep.on_event = MagicMock(return_value=_async_gen_events([
            {"event": "parsing_complete", "data": {"record_id": "r1"}},
        ]))

        payload = {
            "recordId": "r1",
            "virtualRecordId": "vr1",
            "orgId": "org-1",
            "mimeType": "application/pdf",
            "extension": "pdf",
            "signedUrl": "https://example.com/file.pdf",
        }

        with patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock) as mock_dl:
            mock_dl.return_value = b"content"
            await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        gp.find_next_queued_duplicate.assert_awaited_once_with("r1", raise_on_error=True)
        gp.update_queued_duplicates_status.assert_not_awaited()  # the copies are not failed with it

    @pytest.mark.asyncio
    @pytest.mark.parametrize("broken", ["find_next_queued_duplicate", "publish"])
    @pytest.mark.parametrize("sweep_after_s", [3600.0, 0.0])
    async def test_a_refused_primary_whose_handoff_fails_leaves_its_copies_queued(
        self, broken: str, sweep_after_s: float,
    ) -> None:
        """Behind a refused (FAILED) primary, a failed handoff fails no copy: they stay QUEUED for the stranded sweep.
        With the sweep off (0) nothing would send them, so they are failed, as for any other failed handoff."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_document = AsyncMock(return_value={
            "_key": "r1", "virtualRecordId": "vr1", "indexingStatus": ProgressStatus.FAILED.value,
            "recordType": "MAIL",
        })
        gp.find_next_queued_duplicate = AsyncMock(return_value={"_key": "r2", "recordType": "MAIL"})
        gp._create_reindex_event_payload = AsyncMock(return_value={"recordId": "r2"})
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)
        if broken == "find_next_queued_duplicate":
            gp.find_next_queued_duplicate.side_effect = RuntimeError("store down")
        with patch.object(handler, "_publish_reindex_event", new_callable=AsyncMock) as publish, \
             patch.object(type(record_module.messaging_env), "stranded_record_republish_after_seconds",
                          new_callable=PropertyMock, return_value=sweep_after_s):
            if broken == "publish":
                publish.side_effect = RuntimeError("broker down")
            await handler._release_queued_copies("r1")  # nothing to retry: the delivery is acked
        if sweep_after_s:
            gp.update_queued_duplicates_status.assert_not_awaited()
        else:
            gp.update_queued_duplicates_status.assert_awaited_once_with("r1", ProgressStatus.FAILED.value, "vr1", run_md5=None)

    @pytest.mark.asyncio
    async def test_finally_block_record_none_in_db_logs_warning(self):
        """When record is not found in DB during finally block."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record_initial = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "application/pdf",
        }
        # First get_document returns record, second (in finally) returns None
        gp.get_document = AsyncMock(side_effect=[record_initial, None])

        ep = handler.event_processor
        ep.on_event = MagicMock(return_value=_async_gen_events([
            {"event": "parsing_complete", "data": {"record_id": "r1"}},
        ]))

        payload = {
            "recordId": "r1",
            "virtualRecordId": "vr1",
            "orgId": "org-1",
            "mimeType": "application/pdf",
            "extension": "pdf",
            "signedUrl": "https://example.com/file.pdf",
        }

        with patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock) as mock_dl:
            mock_dl.return_value = b"content"
            await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        # Should log warning about record not found
        handler.logger.warning.assert_called()

    @pytest.mark.asyncio
    async def test_delete_event_skips_queued_duplicate_update_in_finally(self):
        """Delete events should not trigger queued duplicate update in finally."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_document = AsyncMock(return_value={"_key": "r1", "virtualRecordId": "vr1"})
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        pipeline = handler.event_processor.processor.indexing_pipeline
        pipeline.bulk_delete_embeddings = AsyncMock(
            return_value={"virtual_record_ids_processed": 1, "success": True}
        )

        payload = {"recordId": "r1", "virtualRecordId": "vr1"}
        events = await _collect_events(handler, EventTypes.DELETE_RECORD.value, payload)

        assert len(events) == 2
        gp.update_queued_duplicates_status.assert_not_awaited()


# ===================================================================
# _propagate_primary_failure_to_queued_duplicates
# ===================================================================

class TestPropagatePrimaryFailureToQueuedDuplicates:
    """Tests for _propagate_primary_failure_to_queued_duplicates."""

    @pytest.mark.asyncio
    async def test_propagates_failure_with_reason(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.update_queued_duplicates_status = AsyncMock(return_value=2)

        await handler._propagate_primary_failure_to_queued_duplicates(
            "r1", "vr1", user_errors.FILE_TOO_LARGE,
            run_md5="of-r1",
        )

        gp.update_queued_duplicates_status.assert_awaited_once_with(
            "r1",
            ProgressStatus.FAILED.value,
            "vr1",
            reason=user_errors.duplicate_failed(user_errors.FILE_TOO_LARGE),
            promoted_ids=[],
            run_md5="of-r1",
        )

    @pytest.mark.asyncio
    async def test_propagates_failure_without_reason(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.update_queued_duplicates_status = AsyncMock(return_value=1)

        await handler._propagate_primary_failure_to_queued_duplicates("r1", "vr1", None, run_md5="of-r1")

        gp.update_queued_duplicates_status.assert_awaited_once_with(
            "r1",
            ProgressStatus.FAILED.value,
            "vr1",
            reason=user_errors.duplicate_failed(None),
            promoted_ids=[],
            run_md5="of-r1",
        )

    @pytest.mark.asyncio
    async def test_the_failure_names_the_content_the_run_hashed(self) -> None:
        """The record may have been replaced meanwhile; copies that wait for the newer content are not failed."""
        from app.modules.indexing.connector_off_events import (
            begin_run_revision,
            failed_checksum,
            note_run_checksum,
        )

        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)
        begin_run_revision({"_key": "r1"})
        assert failed_checksum("r1", "as-read") == "as-read", "nothing hashed yet: what the record had when it was read"
        note_run_checksum("r1", "of-the-run")

        await handler._propagate_primary_failure_to_queued_duplicates("r1", "vr1", None, run_md5=failed_checksum("r1", "as-read"))

        assert gp.update_queued_duplicates_status.await_args.kwargs["run_md5"] == "of-the-run"
        note_run_checksum("r1", None)
        assert failed_checksum("r1", "as-read") is None, "bytes with nothing to compare: nobody waits for them"

    @pytest.mark.asyncio
    async def test_propagation_error_is_swallowed(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.update_queued_duplicates_status = AsyncMock(side_effect=Exception("DB error"))

        await handler._propagate_primary_failure_to_queued_duplicates("r1", "vr1", "oops", run_md5="of-r1")

        handler.logger.warning.assert_called()


    @pytest.mark.asyncio
    async def test_process_event_failure_calls_propagate_not_trigger(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "application/pdf",
        }
        gp.get_document = AsyncMock(return_value=record)
        gp.batch_update_nodes = AsyncMock(return_value=True)
        handler._propagate_primary_failure_to_queued_duplicates = AsyncMock()
        handler._trigger_next_queued_duplicate = AsyncMock()

        payload = {
            "recordId": "r1",
            "virtualRecordId": "vr1",
            "orgId": "org-1",
            "mimeType": "application/pdf",
            "extension": "pdf",
            "is_final_failure": True,
        }

        with patch("app.services.messaging.kafka.handlers.record.generate_jwt", new_callable=AsyncMock) as mock_jwt:
            mock_jwt.return_value = "token"
            with patch("app.services.messaging.kafka.handlers.record.make_api_call", new_callable=AsyncMock) as mock_api:
                # Use a terminal error type that will trigger propagate
                mock_api.side_effect = DocumentProcessingError("download failed")
                handler.config_service.get_config = AsyncMock(
                    return_value={"connectors": {"endpoint": "http://localhost:8088"}}
                )
                with pytest.raises(DocumentProcessingError, match="download failed"):
                    await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        handler._propagate_primary_failure_to_queued_duplicates.assert_awaited_once_with(
            "r1", "vr1", user_errors.UNREADABLE_FILE, run_md5=None, status=ProgressStatus.FAILED
        )
        handler._trigger_next_queued_duplicate.assert_not_awaited()


# ===================================================================
# _reconcile_promoted_duplicates
# ===================================================================

class TestReconcilePromotedDuplicates:
    """Tests for _reconcile_promoted_duplicates.

    Fills in the taxonomy-edge copy and entities-vector sync that a duplicate
    parked QUEUED (arrived while the primary was still in flight) never got —
    unlike a duplicate arriving after the primary already finished, which
    EventProcessor._check_duplicate_by_md5 reconciles inline.
    """

    @pytest.mark.asyncio
    async def test_no_virtual_record_id_is_noop(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_records_by_virtual_record_id = AsyncMock()

        await handler._reconcile_promoted_duplicates("r1", None)

        gp.get_records_by_virtual_record_id.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "promoted,expected_calls",
        # -1, the providers' query-failure return, fails the attempt instead:
        # see test_a_failed_promotion_fails_the_attempt_so_it_is_redelivered.
        [(0, 0), (2, 1)],
    )
    async def test_reconcile_runs_only_when_a_duplicate_was_promoted(
        self, promoted, expected_calls
    ):
        """Reconciliation walks every sibling of the vrid, so running it on
        each completion makes a widely-duplicated file cost O(siblings) every
        time — gate it on the promotion count."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record_initial = {
            "orgId": "org-1", "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "application/pdf",
        }
        record_final = {
            "orgId": "org-1", "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.COMPLETED.value,
            "mimeType": "application/pdf",
        }
        gp.get_document = AsyncMock(side_effect=[record_initial, record_final, record_final])
        gp.update_queued_duplicates_status = AsyncMock(return_value=promoted)
        handler._reconcile_promoted_duplicates = AsyncMock()

        ep = handler.event_processor
        ep.on_event = MagicMock(return_value=_async_gen_events([
            {"event": "parsing_complete", "data": {"record_id": "r1"}},
            {"event": "indexing_complete", "data": {"record_id": "r1"}},
        ]))

        payload = {
            "recordId": "r1",
            "virtualRecordId": "vr1",
            "orgId": "org-1",
            "mimeType": "application/pdf",
            "extension": "pdf",
            "signedUrl": "https://example.com/file.pdf",
        }

        with patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock) as mock_dl:
            mock_dl.return_value = b"content"
            await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        gp.update_queued_duplicates_status.assert_awaited_once()
        assert handler._reconcile_promoted_duplicates.await_count == expected_calls

    @pytest.mark.asyncio
    async def test_no_siblings_besides_self_is_noop(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_records_by_virtual_record_id = AsyncMock(return_value=["r1"])
        gp.copy_document_relationships = AsyncMock()
        handler.event_processor.sync_vector_membership = AsyncMock()

        await handler._reconcile_promoted_duplicates("r1", "vr1")

        gp.copy_document_relationships.assert_not_awaited()
        handler.event_processor.sync_vector_membership.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_copies_edges_and_syncs_entities_for_each_sibling(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_records_by_virtual_record_id = AsyncMock(
            return_value=["r1", "sib-1", "sib-2"]
        )
        gp.copy_document_relationships = AsyncMock(return_value=True)
        sib_docs = {
            "r1": {"_key": "r1", "orgId": "org-1"},
            "sib-1": {"_key": "sib-1", "orgId": "org-1"},
            "sib-2": {"_key": "sib-2", "orgId": "org-1"},
        }
        gp.get_document = AsyncMock(side_effect=lambda key, _coll, **_: sib_docs[key])
        handler.event_processor.sync_vector_membership = AsyncMock()
        sink = AsyncMock()
        handler.event_processor.sink_orchestrator = sink

        await handler._reconcile_promoted_duplicates("r1", "vr1")

        gp.get_records_by_virtual_record_id.assert_awaited_once_with("vr1", raise_on_error=True)
        assert [c.args for c in gp.copy_document_relationships.await_args_list] == [
            ("r1", "sib-1"),
            ("r1", "sib-2"),
        ]
        assert sink.sync_entities_for_duplicate.await_count == 2
        synced_docs = [
            call.args[0] for call in sink.sync_entities_for_duplicate.await_args_list
        ]
        assert synced_docs == [sib_docs["sib-1"], sib_docs["sib-2"]]
        handler.event_processor.sync_vector_membership.assert_awaited_once_with("vr1")

    @pytest.mark.asyncio
    async def test_no_sink_orchestrator_still_copies_edges(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_records_by_virtual_record_id = AsyncMock(return_value=["r1", "sib-1"])
        gp.copy_document_relationships = AsyncMock(return_value=True)
        gp.get_document = AsyncMock(side_effect=lambda key, _coll, **_: {"_key": key, "orgId": "org-1"})
        handler.event_processor.sync_vector_membership = AsyncMock()
        assert handler.event_processor.sink_orchestrator is None

        await handler._reconcile_promoted_duplicates("r1", "vr1")

        gp.copy_document_relationships.assert_awaited_once_with("r1", "sib-1")
        handler.event_processor.sync_vector_membership.assert_awaited_once_with("vr1")

    @pytest.mark.asyncio
    async def test_cross_org_sibling_is_skipped(self):
        """A vrid shared across orgs must not carry this org's taxonomy edges
        or entities onto another tenant's record."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_records_by_virtual_record_id = AsyncMock(
            return_value=["r1", "same-org", "other-org", "gone"]
        )
        gp.copy_document_relationships = AsyncMock(return_value=True)
        docs = {
            "r1": {"_key": "r1", "orgId": "org-1"},
            "same-org": {"_key": "same-org", "orgId": "org-1"},
            "other-org": {"_key": "other-org", "orgId": "org-2"},
            "gone": None,
        }
        gp.get_document = AsyncMock(side_effect=lambda key, _coll, **_: docs[key])
        handler.event_processor.sync_vector_membership = AsyncMock()
        sink = AsyncMock()
        handler.event_processor.sink_orchestrator = sink

        await handler._reconcile_promoted_duplicates("r1", "vr1")

        gp.copy_document_relationships.assert_awaited_once_with("r1", "same-org")
        sink.sync_entities_for_duplicate.assert_awaited_once_with(docs["same-org"])

    @pytest.mark.asyncio
    async def test_source_without_org_reconciles_nothing(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_records_by_virtual_record_id = AsyncMock(return_value=["r1", "sib-1"])
        gp.copy_document_relationships = AsyncMock()
        gp.get_document = AsyncMock(side_effect=lambda key, _coll, **_: {"_key": key})
        handler.event_processor.sync_vector_membership = AsyncMock()

        await handler._reconcile_promoted_duplicates("r1", "vr1")

        gp.copy_document_relationships.assert_not_awaited()
        handler.event_processor.sync_vector_membership.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_failure_is_non_fatal(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_records_by_virtual_record_id = AsyncMock(
            side_effect=RuntimeError("graph unavailable")
        )

        # Must not raise -- record completion must not fail on this.
        assert await handler._reconcile_promoted_duplicates("r1", "vr1") is False

        handler.logger.warning.assert_called()

    @pytest.mark.asyncio
    async def test_a_copy_reported_as_failed_is_a_failed_reconcile(self):
        """copy_document_relationships returns False instead of raising; a
        sibling left without taxonomy must not count as reconciled."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_records_by_virtual_record_id = AsyncMock(return_value=["r1", "sib-1", "sib-2"])
        gp.copy_document_relationships = AsyncMock(side_effect=[False, True])
        gp.get_document = AsyncMock(side_effect=lambda key, _coll, **_: {"_key": key, "orgId": "org-1"})
        handler.event_processor.sync_vector_membership = AsyncMock()
        sink = AsyncMock()
        handler.event_processor.sink_orchestrator = sink

        assert await handler._reconcile_promoted_duplicates("r1", "vr1") is False
        # The other sibling is still reconciled.
        sink.sync_entities_for_duplicate.assert_awaited_once_with({"_key": "sib-2", "orgId": "org-1"})


class TestReconcilePendingFlag:
    """The promotion write sets ``duplicateReconcilePending`` on the primary;
    the handler only clears it, and only once every sibling has its taxonomy.
    A crash or graph error in between leaves the flag for the next event."""

    @staticmethod
    def _flag_writes(gp) -> list:
        return [
            c.args[2][DUPLICATE_RECONCILE_PENDING_FIELD]
            for c in [*gp.update_node.await_args_list, *gp.update_node_fields_if_match.await_args_list]
            if DUPLICATE_RECONCILE_PENDING_FIELD in c.args[2]
        ]

    @pytest.mark.asyncio
    async def test_flag_is_cleared_after_success(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.update_node = AsyncMock()
        gp.update_node_fields_if_match = AsyncMock(return_value=True)
        gp.write_attempt_start = attempt_start_via(gp)
        handler._reconcile_promoted_duplicates = AsyncMock(return_value=True)

        await handler._reconcile_pending_duplicates("r1", "vr1")

        assert self._flag_writes(gp) == [False]

    @pytest.mark.asyncio
    async def test_flag_stays_when_reconcile_keeps_failing(self, monkeypatch):
        monkeypatch.setattr(record_module, "RECONCILE_RETRY_DELAY_SECONDS", 0)
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.update_node = AsyncMock()
        gp.write_attempt_start = attempt_start_via(gp)
        handler._reconcile_promoted_duplicates = AsyncMock(return_value=False)

        await handler._reconcile_pending_duplicates("r1", "vr1")

        assert self._flag_writes(gp) == []
        assert handler._reconcile_promoted_duplicates.await_count == record_module.RECONCILE_ATTEMPTS

    @pytest.mark.asyncio
    async def test_failure_after_a_sweep_cleared_the_flag_rearms_it(self, monkeypatch) -> None:
        monkeypatch.setattr(record_module, "RECONCILE_RETRY_DELAY_SECONDS", 0)
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.update_node = AsyncMock()
        gp.get_document = AsyncMock(return_value={
            "indexingStatus": "COMPLETED", DUPLICATE_RECONCILE_PENDING_FIELD: False,
            "duplicateReconcileAttempts": 0, "duplicateReconcileDueAt": None,
        })
        gp.update_node_fields_if_match = AsyncMock(return_value=True)
        handler._reconcile_promoted_duplicates = AsyncMock(return_value=False)

        await handler._reconcile_pending_duplicates("r1", "vr1")

        gp.update_node_fields_if_match.assert_awaited_once()
        assert gp.update_node_fields_if_match.await_args.args[2][DUPLICATE_RECONCILE_PENDING_FIELD] is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("rearmed", [True, False])
    async def test_the_recovery_line_is_logged_only_when_the_marker_was_rearmed(self, monkeypatch, rearmed) -> None:
        monkeypatch.setattr(record_module, "RECONCILE_RETRY_DELAY_SECONDS", 0)
        monkeypatch.setattr(record_module, "rearm_failed_reconcile", AsyncMock(return_value=rearmed))
        handler = _make_handler()
        handler.event_processor.graph_provider.update_node = AsyncMock()
        handler._reconcile_promoted_duplicates = AsyncMock(return_value=False)

        await handler._reconcile_pending_duplicates("r1", "vr1")

        logged = any("left pending for the recovery retry" in str(c.args[0]) for c in handler.logger.warning.call_args_list)
        assert logged is rearmed

    @pytest.mark.asyncio
    async def test_a_successful_reconcile_is_not_rearmed(self) -> None:
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.update_node = AsyncMock()
        gp.get_document = AsyncMock(return_value={
            "indexingStatus": "COMPLETED", DUPLICATE_RECONCILE_PENDING_FIELD: False,
            "duplicateReconcileAttempts": 0, "duplicateReconcileDueAt": None,
        })
        gp.update_node_fields_if_match = AsyncMock(return_value=True)
        handler._reconcile_promoted_duplicates = AsyncMock(return_value=True)

        await handler._reconcile_pending_duplicates("r1", "vr1")

        # Only the token-fenced clear: no re-arm write (which would set the flag).
        gp.update_node_fields_if_match.assert_awaited_once()
        assert self._flag_writes(gp) == [False]

    @pytest.mark.asyncio
    async def test_a_transient_failure_is_retried(self, monkeypatch):
        monkeypatch.setattr(record_module, "RECONCILE_RETRY_DELAY_SECONDS", 0)
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.update_node = AsyncMock()
        gp.update_node_fields_if_match = AsyncMock(return_value=True)
        gp.write_attempt_start = attempt_start_via(gp)
        handler._reconcile_promoted_duplicates = AsyncMock(side_effect=[False, True])

        await handler._reconcile_pending_duplicates("r1", "vr1")

        assert self._flag_writes(gp) == [False]

    @pytest.mark.asyncio
    async def test_a_failed_clear_does_not_raise_and_the_reconcile_still_ran(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.update_node = AsyncMock(side_effect=RuntimeError("graph down"))
        gp.update_node_fields_if_match = AsyncMock(side_effect=RuntimeError("graph down"))
        gp.write_attempt_start = attempt_start_via(gp)
        handler._reconcile_promoted_duplicates = AsyncMock(return_value=True)

        await handler._reconcile_pending_duplicates("r1", "vr1")

        handler._reconcile_promoted_duplicates.assert_awaited_once()
        handler.logger.warning.assert_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "promoted,pending,expected_calls",
        [
            # Redelivery: nothing left QUEUED, but the flag says the copy never finished.
            (0, True, 1),
            # The gate from before still holds without the flag.
            (0, False, 0),
            (3, False, 1),
        ],
    )
    async def test_completion_reconciles_on_promotion_or_a_pending_flag(
        self, promoted, pending, expected_calls
    ):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record_initial = {
            "orgId": "org-1", "_key": "r1", "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value, "mimeType": "application/pdf",
        }
        record_final = {
            "orgId": "org-1", "_key": "r1", "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.COMPLETED.value, "mimeType": "application/pdf",
        }
        if pending:
            record_final[DUPLICATE_RECONCILE_PENDING_FIELD] = True
        gp.get_document = AsyncMock(side_effect=[record_initial, record_final])
        gp.update_queued_duplicates_status = AsyncMock(return_value=promoted)
        handler._reconcile_pending_duplicates = AsyncMock()
        handler.event_processor.on_event = MagicMock(return_value=_async_gen_events([
            {"event": "parsing_complete", "data": {"record_id": "r1"}},
            {"event": "indexing_complete", "data": {"record_id": "r1"}},
        ]))
        payload = {
            "recordId": "r1", "virtualRecordId": "vr1", "orgId": "org-1",
            "mimeType": "application/pdf", "extension": "pdf",
            "signedUrl": "https://example.com/file.pdf",
        }

        with patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock) as mock_dl:
            mock_dl.return_value = b"content"
            await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        assert handler._reconcile_pending_duplicates.await_count == expected_calls


# ===================================================================
# _trigger_next_queued_duplicate
# ===================================================================

class TestTriggerNextQueuedDuplicate:
    """Tests for _trigger_next_queued_duplicate."""

    @pytest.mark.asyncio
    async def test_no_queued_duplicate_found(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.find_next_queued_duplicate = AsyncMock(return_value=None)

        await handler._trigger_next_queued_duplicate("r1", "vr1", run_md5="of-r1")

        gp.find_next_queued_duplicate.assert_awaited_once_with("r1", raise_on_error=True)

    @pytest.mark.asyncio
    async def test_an_unreadable_graph_does_not_look_like_an_empty_queue(self):
        """Nothing looks at this chain again. If the lookup answers "nothing
        is waiting" when it could not read, the duplicates behind this record
        keep QUEUED with no event left to move them. Failing instead reaches
        the handler that marks them FAILED, which a reindex can undo.
        """
        handler = _make_handler()
        gp = handler.event_processor.graph_provider

        async def unreadable_graph(*_args, raise_on_error: bool = False, **_kwargs):
            # What both providers do: swallow and answer None unless asked not
            # to. A double that raised either way would pass without the fix.
            if raise_on_error:
                raise RuntimeError("graph is restarting")
            return None

        gp.find_next_queued_duplicate = AsyncMock(side_effect=unreadable_graph)
        gp.update_queued_duplicates_status = AsyncMock()

        await handler._trigger_next_queued_duplicate("r1", "vr1", run_md5="of-r1")

        gp.update_queued_duplicates_status.assert_awaited_once_with(
            "r1", ProgressStatus.FAILED.value, "vr1", run_md5="of-r1"
        )
        handler.producer.send_event.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_queued_duplicate_found_non_file(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        next_record = {
            "_key": "r2",
            "recordType": "MAIL",
        }
        gp.find_next_queued_duplicate = AsyncMock(return_value=next_record)
        gp._create_reindex_event_payload = AsyncMock(return_value={"some": "payload"})

        await handler._trigger_next_queued_duplicate("r1", "vr1", run_md5="of-r1")

        gp._create_reindex_event_payload.assert_awaited_once_with(next_record, None)
        handler.producer.send_event.assert_awaited_once_with(
            topic="record-events",
            event_type="newRecord",
            payload={"some": "payload"},
            key="r2",
        )

    @pytest.mark.asyncio
    async def test_queued_duplicate_found_file_type(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        next_record = {
            "_key": "r2",
            "recordType": RecordTypes.FILE.value,
        }
        file_record = {"_key": "r2", "fileName": "doc.pdf"}
        gp.find_next_queued_duplicate = AsyncMock(return_value=next_record)
        gp.get_document = AsyncMock(return_value=file_record)
        gp._create_reindex_event_payload = AsyncMock(return_value={"some": "payload"})

        await handler._trigger_next_queued_duplicate("r1", "vr1", run_md5="of-r1")

        gp.get_document.assert_awaited_once_with("r2", CollectionNames.FILES.value)
        gp._create_reindex_event_payload.assert_awaited_once_with(next_record, file_record)
        handler.producer.send_event.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_exception_updates_queued_duplicates_status(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.find_next_queued_duplicate = AsyncMock(side_effect=Exception("DB error"))
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        await handler._trigger_next_queued_duplicate("r1", "vr1", run_md5="of-r1")

        gp.update_queued_duplicates_status.assert_awaited_once_with(
            "r1", ProgressStatus.FAILED.value, "vr1", run_md5="of-r1"
        )

    @pytest.mark.asyncio
    async def test_exception_and_status_update_also_fails(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.find_next_queued_duplicate = AsyncMock(side_effect=Exception("DB error"))
        gp.update_queued_duplicates_status = AsyncMock(side_effect=Exception("Also failed"))

        # Should not raise - both exceptions are caught
        await handler._trigger_next_queued_duplicate("r1", "vr1", run_md5="of-r1")

        handler.logger.warning.assert_called()


# ===================================================================
# __update_document_status
# ===================================================================

class TestUpdateDocumentStatus:
    """Tests for __update_document_status private method."""

    @pytest.mark.asyncio
    async def test_success(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "extractionStatus": ProgressStatus.NOT_STARTED.value,
        }
        gp.get_document = AsyncMock(return_value=record)
        gp.update_node = AsyncMock(return_value=True)
        gp.write_attempt_start = attempt_start_via(gp)

        result = await handler._RecordEventHandler__update_document_status(
            record_id="r1",
            indexing_status=ProgressStatus.FAILED.value,
            extraction_status=ProgressStatus.FAILED.value,
            reason="Something went wrong",
        )

        assert result is not None
        gp.update_node.assert_awaited_once()
        updates = gp.update_node.call_args.args[2]
        assert updates["indexingStatus"] == ProgressStatus.FAILED.value
        assert updates["extractionStatus"] == ProgressStatus.FAILED.value
        assert updates["reason"] == "Something went wrong"

    @pytest.mark.asyncio
    async def test_record_not_found(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_document = AsyncMock(return_value=None)

        result = await handler._RecordEventHandler__update_document_status(
            record_id="r-missing",
            indexing_status=ProgressStatus.FAILED.value,
            extraction_status=ProgressStatus.FAILED.value,
        )

        assert result is None

    @pytest.mark.asyncio
    async def test_preserves_completed_extraction_status(self):
        """If extraction is already COMPLETED, it should remain COMPLETED."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "indexingStatus": ProgressStatus.IN_PROGRESS.value,
            "extractionStatus": ProgressStatus.COMPLETED.value,
        }
        gp.get_document = AsyncMock(return_value=record)
        gp.update_node = AsyncMock(return_value=True)
        gp.write_attempt_start = attempt_start_via(gp)

        await handler._RecordEventHandler__update_document_status(
            record_id="r1",
            indexing_status=ProgressStatus.FAILED.value,
            extraction_status=ProgressStatus.FAILED.value,
        )

        updates = gp.update_node.call_args.args[2]
        assert updates["extractionStatus"] == ProgressStatus.COMPLETED.value

    @pytest.mark.asyncio
    async def test_no_reason_does_not_set_reason_key(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "extractionStatus": ProgressStatus.NOT_STARTED.value,
        }
        gp.get_document = AsyncMock(return_value=record)
        gp.update_node = AsyncMock(return_value=True)
        gp.write_attempt_start = attempt_start_via(gp)

        await handler._RecordEventHandler__update_document_status(
            record_id="r1",
            indexing_status=ProgressStatus.FAILED.value,
            extraction_status=ProgressStatus.FAILED.value,
            reason=None,
        )

        updates = gp.update_node.call_args.args[2]
        assert "reason" not in updates

    @pytest.mark.asyncio
    async def test_db_error_propagates(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_document = AsyncMock(side_effect=Exception("DB fail"))

        with pytest.raises(Exception, match="DB fail"):
            await handler._RecordEventHandler__update_document_status(
                record_id="r1",
                indexing_status=ProgressStatus.FAILED.value,
                extraction_status=ProgressStatus.FAILED.value,
            )

    @pytest.mark.asyncio
    async def test_failed_status_write_returns_none(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_document = AsyncMock(
            return_value={
                "_key": "r1",
                "indexingStatus": ProgressStatus.IN_PROGRESS.value,
                "extractionStatus": ProgressStatus.IN_PROGRESS.value,
            }
        )
        gp.update_node = AsyncMock(return_value=False)
        gp.write_attempt_start = attempt_start_via(gp)

        result = await handler._RecordEventHandler__update_document_status(
            record_id="r1",
            indexing_status=ProgressStatus.FAILED.value,
            extraction_status=ProgressStatus.FAILED.value,
        )

        assert result is None
        handler.logger.warning.assert_called()


# ===================================================================
# _download_from_signed_url
# ===================================================================

class TestDownloadFromSignedUrl:
    """Tests for _download_from_signed_url."""

    @pytest.mark.asyncio
    async def test_successful_download(self):
        handler = _make_handler()
        file_content = b"Hello, World! This is a test file."

        mock_response = AsyncMock()
        mock_response.status = 200
        mock_response.headers = {"Content-Length": str(len(file_content))}

        # Create an async iterator for content chunks
        async def _iter_chunked(chunk_size):
            yield file_content

        mock_response.content = MagicMock()
        mock_response.content.iter_chunked = _iter_chunked

        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=_AsyncContextManager(mock_response))
        mock_session_cls = MagicMock(return_value=_AsyncContextManager(mock_session))

        with patch("app.services.messaging.kafka.handlers.record.aiohttp.ClientSession", mock_session_cls):
            with patch("app.services.messaging.kafka.handlers.record.aiohttp.ClientTimeout"):
                result = await handler._download_from_signed_url(
                    signed_url="https://example.com/file.pdf",
                    record_id="r1",
                    doc={"_key": "r1"},
                )

        assert result == file_content

    @pytest.mark.asyncio
    async def test_download_non_200_status_retries_and_fails(self):
        handler = _make_handler()

        mock_response = AsyncMock()
        mock_response.status = 500

        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=_AsyncContextManager(mock_response))
        mock_session_cls = MagicMock(return_value=_AsyncContextManager(mock_session))

        with patch("app.services.messaging.kafka.handlers.record.aiohttp.ClientSession", mock_session_cls):
            with patch("app.services.messaging.kafka.handlers.record.aiohttp.ClientTimeout"):
                with patch("asyncio.sleep", new_callable=AsyncMock):
                    with pytest.raises(Exception, match="Download failed after 3 attempts"):
                        await handler._download_from_signed_url(
                            signed_url="https://example.com/file.pdf",
                            record_id="r1",
                            doc={"_key": "r1"},
                        )

    @pytest.mark.asyncio
    async def test_download_io_error_during_chunking(self):
        handler = _make_handler()

        mock_response = AsyncMock()
        mock_response.status = 200
        mock_response.headers = {}

        async def _iter_chunked_fail(chunk_size):
            raise IOError("Disk full")
            yield  # make it a generator

        mock_response.content = MagicMock()
        mock_response.content.iter_chunked = _iter_chunked_fail

        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=_AsyncContextManager(mock_response))
        mock_session_cls = MagicMock(return_value=_AsyncContextManager(mock_session))

        with patch("app.services.messaging.kafka.handlers.record.aiohttp.ClientSession", mock_session_cls):
            with patch("app.services.messaging.kafka.handlers.record.aiohttp.ClientTimeout"):
                with patch("asyncio.sleep", new_callable=AsyncMock):
                    with pytest.raises(Exception, match="Download failed after 3 attempts"):
                        await handler._download_from_signed_url(
                            signed_url="https://example.com/file.pdf",
                            record_id="r1",
                            doc={"_key": "r1"},
                        )

    @pytest.mark.asyncio
    async def test_download_timeout_retries(self):
        handler = _make_handler()

        mock_session = AsyncMock()
        mock_session.get = MagicMock(side_effect=asyncio.TimeoutError("timed out"))
        mock_session_cls = MagicMock(return_value=_AsyncContextManager(mock_session))

        with patch("app.services.messaging.kafka.handlers.record.aiohttp.ClientSession", mock_session_cls):
            with patch("app.services.messaging.kafka.handlers.record.aiohttp.ClientTimeout"):
                with patch("asyncio.sleep", new_callable=AsyncMock):
                    with pytest.raises(Exception, match="Download failed after 3 attempts"):
                        await handler._download_from_signed_url(
                            signed_url="https://example.com/file.pdf",
                            record_id="r1",
                            doc={"_key": "r1"},
                        )

    @pytest.mark.asyncio
    async def test_download_server_disconnected(self):
        handler = _make_handler()

        mock_response = MagicMock()
        mock_response.__aenter__ = AsyncMock(side_effect=aiohttp.ServerDisconnectedError())

        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=mock_response)
        mock_session_cls = MagicMock(return_value=_AsyncContextManager(mock_session))

        with patch("app.services.messaging.kafka.handlers.record.aiohttp.ClientSession", mock_session_cls):
            with patch("app.services.messaging.kafka.handlers.record.aiohttp.ClientTimeout"):
                with patch("asyncio.sleep", new_callable=AsyncMock):
                    with pytest.raises(Exception, match="Download failed after 3 attempts"):
                        await handler._download_from_signed_url(
                            signed_url="https://example.com/file.pdf",
                            record_id="r1",
                            doc={"_key": "r1"},
                        )

    @pytest.mark.asyncio
    async def test_download_no_content_length(self):
        """Download succeeds even without Content-Length header."""
        handler = _make_handler()
        file_content = b"Small file"

        mock_response = AsyncMock()
        mock_response.status = 200
        mock_response.headers = {}

        async def _iter_chunked(chunk_size):
            yield file_content

        mock_response.content = MagicMock()
        mock_response.content.iter_chunked = _iter_chunked

        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=_AsyncContextManager(mock_response))
        mock_session_cls = MagicMock(return_value=_AsyncContextManager(mock_session))

        with patch("app.services.messaging.kafka.handlers.record.aiohttp.ClientSession", mock_session_cls):
            with patch("app.services.messaging.kafka.handlers.record.aiohttp.ClientTimeout"):
                result = await handler._download_from_signed_url(
                    signed_url="https://example.com/file.pdf",
                    record_id="r1",
                    doc={"_key": "r1"},
                )

        assert result == file_content


# ===================================================================
# Integration-style: full happy path
# ===================================================================

class TestFullHappyPath:
    """End-to-end happy path tests through the whole process_event flow."""

    @pytest.mark.asyncio
    async def test_new_record_with_signed_url_full_flow(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "orgId": "org-1", "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "application/pdf",
        }
        record_completed = {
            "orgId": "org-1", "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.COMPLETED.value,
            "mimeType": "application/pdf",
        }
        gp.get_document = AsyncMock(side_effect=[record, record_completed])
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        ep = handler.event_processor
        ep.on_event = MagicMock(return_value=_async_gen_events([
            {"event": "parsing_complete", "data": {"record_id": "r1"}},
            {"event": "indexing_complete", "data": {"record_id": "r1"}},
        ]))

        payload = {
            "recordId": "r1",
            "virtualRecordId": "vr1",
            "orgId": "org-1",
            "mimeType": "application/pdf",
            "extension": "pdf",
            "signedUrl": "https://storage.example.com/file.pdf",
        }

        with patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock) as mock_dl:
            mock_dl.return_value = b"PDF file content"
            events = await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        assert len(events) == 2
        assert events[0].event == "parsing_complete"
        assert events[1].event == "indexing_complete"
        gp.update_queued_duplicates_status.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_new_record_connector_streaming_full_flow(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "orgId": "org-1", "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "text/plain",
        }
        record_completed = {
            "orgId": "org-1", "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.COMPLETED.value,
        }
        gp.get_document = AsyncMock(side_effect=[record, record_completed])
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        ep = handler.event_processor
        ep.on_event = MagicMock(return_value=_async_gen_events([
            {"event": "parsing_complete", "data": {"record_id": "r1"}},
            {"event": "indexing_complete", "data": {"record_id": "r1"}},
        ]))

        payload = {
            "recordId": "r1",
            "virtualRecordId": "vr1",
            "orgId": "org-1",
            "mimeType": "text/plain",
            "extension": "txt",
        }

        with patch("app.services.messaging.kafka.handlers.record.generate_jwt", new_callable=AsyncMock) as mock_jwt:
            mock_jwt.return_value = "token"
            with patch("app.services.messaging.kafka.handlers.record.make_api_call", new_callable=AsyncMock) as mock_api:
                mock_api.return_value = {"data": b"plain text content"}
                handler.config_service.get_config = AsyncMock(
                    return_value={"connectors": {"endpoint": "http://localhost:8088"}}
                )
                events = await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        assert len(events) == 2
        gp.update_queued_duplicates_status.assert_awaited_once()


# ===================================================================
# Folder record skip
# ===================================================================

class TestFieldsOnlyRecordSkip:
    """A release or iteration is its fields: every event that would index it marks it done and never reaches
    parsing, classification or embedding, whatever started it."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("record_type", sorted(FIELDS_ONLY_RECORD_TYPES))
    @pytest.mark.parametrize("event_type", [
        EventTypes.NEW_RECORD.value, EventTypes.UPDATE_RECORD.value, EventTypes.REINDEX_RECORD.value,
    ])
    # AUTO_INDEX_OFF: the connector's filter left it out and a user chose to index it.
    @pytest.mark.parametrize("stored_status", [ProgressStatus.NOT_STARTED.value, ProgressStatus.AUTO_INDEX_OFF.value])
    async def test_it_is_marked_done_without_running_the_pipeline(
        self, record_type: str, event_type: str, stored_status: str,
    ) -> None:
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": stored_status,
            "recordType": record_type,
            "mimeType": MimeTypes.BLOCKS.value,
        }
        gp.get_document = AsyncMock(return_value=record)
        gp.update_node = AsyncMock(return_value=True)
        gp.write_attempt_start = attempt_start_via(gp)
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)
        handler.event_processor.on_event = MagicMock(side_effect=AssertionError("the pipeline ran"))

        payload = {"recordId": "r1", "mimeType": MimeTypes.BLOCKS.value, "extension": "unknown",
                   **({"forceReindex": True} if event_type == EventTypes.REINDEX_RECORD.value else {})}
        events = await _collect_events(handler, event_type, payload)

        assert [e.event for e in events] == ["parsing_complete", "indexing_complete"]
        handler.event_processor.on_event.assert_not_called()
        updates = gp.update_node.call_args.args[2]
        assert updates["indexingStatus"] == ProgressStatus.COMPLETED.value
        assert updates["extractionStatus"] == ProgressStatus.COMPLETED.value
        assert updates["reason"] == user_errors.FIELDS_ONLY_NOTHING_TO_INDEX

    def test_only_releases_and_iterations_are_fields_only(self) -> None:
        assert FIELDS_ONLY_RECORD_TYPES == frozenset({"RELEASE", "ITERATION"})


class TestAPushedReleaseWithContent:
    """A custom source's release or iteration that came with content is indexed like any other item."""

    @staticmethod
    def _record(record_type: str, connector: str, document_id: str | None) -> dict:
        return {
            "_key": "r1", "orgId": "org1", "recordName": "r", "recordType": record_type, "connectorName": connector,
            "storageDocumentId": document_id, "mimeType": "text/plain",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
        }

    @pytest.mark.parametrize("record_type", sorted(FIELDS_ONLY_RECORD_TYPES))
    def test_only_a_pushed_one_with_content_has_more_than_fields(self, record_type: str) -> None:
        document_id = "507f1f77bcf86cd799439011"

        assert not is_fields_only(self._record(record_type, "CUSTOM SOURCE", document_id))
        assert is_fields_only(self._record(record_type, "CUSTOM SOURCE", None))
        assert is_fields_only(self._record(record_type, "JIRA", document_id))

    async def _deliver(self, record: dict, message: dict | None = None) -> tuple[MagicMock, MagicMock]:
        """What a new-record event for ``record`` runs: the pipeline, and the write of the record. ``message`` is the
        event's payload as its sender published it."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        # A stored record names its connector, which has to be switched on.
        gp.get_document = AsyncMock(side_effect=lambda key, *_, **__: (
            {"_key": key, "isActive": True} if key == record.get("connectorId") else record
        ))
        gp.update_node = AsyncMock(return_value=True)
        gp.write_attempt_start = attempt_start_via(gp)
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)
        handler.event_processor.on_event = MagicMock(return_value=_async_gen_events([]))
        handler.config_service.get_config = AsyncMock(
            return_value={"connectors": {"endpoint": "http://localhost:8088"}}
        )
        payload = dict(message) if message else {
            "recordId": "r1", "orgId": record["orgId"], "mimeType": record["mimeType"],
            "recordName": record["recordName"],
        }
        with patch("app.services.messaging.kafka.handlers.record.generate_jwt", new_callable=AsyncMock,
                   return_value="token"), \
                patch("app.services.messaging.kafka.handlers.record.make_api_call", new_callable=AsyncMock,
                      return_value={"data": b"the text"}):
            await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)
        return handler.event_processor.on_event, gp.update_node

    @pytest.mark.asyncio
    @pytest.mark.parametrize("record_type", sorted(FIELDS_ONLY_RECORD_TYPES))
    async def test_its_text_is_fetched_for_indexing(self, record_type: str) -> None:
        pipeline, _ = await self._deliver(self._record(record_type, "CUSTOM SOURCE", "507f1f77bcf86cd799439011"))

        pipeline.assert_called_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("record_type", sorted(FIELDS_ONLY_RECORD_TYPES))
    async def test_without_content_it_is_done_at_once(self, record_type: str) -> None:
        pipeline, write = await self._deliver(self._record(record_type, "CUSTOM SOURCE", None))

        pipeline.assert_not_called()
        assert write.call_args.args[2]["indexingStatus"] == ProgressStatus.COMPLETED.value
        assert write.call_args.args[2]["reason"] == user_errors.FIELDS_ONLY_NOTHING_TO_INDEX

    @pytest.mark.asyncio
    @pytest.mark.parametrize("record_type", sorted(FIELDS_ONLY_RECORD_TYPES))
    async def test_it_waits_while_automatic_indexing_is_off(self, record_type: str) -> None:
        with patch("app.services.messaging.kafka.handlers.record.auto_indexing_turned_off", return_value=True):
            pipeline, write = await self._deliver(
                self._record(record_type, "CUSTOM SOURCE", "507f1f77bcf86cd799439011")
            )

        pipeline.assert_not_called()
        assert all(
            call.args[2].get("indexingStatus") != ProgressStatus.COMPLETED.value for call in write.call_args_list
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("record_type", sorted(FIELDS_ONLY_RECORD_TYPES))
    async def test_parse_now_refuses_it_only_without_content(self, record_type: str) -> None:
        async def refusal(document_id: str | None) -> str:
            record = self._record(record_type, "CUSTOM SOURCE", document_id)
            record["indexingStatus"] = ProgressStatus.AUTO_INDEX_OFF.value
            return (await _make_handler()._parse_now_refusal(record, {"recordId": "r1", "orgId": "org1"}))[0]

        assert await refusal(None) == "a release or iteration has no content to parse"
        assert await refusal("507f1f77bcf86cd799439011") == "the event names no requesting user"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("title", ["A code_file note", "Retry helper, v1.2", "notes.backup zuvaki", "main.py"])
    async def test_a_pushed_code_file_is_judged_by_its_content_type_not_its_title(self, title: str) -> None:
        record = self._record("CODE_FILE", "CUSTOM SOURCE", "507f1f77bcf86cd799439011") | {"recordName": title}

        pipeline, _ = await self._deliver(record)

        pipeline.assert_called_once()

    @pytest.mark.asyncio
    async def test_a_pushed_code_file_of_blocks_is_judged_by_its_content_type(self) -> None:
        record = self._record("CODE_FILE", "CUSTOM SOURCE", "507f1f77bcf86cd799439011") | {
            "recordName": "Retry helper", "mimeType": MimeTypes.BLOCKS.value,
        }

        pipeline, _ = await self._deliver(record)

        pipeline.assert_called_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("title", "mime", "stored", "read_as"),
        [
            ("App.tsx", MimeTypes.TYPESCRIPT.value, "ts", "tsx"),
            ("list.h", "text/x-c", "c", "h"),
            ("List helpers", MimeTypes.TYPESCRIPT.value, "tsx", "tsx"),
            ("bundle.min.js", MimeTypes.TYPESCRIPT.value, "ts", "ts"),
            ("yarn.lock", MimeTypes.TYPESCRIPT.value, "ts", "ts"),
            ("logo.png", MimeTypes.TYPESCRIPT.value, "ts", "ts"),
            ("App.tsx", "application/javascript", "js", "js"),
            ("data.yaml", "text/plain", "txt", "txt"),
        ],
    )
    async def test_the_title_picks_a_dialect_of_the_declared_source_type_and_nothing_else(
        self, title: str, mime: str, stored: str, read_as: str,
    ) -> None:
        record = self._record("CODE_FILE", "CUSTOM SOURCE", "507f1f77bcf86cd799439011") | {
            "recordName": title, "mimeType": mime,
        }

        pipeline, _ = await self._deliver(record, {
            "recordId": "r1", "orgId": "org1", "mimeType": mime, "recordName": title, "extension": stored,
        })

        assert pipeline.call_args.args[0]["payload"]["extension"] == read_as

    @pytest.mark.asyncio
    async def test_a_repository_code_file_is_still_judged_by_its_name(self) -> None:
        record = self._record("CODE_FILE", "GITHUB", None) | {"recordName": "A code_file note"}

        pipeline, write = await self._deliver(record)

        pipeline.assert_not_called()
        assert write.call_args.args[2]["indexingStatus"] == ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value


class TestFolderRecordSkip:
    """Folder / tree-node records are marked COMPLETED without indexing."""

    @pytest.mark.asyncio
    async def test_folder_mime_type_skips_indexing(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": MimeTypes.FOLDER.value,
            "isFile": True,
        }
        gp.get_document = AsyncMock(side_effect=[record, record, record])
        gp.update_node = AsyncMock(return_value=True)
        gp.write_attempt_start = attempt_start_via(gp)
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        payload = {
            "recordId": "r1",
            "mimeType": MimeTypes.FOLDER.value,
            "extension": "unknown",
        }
        events = await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        assert len(events) == 2
        gp.update_node.assert_awaited()
        updates = gp.update_node.call_args.args[2]
        assert updates["indexingStatus"] == ProgressStatus.COMPLETED.value
        assert updates["reason"] == user_errors.FOLDER_NOTHING_TO_INDEX

    @pytest.mark.asyncio
    async def test_google_drive_folder_mime_skips_indexing(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": MimeTypes.GOOGLE_DRIVE_FOLDER.value,
        }
        gp.get_document = AsyncMock(side_effect=[record, record, record])
        gp.update_node = AsyncMock(return_value=True)
        gp.write_attempt_start = attempt_start_via(gp)
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        payload = {
            "recordId": "r1",
            "mimeType": MimeTypes.GOOGLE_DRIVE_FOLDER.value,
            "extension": "unknown",
        }
        events = await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        assert len(events) == 2

    @pytest.mark.asyncio
    async def test_is_file_false_skips_indexing(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "application/pdf",
            "isFile": False,
        }
        gp.get_document = AsyncMock(side_effect=[record, record, record])
        gp.update_node = AsyncMock(return_value=True)
        gp.write_attempt_start = attempt_start_via(gp)
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        payload = {
            "recordId": "r1",
            "mimeType": "application/pdf",
            "extension": "pdf",
        }
        events = await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        assert len(events) == 2
        gp.update_node.assert_awaited()


# ===================================================================
# CODE_FILE handling
# ===================================================================

class TestCodeFileHandling:
    """Tests for CODE_FILE record type extension gating."""

    @pytest.mark.asyncio
    async def test_unsupported_code_file_extension(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "recordType": RecordTypes.CODE_FILE.value,
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "text/plain",
            "recordName": "legacy.cobol",
        }
        gp.get_document = AsyncMock(return_value=record)
        gp.update_node = AsyncMock(return_value=True)
        gp.write_attempt_start = attempt_start_via(gp)
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        payload = {
            "recordId": "r1",
            "mimeType": "text/plain",
            "extension": "unknown",
            "recordName": "legacy.cobol",
        }
        events = await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        assert len(events) == 2
        updates = gp.update_node.await_args_list[0].args[2]
        assert updates["indexingStatus"] == ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value

    @pytest.mark.asyncio
    async def test_supported_code_file_proceeds_to_indexing(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "recordType": RecordTypes.CODE_FILE.value,
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "text/plain",
            "recordName": "main.py",
        }
        gp.get_document = AsyncMock(side_effect=[record, record])
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        ep = handler.event_processor
        ep.on_event = MagicMock(return_value=_async_gen_events([
            {"event": "parsing_complete", "data": {"record_id": "r1"}},
            {"event": "indexing_complete", "data": {"record_id": "r1"}},
        ]))

        payload = {
            "recordId": "r1",
            "orgId": "org-1",
            "mimeType": "text/plain",
            "extension": "unknown",
            "recordName": "main.py",
            "signedUrl": "https://example.com/main.py",
        }

        with patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock) as mock_dl:
            mock_dl.return_value = b"print('hello')"
            events = await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        assert len(events) == 2
        mock_dl.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_code_file_extension_from_db_record_name(self):
        """Extension derived from record.recordName when payload omits recordName."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "recordType": RecordTypes.CODE_FILE.value,
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "text/plain",
            "recordName": "index.ts",
        }
        gp.get_document = AsyncMock(side_effect=[record, record])
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        ep = handler.event_processor
        ep.on_event = MagicMock(return_value=_async_gen_events([
            {"event": "parsing_complete", "data": {"record_id": "r1"}},
        ]))

        payload = {
            "recordId": "r1",
            "orgId": "org-1",
            "mimeType": "text/plain",
            "extension": "unknown",
            "signedUrl": "https://example.com/index.ts",
        }

        with patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock) as mock_dl:
            mock_dl.return_value = b"export {}"
            events = await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        assert len(events) >= 1


class TestKbUploadedCodeFileHandling:
    """KB uploads arrive as recordType=FILE with code-specific MIME types."""

    @pytest.mark.asyncio
    async def test_file_record_with_code_mime_proceeds_to_indexing(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "recordType": RecordTypes.FILE.value,
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "text/x-python",
            "recordName": "main.py",
        }
        gp.get_document = AsyncMock(side_effect=[record, record])
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        ep = handler.event_processor
        ep.on_event = MagicMock(return_value=_async_gen_events([
            {"event": "parsing_complete", "data": {"record_id": "r1"}},
            {"event": "indexing_complete", "data": {"record_id": "r1"}},
        ]))

        payload = {
            "recordId": "r1",
            "orgId": "org-1",
            "mimeType": "text/x-python",
            "extension": "py",
            "recordName": "main.py",
            "signedUrl": "https://example.com/main.py",
        }

        with patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock) as mock_dl:
            mock_dl.return_value = b"print('hello')"
            events = await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        assert len(events) == 2
        mock_dl.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_code_mime_passes_even_with_wrong_extension(self):
        """Gate is MIME-driven: supported code MIME passes despite bogus extension."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "recordType": RecordTypes.FILE.value,
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "text/x-python",
            "recordName": "main.py",
        }
        gp.get_document = AsyncMock(side_effect=[record, record])
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        ep = handler.event_processor
        ep.on_event = MagicMock(return_value=_async_gen_events([
            {"event": "parsing_complete", "data": {"record_id": "r1"}},
            {"event": "indexing_complete", "data": {"record_id": "r1"}},
        ]))

        payload = {
            "recordId": "r1",
            "orgId": "org-1",
            "mimeType": "text/x-python",
            "extension": "exe",
            "recordName": "main.py",
            "signedUrl": "https://example.com/main.py",
        }

        with patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock) as mock_dl:
            mock_dl.return_value = b"print('hello')"
            events = await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        assert len(events) == 2
        mock_dl.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_code_extension_passes_with_unsupported_mime(self):
        """Supported code extension passes the gate even when MIME is unrecognized."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "recordType": RecordTypes.FILE.value,
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "application/x-msdownload",
            "recordName": "main.py",
        }
        gp.get_document = AsyncMock(side_effect=[record, record])
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        ep = handler.event_processor
        ep.on_event = MagicMock(return_value=_async_gen_events([
            {"event": "parsing_complete", "data": {"record_id": "r1"}},
            {"event": "indexing_complete", "data": {"record_id": "r1"}},
        ]))

        payload = {
            "recordId": "r1",
            "orgId": "org-1",
            "mimeType": "application/x-msdownload",
            "extension": "py",
            "recordName": "main.py",
            "signedUrl": "https://example.com/main.py",
        }

        with patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock) as mock_dl:
            mock_dl.return_value = b"print('hello')"
            events = await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        assert len(events) == 2
        mock_dl.assert_awaited_once()
        gp.batch_update_nodes.assert_not_called()

    @pytest.mark.asyncio
    async def test_non_code_mime_still_rejected(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "recordType": RecordTypes.FILE.value,
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "application/x-msdownload",
            "recordName": "setup.exe",
        }
        gp.get_document = AsyncMock(return_value=record)
        gp.update_node = AsyncMock(return_value=True)
        gp.write_attempt_start = attempt_start_via(gp)
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        payload = {
            "recordId": "r1",
            "mimeType": "application/x-msdownload",
            "extension": "exe",
            "recordName": "setup.exe",
        }
        events = await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        assert len(events) == 2
        updates = gp.update_node.await_args_list[0].args[2]
        assert updates["indexingStatus"] == ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value


# ===================================================================
# Reconciliation-enabled update/reindex
# ===================================================================

class TestReconciliationPath:
    """UPDATE/REINDEX events skip embedding deletion for reconciliation types."""

    @pytest.mark.asyncio
    async def test_reindex_reconciliation_mime_skips_delete(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        sql_mime = MimeTypes.SQL_TABLE.value
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": sql_mime,
        }
        gp.get_document = AsyncMock(side_effect=[record, record])
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        pipeline = handler.event_processor.processor.indexing_pipeline
        pipeline.bulk_delete_embeddings = AsyncMock()
        pipeline.delete_points_for_virtual_record = AsyncMock()

        ep = handler.event_processor
        ep.on_event = MagicMock(return_value=_async_gen_events([
            {"event": "parsing_complete", "data": {"record_id": "r1"}},
        ]))

        payload = {
            "recordId": "r1",
            "orgId": "org-1",
            "mimeType": sql_mime,
            "extension": "sql_table",
            "signedUrl": "https://example.com/table",
        }

        with patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock) as mock_dl:
            mock_dl.return_value = b"data"
            await _collect_events(handler, EventTypes.REINDEX_RECORD.value, payload)

        pipeline.bulk_delete_embeddings.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_reindex_non_reconciliation_does_not_take_embeddings_out_before_the_work(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        pptx_mime = MimeTypes.PPTX.value
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": pptx_mime,
        }
        gp.get_document = AsyncMock(side_effect=[record, record])
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        pipeline = handler.event_processor.processor.indexing_pipeline
        pipeline.bulk_delete_embeddings = AsyncMock()
        pipeline.delete_points_for_virtual_record = AsyncMock()

        ep = handler.event_processor
        ep.on_event = MagicMock(return_value=_async_gen_events([
            {"event": "parsing_complete", "data": {"record_id": "r1"}},
        ]))

        payload = {
            "recordId": "r1",
            "virtualRecordId": "vr1",
            "orgId": "org-1",
            "mimeType": pptx_mime,
            "extension": "pptx",
            "signedUrl": "https://example.com/file.pptx",
        }

        with patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock) as mock_dl:
            mock_dl.return_value = b"pptx"
            await _collect_events(handler, EventTypes.REINDEX_RECORD.value, payload)

        ep.on_event.assert_called_once()
        pipeline.bulk_delete_embeddings.assert_not_awaited()


# ===================================================================
# Signed URL exception fallback (not just None return)
# ===================================================================

class TestSignedUrlExceptionFallback:
    """Signed URL download exception falls through to connector streaming."""

    @pytest.mark.asyncio
    async def test_signed_url_exception_falls_back_to_connector(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "application/pdf",
        }
        gp.get_document = AsyncMock(side_effect=[record, record])
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        ep = handler.event_processor
        ep.on_event = MagicMock(return_value=_async_gen_events([
            {"event": "parsing_complete", "data": {"record_id": "r1"}},
            {"event": "indexing_complete", "data": {"record_id": "r1"}},
        ]))

        payload = {
            "recordId": "r1",
            "virtualRecordId": "vr1",
            "orgId": "org-1",
            "mimeType": "application/pdf",
            "extension": "pdf",
            "signedUrl": "https://example.com/file.pdf",
        }

        with patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock) as mock_dl:
            mock_dl.side_effect = RuntimeError("signed url timeout")
            with patch("app.services.messaging.kafka.handlers.record.generate_jwt", new_callable=AsyncMock) as mock_jwt:
                mock_jwt.return_value = "token"
                with patch("app.services.messaging.kafka.handlers.record.make_api_call", new_callable=AsyncMock) as mock_api:
                    mock_api.return_value = {"data": b"fallback bytes"}
                    handler.config_service.get_config = AsyncMock(
                        return_value={"connectors": {"endpoint": "http://localhost:8088"}}
                    )
                    events = await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        assert len(events) == 2
        mock_api.assert_awaited_once()


# ===================================================================
# Additional coverage: IndexingError, large chunk logging,
# ClientConnectorError, record_name fallback edge cases
# ===================================================================

class TestAdditionalCoverage:
    """Tests targeting remaining uncovered lines."""

    @pytest.mark.asyncio
    async def test_indexing_error_caught_directly(self):
        """IndexingError on get_document propagates to the caller."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider

        # IndexingError is raised on the first fetch; the final-status lookup
        # confirms that there is no record to update.
        gp.get_document = AsyncMock(
            side_effect=[IndexingError("parse fail", record_id="r1"), None]
        )

        payload = {
            "recordId": "r1",
            "virtualRecordId": "vr1",
            "mimeType": "application/pdf",
            "extension": "pdf",
        }

        with pytest.raises(IndexingError, match="parse fail"):
            await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

    @pytest.mark.asyncio
    async def test_record_name_without_dot_does_not_derive_extension(self):
        """When recordName has no dot, extension stays 'unknown' (line 208->211 branch)."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "application/x-weird",
        }
        # record + finally
        gp.get_document = AsyncMock(return_value=record)
        gp.update_node = AsyncMock(return_value=True)
        gp.write_attempt_start = attempt_start_via(gp)
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        payload = {
            "recordId": "r1",
            "mimeType": "application/x-weird",
            "extension": "unknown",
            "recordName": "nodotfilename",
        }
        events = await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        # Should fall through to unsupported file type
        assert len(events) == 2
        gp.update_node.assert_awaited()

    @pytest.mark.asyncio
    async def test_record_name_missing_does_not_derive_extension(self):
        """When recordName is missing, extension stays 'unknown'."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "application/x-weird",
        }
        gp.get_document = AsyncMock(return_value=record)
        gp.update_node = AsyncMock(return_value=True)
        gp.write_attempt_start = attempt_start_via(gp)
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)

        payload = {
            "recordId": "r1",
            "mimeType": "application/x-weird",
            "extension": "unknown",
            # No recordName
        }
        events = await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        assert len(events) == 2

    @pytest.mark.asyncio
    async def test_download_large_file_triggers_debug_logging(self):
        """Download a file larger than chunk_size to trigger debug logging (lines 498-501)."""
        handler = _make_handler()
        chunk_size = 1024 * 1024 * 3  # 3MB

        # Create two chunks each >= chunk_size
        chunk1 = b"x" * chunk_size
        chunk2 = b"y" * chunk_size

        mock_response = AsyncMock()
        mock_response.status = 200
        mock_response.headers = {"Content-Length": str(chunk_size * 2)}

        async def _iter_chunked(size):
            yield chunk1
            yield chunk2

        mock_response.content = MagicMock()
        mock_response.content.iter_chunked = _iter_chunked

        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=_AsyncContextManager(mock_response))
        mock_session_cls = MagicMock(return_value=_AsyncContextManager(mock_session))

        with patch("app.services.messaging.kafka.handlers.record.aiohttp.ClientSession", mock_session_cls):
            with patch("app.services.messaging.kafka.handlers.record.aiohttp.ClientTimeout"):
                result = await handler._download_from_signed_url(
                    signed_url="https://example.com/bigfile.pdf",
                    record_id="r1",
                    doc={"_key": "r1"},
                )

        assert result == chunk1 + chunk2
        # Debug logging should have been called for progress
        handler.logger.debug.assert_called()

    @pytest.mark.asyncio
    async def test_download_client_connector_error(self):
        """ClientConnectorError triggers retry (line 516)."""
        handler = _make_handler()

        mock_response = AsyncMock()
        mock_response.status = 200
        mock_response.headers = {}

        # First: get returns a context manager whose __aenter__ raises ClientConnectorError
        mock_cm = MagicMock()

        # We need the inner context manager (session.get()) to raise
        async def raise_connector_error():
            raise aiohttp.ClientConnectorError(
                connection_key=MagicMock(), os_error=OSError("connection refused")
            )

        mock_cm.__aenter__ = MagicMock(side_effect=raise_connector_error)
        mock_cm.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=mock_cm)
        mock_session_cls = MagicMock(return_value=_AsyncContextManager(mock_session))

        with patch("app.services.messaging.kafka.handlers.record.aiohttp.ClientSession", mock_session_cls):
            with patch("app.services.messaging.kafka.handlers.record.aiohttp.ClientTimeout"):
                with patch("asyncio.sleep", new_callable=AsyncMock):
                    with pytest.raises(Exception, match="Download failed after 3 attempts"):
                        await handler._download_from_signed_url(
                            signed_url="https://example.com/file.pdf",
                            record_id="r1",
                            doc={"_key": "r1"},
                        )

    @pytest.mark.asyncio
    async def test_download_retries_then_succeeds(self):
        """Download fails on first attempt but succeeds on second (covers retry loop continuation at line 468)."""
        handler = _make_handler()
        file_content = b"Success on retry"

        # First call raises, second call succeeds
        mock_response_success = AsyncMock()
        mock_response_success.status = 200
        mock_response_success.headers = {}

        async def _iter_chunked(chunk_size):
            yield file_content

        mock_response_success.content = MagicMock()
        mock_response_success.content.iter_chunked = _iter_chunked

        # First call: raise error. Second call: return success.
        call_count = 0

        class _SessionWithRetry:
            def __init__(self):
                self.call_count = 0

            def get(self, url):
                self.call_count += 1
                if self.call_count == 1:
                    raise aiohttp.ClientError("First attempt fails")
                return _AsyncContextManager(mock_response_success)

        session_instance = _SessionWithRetry()

        # Each iteration creates a new session, so we need two sessions
        session1 = MagicMock()
        session1.get = MagicMock(side_effect=aiohttp.ClientError("Attempt 1 fails"))

        session2 = AsyncMock()
        session2.get = MagicMock(return_value=_AsyncContextManager(mock_response_success))

        session_contexts = [
            _AsyncContextManager(session1),
            _AsyncContextManager(session2),
        ]
        mock_session_cls = MagicMock(side_effect=session_contexts)

        with patch("app.services.messaging.kafka.handlers.record.aiohttp.ClientSession", mock_session_cls):
            with patch("app.services.messaging.kafka.handlers.record.aiohttp.ClientTimeout"):
                with patch("asyncio.sleep", new_callable=AsyncMock):
                    result = await handler._download_from_signed_url(
                        signed_url="https://example.com/file.pdf",
                        record_id="r1",
                        doc={"_key": "r1"},
                    )

        assert result == file_content


# ===================================================================
# Helpers for async generators and context managers
# ===================================================================

async def _failing_async_gen(exc: Exception):
    """Async generator that raises on first iteration (simulates on_event failure)."""
    if False:
        yield  # pragma: no cover - makes this an async generator
    raise exc


async def _async_gen_events(events):
    """Create an async generator that yields PipelineEvent objects.

    Accepts dicts with 'event' and 'data' keys and converts them to
    PipelineEvent instances so the handler sees the correct types.
    """
    for event in events:
        if isinstance(event, dict):
            data = event.get("data", {})
            yield PipelineEvent(
                event=IndexingEvent(event["event"]),
                data=PipelineEventData(
                    record_id=data.get("record_id", "unknown"),
                    count=data.get("count"),
                ),
            )
        else:
            yield event


class _AsyncContextManager:
    """Helper to create async context managers for mocking aiohttp sessions and responses."""

    def __init__(self, value):
        self._value = value

    async def __aenter__(self):
        return self._value

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        return False


class TestMembershipEventBrokerAgnostic:
    """syncVectorMembership must publish identically on Kafka and Redis Streams."""

    @pytest.mark.asyncio
    async def test_default_send_messages_forwards_partition_key(self):
        """Redis Streams inherits the default send_messages; it must keep the key.

        The membership publish relies on (key, payload) tuples, so a producer that
        dropped the key would silently lose per-VRID routing.
        """
        from app.services.messaging.interface.producer import IMessagingProducer

        sent = []

        class _Producer(IMessagingProducer):
            async def initialize(self):
                return None

            async def send_message(self, topic, message, key=None):
                sent.append((topic, key, message["eventType"]))
                return True

            async def send_event(self, topic, event_type, payload, key=None):
                return True

            async def close(self):
                return None

            async def health_check(self):
                return True

            async def start(self):
                return None

            async def stop(self):
                return None

            async def cleanup(self):
                return None

        results = await _Producer().send_messages(
            "record-events",
            [
                ("vr-1", {"eventType": "syncVectorMembership"}),
                ("vr-2", {"eventType": "syncVectorMembership"}),
            ],
        )
        assert results == [True, True]
        assert sent == [
            ("record-events", "vr-1", "syncVectorMembership"),
            ("record-events", "vr-2", "syncVectorMembership"),
        ]


class TestTerminalConditionsDrain:
    """A message that can never succeed must not be retried three times.

    Returning without INDEXING_COMPLETE makes the consumer raise "Handler ended
    without INDEXING_COMPLETE", classify it as a transient failure, and burn
    every delivery attempt — each holding a Pool.INDEX slot — before
    dead-lettering something redelivery could never fix.
    """

    @pytest.mark.asyncio
    async def test_missing_record_drains_instead_of_retrying(self):
        handler = _make_handler()
        handler.event_processor.graph_provider.get_document = AsyncMock(
            return_value=None
        )

        events = await _collect_events(
            handler,
            EventTypes.NEW_RECORD.value,
            {"recordId": "gone", "orgId": "org-1"},
        )

        assert [e.event for e in events] == [
            IndexingEvent.PARSING_COMPLETE,
            IndexingEvent.INDEXING_COMPLETE,
        ]



# ===========================================================================
# on_message_abandoned — the terminal status a discarded message leaves behind
# ===========================================================================


class TestOnMessageAbandoned:
    """The handler's AbandonedMessageSink implementation.

    This is what stops a discarded message from stranding its record. Before it
    existed, a consumer that gave up on a message acknowledged it and wrote
    nothing, so the record kept the status it was created with — QUEUED — which
    the stale scan (IN_PROGRESS only) and the connector sweep (inactive
    connectors only) both ignore. It sat there for ever, and the only log line
    named the broker's message id, not the record.
    """

    @staticmethod
    def _message(record_id="r1", event_type="newRecord"):
        payload = {"recordId": record_id} if record_id else {"orgId": "org-1"}
        return StreamMessage(eventType=event_type, payload=payload)

    @pytest.mark.asyncio
    async def test_marks_the_record_failed_with_a_reason(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_document = AsyncMock(
            return_value={
                "_key": "r1",
                "indexingStatus": ProgressStatus.QUEUED.value,
                "parsingStatus": ProgressStatus.NOT_STARTED.value,
            }
        )
        gp.update_node = AsyncMock(return_value=True)
        gp.write_attempt_start = attempt_start_via(gp)
        gp.compare_and_set_indexing_status = AsyncMock(return_value=["r1"])

        await handler.on_message_abandoned(
            self._message(), reason="4 transient failures", attempts=4
        )

        updates = gp.update_node.await_args.args[2]
        assert updates["indexingStatus"] == ProgressStatus.FAILED.value
        assert updates["extractionStatus"] == ProgressStatus.FAILED.value
        assert updates["processingStartedAt"] is None
        # The broker's own account ("4 transient failures") is logged, not shown.
        assert updates["reason"] == user_errors.RETRIES_EXHAUSTED

    @pytest.mark.parametrize("swapped", [True, False])
    @pytest.mark.asyncio
    async def test_a_queued_record_marked_failed_gives_its_next_queued_copy_its_turn(self, swapped) -> None:
        """A record handed back QUEUED until the backstop (a download that kept stalling) is terminal once marked FAILED:
        the copies parked behind it get their turn, as after a final failure in the handler. One that moved on first is
        not ours, and neither are its copies."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_document = AsyncMock(
            return_value={"_key": "r1", "indexingStatus": ProgressStatus.QUEUED.value, "virtualRecordId": "v1"}
        )
        gp.update_node = AsyncMock(return_value=True)
        gp.write_attempt_start = attempt_start_via(gp)
        gp.compare_and_set_indexing_status = AsyncMock(return_value=["r1"] if swapped else [])
        handler._trigger_next_queued_duplicate = AsyncMock()

        await handler.on_message_abandoned(self._message(), reason="download stalled: handed back 201 times", attempts=1)

        if swapped:
            handler._trigger_next_queued_duplicate.assert_awaited_once_with("r1", "v1", run_md5=None)
        else:
            handler._trigger_next_queued_duplicate.assert_not_awaited()

    @pytest.mark.parametrize(("held", "marked"), [(True, False), (False, True)])
    @pytest.mark.asyncio
    async def test_a_queued_record_another_delivery_holds_is_left_to_it(self, held, marked) -> None:
        """A QUEUED record can already be the next delivery's (a dead-lettered PostgreSQL row lets it run, and it writes
        IN_PROGRESS only after its download): held, it is left alone; free, the lease is taken for the write and given
        back."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_document = AsyncMock(return_value={"_key": "r1", "indexingStatus": ProgressStatus.QUEUED.value})
        gp.update_node = AsyncMock(return_value=True)
        gp.write_attempt_start = attempt_start_via(gp)
        gp.compare_and_set_indexing_status = AsyncMock(return_value=["r1"])
        handler._trigger_next_queued_duplicate = AsyncMock()
        handler.record_leases = MagicMock(
            bound=True, claim=AsyncMock(return_value=None if held else "mine-1"), release=AsyncMock()
        )

        await handler.on_message_abandoned(self._message(), reason="download stalled: handed back 201 times", attempts=1)

        assert gp.compare_and_set_indexing_status.await_count == (1 if marked else 0)
        if marked:
            handler.record_leases.release.assert_awaited_once_with("r1", "mine-1")
        else:
            handler._trigger_next_queued_duplicate.assert_not_awaited()
            handler.record_leases.release.assert_not_awaited()

    @pytest.mark.parametrize("step_that_fails", ["status_write", "intent_clear"])
    @pytest.mark.asyncio
    async def test_the_next_queued_copy_gets_its_turn_even_when_a_step_after_the_swap_fails(self, step_that_fails) -> None:
        """Once the swap to FAILED is made the record is terminal: a status write that wrote nothing, or an intent clear
        that raised, must not leave its copies parked until the stranded-record sweep."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_document = AsyncMock(
            return_value={"_key": "r1", "indexingStatus": ProgressStatus.QUEUED.value, "virtualRecordId": "v1"}
        )
        gp.update_node = AsyncMock(return_value=step_that_fails != "status_write")
        gp.write_attempt_start = attempt_start_via(gp)
        gp.compare_and_set_indexing_status = AsyncMock(return_value=["r1"])
        handler._trigger_next_queued_duplicate = AsyncMock()
        if step_that_fails == "intent_clear":
            handler._clear_intent = AsyncMock(side_effect=ConnectionError("store restarting"))
        else:
            handler._RecordEventHandler__update_document_status = AsyncMock(return_value=None)

        await handler.on_message_abandoned(self._message(), reason="download stalled: handed back 201 times", attempts=1)

        handler._trigger_next_queued_duplicate.assert_awaited_once_with("r1", "v1", run_md5=None)

    @pytest.mark.asyncio
    async def test_a_record_never_admitted_says_the_server_was_busy_not_that_it_failed(self) -> None:
        from app.services.messaging.consumer_concurrency import (
            ParseAdmissionTimeout,
            backstop_give_up_reason,
        )

        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_document = AsyncMock(
            return_value={"_key": "r1", "indexingStatus": ProgressStatus.QUEUED.value,
                          "parsingStatus": ProgressStatus.NOT_STARTED.value}
        )
        gp.update_node = AsyncMock(return_value=True)
        gp.write_attempt_start = attempt_start_via(gp)
        gp.compare_and_set_indexing_status = AsyncMock(return_value=["r1"])

        reason = backstop_give_up_reason(ParseAdmissionTimeout("parsing", 120), 9, 9)
        await handler.on_message_abandoned(self._message(), reason=reason, attempts=9)

        updates = gp.update_node.await_args.args[2]
        assert updates["indexingStatus"] == ProgressStatus.FAILED.value
        assert updates["reason"] == user_errors.SERVER_TOO_BUSY

    @pytest.mark.asyncio
    async def test_a_reason_written_for_people_is_the_one_the_record_keeps(self) -> None:
        """A consumer that refused the record for a known cause (its memory need) gives that text; the record shows it
        instead of the generic retries-exhausted one, which would send the user to Reindex a file that cannot fit."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_document = AsyncMock(
            return_value={
                "_key": "r1",
                "indexingStatus": ProgressStatus.QUEUED.value,
                "parsingStatus": ProgressStatus.NOT_STARTED.value,
            }
        )
        gp.update_node = AsyncMock(return_value=True)
        gp.write_attempt_start = attempt_start_via(gp)
        gp.compare_and_set_indexing_status = AsyncMock(return_value=["r1"])

        await handler.on_message_abandoned(
            self._message(), reason="needs_more_memory", attempts=1, user_reason="This 190 MiB file needs about 9 GiB."
        )

        updates = gp.update_node.await_args.args[2]
        assert updates["indexingStatus"] == ProgressStatus.FAILED.value
        assert updates["reason"] == "This 190 MiB file needs about 9 GiB."

    @pytest.mark.parametrize(
        "settled_status",
        [
            ProgressStatus.COMPLETED.value,
            ProgressStatus.EMPTY.value,
            ProgressStatus.AUTO_INDEX_OFF.value,
            ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value,
            ProgressStatus.FAILED.value,
            ProgressStatus.PASSWORD_PROTECTED.value,
        ],
    )
    @pytest.mark.asyncio
    async def test_never_downgrades_a_settled_record(self, settled_status):
        """A duplicate delivery of a finished record must not be rewritten.

        AUTO_INDEX_OFF matters most here: the connector parked that record
        deliberately, and turning it into a failure would misreport it. FAILED
        is in the list so the specific reason the handler recorded survives —
        this path only has a generic one to offer.
        """
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_document = AsyncMock(
            return_value={"_key": "r1", "indexingStatus": settled_status}
        )
        gp.update_node = AsyncMock(return_value=True)
        gp.write_attempt_start = attempt_start_via(gp)

        await handler.on_message_abandoned(
            self._message(), reason="poison", attempts=3
        )

        gp.update_node.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failing_status_write_is_logged_as_an_error_and_not_taken_for_a_record_that_moved_on(self) -> None:
        """The database failing is not "the record moved on": the swap raises, nothing else is written, and the log says
        the marking failed (at error level, with the cause), not that the record was left alone."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_document = AsyncMock(return_value={"_key": "r1", "indexingStatus": ProgressStatus.QUEUED.value})
        gp.update_node = AsyncMock(return_value=True)
        gp.write_attempt_start = attempt_start_via(gp)
        gp.compare_and_set_indexing_status = AsyncMock(side_effect=ConnectionError("graph restarting"))

        await handler.on_message_abandoned(self._message(), reason="4 transient failures", attempts=4)  # never raises

        gp.update_node.assert_not_awaited()
        errors = [str(c.args[0]) % c.args[1:] for c in handler.logger.error.call_args_list]
        assert any("Error while marking record r1 FAILED" in e and "graph restarting" in e for e in errors)
        infos = [str(c.args[0]) for c in handler.logger.info.call_args_list]
        assert not any("moved on" in i for i in infos)

    @pytest.mark.asyncio
    async def test_never_fails_a_record_whose_handler_is_still_running(self):
        """Idle-drain can abandon a sibling PEL entry while the original
        delivery is still IN_PROGRESS. Rewriting FAILED races the worker."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_document = AsyncMock(
            return_value={
                "_key": "r1",
                "indexingStatus": ProgressStatus.IN_PROGRESS.value,
            }
        )
        gp.update_node = AsyncMock(return_value=True)
        gp.write_attempt_start = attempt_start_via(gp)
        gp.compare_and_set_indexing_status = AsyncMock(return_value=["r1"])

        await handler.on_message_abandoned(
            self._message(), reason="delivered 10 times", attempts=10
        )

        gp.compare_and_set_indexing_status.assert_not_awaited()
        gp.update_node.assert_not_awaited()

    @pytest.mark.parametrize(("bound", "held", "marked"), [(True, False, True), (True, True, False), (False, False, False)])
    @pytest.mark.asyncio
    async def test_an_in_progress_record_nobody_holds_is_failed_once_its_delivery_is_exhausted(self, bound, held, marked) -> None:
        """The consumer that was processing it died on every delivery. With no live holder of the record's lease the record is
        FAILED, else the stale scan hands it out again with a fresh retry budget for ever. A live holder, or no way to tell
        (leases not bound), keeps the record untouched."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_document = AsyncMock(return_value={"_key": "r1", "indexingStatus": ProgressStatus.IN_PROGRESS.value})
        gp.update_node = AsyncMock(return_value=True)
        gp.write_attempt_start = attempt_start_via(gp)
        gp.compare_and_set_indexing_status = AsyncMock(return_value=["r1"])
        handler._trigger_next_queued_duplicate = AsyncMock()
        handler.record_leases = MagicMock(
            bound=bound, claim=AsyncMock(return_value=None if held else "holder-1"), release=AsyncMock()
        )

        await handler.on_message_abandoned(self._message(), reason="delivered 10 times", attempts=10)

        assert gp.compare_and_set_indexing_status.await_count == int(marked)
        assert handler._trigger_next_queued_duplicate.await_count == int(marked)
        if marked:
            assert gp.update_node.await_args.args[2]["indexingStatus"] == ProgressStatus.FAILED.value
            handler.record_leases.release.assert_awaited_once_with("r1", "holder-1")
        else:
            handler.record_leases.release.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_tolerates_a_deleted_record(self):
        """A record can be deleted between the event and the abandonment."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_document = AsyncMock(return_value=None)
        gp.update_node = AsyncMock(return_value=True)
        gp.write_attempt_start = attempt_start_via(gp)

        await handler.on_message_abandoned(
            self._message(), reason="poison", attempts=3
        )

        gp.update_node.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_op_for_record_less_events(self):
        """Bulk-delete and membership-sync events carry no recordId."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_document = AsyncMock()

        await handler.on_message_abandoned(
            self._message(record_id=None, event_type="bulkDeleteRecords"),
            reason="poison",
            attempts=3,
        )

        gp.get_document.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_op_for_an_unparseable_envelope(self):
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_document = AsyncMock()

        await handler.on_message_abandoned(None, reason="unparseable", attempts=1)

        gp.get_document.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_record_that_completes_concurrently_is_not_buried(self):
        """The settled check is a read; the write has to be conditional.

        A concurrent delivery can finish the record between the two, and an
        unconditional write would bury a COMPLETED record as FAILED. The swap
        is claimed from the exact status that was read, so a record that moved
        on is left alone.
        """
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_document = AsyncMock(
            return_value={"_key": "r1", "indexingStatus": ProgressStatus.QUEUED.value}
        )
        # Nothing swapped: someone else moved the record first.
        gp.compare_and_set_indexing_status = AsyncMock(return_value=[])
        gp.update_node = AsyncMock(return_value=True)
        gp.write_attempt_start = attempt_start_via(gp)

        await handler.on_message_abandoned(
            self._message(), reason="poison", attempts=3
        )

        gp.compare_and_set_indexing_status.assert_awaited_once_with(
            ["r1"], ProgressStatus.QUEUED.value, ProgressStatus.FAILED.value
        )
        gp.update_node.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_never_raises_when_the_graph_is_down(self):
        """The caller is mid-acknowledgement and cannot handle an exception."""
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_document = AsyncMock(side_effect=Exception("graph down"))
        gp.compare_and_set_indexing_status = AsyncMock(return_value=["r1"])

        await handler.on_message_abandoned(
            self._message(), reason="poison", attempts=3
        )

    @pytest.mark.asyncio
    async def test_reports_a_write_that_did_not_land(self):
        """update_node returns False rather than raising.

        This is the record's last write; a silently dropped one recreates the
        bug this method exists to fix, so it has to be logged as an error.
        """
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_document = AsyncMock(
            return_value={"_key": "r1", "indexingStatus": ProgressStatus.QUEUED.value}
        )
        gp.update_node = AsyncMock(return_value=False)
        gp.write_attempt_start = attempt_start_via(gp)
        gp.compare_and_set_indexing_status = AsyncMock(return_value=["r1"])

        await handler.on_message_abandoned(
            self._message(), reason="poison", attempts=3
        )

        assert handler.logger.error.called


class TestStageRedrive:
    """A reindexRecord that names stages re-runs them for the record's revision, and nothing else."""

    @staticmethod
    def _handler(dispatched: list[str] | None) -> tuple[Any, AsyncMock, MagicMock]:
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_document = AsyncMock(return_value={
            "_key": "r1", "virtualRecordId": "vr1", "contentRev": "rev-1",
            "indexingStatus": ProgressStatus.COMPLETED.value, "mimeType": MimeTypes.PPTX.value,
        })
        ingress = MagicMock()
        ingress.redrive = AsyncMock(return_value=dispatched)
        ingress.handoff_lost = AsyncMock(return_value=False)
        handler.event_processor.stage_ingress = ingress
        handler.event_processor.processor.indexing_pipeline.bulk_delete_embeddings = AsyncMock()
        return handler, gp, ingress

    @staticmethod
    def _payload(**extra: object) -> dict[str, object]:
        return {"recordId": "r1", "virtualRecordId": "vr1", "mimeType": MimeTypes.PPTX.value,
                "extension": "pptx", "stages": ["classify"], **extra}

    @pytest.mark.asyncio
    async def test_a_first_use_of_a_revision_never_seen_does_not_reindex(self) -> None:
        handler, _gp, ingress = self._handler(None)
        events = await _collect_events(handler, EventTypes.REINDEX_RECORD.value, self._payload(firstUse=True))
        assert [e.event for e in events] == ["parsing_complete", "indexing_complete"]
        ingress.redrive.assert_awaited_once()
        handler.event_processor.processor.indexing_pipeline.bulk_delete_embeddings.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("dispatched", "facts"), [
        (["vr1:rev-1:classify@1"], {"reason": "stage_rerun"}),
        ([], {"outcome": "skipped", "reason": "nothing_to_rerun"}),
    ], ids=["dispatched", "nothing_dispatched"])
    async def test_the_end_line_says_whether_a_stage_was_dispatched(self, dispatched, facts) -> None:
        handler, _gp, _ingress = self._handler(dispatched)
        events, noted = await _collect_noted(handler, EventTypes.REINDEX_RECORD.value, self._payload(forceReindex=True))
        assert [e.event for e in events] == ["parsing_complete", "indexing_complete"]
        assert {k: v for k, v in noted.items() if k in ("outcome", "reason")} == facts
        handler.event_processor.processor.indexing_pipeline.bulk_delete_embeddings.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_records_first_use_redrives_without_forcing(self) -> None:
        handler, _gp, ingress = self._handler(["vr1:rev-1:classify@1"])
        await _collect_events(handler, EventTypes.REINDEX_RECORD.value, self._payload(firstUse=True))
        ingress.redrive.assert_awaited_once_with("vr1", "rev-1", ["classify"], force=False)

    @pytest.mark.asyncio
    async def test_named_stages_re_run_without_touching_the_index(self) -> None:
        handler, gp, ingress = self._handler(["vr1:rev-1:classify@1"])
        events = await _collect_events(handler, EventTypes.REINDEX_RECORD.value, self._payload(forceReindex=True))
        assert [e.event for e in events] == ["parsing_complete", "indexing_complete"]
        ingress.redrive.assert_awaited_once_with("vr1", "rev-1", ["classify"], force=True)
        handler.event_processor.processor.indexing_pipeline.bulk_delete_embeddings.assert_not_awaited()
        assert {c[0] for c in gp.mock_calls} == {"get_document"}

    @pytest.mark.asyncio
    async def test_the_entities_stage_re_runs_alone(self) -> None:
        handler, gp, ingress = self._handler(["vr1:rev-1:entities@1"])
        events = await _collect_events(handler, EventTypes.REINDEX_RECORD.value, self._payload(stages=["entities"]))
        assert [e.event for e in events] == ["parsing_complete", "indexing_complete"]
        ingress.redrive.assert_awaited_once_with("vr1", "rev-1", ["entities"], force=True)
        handler.event_processor.processor.indexing_pipeline.bulk_delete_embeddings.assert_not_awaited()
        assert {c[0] for c in gp.mock_calls} == {"get_document"}

    @pytest.mark.asyncio
    async def test_a_retry_for_a_revision_the_record_left_does_nothing(self) -> None:
        """Selected on rev-0, consumed after a re-index moved the record to rev-1: the new
        revision runs its own stages, and no full reindex starts beside it."""
        handler, gp, ingress = self._handler(None)
        events = await _collect_events(
            handler, EventTypes.REINDEX_RECORD.value, self._payload(stages=["entities"], stageRev="rev-0")
        )
        assert [e.event for e in events] == ["parsing_complete", "indexing_complete"]
        ingress.redrive.assert_not_awaited()
        handler.event_processor.processor.indexing_pipeline.bulk_delete_embeddings.assert_not_awaited()
        assert {c[0] for c in gp.mock_calls} == {"get_document"}

    @pytest.mark.asyncio
    async def test_a_retry_selected_before_the_record_had_a_revision_leaves_a_new_one_alone(self) -> None:
        """Selected with no revision (indexed before revisions existed), consumed after a re-index
        gave it rev-1: that revision was not selected, so nothing re-runs on it."""
        handler, gp, ingress = self._handler(None)
        events = await _collect_events(handler, EventTypes.REINDEX_RECORD.value, self._payload(stageRev=None))
        assert [e.event for e in events] == ["parsing_complete", "indexing_complete"]
        ingress.redrive.assert_not_awaited()
        assert {c[0] for c in gp.mock_calls} == {"get_document"}

    @pytest.mark.asyncio
    async def test_a_retry_selected_with_no_revision_runs_while_the_record_still_has_none(self) -> None:
        handler, gp, ingress = self._handler(["vr1:?:classify@1"])
        gp.get_document.return_value.pop("contentRev")
        await _collect_events(handler, EventTypes.REINDEX_RECORD.value, self._payload(stageRev=None))
        ingress.redrive.assert_awaited_once_with("vr1", None, ["classify"], force=True)

    @pytest.mark.asyncio
    async def test_a_retry_for_the_current_revision_re_runs_its_stage(self) -> None:
        handler, gp, ingress = self._handler(["vr1:rev-1:entities@1"])
        await _collect_events(
            handler, EventTypes.REINDEX_RECORD.value, self._payload(stages=["entities"], stageRev="rev-1")
        )
        ingress.redrive.assert_awaited_once_with("vr1", "rev-1", ["entities"], force=True)

    @pytest.mark.asyncio
    async def test_a_failed_retry_never_writes_the_records_statuses(self) -> None:
        handler, gp, ingress = self._handler(None)
        ingress.redrive = AsyncMock(side_effect=ConnectionError("graph unavailable"))
        with pytest.raises(ConnectionError):
            await _collect_events(handler, EventTypes.REINDEX_RECORD.value, self._payload(is_final_failure=True))
        assert {c[0] for c in gp.mock_calls} == {"get_document"}

    @pytest.mark.asyncio
    async def test_a_failed_connector_read_on_a_retrys_last_attempt_never_writes_the_records_statuses(self) -> None:
        """The delete hold reads a connector record's app before the stage branch runs; that read
        failing on the last attempt is still a stage re-run's failure, which owns no record status."""
        handler, gp, ingress = self._handler(["vr1:rev-1:classify@1"])
        record = {**gp.get_document.return_value, "origin": OriginTypes.CONNECTOR.value, "connectorId": "c1"}

        async def get_document(doc_id, collection, **_kw) -> dict:
            if collection == CollectionNames.APPS.value:
                raise ConnectionError("graph unavailable")
            return record

        gp.get_document = AsyncMock(side_effect=get_document)
        with pytest.raises(ConnectionError):
            await _collect_events(handler, EventTypes.REINDEX_RECORD.value, self._payload(is_final_failure=True))
        ingress.redrive.assert_not_awaited()
        assert {c[0] for c in gp.mock_calls} == {"get_document"}

    @pytest.mark.asyncio
    async def test_a_revision_the_runtime_never_saw_is_reindexed_in_full(self) -> None:
        handler, gp, ingress = self._handler(None)
        # The full path ends by promoting the record's queued copies; it has none.
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)
        # A reindex the connector publishes is forced; one that is not is a replay, which is acknowledged.
        # The full path runs into the bare test doubles further on; what matters is what came first.
        with contextlib.suppress(Exception):
            await _collect_events(handler, EventTypes.REINDEX_RECORD.value, self._payload(forceReindex=True))
        ingress.redrive.assert_awaited_once()
        # Past the stage branch, the regular reindex path takes nothing out of the vector store first.
        handler.event_processor.processor.indexing_pipeline.bulk_delete_embeddings.assert_not_awaited()


# ---------------------------------------------------------------------------
# on_recovery_exhausted: stale recovery gave up on a record
# ---------------------------------------------------------------------------


class TestRecoveryExhausted:
    """The record ends, and the copies parked behind it are moved on rather than stranded."""

    @staticmethod
    def _stuck_handler(record: dict | None) -> tuple:
        handler = _make_handler()
        graph = handler.event_processor.graph_provider
        graph.get_document = AsyncMock(return_value=record)
        graph.update_node = AsyncMock(return_value=True)
        graph.write_attempt_start = attempt_start_via(graph)
        return handler, graph

    async def test_a_record_that_never_indexed_fails_and_its_next_copy_is_triggered(self) -> None:
        record = {
            "_key": "r1",
            "indexingStatus": ProgressStatus.IN_PROGRESS.value,
            "parsingStatus": ProgressStatus.IN_PROGRESS.value,
            "extractionStatus": ProgressStatus.NOT_STARTED.value,
            "virtualRecordId": "vr-1",
        }
        handler, graph = self._stuck_handler(record)

        with patch.object(handler, "_trigger_next_queued_duplicate", new=AsyncMock()) as trigger:
            await handler.on_recovery_exhausted("r1", resume_enrichment=False)

        written = graph.update_node.await_args.args[2]
        assert written["indexingStatus"] == ProgressStatus.FAILED.value
        assert written["parsingStatus"] == ProgressStatus.FAILED.value
        assert written["reason"] == user_errors.RETRIES_EXHAUSTED
        assert written["processingStartedAt"] is None
        trigger.assert_awaited_once_with("r1", "vr-1", run_md5=None)

    async def test_a_searchable_record_only_fails_its_enrichment_and_releases_its_copies(self) -> None:
        handler, graph = self._stuck_handler({"_key": "r1", "indexingStatus": ProgressStatus.COMPLETED.value})

        with patch.object(handler, "_fail_resumed_enrichment", new=AsyncMock()) as fail_enrichment, \
             patch.object(handler, "_trigger_next_queued_duplicate", new=AsyncMock()) as trigger:
            await handler.on_recovery_exhausted("r1", resume_enrichment=True)

        fail_enrichment.assert_awaited_once_with("r1")
        trigger.assert_not_awaited()
        graph.update_node.assert_not_awaited()

    async def test_a_status_write_that_fails_raises_so_recovery_tries_again(self) -> None:
        handler, graph = self._stuck_handler({"_key": "r1", "indexingStatus": ProgressStatus.IN_PROGRESS.value})
        graph.update_node = AsyncMock(return_value=False)
        graph.write_attempt_start = attempt_start_via(graph)

        with patch.object(handler, "_trigger_next_queued_duplicate", new=AsyncMock()) as trigger, \
             pytest.raises(IndexingError):
            await handler.on_recovery_exhausted("r1", resume_enrichment=False)

        trigger.assert_not_awaited()

    async def test_a_record_that_is_gone_is_left_alone(self) -> None:
        handler, graph = self._stuck_handler(None)

        with patch.object(handler, "_trigger_next_queued_duplicate", new=AsyncMock()) as trigger:
            await handler.on_recovery_exhausted("r1", resume_enrichment=False)

        graph.update_node.assert_not_awaited()
        trigger.assert_not_awaited()


def _refused(too_large: bool) -> Exception:
    from app.exceptions.storage_exceptions import StorageRequestRejectedError

    refusal = StorageRequestRejectedError(
        "Failed to upload record: the storage service refused it (HTTP 400): "
        "This file is larger than the 30 MB limit", 400, too_large=too_large,
    )
    try:
        raise IndexingError("Failed to save record to storage") from refusal
    except IndexingError as wrapped:
        return wrapped


class TestRejectedTooLargeCounter:
    """pipeshub_record_storage_rejected_too_large_total counts records, not attempts or look-alikes."""

    async def _fail(
        self, error: Exception, *, final: bool, counter_error: Exception | None = None
    ) -> tuple[MagicMock, dict | None]:
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {"_key": "r1", "virtualRecordId": "vr1",
                  "indexingStatus": ProgressStatus.NOT_STARTED.value, "mimeType": "application/pdf"}
        gp.get_document = AsyncMock(return_value=record)
        gp.update_node = AsyncMock(return_value=True)
        gp.write_attempt_start = attempt_start_via(gp)
        handler._trigger_next_queued_duplicate = AsyncMock()
        pipeline = handler.event_processor.processor.indexing_pipeline
        pipeline.bulk_delete_embeddings = AsyncMock()
        pipeline.delete_points_for_virtual_record = AsyncMock()
        handler.event_processor.on_event = lambda _event: _failing_async_gen(error)
        payload = {"recordId": "r1", "virtualRecordId": "vr1", "orgId": "org-1",
                   "mimeType": "application/pdf", "extension": "pdf", "is_final_failure": final}
        kind = MessageErrorType.TERMINAL if final else MessageErrorType.TRANSIENT
        with patch.object(record_module, "generate_jwt", new_callable=AsyncMock, return_value="token"), \
             patch.object(record_module, "make_api_call", new_callable=AsyncMock, return_value={"data": b"%PDF"}), \
             patch.object(record_module.MessageErrorClassifier, "classify_by_exception", return_value=kind), \
             event_calls("record.storage.rejected_too_large", "status", to=MagicMock(side_effect=counter_error)) as counter:
            handler.config_service.get_config = AsyncMock(
                return_value={"connectors": {"endpoint": "http://localhost:8088"}}
            )
            with pytest.raises(Exception):  # noqa: B017 - unknown errors are re-raised wrapped
                await _collect_events(handler, EventTypes.REINDEX_RECORD.value, payload)
        updates = gp.update_node.call_args.args[2] if gp.update_node.await_count else None
        return counter, updates

    @pytest.mark.asyncio
    async def test_final_failure_refused_as_too_large_counts_once(self) -> None:
        counter, updates = await self._fail(_refused(too_large=True), final=True)
        counter.assert_called_once_with(400)
        assert updates["reason"] == user_errors.stored_content_too_large("30 MB")

    @pytest.mark.asyncio
    async def test_attempt_that_will_be_retried_is_not_counted(self) -> None:
        counter, _ = await self._fail(_refused(too_large=True), final=False)
        counter.assert_not_called()

    @pytest.mark.asyncio
    async def test_refusal_for_another_reason_is_not_counted(self) -> None:
        counter, _ = await self._fail(_refused(too_large=False), final=True)
        counter.assert_not_called()

    @pytest.mark.asyncio
    async def test_out_of_memory_reads_too_large_but_is_not_counted(self) -> None:
        counter, updates = await self._fail(MemoryError(), final=True)
        counter.assert_not_called()
        assert updates["reason"] == user_errors.FILE_TOO_LARGE

    @pytest.mark.asyncio
    async def test_a_failing_counter_still_marks_the_record_failed(self) -> None:
        counter, updates = await self._fail(
            _refused(too_large=True), final=True, counter_error=ValueError("metrics broken")
        )
        counter.assert_called_once_with(400)
        assert updates["indexingStatus"] == ProgressStatus.FAILED.value
        assert updates["reason"] == user_errors.stored_content_too_large("30 MB")


GIVE_UP_REASON = backstop_give_up_reason(SameBytesSkipPending("r1: x"), 11, 10)


class TestMembershipRepairAfterAGiveUp:
    """A same-bytes update handed back until the consumer's backstop never applied its membership sync."""

    RECORD = {
        "_key": "r1", "orgId": "org-1", "virtualRecordId": "vr1", "connectorId": "conn-1", "contentRev": "rev-1",
        "indexingStatus": ProgressStatus.COMPLETED.value, "extractionStatus": ProgressStatus.COMPLETED.value,
    }

    @classmethod
    def _handler(cls) -> RecordEventHandler:
        handler = _make_handler()
        handler.event_processor.graph_provider.get_document = AsyncMock(return_value=dict(cls.RECORD))
        handler.event_processor.graph_provider.update_node = AsyncMock(return_value=True)
        handler.event_processor.graph_provider.update_node_fields_if_match = AsyncMock(return_value=True)
        handler.producer = MagicMock()
        handler.producer.send_event = AsyncMock(return_value=True)
        return handler

    @pytest.mark.asyncio
    async def test_it_marks_a_reason_marks_the_scope_stale_and_queues_a_sync(self) -> None:
        handler = self._handler()
        message = StreamMessage(eventType=EventTypes.UPDATE_RECORD.value, payload={"recordId": "r1", "orgId": "org-1"})

        with patch.object(record_module, "mark_scope_stale", new_callable=AsyncMock) as stale:
            await handler.on_message_abandoned(message, reason=GIVE_UP_REASON, attempts=11)

        handler.event_processor.graph_provider.update_node_fields_if_match.assert_awaited_once_with(
            "r1", CollectionNames.RECORDS.value, {"reason": record_module.MEMBERSHIP_SYNC_PENDING},
            {"contentRev": "rev-1", "reason": None},
        )
        stale.assert_awaited_once()
        assert stale.await_args.args[2] == "vr1"
        handler.producer.send_event.assert_awaited_once()
        sent = handler.producer.send_event.await_args.kwargs
        assert sent["event_type"] == EventTypes.SYNC_VECTOR_MEMBERSHIP.value
        assert sent["payload"]["virtualRecordId"] == "vr1" and sent["payload"]["pendingReasonRecordId"] == "r1"
        assert sent["payload"]["priorReason"] is None

    @pytest.mark.asyncio
    async def test_the_reason_the_record_had_is_carried_and_put_back(self) -> None:
        handler = self._handler()
        had = {**self.RECORD, "reason": "Classification skipped: no model"}
        handler.event_processor.graph_provider.get_document = AsyncMock(return_value=had)
        message = StreamMessage(eventType=EventTypes.UPDATE_RECORD.value, payload={"recordId": "r1", "orgId": "org-1"})
        with patch.object(record_module, "mark_scope_stale", new_callable=AsyncMock):
            await handler.on_message_abandoned(message, reason=GIVE_UP_REASON, attempts=11)
        payload = handler.producer.send_event.await_args.kwargs["payload"]
        assert payload["priorReason"] == "Classification skipped: no model"

        handler.event_processor.sync_vector_membership = AsyncMock()
        handler.event_processor.graph_provider.get_document = AsyncMock(
            return_value={**self.RECORD, "reason": record_module.MEMBERSHIP_SYNC_PENDING}
        )
        await _collect_events(handler, EventTypes.SYNC_VECTOR_MEMBERSHIP.value, payload)

        handler.event_processor.graph_provider.update_node_fields_if_match.assert_awaited_with(
            "r1", CollectionNames.RECORDS.value, {"reason": "Classification skipped: no model"},
            {"contentRev": "rev-1", "reason": record_module.MEMBERSHIP_SYNC_PENDING},
        )

    @pytest.mark.asyncio
    async def test_a_second_request_neither_overwrites_nor_claims_the_original_reason(self) -> None:
        """Another give-up finds the pending reason already set: it queues a sync, but that sync carries no reason to
        clear, so it cannot erase what the first request will restore."""
        handler = self._handler()
        handler.event_processor.graph_provider.get_document = AsyncMock(
            return_value={**self.RECORD, "reason": record_module.MEMBERSHIP_SYNC_PENDING}
        )
        message = StreamMessage(eventType=EventTypes.UPDATE_RECORD.value, payload={"recordId": "r1", "orgId": "org-1"})

        with patch.object(record_module, "mark_scope_stale", new_callable=AsyncMock):
            await handler.on_message_abandoned(message, reason=GIVE_UP_REASON, attempts=11)

        handler.event_processor.graph_provider.update_node_fields_if_match.assert_not_awaited()
        payload = handler.producer.send_event.await_args.kwargs["payload"]
        assert "pendingReasonRecordId" not in payload and "priorReason" not in payload

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure", ["send_raises", "no_producer"])
    async def test_a_sync_that_could_not_be_queued_gives_the_reason_back(self, failure: str) -> None:
        handler = self._handler()
        had = {**self.RECORD, "reason": "Classification skipped: no model"}
        handler.event_processor.graph_provider.get_document = AsyncMock(return_value=had)
        if failure == "send_raises":
            handler.producer.send_event = AsyncMock(side_effect=ConnectionError("broker down"))
        else:
            handler.producer = None
        message = StreamMessage(eventType=EventTypes.UPDATE_RECORD.value, payload={"recordId": "r1", "orgId": "org-1"})

        with patch.object(record_module, "mark_scope_stale", new_callable=AsyncMock):
            await handler.on_message_abandoned(message, reason=GIVE_UP_REASON, attempts=11)

        calls = handler.event_processor.graph_provider.update_node_fields_if_match.await_args_list
        assert [c.args[2] for c in calls] == [
            {"reason": record_module.MEMBERSHIP_SYNC_PENDING}, {"reason": "Classification skipped: no model"},
        ]
        assert calls[1].args[3] == {"contentRev": "rev-1", "reason": record_module.MEMBERSHIP_SYNC_PENDING}

        # A later give-up can mark it again, carrying the reason the record had.
        handler.producer = MagicMock()
        handler.producer.send_event = AsyncMock(return_value=True)
        with patch.object(record_module, "mark_scope_stale", new_callable=AsyncMock):
            await handler.on_message_abandoned(message, reason=GIVE_UP_REASON, attempts=11)
        assert handler.producer.send_event.await_args.kwargs["payload"]["priorReason"] == "Classification skipped: no model"

    @pytest.mark.asyncio
    async def test_a_refused_mark_leaves_the_sync_without_a_reason_to_clear(self) -> None:
        handler = self._handler()
        handler.event_processor.graph_provider.update_node_fields_if_match = AsyncMock(return_value=False)
        message = StreamMessage(eventType=EventTypes.UPDATE_RECORD.value, payload={"recordId": "r1", "orgId": "org-1"})

        with patch.object(record_module, "mark_scope_stale", new_callable=AsyncMock):
            await handler.on_message_abandoned(message, reason=GIVE_UP_REASON, attempts=11)

        assert "pendingReasonRecordId" not in handler.producer.send_event.await_args.kwargs["payload"]

    @pytest.mark.asyncio
    async def test_a_give_up_of_anything_else_queues_nothing(self) -> None:
        """An update that was handed back for another reason (a download slot that never freed) never reached the
        skip: its record is not repaired and keeps whatever reason it showed."""
        handler = self._handler()
        message = StreamMessage(eventType=EventTypes.UPDATE_RECORD.value, payload={"recordId": "r1", "orgId": "org-1"})

        await handler.on_message_abandoned(message, reason="handed back 11 times without being admitted", attempts=11)

        handler.producer.send_event.assert_not_awaited()
        handler.event_processor.graph_provider.update_node_fields_if_match.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_the_queued_sync_applies_the_membership_and_clears_the_reason(self) -> None:
        handler = self._handler()
        handler.event_processor.sync_vector_membership = AsyncMock()
        handler.event_processor.graph_provider.get_document = AsyncMock(
            return_value={**self.RECORD, "reason": record_module.MEMBERSHIP_SYNC_PENDING}
        )
        payload = {"virtualRecordId": "vr1", "orgId": "org-1", "pendingReasonRecordId": "r1"}

        await _collect_events(handler, EventTypes.SYNC_VECTOR_MEMBERSHIP.value, payload)

        handler.event_processor.sync_vector_membership.assert_awaited_once_with("vr1")
        handler.event_processor.graph_provider.update_node_fields_if_match.assert_awaited_once_with(
            "r1", CollectionNames.RECORDS.value, {"reason": None},
            {"contentRev": "rev-1", "reason": record_module.MEMBERSHIP_SYNC_PENDING},
        )

    @pytest.mark.asyncio
    async def test_an_unrelated_reason_is_not_cleared(self) -> None:
        handler = self._handler()
        handler.event_processor.sync_vector_membership = AsyncMock()
        handler.event_processor.graph_provider.get_document = AsyncMock(return_value={**self.RECORD, "reason": "other"})

        await _collect_events(
            handler, EventTypes.SYNC_VECTOR_MEMBERSHIP.value, {"virtualRecordId": "vr1", "pendingReasonRecordId": "r1"}
        )

        handler.event_processor.graph_provider.update_node_fields_if_match.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_abandoned_reindex_of_a_completed_record_queues_nothing(self) -> None:
        handler = self._handler()
        message = StreamMessage(eventType=EventTypes.REINDEX_RECORD.value, payload={"recordId": "r1"})

        await handler.on_message_abandoned(message, reason="x", attempts=3)

        handler.producer.send_event.assert_not_awaited()
        handler.event_processor.graph_provider.update_node_fields_if_match.assert_not_awaited()


class TestAParseSlotWaitIsHandedBack:
    """A parse that waited out its slot is queue time: it reaches the consumer as itself and is never written FAILED.

    The consumer hands a message back only for a bare ``RequeueWithoutAttempt``; on the last counted delivery
    (``is_final_failure``) anything else is written FAILED and its queued duplicates are failed with it.
    """

    @staticmethod
    def _handler_for_last_delivery() -> RecordEventHandler:
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        record = {
            "_key": "r1",
            "virtualRecordId": "vr1",
            "indexingStatus": ProgressStatus.NOT_STARTED.value,
            "mimeType": "application/pdf",
        }
        gp.get_document = AsyncMock(return_value=record)
        gp.update_node = AsyncMock(return_value=True)
        gp.write_attempt_start = attempt_start_via(gp)
        gp.update_queued_duplicates_status = AsyncMock(return_value=0)
        handler._trigger_next_queued_duplicate = AsyncMock()
        handler._propagate_primary_failure_to_queued_duplicates = AsyncMock()

        def timed_out(event_data: object) -> AsyncIterator[PipelineEvent]:
            return _failing_async_gen(ParseAdmissionTimeout("parsing", 30.0))

        handler.event_processor.on_event = timed_out
        return handler

    @staticmethod
    def _assert_handed_back(handler: RecordEventHandler, raised: pytest.ExceptionInfo) -> None:
        assert type(raised.value) is ParseAdmissionTimeout
        gp = handler.event_processor.graph_provider
        written = [c.args[2] for c in gp.update_node.call_args_list if len(c.args) > 2 and isinstance(c.args[2], dict)]
        assert all(w.get("indexingStatus") != ProgressStatus.FAILED.value for w in written)
        handler._propagate_primary_failure_to_queued_duplicates.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_from_a_file_streamed_by_its_connector(self) -> None:
        handler = self._handler_for_last_delivery()
        payload = {
            "recordId": "r1", "virtualRecordId": "vr1", "orgId": "org-1",
            "mimeType": "application/pdf", "extension": "pdf", "is_final_failure": True,
        }
        with patch("app.services.messaging.kafka.handlers.record.generate_jwt", new_callable=AsyncMock) as mock_jwt, \
             patch("app.services.messaging.kafka.handlers.record.make_api_call", new_callable=AsyncMock) as mock_api:
            mock_jwt.return_value = "token"
            mock_api.return_value = {"data": b"%PDF-1.7"}
            handler.config_service.get_config = AsyncMock(
                return_value={"connectors": {"endpoint": "http://localhost:8088"}}
            )
            with pytest.raises(Exception) as raised:
                await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)
        self._assert_handed_back(handler, raised)

    @pytest.mark.asyncio
    async def test_from_a_file_behind_a_signed_url(self) -> None:
        handler = self._handler_for_last_delivery()
        payload = {
            "recordId": "r1", "virtualRecordId": "vr1", "orgId": "org-1", "mimeType": "application/pdf",
            "extension": "pdf", "signedUrl": "https://example.com/file.pdf", "is_final_failure": True,
        }
        with patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock) as mock_dl:
            mock_dl.return_value = b"%PDF-1.7"
            with pytest.raises(Exception) as raised:
                await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)
        self._assert_handed_back(handler, raised)


class TestReleaseTriggers:
    """The index-end release reconciles only when something was promoted or a flag is set; no copy event does."""

    @staticmethod
    def _handler(record: dict, promoted: int) -> tuple:
        handler = _make_handler()
        gp = handler.event_processor.graph_provider
        gp.get_document = AsyncMock(return_value=record)
        gp.update_queued_duplicates_status = AsyncMock(return_value=promoted)
        gp.get_records_by_virtual_record_id = AsyncMock(return_value=["r1", "copy"])
        handler._reconcile_pending_duplicates = AsyncMock()
        handler.request_code_edge_builds_for_copies = AsyncMock()
        return handler, gp

    @pytest.mark.asyncio
    @pytest.mark.parametrize("extra", [{}, {"classifyOwed": True, "extractionStatus": "NOT_STARTED"}], ids=["twin", "owing-copy"])
    async def test_nothing_promoted_and_no_flag_reconciles_nothing(self, extra: dict) -> None:
        record = {"orgId": "org-1", "_key": "r1", "indexingStatus": "COMPLETED", "virtualRecordId": "vr1", **extra}
        handler, gp = self._handler(record, promoted=0)

        await handler._release_queued_copies("r1")

        handler._reconcile_pending_duplicates.assert_not_awaited()
        gp.get_records_by_virtual_record_id.assert_not_awaited()  # `_has_copies` belongs to the classify end only

    @pytest.mark.asyncio
    async def test_a_finished_record_without_an_organization_releases_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """No store finds a waiting copy of such a record, so its copy is not read and no guard, which needs an organization, is taken."""
        record = {"_key": "r1", "indexingStatus": "COMPLETED", "virtualRecordId": "vr1", "md5Checksum": "abc", "mimeType": "application/pdf"}
        handler, gp = self._handler(record, promoted=1)
        gp.find_next_queued_duplicate = AsyncMock(return_value=None)
        guard = MagicMock()
        monkeypatch.setattr(duplicates, "guard_virtual_record", guard)

        payload = {"recordId": "r1", "virtualRecordId": "vr1", "mimeType": "application/pdf", "extension": "pdf"}
        events = await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)

        assert [event.event for event in events] == ["parsing_complete", "indexing_complete"]
        gp.find_next_queued_duplicate.assert_awaited_once()
        guard.assert_not_called()
        gp.update_queued_duplicates_status.assert_not_awaited()
        handler._reconcile_pending_duplicates.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_promotion_or_a_standing_flag_reconciles_once(self) -> None:
        record = {"orgId": "org-1", "_key": "r1", "indexingStatus": "COMPLETED", "virtualRecordId": "vr1"}
        handler, _ = self._handler(record, promoted=2)
        await handler._release_queued_copies("r1")
        handler._reconcile_pending_duplicates.assert_awaited_once_with("r1", "vr1")

        handler, _ = self._handler({**record, DUPLICATE_RECONCILE_PENDING_FIELD: True}, promoted=0)
        await handler._release_queued_copies("r1")
        handler._reconcile_pending_duplicates.assert_awaited_once_with("r1", "vr1")


class TestAStatusOfARunWhoseRecordLeftItsCopy:
    """A record taken off its copy waits for a new one: what the run of the old copy ends with is not its status."""

    @staticmethod
    def _record(**fields: Any) -> dict[str, Any]:  # noqa: ANN401
        return {"_key": "r1", "orgId": "org-1", "virtualRecordId": "old", "indexingStatus": "IN_PROGRESS", "mimeType": "application/pdf",
                "origin": "CONNECTOR", "connectorId": "c1", **fields}

    DROPPED = {"virtualRecordId": "new", "hasIndexedCopy": False, "indexingStatus": "AUTO_INDEX_OFF"}

    @classmethod
    def _stored(cls, handler: RecordEventHandler, **fields: Any) -> dict[str, Any]:  # noqa: ANN401
        """The handler's graph holds this one record; its conditional writes check it as the providers do."""
        doc = cls._record(**fields)
        gp = handler.event_processor.graph_provider

        async def write_if(_key: str, _collection: str, updates: dict, conditions: list[Cond], *_: Any) -> bool:  # noqa: ANN401
            if not all(holds(cond, doc) for cond in conditions):
                return False
            doc.update(updates)
            return True

        async def write_if_match(_key: str, _collection: str, updates: dict, expected: dict, *_: Any) -> bool:  # noqa: ANN401
            if any(doc.get(name) != value for name, value in expected.items()):
                return False
            doc.update(updates)
            return True

        async def write(_key: str, _collection: str, updates: dict, *_: Any) -> bool:  # noqa: ANN401
            doc.update(updates)
            return True

        gp.get_document = AsyncMock(side_effect=lambda *_a, **_k: dict(doc))
        gp.update_node, gp.update_node_fields_if, gp.update_node_fields_if_match = write, write_if, write_if_match
        return doc

    @staticmethod
    async def _fail(handler: RecordEventHandler) -> dict | None:
        run_copy.begin("r1", {"virtualRecordId": "old"})
        try:
            return await handler._RecordEventHandler__update_document_status(
                record_id="r1", indexing_status="FAILED", extraction_status="FAILED", completion_seen=(None,))
        finally:
            run_copy.end()

    async def test_failed_is_written_on_the_copy_of_the_run(self) -> None:
        handler = _make_handler()
        doc = self._stored(handler)
        assert await self._fail(handler) is not None
        assert doc["indexingStatus"] == "FAILED"

    async def test_a_record_waiting_for_a_new_copy_is_handed_back(self) -> None:
        handler = _make_handler()
        doc = self._stored(handler, **self.DROPPED)
        with pytest.raises(run_copy.RecordLeftCopy):
            await self._fail(handler)
        assert doc["indexingStatus"] == "AUTO_INDEX_OFF"

    async def test_a_record_dropped_between_the_read_and_the_write_is_handed_back(self) -> None:
        handler = _make_handler()
        doc = self._stored(handler)
        gp = handler.event_processor.graph_provider
        write_if = gp.update_node_fields_if

        async def dropped_first(*args: Any) -> bool:  # noqa: ANN401
            doc.update(self.DROPPED)
            return await write_if(*args)

        gp.update_node_fields_if = dropped_first
        with pytest.raises(run_copy.RecordLeftCopy):
            await self._fail(handler)
        assert doc["indexingStatus"] == "AUTO_INDEX_OFF"

    async def test_a_record_a_newer_run_moved_and_indexed_is_left_alone(self) -> None:
        handler = _make_handler()
        doc = self._stored(handler, virtualRecordId="newer", hasIndexedCopy=True, indexingStatus="COMPLETED")
        assert await self._fail(handler) is None
        assert doc["indexingStatus"] == "COMPLETED"

    @pytest.mark.parametrize("final", [True, False])
    async def test_a_download_that_fails_after_the_drop_neither_fails_nor_queues_the_record(self, final: bool) -> None:
        """The whole delivery: a terminal error becomes a hand-back, a transient one is retried, and the switched-off record stays off."""
        handler = _make_handler()
        doc = self._stored(handler, origin="UPLOAD", connectorId=None)
        error = DocumentProcessingError("download failed") if final else ConnectionError("reset")

        async def dropped_during_the_download(*_a: Any, **_k: Any) -> None:  # noqa: ANN401
            doc.update(self.DROPPED)
            raise error

        handler.config_service.get_config = AsyncMock(return_value={"connectors": {"endpoint": "http://localhost:8088"}})
        payload = {"recordId": "r1", "virtualRecordId": "old", "orgId": "org-1", "mimeType": "application/pdf", "extension": "pdf",
                   "is_final_failure": final}
        with patch("app.services.messaging.kafka.handlers.record.generate_jwt", AsyncMock(return_value="token")), \
                patch("app.services.messaging.kafka.handlers.record.make_api_call", dropped_during_the_download), \
                pytest.raises(run_copy.RecordLeftCopy if final else Exception, match=None if final else "reset"):
            await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)
        assert (doc["indexingStatus"], doc["virtualRecordId"]) == ("AUTO_INDEX_OFF", "new")

    async def test_a_rate_limit_after_the_drop_does_not_queue_the_record(self) -> None:
        handler = _make_handler()
        doc = self._stored(handler, **self.DROPPED)
        run_copy.begin("r1", {"virtualRecordId": "old"})
        try:
            with pytest.raises(run_copy.RecordLeftCopy):
                await handler._defer_for_rate_limit(30.0, record_id="r1", record=self._record(), source="Notion")
        finally:
            run_copy.end()
        assert doc["indexingStatus"] == "AUTO_INDEX_OFF"

    async def _end_run(self, handler: RecordEventHandler, read: dict[str, Any], *, defer: bool) -> object:
        """A run that read the record as ``read`` ends it: a rate limit, or its last failure."""
        run_copy.begin("r1", read)
        try:
            if defer:
                return await handler._defer_for_rate_limit(30.0, record_id="r1", record=read, source="Notion")
            return await handler._RecordEventHandler__update_document_status(
                record_id="r1", indexing_status="FAILED", extraction_status="FAILED", completion_seen=(None,))
        finally:
            run_copy.end()

    @pytest.mark.parametrize("defer", [True, False])
    @pytest.mark.parametrize("late", [True, False])
    async def test_a_record_switched_off_on_the_same_copy_stays_off(self, defer: bool, late: bool) -> None:
        """``late``: switched off between the handler's last read and its write."""
        handler = _make_handler()
        doc = self._stored(handler, indexingStatus="QUEUED")
        read = dict(doc)
        gp = handler.event_processor.graph_provider
        off = {"indexingStatus": "AUTO_INDEX_OFF", "reason": INDEXING_STOPPED}
        if late:
            for name in ("update_node_fields_if", "update_node_fields_if_match"):
                async def off_first(*args: Any, _write: Any = getattr(gp, name)) -> bool:  # noqa: ANN401
                    doc.update(off)
                    return await _write(*args)
                setattr(gp, name, off_first)
        else:
            doc.update(off)
        assert await self._end_run(handler, read, defer=defer) is None
        assert (doc["indexingStatus"], doc["reason"]) == ("AUTO_INDEX_OFF", INDEXING_STOPPED)

    @pytest.mark.parametrize(("defer", "ends"), [(True, "QUEUED"), (False, "FAILED")])
    async def test_a_run_asked_for_on_a_switched_off_record_ends_it(self, defer: bool, ends: str) -> None:
        handler = _make_handler()
        doc = self._stored(handler, indexingStatus="AUTO_INDEX_OFF")
        assert await self._end_run(handler, dict(doc), defer=defer) is not None
        assert doc["indexingStatus"] == ends

    async def test_a_run_from_a_switched_off_record_does_not_end_one_switched_off_after_it_started(self) -> None:
        handler = _make_handler()
        doc = self._stored(handler, indexingStatus="AUTO_INDEX_OFF")
        run_copy.begin("r1", doc)
        run_copy.status_stored("r1")  # the attempt start
        try:
            assert await handler._RecordEventHandler__update_document_status(
                record_id="r1", indexing_status="FAILED", extraction_status="FAILED") is None
        finally:
            run_copy.end()
        assert doc["indexingStatus"] == "AUTO_INDEX_OFF"

    async def test_the_last_failure_of_a_switched_off_record_gives_its_queued_copies_their_turn(self) -> None:
        handler = _make_handler()
        doc = self._stored(handler, origin="UPLOAD", connectorId=None, indexingStatus="QUEUED")
        handler._trigger_next_queued_duplicate = AsyncMock()

        async def off_during_the_download(*_a: Any, **_k: Any) -> None:  # noqa: ANN401
            doc.update(indexingStatus="AUTO_INDEX_OFF")
            raise DocumentProcessingError("download failed")

        handler.config_service.get_config = AsyncMock(return_value={"connectors": {"endpoint": "http://localhost:8088"}})
        payload = {"recordId": "r1", "virtualRecordId": "old", "orgId": "org-1", "mimeType": "application/pdf", "extension": "pdf",
                   "is_final_failure": True}
        with patch("app.services.messaging.kafka.handlers.record.generate_jwt", AsyncMock(return_value="token")), \
                patch("app.services.messaging.kafka.handlers.record.make_api_call", off_during_the_download), \
                pytest.raises(DocumentProcessingError):
            await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)
        assert doc["indexingStatus"] == "AUTO_INDEX_OFF"
        handler._trigger_next_queued_duplicate.assert_awaited_once()


class TestAHandOverNamesTheContentItSpeaksFor:
    """The record's checksum can become the one of newer content at any time; files that wait for that content are not given this result."""

    @staticmethod
    def _failing(record: dict[str, Any], error: Exception, *, hashed: str | None) -> tuple[RecordEventHandler, Any]:
        """The run of ``record`` fails, and a save stores the checksum of newer content before the FAILED write reads the record."""
        handler = _make_handler()
        graph = handler.event_processor.graph_provider
        stored = dict(record)
        graph.get_document = AsyncMock(side_effect=lambda *_a, **_k: dict(stored))
        graph.update_node = AsyncMock(return_value=True)
        graph.write_attempt_start = attempt_start_via(graph)
        graph.update_queued_duplicates_status = AsyncMock(return_value=0)
        graph.find_next_queued_duplicate = AsyncMock(side_effect=ConnectionError("graph restarting"))

        async def run(_event: object) -> AsyncIterator[Any]:
            if hashed is not None:
                note_run_checksum("r1", hashed)
            stored["md5Checksum"] = "of-newer-content"
            raise error
            yield

        handler.event_processor.on_event = run
        return handler, graph

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("hashed", "sweep_after_s", "named"), [
        ("of-the-run", "3600", "of-the-run"), ("of-the-run", "0", "of-the-run"), (None, "3600", None), (None, "0", "when-it-was-read"),
    ])
    @pytest.mark.parametrize("error", [DocumentProcessingError("unreadable"), TimeoutError("model down")], ids=["fails-them-all", "next-cannot-be-sent"])
    async def test_a_failed_run_speaks_for_what_it_read(
        self, monkeypatch: pytest.MonkeyPatch, error: Exception, hashed: str | None, sweep_after_s: str, named: str | None,
    ) -> None:
        monkeypatch.setenv("STRANDED_RECORD_REPUBLISH_AFTER_SECONDS", sweep_after_s)
        handler, graph = self._failing(
            {"_key": "r1", "orgId": "org-1", "virtualRecordId": "vr1", "indexingStatus": ProgressStatus.NOT_STARTED.value, "mimeType": "text/plain",
             "md5Checksum": "when-it-was-read"}, error, hashed=hashed)
        with (
            patch("app.services.messaging.kafka.handlers.record.generate_jwt", AsyncMock(return_value="t")),
            patch("app.services.messaging.kafka.handlers.record.make_api_call", AsyncMock(return_value={"data": b"text"})),
            pytest.raises(Exception, match=str(error)),
        ):
            handler.config_service.get_config = AsyncMock(return_value={"connectors": {"endpoint": "http://localhost:8088"}})
            await _collect_events(handler, EventTypes.NEW_RECORD.value, {
                "recordId": "r1", "virtualRecordId": "vr1", "orgId": "org-1", "mimeType": "text/plain", "extension": "txt", "is_final_failure": True})
        assert [c.kwargs["run_md5"] for c in graph.update_queued_duplicates_status.await_args_list] == [named]

    @pytest.mark.asyncio
    async def test_the_other_callers_name_the_checksum_of_the_record_they_hold(self) -> None:
        handler = _make_handler()
        held = {"_key": "r1", "orgId": "org-1", "virtualRecordId": "v1", "md5Checksum": "held"}
        graph = handler.event_processor.graph_provider
        graph.update_node = AsyncMock(return_value=True)
        graph.write_attempt_start = attempt_start_via(graph)
        for status in (ProgressStatus.FAILED, ProgressStatus.ENABLE_MULTIMODAL_MODELS):
            graph.get_document = AsyncMock(return_value={**held, "indexingStatus": status.value})
            with patch.object(handler, "_trigger_next_queued_duplicate", new=AsyncMock()) as trigger:
                await handler._release_queued_copies("r1")
            assert trigger.await_args.kwargs["run_md5"] == "held", status
        with patch.object(handler, "_trigger_next_queued_duplicate", new=AsyncMock()) as trigger:
            await handler._send_waiting_copies("r1", "v1", "held")
            await handler._skip_auto_index_off("r1", held)
            graph.get_document = AsyncMock(return_value={**held, "indexingStatus": ProgressStatus.IN_PROGRESS.value})
            await handler.on_recovery_exhausted("r1", resume_enrichment=False)
        assert [c.kwargs["run_md5"] for c in trigger.await_args_list] == ["held"] * 3

    @pytest.mark.parametrize("name", ["_trigger_next_queued_duplicate", "_propagate_primary_failure_to_queued_duplicates"])
    @pytest.mark.asyncio
    async def test_a_caller_that_forgets_it_is_refused(self, name: str) -> None:
        with pytest.raises(TypeError, match="run_md5"):
            await getattr(_make_handler(), name)(*["r1", "v1", None][:2 if name.startswith("_trigger") else 3])
