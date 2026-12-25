"""``stale_record_writes_contract`` against a real PostgreSQL, and what is particular to its row locks.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_ADMIN_URL, PG_POOLER=none.
"""
from __future__ import annotations

import asyncio
import os
import uuid
from typing import TYPE_CHECKING

import asyncpg
import pytest

from app.core.db import DeadlockDetected
from app.models.entities import FileRecord, RecordType
from tests.integration.graph_db.stale_record_writes_contract import (
    test_a_record_read_before_a_replace_keeps_the_new_content_fields,  # noqa: F401 -- collected here
    test_a_row_read_for_a_save_cannot_be_changed_before_the_commit,  # noqa: F401
    test_a_save_takes_nothing_from_the_row_of_another_org,  # noqa: F401
    test_a_save_that_cannot_keep_the_stored_content_fails_and_writes_nothing,  # noqa: F401
    test_a_save_that_loses_a_write_conflict_is_run_again,  # noqa: F401
    world,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from contextlib import AbstractContextManager

    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )
    from app.services.graph_db.postgres.provider import PostgresGraphProvider

pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.timeout(300)]


@pytest.fixture
def graph(pg_service_provider: PostgresGraphProvider) -> PostgresGraphProvider:
    return pg_service_provider


@pytest.fixture
def org_id(org_ctx: Callable[[str], AbstractContextManager]) -> Iterator[str]:
    org = uuid.uuid4().hex[:24]          # the form the store takes an org id in
    with org_ctx(org):
        yield org


@pytest.fixture
def write_conflict() -> Callable[[], Exception]:
    return lambda: DeadlockDetected("deadlock detected")


async def _files(
    graph: PostgresGraphProvider, processor: DataSourceEntitiesProcessor, record_id: str, count: int,
) -> list[FileRecord]:
    """``count`` files beside the world's one, each as read back from the store."""
    first = await graph.get_file_record_by_id(record_id)
    run = uuid.uuid4().hex[:8]
    new = [
        FileRecord(
            id=f"{run}-{i:04d}", org_id=first.org_id, record_name=f"{i}.txt", record_type=RecordType.FILE,
            external_record_id=f"{run}-{i}", external_revision_id="1", version=0, origin=first.origin,
            connector_name=first.connector_name, connector_id=first.connector_id, is_file=True, md5_hash="old",
            size_in_bytes=3,
        )
        for i in range(count)
    ]
    await processor.batch_upsert_records(new)
    return [await graph.get_file_record_by_id(r.id) for r in new]


async def test_two_saves_of_the_same_records_in_opposite_order_both_commit(
    graph: PostgresGraphProvider, org_id: str,
) -> None:
    processor, record_id = await world(graph, org_id)
    records = await _files(graph, processor, record_id, 20)
    middle = records[len(records) // 2].id

    # Holding a row in the middle lets each save lock what it reaches first: in two orders, that is a deadlock.
    holder = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        held = holder.transaction()
        await held.start()
        assert await holder.fetchval(
            "SELECT 1 FROM graph.nodes WHERE org_id = $1 AND coll = 'records' AND id = $2 FOR UPDATE", org_id, middle,
        )
        saves = [
            asyncio.create_task(processor.batch_upsert_records([r.model_copy() for r in order]))
            for order in (records, records[::-1])
        ]
        await asyncio.sleep(1)
        assert not any(save.done() for save in saves)
        await held.rollback()
        await asyncio.wait_for(asyncio.gather(*saves), timeout=60)
    finally:
        await holder.close()


async def test_a_save_takes_as_many_statements_for_500_records_as_for_1(
    graph: PostgresGraphProvider, org_id: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    processor, record_id = await world(graph, org_id)
    records = await _files(graph, processor, record_id, 500)
    sent: list[str] = []

    def counted(method: str) -> None:
        run = getattr(asyncpg.Connection, method)

        async def call(self: asyncpg.Connection, query: str, *args: object, **kwargs: object) -> object:
            sent.append(query)
            return await run(self, query, *args, **kwargs)

        monkeypatch.setattr(asyncpg.Connection, method, call)

    for method in ("execute", "executemany", "fetch", "fetchrow", "fetchval"):
        counted(method)

    await processor.batch_upsert_records(records[:1])
    one = len(sent)
    sent.clear()
    await processor.batch_upsert_records(records)

    assert one and len(sent) == one, sent

