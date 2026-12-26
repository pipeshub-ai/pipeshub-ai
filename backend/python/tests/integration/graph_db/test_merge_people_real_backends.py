"""One person node per Atlassian Cloud account, on Neo4j 5.26 and ArangoDB 3.12: the people merge job and
``merge_people`` against real servers. The cases are in ``people_merge_support``; PostgreSQL runs them in
``postgres/test_merge_people.py``.

  cd backend/python && PCC_NEO4J_URI=... PCC_ARANGO_URL=... \\
    pytest tests/integration/graph_db/test_merge_people_real_backends.py -m integration
"""
from __future__ import annotations

import contextlib
import logging
import uuid
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import CollectionNames as C
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.integration.graph_db import people_merge_support as cases
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

logger = logging.getLogger(__name__)
ARANGO_DB = "merge_people_it"


async def _cleanup(graph: Any, org: str) -> None:  # noqa: ANN401
    if isinstance(graph, Neo4jProvider):
        await graph.client.execute_query(
            "MATCH (n) WHERE n.id STARTS WITH $org OR n.orgId STARTS WITH $org DETACH DELETE n", parameters={"org": org},
        )
        return
    aql = graph.http_client.execute_aql
    for edges in (C.ENTITY_RELATIONS.value, C.PERMISSION.value, C.ORG_APP_RELATION.value):
        await aql(f"FOR e IN {edges} FILTER CONTAINS(e._from, @org) OR CONTAINS(e._to, @org) REMOVE e IN {edges}",
                  {"org": org})
    for docs in (C.RECORDS.value, C.PEOPLE.value, C.APPS.value, C.ORGS.value):
        await aql(f"FOR d IN {docs} FILTER STARTS_WITH(d._key, @org) REMOVE d IN {docs}", {"org": org})


@pytest.fixture(params=["neo4j", "arango"])
async def store(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[Any, str]]:
    async with contextlib.AsyncExitStack() as stack:
        try:
            graph = await (
                connect_neo4j(logger, monkeypatch) if request.param == "neo4j" else connect_arango(logger, ARANGO_DB)
            )
        except Exception as exc:
            backend_unavailable(request.param, exc)
        disconnect = getattr(graph, "disconnect", None)
        if disconnect is not None:
            stack.push_async_callback(disconnect)
        org = f"org-pm-{uuid.uuid4().hex[:10]}"
        stack.push_async_callback(_cleanup, graph, org)
        yield graph, org


async def _named(graph: Any, org: str) -> dict[str, set[tuple[str, str]]]:  # noqa: ANN401
    if isinstance(graph, Neo4jProvider):
        rows = await graph.client.execute_query(
            "MATCH (r:Record)-[e:ENTITYRELATIONS]-(p:Person) WHERE p.orgId = $org "
            "RETURN r.id AS r, e.edgeType AS t, p.id AS p", parameters={"org": org},
        )
    else:
        rows = await graph.http_client.execute_aql(
            f"FOR e IN {C.ENTITY_RELATIONS.value} FILTER STARTS_WITH(e._to, @people) OR STARTS_WITH(e._from, @people) "
            "LET out = STARTS_WITH(e._from, @people) LET p = DOCUMENT(out ? e._from : e._to) FILTER p.orgId == @org "
            "RETURN {r: PARSE_IDENTIFIER(out ? e._to : e._from).key, t: e.edgeType, p: p._key}",
            {"org": org, "people": f"{C.PEOPLE.value}/"},
        )
    out: dict[str, set[tuple[str, str]]] = {}
    for row in rows or []:
        out.setdefault(str(row["r"]), set()).add((str(row["t"]), str(row["p"])))
    return out


async def test_one_account_is_one_person_and_every_record_names_the_same_accounts(store: tuple[Any, str]) -> None:
    await cases.check_one_node_per_account(*store, _named)


async def test_a_rerun_changes_nothing_and_folds_what_an_older_pod_wrote(store: tuple[Any, str]) -> None:
    await cases.check_rerun_and_old_pod(*store, _named)


async def test_merge_people_folds_only_people_of_the_org_that_hold_no_access(store: tuple[Any, str]) -> None:
    await cases.check_merge_people_contract(*store, _named)
