"""``get_connector_accounts`` on PostgreSQL against a real database: the cases of ``connector_accounts_support``, in the
ambient org, and no org is an error rather than the ambient one.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from app.core.org_context import MissingOrgContext
from tests.integration.graph_db import connector_accounts_support as cases

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.integration


@pytest.fixture
async def world(pg_provider: Any, pg_db: Any, org_ctx: Any) -> AsyncIterator[cases.World]:  # noqa: ANN401
    w = cases.World.new()
    for org in (w.org, w.other_org):
        with org_ctx(org):
            await cases.seed(pg_provider, w, org=org)
    try:
        yield w
    finally:
        for org in (w.org, w.other_org):
            with org_ctx(org):
                await pg_db.run(lambda tx, o=org: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", o), write=True)
                await pg_db.run(lambda tx, o=org: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", o), write=True)


async def test_a_person_maps_to_their_accounts_and_an_account_back(pg_provider: Any, world: cases.World,  # noqa: ANN401
                                                                   org_ctx: Any) -> None:  # noqa: ANN401
    with org_ctx(world.org):
        await cases.check_both_directions(pg_provider, world)


async def test_another_org_reads_nothing(pg_provider: Any, world: cases.World, org_ctx: Any) -> None:  # noqa: ANN401
    with org_ctx(world.org):
        await cases.check_another_org_reads_nothing(pg_provider, world)
    with org_ctx(world.other_org):
        assert await pg_provider.get_connector_accounts(world.other_org, world.app, node_ids=[world.ann]) == []


async def test_no_org_is_an_error(pg_provider: Any, world: cases.World, org_ctx: Any) -> None:  # noqa: ANN401
    with org_ctx(world.org), pytest.raises(MissingOrgContext):
        await pg_provider.get_connector_accounts("", world.app, node_ids=[world.ann])
    with pytest.raises(MissingOrgContext):
        await pg_provider.get_connector_accounts(world.org, world.app, node_ids=[world.ann])
