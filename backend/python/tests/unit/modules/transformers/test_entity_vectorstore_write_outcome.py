"""EntityVectorStore write outcomes and locking (KG-31, KG-07).

- Every upsert reports what happened to each entity (written, membership
  only, unchanged, skipped, failed), counts it in a metric, and logs the ids
  of failures, so a vector store outage is visible instead of quietly
  missing entities.
- Embedding happens before the per-entity locks are taken, so records that
  share a popular entity no longer wait on each other's embedding call. A
  point whose stored content changed between the first read and the lock is
  still embedded correctly.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.models.entities import EntityRecord, EntityType, EntityTypeCategory
from app.modules.transformers.entity_vectorstore import (
    EMBEDDING_MODEL_FIELD,
    FP32,
    INT8,
    POINT_PRECISION,
    EntityVectorStore,
    EntityWriteOutcome,
)
from app.services.vector_db.models import VectorPoint
from tests.support.embedding_config import config_service as embedding_config_service
from tests.support.embedding_config import skip_bootstrap
from tests.support.platform_event_capture import event_calls

ORG = "org-1"
LOGGER = "entity-outcome-test"


class _DB:
    def __init__(self) -> None:
        self.points: dict[str, dict[str, Any]] = {}
        self.fail_upserts = False
        self.fail_reads = False
        self.on_read: list = []
        self.upserted: list[str] = []

    def get_capabilities(self) -> MagicMock:
        return MagicMock(supports_sparse_vectors=False)

    async def retrieve_points(self, collection: str, ids: list[str]) -> list[VectorPoint]:
        if self.fail_reads:
            raise RuntimeError("vector db down")
        if self.on_read:
            self.on_read.pop(0)()
        return [VectorPoint(id=i, payload=dict(self.points[i])) for i in ids if i in self.points]

    async def upsert_points(self, collection_name: str, points: list[VectorPoint]) -> None:
        if self.fail_upserts:
            raise RuntimeError("write failed")
        for p in points:
            self.points[p.id] = dict(p.payload)
            self.upserted.append(p.id)

    async def update_payload_by_ids(self, collection: str, ids: list[str], payload: dict, *, org_id) -> None:
        for i in ids:
            self.points[i].update(payload)


def _store(db: _DB) -> EntityVectorStore:
    store = EntityVectorStore(logger=logging.getLogger(LOGGER), config_service=embedding_config_service(), vector_db_service=db)
    skip_bootstrap(store)
    store._model_id, store._embedding_size = "m", 2
    store._dense_embeddings = MagicMock(embed_documents=MagicMock(side_effect=lambda texts: [[0.1, 0.2] for _ in texts]))
    store._sparse_embedder = None
    return store


def _topic(entity_id: str, name: str | None = None, connectors: tuple[str, ...] = ("c1",)) -> EntityRecord:
    return EntityRecord(
        entity_id=entity_id, entity_type=EntityType.TOPIC, name=name if name is not None else f"Topic {entity_id}",
        org_id=ORG, connector_ids=list(connectors), type_category=EntityTypeCategory.GENERIC_SCHEMA_FREE,
    )


def _pid(entity_id: str) -> str:
    return EntityVectorStore._point_id(ORG, "topic", entity_id)


class TestOutcome:
    async def test_each_entity_is_counted_once_by_what_happened(self) -> None:
        db = _DB()
        store = _store(db)
        await store.upsert_entities_batch([_topic("same"), _topic("moved")], merge_membership=False)
        outcome = await store.upsert_entities_batch(
            [_topic("same"), _topic("moved", connectors=("c2",)), _topic("new"), _topic("blank", name=" ")],
            merge_membership=False,
        )
        assert outcome == EntityWriteOutcome(written=1, membership_only=1, unchanged=1, skipped=1, failed=0)

    async def test_a_failed_batch_counts_its_entities_and_logs_their_ids(self, caplog) -> None:
        db = _DB()
        db.fail_upserts = True
        store = _store(db)
        with caplog.at_level(logging.WARNING, logger=LOGGER):
            outcome = await store.upsert_entities_batch([_topic("a"), _topic("b")])
        assert outcome.failed == 2 and outcome.written == 0
        assert any("topic/a" in r.getMessage() and "topic/b" in r.getMessage() for r in caplog.records)

    async def test_logged_ids_are_capped(self, caplog) -> None:
        db = _DB()
        db.fail_upserts = True
        store = _store(db)
        with caplog.at_level(logging.WARNING, logger=LOGGER):
            outcome = await store.upsert_entities_batch([_topic(f"t{i}") for i in range(50)], batch_size=100)
        assert outcome.failed == 50
        message = next(r.getMessage() for r in caplog.records if "not written" in r.getMessage())
        assert "t49" not in message and "and 30 more" in message

    async def test_unknown_membership_in_merge_mode_is_a_failure(self) -> None:
        db = _DB()
        db.fail_reads = True
        outcome = await _store(db).upsert_entities_batch([_topic("a")])
        assert outcome.failed == 1

    async def test_outcomes_are_counted_in_metrics(self) -> None:
        db = _DB()
        db.fail_upserts = True
        with event_calls("entity_index.entities.written", "operation", "outcome", "count") as record_writes:
            await _store(db).upsert_entities_batch([_topic("a"), _topic("b", name="")])
        calls = {(c.args[0], c.args[1]): c.args[2] for c in record_writes.call_args_list}
        assert calls[("upsert", "failed")] == 1 and calls[("upsert", "skipped")] == 1

    async def test_empty_input_is_an_empty_outcome(self) -> None:
        assert await _store(_DB()).upsert_entities_batch([]) == EntityWriteOutcome()


class TestEmbeddingOutsideTheLocks:
    async def test_no_entity_lock_is_held_while_embedding(self) -> None:
        db = _DB()
        store = _store(db)
        held: list[bool] = []

        def _embed(texts: list[str]) -> list[list[float]]:
            held.extend(store._entity_lock(store._entity_key(ORG, "topic", e)).locked() for e in ("a", "b"))
            return [[0.1, 0.2] for _ in texts]

        store._dense_embeddings = MagicMock(embed_documents=MagicMock(side_effect=_embed))
        await store.upsert_entities_batch([_topic("a"), _topic("b")])
        assert held and not any(held)

    async def test_content_changed_before_the_lock_is_embedded_under_it(self) -> None:
        """First read: same text, only membership moved, so nothing is embedded
        up front. Another writer then changes the stored text; the locked
        re-read sees it and the point is embedded and rewritten."""
        db = _DB()
        store = _store(db)
        await store.upsert_entities_batch([_topic("a")], merge_membership=False)
        embed = store._dense_embeddings.embed_documents
        embed.reset_mock()

        def _someone_renames_it() -> None:
            db.points[_pid("a")]["page_content"] = "Renamed elsewhere"

        db.on_read = [lambda: None, _someone_renames_it]  # pre-read, then locked re-read
        outcome = await store.upsert_entities_batch([_topic("a", connectors=("c2",))], merge_membership=False)
        assert outcome.written == 1
        assert embed.call_count == 1
        assert db.points[_pid("a")]["page_content"] == "Topic a"

    async def test_vectors_embedded_up_front_are_used_without_a_second_call(self) -> None:
        db = _DB()
        store = _store(db)
        outcome = await store.upsert_entities_batch([_topic("a"), _topic("b")])
        assert outcome.written == 2
        assert store._dense_embeddings.embed_documents.call_count == 1
        assert db.points[_pid("a")]["metadata"][EMBEDDING_MODEL_FIELD] == "m:2"

    async def test_a_point_written_identically_meanwhile_is_not_rewritten(self) -> None:
        """New at the first read (so embedded up front), but another writer
        stored the same content before the lock: nothing is written."""
        db = _DB()
        store = _store(db)

        def _same_content_written_elsewhere() -> None:
            db.points[_pid("a")] = {
                "page_content": "Topic a",
                "metadata": {**_topic("a").to_vector_payload(), EMBEDDING_MODEL_FIELD: "m:2"},
                "connectorIds": ["c1"], "recordGroupIds": [],
            }

        db.on_read = [lambda: None, _same_content_written_elsewhere]
        outcome = await store.upsert_entities_batch([_topic("a")], merge_membership=False)
        assert outcome == EntityWriteOutcome(unchanged=1)
        assert db.upserted == []


@pytest.mark.parametrize("merge", [True, False])
async def test_membership_still_merges_against_the_locked_read(merge: bool) -> None:
    """The membership merge must use the state read under the lock, not the
    early read, or a write made between them would be dropped."""
    db = _DB()
    store = _store(db)
    await store.upsert_entities_batch([_topic("a", connectors=("c1",))])

    def _another_connector_meanwhile() -> None:
        db.points[_pid("a")]["connectorIds"] = ["c1", "c9"]

    db.on_read = [lambda: None, _another_connector_meanwhile]
    await store.upsert_entities_batch([_topic("a", connectors=("c2",))], merge_membership=merge)
    expected = ["c1", "c9", "c2"] if merge else ["c2"]
    assert db.points[_pid("a")]["connectorIds"] == expected


async def test_a_failed_write_counts_only_the_entities_it_left_unwritten(caplog) -> None:
    """The membership-only write landed before the upsert failed; that entity
    is not also counted (and logged) as failed."""
    db = _DB()
    store = _store(db)
    await store.upsert_entities_batch([_topic("same"), _topic("moved")], merge_membership=False)
    db.fail_upserts = True
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        outcome = await store.upsert_entities_batch(
            [_topic("same"), _topic("moved", connectors=("c2",)), _topic("new")], merge_membership=False,
        )
    assert outcome == EntityWriteOutcome(membership_only=1, unchanged=1, failed=1)
    message = next(r.getMessage() for r in caplog.records if "not written" in r.getMessage())
    assert "topic/new" in message and "topic/moved" not in message and "topic/same" not in message


class TestCurrentPointsSkipTheLock:
    """A point the unlocked read finds current is settled there. Every file of a repo writes its record-group point
    in its own batch; taking that one lock made the files queue through each other's whole write (D5)."""

    @pytest.mark.parametrize("merge", [True, False])
    async def test_a_current_point_is_read_once_and_its_lock_never_taken(self, merge: bool) -> None:
        db = _DB()
        store = _store(db)
        await store.upsert_entities_batch([_topic("group")], merge_membership=merge)
        reads: list[int] = []
        db.on_read = [lambda: reads.append(1)] * 3
        lock = store._entity_lock(store._entity_key(ORG, "topic", "group"))
        await lock.acquire()  # held by another batch: a write that wanted it would wait for ever
        try:
            outcome = await asyncio.wait_for(store.upsert_entities_batch([_topic("group")], merge_membership=merge), 2)
        finally:
            lock.release()
        assert outcome == EntityWriteOutcome(unchanged=1)
        assert len(reads) == 1 and db.upserted == [_pid("group")]

    async def test_only_the_changed_point_of_a_batch_goes_under_the_lock(self) -> None:
        db = _DB()
        store = _store(db)
        await store.upsert_entities_batch([_topic("group")], merge_membership=False)
        lock = store._entity_lock(store._entity_key(ORG, "topic", "group"))
        await lock.acquire()
        try:
            outcome = await asyncio.wait_for(
                store.upsert_entities_batch([_topic("record"), _topic("group")], merge_membership=False), 2,
            )
        finally:
            lock.release()
        assert outcome == EntityWriteOutcome(written=1, unchanged=1)
        assert db.upserted == [_pid("group"), _pid("record")]

    @pytest.mark.parametrize(("merge", "connectors"), [(False, ("c2",)), (False, ("c1", "c2")), (True, ("c2",))])
    async def test_a_membership_change_is_not_current(self, merge: bool, connectors: tuple[str, ...]) -> None:
        db = _DB()
        store = _store(db)
        await store.upsert_entities_batch([_topic("a", connectors=("c1",))], merge_membership=False)
        outcome = await store.upsert_entities_batch([_topic("a", connectors=connectors)], merge_membership=merge)
        assert outcome == EntityWriteOutcome(membership_only=1)

    async def test_a_renamed_point_is_not_current(self) -> None:
        db = _DB()
        store = _store(db)
        await store.upsert_entities_batch([_topic("a")], merge_membership=False)
        outcome = await store.upsert_entities_batch([_topic("a", name="Renamed")], merge_membership=False)
        assert outcome == EntityWriteOutcome(written=1)
        assert db.points[_pid("a")]["page_content"] == "Renamed"

    @pytest.mark.parametrize("merge", [True, False])
    async def test_a_point_of_another_model_is_not_current(self, merge: bool) -> None:
        db = _DB()
        store = _store(db)
        await store.upsert_entities_batch([_topic("a")], merge_membership=merge)
        db.points[_pid("a")]["metadata"][EMBEDDING_MODEL_FIELD] = "other-model"
        outcome = await store.upsert_entities_batch([_topic("a")], merge_membership=merge)
        assert outcome == EntityWriteOutcome(written=1)
        assert db.points[_pid("a")]["metadata"][EMBEDDING_MODEL_FIELD] == store._fingerprint()

    @pytest.mark.parametrize(("stored", "pin", "current"), [(INT8, FP32, False), (FP32, INT8, False), (INT8, INT8, True), (INT8, None, True)])
    def test_a_point_tagged_with_another_precision_than_the_pin_is_not_current(
        self, stored: str, pin: str | None, current: bool,
    ) -> None:
        store = _store(_DB())
        entity = _topic("a")
        existing = {
            "exists": True, "connectorIds": ["c1"], "recordGroupIds": [], "page_content": entity.embedding_text,
            "metadata": {**entity.to_vector_payload(), EMBEDDING_MODEL_FIELD: store._fingerprint(), POINT_PRECISION: stored},
        }
        for merge in (True, False):
            assert store._already_current(existing, entity, store._fingerprint(), pin, merge_membership=merge) is current

    async def test_a_merge_into_a_stored_superset_is_current_and_keeps_the_extras(self) -> None:
        db = _DB()
        store = _store(db)
        await store.upsert_entities_batch([_topic("a", connectors=("c1", "c2"))], merge_membership=False)
        outcome = await store.upsert_entities_batch([_topic("a", connectors=("c2",))], merge_membership=True)
        assert outcome == EntityWriteOutcome(unchanged=1)
        assert db.points[_pid("a")]["connectorIds"] == ["c1", "c2"]

    @pytest.mark.parametrize("connectors", [("c2",), ("c2", "c1")])
    async def test_a_replace_that_shrinks_or_reorders_membership_is_not_current(self, connectors: tuple[str, ...]) -> None:
        db = _DB()
        store = _store(db)
        await store.upsert_entities_batch([_topic("a", connectors=("c1", "c2"))], merge_membership=False)
        outcome = await store.upsert_entities_batch([_topic("a", connectors=connectors)], merge_membership=False)
        assert outcome == EntityWriteOutcome(membership_only=1)
        assert db.points[_pid("a")]["connectorIds"] == list(connectors)

    async def test_a_failed_first_read_in_replace_mode_leaves_the_judgement_to_the_locked_read(self) -> None:
        db = _DB()
        store = _store(db)
        await store.upsert_entities_batch([_topic("a")], merge_membership=False)
        db.on_read = [lambda: (_ for _ in ()).throw(RuntimeError("down"))]
        assert await store.upsert_entities_batch([_topic("a")], merge_membership=False) == EntityWriteOutcome(unchanged=1)

    async def test_writers_finding_the_point_current_keep_a_concurrent_writers_connector(self) -> None:
        db = _DB()
        store = _store(db)
        await store.upsert_entities_batch([_topic("g", connectors=("c1",))], merge_membership=True)
        outcomes = await asyncio.gather(*(
            store.upsert_entities_batch([_topic("g", connectors=(c,))], merge_membership=True)
            for c in ("c1", "c2", "c1", "c3", "c1")
        ))
        assert sorted(db.points[_pid("g")]["connectorIds"]) == ["c1", "c2", "c3"]
        assert sum(o.unchanged + o.membership_only + o.written for o in outcomes) == 5


def _delete_from(db: _DB):  # noqa: ANN202
    async def _delete(org_id: str, entity_type: str, ids: list, **_: object) -> None:
        for i in ids:
            db.points.pop(EntityVectorStore._point_id(org_id, entity_type, i), None)
    return _delete


class TestDeletesRacingTheSkip:
    """A delete judges a point by a read under its lock and relies on an upsert it missed waiting on that lock. A point
    found current without the lock must not be skipped while such a delete may remove it unseen (``_delete_locks``).

    Each race waits for the writer's unlocked read (signalled by the fake store), lets the writer take one step past
    it, and only then lets the delete go on."""

    async def test_an_unreached_delete_holding_the_lock_does_not_remove_a_point_the_writer_found_current(self) -> None:
        db = _DB()
        store = _store(db)
        await store.upsert_entities_batch([_topic("e")], merge_membership=True)
        lookup_started, edges_committed, writer_read = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def _lookup(refs: list) -> list:  # ran before the writer committed its edge: it sees no record
            lookup_started.set()
            await edges_committed.wait()
            return [("topic", "e")]

        with patch.object(store, "collection_exists", AsyncMock(return_value=True)), \
                patch.object(store, "delete_entities", side_effect=_delete_from(db)):
            deleter = asyncio.create_task(store.delete_unreached_entities(ORG, [{"id": "e", "type": "topic"}], _lookup))
            await lookup_started.wait()
            db.on_read = [writer_read.set]
            # The writer: its edge committed, then the point written (the delete_unreached_entities contract).
            writer = asyncio.create_task(store.upsert_entities_batch([_topic("e")], merge_membership=True))
            await writer_read.wait()
            await asyncio.sleep(0)
            edges_committed.set()
            await asyncio.gather(deleter, writer)
        assert _pid("e") in db.points, "point deleted although a record links to it"

    @pytest.mark.parametrize("connectors", [("c1",), ("c1", "c2")], ids=["exclusive", "shared"])
    async def test_connector_cleanup_holding_the_lock_keeps_the_connector_of_a_point_the_writer_found_current(
        self, connectors: tuple[str, ...],
    ) -> None:
        """Exclusive: the cleanup would delete the point; shared: it would strip the connector."""
        db = _DB()
        store = _store(db)
        await store.upsert_entities_batch([_topic("e", connectors=connectors)], merge_membership=True)
        retrieve, cleanup_reading, release, writer_read = store._retrieve, asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def _gated_retrieve(*args: object) -> list:  # the cleanup's locked read, held until the writer has read
            if not cleanup_reading.is_set():
                cleanup_reading.set()
                await release.wait()
            return await retrieve(*args)

        async def _delete_points(collection: str, filter_expr: object, **_: object) -> None:
            db.points.pop(_pid("e"), None)

        db.delete_points = _delete_points
        with patch.object(store, "_retrieve", side_effect=_gated_retrieve), \
                patch.object(store, "_entities_filter", AsyncMock(return_value=None)):
            cleanup = asyncio.create_task(store._strip_or_delete(
                "c", [VectorPoint(id=_pid("e"), payload=dict(db.points[_pid("e")]))], ORG, "c1", set()))
            await cleanup_reading.wait()
            db.on_read = [writer_read.set]
            writer = asyncio.create_task(store.upsert_entities_batch([_topic("e")], merge_membership=True))
            await writer_read.wait()
            await asyncio.sleep(0)
            release.set()
            await asyncio.gather(cleanup, writer)
        assert "c1" in db.points.get(_pid("e"), {}).get("connectorIds", []), "connector lost although its record links to it"

    async def test_a_delete_that_ends_during_the_unlocked_read_does_not_remove_the_point(self) -> None:
        """The read took the point before the delete removed it, and returned after the delete let go of the lock."""
        db = _DB()
        store = _store(db)
        await store.upsert_entities_batch([_topic("e")], merge_membership=True)
        retrieve, read_taken, release = store._retrieve, asyncio.Event(), asyncio.Event()

        async def _slow_retrieve(*args: object) -> list:  # the writer's first read: taken, then late to return
            points = await retrieve(*args)
            if not read_taken.is_set():
                read_taken.set()
                await release.wait()
            return points

        with patch.object(store, "_retrieve", side_effect=_slow_retrieve), \
                patch.object(store, "collection_exists", AsyncMock(return_value=True)), \
                patch.object(store, "delete_entities", side_effect=_delete_from(db)):
            writer = asyncio.create_task(store.upsert_entities_batch([_topic("e")], merge_membership=True))
            await read_taken.wait()
            await store.delete_unreached_entities(ORG, [{"id": "e", "type": "topic"}], AsyncMock(return_value=[("topic", "e")]))
            release.set()
            await writer
        assert _pid("e") in db.points

    async def test_a_point_awaiting_its_precision_confirmation_is_not_settled_unlocked(self) -> None:
        """Writer A's point is visible while A, holding the lock, waits to confirm its precision; a failed confirmation
        deletes it. Writer B finding it current then must wait on the lock and read again after the rollback."""
        db = _DB()
        store = _store(db)
        confirming, release, writer_read = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def _witnessed(texts: list[str]) -> tuple:
            return [[0.1, 0.2] for _ in texts], (FP32, False)

        async def _confirm(*_: object) -> None:  # A's: the pin moved, so its point is rolled back; B's: confirmed
            if confirming.is_set():
                return
            confirming.set()
            await release.wait()
            db.points.pop(_pid("e"), None)
            raise RuntimeError("the pin moved")

        with patch.object(store, "_embed_witnessed", side_effect=_witnessed), \
                patch.object(store._guard(), "verify_batch", AsyncMock()), \
                patch.object(store, "_confirm_precision_after_write", side_effect=_confirm):
            first = asyncio.create_task(store.upsert_entities_batch([_topic("e")], merge_membership=True))
            await confirming.wait()
            db.on_read = [writer_read.set]
            second = asyncio.create_task(store.upsert_entities_batch([_topic("e")], merge_membership=True))
            await writer_read.wait()
            await asyncio.sleep(0)
            release.set()
            first_outcome, second_outcome = await asyncio.gather(first, second)
        assert first_outcome == EntityWriteOutcome(failed=1)
        assert second_outcome == EntityWriteOutcome(written=1)
        assert _pid("e") in db.points, "point rolled back although the second writer reported it written"
