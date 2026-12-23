"""The startup repair that takes away the heir's way into collections a restore gave back."""

from __future__ import annotations

import logging

from app.migrations.returned_kb_members_migration import (
    MIGRATION_FLAG_KEY,
    run_returned_kb_members_migration,
)
from tests.unit.services.principal_lifecycle.support import FakeGraph, FakeKv

LOG = logging.getLogger("t")


def _world() -> FakeGraph:
    g = FakeGraph()
    g.put("organizations", "org-1")
    for key in ("owner", "heir", "reader", "guest"):
        g.put("users", key, userId=f"id-{key}", orgId="org-1")
        g.link("userAppRelation", "users", key, "apps", "kb", isExternalUser=key == "guest")
    g.link("permission", "users", "reader", "apps", "kb", role="READER")
    g.put("apps", "kb", type="KB", orgId="org-1", createdBy="id-owner")
    g.put("apps", "drive", type="Drive", orgId="org-1", createdBy="id-owner")
    g.link("userAppRelation", "users", "heir", "apps", "drive")
    g.put("apps", "kb-unowned", type="KB", orgId="org-1")
    g.link("userAppRelation", "users", "heir", "apps", "kb-unowned")
    return g


async def test_only_the_leftover_member_goes_and_only_once() -> None:
    g, kv = _world(), FakeKv({})
    before = dict(g.edges)

    assert await run_returned_kb_members_migration(g, kv, LOG) == 1

    assert before.keys() - g.edges.keys() == {("userAppRelation", "users", "heir", "apps", "kb")}
    assert kv.keys[MIGRATION_FLAG_KEY]["done"] is True
    g.edges = before
    assert await run_returned_kb_members_migration(g, kv, LOG) == 0


async def test_a_failed_read_runs_again_next_startup() -> None:
    g, kv = _world(), FakeKv({})

    async def down(*_: object, **__: object) -> dict:
        raise RuntimeError("graph down")

    g.edge_neighbors = down

    assert await run_returned_kb_members_migration(g, kv, LOG) == 0
    assert MIGRATION_FLAG_KEY not in kv.keys
