"""Against real servers: the record query's candidates are the queryable records (in the org, live, no placeholder, no
internal record), whatever their indexing, on Neo4j 5.26, ArangoDB 3.12 and PostgreSQL 18 (``docs/record-query.md``).

Seeded per test: one Jira site, a ticket for every indexing status with and without an indexed copy, each also deleted,
as a placeholder and as an internal record, none with a virtual record.

  cd backend/python && pytest tests/integration/graph_db/test_record_query_queryable_real_backends.py -m integration
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import logging
import uuid
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    OriginTypes,
    ProgressStatus,
)
from app.models.entities import RecordType, TicketRecord
from app.modules.retrieval.entity_permissions import EntityAccessContext
from app.modules.retrieval.record_query.engine import run_record_query
from app.modules.retrieval.record_query.model import RecordQuery
from app.modules.retrieval.record_query.pushdown import pushdown
from app.services.graph_db.common.record_visibility import is_queryable_record
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.integration.graph_db.postgres.pg_support import OrgBound
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
    connect_postgres,
)
from tests.support.eventually import until

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]

ARANGO_DB = "record_query_queryable_it"
logger = logging.getLogger("record-query-queryable-it")
C = CollectionNames
NOW = int(dt.datetime(2026, 12, 20, 10, tzinfo=dt.UTC).timestamp() * 1000)
KINDS = ("live", "deleted", "placeholder", "internal")
FLAG = {"deleted": "isDeleted", "placeholder": "isPlaceholder", "internal": "isInternal"}


def _world() -> list[dict[str, Any]]:
    """One document per status x indexed copy x kind; ``name`` is its id suffix."""
    out = []
    for status in ProgressStatus:
        for copy in (True, None):
            for kind in KINDS:
                doc = {"name": f"{status.value.lower()}-{'copy' if copy else 'nocopy'}-{kind}",
                       "indexingStatus": status.value, "hasIndexedCopy": copy}
                if kind in FLAG:
                    doc[FLAG[kind]] = True
                out.append(doc)
    return out


WORLD = _world()


async def _set_all(graph: IGraphDBProvider, fields: dict[str, dict[str, Any]]) -> None:
    """Write each record's indexing and kind fields in one statement; ``virtualRecordId`` is removed from every one."""
    rows = [{"id": rid, "fields": f} for rid, f in fields.items()]
    if isinstance(graph, Neo4jProvider):
        await graph.client.execute_query(
            "UNWIND $rows AS row MATCH (r:Record {id: row.id}) SET r += row.fields REMOVE r.virtualRecordId",
            parameters={"rows": rows})
        return
    if isinstance(graph, OrgBound):
        await graph._q(lambda tx: tx.execute(
            "UPDATE graph.nodes n SET doc = (n.doc || x.fields) - 'virtualRecordId' FROM jsonb_to_recordset($2::jsonb) AS x(id text, fields jsonb) "
            "WHERE n.org_id = $1 AND n.coll = 'records' AND n.id = x.id", graph.org, json.dumps(rows)), None, write=True)
        return
    await graph.http_client.execute_aql(
        f"FOR row IN @rows UPDATE {{_key: row.id}} WITH MERGE(row.fields, {{virtualRecordId: null}}) "
        f"IN {C.RECORDS.value} OPTIONS {{keepNull: false}}", {"rows": rows})


async def _seed(graph: IGraphDBProvider, org: str, app: str, *, only: list[dict[str, Any]] | None = None) -> None:
    docs = WORLD if only is None else only
    await graph.batch_upsert_nodes([{"id": app, "orgId": org, "name": "JIRA", "type": "JIRA", "appGroup": "JIRA",
                                     "scope": "team", "isActive": True, "createdAtTimestamp": 1,
                                     "updatedAtTimestamp": 1}], C.APPS.value)
    ann = f"{org}-ann"
    await graph.batch_upsert_nodes([{"id": ann, "userId": ann, "orgId": org, "email": f"ann@{org}.test",
                                     "fullName": "Ann", "isActive": True}], C.USERS.value)
    await graph.batch_upsert_records([
        TicketRecord(id=f"{org}-{d['name']}", org_id=org, external_record_id=f"{org}-{d['name']}",
                     record_name=d["name"], origin=OriginTypes.CONNECTOR, connector_name=Connectors.JIRA,
                     connector_id=app, version=1, source_created_at=NOW - i, source_updated_at=NOW - i,
                     weburl=f"https://example.test/{i}", extraction_status=ProgressStatus.NOT_STARTED.value,
                     indexing_status=d["indexingStatus"], record_group_id=None, record_type=RecordType.TICKET,
                     priority="HIGH")
        for i, d in enumerate(docs)])
    await _set_all(graph, {f"{org}-{d['name']}": {k: v for k, v in d.items() if k != "name" and v is not None}
                           for d in docs})

    def edge(from_id: str, from_col: str, to_id: str, to_col: str, **attrs: Any) -> dict[str, Any]:  # noqa: ANN401
        return {"from_id": from_id, "from_collection": from_col, "to_id": to_id, "to_collection": to_col,
                "createdAtTimestamp": 1, **attrs}

    ids = [f"{org}-{d['name']}" for d in docs]
    await graph.batch_create_edges([edge(app, C.APPS.value, r, C.RECORDS.value, relationshipType="PARENT_CHILD")
                                    for r in ids], C.NODE_RELATIONS.value)
    await graph.batch_create_edges([edge(r, C.RECORDS.value, app, C.APPS.value) for r in ids], C.BELONGS_TO.value)
    await graph.batch_create_edges([edge(ann, C.USERS.value, app, C.APPS.value, syncState="COMPLETED",
                                         lastSyncUpdate=1)], C.USER_APP_RELATION.value)
    await graph.batch_create_edges([edge(ann, C.USERS.value, r, C.RECORDS.value, type="USER", role="READER")
                                    for r in ids], C.PERMISSION.value)


async def _cleanup(graph: IGraphDBProvider, org: str) -> None:
    if isinstance(graph, Neo4jProvider):
        await graph.client.execute_query(
            "MATCH (n) WHERE n.id STARTS WITH $org OR n.orgId STARTS WITH $org DETACH DELETE n", parameters={"org": org},
        )
        return
    aql = graph.http_client.execute_aql
    for edges in (C.IS_OF_TYPE.value, C.NODE_RELATIONS.value, C.BELONGS_TO.value, C.PERMISSION.value,
                  C.USER_APP_RELATION.value):
        await aql(f"FOR e IN {edges} FILTER CONTAINS(e._from, @org) OR CONTAINS(e._to, @org) REMOVE e IN {edges}",
                  {"org": org})
    for docs in (C.RECORDS.value, C.TICKETS.value, C.USERS.value, C.APPS.value):
        await aql(f"FOR d IN {docs} FILTER STARTS_WITH(d._key, @org) REMOVE d IN {docs}", {"org": org})


@pytest.fixture(params=["neo4j", "arango", "postgres"])
async def store(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[Any, str]]:
    async with contextlib.AsyncExitStack() as stack:
        if request.param == "postgres":
            graph, _db, org = await stack.enter_async_context(connect_postgres(logger))
            yield graph, org
            return
        try:
            graph = await (
                connect_neo4j(logger, monkeypatch) if request.param == "neo4j" else connect_arango(logger, ARANGO_DB)
            )
        except Exception as exc:
            backend_unavailable(request.param, exc)
        disconnect = getattr(graph, "disconnect", None)
        if disconnect is not None:
            stack.push_async_callback(disconnect)
        org = f"org-rqq-{uuid.uuid4().hex[:10]}"
        stack.push_async_callback(_cleanup, graph, org)
        yield graph, org


def _context(org: str) -> EntityAccessContext:
    app = f"{org}-app"
    return EntityAccessContext(org_id=org, user_key=f"{org}-ann", app_level_app_ids=frozenset(),
                               record_level_app_ids=frozenset({app}), record_group_ids=frozenset(),
                               app_names={app: "Jira"})


HIGH = RecordQuery.model_validate({"where": [{"field": "priority", "in": ["HIGH"]}], "limit": 50})


async def test_candidates_are_the_queryable_records_whatever_their_indexing(store: tuple[Any, str]) -> None:
    graph, org = store
    await _seed(graph, org, f"{org}-app")
    found = await graph.get_record_query_candidates(org, connector_ids=[f"{org}-app"], pushdown=pushdown(HIGH),
                                                    scan_cap=1000, timeout_seconds=60)
    expected = {f"{org}-{d['name']}" for d in WORLD if is_queryable_record({**d, "orgId": org}, org)}
    assert {k.id for k in found.keys} == expected
    assert len(expected) == len(ProgressStatus) * 2
    result = await run_record_query(graph, _context(org), HIGH)
    assert (result.total, result.approximate) == (len(expected), False)
    # Searchable: every record with an indexed copy, and the completed one without; the other eleven are not yet.
    assert result.text_pending + result.text_never == len(ProgressStatus) - 1


@pytest.mark.parametrize("kind", ["placeholder", "internal"])
async def test_a_placeholder_or_internal_record_that_is_the_only_match_gives_none(
    store: tuple[Any, str], kind: str,
) -> None:
    graph, org = store
    only = [{"name": f"only-{kind}", "indexingStatus": ProgressStatus.COMPLETED.value, "hasIndexedCopy": True,
             FLAG[kind]: True}]
    await _seed(graph, org, f"{org}-app", only=only)
    result = await run_record_query(graph, _context(org), HIGH)
    assert result.total == 0


def _operators(plan: Any) -> list[str]:  # noqa: ANN401
    out = [f"{plan['operatorType']} {plan.get('args', {}).get('Details', '')}"]
    for child in plan.get("children", []):
        out += _operators(child)
    return out


OTHER_ORGS, THEIR_RECORDS = 40, 100


async def _among_other_organizations(graph: Neo4jProvider, org: str) -> None:
    """Records of other organizations, and statistics that know them. Where the store holds one organization, or its
    indexes were last sampled while it was empty, a seek saves nothing and Neo4j may plan without one, or seek
    twice under a Union. ``_cleanup`` removes the records, their organizations start with ``org``."""
    run = graph.client.execute_query
    await run("UNWIND range(1, $orgs) AS o UNWIND range(1, $records) AS i WITH $org + '-other' + o AS other, i "
              "CREATE (:Record {id: other + '-' + i, orgId: other, connectorId: other + '-app'})",
              parameters={"org": org, "orgs": OTHER_ORGS, "records": THEIR_RECORDS})
    for index in await run("SHOW INDEXES YIELD name, type, labelsOrTypes "
                           "WHERE type = 'RANGE' AND labelsOrTypes = ['Record'] RETURN name"):
        await run("CALL db.resampleIndex($name)", parameters={"name": index["name"]})

    async def sampled() -> bool:
        counts = (await run("CALL db.stats.retrieve('GRAPH COUNTS') YIELD data RETURN data"))[0]["data"]
        known = {tuple(i["properties"]): i for i in counts["indexes"] if i.get("labels") == ["Record"]}
        # Sampling runs on its own time: with updates left to count, the sizes are an earlier test's.
        return all(known[(key,)]["updatesSinceEstimation"] == 0 and known[(key,)]["estimatedUniqueSize"] >= OTHER_ORGS
                   for key in ("orgId", "connectorId"))

    assert await until(sampled, timeout=60), "Neo4j did not sample the record indexes"
    await run("CALL db.clearQueryCaches()")


@pytest.mark.neo4j_only
@pytest.mark.parametrize("where", [
    [{"field": "priority", "in": ["HIGH"]}], [], [{"field": "updated", "from": "2026-12-01", "to": "2026-12-20"}],
])
async def test_the_neo4j_candidate_statement_reads_with_one_index_seek(
    store: tuple[Any, str], where: list[dict[str, Any]],
) -> None:
    """The live term is a single comparison. Spelled as an OR, Neo4j plans one connector seek per branch under a Union on
    a large store, each reading the whole connector (about seventeen times the db hits at a million records), and a
    scan with no seek on a small one."""
    graph, org = store
    assert isinstance(graph, Neo4jProvider), "neo4j_only leaves the other legs out of collection"
    await _seed(graph, org, f"{org}-app")
    await _among_other_organizations(graph, org)
    sent: list[tuple[str, dict[str, Any]]] = []
    real = graph.client.execute_query

    async def capture(query: str, parameters: dict[str, Any] | None = None, **kw: Any) -> Any:  # noqa: ANN401
        sent.append((query, dict(parameters or {})))
        return await real(query, parameters=parameters, **kw)

    query = RecordQuery.model_validate({"where": where, "limit": 50})
    with patch.object(graph.client, "execute_query", side_effect=capture):
        await graph.get_record_query_candidates(org, connector_ids=[f"{org}-app"], pushdown=pushdown(query),
                                                scan_cap=1000, timeout_seconds=60)
    assert sent
    for cypher, parameters in sent:
        async with graph.client.driver.session(database=graph.client.database) as session:
            summary = await (await session.run("EXPLAIN " + cypher, parameters)).consume()
        ops = _operators(summary.plan)
        assert not [o for o in ops if "Union" in o], ops
        # Spelled as an OR, the plan seeks once per branch on a large store and scans the label on a small one.
        assert len([o for o in ops if "Seek" in o]) == 1, ops
        assert not [o for o in ops if o.startswith(("AllNodesScan", "NodeByLabelScan"))], ops
