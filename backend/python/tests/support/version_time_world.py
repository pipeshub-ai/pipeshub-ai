"""Version times on a real graph store: the scenarios every backend must pass.

Each scenario takes a provider (already bound to the scenario's org on PostgreSQL) and writes through the real
``DataSourceEntitiesProcessor``, as a connector does. ``tests/integration/graph_db/test_source_version_time_real_backends.py``
runs them on Neo4j and ArangoDB and ``tests/integration/graph_db/postgres/test_source_version_time_pg.py`` on PostgreSQL.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import fakeredis.aioredis

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    MimeTypes,
    OriginTypes,
    ProgressStatus,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_processor.storage_cleanup import StorageCleanupHelper
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.core.base.version_time import (
    VersionRead,
    mark_version_time_pending,
    note_version_time_demand,
)
from app.connectors.core.sync.version_time_runner import run_version_times
from app.models.entities import FileRecord, RecordType
from app.models.source_dates import (
    SOURCE_VERSION_PENDING_FIELD,
    SOURCE_VERSION_REVISION_FIELD,
    SOURCE_VERSION_TIME_FIELD,
    VersionTimeState,
    version_time_state,
)
from app.services.graph_db.common.utils import api_record
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.support.in_memory_config import InMemoryConfigService

logger = logging.getLogger("version-time-it")
SAVED = 1_780_000_000_000
NEWER = 1_781_000_000_000
MODIFIED = 1_785_000_000_000


@dataclass
class World:
    graph: Any
    processor: DataSourceEntitiesProcessor
    org_id: str
    connector_id: str

    def file(self, name: str, rev: str | None, **extra: Any) -> FileRecord:  # noqa: ANN401
        now = get_epoch_timestamp_in_ms()
        return FileRecord(
            id=str(uuid.uuid4()), org_id=self.org_id, record_name=name, record_type=RecordType.FILE,
            external_record_id=f"{name}-{self.connector_id}", external_revision_id=rev, version=0,
            origin=OriginTypes.CONNECTOR, connector_name=Connectors.GOOGLE_DRIVE_WORKSPACE, connector_id=self.connector_id,
            created_at=now, updated_at=now, source_created_at=MODIFIED, source_updated_at=MODIFIED, is_file=True,
            mime_type=MimeTypes.PDF.value, indexing_status=ProgressStatus.COMPLETED.value, **extra,
        )

    async def stored(self, name: str) -> dict:
        record = await self.graph.get_record_by_external_id(self.connector_id, f"{name}-{self.connector_id}")
        assert record is not None, name
        doc = await self.graph.get_document(record.id, CollectionNames.RECORDS.value)
        assert doc is not None
        return {**doc, "_key": doc.get("_key") or doc.get("id")}

    async def write(self, record: FileRecord) -> None:
        await self.processor.on_new_records([(record, [])])


class _NoBlobs(StorageCleanupHelper):
    """The storage helper of a world with no stored content: paths as the processor builds them, no blob calls."""

    async def move_record_tree(self, org_id: str, old_path: str, new_path: str, **_: Any) -> dict:  # noqa: ANN401
        return {"moved": 1, "failed": []}


async def seed(graph: Any, org_id: str, connector_id: str) -> World:  # noqa: ANN401
    now = get_epoch_timestamp_in_ms()
    assert await graph.batch_upsert_nodes(
        [{"id": connector_id, "orgId": org_id, "name": "Drive", "type": Connectors.GOOGLE_DRIVE_WORKSPACE.value,
          "appGroup": "Google Workspace", "scope": "team", "isActive": True,
          "createdAtTimestamp": now, "updatedAtTimestamp": now}],
        collection=CollectionNames.APPS.value,
    )
    processor = DataSourceEntitiesProcessor(logger, GraphDataStore(logger, graph), InMemoryConfigService())
    processor.org_id = org_id
    # No blob store here: a move or rename has no stored content to relocate, so the tree move answers "nothing moved".
    processor._storage_cleanup = _NoBlobs(logger, graph, processor.config_service)
    producer = MagicMock()
    producer.send_messages = AsyncMock(side_effect=lambda topic, messages, **_: [True] * len(messages))
    producer.send_message = AsyncMock(return_value=True)
    processor.messaging_producer = producer
    return World(graph, processor, org_id, connector_id)


def _pair(doc: dict) -> tuple:
    return (doc.get(SOURCE_VERSION_TIME_FIELD), doc.get(SOURCE_VERSION_REVISION_FIELD), doc.get(SOURCE_VERSION_PENDING_FIELD))


async def carry_on_every_write_path(w: World) -> None:
    """A fresh pair is stored; the same revision keeps it whatever writes it (a re-sync, a content or metadata update);
    a new revision without a pair drops the time and owes a read; a new pair clears the marker."""
    await w.write(w.file("doc", "r1", source_version_at=SAVED, source_version_revision="r1"))
    assert _pair(await w.stored("doc")) == (SAVED, "r1", None)

    await w.write(w.file("doc", "r1"))
    assert _pair(await w.stored("doc")) == (SAVED, "r1", None)

    same = w.file("doc", "r1")
    await w.processor.on_record_metadata_update(same)
    assert _pair(await w.stored("doc")) == (SAVED, "r1", None)

    await w.processor.on_record_content_update(w.file("doc", "r2"))
    doc = await w.stored("doc")
    assert doc.get(SOURCE_VERSION_TIME_FIELD) is None and doc.get(SOURCE_VERSION_REVISION_FIELD) is None
    assert doc[SOURCE_VERSION_PENDING_FIELD] == MODIFIED
    assert version_time_state(doc) is VersionTimeState.PENDING

    await w.write(w.file("doc", "r2", source_version_at=NEWER, source_version_revision="r2"))
    doc = await w.stored("doc")
    assert _pair(doc) == (NEWER, "r2", None)
    assert version_time_state(doc) is VersionTimeState.TIME


async def a_reader_that_reads_none_writes_no_keys(w: World) -> None:
    """A connector that reads no version times leaves none of the keys on its records."""
    await w.write(w.file("plain", "r1"))
    await w.write(w.file("plain", "r2"))
    doc = await w.stored("plain")
    assert not {SOURCE_VERSION_TIME_FIELD, SOURCE_VERSION_REVISION_FIELD, SOURCE_VERSION_PENDING_FIELD} & {k for k, v in doc.items() if v is not None}


async def empty_revision_never_carries(w: World) -> None:
    await w.write(w.file("blob", "", source_version_at=SAVED, source_version_revision=""))
    await w.write(w.file("blob", ""))
    doc = await w.stored("blob")
    assert doc.get(SOURCE_VERSION_TIME_FIELD) is None
    assert version_time_state(doc) is VersionTimeState.PENDING
    assert "sourceVersionTimestamp" not in api_record(doc)


async def old_writer_revision_change_reads_pending(w: World) -> None:
    """An older image rewrites the revision and knows nothing of the pair: the API serves no time, and the next write by
    this image owes the read, which the pending seek then finds."""
    await w.write(w.file("rolled", "r1", source_version_at=SAVED, source_version_revision="r1"))
    doc = await w.stored("rolled")
    assert api_record(doc)["sourceVersionTimestamp"] == SAVED
    await w.graph.update_node(doc["_key"], CollectionNames.RECORDS.value, {"externalRevisionId": "r2"})
    doc = await w.stored("rolled")
    assert doc[SOURCE_VERSION_TIME_FIELD] == SAVED           # stale, still stored
    assert "sourceVersionTimestamp" not in api_record(doc)    # never served
    assert version_time_state(doc) is VersionTimeState.PENDING
    await w.write(w.file("rolled", "r2"))
    page = await w.graph.get_version_time_pending_page(w.connector_id, 50)
    assert doc["_key"] in {d["_key"] for d in page}


async def carry_on_move_and_rename_paths(w: World) -> None:
    """The two writes that keep a record's id under a new external id carry like any write: a move
    (``on_records_moved``) and a rename stored under the same id (``on_new_records``). The same revision keeps the
    pair; a new one drops the time and owes a read."""
    await w.write(w.file("mv", "r1", source_version_at=SAVED, source_version_revision="r1"))
    key = (await w.stored("mv"))["_key"]

    moved = w.file("mv2", "r1")
    await w.processor.on_records_moved([(f"mv-{w.connector_id}", moved, [])])
    assert _pair(await w.stored("mv2")) == (SAVED, "r1", None)
    assert (await w.stored("mv2"))["_key"] == key

    await w.processor.on_records_moved([(f"mv2-{w.connector_id}", w.file("mv3", "r2"), [])])
    doc = await w.stored("mv3")
    assert doc["_key"] == key
    assert doc.get(SOURCE_VERSION_TIME_FIELD) is None and doc[SOURCE_VERSION_PENDING_FIELD] == MODIFIED

    await w.write(w.file("rn", "r1", source_version_at=SAVED, source_version_revision="r1"))
    key = (await w.stored("rn"))["_key"]
    renamed = w.file("rn2", "r1")
    renamed.id = key
    await w.write(renamed)
    assert (await w.stored("rn2"))["_key"] == key
    assert _pair(await w.stored("rn2")) == (SAVED, "r1", None)

    renamed = w.file("rn3", "r2")
    renamed.id = key
    await w.write(renamed)
    doc = await w.stored("rn3")
    assert doc.get(SOURCE_VERSION_TIME_FIELD) is None and doc[SOURCE_VERSION_PENDING_FIELD] == MODIFIED
    assert version_time_state(doc) is VersionTimeState.PENDING


async def api_serves_only_valid_times(w: World) -> None:
    await w.write(w.file("api", "r1", source_version_at=SAVED, source_version_revision="r1"))
    served = api_record(await w.stored("api"))
    assert served["sourceVersionTimestamp"] == SAVED
    assert SOURCE_VERSION_REVISION_FIELD not in served and SOURCE_VERSION_PENDING_FIELD not in served
    await w.write(w.file("api", "r2"))
    served = api_record(await w.stored("api"))
    assert "sourceVersionTimestamp" not in served
    assert SOURCE_VERSION_REVISION_FIELD not in served and SOURCE_VERSION_PENDING_FIELD not in served


async def pending_seek(w: World, other: World) -> None:
    """One connector's owed records, newest marker first, paged by (marker, key) with ties cut by key; never another
    connector's; the count agrees."""
    for name, at in (("p1", 10), ("p2", 30), ("p3", 20), ("p4", 30), ("done", None)):
        record = w.file(name, "r1")
        if at is None:
            record.source_version_at, record.source_version_revision = SAVED, "r1"
        else:
            mark_version_time_pending(record)
            record.source_version_pending_at = at
        await w.write(record)
    stray = other.file("x", "r1")
    mark_version_time_pending(stray)
    stray.source_version_pending_at = 25
    await other.write(stray)

    keys = {n: (await w.stored(n))["_key"] for n in ("p1", "p2", "p3", "p4")}
    tie = sorted([keys["p2"], keys["p4"]], reverse=True)
    expected = [tie[0], tie[1], keys["p3"], keys["p1"]]
    seen: list[str] = []
    before = None
    while True:
        page = await w.graph.get_version_time_pending_page(w.connector_id, 1, before)
        if not page:
            break
        assert len(page) == 1
        seen.append(page[0]["_key"])
        before = (page[0][SOURCE_VERSION_PENDING_FIELD], page[0]["_key"])
    assert seen == expected
    assert await w.graph.count_version_time_pending(w.connector_id) == 4
    whole = await w.graph.get_version_time_pending_page(w.connector_id, 10)
    assert [d["_key"] for d in whole] == expected
    assert all(d["connectorId"] == w.connector_id for d in whole)


class _Reader:
    """A connector that reads version times: every record's time is SAVED."""

    def __init__(self) -> None:
        self.asked: list[str] = []

    def version_time_budget_key(self) -> str:
        return "test:cred"

    async def read_version_time(self, record_doc: dict) -> VersionRead:
        self.asked.append(record_doc["_key"])
        return VersionRead(VersionTimeState.TIME, SAVED)


async def runner_drains_a_connector(w: World) -> None:
    """The runner on a real store: the marking scan finds records from before version times, the seek reads them, the
    write is bound to the revision read, and the connector is marked drained."""
    for name in ("old1", "old2"):
        await w.write(w.file(name, "r1"))                            # stored before version times: no keys
    moved = w.file("moved", "r1")
    mark_version_time_pending(moved)
    await w.write(moved)
    reader = _Reader()
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)

    original = w.graph.update_node_fields_if_match
    moved_key = (await w.stored("moved"))["_key"]

    async def revision_moves_first(key: str, collection: str, updates: dict, expected: dict, *a: Any, **k: Any) -> bool:  # another writer lands between read and write  # noqa: ANN401
        if key == moved_key and SOURCE_VERSION_REVISION_FIELD in updates:
            await w.graph.update_node(key, CollectionNames.RECORDS.value, {"externalRevisionId": "r9"})
        return await original(key, collection, updates, expected, *a, **k)

    w.graph.update_node_fields_if_match = revision_moves_first
    try:
        summary = await run_version_times(reader, w.connector_id, w.graph, redis=redis)
    finally:
        del w.graph.update_node_fields_if_match
    assert summary is not None and summary["pending"] == 1
    for name in ("old1", "old2"):
        assert version_time_state(await w.stored(name)) is VersionTimeState.TIME
    stale = await w.stored("moved")
    assert stale.get(SOURCE_VERSION_TIME_FIELD) is None and stale[SOURCE_VERSION_PENDING_FIELD] is not None
    app = await w.graph.get_document(w.connector_id, CollectionNames.APPS.value)
    assert app["versionTimeMarkDone"] is True and not app.get("versionTimeBackfilled")
    summary = await run_version_times(reader, w.connector_id, w.graph, redis=redis, now_ms=get_epoch_timestamp_in_ms() + 3_600_000)
    assert summary == {"pending": 0, "readsLastHour": summary["readsLastHour"], "etaMs": 0}
    app = await w.graph.get_document(w.connector_id, CollectionNames.APPS.value)
    assert app["versionTimeBackfilled"] is True


async def demand_lane_is_read_first(w: World) -> None:
    """A record someone opened is read before the newest owed one, on every store (the lane holds ids; each store answers
    the document under its own key name)."""
    for name, at in (("old", 10), ("mid", 20), ("new", 30)):
        record = w.file(name, "r1")
        mark_version_time_pending(record)
        record.source_version_pending_at = at
        await w.write(record)
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    oldest = await w.stored("old")
    await note_version_time_demand([oldest], redis=redis)
    reader = _Reader()
    summary = await run_version_times(reader, w.connector_id, w.graph, redis=redis)
    assert summary is not None, "the run failed"
    assert reader.asked[0] == oldest["_key"], reader.asked
    assert sorted(reader.asked) == sorted([(await w.stored(n))["_key"] for n in ("old", "mid", "new")])
    for name in ("old", "mid", "new"):
        assert version_time_state(await w.stored(name)) is VersionTimeState.TIME, name


async def empty_and_null_revisions_settle_once(w: World) -> None:
    """A record with an empty or missing revision is never read (no read could be bound to it): a marker an older write
    left goes once, the rolling scan never marks it again, and the connector reads as drained."""
    ok = w.file("ok", "r1")
    mark_version_time_pending(ok)
    await w.write(ok)
    keys = {}
    for name, rev in (("e1", ""), ("e2", None)):
        await w.write(w.file(name, rev))
        keys[name] = (await w.stored(name))["_key"]
        # As a build before this rule left it: a marker on a record with no revision.
        await w.graph.update_node(keys[name], CollectionNames.RECORDS.value, {SOURCE_VERSION_PENDING_FIELD: 5})
    reader = _Reader()
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    now = get_epoch_timestamp_in_ms()
    for hour in range(3):
        await run_version_times(reader, w.connector_id, w.graph, redis=redis, now_ms=now + hour * 3_600_000)
    assert reader.asked == [(await w.stored("ok"))["_key"]]
    for name in keys:
        assert (await w.stored(name)).get(SOURCE_VERSION_PENDING_FIELD) is None, name
    assert await w.graph.count_version_time_pending(w.connector_id) == 0
    app = await w.graph.get_document(w.connector_id, CollectionNames.APPS.value)
    assert app["versionTimeBackfilled"] is True


async def drift_is_found_and_read(w: World) -> None:
    """After the connector drained: an older image moves one record's revision (pair left, no marker) and a record comes
    back from the trash with no pair and no marker; neither is written again by this image, and the next runs read both."""
    for name in ("steady", "rolled", "binned"):
        await w.write(w.file(name, "r1"))
    reader = _Reader()
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    await run_version_times(reader, w.connector_id, w.graph, redis=redis)
    app = await w.graph.get_document(w.connector_id, CollectionNames.APPS.value)
    assert app["versionTimeBackfilled"] is True
    rolled, binned = (await w.stored("rolled"))["_key"], (await w.stored("binned"))["_key"]
    await w.graph.update_node(rolled, CollectionNames.RECORDS.value, {"externalRevisionId": "r2"})
    # In the trash the runner drops the marker without a read; restored, the record holds no pair and no marker.
    await w.graph.update_node_fields_if_match(
        binned, CollectionNames.RECORDS.value, {SOURCE_VERSION_PENDING_FIELD: None},
        {"isDeleted": False}, unset=(SOURCE_VERSION_PENDING_FIELD, SOURCE_VERSION_TIME_FIELD, SOURCE_VERSION_REVISION_FIELD),
    )
    reader.asked.clear()
    later = get_epoch_timestamp_in_ms() + 3_600_000
    for i in range(2):
        await run_version_times(reader, w.connector_id, w.graph, redis=redis, now_ms=later + i * 3_600_000)
    assert sorted(reader.asked) == sorted([rolled, binned])
    for name in ("rolled", "binned"):
        assert version_time_state(await w.stored(name)) is VersionTimeState.TIME, name
    assert (await w.stored("rolled"))[SOURCE_VERSION_REVISION_FIELD] == "r2"


DEC_19 = 1_797_638_400_000   # 2026-12-19T00:00:00Z


async def stored_times_are_integers(w: World) -> None:
    """Every time this change stores is an integer epoch ms on the store, and the stated day comes back from the API as the
    same calendar day (formatted in UTC at the edge). An ISO string never reaches the store: the record refuses it."""
    import pydantic

    timed = w.file("timed", "r1", source_version_at=SAVED, source_version_revision="r1", stated_document_at=DEC_19,
                   stated_document_date_via="user")
    owed = w.file("owed", "r1")
    mark_version_time_pending(owed)
    await w.write(timed)
    await w.write(owed)
    stored, pending = await w.stored("timed"), await w.stored("owed")
    for value in (stored[SOURCE_VERSION_TIME_FIELD], stored["statedDocumentTimestamp"], pending[SOURCE_VERSION_PENDING_FIELD]):
        assert type(value) is int, (type(value), value)
    assert stored["statedDocumentTimestamp"] == DEC_19
    assert api_record(stored)["statedDocumentDate"] == "2026-12-19"
    try:
        w.file("text", "r1", stated_document_at="2026-12-19")
    except pydantic.ValidationError:
        pass
    else:
        raise AssertionError("an ISO string was accepted as a stored time")


async def cleanup(w: World) -> None:
    records = await w.graph.get_nodes_by_filters(CollectionNames.RECORDS.value, {"connectorId": w.connector_id}) or []
    await w.graph.delete_nodes_and_edges([r.get("_key") or r.get("id") for r in records], CollectionNames.RECORDS.value)
    await w.graph.delete_nodes_and_edges([w.connector_id], CollectionNames.APPS.value)
