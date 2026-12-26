"""One person node per Atlassian Cloud account on PostgreSQL: the cases of ``people_merge_support``, as Neo4j and
ArangoDB run them in ``test_merge_people_real_backends.py``.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import pytest

from tests.integration.graph_db import people_merge_support as cases

from .pg_support import OrgBound, StandInProvider, new_org

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.integration


@pytest.fixture
async def store(pg_db) -> AsyncIterator[tuple[OrgBound, str]]:
    org = new_org()
    graph = OrgBound(StandInProvider(logging.getLogger("pm"), pg_db), org)
    try:
        yield graph, org
    finally:
        from app.core.org_context import OrgContext, bind

        with bind(OrgContext(org, None, "job", "job:test", "t")):
            await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", org), write=True)
            await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", org), write=True)


async def _named(graph: Any, org: str) -> dict[str, set[tuple[str, str]]]:  # noqa: ANN401
    rows = await graph._q(lambda tx: tx.fetch(
        "SELECT CASE WHEN e.to_coll = 'person' THEN e.from_id ELSE e.to_id END AS r, e.doc->>'edgeType' AS t, "
        "CASE WHEN e.to_coll = 'person' THEN e.to_id ELSE e.from_id END AS p FROM graph.edges e WHERE e.org_id = $1 "
        "AND e.coll = 'entityRelations' AND (e.to_coll = 'person' OR e.from_coll = 'person')", org), None)
    out: dict[str, set[tuple[str, str]]] = {}
    for row in rows:
        out.setdefault(str(row["r"]), set()).add((str(row["t"]), str(row["p"])))
    return out


async def test_one_account_is_one_person_and_every_record_names_the_same_accounts(store: tuple[Any, str]) -> None:
    await cases.check_one_node_per_account(*store, _named)


async def test_a_rerun_changes_nothing_and_folds_what_an_older_pod_wrote(store: tuple[Any, str]) -> None:
    await cases.check_rerun_and_old_pod(*store, _named)


async def test_merge_people_folds_only_people_of_the_org_that_hold_no_access(store: tuple[Any, str]) -> None:
    await cases.check_merge_people_contract(*store, _named)
