"""Unit tests for vector-store cleanup and reindex jobs."""

import asyncio
import logging
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import EventTypes, ProgressStatus
from app.config.providers.in_memory_store import InMemoryKeyValueStore
from app.modules.indexing.record_diagnostics import (
    WriteKind,
    aql_parts,
    cypher_parts,
    parked_flag,
    reference,
    sql_patch,
)
from app.services.vector_db.collection_epoch import CollectionEpochs
from app.services.vector_db.collection_manifest import (
    CollectionManifestStore,
    ManagedCollection,
)
from app.services.vector_db.rebuild_state import (
    CLEANUP_PHASE_KEY,
    JOB_LOCK_KEY,
    PHASE_CHECKED,
    PHASE_DROPPING,
    PHASE_FAILED,
    PHASE_READY,
    RebuildJobLock,
    get_cleanup_phase,
    set_cleanup_phase,
)
from app.utils.user_errors import CONNECTOR_OFF


def _config() -> ConfigurationService:
    log = logging.getLogger("rebuild-test")
    return ConfigurationService(log, InMemoryKeyValueStore(log))


async def _config_with(*names: str) -> ConfigurationService:
    """A configuration service whose manifest lists these records collections."""
    config = _config()
    manifest = CollectionManifestStore(config, logging.getLogger("rebuild-test"))
    for name in names:
        await manifest.record(ManagedCollection(name, "records", 4, "s"))
    return config


def _asked(event: dict) -> bool:
    """Whether the event only asks if the drop can succeed."""
    return bool(event["payload"].get("checkOnly"))


class FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.expiry: dict[str, float] = {}

    def _purge_expired(self, key: str) -> None:
        deadline = self.expiry.get(key)
        if deadline is not None and time.monotonic() >= deadline:
            self.store.pop(key, None)
            self.expiry.pop(key, None)

    async def set(self, key, value, nx=False, xx=False, ex=None, get=False):
        self._purge_expired(key)
        previous = self.store.get(key)
        exists = key in self.store
        if nx and exists:
            return previous if get else None
        if xx and not exists:
            return previous if get else None
        self.store[key] = value
        if ex is not None:
            self.expiry[key] = time.monotonic() + int(ex)
        else:
            self.expiry.pop(key, None)
        return previous if get else True

    async def get(self, key):
        self._purge_expired(key)
        return self.store.get(key)

    async def eval(self, script, _numkeys, *args):
        key = args[0]
        token = str(args[1])
        self._purge_expired(key)
        if self.store.get(key) != token:
            return 0
        if "expire" in script:
            self.expiry[key] = time.monotonic() + int(args[2])
            return 1
        del self.store[key]
        self.expiry.pop(key, None)
        return 1

    async def aclose(self):
        return None


@pytest.mark.asyncio
async def test_rebuild_lock_is_single_flight():
    redis = FakeRedis()
    first = RebuildJobLock(redis, token="a")
    second = RebuildJobLock(redis, token="b")
    assert await first.try_acquire() is True
    assert await second.try_acquire() is False
    await first.release()
    assert JOB_LOCK_KEY not in redis.store
    assert await second.try_acquire() is True


@pytest.mark.asyncio
async def test_rebuild_lock_refresh_only_extends_owned_lease():
    redis = FakeRedis()
    owner = RebuildJobLock(redis, token="a", ttl_seconds=30)
    other = RebuildJobLock(redis, token="b", ttl_seconds=30)

    assert await owner.refresh() is False
    assert JOB_LOCK_KEY not in redis.store

    assert await owner.try_acquire() is True
    redis.expiry[JOB_LOCK_KEY] = time.monotonic() + 1
    assert await owner.refresh() is True
    assert redis.store[JOB_LOCK_KEY] == "a"
    assert redis.expiry[JOB_LOCK_KEY] > time.monotonic() + 10

    token_before = redis.store[JOB_LOCK_KEY]
    expiry_before = redis.expiry[JOB_LOCK_KEY]
    assert await other.refresh() is False
    assert redis.store[JOB_LOCK_KEY] == token_before
    assert redis.expiry[JOB_LOCK_KEY] == expiry_before

    redis.expiry[JOB_LOCK_KEY] = time.monotonic() - 1
    assert await owner.refresh() is False
    assert JOB_LOCK_KEY not in redis.store


@pytest.mark.asyncio
async def test_cleanup_phase_roundtrip():
    redis = FakeRedis()
    assert await get_cleanup_phase(redis) is None
    await set_cleanup_phase(redis, PHASE_DROPPING)
    assert await get_cleanup_phase(redis) == PHASE_DROPPING
    assert redis.store[CLEANUP_PHASE_KEY] == PHASE_DROPPING


@pytest.mark.asyncio
async def test_list_rebuild_apps_skips_deleting():
    from app.connectors.services.vector_store_rebuild import list_rebuild_apps

    graph = AsyncMock()
    graph.get_all_orgs = AsyncMock(return_value=[{"_key": "org-1"}])
    graph.get_org_apps = AsyncMock(
        return_value=[
            {"_key": "app-live", "status": "ACTIVE"},
            {"_key": "app-dead", "status": "DELETING"},
            {"id": "app-no-status"},
        ]
    )

    pairs = await list_rebuild_apps(graph)
    assert pairs == [("org-1", "app-live"), ("org-1", "app-no-status")]
    graph.get_all_orgs.assert_awaited_once_with(active=False)
    graph.get_org_apps.assert_awaited_once_with("org-1", active_only=False)


@pytest.mark.asyncio
async def test_cleanup_publishes_delete_event_only():
    from app.connectors.services.vector_store_rebuild import start_vector_store_cleanup

    redis = FakeRedis()
    lock = RebuildJobLock(redis, token="cleanup")
    await lock.try_acquire()

    graph = AsyncMock()
    graph.get_all_orgs = AsyncMock(return_value=[{"_key": "org-1"}])
    graph.get_org_apps = AsyncMock(return_value=[{"_key": "app-1"}])
    graph.reset_indexing_status_for_connector = AsyncMock()
    # Nothing queued: the job re-checks for in-flight indexing before dropping.
    graph.get_records_by_status = AsyncMock(return_value=[])

    kafka = AsyncMock()

    async def _publish(topic, event):
        redis.store[CLEANUP_PHASE_KEY] = PHASE_CHECKED if _asked(event) else PHASE_READY
        return True

    kafka.publish_event = AsyncMock(side_effect=_publish)

    await start_vector_store_cleanup(
        logger=MagicMock(),
        config_service=_config(),
        graph_provider=graph,
        kafka_service=kafka,
        lock=lock,
        redis=redis,
        org_id="org-1",
        user_id="user-1",
        apps=[("org-1", "app-1")],
    )

    event = kafka.publish_event.await_args.args[1]
    assert event["eventType"] == EventTypes.DELETE_VECTOR_COLLECTION.value
    # Once before the drop and once after it is confirmed.
    assert graph.reset_indexing_status_for_connector.await_count == 2
    # AUTO_INDEX_OFF stays parked: NOT_STARTED would let the stranded sweep index it (CC-T07-F1).
    graph.reset_indexing_status_for_connector.assert_awaited_with(
        "app-1",
        ProgressStatus.NOT_STARTED.value,
        exclude_statuses=["IN_PROGRESS", "EMPTY", "PASSWORD_PROTECTED", "AUTO_INDEX_OFF", "ENABLE_MULTIMODAL_MODELS", "FILE_TYPE_NOT_SUPPORTED"],
    )
    assert JOB_LOCK_KEY not in redis.store


@pytest.mark.asyncio
async def test_cleanup_timeout_does_not_page_records():
    from app.connectors.services import vector_store_rebuild as rebuild

    redis = FakeRedis()
    lock = RebuildJobLock(redis, token="cleanup")
    await lock.try_acquire()
    graph = AsyncMock()
    graph.get_all_orgs = AsyncMock(return_value=[])
    graph.get_records_by_status = AsyncMock(return_value=[])
    kafka = AsyncMock()
    kafka.publish_event = AsyncMock(return_value=True)

    with patch.object(rebuild, "_delete_wait_seconds", return_value=0):
        with pytest.raises(TimeoutError):
            await rebuild.start_vector_store_cleanup(
                logger=MagicMock(),
                config_service=_config(),
                graph_provider=graph,
                kafka_service=kafka,
                lock=lock,
                redis=redis,
                apps=[],
                org_id="org-1",
                user_id="user-1",
            )

    graph.get_records_by_status.assert_not_awaited()


@pytest.mark.asyncio
async def test_reindex_pages_and_sets_vector_db_only():
    from app.connectors.services import vector_store_rebuild as rebuild

    redis = FakeRedis()
    lock = RebuildJobLock(redis, token="reindex")
    await lock.try_acquire()

    rec1 = MagicMock(id="r1", is_placeholder=False)
    rec2 = MagicMock(id="r2", is_placeholder=False)
    graph = AsyncMock()
    graph.get_all_orgs = AsyncMock(return_value=[{"_key": "org-1"}])
    graph.get_org_apps = AsyncMock(return_value=[{"_key": "app-1"}])
    graph.reset_indexing_status_for_connector = AsyncMock()
    graph.get_records_by_status = AsyncMock(side_effect=[[rec1, rec2], []])

    processor = AsyncMock()
    processor.initialize = AsyncMock()
    processor.reindex_existing_records = AsyncMock()

    with (
        patch.object(rebuild, "DataSourceEntitiesProcessor", return_value=processor),
        patch.object(rebuild, "_page_size", return_value=2),
    ):
        await rebuild.start_vector_store_reindex(
            logger=MagicMock(),
            graph_provider=graph,
            data_store_provider=MagicMock(),
            config_service=MagicMock(),
            lock=lock,
            redis=redis,
            apps=[("org-1", "app-1")],
        )

    processor.reindex_existing_records.assert_awaited_once_with(
        [rec1, rec2], vector_db_only=True, unconfirmed=set()
    )
    # An empty one has no text to embed again.
    for page in graph.get_records_by_status.await_args_list:
        assert page.kwargs["exclude_statuses"] == [ProgressStatus.IN_PROGRESS.value, ProgressStatus.EMPTY.value]
    assert JOB_LOCK_KEY not in redis.store


@pytest.mark.asyncio
async def test_reindex_leaves_never_indexed_parked_records_alone() -> None:
    """A manual-indexing record with no indexed copy is not queued or embedded by a reindex (CC-T07-F1).

    "Parse now" gives such a record a virtualRecordId without indexing it, so only
    the indexed copy counts.
    """
    from app.connectors.services import vector_store_rebuild as rebuild

    redis = FakeRedis()
    lock = RebuildJobLock(redis, token="reindex")
    await lock.try_acquire()

    off = ProgressStatus.AUTO_INDEX_OFF.value
    parked = MagicMock(id="r1", is_placeholder=False, virtual_record_id=None, indexing_status=off)
    parked_indexed = MagicMock(
        id="r2", is_placeholder=False, is_internal=False, virtual_record_id="v2", indexing_status=off,
    )
    parsed_only = MagicMock(id="r4", is_placeholder=False, virtual_record_id="v4", indexing_status=off)
    pending = MagicMock(
        id="r3", is_placeholder=False, virtual_record_id=None,
        indexing_status=ProgressStatus.NOT_STARTED.value,
    )
    graph = AsyncMock()
    graph.reset_indexing_status_for_connector = AsyncMock()
    graph.get_records_by_status = AsyncMock(
        side_effect=[[parked, parsed_only, parked_indexed, pending]]
    )
    stored = {
        "r2": {"indexingStatus": off, "virtualRecordId": "v2", "hasIndexedCopy": True},
        "r4": {"indexingStatus": off, "virtualRecordId": "v4", "parseNowStatus": "STORED"},
    }
    graph.get_document = AsyncMock(side_effect=lambda key, _collection, **_: stored[key])

    processor = AsyncMock()
    processor.initialize = AsyncMock()
    processor.reindex_existing_records = AsyncMock(return_value=["r2", "r3"])

    with (
        patch.object(rebuild, "DataSourceEntitiesProcessor", return_value=processor),
        patch.object(rebuild, "_page_size", return_value=10),
    ):
        await rebuild.start_vector_store_reindex(
            logger=MagicMock(),
            graph_provider=graph,
            data_store_provider=AsyncMock(),
            config_service=MagicMock(),
            lock=lock,
            redis=redis,
            apps=[("org-1", "app-1")],
        )

    processor.reindex_existing_records.assert_awaited_once_with(
        [parked_indexed, pending], vector_db_only=True, unconfirmed=set()
    )
    graph.reset_indexing_status_for_connector.assert_awaited_once_with(
        "app-1",
        ProgressStatus.NOT_STARTED.value,
        exclude_statuses=["IN_PROGRESS", "EMPTY", "PASSWORD_PROTECTED", off, "ENABLE_MULTIMODAL_MODELS", "FILE_TYPE_NOT_SUPPORTED"],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("published", "lookup", "write_errors", "failures", "left"),
    [
        pytest.param(["r1", "r3", "r5"], set(), {}, [], {"r1": "QUEUED", "r5": "QUEUED"}, id="sent"),
        pytest.param(["r3", "r5"], {"r1"}, {}, ["r1"], {"r1": "OFF", "r5": "QUEUED"}, id="parked-not-sent"),
        pytest.param(["r3", "r5"], set(), {}, [], {"r1": "OFF", "r5": "QUEUED"}, id="parked-deleted-meanwhile"),
        pytest.param(
            ["r3", "r5"], ConnectionError("store down"), {}, ["r1"], {"r1": "OFF", "r5": "QUEUED"}, id="lookup-fails",
        ),
        # No QUEUED mark, no event: a cleanup never runs under an event the busy gate cannot see.
        pytest.param(
            ["r1", "r3", "r5"], {"r1", "r5"}, {"QUEUED"}, ["r1", "r5"], {"r1": "OFF", "r5": "OFF"},
            id="queued-write-fails",
        ),
        # An unsent record that cannot be parked again stays QUEUED, which holds cleanup back.
        pytest.param(
            ["r3", "r5"], {"r1"}, {"OFF"}, ["r1"], {"r1": "QUEUED", "r5": "QUEUED"}, id="park-again-fails",
        ),
    ],
)
async def test_reindex_marks_parked_records_queued_before_it_sends_them(
    published: list[str], lookup: set[str] | Exception, write_errors: set[str], failures: list[str],
    left: dict[str, str],
) -> None:
    """A parked record's event is only sent once it is QUEUED, and what was not sent is parked again."""
    from app.connectors.services import vector_store_rebuild as rebuild

    redis = FakeRedis()
    lock = RebuildJobLock(redis, token="reindex")
    await lock.try_acquire()

    off, queued = ProgressStatus.AUTO_INDEX_OFF.value, ProgressStatus.QUEUED.value
    names = {"QUEUED": queued, "OFF": off}
    stored = {"r1": off, "r5": off}
    tokens: dict[str, str] = {}
    sent_while: dict[str, str] = {}

    async def write_if_match(_collection: str, rows: list[tuple[str, dict, dict]]) -> list[str]:
        if any(names[n] == rows[0][1]["indexingStatus"] for n in write_errors):
            raise ConnectionError("store down")
        return _apply_if_match(stored, tokens, rows)

    async def reindex(records: list, **_: object) -> list[str]:
        sent_while.update({r.id: stored[r.id] for r in records if r.id in stored})
        return [r.id for r in records if r.id in published]

    def record(record_id: str, status: str, vrid: str | None) -> MagicMock:
        return MagicMock(
            id=record_id, is_placeholder=False, is_internal=False, virtual_record_id=vrid, indexing_status=status,
        )

    graph = AsyncMock()
    # One page per connector; the second shows a failure in the first does not stop the job.
    graph.get_records_by_status = AsyncMock(side_effect=[
        [record("r1", off, "v1"), record("r2", off, None), record("r3", ProgressStatus.NOT_STARTED.value, None)],
        [record("r5", off, "v5")],
    ])

    async def existing(_collection: str, ids: list[str]) -> set[str]:
        if isinstance(lookup, Exception):
            raise lookup
        return lookup & set(ids)

    graph.get_existing_keys = existing
    graph.get_document = AsyncMock(return_value={"indexingStatus": off, "hasIndexedCopy": True})
    graph.update_nodes_fields_if_match = write_if_match
    data_store = AsyncMock()
    processor = AsyncMock()
    processor.reindex_existing_records = reindex

    with (
        patch.object(rebuild, "DataSourceEntitiesProcessor", return_value=processor),
        patch.object(rebuild, "_page_size", return_value=10),
    ):
        job = rebuild.start_vector_store_reindex(
            logger=MagicMock(),
            graph_provider=graph,
            data_store_provider=data_store,
            config_service=MagicMock(),
            lock=lock,
            redis=redis,
            apps=[("org-1", "app-1"), ("org-1", "app-2")],
        )
        if failures:
            with pytest.raises(RuntimeError, match=rf"{len(failures)} manual-indexing record\(s\) \({', '.join(failures)}\)"):
                await job
        else:
            await job

    assert set(sent_while.values()) <= {queued}
    assert stored == {record_id: names[status] for record_id, status in left.items()}
    assert JOB_LOCK_KEY not in redis.store


def _apply_if_match(
    statuses: dict[str, str], tokens: dict[str, str], rows: list[tuple[str, dict, dict]], reasons: dict[str, str] | None = None,
) -> list[str]:
    """``update_nodes_fields_if_match`` over two dicts: status and rebuild claim per record id."""
    changed = []
    for record_id, updates, expected in rows:
        held = {"indexingStatus": statuses.get(record_id), "rebuildClaimToken": tokens.get(record_id), "reason": (reasons or {}).get(record_id)}
        if any(held[field] != value for field, value in expected.items()):
            continue
        statuses[record_id] = updates["indexingStatus"]
        if "rebuildClaimToken" in updates:
            tokens[record_id] = updates["rebuildClaimToken"]
        changed.append(record_id)
    return changed


def _parked(record_id: str) -> MagicMock:
    return MagicMock(id=record_id, is_internal=False, indexing_status=ProgressStatus.AUTO_INDEX_OFF.value)


def _parked_graph(statuses: dict[str, str], tokens: dict[str, str]) -> AsyncMock:
    graph = AsyncMock()
    graph.get_document = AsyncMock(return_value={"indexingStatus": ProgressStatus.AUTO_INDEX_OFF.value})
    graph.get_existing_keys = AsyncMock(side_effect=lambda _collection, ids: set(ids))
    graph.update_nodes_fields_if_match = AsyncMock(
        side_effect=lambda _collection, rows: _apply_if_match(statuses, tokens, rows)
    )
    return graph


@pytest.mark.asyncio
async def test_reindex_parks_records_again_when_the_publish_raises() -> None:
    from app.connectors.services import vector_store_rebuild as rebuild

    off = ProgressStatus.AUTO_INDEX_OFF.value
    tokens, statuses = {}, {"r1": off}
    processor = AsyncMock()
    processor.reindex_existing_records = AsyncMock(side_effect=ConnectionError("broker down"))

    with pytest.raises(ConnectionError):
        await rebuild._reindex_page(
            processor, _parked_graph(statuses, tokens), AsyncMock(), MagicMock(), [_parked("r1")],
        )

    assert statuses == {"r1": off}


@pytest.mark.asyncio
async def test_a_record_of_a_turned_off_connector_is_parked_again_with_its_reason() -> None:
    """The mark that a turn-on looks for is set only by a write with both; a record that is off for another reason gets none."""
    from app.connectors.services import vector_store_rebuild as rebuild

    off = ProgressStatus.AUTO_INDEX_OFF.value
    tokens, statuses, parked_with = {}, {"r1": off, "r2": off}, {}

    def write(_collection: str, rows: list[tuple[str, dict, dict]]) -> list[str]:
        applied = _apply_if_match(statuses, tokens, rows, {"r1": CONNECTOR_OFF})
        parked_with.update({key: parked_flag(updates) for key, updates, _ in rows if key in applied})
        return applied

    graph = _parked_graph(statuses, tokens)
    graph.update_nodes_fields_if_match = AsyncMock(side_effect=write)
    processor = AsyncMock()
    processor.reindex_existing_records = AsyncMock(side_effect=ConnectionError("broker down"))

    with pytest.raises(ConnectionError):
        await rebuild._reindex_page(processor, graph, AsyncMock(), MagicMock(), [_parked("r1"), _parked("r2")])

    assert statuses == {"r1": off, "r2": off}
    assert parked_with == {"r1": {"parkedWhileOff": True}, "r2": {}}


@pytest.mark.asyncio
async def test_reindex_keeps_records_queued_when_the_send_outcome_is_unknown() -> None:
    """An event that may have reached the broker keeps the busy state; a definitely unsent one is parked."""
    from app.connectors.services import vector_store_rebuild as rebuild

    off, queued = ProgressStatus.AUTO_INDEX_OFF.value, ProgressStatus.QUEUED.value
    tokens, statuses = {}, {"r1": off, "r2": off}

    async def reindex(_records: list, *, unconfirmed: set[str], **_: object) -> list[str]:
        unconfirmed.add("r1")
        return []

    processor = AsyncMock()
    processor.reindex_existing_records = reindex

    failed = await rebuild._reindex_page(
        processor, _parked_graph(statuses, tokens), AsyncMock(), MagicMock(), [_parked("r1"), _parked("r2")],
    )

    assert statuses == {"r1": queued, "r2": off}
    assert failed == ["r1", "r2"]


@pytest.mark.asyncio
async def test_reindex_keeps_records_queued_when_cancelled_during_the_send() -> None:
    from app.connectors.services import vector_store_rebuild as rebuild

    off, queued = ProgressStatus.AUTO_INDEX_OFF.value, ProgressStatus.QUEUED.value
    tokens, statuses = {}, {"r1": off}
    processor = AsyncMock()
    processor.reindex_existing_records = AsyncMock(side_effect=asyncio.CancelledError())

    with pytest.raises(asyncio.CancelledError):
        await rebuild._reindex_page(
            processor, _parked_graph(statuses, tokens), AsyncMock(), MagicMock(), [_parked("r1")],
        )

    assert statuses == {"r1": queued}


@pytest.mark.asyncio
async def test_reindex_parks_records_again_when_cancelled_while_claiming() -> None:
    """The claim landed but its reply never came back: nothing was sent, so the records are parked again."""
    from app.connectors.services import vector_store_rebuild as rebuild

    off = ProgressStatus.AUTO_INDEX_OFF.value
    tokens, statuses = {}, {"r1": off, "r2": off}
    graph = _parked_graph(statuses, tokens)
    calls = 0

    def write(_collection: str, rows: list[tuple[str, dict, dict]]) -> list[str]:
        nonlocal calls
        calls += 1
        applied = _apply_if_match(statuses, tokens, rows)
        if calls == 1:
            raise asyncio.CancelledError
        return applied

    graph.update_nodes_fields_if_match = AsyncMock(side_effect=write)
    processor = AsyncMock()

    with pytest.raises(asyncio.CancelledError):
        await rebuild._reindex_page(processor, graph, AsyncMock(), MagicMock(), [_parked("r1"), _parked("r2")])

    assert statuses == {"r1": off, "r2": off}
    processor.reindex_existing_records.assert_not_awaited()


@pytest.mark.asyncio
async def test_reindex_does_not_park_a_record_another_request_queued_in_the_same_millisecond() -> None:
    """The claim fails after landing, and a single-record reindex queues r1 before the rollback.

    The clock is frozen, so both writes carry the same queue time: only the claim token tells them apart.
    """
    from app.connectors.services import vector_store_rebuild as rebuild

    off, queued = ProgressStatus.AUTO_INDEX_OFF.value, ProgressStatus.QUEUED.value
    records = {record_id: {"indexingStatus": off} for record_id in ("r1", "r2")}
    calls = 0

    def write(_collection: str, rows: list[tuple[str, dict, dict]]) -> list[str]:
        nonlocal calls
        calls += 1
        changed = []
        for record_id, updates, expected in rows:
            record = records[record_id]
            if all(record.get(field) == value for field, value in expected.items()):
                record.update(updates)
                changed.append(record_id)
        if calls == 1:
            # What the other request's status writes do: the run patch of each removes the claim.
            record = records["r1"]
            for status in (ProgressStatus.NOT_STARTED.value, queued):
                record.update(reference(record, WriteKind.STATUS_VAR, 1000, status=status), indexingStatus=status)
            raise ConnectionError("reply lost")
        return changed

    graph = _parked_graph({}, {})
    graph.update_nodes_fields_if_match = AsyncMock(side_effect=write)
    processor = AsyncMock()

    with patch.object(rebuild, "get_epoch_timestamp_in_ms", return_value=1000):
        await rebuild._reindex_page(processor, graph, AsyncMock(), MagicMock(), [_parked("r1"), _parked("r2")])

    assert records["r1"]["queuedAtTimestamp"] == records["r2"]["queuedAtTimestamp"] == 1000
    assert records["r1"]["indexingStatus"] == queued
    assert records["r2"]["indexingStatus"] == off
    processor.reindex_existing_records.assert_not_awaited()


@pytest.mark.parametrize("kind", list(WriteKind))
def test_every_run_patch_removes_a_rebuild_claim(kind: WriteKind) -> None:
    claimed = {"indexingStatus": ProgressStatus.QUEUED.value, "rebuildClaimToken": "t"}

    patched = reference(claimed, kind, 1000, status=ProgressStatus.QUEUED.value)

    assert patched["rebuildClaimToken"] is None
    for statement in (aql_parts("doc", kind)[1], cypher_parts("n", kind)[1], sql_patch("doc", kind)):
        assert "rebuildClaimToken" in statement


@pytest.mark.asyncio
async def test_reindex_goes_on_past_a_parked_record_it_cannot_read() -> None:
    from app.connectors.services import vector_store_rebuild as rebuild

    redis = FakeRedis()
    lock = RebuildJobLock(redis, token="reindex")
    await lock.try_acquire()
    off = ProgressStatus.AUTO_INDEX_OFF.value
    unreadable = MagicMock(id="r1", is_placeholder=False, is_internal=False, virtual_record_id="v1", indexing_status=off)
    other = MagicMock(
        id="r2", is_placeholder=False, is_internal=False, virtual_record_id="v2",
        indexing_status=ProgressStatus.NOT_STARTED.value,
    )
    graph = AsyncMock()
    graph.get_records_by_status = AsyncMock(return_value=[unreadable, other])
    graph.get_document = AsyncMock(side_effect=ConnectionError("store down"))
    processor = AsyncMock()
    processor.reindex_existing_records = AsyncMock(return_value=["r2"])

    with (
        patch.object(rebuild, "DataSourceEntitiesProcessor", return_value=processor),
        patch.object(rebuild, "_page_size", return_value=10),
        pytest.raises(RuntimeError, match=r"1 manual-indexing record\(s\) \(r1\)"),
    ):
        await rebuild.start_vector_store_reindex(
            logger=MagicMock(), graph_provider=graph, data_store_provider=AsyncMock(), config_service=MagicMock(),
            lock=lock, redis=redis, apps=[("org-1", "app-1")],
        )

    processor.reindex_existing_records.assert_awaited_once_with([other], vector_db_only=True, unconfirmed=set())


@pytest.mark.asyncio
async def test_deleting_apps_are_never_listed_for_rebuild():
    """DELETING apps are filtered where the list is built.

    Both jobs now act on the list the API gated on, so the skip has to hold in
    list_rebuild_apps — a job handed a DELETING app would happily process it.
    """
    from app.connectors.services import vector_store_rebuild as rebuild

    graph = AsyncMock()
    graph.get_all_orgs = AsyncMock(return_value=[{"_key": "org-1"}])
    graph.get_org_apps = AsyncMock(
        return_value=[
            {"_key": "gone", "status": "DELETING"},
            {"_key": "live", "status": "ACTIVE"},
        ]
    )

    apps = await rebuild.list_rebuild_apps(graph)

    assert apps == [("org-1", "live")]


@pytest.mark.asyncio
async def test_reindex_processes_only_the_apps_it_was_given():
    from app.connectors.services import vector_store_rebuild as rebuild

    redis = FakeRedis()
    lock = RebuildJobLock(redis, token="reindex")
    await lock.try_acquire()
    graph = AsyncMock()
    graph.reset_indexing_status_for_connector = AsyncMock()
    graph.get_records_by_status = AsyncMock(return_value=[])
    processor = AsyncMock()
    processor.initialize = AsyncMock()

    with patch.object(rebuild, "DataSourceEntitiesProcessor", return_value=processor):
        await rebuild.start_vector_store_reindex(
            logger=MagicMock(),
            graph_provider=graph,
            data_store_provider=MagicMock(),
            config_service=MagicMock(),
            lock=lock,
            redis=redis,
            apps=[],
        )

    graph.reset_indexing_status_for_connector.assert_not_awaited()
    graph.get_records_by_status.assert_not_awaited()
    processor.reindex_existing_records.assert_not_awaited()


@pytest.mark.asyncio
async def test_accept_cleanup_requires_admin():
    from fastapi import HTTPException

    from app.connectors.api.router import _accept_vector_store_job

    request = MagicMock()
    request.state.user = {"userId": "u", "orgId": "o", "role": "member"}
    with patch("app.connectors.api.router.is_request_admin", return_value=False):
        with pytest.raises(HTTPException) as exc:
            await _accept_vector_store_job(
                request, operation="cleanup", kafka_service=MagicMock()
            )
    assert exc.value.status_code == 403


def _admin_rebuild_request():
    request = MagicMock()
    request.state.user = {"userId": "u", "orgId": "o", "role": "admin"}
    container = MagicMock()
    container.logger.return_value = MagicMock()
    container.config_service.return_value = MagicMock()
    container.data_store = AsyncMock(return_value=MagicMock())
    request.app.container = container
    request.app.state.graph_provider = MagicMock()
    return request


async def _close_coro_and_accept(coro):
    if hasattr(coro, "close"):
        coro.close()
    return True


@pytest.mark.asyncio
async def test_accept_conflicts_when_lock_held():
    from fastapi import HTTPException

    from app.connectors.api.router import _accept_vector_store_job
    from app.connectors.services.vector_store_rebuild import VectorStoreRebuildBusyError

    with (
        patch("app.connectors.api.router.is_request_admin", return_value=True),
        # These tests cover accept/409 semantics; the in-flight gate has its own.
        patch(
            "app.connectors.api.router.list_rebuild_apps",
            new_callable=AsyncMock,
            return_value=[],
        ),
        patch(
            "app.connectors.api.router.assert_no_indexing_in_flight",
            new_callable=AsyncMock,
        ),
        patch(
            "app.connectors.api.router.acquire_rebuild_lock",
            side_effect=VectorStoreRebuildBusyError("busy"),
        ),
    ):
        with pytest.raises(HTTPException) as exc:
            await _accept_vector_store_job(
                _admin_rebuild_request(),
                operation="cleanup",
                kafka_service=MagicMock(),
            )
    assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_reindex_conflicts_while_cleanup_dropping():
    from fastapi import HTTPException

    from app.connectors.api.router import _accept_vector_store_job
    from app.services.vector_db.rebuild_state import PHASE_DROPPING

    lock = AsyncMock()
    redis = AsyncMock()
    with (
        patch("app.connectors.api.router.is_request_admin", return_value=True),
        # These tests cover accept/409 semantics; the in-flight gate has its own.
        patch(
            "app.connectors.api.router.list_rebuild_apps",
            new_callable=AsyncMock,
            return_value=[],
        ),
        patch(
            "app.connectors.api.router.assert_no_indexing_in_flight",
            new_callable=AsyncMock,
        ),
        patch(
            "app.connectors.api.router.acquire_rebuild_lock",
            new_callable=AsyncMock,
            return_value=(lock, redis),
        ),
        patch(
            "app.connectors.api.router.get_cleanup_phase",
            new_callable=AsyncMock,
            return_value=PHASE_DROPPING,
        ),
        patch(
            "app.connectors.api.router.release_rebuild_lock",
            new_callable=AsyncMock,
        ) as release,
    ):
        with pytest.raises(HTTPException) as exc:
            await _accept_vector_store_job(
                _admin_rebuild_request(),
                operation="reindex",
                kafka_service=MagicMock(),
            )
    assert exc.value.status_code == 409
    release.assert_awaited_once()


@pytest.mark.asyncio
async def test_accept_cleanup_returns_accepted_payload():
    from app.connectors.api.router import _accept_vector_store_job

    with (
        patch("app.connectors.api.router.is_request_admin", return_value=True),
        # These tests cover accept/409 semantics; the in-flight gate has its own.
        patch(
            "app.connectors.api.router.list_rebuild_apps",
            new_callable=AsyncMock,
            return_value=[],
        ),
        patch(
            "app.connectors.api.router.assert_no_indexing_in_flight",
            new_callable=AsyncMock,
        ),
        patch(
            "app.connectors.api.router.acquire_rebuild_lock",
            new_callable=AsyncMock,
            return_value=(AsyncMock(), AsyncMock()),
        ),
        patch(
            "app.connectors.api.router.schedule_vector_store_job_async",
            new_callable=AsyncMock,
            side_effect=_close_coro_and_accept,
        ),
    ):
        result = await _accept_vector_store_job(
            _admin_rebuild_request(),
            operation="cleanup",
            kafka_service=MagicMock(),
        )
    assert result == {"accepted": True, "operation": "cleanup"}


@pytest.mark.asyncio
async def test_accept_reindex_returns_accepted_payload():
    from app.connectors.api.router import _accept_vector_store_job

    with (
        patch("app.connectors.api.router.is_request_admin", return_value=True),
        # These tests cover accept/409 semantics; the in-flight gate has its own.
        patch(
            "app.connectors.api.router.list_rebuild_apps",
            new_callable=AsyncMock,
            return_value=[],
        ),
        patch(
            "app.connectors.api.router.assert_no_indexing_in_flight",
            new_callable=AsyncMock,
        ),
        patch(
            "app.connectors.api.router.acquire_rebuild_lock",
            new_callable=AsyncMock,
            return_value=(AsyncMock(), AsyncMock()),
        ),
        patch(
            "app.connectors.api.router.get_cleanup_phase",
            new_callable=AsyncMock,
            return_value=PHASE_READY,
        ),
        patch(
            "app.connectors.api.router.schedule_vector_store_job_async",
            new_callable=AsyncMock,
            side_effect=_close_coro_and_accept,
        ),
    ):
        result = await _accept_vector_store_job(
            _admin_rebuild_request(),
            operation="reindex",
            kafka_service=MagicMock(),
        )
    assert result == {"accepted": True, "operation": "reindex"}


@pytest.mark.asyncio
async def test_accept_conflicts_when_in_process_task_running():
    from fastapi import HTTPException

    from app.connectors.api.router import _accept_vector_store_job

    release = AsyncMock()
    with (
        patch("app.connectors.api.router.is_request_admin", return_value=True),
        # These tests cover accept/409 semantics; the in-flight gate has its own.
        patch(
            "app.connectors.api.router.list_rebuild_apps",
            new_callable=AsyncMock,
            return_value=[],
        ),
        patch(
            "app.connectors.api.router.assert_no_indexing_in_flight",
            new_callable=AsyncMock,
        ),
        patch(
            "app.connectors.api.router.acquire_rebuild_lock",
            new_callable=AsyncMock,
            return_value=(AsyncMock(), AsyncMock()),
        ),
        patch(
            "app.connectors.api.router.schedule_vector_store_job_async",
            new_callable=AsyncMock,
            side_effect=lambda coro: coro.close() or False,
        ),
        patch(
            "app.connectors.api.router.release_rebuild_lock",
            new_callable=AsyncMock,
            side_effect=release,
        ),
    ):
        with pytest.raises(HTTPException) as exc:
            await _accept_vector_store_job(
                _admin_rebuild_request(),
                operation="cleanup",
                kafka_service=MagicMock(),
            )
    assert exc.value.status_code == 409
    release.assert_awaited_once()


# ── In-flight indexing gate ──


@pytest.mark.asyncio
async def test_gate_refuses_when_records_are_queued():
    """A rebuild during live indexing corrupts silently.

    Cleanup wipes points a concurrent run just wrote, and that record stays
    COMPLETED because the status reset deliberately skips IN_PROGRESS — so
    nothing ever re-indexes it.
    """
    from app.connectors.services import vector_store_rebuild as rebuild

    graph = AsyncMock()
    graph.get_records_by_status = AsyncMock(return_value=[MagicMock()])

    with patch.object(rebuild, "get_coordinator", return_value=MagicMock(active_keys=MagicMock(return_value=[]))):
        with pytest.raises(rebuild.VectorStoreRebuildConflictError, match="queued"):
            await rebuild.assert_no_indexing_in_flight(graph, [("org-1", "app-1")])


@pytest.mark.asyncio
async def test_gate_refuses_while_a_connector_sync_runs():
    from app.connectors.services import vector_store_rebuild as rebuild

    graph = AsyncMock()
    graph.get_records_by_status = AsyncMock(return_value=[])

    with patch.object(rebuild, "get_coordinator", return_value=MagicMock(active_keys=MagicMock(return_value=["drive-1"]))):
        with pytest.raises(rebuild.VectorStoreRebuildConflictError, match="sync"):
            await rebuild.assert_no_indexing_in_flight(graph, [("org-1", "app-1")])


@pytest.mark.asyncio
async def test_gate_allows_an_idle_deployment():
    from app.connectors.services import vector_store_rebuild as rebuild

    graph = AsyncMock()
    graph.get_records_by_status = AsyncMock(return_value=[])

    with patch.object(rebuild, "get_coordinator", return_value=MagicMock(active_keys=MagicMock(return_value=[]))):
        await rebuild.assert_no_indexing_in_flight(graph, [("org-1", "app-1")])

    # Bounded: pages rather than a single probe, because folder rows have to be
    # looked past, but never a full table scan.
    from app.connectors.services import vector_store_rebuild as rebuild

    kwargs = graph.get_records_by_status.await_args.kwargs
    assert kwargs["limit"] == rebuild.BUSY_SCAN_PAGE_SIZE
    assert kwargs["status_filters"] == [
        ProgressStatus.IN_PROGRESS.value,
        ProgressStatus.QUEUED.value,
    ]


@pytest.mark.asyncio
async def test_cleanup_rechecks_before_dropping():
    """The route's gate runs before scheduling; a sync can start in between."""
    from app.connectors.services import vector_store_rebuild as rebuild

    redis = FakeRedis()
    lock = RebuildJobLock(redis, token="cleanup")
    await lock.try_acquire()
    graph = AsyncMock()
    graph.get_records_by_status = AsyncMock(return_value=[MagicMock()])
    kafka = AsyncMock()

    with patch.object(rebuild, "get_coordinator", return_value=MagicMock(active_keys=MagicMock(return_value=[]))):
        with pytest.raises(rebuild.VectorStoreRebuildConflictError):
            await rebuild.start_vector_store_cleanup(
                logger=MagicMock(),
                config_service=_config(),
                graph_provider=graph,
                kafka_service=kafka,
                lock=lock,
                redis=redis,
                org_id="org-1",
                user_id="user-1",
                apps=[("org-1", "app-1")],
            )

    kafka.publish_event.assert_not_awaited()


# ── Folder records must not block a rebuild ──


def _rec(record_id, mime):
    r = MagicMock()
    r.id = record_id
    r.mime_type = mime
    return r


@pytest.mark.asyncio
async def test_folder_records_do_not_count_as_busy():
    """Folders are graph scaffolding: no event ever follows them, so they sit in
    QUEUED permanently — and they carry no embeddings, so a rebuild cannot harm
    them. Counting them would block the rebuild for ever."""
    from app.config.constants.arangodb import MimeTypes
    from app.connectors.services import vector_store_rebuild as rebuild

    graph = AsyncMock()
    graph.get_records_by_status = AsyncMock(
        return_value=[
            _rec("f1", MimeTypes.FOLDER.value),
            _rec("f2", MimeTypes.GOOGLE_DRIVE_FOLDER.value),
        ]
    )

    busy = await rebuild.find_busy_connectors(graph, [("org-1", "app-1")])

    assert busy == []


@pytest.mark.asyncio
async def test_a_real_queued_record_still_blocks():
    from app.config.constants.arangodb import MimeTypes
    from app.connectors.services import vector_store_rebuild as rebuild

    graph = AsyncMock()
    graph.get_records_by_status = AsyncMock(
        return_value=[
            _rec("f1", MimeTypes.FOLDER.value),
            _rec("r1", "application/pdf"),
        ]
    )

    busy = await rebuild.find_busy_connectors(graph, [("org-1", "app-1")])

    assert busy == ["app-1"]


@pytest.mark.asyncio
async def test_scan_is_bounded_when_every_row_is_a_folder():
    """A full page of folders must not turn the gate into an endless scan."""
    from app.config.constants.arangodb import MimeTypes
    from app.connectors.services import vector_store_rebuild as rebuild

    page = [
        _rec(f"f{i}", MimeTypes.FOLDER.value)
        for i in range(rebuild.BUSY_SCAN_PAGE_SIZE)
    ]
    graph = AsyncMock()
    graph.get_records_by_status = AsyncMock(return_value=page)

    busy = await rebuild.find_busy_connectors(graph, [("org-1", "app-1")])

    assert busy == []
    assert graph.get_records_by_status.await_count == rebuild.BUSY_SCAN_MAX_PAGES


# ── Lock must not survive a pre-schedule failure ──


@pytest.mark.asyncio
async def test_lock_released_when_data_store_resolution_fails():
    """Only a scheduled job releases the lock in its finally.

    Anything that fails before scheduling must release here, or the key stays
    set and every later cleanup/reindex 409s until the TTL expires.
    """
    from app.connectors.api.router import _accept_vector_store_job

    request = _admin_rebuild_request()
    request.app.container.data_store = AsyncMock(
        side_effect=RuntimeError("data store unavailable")
    )
    lock, redis = MagicMock(), AsyncMock()

    with (
        patch("app.connectors.api.router.is_request_admin", return_value=True),
        patch(
            "app.connectors.api.router.get_cleanup_phase",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            "app.connectors.api.router.acquire_rebuild_lock",
            new_callable=AsyncMock,
            return_value=(lock, redis),
        ),
        patch(
            "app.connectors.api.router.list_rebuild_apps",
            new_callable=AsyncMock,
            return_value=[],
        ),
        patch(
            "app.connectors.api.router.assert_no_indexing_in_flight",
            new_callable=AsyncMock,
        ),
        patch(
            "app.connectors.api.router.release_rebuild_lock", new_callable=AsyncMock
        ) as release,
    ):
        with pytest.raises(RuntimeError, match="data store unavailable"):
            await _accept_vector_store_job(
                request, operation="reindex", kafka_service=MagicMock()
            )

    release.assert_awaited_once()


@pytest.mark.asyncio
async def test_lock_released_exactly_once_when_already_running():
    """The 409 path releases itself; the surrounding except must not repeat it."""
    from fastapi import HTTPException

    from app.connectors.api.router import _accept_vector_store_job

    lock, redis = MagicMock(), AsyncMock()

    async def _decline(coro):
        coro.close()
        return False

    with (
        patch("app.connectors.api.router.is_request_admin", return_value=True),
        patch(
            "app.connectors.api.router.acquire_rebuild_lock",
            new_callable=AsyncMock,
            return_value=(lock, redis),
        ),
        patch(
            "app.connectors.api.router.list_rebuild_apps",
            new_callable=AsyncMock,
            return_value=[],
        ),
        patch(
            "app.connectors.api.router.assert_no_indexing_in_flight",
            new_callable=AsyncMock,
        ),
        patch(
            "app.connectors.api.router.schedule_vector_store_job_async",
            side_effect=_decline,
        ),
        patch(
            "app.connectors.api.router.release_rebuild_lock", new_callable=AsyncMock
        ) as release,
    ):
        with pytest.raises(HTTPException) as exc:
            await _accept_vector_store_job(
                _admin_rebuild_request(), operation="cleanup", kafka_service=MagicMock()
            )

    assert exc.value.status_code == 409
    release.assert_awaited_once()


class TestRebuildLockLifecycle:
    """The lease is short so a crashed job frees it fast, which only works if a
    live job keeps renewing and a busy job is turned away cleanly."""

    @pytest.mark.asyncio
    async def test_busy_lock_is_rejected_and_the_connection_closed(self):
        from app.connectors.services import vector_store_rebuild as m

        redis = FakeRedis()
        await redis.set(JOB_LOCK_KEY, "other-replica", nx=True, ex=60)
        redis.aclose = AsyncMock()

        with patch.object(
            m, "redis_from_config_service", AsyncMock(return_value=redis)
        ):
            with pytest.raises(m.VectorStoreRebuildBusyError):
                await m.acquire_rebuild_lock(MagicMock())

        # Leaking the connection on every rejected attempt would exhaust the pool.
        redis.aclose.assert_awaited_once()
        assert redis.store[JOB_LOCK_KEY] == "other-replica"

    @pytest.mark.asyncio
    async def test_acquire_stores_this_job_s_token(self):
        from app.connectors.services import vector_store_rebuild as m

        redis = FakeRedis()
        with patch.object(
            m, "redis_from_config_service", AsyncMock(return_value=redis)
        ):
            lock, returned = await m.acquire_rebuild_lock(MagicMock())

        assert returned is redis
        assert redis.store[JOB_LOCK_KEY] == lock.token

    @pytest.mark.asyncio
    async def test_renewal_stops_once_the_lock_is_lost(self):
        """Another replica owns it now; renewing would fight for a lease we lost."""
        from app.connectors.services import vector_store_rebuild as m

        lock = MagicMock()
        lock.refresh = AsyncMock(return_value=False)
        logger = MagicMock()

        with patch.object(m.asyncio, "sleep", AsyncMock()):
            await m._renew_lock_until_cancelled(lock, logger)

        lock.refresh.assert_awaited_once()
        logger.error.assert_called_once()

    @pytest.mark.asyncio
    async def test_renewal_survives_a_transient_refresh_error(self):
        """A blip must not silently end renewal — the lease would lapse mid-job
        and let a second rebuild start against the same collection."""
        from app.connectors.services import vector_store_rebuild as m

        lock = MagicMock()
        lock.refresh = AsyncMock(side_effect=[RuntimeError("redis blip"), False])
        logger = MagicMock()

        with patch.object(m.asyncio, "sleep", AsyncMock()):
            await m._renew_lock_until_cancelled(lock, logger)

        assert lock.refresh.await_count == 2
        logger.exception.assert_called_once()


# ── An unreadable listing must never read as "nothing in flight" ──


@pytest.mark.asyncio
async def test_gate_refuses_when_the_listing_cannot_be_read():
    """The gate must fail closed.

    A listing that could not be read is not evidence that indexing has drained;
    treating it as "nothing queued" starts a rebuild that wipes points a live
    run just wrote.
    """
    from app.connectors.services import vector_store_rebuild as rebuild
    from app.exceptions.graph_db_exceptions import GraphQueryError

    graph = AsyncMock()
    graph.get_records_by_status = AsyncMock(side_effect=GraphQueryError("db down"))

    with patch.object(rebuild, "get_coordinator", return_value=MagicMock(active_keys=MagicMock(return_value=[]))):
        with pytest.raises(rebuild.VectorStoreRebuildConflictError) as exc_info:
            await rebuild.assert_no_indexing_in_flight(graph, [("org-1", "app-1")])

    message = str(exc_info.value)
    assert "could not check whether indexing is still running" in message.lower()
    # Plain language only: no exception name, repr, status code or internal id.
    assert "GraphQueryError" not in message
    assert "db down" not in message


@pytest.mark.asyncio
async def test_cleanup_does_not_drop_when_the_listing_cannot_be_read():
    """The job re-runs the gate before dropping; that recheck must fail closed too."""
    from app.connectors.services import vector_store_rebuild as rebuild
    from app.exceptions.graph_db_exceptions import GraphQueryError

    redis = FakeRedis()
    lock = RebuildJobLock(redis, token="cleanup")
    await lock.try_acquire()
    graph = AsyncMock()
    graph.get_records_by_status = AsyncMock(side_effect=GraphQueryError("db down"))
    kafka = AsyncMock()

    with patch.object(rebuild, "get_coordinator", return_value=MagicMock(active_keys=MagicMock(return_value=[]))):
        with pytest.raises(rebuild.VectorStoreRebuildConflictError):
            await rebuild.start_vector_store_cleanup(
                logger=MagicMock(),
                config_service=_config(),
                graph_provider=graph,
                kafka_service=kafka,
                lock=lock,
                redis=redis,
                org_id="org-1",
                user_id="user-1",
                apps=[("org-1", "app-1")],
            )

    kafka.publish_event.assert_not_awaited()


@pytest.mark.asyncio
async def test_reindex_stops_as_a_failure_when_a_page_cannot_be_read():
    """A failed page must not end the walk as if the connector were fully done.

    The records after the failed page have already been reset to NOT_STARTED and
    would never be republished, so the job has to surface as failed.
    """
    from app.connectors.services import vector_store_rebuild as rebuild
    from app.exceptions.graph_db_exceptions import GraphQueryError

    redis = FakeRedis()
    lock = RebuildJobLock(redis, token="reindex")
    await lock.try_acquire()

    rec1 = MagicMock(id="r1", is_placeholder=False, virtual_record_id="v1")
    graph = AsyncMock()
    graph.reset_indexing_status_for_connector = AsyncMock()
    graph.get_records_by_status = AsyncMock(
        side_effect=[[rec1], GraphQueryError("db down")]
    )

    processor = AsyncMock()
    processor.initialize = AsyncMock()
    processor.reindex_existing_records = AsyncMock()

    with (
        patch.object(rebuild, "DataSourceEntitiesProcessor", return_value=processor),
        patch.object(rebuild, "_page_size", return_value=1),
    ):
        with pytest.raises(GraphQueryError):
            await rebuild.start_vector_store_reindex(
                logger=MagicMock(),
                graph_provider=graph,
                data_store_provider=MagicMock(),
                config_service=MagicMock(),
                lock=lock,
                redis=redis,
                apps=[("org-1", "app-1")],
            )

    # The first page was real work; the second was a failure, not the end.
    assert processor.reindex_existing_records.await_count == 1
    assert JOB_LOCK_KEY not in redis.store


# ── Indexing is waiting for the embedding precision ──


@pytest.mark.asyncio
async def test_queued_records_do_not_block_while_indexing_waits_for_the_precision():  # noqa: ANN201
    """Their events are handed back at read time; a queued record has written nothing this attempt."""
    from app.connectors.services import vector_store_rebuild as rebuild

    seen: list[list[str]] = []

    async def by_status(**kwargs):  # noqa: ANN202
        seen.append(list(kwargs["status_filters"]))
        return [] if kwargs["status_filters"] == [ProgressStatus.IN_PROGRESS.value] else [_rec("r1", "application/pdf")]

    graph = AsyncMock()
    graph.get_records_by_status = by_status
    with patch.object(rebuild, "get_coordinator", return_value=None):
        await rebuild.assert_no_indexing_in_flight(graph, [("org-1", "app-1")], waiting_for_precision=True)
        with pytest.raises(rebuild.VectorStoreRebuildConflictError):
            await rebuild.assert_no_indexing_in_flight(graph, [("org-1", "app-1")])
    assert seen[0] == [ProgressStatus.IN_PROGRESS.value]
    assert ProgressStatus.QUEUED.value in seen[1]


@pytest.mark.asyncio
async def test_a_record_in_progress_still_blocks_while_indexing_waits_for_the_precision():  # noqa: ANN201
    from app.connectors.services import vector_store_rebuild as rebuild

    graph = AsyncMock()
    graph.get_records_by_status = AsyncMock(return_value=[_rec("r1", "application/pdf")])
    with patch.object(rebuild, "get_coordinator", return_value=None), pytest.raises(rebuild.VectorStoreRebuildConflictError):
        await rebuild.assert_no_indexing_in_flight(graph, [("org-1", "app-1")], waiting_for_precision=True)


@pytest.mark.asyncio
async def test_the_wait_is_read_from_the_verdict_key_and_a_missing_or_unreadable_key_is_not_a_wait():  # noqa: ANN201
    from app.connectors.services import vector_store_rebuild as rebuild

    config = AsyncMock()
    config.get_config = AsyncMock(return_value={"mismatch": True})
    assert await rebuild.precision_wait_in_force(config) is True
    config.get_config = AsyncMock(return_value={"mismatch": False})
    assert await rebuild.precision_wait_in_force(config) is False
    config.get_config = AsyncMock(return_value=None)  # expired: no service is saying it waits
    assert await rebuild.precision_wait_in_force(config) is False
    config.get_config = AsyncMock(side_effect=ConnectionError("kv down"))
    assert await rebuild.precision_wait_in_force(config) is False


@pytest.mark.asyncio
async def test_a_record_that_completes_after_the_status_reset_and_before_the_drop_is_fenced() -> None:
    """The epoch moves before any status is reset, so a record still being written when the drop comes is handed back."""
    from app.connectors.services.vector_store_rebuild import start_vector_store_cleanup

    config = await _config_with("records")
    epochs = CollectionEpochs(config, logging.getLogger("rebuild-test"))
    in_flight = await epochs.capture("records")  # a batch accepted before the cleanup started

    redis = FakeRedis()
    lock = RebuildJobLock(redis, token="cleanup")
    await lock.try_acquire()
    graph = AsyncMock()
    graph.get_records_by_status = AsyncMock(return_value=[])
    seen: dict[str, bool] = {}

    async def _after_the_reset(*_args, **_kwargs) -> None:
        # The record's batch completes here: after the app reset, before the drop. Its confirmation asks the epoch.
        seen["fenced_at_reset"] = await epochs.moved(in_flight)

    graph.reset_indexing_status_for_connector = AsyncMock(side_effect=_after_the_reset)
    kafka = AsyncMock()

    async def _publish(topic, event) -> bool:
        seen["fenced_at_drop"] = await epochs.moved(in_flight)
        redis.store[CLEANUP_PHASE_KEY] = PHASE_CHECKED if _asked(event) else PHASE_READY
        return True

    kafka.publish_event = AsyncMock(side_effect=_publish)
    await start_vector_store_cleanup(
        logger=MagicMock(), config_service=config, graph_provider=graph, kafka_service=kafka, lock=lock,
        redis=redis, org_id="org-1", user_id="user-1", apps=[("org-1", "app-1")],
    )
    assert seen == {"fenced_at_reset": True, "fenced_at_drop": True}
    # The drop retires the old token; the cleanup itself retires nothing, so a drop that fails hides nothing.
    assert (await epochs.states("records"))[in_flight.token][0] == "live"


@pytest.mark.asyncio
async def test_a_cleanup_whose_epoch_cannot_move_resets_nothing() -> None:
    from app.connectors.services.vector_store_rebuild import start_vector_store_cleanup

    config = await _config_with("records")
    redis = FakeRedis()
    lock = RebuildJobLock(redis, token="cleanup")
    await lock.try_acquire()
    graph = AsyncMock()
    graph.get_records_by_status = AsyncMock(return_value=[])
    kafka = AsyncMock()
    kafka.publish_event = AsyncMock(return_value=True)
    with patch.object(CollectionEpochs, "begin_reset", AsyncMock(side_effect=RuntimeError("kv down"))):
        with pytest.raises(RuntimeError, match="kv down"):
            await start_vector_store_cleanup(
                logger=MagicMock(), config_service=config, graph_provider=graph, kafka_service=kafka, lock=lock,
                redis=redis, org_id="org-1", user_id="user-1", apps=[("org-1", "app-1")],
            )
    graph.reset_indexing_status_for_connector.assert_not_awaited()
    kafka.publish_event.assert_not_awaited()


async def _cleanup_with(reset_side_effect, publish_hook=None):  # noqa: ANN202
    from app.connectors.services import vector_store_rebuild as rebuild

    config = await _config_with("records")
    redis = FakeRedis()
    lock = RebuildJobLock(redis, token="cleanup")
    await lock.try_acquire()
    graph = AsyncMock()
    graph.get_records_by_status = AsyncMock(return_value=[])
    graph.reset_indexing_status_for_connector = AsyncMock(side_effect=reset_side_effect)
    kafka = AsyncMock()

    async def _publish(topic, event) -> bool:
        if publish_hook is not None and not _asked(event):
            publish_hook()
        redis.store[CLEANUP_PHASE_KEY] = PHASE_CHECKED if _asked(event) else PHASE_READY
        return True

    kafka.publish_event = AsyncMock(side_effect=_publish)
    with patch.object(rebuild, "_RESET_AFTER_DROP_WAITS", (0.0, 0.0)):
        try:
            await rebuild.start_vector_store_cleanup(
                logger=MagicMock(), config_service=config, graph_provider=graph, kafka_service=kafka, lock=lock,
                redis=redis, org_id="org-1", user_id="user-1", apps=[("org-1", "app-1")],
            )
            error = None
        except Exception as exc:
            error = exc
    return graph, redis, error


@pytest.mark.asyncio
async def test_a_record_completed_after_the_first_reset_is_reset_again_once_the_drop_is_confirmed() -> None:
    """A record that began after the first reset completes before the drop and would stay indexed with its points gone."""
    statuses = {"early": "COMPLETED"}

    async def reset(connector_id, to, exclude_statuses=None):  # noqa: ANN202
        for key, value in statuses.items():
            if value not in (exclude_statuses or []):
                statuses[key] = to

    def late_record_completes() -> None:
        statuses["late"] = "COMPLETED"  # completes between the first reset and the drop

    graph, redis, error = await _cleanup_with(reset, late_record_completes)
    assert error is None
    assert statuses == {"early": "NOT_STARTED", "late": "NOT_STARTED"}
    assert graph.reset_indexing_status_for_connector.await_count == 2


@pytest.mark.asyncio
async def test_a_reset_after_the_drop_that_fails_twice_is_tried_again() -> None:
    graph, _, error = await _cleanup_with([None, ConnectionError("down"), ConnectionError("down"), None])
    assert error is None and graph.reset_indexing_status_for_connector.await_count == 4


@pytest.mark.asyncio
async def test_a_reset_after_the_drop_that_keeps_failing_is_raised_after_the_drop_and_says_so() -> None:
    graph, redis, error = await _cleanup_with([None] + [ConnectionError("down")] * 3)
    assert isinstance(error, RuntimeError) and "dropped and recreated" in str(error)
    assert graph.reset_indexing_status_for_connector.await_count == 4
    assert redis.store[CLEANUP_PHASE_KEY] == PHASE_READY  # the drop succeeded and is not reported as failed
    assert JOB_LOCK_KEY not in redis.store


@pytest.mark.asyncio
async def test_a_record_retried_after_the_first_epoch_move_and_completed_before_the_drop_is_queued_again() -> None:
    """The schedule: the first epoch move makes a token current; a record that was embedding gets FenceMoved and is retried; the
    retry is read before the delete event, captures that token, writes into the old collection, confirms and is marked COMPLETED;
    then the drop deletes those points. The cleanup must leave the record not indexed instead of COMPLETED with no points."""
    from app.connectors.services import vector_store_rebuild as rebuild

    config = await _config_with("records")
    epochs = CollectionEpochs(config, logging.getLogger("rebuild-test"))
    first_batch = await epochs.capture("records")  # the record's first attempt, accepted before the cleanup
    statuses = {"rec": "IN_PROGRESS"}
    seen: dict = {}

    async def reset(connector_id, to, exclude_statuses=None):  # noqa: ANN202
        for key, value in statuses.items():
            if value not in (exclude_statuses or []):
                statuses[key] = to

    redis = FakeRedis()
    lock = RebuildJobLock(redis, token="cleanup")
    await lock.try_acquire()
    graph = AsyncMock()
    graph.get_records_by_status = AsyncMock(return_value=[])
    graph.reset_indexing_status_for_connector = AsyncMock(side_effect=reset)
    kafka = AsyncMock()

    async def publish(topic, event) -> bool:
        if _asked(event):
            redis.store[CLEANUP_PHASE_KEY] = PHASE_CHECKED
            return True
        seen["first_attempt_fenced"] = await epochs.moved(first_batch)  # FenceMoved: it is retried
        retry = await epochs.capture("records")  # the retry is read before the delete event and takes the token now current
        seen["retry_confirms"] = not await epochs.moved(retry)  # the old collection still exists, so it writes and confirms
        statuses["rec"] = "COMPLETED"
        ticket = await epochs.begin_reset("records")  # then the drop: a new token, the delete (its points go), confirmed
        await epochs.confirm_reset(ticket)
        redis.store[CLEANUP_PHASE_KEY] = PHASE_READY
        return True

    kafka.publish_event = AsyncMock(side_effect=publish)
    await rebuild.start_vector_store_cleanup(
        logger=MagicMock(), config_service=config, graph_provider=graph, kafka_service=kafka, lock=lock,
        redis=redis, org_id="org-1", user_id="user-1", apps=[("org-1", "app-1")],
    )
    assert seen == {"first_attempt_fenced": True, "retry_confirms": True}
    assert statuses["rec"] == "NOT_STARTED"  # not COMPLETED with its points gone


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "error", "events", "resets"),
    [
        (PHASE_FAILED, "No record was reset", [True], 0),  # the drop cannot succeed: nothing is touched
        (PHASE_DROPPING, "No record was reset", [True], 0),  # indexing never answers
        (PHASE_READY, None, [True], 1),  # an indexing service from before the question: it has dropped already
        (PHASE_CHECKED, None, [True, False], 2),
    ],
)
async def test_the_records_are_reset_only_once_the_drop_is_known_to_succeed(answer, error, events, resets) -> None:
    from app.connectors.services import vector_store_rebuild as rebuild

    redis = FakeRedis()
    lock = RebuildJobLock(redis, token="cleanup")
    await lock.try_acquire()
    graph = AsyncMock()
    graph.get_records_by_status = AsyncMock(return_value=[])
    sent: list[bool] = []

    async def publish(topic, event) -> bool:
        sent.append(_asked(event))
        redis.store[CLEANUP_PHASE_KEY] = answer if _asked(event) else PHASE_READY
        return True

    async def run() -> None:
        await rebuild.start_vector_store_cleanup(
            logger=MagicMock(), config_service=await _config_with("records"), graph_provider=graph,
            kafka_service=AsyncMock(publish_event=AsyncMock(side_effect=publish)), lock=lock, redis=redis,
            org_id="org-1", user_id="user-1", apps=[("org-1", "app-1")],
        )

    with patch.object(rebuild, "_delete_wait_seconds", return_value=0.05), patch.object(rebuild, "POLL_INTERVAL_SECONDS", 0.01):
        if error is None:
            await run()
        else:
            with pytest.raises((RuntimeError, TimeoutError), match=error):
                await run()
            assert redis.store[CLEANUP_PHASE_KEY] == PHASE_FAILED
    assert sent == events
    assert graph.reset_indexing_status_for_connector.await_count == resets
    assert JOB_LOCK_KEY not in redis.store


@pytest.mark.asyncio
async def test_a_reset_that_fails_after_the_drop_was_found_possible_ends_the_cleanup_as_failed() -> None:
    from app.connectors.services import vector_store_rebuild as rebuild

    redis = FakeRedis()
    lock = RebuildJobLock(redis, token="cleanup")
    await lock.try_acquire()
    sent: list[bool] = []

    async def publish(topic, event) -> bool:
        sent.append(_asked(event))
        redis.store[CLEANUP_PHASE_KEY] = PHASE_CHECKED
        return True

    graph = AsyncMock(get_records_by_status=AsyncMock(return_value=[]))
    with patch.object(rebuild, "_reset_apps", AsyncMock(side_effect=RuntimeError("graph down"))), pytest.raises(RuntimeError, match="graph down"):
        await rebuild.start_vector_store_cleanup(
            logger=MagicMock(), config_service=await _config_with("records"), graph_provider=graph,
            kafka_service=AsyncMock(publish_event=AsyncMock(side_effect=publish)), lock=lock, redis=redis,
            org_id="org-1", user_id="user-1", apps=[("org-1", "app-1")],
        )
    assert sent == [True]  # the drop was never sent
    assert redis.store[CLEANUP_PHASE_KEY] == PHASE_FAILED
