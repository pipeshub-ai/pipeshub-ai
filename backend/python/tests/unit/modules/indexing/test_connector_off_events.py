"""The connector-off rule shared by the record handler and the read-time filter.

The filter may only settle an event whose whole effect in the handler is the
skip for a turned-off or removed connector. The parity tests below run the
real handler on the same records and check it does exactly what the filter
would have done instead, so the two cannot drift apart unnoticed.
"""
from __future__ import annotations

import logging
from collections import Counter
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import EventTypes, OriginTypes, ProgressStatus
from app.core import org_context
from app.modules.indexing.connector_off_events import (
    ConnectorState,
    GraphConnectorOffFilter,
    ReadTimeOutcome,
    RecordHeldForDelete,
    SameBytesSkipPending,
    auto_indexing_turned_off,
    clears_embeddings_first,
    connector_off_updates,
    connector_state,
    read_time_outcome,
)
from app.services.messaging.config import IndexingEvent, StreamMessage
from app.services.messaging.connector_off import (
    ConnectorOffResult,
    settle_connector_off,
)
from app.services.messaging.kafka.handlers import record as record_module
from app.services.messaging.kafka.handlers.record import RecordEventHandler
from app.utils.user_errors import CONNECTOR_OFF, INDEXING_STOPPED
from tests.support.fake_connector_graph import FakeConnectorGraph

NEW = EventTypes.NEW_RECORD.value
UPDATE = EventTypes.UPDATE_RECORD.value
REINDEX = EventTypes.REINDEX_RECORD.value
DELETE = EventTypes.DELETE_RECORD.value


def _payload(record_id: str = "r1", connector_id: str = "conn-off", **extra: object) -> dict:
    return {
        "recordId": record_id,
        "connectorId": connector_id,
        "orgId": "org-1",
        "extension": "txt",
        "mimeType": "text/plain",
        "virtualRecordId": f"vr-{record_id}",
        **extra,
    }


def _message(event_type: str = NEW, **payload: object) -> StreamMessage:
    return StreamMessage(eventType=event_type, payload=_payload(**payload))


def _states(**states: ConnectorState):  # noqa: ANN202
    return lambda connector_id: states.get(connector_id, ConnectorState.UNKNOWN)


def _record(**fields: object) -> dict:
    return {
        "id": "r1",
        "_key": "r1",
        "connectorId": "conn-off",
        "origin": OriginTypes.CONNECTOR.value,
        "indexingStatus": ProgressStatus.QUEUED.value,
        "extractionStatus": ProgressStatus.NOT_STARTED.value,
        **fields,
    }


OFF = _states(**{"conn-off": ConnectorState.OFF})
REMOVED = _states(**{"conn-off": ConnectorState.REMOVED})


class TestReadTimeOutcome:
    @pytest.mark.parametrize("event_type", [NEW, UPDATE, REINDEX])
    def test_a_queued_record_of_an_off_connector_is_marked_off(self, event_type: str) -> None:
        # txt is reconciled block by block, so the handler does not delete
        # embeddings first on an update or reindex.
        payload = _payload()

        assert read_time_outcome(event_type, payload, _record(), OFF) is ReadTimeOutcome.SETTLE_CONNECTOR_OFF

    def test_a_queued_record_of_a_removed_connector_is_settled_without_a_write(self) -> None:
        assert read_time_outcome(NEW, _payload(), _record(), REMOVED) is ReadTimeOutcome.SETTLE

    def test_a_record_stopped_by_hand_is_left_to_the_handler(self) -> None:
        stopped = _record(indexingStatus="AUTO_INDEX_OFF", reason=INDEXING_STOPPED)
        assert read_time_outcome(NEW, _payload(), stopped, OFF) is ReadTimeOutcome.PASS

    def test_a_vector_store_rebuild_is_never_settled(self) -> None:
        """The rebuild deliberately re-embeds disabled connectors from blob."""
        payload = _payload(vectorDbOnly=True)

        assert read_time_outcome(REINDEX, payload, _record(), OFF) is ReadTimeOutcome.PASS
        assert read_time_outcome(REINDEX, payload, _record(), REMOVED) is ReadTimeOutcome.PASS

    def test_an_enrichment_resume_is_never_settled(self) -> None:
        """The handler ends the enrichment instead, which releases the record's copies."""
        record = _record(
            indexingStatus=ProgressStatus.COMPLETED.value,
            extractionStatus=ProgressStatus.IN_PROGRESS.value,
        )

        assert read_time_outcome(NEW, _payload(), record, OFF) is ReadTimeOutcome.PASS
        assert read_time_outcome(NEW, _payload(), record, REMOVED) is ReadTimeOutcome.PASS

    @pytest.mark.parametrize("event_type", [DELETE, EventTypes.BULK_DELETE_RECORDS.value, "deleteConnectorEmbeddings"])
    def test_other_event_types_are_never_settled(self, event_type: str) -> None:
        assert read_time_outcome(event_type, _payload(), _record(), OFF) is ReadTimeOutcome.PASS

    @pytest.mark.parametrize("event_type", [UPDATE, REINDEX])
    def test_an_update_that_first_clears_embeddings_is_not_settled(self, event_type: str) -> None:
        payload = _payload(extension="pptx", mimeType="application/vnd.ms-powerpoint")

        assert read_time_outcome(event_type, payload, _record(), OFF) is ReadTimeOutcome.PASS

    def test_an_already_indexed_record_is_not_settled(self) -> None:
        """The handler's finally block promotes its queued copies."""
        record = _record(indexingStatus=ProgressStatus.COMPLETED.value)

        assert read_time_outcome(NEW, _payload(), record, OFF) is ReadTimeOutcome.PASS
        assert read_time_outcome(NEW, _payload(), record, REMOVED) is ReadTimeOutcome.PASS

    @pytest.mark.parametrize(
        "status",
        [ProgressStatus.EMPTY.value, ProgressStatus.ENABLE_MULTIMODAL_MODELS.value],
    )
    def test_a_removed_connectors_record_whose_copies_would_be_released_is_not_settled(self, status: str) -> None:
        assert read_time_outcome(NEW, _payload(), _record(indexingStatus=status), REMOVED) is ReadTimeOutcome.PASS

    @pytest.mark.parametrize(
        "status",
        [ProgressStatus.COMPLETED.value, ProgressStatus.EMPTY.value, ProgressStatus.ENABLE_MULTIMODAL_MODELS.value],
    )
    def test_a_status_another_event_may_still_need_is_not_overwritten(self, status: str) -> None:
        """A COMPLETED record's buffered newRecord releases its queued copies;
        marking it off first would make that newRecord miss the guard."""
        record = _record(indexingStatus=status)

        assert read_time_outcome(UPDATE, _payload(), record, OFF) is ReadTimeOutcome.PASS

    def test_a_record_in_progress_is_left_to_the_delivery_that_may_hold_it(self) -> None:
        record = _record(indexingStatus=ProgressStatus.IN_PROGRESS.value)

        assert read_time_outcome(NEW, _payload(), record, OFF) is ReadTimeOutcome.PASS

    def test_an_upload_is_not_gated_on_any_connector(self) -> None:
        record = _record(origin=OriginTypes.UPLOAD.value)

        assert read_time_outcome(NEW, _payload(), record, OFF) is ReadTimeOutcome.PASS

    def test_a_record_now_on_another_connector_is_judged_by_that_one(self) -> None:
        record = _record(connectorId="conn-on")
        states = _states(**{"conn-off": ConnectorState.OFF, "conn-on": ConnectorState.ACTIVE})

        assert read_time_outcome(NEW, _payload(), record, states) is ReadTimeOutcome.PASS

    def test_an_unknown_connector_state_settles_nothing(self) -> None:
        assert read_time_outcome(NEW, _payload(), _record(), _states()) is ReadTimeOutcome.PASS

    def test_a_trashed_record_is_settled_without_a_write(self) -> None:
        assert read_time_outcome(NEW, _payload(), _record(isDeleted=True), OFF) is ReadTimeOutcome.SETTLE

    def test_a_missing_record_is_settled_only_for_a_removed_connector(self) -> None:
        """A removed connector's records go with it. For one that is only off, a
        record read that silently missed must not drop live work."""
        assert read_time_outcome(NEW, _payload(), None, REMOVED) is ReadTimeOutcome.SETTLE
        assert read_time_outcome(NEW, _payload(), None, OFF) is ReadTimeOutcome.PASS

    def test_the_status_written_keeps_a_completed_extraction_and_mirrors_parsing(self) -> None:
        updates = connector_off_updates(
            _record(
                extractionStatus=ProgressStatus.COMPLETED.value,
                parsingStatus=ProgressStatus.IN_PROGRESS.value,
                processingStartedAt=123,
            )
        )

        assert updates == {
            "indexingStatus": ProgressStatus.AUTO_INDEX_OFF.value,
            "extractionStatus": ProgressStatus.COMPLETED.value,
            "parsingStatus": ProgressStatus.AUTO_INDEX_OFF.value,
            "processingStartedAt": None,
            "reason": CONNECTOR_OFF,
        }


def _handler(graph: FakeConnectorGraph) -> tuple[RecordEventHandler, MagicMock]:
    event_processor = MagicMock()
    event_processor.graph_provider = graph
    event_processor.processor.indexing_pipeline = AsyncMock()
    event_processor.sink_orchestrator = None
    event_processor.stage_ingress = None
    handler = RecordEventHandler(
        logger=logging.getLogger("test"),
        config_service=AsyncMock(),
        event_processor=event_processor,
        producer=AsyncMock(),
    )
    return handler, event_processor


SETTLED_SCENARIOS = [
    pytest.param(NEW, {}, {}, True, id="off-new"),
    pytest.param(UPDATE, {}, {}, True, id="off-reconciled-update"),
    pytest.param(NEW, {}, {"parsingStatus": ProgressStatus.IN_PROGRESS.value,
                            "extractionStatus": ProgressStatus.COMPLETED.value,
                            "processingStartedAt": 5}, True, id="off-mid-parse"),
    pytest.param(NEW, {}, {"indexingStatus": ProgressStatus.FAILED.value}, True, id="off-failed"),
    pytest.param(NEW, {}, {}, False, id="removed-new"),
    pytest.param(REINDEX, {"forceReindex": True}, {"indexingStatus": ProgressStatus.AUTO_INDEX_OFF.value}, False,
                 id="removed-forced-reindex"),
    pytest.param(NEW, {}, {"isDeleted": True}, True, id="off-trashed"),
]


class TestTheHandlerDoesExactlyWhatTheFilterSettles:
    @pytest.mark.parametrize(("event_type", "payload_extra", "record_fields", "connector_on_graph"), SETTLED_SCENARIOS)
    async def test_parity(
        self, event_type: str, payload_extra: dict, record_fields: dict, connector_on_graph: bool
    ) -> None:
        def build() -> FakeConnectorGraph:
            graph = FakeConnectorGraph()
            if connector_on_graph:
                graph.add_connector("conn-off", active=False)
            graph.add_record("r1", "conn-off", **record_fields)
            return graph

        message = _message(event_type, **payload_extra)

        # The filter, on one copy of the graph.
        filtered = build()
        result = await GraphConnectorOffFilter(filtered, logging.getLogger("t"), 15.0).settle([message])

        # The handler, on another.
        handled = build()
        handler, event_processor = _handler(handled)
        events = [e.event async for e in handler.process_event(event_type, dict(message.payload))]

        assert result.settled == frozenset({0})
        assert events == [IndexingEvent.PARSING_COMPLETE, IndexingEvent.INDEXING_COMPLETE]
        assert filtered.records == handled.records
        assert event_processor.processor.indexing_pipeline.mock_calls == []

    async def test_a_record_whose_connector_is_on_is_not_settled_and_the_handler_indexes_it(self) -> None:
        graph = FakeConnectorGraph()
        graph.add_connector("conn-off", active=True)
        graph.add_record("r1", "conn-off")

        result = await GraphConnectorOffFilter(graph, logging.getLogger("t"), 15.0).settle([_message()])

        assert result.settled == frozenset()
        assert graph.batch_updates == []


def _filter(graph: FakeConnectorGraph, clock: list[float] | None = None) -> GraphConnectorOffFilter:
    now = clock if clock is not None else [0.0]
    return GraphConnectorOffFilter(graph, logging.getLogger("t"), 15.0, clock=lambda: now[0])


class TestGraphConnectorOffFilter:
    @pytest.mark.parametrize("active", [False, True])
    async def test_a_connector_being_deleted_is_left_to_the_handler_without_a_write(self, active: bool) -> None:
        """The delete publishes appDisabled after marking the app DELETING, so the app can be off
        too; writing AUTO_INDEX_OFF then would be a write to records the delete is removing. It is
        not settled either: the delete may be put back, and the handler holds the event until then."""
        graph = FakeConnectorGraph()
        graph.add_connector("conn-off", active=active)
        graph.apps["conn-off"]["status"] = "DELETING"
        graph.add_record("r1", "conn-off")
        connector_filter = _filter(graph)

        result = await connector_filter.settle([_message()])

        assert result.settled == frozenset()
        assert graph.batch_updates == []
        assert graph.records["r1"]["indexingStatus"] == ProgressStatus.QUEUED.value
        assert not connector_filter._known_active("conn-off")

    async def test_a_batch_costs_one_connector_read_one_record_read_and_one_write(self) -> None:
        graph = FakeConnectorGraph()
        graph.add_connector("conn-off", active=False)
        graph.add_connector("conn-on", active=True)
        messages = []
        for i in range(50):
            graph.add_record(f"off-{i}", "conn-off")
            messages.append(_message(record_id=f"off-{i}"))
            messages.append(_message(record_id=f"on-{i}", connector_id="conn-on"))

        result = await _filter(graph).settle(messages)

        assert result.settled == frozenset(range(0, 100, 2))
        assert dict(result.by_connector) == {("conn-off", "off"): 50}
        assert graph.calls == {
            "get_nodes_by_field_in:apps": 2,
            "get_nodes_by_field_in:records": 1,
            "update_nodes_fields_if_match:records": 1,
        }
        assert {r["indexingStatus"] for k, r in graph.records.items()} == {ProgressStatus.AUTO_INDEX_OFF.value}

    async def test_a_connector_known_to_be_on_costs_no_graph_call_until_it_is_due_a_refresh(self) -> None:
        graph = FakeConnectorGraph()
        graph.add_connector("conn-on", active=True)
        clock = [0.0]
        connector_filter = _filter(graph, clock)

        await connector_filter.settle([_message(connector_id="conn-on")])
        await connector_filter.settle([_message(connector_id="conn-on")])
        assert graph.calls == {"get_nodes_by_field_in:apps": 1}

        clock[0] = 16.0
        await connector_filter.settle([_message(connector_id="conn-on")])
        assert graph.calls == {"get_nodes_by_field_in:apps": 2}

    async def test_turning_a_connector_back_on_takes_effect_on_the_next_batch(self) -> None:
        """Off is never remembered: a sync started by re-enabling must index."""
        graph = FakeConnectorGraph()
        graph.add_connector("conn-off", active=False)
        graph.add_record("r1", "conn-off")
        graph.add_record("r2", "conn-off")
        connector_filter = _filter(graph)

        first = await connector_filter.settle([_message(record_id="r1")])
        graph.set_active("conn-off", True)
        second = await connector_filter.settle([_message(record_id="r2")])

        assert first.settled == frozenset({0})
        assert second.settled == frozenset()
        assert graph.records["r2"]["indexingStatus"] == ProgressStatus.QUEUED.value

    async def test_a_removed_connector_is_settled_without_any_write(self) -> None:
        graph = FakeConnectorGraph()
        graph.add_record("r1", "conn-gone")

        result = await _filter(graph).settle(
            [_message(record_id="r1", connector_id="conn-gone"), _message(record_id="r-deleted", connector_id="conn-gone")]
        )

        assert result.settled == frozenset({0, 1})
        assert dict(result.by_connector) == {("conn-gone", "removed"): 2}
        assert graph.batch_updates == []
        assert graph.records["r1"]["indexingStatus"] == ProgressStatus.QUEUED.value

    @pytest.mark.parametrize("unreadable", ["apps", "records"])
    async def test_an_unreadable_graph_settles_nothing_and_pauses_the_filter(self, unreadable: str) -> None:
        graph = FakeConnectorGraph()
        graph.add_connector("conn-off", active=False)
        graph.add_record("r1", "conn-off")
        graph.fail_reads.add(unreadable)
        clock = [0.0]
        connector_filter = _filter(graph, clock)

        result = await connector_filter.settle([_message()])
        calls_after_failure = sum(graph.calls.values())
        again = await connector_filter.settle([_message()])

        assert result.settled == again.settled == frozenset()
        assert graph.records["r1"]["indexingStatus"] == ProgressStatus.QUEUED.value
        # Paused: one timeout per pause, not one per batch.
        assert sum(graph.calls.values()) == calls_after_failure

        graph.fail_reads.clear()
        clock[0] = 31.0
        assert (await connector_filter.settle([_message()])).settled == frozenset({0})

    async def test_a_failed_status_write_settles_only_what_needed_no_write(self) -> None:
        graph = FakeConnectorGraph()
        graph.add_connector("conn-off", active=False)
        graph.add_record("r1", "conn-off")
        graph.add_record("r2", "conn-gone")
        graph.fail_writes = True

        result = await _filter(graph).settle(
            [_message(record_id="r1"), _message(record_id="r2", connector_id="conn-gone")]
        )

        assert result.settled == frozenset({1})
        assert graph.records["r1"]["indexingStatus"] == ProgressStatus.QUEUED.value

    async def test_rebuild_and_enrichment_resume_events_of_an_off_connector_are_left_alone(self) -> None:
        graph = FakeConnectorGraph()
        graph.add_connector("conn-off", active=False)
        graph.add_record("rebuilt", "conn-off", indexingStatus=ProgressStatus.COMPLETED.value)
        graph.add_record(
            "resumed",
            "conn-off",
            indexingStatus=ProgressStatus.COMPLETED.value,
            extractionStatus=ProgressStatus.IN_PROGRESS.value,
        )

        result = await _filter(graph).settle([
            _message(REINDEX, record_id="rebuilt", vectorDbOnly=True),
            _message(record_id="resumed"),
        ])

        assert result.settled == frozenset()
        assert graph.batch_updates == []

    async def test_positions_refer_to_the_whole_batch_including_unparseable_entries(self) -> None:
        graph = FakeConnectorGraph()
        graph.add_connector("conn-off", active=False)
        graph.add_record("r1", "conn-off")

        result = await settle_connector_off(_filter(graph), [None, _message(), None], logging.getLogger("t"))

        assert result.settled == frozenset({1})

    async def test_a_filter_that_raises_settles_nothing(self) -> None:
        broken = MagicMock()
        broken.settle = AsyncMock(side_effect=RuntimeError("bug"))

        result = await settle_connector_off(broken, [_message()], logging.getLogger("t"))

        assert result.settled == frozenset()


class TestNothingIsSettledThatTheHandlerStillNeeds:
    async def test_a_completed_records_new_record_and_update_in_one_batch_both_reach_the_handler(self) -> None:
        graph = FakeConnectorGraph()
        graph.add_connector("conn-off", active=False)
        graph.add_record("r1", "conn-off", indexingStatus=ProgressStatus.COMPLETED.value)

        result = await _filter(graph).settle([_message(NEW), _message(UPDATE)])

        assert result.settled == frozenset()
        assert graph.records["r1"]["indexingStatus"] == ProgressStatus.COMPLETED.value

    async def test_no_event_of_a_record_is_settled_when_another_of_its_events_goes_to_the_handler(self) -> None:
        graph = FakeConnectorGraph()
        graph.add_connector("conn-off", active=False)
        graph.add_record("r1", "conn-off")
        graph.add_record("r2", "conn-off")

        result = await _filter(graph).settle([
            _message(DELETE),
            _message(NEW),
            _message(NEW, record_id="r2"),
        ])

        assert result.settled == frozenset({2})
        assert graph.records["r1"]["indexingStatus"] == ProgressStatus.QUEUED.value

    async def test_a_record_another_delivery_moved_on_after_the_read_is_left_to_it(self) -> None:
        graph = FakeConnectorGraph()
        graph.add_connector("conn-off", active=False)
        graph.add_record("r1", "conn-off")
        graph.add_record("r2", "conn-off")
        read = graph.get_nodes_by_field_in

        async def read_then_another_delivery_starts(collection, *args, **kwargs):  # noqa: ANN202
            docs = await read(collection, *args, **kwargs)
            if collection == "records":
                graph.records["r1"]["indexingStatus"] = ProgressStatus.IN_PROGRESS.value
                graph.records["r1"]["processingStartedAt"] = 42
            return docs

        graph.get_nodes_by_field_in = read_then_another_delivery_starts

        result = await _filter(graph).settle([_message(), _message(record_id="r2")])

        assert result.settled == frozenset({1})
        assert graph.records["r1"]["indexingStatus"] == ProgressStatus.IN_PROGRESS.value
        assert graph.records["r1"]["processingStartedAt"] == 42
        assert graph.records["r2"]["indexingStatus"] == ProgressStatus.AUTO_INDEX_OFF.value


async def test_a_completed_records_queued_copy_is_still_promoted_when_its_update_shares_the_batch() -> None:
    """The handler runs a record's events in order: the newRecord finds the
    record COMPLETED and releases its queued copy, then the update is skipped.
    Marking the record off at read time first made the newRecord miss that."""
    graph = FakeConnectorGraph()
    graph.add_connector("conn-off", active=False)
    graph.add_record(
        "r1", "conn-off",
        indexingStatus=ProgressStatus.COMPLETED.value,
        extractionStatus=ProgressStatus.COMPLETED.value,
        md5Checksum="md5-a", virtualRecordId="vr-r1",
    )
    graph.add_record("copy", "conn-off", md5Checksum="md5-a")
    batch = [_message(NEW), _message(UPDATE)]

    result = await _filter(graph).settle(batch)
    handler, event_processor = _handler(graph)
    event_processor.processor.sink_orchestrator.blob_storage.get_record_from_storage = AsyncMock(return_value={"md5_hash": "md5-a"})
    handler._reconcile_pending_duplicates = AsyncMock()
    with patch.object(record_module, "notify_record_indexed", AsyncMock()):
        for i, message in enumerate(batch):
            if i not in result.settled:
                _ = [e async for e in handler.process_event(message.eventType, dict(message.payload))]

    assert result.settled == frozenset()
    assert graph.records["copy"]["indexingStatus"] == ProgressStatus.COMPLETED.value


class TestAConnectorTurnedBackOnDuringTheWrite:
    async def test_its_events_are_not_settled_and_its_records_get_their_status_back(self) -> None:
        """Turning a connector on does not re-queue records marked not indexed,
        so an event settled in that window would never be indexed."""
        graph = FakeConnectorGraph()
        graph.add_connector("conn-off", active=False)
        graph.add_record("r1", "conn-off", reason="earlier reason")
        graph.add_record("r2", "conn-off")
        write = graph.update_nodes_fields_if_match

        async def write_then_turn_on(collection, rows, transaction=None):  # noqa: ANN202
            applied = await write(collection, rows, transaction)
            graph.set_active("conn-off", True)
            return applied

        graph.update_nodes_fields_if_match = write_then_turn_on

        result = await _filter(graph).settle([_message(), _message(record_id="r2")])

        assert result.settled == frozenset()
        assert graph.records["r1"]["indexingStatus"] == ProgressStatus.QUEUED.value
        assert graph.records["r1"]["reason"] == "earlier reason"
        assert "reason" not in graph.records["r2"]

    async def test_a_connector_that_stays_off_is_settled_with_one_more_read(self) -> None:
        graph = FakeConnectorGraph()
        graph.add_connector("conn-off", active=False)
        graph.add_record("r1", "conn-off")

        result = await _filter(graph).settle([_message()])

        assert result.settled == frozenset({0})
        assert graph.calls["get_nodes_by_field_in:apps"] == 2


@pytest.mark.parametrize("is_active", [True, False])
def test_a_connector_being_deleted_is_its_own_state_and_its_events_are_left_to_the_handler(is_active: bool) -> None:
    """Not removed: a delete can be put back, so its events must not be dropped."""
    app = {"_key": "conn-off", "isActive": is_active, "status": "DELETING"}

    assert connector_state(app) is ConnectorState.DELETING
    deleting = _states(**{"conn-off": ConnectorState.DELETING})
    assert read_time_outcome(NEW, _payload(), _record(), deleting) is ReadTimeOutcome.PASS
    assert read_time_outcome(NEW, _payload(), None, deleting) is ReadTimeOutcome.PASS


@pytest.mark.parametrize("event_type", [NEW, UPDATE, REINDEX])
async def test_the_event_of_a_record_parked_for_the_delete_is_acknowledged_and_nothing_is_written(event_type: str) -> None:
    """Held, a long queue of them came back every minute and kept every other connector on the lane waiting. The delete's
    own turn-off parked the record, and a delete that is put back queues parked records again."""
    graph = _deleting_graph(indexingStatus=ProgressStatus.AUTO_INDEX_OFF.value, reason=CONNECTOR_OFF)
    graph.add_record("r2", "conn-off")  # queued after the turn-off parked the others: held as before
    graph.add_record("r3", "conn-off", indexingStatus=ProgressStatus.AUTO_INDEX_OFF.value)  # kept out by a filter

    result = await _filter(graph).settle([
        _message(event_type=event_type, record_id=r, **_CLEARS_EMBEDDINGS_FIRST) for r in ("r1", "r2", "r3")
    ])

    assert result.settled == frozenset({0}) and _writes(graph) == {}


# A type that is not reconciled block by block: its update deletes the embeddings before the connector check.
_CLEARS_EMBEDDINGS_FIRST = {"mimeType": "application/vnd.openxmlformats-officedocument.presentationml.presentation", "extension": "pptx"}


def _deleting_graph(**record_fields: object) -> FakeConnectorGraph:
    graph = FakeConnectorGraph()
    graph.add_connector("conn-off", active=False)
    graph.apps["conn-off"]["status"] = "DELETING"
    graph.add_record("r1", "conn-off", **record_fields)
    return graph


def _writes(graph: FakeConnectorGraph) -> dict:
    return {k: v for k, v in graph.calls.items() if not k.startswith(("get_document", "get_nodes_by_field_in"))}


@pytest.mark.parametrize(
    ("event_type", "payload_extra", "record_fields"),
    [
        pytest.param(NEW, {}, {}, id="new"),
        pytest.param(UPDATE, _CLEARS_EMBEDDINGS_FIRST, {"indexingStatus": ProgressStatus.COMPLETED.value},
                     id="update-clears-embeddings-first"),
        pytest.param(REINDEX, {"forceReindex": True}, {"indexingStatus": ProgressStatus.COMPLETED.value},
                     id="forced-reindex-of-a-completed-record"),
        pytest.param(NEW, {}, {"indexingStatus": ProgressStatus.COMPLETED.value,
                               "extractionStatus": ProgressStatus.IN_PROGRESS.value}, id="resuming-enrichment"),
    ],
)
async def test_the_handler_holds_an_event_of_a_connector_being_deleted_and_writes_nothing(
    event_type: str, payload_extra: dict, record_fields: dict,
) -> None:
    """Handed back before any write and before embeddings are deleted: once the delete sticks the
    record is gone, and after a revert the event is indexed as it would have been."""
    graph = _deleting_graph(**record_fields)
    handler, event_processor = _handler(graph)

    with pytest.raises(RecordHeldForDelete) as held:
        _ = [e async for e in handler.process_event(event_type, dict(_payload(**payload_extra)))]

    assert held.value.counts_toward_backstop is False and held.value.pauses_consumer is False
    assert _writes(graph) == {}
    event_processor.processor.indexing_pipeline.bulk_delete_embeddings.assert_not_awaited()


def test_a_live_connector_with_another_status_is_still_active() -> None:
    assert connector_state({"_key": "conn-on", "isActive": True, "status": "SYNCING"}) is ConnectorState.ACTIVE


async def test_an_update_of_a_connector_being_deleted_is_held_and_takes_nothing_out_of_the_vector_store() -> None:
    graph = FakeConnectorGraph()
    graph.add_connector("conn-off", active=True)
    graph.add_record("r1", "conn-off")
    graph.apps["conn-off"]["status"] = "DELETING"
    handler, event_processor = _handler(graph)

    with pytest.raises(RecordHeldForDelete):
        _ = [e async for e in handler.process_event(UPDATE, dict(_payload(**_CLEARS_EMBEDDINGS_FIRST)))]

    event_processor.processor.indexing_pipeline.bulk_delete_embeddings.assert_not_awaited()
    assert _writes(graph) == {}


async def test_an_update_of_a_turned_off_connector_is_skipped_as_off_and_keeps_its_points() -> None:
    graph = FakeConnectorGraph()
    graph.add_connector("conn-off", active=False)
    graph.add_record("r1", "conn-off")
    handler, event_processor = _handler(graph)

    events = [e.event async for e in handler.process_event(UPDATE, dict(_payload(**_CLEARS_EMBEDDINGS_FIRST)))]

    assert events == [IndexingEvent.PARSING_COMPLETE, IndexingEvent.INDEXING_COMPLETE]
    assert graph.records["r1"]["indexingStatus"] == ProgressStatus.AUTO_INDEX_OFF.value
    assert graph.records["r1"]["reason"] == CONNECTOR_OFF
    event_processor.processor.indexing_pipeline.bulk_delete_embeddings.assert_not_awaited()


async def test_a_stage_rerun_of_a_connector_being_deleted_is_held_before_its_states_are_touched() -> None:
    graph = _deleting_graph(contentRev="rev-1")
    handler, event_processor = _handler(graph)
    event_processor.stage_ingress = AsyncMock()

    with pytest.raises(RecordHeldForDelete):
        _ = [e async for e in handler.process_event(REINDEX, dict(_payload(stages=["classify"], stageRev="rev-1")))]

    event_processor.stage_ingress.redrive.assert_not_awaited()
    assert _writes(graph) == {}


async def test_a_vector_rebuild_of_a_connector_being_deleted_is_held(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _deleting_graph(indexingStatus=ProgressStatus.COMPLETED.value)
    handler, _ = _handler(graph)
    rebuilt: list[str] = []

    async def index_from_blob(**kw: object):  # noqa: ANN202
        rebuilt.append(str(kw["record_id"]))
        yield None

    monkeypatch.setattr(handler, "_index_from_blob", index_from_blob)

    with pytest.raises(RecordHeldForDelete):
        _ = [e async for e in handler.process_event(REINDEX, dict(_payload(vectorDbOnly=True, forceReindex=True)))]

    assert rebuilt == [] and _writes(graph) == {}


async def test_a_vector_rebuild_of_a_turned_off_connector_still_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    """The rebuild deliberately re-embeds turned-off connectors from blob; only a delete holds it."""
    graph = FakeConnectorGraph()
    graph.add_connector("conn-off", active=False)
    graph.add_record("r1", "conn-off", indexingStatus=ProgressStatus.COMPLETED.value)
    handler, _ = _handler(graph)
    rebuilt: list[str] = []

    async def index_from_blob(**kw: object):  # noqa: ANN202
        rebuilt.append(str(kw["record_id"]))
        return
        yield

    monkeypatch.setattr(handler, "_index_from_blob", index_from_blob)

    _ = [e async for e in handler.process_event(REINDEX, dict(_payload(vectorDbOnly=True, forceReindex=True)))]

    assert rebuilt == ["r1"]


@pytest.mark.parametrize(("flip", "held"), [("DELETING", True), ("off", False)])
async def test_an_already_indexed_reindex_sees_a_delete_marked_before_the_guard(flip: str, held: bool) -> None:
    """A non-forced reindex of an indexed record returns early, and the finally block then releases
    its queued copies; a delete marked after the first check (here, while the stage runtime is asked
    whether its hand-off was lost) holds it first. A connector turned off meanwhile keeps the early
    return, as before. Nothing is taken out of the vector store on the way."""
    graph = FakeConnectorGraph()
    graph.add_connector("conn-off", active=True)
    graph.add_record("r1", "conn-off", indexingStatus=ProgressStatus.COMPLETED.value,
                     extractionStatus=ProgressStatus.COMPLETED.value)
    handler, event_processor = _handler(graph)

    async def flipped_meanwhile(*_a: object, **_kw: object) -> bool:
        if flip == "DELETING":
            graph.apps["conn-off"]["status"] = "DELETING"
        else:
            graph.set_active("conn-off", False)
        return False

    event_processor.stage_ingress = MagicMock()
    event_processor.stage_ingress.handoff_lost = AsyncMock(side_effect=flipped_meanwhile)
    payload = dict(_payload(**_CLEARS_EMBEDDINGS_FIRST))

    if held:
        with pytest.raises(RecordHeldForDelete):
            _ = [e async for e in handler.process_event(REINDEX, payload)]
        assert _writes(graph) == {}
    else:
        events = [e.event async for e in handler.process_event(REINDEX, payload)]
        assert events == [IndexingEvent.PARSING_COMPLETE, IndexingEvent.INDEXING_COMPLETE]
        assert graph.calls["update_queued_duplicates_status"] == 1
    event_processor.processor.indexing_pipeline.bulk_delete_embeddings.assert_not_awaited()


@pytest.mark.parametrize("state", [ConnectorState.OFF, ConnectorState.REMOVED])
def test_read_time_filter_passes_an_update_of_a_completed_record(state: ConnectorState) -> None:
    """The read-time filter leaves an update of a COMPLETED record to the handler, which is where an exact
    replay of the delivery that completed it is acknowledged (and its queued copies released). A reconciled
    type, so the status branch decides and not the delete-embeddings-first shortcut; the same record in a
    status that releases nothing is settled, which shows that branch is the one reached."""
    record = {
        "id": "r1", "connectorId": "conn-off", "origin": "CONNECTOR", "indexingStatus": ProgressStatus.COMPLETED.value,
        "extractionStatus": ProgressStatus.COMPLETED.value,
    }
    payload = {
        "recordId": "r1", "connectorId": "conn-off", "mimeType": "application/pdf", "extension": "pdf",
        "_delivery_id": "t-0-1", "_event_id": "evt-1",
    }
    assert not clears_embeddings_first(UPDATE, payload)

    assert read_time_outcome(UPDATE, payload, record, lambda _connector: state) is ReadTimeOutcome.PASS
    failed = {**record, "indexingStatus": ProgressStatus.FAILED.value}
    assert read_time_outcome(UPDATE, payload, failed, lambda _connector: state) is not ReadTimeOutcome.PASS


def test_replayed_delivery_needs_a_completed_record_an_event_id_and_covering_flags() -> None:
    from app.modules.indexing.connector_off_events import (
        replay_candidate,
        replayed_delivery,
    )
    from app.modules.indexing.replay_set import StoredDelivery

    done = {
        "indexingStatus": ProgressStatus.COMPLETED.value, "extractionStatus": ProgressStatus.COMPLETED.value,
        "lastIndexTimestamp": 1,
    }
    payload = {"_event_id": "evt-1", "_delivery_id": "t-0-1"}
    stored = {"evt-1": StoredDelivery(flags="", delivery_id="t-0-1", completed_at_ms=1)}

    assert replayed_delivery(UPDATE, payload, done, stored)
    assert not replayed_delivery(UPDATE, payload, done, None)
    assert not replayed_delivery(UPDATE, payload, done, {})
    assert not replayed_delivery(UPDATE, {"_delivery_id": "t-0-1"}, done, stored), "a delivery id alone is no identity"
    assert not replayed_delivery(UPDATE, {**payload, "_delivery_id": "t-9-9"}, done, stored), "another delivery"
    assert replayed_delivery(UPDATE, {"_event_id": "evt-1"}, done, stored)
    assert not replayed_delivery(UPDATE, payload, {**done, "indexingStatus": "IN_PROGRESS"}, stored)
    assert not replayed_delivery(UPDATE, payload, {**done, "extractionStatus": "IN_PROGRESS"}, stored)
    assert not replayed_delivery(UPDATE, {**payload, "vectorDbOnly": True}, done, stored)
    assert not replayed_delivery(UPDATE, {**payload, "forceReindex": True}, done, stored), "asks for more"
    assert replayed_delivery(
        UPDATE, {**payload, "forceReindex": True}, done,
        {"evt-1": StoredDelivery(flags="F", delivery_id="t-0-1", completed_at_ms=1)},
    )
    assert not replayed_delivery(UPDATE, payload, {**done, "lastIndexTimestamp": 2}, stored), (
        "a completion the set does not know came after it"
    )
    assert not replay_candidate("deleteRecord", payload, done)


async def test_a_same_bytes_update_handed_back_writes_no_status_even_on_its_last_delivery() -> None:
    """The record is indexed and stays so: the handler books no failure for a skip that could not finish, which the
    consumer's delivery backstop ends instead."""
    from app.modules.indexing.connector_off_events import SameBytesSkipPending

    graph = FakeConnectorGraph()
    graph.add_connector("conn-off", active=True)
    graph.add_record("r1", "conn-off", indexingStatus=ProgressStatus.COMPLETED.value, extractionStatus="QUEUED")
    handler, event_processor = _handler(graph)
    event_processor.on_event = MagicMock(side_effect=SameBytesSkipPending("r1: sync failed", delay_s=1))

    payload = dict(_payload(mimeType="application/pdf", extension="pdf", signedUrl="https://example.com/r1.pdf"))
    with (
        patch.object(handler, "_download_from_signed_url", new_callable=AsyncMock, return_value=b"%PDF-1.4"),
        pytest.raises(SameBytesSkipPending),
    ):
        _ = [e async for e in handler.process_event(UPDATE, payload)]

    event_processor.on_event.assert_called_once()
    assert _writes(graph) == {}
    assert graph.records["r1"]["indexingStatus"] == ProgressStatus.COMPLETED.value
    assert graph.records["r1"]["extractionStatus"] == "QUEUED"


async def test_a_same_bytes_hand_back_on_the_connector_stream_path_writes_no_status() -> None:
    """The bytes came over the connector stream (no signed url): the hand-back is not wrapped into a failure, so the
    last delivery leaves the record COMPLETED."""
    graph = FakeConnectorGraph()
    graph.add_connector("conn-off", active=True)
    graph.add_record("r1", "conn-off", indexingStatus=ProgressStatus.COMPLETED.value, extractionStatus="QUEUED")
    handler, event_processor = _handler(graph)
    handler.config_service.get_config = AsyncMock(return_value={"connectors": {"endpoint": "http://connectors"}})
    event_processor.on_event = MagicMock(side_effect=SameBytesSkipPending("r1: sync failed", delay_s=1))

    with (
        patch.object(record_module, "generate_jwt", new_callable=AsyncMock, return_value="token"),
        patch.object(record_module, "make_api_call", new_callable=AsyncMock, return_value={"data": b"%PDF-1.4"}),
        pytest.raises(SameBytesSkipPending),
    ):
        _ = [e async for e in handler.process_event(UPDATE, dict(_payload(mimeType="application/pdf", extension="pdf")))]

    event_processor.on_event.assert_called_once()
    assert _writes(graph) == {}
    assert graph.records["r1"]["indexingStatus"] == ProgressStatus.COMPLETED.value


class _OrgBoundGraph(FakeConnectorGraph):
    """Refuses a call with no org bound, as the PostgreSQL provider does, and records the org of each call."""

    def __init__(self) -> None:
        super().__init__()
        self.orgs: list[str] = []

    async def get_nodes_by_field_in(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        self.orgs.append(org_context.current_org_id())
        return await super().get_nodes_by_field_in(*args, **kwargs)

    async def update_nodes_fields_if_match(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        self.orgs.append(org_context.current_org_id())
        return await super().update_nodes_fields_if_match(*args, **kwargs)


def _in_org(org_ctx: org_context.OrgContext | None, event_type: str = NEW, **payload: object) -> StreamMessage:
    body = _payload(**payload)
    body.pop("orgId")
    return StreamMessage(eventType=event_type, payload=body, org_ctx=org_ctx)


_ORG = org_context.OrgContext("org-1", None, "service", "envelope", "-")


async def _settle_in_read_loop(graph: FakeConnectorGraph, messages: list[StreamMessage | None]) -> ConnectorOffResult:
    """Run the helper as the consumers' read loops do: in a detached task, with no org bound."""

    async def read_pass() -> ConnectorOffResult:
        assert org_context.peek() is None
        result = await settle_connector_off(_filter(graph), messages, logging.getLogger("t"))
        assert org_context.peek() is None
        return result

    return await org_context.spawn_detached(read_pass())


class TestTheReadLoopSettlesUnderEachMessagesOrg:
    async def test_a_turned_off_connectors_events_are_settled_under_their_own_org(self) -> None:
        graph = _OrgBoundGraph()
        graph.add_connector("conn-off", active=False)
        graph.add_record("r1", "conn-off")
        graph.add_record("r2", "conn-off")

        result = await _settle_in_read_loop(graph, [
            _in_org(_ORG),
            None,
            _message(record_id="r2"),  # an older producer's message: its payload names the org
        ])

        assert result.settled == frozenset({0, 2})
        assert result.by_connector == Counter({("conn-off", "off"): 2})
        assert graph.orgs and set(graph.orgs) == {"org-1"}
        assert graph.records["r1"]["indexingStatus"] == ProgressStatus.AUTO_INDEX_OFF.value
        assert graph.records["r2"]["indexingStatus"] == ProgressStatus.AUTO_INDEX_OFF.value

    @pytest.mark.parametrize(
        "org_ctx",
        [None, org_context.OrgContext(None, None, "system", "system:test", "-")],
        ids=["no-org", "system"],
    )
    async def test_a_message_with_no_org_of_its_own_is_left_to_the_handler(
        self, org_ctx: org_context.OrgContext | None
    ) -> None:
        graph = _OrgBoundGraph()
        graph.add_connector("conn-off", active=False)
        graph.add_record("r1", "conn-off")

        result = await _settle_in_read_loop(graph, [_in_org(org_ctx)])

        assert result.settled == frozenset()
        assert graph.orgs == []
        assert sum(graph.calls.values()) == 0
        assert graph.records["r1"]["indexingStatus"] == ProgressStatus.QUEUED.value


_OFF = ProgressStatus.AUTO_INDEX_OFF.value


@pytest.mark.parametrize(
    ("event_type", "payload", "record", "skipped"),
    [
        # Queued, then a save turned automatic indexing off: not run.
        (EventTypes.NEW_RECORD.value, {}, {"indexingStatus": _OFF, "reason": None}, True),
        (EventTypes.UPDATE_RECORD.value, {}, {"indexingStatus": _OFF}, True),
        # Parked while the connector was off: the turn-on re-queue and the sweep send these as they stand.
        (EventTypes.NEW_RECORD.value, {}, {"indexingStatus": _OFF, "reason": CONNECTOR_OFF}, False),
        # Published before its record is marked QUEUED.
        (EventTypes.REINDEX_RECORD.value, {}, {"indexingStatus": _OFF}, False),
        # Asked for.
        (EventTypes.NEW_RECORD.value, {"forceReindex": True}, {"indexingStatus": _OFF}, False),
        (EventTypes.NEW_RECORD.value, {"firstUse": True}, {"indexingStatus": _OFF}, False),
        (EventTypes.NEW_RECORD.value, {"vectorDbOnly": True}, {"indexingStatus": _OFF}, False),
        # Automatic indexing still on.
        (EventTypes.NEW_RECORD.value, {}, {"indexingStatus": ProgressStatus.QUEUED.value}, False),
    ],
)
def test_auto_indexing_turned_off(event_type: str, payload: dict, record: dict, skipped: bool) -> None:
    assert auto_indexing_turned_off(event_type, payload, record) is skipped


@pytest.mark.parametrize(("automatic", "status", "skipped"), [
    (True, _OFF, True), (True, "QUEUED", False), (True, "NOT_STARTED", False), (False, _OFF, False)])
def test_a_forced_reindex_nobody_asked_for_is_skipped_once_indexing_is_off(automatic: bool, status: str, skipped: bool) -> None:
    payload = {"forceReindex": True, **({"automatic": True} if automatic else {})}
    assert auto_indexing_turned_off(REINDEX, payload, {"indexingStatus": status}) is skipped


def test_a_record_parked_while_off_is_skipped_when_its_connector_waits_for_manual_indexing() -> None:
    record = {"indexingStatus": _OFF, "reason": CONNECTOR_OFF}
    assert auto_indexing_turned_off(EventTypes.NEW_RECORD.value, {}, record, held_for_manual=True)
    assert not auto_indexing_turned_off(EventTypes.NEW_RECORD.value, {"forceReindex": True}, record, held_for_manual=True)


async def test_a_record_moved_to_another_connector_before_the_write_is_left_to_the_handler() -> None:
    """The write is tied to the connector the batch judged: a record moved to a connector that is on, with its status
    unchanged, is not marked not indexed on the old connector's state."""
    graph = FakeConnectorGraph()
    graph.add_connector("conn-off", active=False)
    graph.add_connector("conn-on", active=True)
    graph.add_record("r1", "conn-off")
    read = graph.get_nodes_by_field_in

    async def read_then_move(collection: str, *args: Any, **kwargs: Any) -> list[dict]:  # noqa: ANN401
        docs = await read(collection, *args, **kwargs)
        if collection == "records":
            docs = [dict(d) for d in docs]      # the batch's snapshot
            graph.records["r1"]["connectorId"] = "conn-on"
        return docs

    graph.get_nodes_by_field_in = read_then_move

    result = await _filter(graph).settle([_message()])

    assert result.settled == frozenset()
    assert graph.records["r1"]["indexingStatus"] == ProgressStatus.QUEUED.value
    assert "reason" not in graph.records["r1"]


@pytest.mark.parametrize("state", [ConnectorState.OFF, ConnectorState.REMOVED])
def test_a_parse_now_request_is_left_to_the_handler_which_owes_it_an_outcome(state: ConnectorState) -> None:
    """The handler marks a parse-now request FAILED on a turned-off connector; settling it at read time would leave the
    waiting reader with no outcome."""
    states = _states(**{"conn-off": state})
    payload = _payload(parseNow=True)
    assert read_time_outcome(REINDEX, payload, _record(), states) is ReadTimeOutcome.PASS
    assert read_time_outcome(REINDEX, payload, None, states) is ReadTimeOutcome.PASS
    assert read_time_outcome(REINDEX, _payload(), _record(), states) is not ReadTimeOutcome.PASS
