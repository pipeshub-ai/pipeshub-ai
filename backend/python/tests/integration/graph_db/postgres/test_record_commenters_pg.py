"""The commenters-only write on PostgreSQL: COMMENTED_BY and commenterCount are replaced, every other person edge stays,
and a later sync that did not read the comments keeps them (the case of ``../test_record_commenters_real_backends.py``).

Needs a migrated database: PG_CORE_URL (a ``pipeshub_connectors_login`` DSN), PG_POOLER=none.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db.record_commenters_support import (
    check_commenters_only_write,
    check_commenters_partial_marks,
    users,
)

from .test_access import w as w

if TYPE_CHECKING:
    from .test_access import World

pytestmark = pytest.mark.integration


async def test_a_commenters_only_write_replaces_commenters_and_keeps_every_other_person_edge(
    w: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for user in users(w.org):
        await w.nodes("users", user)
        await w.edge("belongsTo", ("users", user["_key"]), ("organizations", w.org), entityType="ORGANIZATION")

    async def edges(record_id: str) -> list[tuple[str, str]]:
        rows = await w.p._q(lambda tx: tx.fetch(
            "SELECT to_id, doc->>'edgeType' AS t FROM graph.edges WHERE org_id = $1 AND coll = 'entityRelations' "
            "AND from_coll = 'records' AND from_id = $2 AND to_coll = 'users' ORDER BY 1, 2", w.org, record_id), None)
        return [(r["to_id"], r["t"]) for r in rows]

    await check_commenters_only_write(w.p, w.org, edges, monkeypatch)


async def test_the_commenters_partial_mark_is_set_kept_and_settled(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    for user in users(w.org):
        await w.nodes("users", user)
        await w.edge("belongsTo", ("users", user["_key"]), ("organizations", w.org), entityType="ORGANIZATION")
    await check_commenters_partial_marks(w.p, w.org, monkeypatch)
