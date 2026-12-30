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
    test_a_batch_and_a_delete_of_its_records_at_once_both_finish,  # noqa: F401
    test_a_batch_that_meets_a_writer_holding_its_rows_in_the_other_order_keeps_its_write,  # noqa: F401
    test_a_content_save_with_another_checksum_under_the_same_revision_is_new_content,  # noqa: F401
    test_a_metadata_save_does_not_name_content_that_was_not_indexed,  # noqa: F401
    test_a_metadata_save_stores_a_revision_that_brings_no_other_content,  # noqa: F401
    test_a_permission_save_that_restores_the_links_keeps_the_stored_content_identity,  # noqa: F401
    test_a_record_a_save_holds_as_present_is_not_deleted_under_it,  # noqa: F401
    test_a_record_in_the_trash_that_is_sent_again_under_a_new_id_is_locked,  # noqa: F401
    test_a_record_read_before_a_replace_keeps_the_new_content_fields,  # noqa: F401 -- collected here
    test_a_row_a_save_only_read_is_not_committed_over_a_change,  # noqa: F401
    test_a_row_read_for_a_save_cannot_be_changed_before_the_commit,  # noqa: F401
    test_a_save_run_again_takes_what_is_stored_then_not_what_its_first_try_took,  # noqa: F401
    test_a_save_takes_nothing_from_the_row_of_another_org,  # noqa: F401
    test_a_save_that_cannot_keep_the_stored_content_fails_and_writes_nothing,  # noqa: F401
    test_a_save_that_cannot_name_the_records_org_is_refused,  # noqa: F401
    test_a_save_that_loses_a_write_conflict_is_run_again,  # noqa: F401
    test_a_save_with_no_org_bound_reads_under_its_processors_org,  # noqa: F401
    test_a_save_works_in_the_default_mode_with_its_org_bound,  # noqa: F401
    test_a_write_committed_after_the_first_read_of_a_save_is_kept,  # noqa: F401
    test_an_item_moved_edited_and_reshared_keeps_its_content_identity_until_the_content_is_saved,  # noqa: F401
    test_another_writers_change_is_never_lost_to_a_save,  # noqa: F401
    test_no_call_to_storage_or_the_broker_is_made_while_a_move_holds_its_row_locks,  # noqa: F401
    test_the_content_save_is_not_held_to_the_outcome_the_earlier_saves_carried,  # noqa: F401
    test_the_earlier_saves_store_no_mark_of_content_where_none_is_stored_yet,  # noqa: F401
    test_the_later_of_two_changes_to_the_same_thing_is_written,  # noqa: F401
    test_the_row_lock_writes_nothing_and_takes_only_the_rows_of_the_org_given,  # noqa: F401
    test_the_saved_access_lists_are_dropped_once_the_old_folder_no_longer_reaches_the_item,  # noqa: F401
    test_two_changes_made_from_the_same_read_are_both_kept,  # noqa: F401
    world,
)
from tests.support.eventually import until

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


async def test_two_batch_updates_of_the_same_records_in_opposite_order_both_commit(
    graph: PostgresGraphProvider, org_id: str,
) -> None:
    processor, record_id = await world(graph, org_id)
    ids = sorted(r.id for r in await _files(graph, processor, record_id, 20))

    holder = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        held = holder.transaction()
        await held.start()
        assert await holder.fetchval(
            "SELECT 1 FROM graph.nodes WHERE org_id = $1 AND coll = 'records' AND id = $2 FOR UPDATE", org_id, ids[10],
        )
        updates = [
            asyncio.create_task(graph.batch_update_nodes([{"id": i, "orgId": org_id} for i in order], "records"))
            for order in (ids, ids[::-1])
        ]
        watcher = await asyncpg.connect(os.environ["PG_ADMIN_URL"])  # inside a transaction the view does not change
        try:
            assert await until(lambda: watcher.fetchval("""SELECT count(*) >= 2 FROM pg_stat_activity
                    WHERE datname = current_database() AND wait_event_type = 'Lock'""")), "the updates never both waited"
        finally:
            await watcher.close()
        assert not any(update.done() for update in updates)
        await held.rollback()
        await asyncio.wait_for(asyncio.gather(*updates), timeout=60)
    finally:
        await holder.close()


async def test_a_save_takes_as_many_statements_for_500_records_as_for_2(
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

    await processor.batch_upsert_records(records[:2])
    two = len(sent)
    sent.clear()
    await processor.batch_upsert_records(records)

    assert two and len(sent) == two, sent

