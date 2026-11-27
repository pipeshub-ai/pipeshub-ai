"""S8a TC-2c on PostgreSQL: the stored row the git source's listing reads equals the row the processor's transactional read
gives, for every state a synced file can be in (the Neo4j and ArangoDB run is ``../test_stored_row_equality.py``).

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

import pytest

from app.core.org_context import OrgContext, bind
from tests.integration.graph_db.stored_row_equality_cases import (
    check_divergent,
    check_equality,
    check_visibility,
)
from tests.integration.graph_db.stored_row_equality_support import World, build_world

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.integration


@pytest.fixture
async def world(pg_provider, pg_db, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    monkeypatch.setenv("PG_RUNTIME_SERVICE", "connectors")
    org = uuid.uuid4().hex[:24]
    with bind(OrgContext(org, None, "job", "job:test", "t")):
        built = await build_world(pg_provider, org, with_org_node=False)
        try:
            yield built
        finally:
            await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", org), write=True)
            await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", org), write=True)


async def test_the_listing_row_equals_the_transactional_row_in_every_state(world: World) -> None:
    with bind(OrgContext(world.org, None, "job", "job:test", "t")):
        await check_equality(world)


async def test_the_listing_separates_live_and_trashed_records_as_the_sync_pages_them(world: World) -> None:
    with bind(OrgContext(world.org, None, "job", "job:test", "t")):
        await check_visibility(world)


@pytest.mark.xfail(strict=True, reason="QA-S8a-1 finding: the transactional read returns the base Record, which has no file_hash, "
                   "so StoredRow.sha falls back to external_revision_id; the listing returns the typed record. They differ "
                   "when a record's revision is not its content hash")
async def test_a_record_with_a_revision_apart_from_its_hash_gives_one_row(world: World) -> None:
    with bind(OrgContext(world.org, None, "job", "job:test", "t")):
        await check_divergent(world)
