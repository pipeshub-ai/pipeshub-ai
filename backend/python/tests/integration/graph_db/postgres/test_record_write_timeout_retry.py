"""A record write whose statement ran past its timeout on another writer's row lock is written again (#6823).

The PostgreSQL side of the Neo4j transaction-timeout gap. A lock wait ends at the unit's
``lock_timeout`` as ``LockTimeout``, already retried as a conflict; but where ``statement_timeout``
is the shorter one the wait ends as ``DbTimeout`` (57014), which nothing retried. Here the
statement timeout is 3 s and the lock timeout 20 s, and a second connection holds a record's row
lock, as an indexing update does. The wait before the retry is where the holder lets go.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_ADMIN_URL, PG_POOLER=none.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import uuid
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import asyncpg
import pytest

from app.config.constants.arangodb import CollectionNames, Connectors, OriginTypes
from app.connectors.core.base.data_processor import (
    data_source_entities_processor as dsep,
)
from app.connectors.core.base.data_store import graph_data_store
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.core.db import config as db_config
from app.core.db.errors import DbTimeout
from app.models.entities import FileRecord, RecordType
from app.modules.entity_resolution.models import (
    ORGANIZATION,
    EntityResolution,
    ResolutionMode,
    ResolvedEntity,
)
from app.modules.transformers.graphdb import GraphDBTransformer

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

    from app.services.graph_db.postgres.provider import PostgresGraphProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

log = logging.getLogger("record-write-timeout-pg")


class _World:
    def __init__(self, provider: PostgresGraphProvider, org: str) -> None:
        self.p, self.org = provider, org
        self.conn = f"conn-{org[-8:]}"
        self.processor = dsep.DataSourceEntitiesProcessor(log, GraphDataStore(log, provider), AsyncMock())
        self.processor.org_id = org
        producer = MagicMock()
        producer.send_messages = AsyncMock(side_effect=lambda _topic, messages: [True] * len(messages))
        producer.send_event = AsyncMock(return_value=True)
        producer.send_message = AsyncMock(return_value=True)
        self.processor.messaging_producer = producer
        self._holder: tuple[asyncpg.Connection, object] | None = None

    def record(self, name: str, revision: str = "1") -> FileRecord:
        return FileRecord(
            id=f"{name}-{self.org[-8:]}", org_id=self.org, record_name=f"{name}.txt", record_type=RecordType.FILE,
            external_record_id=f"ext-{name}", external_revision_id=revision, version=0, origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.GOOGLE_DRIVE, connector_id=self.conn, mime_type="text/plain", is_file=True,
            extension="txt", path=f"{name}.txt", size_in_bytes=10,
        )

    async def hold(self, record_id: str) -> None:
        """Lock the record's rows (the record and its typed node) in a transaction of its own, as an indexing update does."""
        con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
        tx = con.transaction()
        await tx.start()
        self._holder = (con, tx)
        assert await con.fetchval(
            "SELECT count(*) FROM (SELECT 1 FROM graph.nodes WHERE org_id = $1 AND id = $2 FOR UPDATE) locked", self.org, record_id,
        ) >= 1

    async def release(self) -> None:
        if self._holder is not None:
            con, tx = self._holder
            self._holder = None
            await tx.rollback()
            await con.close()

    async def release_before_the_retry(self, _seconds: float) -> None:
        await self.release()

    async def stored(self, record_id: str) -> dict | None:
        return await self.p.get_document(record_id, CollectionNames.RECORDS.value)


@pytest.fixture
async def w(pg_provider, pg_db, org_ctx, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_World]:
    if not os.environ.get("PG_ADMIN_URL"):
        pytest.skip("PG_ADMIN_URL is not set")
    monkeypatch.setattr(dsep, "is_soft_delete_enabled", AsyncMock(return_value=False))
    org = uuid.uuid4().hex[:24]
    world = _World(pg_provider, org)
    try:
        with org_ctx(org):
            await pg_provider.batch_upsert_nodes([{
                "_key": world.conn, "orgId": org, "name": world.conn, "type": "Drive", "appGroup": "Google Workspace",
                "scope": "team", "isActive": True, "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
            }], CollectionNames.APPS.value)
            yield world
    finally:
        await world.release()
        with org_ctx(org):
            await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", org), write=True)
            await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", org), write=True)


@contextlib.contextmanager
def _short_statements() -> Iterator[None]:
    """A statement timeout shorter than the lock timeout, so a lock wait ends as a statement timeout. Only around the
    contended write: the seed and the cleanup can take longer than that on a loaded host."""
    with pytest.MonkeyPatch.context() as mp:
        for klass in ("indexing", "jobs"):
            mp.setitem(db_config.TIMEOUT_CLASSES, klass, db_config.TimeoutClass(3_000, 20_000))
        yield


async def test_a_slice_whose_statement_timed_out_on_a_held_row_is_written_again(w: _World) -> None:
    busy = w.record("busy")
    await w.processor.on_new_records([(busy, [])])
    await w.hold(busy.id)
    batch = [(w.record("n1"), []), (w.record("n2"), []), (w.record("busy", "2"), []), (w.record("n3"), [])]
    wait = AsyncMock(side_effect=w.release)

    with _short_statements(), patch.object(dsep, "_RECORDS_PER_TRANSACTION", 2), patch.object(
        dsep, "wait_out_timeout", wait, create=True
    ), patch.object(w.processor, "_write_records_slice", wraps=w.processor._write_records_slice) as slices:
        saved = await w.processor.on_new_records(batch)

    assert wait.await_count == 1
    assert [len(c.args[0]) for c in slices.await_args_list] == [2, 2, 1, 1], "the committed slice is not written again"
    assert len(saved) == 4
    for record, _ in batch:
        assert await w.stored(record.id) is not None, record.external_record_id
    assert (await w.stored(busy.id))["externalRevisionId"] == "2"


async def test_a_decorated_write_whose_statement_timed_out_runs_once_more(w: _World) -> None:
    busy = w.record("busy")
    await w.processor.on_new_records([(busy, [])])
    await w.hold(busy.id)
    wait = AsyncMock(side_effect=w.release)

    with _short_statements(), patch.object(graph_data_store, "wait_out_timeout", wait, create=True):
        await w.processor.on_record_content_update(w.record("busy", "2"), [])

    assert wait.await_count == 1
    assert (await w.stored(busy.id))["externalRevisionId"] == "2"


async def test_a_row_held_past_every_retry_fails_with_the_statement_timeout(w: _World) -> None:
    busy = w.record("busy")
    await w.processor.on_new_records([(busy, [])])
    await w.hold(busy.id)
    wait = AsyncMock()

    with _short_statements(), patch.object(dsep, "wait_out_timeout", wait, create=True), pytest.raises(DbTimeout):
        await w.processor.on_new_records([(w.record("busy", "2"), [])])

    assert wait.await_count == 2, "the timeout budget (two retries)"
    await w.release()
    assert (await w.stored(busy.id))["externalRevisionId"] == "1", "the timed-out write rolled back whole"


# ---- the organisations a record names (``GraphDBTransformer``) ----------------------------------------------------------------------------


@contextlib.contextmanager
def _short_lock_waits(release: AsyncMock) -> Iterator[None]:
    """A lock wait that ends as ``LockTimeout`` at once; the wait before the retry is ``release``."""
    with pytest.MonkeyPatch.context() as mp:
        for klass in ("indexing", "jobs"):
            mp.setitem(db_config.TIMEOUT_CLASSES, klass, db_config.TimeoutClass(60_000, 100))
        mp.setattr(graph_data_store, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": release}))
        yield


def _names(org: str, *names: str) -> EntityResolution:
    resolution = EntityResolution(org_id=org, mode=ResolutionMode.APPLY)
    for name in names:
        resolution.add(ResolvedEntity(
            kind=ORGANIZATION, key=f"{name.casefold()}-{org[-8:]}", name=name, normalized=name.casefold(), is_new=True, decision="new",
            extracted_names=[name],
        ))
    return resolution


async def _named(pg_db: object, w: _World, record_id: str) -> list[str]:
    rows = await pg_db.run(lambda tx: tx.fetch(
        "SELECT to_id FROM graph.edges WHERE org_id = $1 AND coll = 'entityRelations' AND from_id = $2 AND doc->>'origin' = 'EXTRACTED'", w.org, record_id))
    return sorted(r["to_id"].rsplit("-", 1)[0] for r in rows)


async def test_the_organisations_a_record_names_are_replaced_after_a_save_held_the_record(w: _World, pg_db: object) -> None:
    record = w.record("deal")
    await w.processor.on_new_records([(record, [])])
    transformer = GraphDBTransformer(graph_provider=w.p, logger=log)
    await transformer.link_organizations(record, _names(w.org, "Initech"))
    assert await _named(pg_db, w, record.id) == ["initech"]
    await w.hold(record.id)
    release = AsyncMock(side_effect=w.release_before_the_retry)

    with _short_lock_waits(release):
        await transformer.link_organizations(record, _names(w.org, "Hooli", "Globex"))

    assert await _named(pg_db, w, record.id) == ["globex", "hooli"], "a conflict that is only logged leaves the old link"
    assert release.await_count == 1


async def test_a_link_kept_by_a_new_extraction_takes_its_spelling_and_time(w: _World, pg_db: object) -> None:
    record = w.record("deal")
    await w.processor.on_new_records([(record, [])])
    first = _names(w.org, "Initech")
    (entity,) = first.entries.values()
    await w.p.create_organization_if_absent(w.org, {"id": entity.key, "name": "Initech", "normalizedName": "initech"})
    await w.p.batch_create_entity_relations([{
        "_from": f"records/{record.id}", "_to": f"organizations/{entity.key}", "edgeType": "MENTIONS", "origin": "EXTRACTED", "source": "extraction",
        "extractedName": "INITECH", "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
    }])

    await GraphDBTransformer(graph_provider=w.p, logger=log).link_organizations(record, first)

    (link,) = await pg_db.run(lambda tx: tx.fetch(
        """SELECT doc->>'extractedName' AS name, (doc->>'updatedAtTimestamp')::bigint AS at FROM graph.edges
            WHERE org_id = $1 AND coll = 'entityRelations' AND from_id = $2 AND doc->>'origin' = 'EXTRACTED'""", w.org, record.id))
    assert link["name"] == "Initech" and link["at"] > 1


async def test_a_classification_is_cleared_after_a_save_held_the_record(w: _World, pg_db: object) -> None:
    record = w.record("deal")
    await w.processor.on_new_records([(record, [])])
    transformer = GraphDBTransformer(graph_provider=w.p, logger=log)
    await transformer.link_organizations(record, _names(w.org, "Initech"))
    await w.hold(record.id)
    release = AsyncMock(side_effect=w.release_before_the_retry)

    with _short_lock_waits(release):
        await transformer.clear_classification(record.id)

    assert await _named(pg_db, w, record.id) == []
    assert release.await_count == 1
