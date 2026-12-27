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
