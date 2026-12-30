"""GitLab's check of stored confidential issues, on PostgreSQL: a member who left loses their author or assignee grant,
one who may now read the issue gains one, and nothing but the issue's direct grants changes. The Neo4j and ArangoDB
cases are in ``../test_gitlab_confidential_rejudge_real_backends.py``.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""

from __future__ import annotations

import logging
import uuid
from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db.gitlab_rejudge_support import Rejudge, World, seed_world

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.integration

logger = logging.getLogger("gitlab-confidential-rejudge-pg")


@pytest.fixture
async def store(pg_provider, pg_db, org_ctx) -> AsyncIterator:
    orgs: list[str] = []

    async def make(**kw) -> tuple[World, Rejudge]:
        world = World(run=uuid.uuid4().hex[:10], **kw)
        orgs.append(world.org_id)
        with org_ctx(world.org_id):
            return world, await seed_world(pg_provider, world, logger)

    yield make, org_ctx
    for org in orgs:
        with org_ctx(org):
            await pg_db.run(lambda tx, o=org: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", o), write=True)
            await pg_db.run(lambda tx, o=org: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", o), write=True)


async def test_a_member_who_left_loses_their_grant_and_one_who_may_read_gains_one(store) -> None:
    make, org_ctx = store
    world, check = await make()
    with org_ctx(world.org_id):
        assert await check.grants() == {(check.user("bob"), "OWNER"), (check.user("carol"), "OWNER")}
        inherit = await check.edges_from_issue("inheritPermissions")
        belongs = await check.edges_from_issue("belongsTo")
        assert inherit, "the issue inherits its confidential group's access"

        await check.run(["bob", "erin"])  # carol left the project

        assert await check.grants() == {(check.user("bob"), "OWNER"), (check.user("erin"), "OWNER")}
        assert await check.edges_from_issue("inheritPermissions") == inherit, "only the direct grants change"
        assert await check.edges_from_issue("belongsTo") == belongs
        assert check.problems == []


async def test_a_grant_the_check_cannot_name_is_kept_and_the_missing_ones_added(store) -> None:
    make, org_ctx = store
    world, check = await make(org_grant=True)
    with org_ctx(world.org_id):
        before = await check.grants()
        assert any(p == f"organizations/{world.org_id}" for p, _ in before)

        await check.run(["bob", "erin"])

        after = await check.grants()
        assert before - after == {(check.user("carol"), "OWNER")}, "only the member who left loses a grant"
        assert (check.user("erin"), "OWNER") in after
        assert any("kept their access" in p for p in check.problems)

        await check.run(["bob", "erin"])
        assert await check.grants() == after, "the next run changes nothing"


async def test_a_user_whose_node_names_no_org_keeps_their_grant(store) -> None:
    make, org_ctx = store
    world, check = await make(bob_without_org=True)
    with org_ctx(world.org_id):
        assert (check.user("bob"), "OWNER") in await check.grants()

        await check.run(["bob", "carol"])

        assert (check.user("bob"), "OWNER") in await check.grants()
