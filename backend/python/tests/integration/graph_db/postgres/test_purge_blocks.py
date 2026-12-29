"""The code blocks of purged records on the PostgreSQL graph provider (CG24): the purge removes them in its unit, and
``delete_orphan_blocks`` removes only orphans. The cases are in ``../purge_blocks_support.py``; Neo4j and ArangoDB run them
in ``../test_purge_blocks_real_backends.py`` (the same-id race and the edge conflict have no window here: one unit).

Needs a migrated database: PG_CORE_URL, PG_POOLER=none.
"""
from __future__ import annotations

import pytest

from tests.integration.graph_db import purge_blocks_support as cases

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]


async def test_the_purge_removes_the_blocks_of_what_it_purged(pg_provider) -> None:
    await cases.purge_removes_the_blocks(pg_provider, "postgres")


async def test_the_janitor_removes_only_orphans(pg_provider) -> None:
    await cases.the_janitor_removes_only_orphans(pg_provider, "postgres")


async def test_the_janitor_delete_rechecks_the_record(pg_provider) -> None:
    await cases.the_janitor_delete_rechecks_the_record(pg_provider, "postgres")


async def test_the_guarded_block_delete_keeps_a_records_blocks(pg_provider) -> None:
    """``only_if_record_gone`` (the purger's delete for recovered ids) keeps the blocks of a record that exists."""
    org = cases._org()
    await cases._mk_org(pg_provider, org)
    with cases.for_org(org, job=cases.JOB):
        await pg_provider.batch_upsert_nodes([cases.rec("live", org)], cases.RECORDS)
        await pg_provider.batch_upsert_nodes([cases.blk(r, org, i) for r in ("live", "gone") for i in range(2)], cases.BLOCKS)
        assert await pg_provider.delete_blocks_for_records(["live", "gone"], only_if_record_gone=True) == 2
    assert await cases.blocks_of(pg_provider, "postgres", org, "live") == 2
    assert await cases.blocks_of(pg_provider, "postgres", org, "gone") == 0


async def test_the_janitor_keeps_a_block_refreshed_while_its_delete_waits(pg_provider) -> None:
    """An orphan block updated (fresh ``updatedAtTimestamp``) by a writer that commits while the janitor's delete waits on its row lock is
    not deleted: the rows are locked first, so the delete reads the committed age."""
    import asyncio
    import json
    import os

    import asyncpg

    org = cases._org()
    await cases._mk_org(pg_provider, org)
    with cases.for_org(org, job=cases.JOB):
        await pg_provider.batch_upsert_nodes([cases.blk("gone", org, 0)], cases.BLOCKS)
    writer = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        tx = writer.transaction()
        await tx.start()
        await writer.execute("UPDATE graph.nodes SET doc = doc || $3::jsonb WHERE org_id = $1 AND coll = 'blocks' AND id = $2",
                             org, "gone-0", json.dumps({"updatedAtTimestamp": cases.NOW}))
        sweep = asyncio.create_task(cases.sweep(pg_provider, org, dry_run=False, limit=1000))
        await asyncio.sleep(2)  # the delete is waiting on the writer's row lock
        assert not sweep.done()
        await tx.commit()
        _, deleted, _ = await asyncio.wait_for(sweep, 60)
    finally:
        await writer.close()
    assert deleted == 0
    assert await cases.blocks_of(pg_provider, "postgres", org, "gone") == 1
