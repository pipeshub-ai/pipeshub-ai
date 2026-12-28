"""The upload states of custom sources over a real Neo4j: the file operations as ``Content`` and the clean-up run
them, with the storage service stood in for."""
from __future__ import annotations

import logging
import uuid
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.sources.custom_source.cleanup import CustomSourceCleanupTask
from app.connectors.sources.custom_source.content import Content, Ready, Unchanged
from app.connectors.sources.custom_source.model import IngestContext, LedgerRow
from app.connectors.sources.custom_source.rules import internal_id
from app.connectors.sources.custom_source.writer import RequestRefused
from app.services.graph_db.ingest_rows import INGEST_COLLECTIONS, RowKey
from app.services.graph_db.neo4j.ingest_rows import (
    CONSTRAINTS,
    INDEXES,
    Neo4jIngestRows,
)
from app.services.janitor.state import AttemptLedger, TaskState
from app.services.janitor.task import JanitorContext
from tests.integration.graph_db import ingest_rows_contract as contract
from tests.integration.real_graph import connect_neo4j
from tests.unit.connectors.sources.custom_source.upload_fakes import (
    DAY,
    Config,
    Storage,
    entry,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.neo4j_only, pytest.mark.timeout(300)]

LOG = logging.getLogger("custom-source-uploads")


@pytest.fixture
async def harness(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[contract.Harness]:
    provider = await connect_neo4j(LOG, monkeypatch)
    for statement in [*CONSTRAINTS, *INDEXES]:
        await provider.client.execute_query(statement)
    h = contract.Harness(provider, Neo4jIngestRows(provider), [*INGEST_COLLECTIONS])
    try:
        yield h
    finally:
        await h.clean_up()
        await provider.disconnect()


async def test_a_file_from_start_to_clean_up(harness: contract.Harness) -> None:
    h = harness
    source = await h.source(ingestCredentials=["client"])
    clock = [contract.NOW]
    store = GraphDataStore(LOG, h.provider)
    storage = Storage()
    content = Content(store, h.store, storage, Config(), now_ms=lambda: clock[0])
    ctx = IngestContext(h.org, source, "actor", "client", "request")
    item, spare = f"a-{uuid.uuid4().hex}", f"b-{uuid.uuid4().hex}"

    with h.scope(h.org):
        first, second = await content.start(ctx, [entry(item), entry(spare, b"other")])
        storage.sent[first.url], storage.sent[second.url] = b"hello", b"other"
        ready, spare_ready = await content.finish(ctx, [first.upload_id, second.upload_id])
        assert isinstance(ready, Ready) and isinstance(spare_ready, Ready)
        stored = await content.read_ref(ctx, internal_id(h.org, source, "item", item), ready.content_ref)

        async with store.transaction() as tx:
            await content.keep(tx, h.org, source, stored.upload_id, stored.document_id)
        assert await content.start(ctx, [entry(item)]) == [Unchanged(stored.upload_id)]
        async with store.transaction() as tx:  # pushed again: it keeps what it holds, and drops nothing
            await content.keep(tx, h.org, source, stored.upload_id, stored.document_id)
            await content.release(tx, h.org, source, stored.document_id)
        assert await content.start(ctx, [entry(item)]) == [Unchanged(stored.upload_id)]

    # another org reaches none of it, with this org's ids
    other = IngestContext(h.other_org, source, "actor", "client", "request")
    with h.scope(h.other_org):
        with pytest.raises(RequestRefused, match="not_found"):
            await content.abort(other, [spare_ready.upload_id])
        async with store.transaction() as tx:
            await content.release(tx, h.other_org, source, stored.document_id)

    async def sweep() -> None:
        task = CustomSourceCleanupTask(content, h.store, store)
        with h.scope(h.org):
            await task._uploads(_context(h, clock[0]), h.org)

    clock[0] += 2 * DAY
    await sweep()
    assert storage.files() == 1, "the kept file, and nothing of the spare one or of what was sent"
    with h.scope(h.org):
        assert await h.store.page_unfinished_uploads(h.org, 2**53, 100) == []
        async with store.transaction() as tx:
            await content.release(tx, h.org, source, stored.document_id)
    clock[0] += DAY
    await sweep()
    assert storage.files() == 0
    with h.scope(h.org):
        assert await h.store.page_unfinished_uploads(h.org, 2**53, 100) == []
        async with store.transaction() as tx:
            assert await h.store.read_uploads(
                tx.txn, h.org, source, [stored.upload_id, f"doc_{stored.document_id}"],
            ) == {}


async def test_expired_rows_of_a_real_graph(harness: contract.Harness) -> None:
    h = harness
    source = await h.source(ingestCredentials=["client"])
    store = GraphDataStore(LOG, h.provider)
    keys = [RowKey(str(uuid.uuid4()), "item", name) for name in ("gone", "stays")]
    with h.scope(h.org):
        async with store.transaction() as tx:
            rows = await h.store.lock_rows(tx.txn, h.org, source, keys)
            await h.store.save_rows(tx.txn, h.org, [
                LedgerRow(h.org, source, k.id, "item", k.external_id, state="deleted", expires_at=at)
                for k, at in zip(keys, (contract.NOW - 1, contract.NOW + DAY))
                if rows[k.id]
            ])
        task = CustomSourceCleanupTask(None, None, None)
        counts, _ = await task._expired(_context(h, contract.NOW), h.org, None)
        assert counts["deleted"] == 1 and counts["failed"] == 0
        async with store.transaction() as tx:
            left = await h.store.read_rows(tx.txn, h.org, source, [k.id for k in keys])
    assert list(left) == [keys[1].id]


def _context(h: contract.Harness, now: int) -> JanitorContext:
    return JanitorContext(
        app_container=None, graph_provider=h.provider, config_service=Config(), raw_config_service=None,
        settings=None, task=SimpleNamespace(dry_run=False), cursor={}, attempts=AttemptLedger(TaskState(), now_ms=now), now_ms=now, logger=LOG,
    )
