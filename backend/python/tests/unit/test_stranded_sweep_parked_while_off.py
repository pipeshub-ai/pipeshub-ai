"""The stranded-record sweep is the net under turning a connector back on.

Turning a connector on re-queues the records parked while it was off
(AUTO_INDEX_OFF with reason CONNECTOR_OFF) in one pass. A refused send, or a
pass that dies part-way, used to leave the rest parked with the connector on,
and nothing ever looked at them again: the sweep walked only QUEUED and
NOT_STARTED. It now walks these too, under the same age and back-off.

It must never send a record a connector's filters keep out of auto-indexing
(AUTO_INDEX_OFF with no reason), a trashed one, or one whose connector is off.
"""

from __future__ import annotations

import logging
import os
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app import plugins
from app.config.constants.arangodb import CollectionNames, OriginTypes, ProgressStatus
from app.indexing_main import _republish_stranded_records
from app.services.messaging.kafka.handlers import entity as entity_module
from app.services.messaging.kafka.handlers.entity import EntityEventService
from app.services.messaging.work_hold import WORK_HOLD
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from app.utils.user_errors import CONNECTOR_OFF

ON, OFF = "github-on", "github-off"


class FakeGraph:
    def __init__(self) -> None:
        self.apps = {ON: {"isActive": True}, OFF: {"isActive": False}}
        self.unlinked: set[str] = set()
        self.records: dict[str, dict[str, Any]] = {}
        self.fail_reads_after: int | None = None
        self.reads = 0
        self.record_reads: list[dict] = []

    async def get_org_apps(self, org_id, *, active_only=True, **_kwargs) -> list[dict]:
        """The apps linked to the organisation, whether or not their documents name it."""
        return [{"_key": key, **app} for key, app in self.apps.items() if key not in self.unlinked and (app.get("isActive") or not active_only)]

    async def get_document(self, key, collection, transaction=None, *, raise_on_error=False) -> dict | None:
        if collection == CollectionNames.APPS.value:
            app = self.apps.get(key)
            return dict(app) if app else None
        doc = self.records.get(key)
        return dict(doc) if doc else None

    async def get_documents_paginated(
        self, collection, skip=0, limit=50, filters=None, sort_field=None,
        transaction=None, *, raise_on_error=False, after_key=None,
    ) -> list[dict]:
        assert after_key is None or sort_field == "_key"
        source = self.records
        if collection == CollectionNames.APPS.value:
            source = {key: {"_key": key, "orgId": "org-1", **app} for key, app in self.apps.items()}
        else:
            self.record_reads.append(dict(filters or {}))
            self.reads += 1
            if self.fail_reads_after is not None and self.reads > self.fail_reads_after:
                raise RuntimeError("graph unavailable")
        rows = [
            dict(doc) for doc in source.values()
            if all(doc.get(f) == v for f, v in (filters or {}).items())
            and (after_key is None or doc["_key"] > after_key)
        ]
        rows.sort(key=lambda d: d["_key"])
        return rows[skip:skip + limit]

    async def get_waiting_record_page(self, org_id, connector_id, status, after_key, limit, count_foreign=True) -> list[dict]:
        """The org's waiting records of one connector in key order after the cursor (the stranded sweep's keyset read)."""
        rows = [dict(r) for r in self.records.values() if r.get("connectorId") == connector_id and r.get("indexingStatus") == status
                and (not after_key or r["_key"] > after_key)]
        return sorted(rows, key=lambda r: r["_key"])[:limit]

    async def get_waiting_split_page(self, org_id, kind, status, connector_id, bound, after, limit):  # noqa: ANN201
        from tests.support.waiting_split_reference import split_page

        return split_page([{**r, "orgId": r.get("orgId", org_id)} for r in self.records.values()], org_id, kind, status, connector_id, bound, after, limit)

    async def update_node(self, key, collection, updates, transaction=None) -> bool:
        self.records[key].update(updates)
        return True

    async def update_node_fields_if_match(self, key, collection, updates, expected, transaction=None, **_kwargs) -> bool:
        doc = self.records.get(key)
        if doc is None or not all(doc.get(f) == v for f, v in expected.items()):
            return False
        doc.update(updates)
        return True

    async def update_nodes_fields_if_match(self, collection, rows, transaction=None) -> list[str]:
        applied = []
        for key, updates, expected in rows:
            doc = self.records.get(key)
            if doc is not None and all(doc.get(f) == v for f, v in expected.items()):
                doc.update(updates)
                applied.append(key)
        return applied


class Producer:
    """Takes both the resume's batch send and the sweep's single send."""

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.refuse: set[str] = set()

    async def send_messages(self, topic, messages) -> list[bool]:
        acked = []
        for key, _message in messages:
            ok = key not in self.refuse
            if ok:
                self.sent.append(key)
            acked.append(ok)
        return acked

    async def send_event(self, topic, event_type, payload, key=None) -> bool:
        self.sent.append(key)
        return True


def _parked(key: str, connector_id: str = ON, **fields: object) -> dict[str, Any]:
    doc = {
        "_key": key,
        "id": key,
        "orgId": "org-1",
        "recordName": f"{key}.md",
        "connectorId": connector_id,
        "connectorName": "GITHUB",
        "origin": OriginTypes.CONNECTOR.value,
        "recordType": "FILE",
        "version": 0,
        "indexingStatus": ProgressStatus.AUTO_INDEX_OFF.value,
        "reason": CONNECTOR_OFF,
        # Parked long ago, so old enough for the sweep.
        "updatedAtTimestamp": 1,
        "queuedAtTimestamp": 1,
    }
    doc.update(fields)
    return doc


async def _sweep(graph: FakeGraph, producer: Producer, manual_indexing=None) -> int:
    async def run_coordination(coro: object) -> object:
        return await coro

    with patch.dict(os.environ, {"STRANDED_RECORD_REPUBLISH_AFTER_SECONDS": "3600"}):
        return await _republish_stranded_records(
            graph_provider=graph,
            logger=logging.getLogger("sweep-test"),
            producer=producer,
            run_coordination=run_coordination,
            concurrency_manager=None,
            page_size=100,
            org_id="org-1",
            manual_indexing=manual_indexing,
        )


def _resume(graph: FakeGraph, producer: Producer) -> EntityEventService:
    container = MagicMock()
    container.messaging_producer = producer
    container.config_service.return_value.get_config = AsyncMock(return_value={})  # manual indexing off
    return EntityEventService(logging.getLogger("resume-test"), graph, container)


@pytest.mark.asyncio
async def test_a_record_the_resume_could_not_send_is_sent_by_the_next_sweep() -> None:
    graph, producer = FakeGraph(), Producer()
    for key in ("r0", "r1", "r2"):
        graph.records[key] = _parked(key)
    producer.refuse = {"r1"}

    assert await _resume(graph, producer)._requeue_records_parked_while_off(ON) == 2
    assert graph.records["r1"]["indexingStatus"] == ProgressStatus.AUTO_INDEX_OFF.value

    producer.refuse = set()
    assert await _sweep(graph, producer) == 1
    assert producer.sent.count("r1") == 1
    # The two the resume did re-queue are fresh QUEUED rows, not the sweep's yet.
    assert producer.sent.count("r0") == producer.sent.count("r2") == 1


@pytest.mark.asyncio
async def test_records_after_a_resume_that_died_part_way_are_sent_by_the_next_sweep() -> None:
    graph, producer = FakeGraph(), Producer()
    for key in ("r0", "r1", "r2", "r3"):
        graph.records[key] = _parked(key)
    graph.fail_reads_after = 1

    with patch.object(entity_module, "_REQUEUE_PAGE_SIZE", 2), pytest.raises(RuntimeError):
        await _resume(graph, producer)._requeue_records_parked_while_off(ON)
    assert producer.sent == ["r0", "r1"]

    graph.fail_reads_after = None
    assert await _sweep(graph, producer) == 2
    assert sorted(producer.sent[2:]) == ["r2", "r3"]


@pytest.mark.asyncio
async def test_the_sweep_never_sends_filtered_trashed_or_turned_off_records() -> None:
    graph, producer = FakeGraph(), Producer()
    graph.records["manual-only"] = _parked("manual-only", reason=None)
    graph.records["other-reason"] = _parked("other-reason", reason="Indexing is off for this file")
    graph.records["trashed"] = _parked("trashed", isDeleted=True)
    graph.records["still-off"] = _parked("still-off", connector_id=OFF)
    before = {key: dict(doc) for key, doc in graph.records.items()}

    assert await _sweep(graph, producer) == 0

    assert producer.sent == []
    assert graph.records == before


@pytest.mark.asyncio
async def test_a_record_that_stays_parked_is_not_sent_every_pass() -> None:
    """The connector-off filter could park it again; the back-off bounds that."""
    graph, producer = FakeGraph(), Producer()
    graph.records["r0"] = _parked("r0")

    assert await _sweep(graph, producer) == 1
    assert graph.records["r0"]["indexingStatus"] == ProgressStatus.AUTO_INDEX_OFF.value
    assert await _sweep(graph, producer) == 0
    assert producer.sent == ["r0"]


@pytest.mark.asyncio
async def test_parked_records_are_read_only_per_connector_that_is_on() -> None:
    """A paused connector's parked backlog, and a manual-indexing connector's
    AUTO_INDEX_OFF records, are never read by the sweep: it asks for
    AUTO_INDEX_OFF only with a connector that is on and the turn-off reason,
    which the (connectorId, indexingStatus, reason, key) index answers directly."""
    graph, producer = FakeGraph(), Producer()
    graph.records["still-off"] = _parked("still-off", connector_id=OFF)

    await _sweep(graph, producer)

    parked_reads = [
        f for f in graph.record_reads
        if f.get("indexingStatus") == ProgressStatus.AUTO_INDEX_OFF.value
    ]
    assert parked_reads == [{
        "connectorId": ON,
        "indexingStatus": ProgressStatus.AUTO_INDEX_OFF.value,
        "reason": CONNECTOR_OFF,
    }], "the org is not a filter: it would sit in the keyset's ORDER BY and every page would sort the connector's matches"


@pytest.mark.asyncio
async def test_a_parked_row_of_another_org_is_not_sent() -> None:
    graph, producer = FakeGraph(), Producer()
    graph.records["mine"] = _parked("mine", connector_id=ON)
    graph.records["theirs"] = {**_parked("theirs", connector_id=ON), "orgId": "org-2"}

    await _sweep(graph, producer)

    assert producer.sent == ["mine"]


@pytest.mark.asyncio
async def test_a_parked_record_with_a_checksum_is_still_sent() -> None:
    """Only a QUEUED copy is released by its twin; a parked one never is."""
    graph, producer = FakeGraph(), Producer()
    graph.records["r0"] = _parked("r0", md5Checksum="abc", virtualRecordId="vr-1", version=1)

    assert await _sweep(graph, producer) == 1
    assert producer.sent == ["r0"]


# A connector left off for longer than the sweep's minimum age has parked
# records already old enough for it. The toggle stamps enabledAtTimestamp, and
# the sweep counts their age from it too, so it does not send them while the
# appEnabled re-queue is walking them, page by page.

HOUR_MS = 3600 * 1000


async def _sweep_at(graph: FakeGraph, producer: Producer, ms: int) -> int:
    with patch("app.indexing_main.get_epoch_timestamp_in_ms", return_value=ms):
        return await _sweep(graph, producer)


def _turned_on_with_three_long_parked(graph: FakeGraph) -> int:
    for key in ("r0", "r1", "r2"):
        graph.records[key] = _parked(key)  # parked long ago
    turned_on_at = get_epoch_timestamp_in_ms()
    graph.apps[ON] = {"isActive": True, "enabledAtTimestamp": turned_on_at}
    return turned_on_at


def _a_sweep_tick_before_each_page(graph: FakeGraph, producer: Producer, at_ms: int) -> list[int]:
    """Runs a sweep tick before every page the resume reads, whatever pass
    of its walk that page belongs to."""
    ticks: list[int] = []
    read_page = graph.get_documents_paginated
    in_tick = False

    async def tick_then_read(collection, *args, **kwargs) -> list[dict]:
        nonlocal in_tick
        if collection == CollectionNames.RECORDS.value and not in_tick:
            in_tick = True
            try:
                ticks.append(await _sweep_at(graph, producer, at_ms))
            finally:
                in_tick = False
        return await read_page(collection, *args, **kwargs)

    graph.get_documents_paginated = tick_then_read
    return ticks


@pytest.mark.asyncio
async def test_nothing_is_sent_beside_the_resume_walk() -> None:
    graph, producer = FakeGraph(), Producer()
    turned_on_at = _turned_on_with_three_long_parked(graph)
    ticks = _a_sweep_tick_before_each_page(graph, producer, turned_on_at)

    with patch.object(entity_module, "_REQUEUE_PAGE_SIZE", 2):
        assert await _resume(graph, producer)._requeue_records_parked_while_off(ON) == 3

    assert ticks == [0, 0]
    assert sorted(producer.sent) == ["r0", "r1", "r2"]


@pytest.mark.asyncio
async def test_a_refused_send_is_sent_once_the_minimum_age_from_the_turn_on_has_passed() -> None:
    graph, producer = FakeGraph(), Producer()
    turned_on_at = _turned_on_with_three_long_parked(graph)
    ticks = _a_sweep_tick_before_each_page(graph, producer, turned_on_at)
    producer.refuse = {"r1"}

    with patch.object(entity_module, "_REQUEUE_PAGE_SIZE", 2):
        assert await _resume(graph, producer)._requeue_records_parked_while_off(ON) == 2
    assert ticks == [0, 0]
    producer.refuse = set()

    assert await _sweep_at(graph, producer, turned_on_at + HOUR_MS - 60_000) == 0
    for key in ("r0", "r2"):  # the consumer took the two that were sent
        graph.records[key]["indexingStatus"] = ProgressStatus.COMPLETED.value
    assert await _sweep_at(graph, producer, turned_on_at + HOUR_MS + 60_000) == 1
    assert sorted(producer.sent) == ["r0", "r1", "r2"]


@pytest.mark.asyncio
async def test_re_sends_from_before_the_pause_do_not_lengthen_the_wait_after_the_turn_on() -> None:
    """The turn-on puts the record in line again; three earlier re-sends must
    not make it wait 8 hours instead of the minimum age."""
    graph, producer = FakeGraph(), Producer()
    turned_on_at = _turned_on_with_three_long_parked(graph)
    # Re-sent three times by the sweep while it was QUEUED, before the pause.
    graph.records["r1"].update(republishCount=3, lastRepublishedAt=turned_on_at - 2 * HOUR_MS)
    producer.refuse = {"r1"}

    assert await _resume(graph, producer)._requeue_records_parked_while_off(ON) == 2
    producer.refuse = set()
    for key in ("r0", "r2"):
        graph.records[key]["indexingStatus"] = ProgressStatus.COMPLETED.value

    assert await _sweep_at(graph, producer, turned_on_at + HOUR_MS - 60_000) == 0
    assert await _sweep_at(graph, producer, turned_on_at + HOUR_MS + 60_000) == 1
    assert producer.sent.count("r1") == 1
    assert graph.records["r1"]["republishCount"] == 1


@pytest.mark.asyncio
async def test_a_rate_limit_wait_left_on_a_parked_record_does_not_bypass_the_turn_on_clock() -> None:
    """Rate-limited (QUEUED with retryNotBefore), then parked when its connector
    was turned off. Once parked it follows the parked rules: nothing is sent at
    its old not-before time while the turn-on's re-queue may still be sending it."""
    graph, producer = FakeGraph(), Producer()
    turned_on_at = get_epoch_timestamp_in_ms()
    graph.apps[ON] = {"isActive": True, "enabledAtTimestamp": turned_on_at}
    graph.records["r9"] = _parked(
        "r9",
        queuedAtTimestamp=turned_on_at - 10 * 60_000,
        retryNotBefore=turned_on_at + 5 * 60_000,
        rateLimitedSince=turned_on_at - 20 * 60_000,
    )

    assert await _sweep_at(graph, producer, turned_on_at + 6 * 60_000) == 0
    assert await _sweep_at(graph, producer, turned_on_at + HOUR_MS + 60_000) == 1
    assert producer.sent == ["r9"]


@pytest.mark.asyncio
async def test_the_sweep_never_resends_the_records_of_a_connector_being_deleted() -> None:
    """A re-sent event would index content the delete is about to remove."""
    graph, producer = FakeGraph(), Producer()
    graph.records["r0"] = _parked("r0")
    graph.apps[ON] = {"isActive": True, "status": "DELETING"}
    before = {key: dict(doc) for key, doc in graph.records.items()}

    assert await _sweep(graph, producer) == 0

    assert producer.sent == [] and graph.records == before
    graph.apps[ON] = {"isActive": True}
    assert await _sweep(graph, producer) == 1, "the control: the same record is sent once the connector is not DELETING"


@pytest.mark.asyncio
async def test_the_sweep_sends_no_copy_of_what_is_on_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its event is still in the queue: a copy for every pass of a long hold would all run when it ends."""
    graph, producer, hold = FakeGraph(), Producer(), AsyncMock()
    graph.records["r0"] = _parked("r0")
    hold.held.return_value = True
    monkeypatch.setitem(plugins._capabilities, WORK_HOLD, hold)
    assert await _sweep(graph, producer) == 0 and producer.sent == []
    hold.held.return_value = False
    assert await _sweep(graph, producer) == 1


@pytest.mark.asyncio
async def test_an_app_the_organisation_is_linked_to_is_swept_without_an_org_id_on_its_document_and_an_unlinked_one_is_not() -> None:
    graph, producer = FakeGraph(), Producer()
    graph.apps[ON] = {"isActive": True, "enabledAtTimestamp": 1}          # a document written before apps named their organisation
    graph.records["r1"] = _parked("r1")
    assert await _sweep(graph, producer) == 1 and producer.sent == ["r1"]

    other, producer = FakeGraph(), Producer()
    other.unlinked = {ON}                                                 # linked to no organisation: nobody's to sweep
    other.records["r1"] = _parked("r1")
    assert await _sweep(other, producer) == 0 and producer.sent == []


@pytest.mark.asyncio
async def test_a_parked_walk_whose_index_is_not_ready_is_skipped_for_the_pass_and_the_rest_of_the_sweep_runs() -> None:
    from app.exceptions.graph_db_exceptions import GraphIndexNotReady

    graph, producer = FakeGraph(), Producer()
    graph.records["parked"] = _parked("parked", connector_id=ON)
    graph.records["queued"] = {**_parked("queued", connector_id=ON), "indexingStatus": ProgressStatus.QUEUED.value}
    real = graph.get_documents_paginated

    async def not_ready(collection, *a, **kw) -> list[dict]:
        if (kw.get("filters") or {}).get("indexingStatus") == ProgressStatus.AUTO_INDEX_OFF.value:
            raise GraphIndexNotReady("the index is not online")
        return await real(collection, *a, **kw)

    graph.get_documents_paginated = not_ready
    await _sweep(graph, producer)
    assert "parked" not in producer.sent and "queued" in producer.sent


@pytest.mark.asyncio
async def test_the_sweep_sends_nothing_of_a_manual_indexing_connector_and_releases_its_parked_records() -> None:
    graph, producer = FakeGraph(), Producer()
    graph.records["r0"] = _parked("r0")

    async def manual(connector_id: str) -> bool:
        return True

    async def unreadable(connector_id: str) -> bool:
        raise RuntimeError("config store down")

    # Unreadable: left as they are, for a later pass.
    assert await _sweep(graph, producer, unreadable) == 0
    assert graph.records["r0"]["reason"] == CONNECTOR_OFF
    # Manual: released as the turn-on releases them (it could not read the mode), never sent.
    assert await _sweep(graph, producer, manual) == 0
    assert producer.sent == []
    assert graph.records["r0"]["indexingStatus"] == ProgressStatus.AUTO_INDEX_OFF.value
    assert graph.records["r0"]["reason"] is None
