"""Against real servers: attribute conditions on Jira records, answered by the graph exactly and only over records the
asker can read, on Neo4j 5.26, ArangoDB 3.12 and PostgreSQL 18 (``docs/record-query.md``, "Attributes").

Seeded per test: one Jira site with a project, tickets carrying custom field values the way each writer stores them (a
claim map written with the record, and the claim writer's map with its source version and chunk stamps, one of them
read before the record last changed, one never read), a Zendesk ticket holding the same key text, and a member, Ann,
who reads some of them.

  docker compose -f deployment/docker-compose/integration/docker-compose.integration.graph-db.yml \\
    up -d --wait neo4j-graph-it arango-graph-it
  cd backend/python && pytest tests/integration/graph_db/test_record_query_attributes_real_backends.py -m integration

PostgreSQL: ``scripts/pg_graph_it_local.sh`` (``tests/integration/real_graph.py`` says what it needs).
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import json
import logging
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import pytest

from app.agents.actions.knowledge_graph.ops import record_attributes as ra
from app.agents.actions.knowledge_graph.ops import record_query as find_records
from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    OriginTypes,
    ProgressStatus,
)
from app.connectors.sources.github.issue_labels import (
    attribute_kit_for as github_kit_for,
)
from app.connectors.sources.github.issue_labels import (
    issue_record,
    repository_definition,
)
from app.connectors.sources.microsoft.common.column_attributes import (
    attribute_kit_for as sharepoint_kit_for,
)
from app.connectors.sources.notion.property_attributes import attribute_kit_for
from app.models.entities import (
    CommentRecord,
    FileRecord,
    RecordType,
    TicketRecord,
    WebpageRecord,
)
from app.models.work_state import state_category_of
from app.modules.attributes.claims import Unreadable, encode_map, unreadable
from app.modules.attributes.coverage import BUILDING, INDEXED
from app.modules.attributes.definition import (
    AttributeDefinition,
    AttributeType,
    Cardinality,
    ClaimMethod,
)
from app.modules.retrieval.entity_permissions import AdmittedIds, EntityAccessContext
from app.modules.retrieval.record_query import attributes as attr
from app.modules.retrieval.record_query.engine import run_record_query
from app.modules.retrieval.record_query.evaluate import evaluate_all
from app.modules.retrieval.record_query.model import RecordQuery
from app.modules.retrieval.record_query.pushdown import pushdown
from app.modules.retrieval.record_query.relative_time import TimeAnchor
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.integration.graph_db.postgres.pg_support import copy_kg_of_org
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
    connect_postgres,
)
from tests.unit.connectors.attributes import notion_world, sharepoint_world

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

ARANGO_DB = "record_query_attr_it"
logger = logging.getLogger("record-query-attributes-it")
C = CollectionNames
NOW = int(dt.datetime(2026, 12, 20, 10, tzinfo=dt.UTC).timestamp() * 1000)
DAY = 86_400_000


def _day(text: str) -> int:
    return int(dt.datetime.fromisoformat(text).replace(tzinfo=dt.UTC).timestamp() * 1000)


@dataclass
class Spec:
    priority: str
    due: int | None
    values: dict[str, Any] | None
    #: "legacy": the map written with the record; "claims": the claim writer's map read at the record's version;
    #: "stale": read before the record last changed; "unread": a source version and no chunk stamp.
    mode: str = "legacy"
    readable: bool = True
    zendesk: bool = False
    status: str = "Open"


SEV, PTS, TEAMS, SHIP = "customfield_10050", "customfield_10016", "customfield_10080", "customfield_10070"
ESC, ONLY_HIDDEN = "customfield_10099", "customfield_10098"
SPECS: dict[str, Spec] = {
    "a": Spec("HIGH", _day("2026-12-01"), {SEV: "High", PTS: 3, TEAMS: ["Web"]}),
    "b": Spec("HIGH", _day("2026-12-25"), {SEV: "High", PTS: 5}),
    "c": Spec("LOW", _day("2026-12-19"), {SEV: "Low", PTS: 8, TEAMS: ["Web", "Core"]}),
    "d": Spec("HIGH", _day("2026-11-01"), {SEV: "High"}, mode="stale"),
    "e": Spec("HIGH", _day("2026-12-19"), {SEV: "High", PTS: 13}, readable=False),
    "f": Spec("HIGH", _day("2026-12-18"), None),
    "g": Spec("HIGH", _day("2026-12-10"), {SEV: "High", PTS: 2}, mode="claims"),
    "h": Spec("HIGH", _day("2026-12-10"), None, mode="unread"),
    "i": Spec("HIGH", _day("2026-12-02"), {SEV: "High"}, status="Done"),
    "z": Spec("HIGH", _day("2026-12-01"), {SEV: "High"}, zendesk=True),
}


@dataclass
class Graph:
    graph: IGraphDBProvider
    org: str
    apps: dict[str, str] = field(default_factory=dict)
    store: str = ""  # neo4j | arango | postgres

    async def sql(self, statement: str, *args: Any) -> None:  # noqa: ANN401
        """A write on PostgreSQL, in the org (``$1``)."""
        await self.graph._q(lambda tx: tx.execute(statement, self.org, *args), None, write=True)

    def rid(self, name: str) -> str:
        return f"{self.org}-{name}"

    def key(self, field_id: str) -> str:
        return f"{self.apps['jira']}/{field_id}"

    def stored(self, spec: Spec) -> dict[str, Any]:
        """The stored claim fields of a record, in the claim writer's encoding: keys are scoped to the Jira site."""
        values = {self.key(k): v for k, v in (spec.values or {}).items()}
        out: dict[str, Any] = {"sourceAttributes": encode_map(values) if values else None}
        if spec.mode in ("claims", "stale", "unread"):
            out["sourceVersion"] = 100
            out["valuesAsOf"] = None if spec.mode == "unread" else encode_map({"1": 50 if spec.mode == "stale" else 100})
        return out


DEFS: dict[str, tuple[str, AttributeType, Cardinality]] = {
    SEV: ("Severity", AttributeType.KEYWORD, Cardinality.ONE),
    PTS: ("Story points", AttributeType.NUMBER, Cardinality.ONE),
    TEAMS: ("Teams", AttributeType.KEYWORD, Cardinality.MANY),
    SHIP: ("Ship date", AttributeType.DATE, Cardinality.ONE),
    ESC: ("Escalation team", AttributeType.KEYWORD, Cardinality.ONE),
    ONLY_HIDDEN: ("Hidden tier", AttributeType.KEYWORD, Cardinality.ONE),
}


def _binding(g: Graph, *field_ids: str, extracted: tuple[str, ...] = ()) -> attr.AttributeBinding:
    """``extracted``: the keys that also take an extractor's value."""
    defs = {}
    for f in field_ids:
        label, kind, cardinality = DEFS[f]
        methods = (ClaimMethod.CONNECTOR, ClaimMethod.EXTRACTED) if f in extracted else (ClaimMethod.CONNECTOR,)
        defs[g.key(f)] = AttributeDefinition(key=g.key(f), label=label, type=kind, connector_name="JIRA",
                                             connector_id=g.apps["jira"], cardinality=cardinality,
                                             claim_methods=methods)
    # Every key indexed, as the coverage document of a finished values pass says.
    return attr.AttributeBinding(defs, frozenset(defs))


def _record(g: Graph, name: str, spec: Spec, i: int) -> TicketRecord:
    connector = Connectors.ZENDESK if spec.zendesk else Connectors.JIRA
    return TicketRecord(
        id=g.rid(name), org_id=g.org, external_record_id=g.rid(name), record_name=f"{name} title",
        origin=OriginTypes.CONNECTOR, connector_name=connector,
        connector_id=g.apps["zendesk" if spec.zendesk else "jira"], version=1, source_created_at=NOW - DAY * 30,
        source_updated_at=NOW - i * 1000, weburl=f"https://example.test/{name}",
        extraction_status=ProgressStatus.COMPLETED.value, indexing_status=ProgressStatus.COMPLETED.value,
        record_group_id=None, record_type=RecordType.TICKET, status=spec.status.upper(), source_status=spec.status,
        priority=spec.priority, due_date=spec.due, state_category=state_category_of(spec.status.upper()),
    )


async def _set_claims(g: Graph, record_id: str, fields: dict[str, Any]) -> None:
    """Write the claim fields as the claim writer leaves them; the test controls each one."""
    if isinstance(g.graph, Neo4jProvider):
        await g.graph.client.execute_query(
            "MATCH (r:Record {id: $id}) SET r += $fields", parameters={"id": record_id, "fields": fields},
        )
        return
    if g.store == "postgres":
        await g.sql("UPDATE graph.nodes SET doc = jsonb_strip_nulls(doc || $3::jsonb) WHERE org_id = $1 AND coll = 'records' AND id = $2",
                    record_id, json.dumps(fields))
        return
    await g.graph.http_client.execute_aql(
        f"UPDATE {{_key: @id}} WITH @fields IN {C.RECORDS.value} OPTIONS {{keepNull: false}}",
        {"id": record_id, "fields": fields},
    )


def _edge(from_id: str, from_col: str, to_id: str, to_col: str, **attrs: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"from_id": from_id, "from_collection": from_col, "to_id": to_id, "to_collection": to_col,
            "createdAtTimestamp": 1, **attrs}


async def _seed(g: Graph) -> None:
    graph = g.graph
    await graph.batch_upsert_nodes([
        {"id": key, "orgId": g.org, "name": name.upper(), "type": name.upper(), "appGroup": name.upper(),
         "scope": "team", "isActive": True, "createdAtTimestamp": 1, "updatedAtTimestamp": 1}
        for name, key in g.apps.items()
    ], C.APPS.value)
    ann = f"{g.org}-ann"
    await graph.batch_upsert_nodes([{"id": ann, "userId": ann, "orgId": g.org, "email": f"ann@{g.org}.test",
                                     "fullName": "Ann", "isActive": True}], C.USERS.value)
    await graph.batch_create_edges([_edge(ann, C.USERS.value, key, C.APPS.value, syncState="COMPLETED",
                                          lastSyncUpdate=1) for key in g.apps.values()], C.USER_APP_RELATION.value)
    await _add(g, SPECS)


async def _add(g: Graph, specs: dict[str, Spec], *, first: int = 0) -> None:
    """Write ``specs`` as records of their apps, Ann a reader of the readable ones; ``first`` is the place of the first
    in newest-first order (a lower one is newer)."""
    graph, ann = g.graph, f"{g.org}-ann"
    await graph.batch_upsert_records([_record(g, n, s, first + i) for i, (n, s) in enumerate(specs.items())])
    for name, spec in specs.items():
        await _set_claims(g, g.rid(name), g.stored(spec))
    app_of = {n: g.apps["zendesk" if s.zendesk else "jira"] for n, s in specs.items()}
    await graph.batch_create_edges([_edge(app_of[n], C.APPS.value, g.rid(n), C.RECORDS.value,
                                          relationshipType="PARENT_CHILD") for n in specs], C.NODE_RELATIONS.value)
    await graph.batch_create_edges([_edge(g.rid(n), C.RECORDS.value, app_of[n], C.APPS.value) for n in specs],
                                   C.BELONGS_TO.value)
    await graph.batch_create_edges([_edge(ann, C.USERS.value, g.rid(n), C.RECORDS.value, type="USER", role="READER")
                                    for n, s in specs.items() if s.readable], C.PERMISSION.value)


async def _cleanup(graph: IGraphDBProvider, org: str) -> None:
    if isinstance(graph, Neo4jProvider):
        await graph.client.execute_query(
            "MATCH (n) WHERE n.id STARTS WITH $org OR n.orgId STARTS WITH $org DETACH DELETE n", parameters={"org": org},
        )
        return
    aql = graph.http_client.execute_aql
    for edges in (C.IS_OF_TYPE.value, C.NODE_RELATIONS.value, C.BELONGS_TO.value, C.PERMISSION.value,
                  C.USER_APP_RELATION.value, C.INHERIT_PERMISSIONS.value):
        await aql(f"FOR e IN {edges} FILTER CONTAINS(e._from, @org) OR CONTAINS(e._to, @org) REMOVE e IN {edges}",
                  {"org": org})
    for docs in (C.RECORDS.value, C.TICKETS.value, C.WEBPAGES.value, C.FILES.value, C.COMMENTS.value, C.USERS.value,
                 C.APPS.value):
        await aql(f"FOR d IN {docs} FILTER STARTS_WITH(d._key, @org) REMOVE d IN {docs}", {"org": org})


@pytest.fixture(params=["neo4j", "arango", "postgres", "postgres_kg"])
async def seeded(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Graph]:
    """``postgres_kg``: with the typed copy of the connectors finished, so that a scan starts from it."""
    async with contextlib.AsyncExitStack() as stack:
        if request.param.startswith("postgres"):
            graph, db, org = await stack.enter_async_context(connect_postgres(logger))
            g = Graph(graph, org, {"jira": f"{org}-app-jira", "zendesk": f"{org}-app-zendesk"}, "postgres")
            await _seed(g)
            if request.param == "postgres_kg":
                await copy_kg_of_org(db, org)
            yield g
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
        org = f"org-rqa-{uuid.uuid4().hex[:10]}"
        g = Graph(graph, org, {"jira": f"{org}-app-jira", "zendesk": f"{org}-app-zendesk"}, request.param)
        stack.push_async_callback(_cleanup, graph, org)
        await _seed(g)
        yield g


def _context(g: Graph) -> EntityAccessContext:
    return EntityAccessContext(
        org_id=g.org, user_key=f"{g.org}-ann", app_level_app_ids=frozenset(),
        record_level_app_ids=frozenset(g.apps.values()), record_group_ids=frozenset(),
        app_names={g.apps["jira"]: "Jira", g.apps["zendesk"]: "Zendesk"},
    )


async def _rows(g: Graph, names: list[str], binding: attr.AttributeBinding) -> list[dict[str, Any]]:
    rows = await g.graph.get_record_query_rows(g.org, admitted=AdmittedIds.for_system_job(g.org, [g.rid(n) for n in names]), pushdown={})
    return [attr.resolve_row(r, binding) for r in rows]


async def _reference(g: Graph, query: RecordQuery, binding: attr.AttributeBinding) -> set[str]:
    """What the query matches among the records Ann reads, each row read whole and evaluated in Python."""
    readable = [n for n, s in SPECS.items() if s.readable]
    rows = await _rows(g, readable, binding)
    return {str(r["_key"]) for r in rows if evaluate_all(query.where, r).value is True}


async def _run(g: Graph, raw: dict[str, Any], *field_ids: str) -> Any:  # noqa: ANN401
    query = RecordQuery.model_validate(raw)
    binding = _binding(g, *field_ids)
    result = await run_record_query(g.graph, _context(g), query, attributes=binding, anchor=TimeAnchor(NOW),
                                    window=3, people_and_companies=True)
    return query, binding, result


async def test_high_priority_tickets_past_due_are_counted_exactly_over_readable_records(seeded: Graph) -> None:
    g = seeded
    raw = {"where": [{"field": "source", "in": ["JIRA"]}, {"field": "priority", "in": ["HIGH"]},
                     {"field": "due", "to": "today-1d"}, {"field": "state_category", "in": ["open"]}], "limit": 50}
    query, binding, result = await _run(g, raw)
    # a, d, f, g, h: e is unreadable, b is due later, c is low, i is done, z is Zendesk.
    assert (result.total, result.approximate) == (5, False)
    assert {r["record_id"] for r in result.rows} == {g.rid(n) for n in "adfgh"}
    assert {r["record_id"] for r in result.rows} == await _reference(g, query, binding)


async def test_a_custom_field_value_narrows_them_with_unknowns_counted_apart(seeded: Graph) -> None:
    g = seeded
    raw = {"where": [{"field": "priority", "in": ["HIGH"]}, {"field": "due", "to": "today-1d"},
                     {"field": g.key(SEV), "in": ["High"]}], "limit": 50}
    query, binding, result = await _run(g, raw, SEV)
    # a and g hold High; d's values are stale and h's were never read (unknown); f holds none; z is another source.
    assert {r["record_id"] for r in result.rows} == {g.rid(n) for n in ("a", "g", "i")}
    assert result.total == 3
    assert result.unknown == {g.key(SEV): 2}
    assert {r["record_id"] for r in result.rows} == await _reference(g, query, binding)


async def test_the_scan_keeps_only_holders_of_the_key_and_records_never_read(seeded: Graph) -> None:
    g = seeded
    query = RecordQuery.model_validate({"where": [{"field": g.key(SEV), "in": ["high"]}]})
    found = await g.graph.get_record_query_candidates(
        g.org, connector_ids=[g.apps["jira"]], pushdown=pushdown(query, _binding(g, SEV)), scan_cap=100,
        timeout_seconds=30,
    )
    # Every Jira holder of a value whose text holds "high", in any case; c holds Low; f holds nothing; h was never read.
    assert {k.id for k in found.keys} == {g.rid(n) for n in "abdeghi"}


async def test_the_scan_keeps_holders_of_any_of_several_keys_and_records_not_read_since_they_changed(
    seeded: Graph,
) -> None:
    g = seeded
    query = RecordQuery.model_validate({"where": [{"any_of": [
        {"field": g.key(TEAMS), "missing": False}, {"field": g.key(SHIP), "missing": False}]}]})
    pushed = pushdown(query, _binding(g, TEAMS, SHIP))
    assert pushed["any_attributes"] == [[{"needle": n, "values": [], "chunk": 1}
                                         for n in sorted([f'"{g.key(TEAMS)}":', f'"{g.key(SHIP)}":'])]]
    found = await g.graph.get_record_query_candidates(
        g.org, connector_ids=[g.apps["jira"]], pushdown=pushed, scan_cap=100, timeout_seconds=30,
    )
    # a and c hold Teams, nobody holds Ship date, d's values are stale and h's were never read.
    assert {k.id for k in found.keys} == {g.rid(n) for n in "acdh"}


async def _candidates(g: Graph, query: RecordQuery, binding: attr.AttributeBinding) -> set[str]:
    found = await g.graph.get_record_query_candidates(
        g.org, connector_ids=[g.apps["jira"]], pushdown=pushdown(query, binding), scan_cap=100, timeout_seconds=30,
    )
    return {k.id for k in found.keys}


async def _not_shown_current(g: Graph) -> None:
    """Records whose stored text does not show their chunk-1 stamp equals their source version, none holding High:
    a (current, no source value, a draft extraction of another value), b (only chunk 2 read), c (stale, holds Low), f
    (stale, holds nothing)."""
    draft = {"x@1": {g.key(SEV): [{"v": "Low", "c": 0.9, "x": "x@1", "r": "draft", "cr": ""}]}}
    await _set_claims(g, g.rid("a"), {"sourceVersion": 100, "valuesAsOf": encode_map({"1": 100}),
                                      "sourceAttributes": None, "extractedAttributes": encode_map(draft)})
    await _set_claims(g, g.rid("b"), {"sourceVersion": 100, "valuesAsOf": encode_map({"2": 100}),
                                      "sourceAttributes": encode_map({g.key(SEV): "Low"})})
    await _set_claims(g, g.rid("c"), {"sourceVersion": 200, "valuesAsOf": encode_map({"1": 100}),
                                      "sourceAttributes": encode_map({g.key(SEV): "Low"})})
    await _set_claims(g, g.rid("f"), {"sourceVersion": 200, "valuesAsOf": encode_map({"1": 100})})


@pytest.mark.parametrize("form", ["in", "any_of"])
async def test_a_record_the_store_cannot_show_current_reaches_the_evaluator_and_counts_unknown(
    seeded: Graph, form: str,
) -> None:
    g = seeded
    await _not_shown_current(g)
    high = {"field": g.key(SEV), "in": ["High"]}
    cond = high if form == "in" else {"any_of": [high, {"field": g.key(PTS), "from": 1000}]}
    query, binding, result = await _run_bound(g, {"where": [cond], "limit": 50},
                                              _binding(g, SEV, PTS, extracted=(SEV,)))
    assert {g.rid(n) for n in "abcf"} <= await _candidates(g, query, binding)
    # g and i hold High; a, b, c, f and the stale d and unread h could hold it: unknown, never a miss.
    assert {r["record_id"] for r in result.rows} == {g.rid(n) for n in "gi"} == await _reference(g, query, binding)
    assert result.total == 2
    if form == "in":
        assert result.unknown == {g.key(SEV): 6}


async def test_a_current_record_that_holds_another_value_is_still_pruned(seeded: Graph) -> None:
    g = seeded
    # c's chunk-1 stamp equals its version, with another chunk after it in the stored map: a known miss.
    await _set_claims(g, g.rid("c"), {"sourceVersion": 100, "valuesAsOf": encode_map({"1": 100, "2": 50}),
                                      "sourceAttributes": encode_map({g.key(SEV): "Low"})})
    binding = _binding(g, SEV)
    found = await _candidates(g, RecordQuery.model_validate({"where": [{"field": g.key(SEV), "in": ["High"]}]}),
                              binding)
    assert g.rid("c") not in found and g.rid("g") in found
    either = RecordQuery.model_validate({"where": [{"any_of": [{"field": g.key(TEAMS), "missing": False},
                                                               {"field": g.key(SHIP), "missing": False}]}]})
    # c no longer holds Teams, and its stamp is current: it holds neither key.
    assert g.rid("c") not in await _candidates(g, either, _binding(g, TEAMS, SHIP))


async def test_a_current_record_holding_an_unreadable_value_is_kept_for_any_asked_value_and_counted_unknown(
    seeded: Graph,
) -> None:
    g = seeded
    # c is read at its current version, and the source gave neither key whole: no asked value is a known miss for it.
    await _set_claims(g, g.rid("c"), {"sourceVersion": 100, "valuesAsOf": encode_map({"1": 100}), "sourceAttributes": encode_map(
        {g.key(SEV): unreadable(Unreadable.READ_FAILED), g.key(TEAMS): unreadable(Unreadable.OVER_CAP)})})
    for field_id, value in ((SEV, "High"), (TEAMS, "Core"), (TEAMS, "Nobody")):
        query = RecordQuery.model_validate({"where": [{"field": g.key(field_id), "in": [value]}]})
        assert g.rid("c") in await _candidates(g, query, _binding(g, field_id)), (field_id, value)
    query, binding, result = await _run(g, {"where": [{"field": g.key(SEV), "in": ["High"]}], "limit": 50}, SEV)
    # a, b, g and i hold High; c (the marker), the stale d and the unread h are unknown, never a miss.
    assert {r["record_id"] for r in result.rows} == {g.rid(n) for n in "abgi"} == await _reference(g, query, binding)
    assert (result.total, result.unknown) == (4, {g.key(SEV): 3})


async def _run_bound(g: Graph, raw: dict[str, Any], binding: attr.AttributeBinding) -> Any:  # noqa: ANN401
    query = RecordQuery.model_validate(raw)
    result = await run_record_query(g.graph, _context(g), query, attributes=binding, anchor=TimeAnchor(NOW),
                                    window=3, people_and_companies=True)
    return query, binding, result


async def test_numbers_lists_missing_and_the_rows_shown(seeded: Graph) -> None:
    g = seeded
    _, _, points = await _run(g, {"where": [{"field": g.key(PTS), "from": 3, "to": 8}]}, PTS)
    assert {r["record_id"] for r in points.rows} == {g.rid(n) for n in "abc"}
    assert {r["record_id"]: r["attributes"] for r in points.rows}[g.rid("c")] == {g.key(PTS): 8}
    _, _, teams = await _run(g, {"where": [{"field": g.key(TEAMS), "in": ["Core"]}]}, TEAMS)
    assert [r["record_id"] for r in teams.rows] == [g.rid("c")]
    _, _, missing = await _run(g, {"where": [{"field": g.key(PTS), "missing": True}], "limit": 50}, PTS)
    # Jira records that hold no points; d and h are unknown, never missing; z is outside the key.
    assert {r["record_id"] for r in missing.rows} == {g.rid(n) for n in "fi"}
    assert missing.unknown == {g.key(PTS): 2}


async def test_grouping_summing_and_describing_a_key_read_no_unreadable_value(seeded: Graph) -> None:
    g = seeded
    _, _, result = await _run(g, {
        "where": [{"field": g.key(SEV), "missing": False}], "group_by": {"field": g.key(SEV)},
        "aggregate": {"op": "sum", "field": g.key(PTS)}, "describe": [g.key(TEAMS)], "limit": 50,
    }, SEV, PTS, TEAMS)
    assert [(grp.key, grp.count, grp.value) for grp in result.groups] == [("High", 4, 10.0), ("Low", 1, 8.0)]
    assert result.value == 18.0  # e's 13 is unreadable
    teams = result.attribute_summaries[g.key(TEAMS)]
    assert (teams.holders, teams.values) == (2, [("Web", 2), ("Core", 1)])
    shown = json.dumps(result.rows)
    assert "sourceAttributes" not in shown and "valuesAsOf" not in shown
    # The unreadable value is checked in the values themselves: a generated id can hold "13".
    values = [v for r in result.rows for v in (r.get("attributes") or {}).values()]
    assert 13 not in values and "13" not in values


async def test_past_due_follows_the_askers_calendar_date_west_of_utc(seeded: Graph) -> None:
    """An asker in Los Angeles at 10:00 UTC on the 20th: there it is still the 20th, so a ticket due on the 19th is past
    due and one due on the 20th is not, for the stored due date and a date custom field alike."""
    g = seeded
    for name, due in (("c", "2026-12-19"), ("b", "2026-12-20")):
        await _set_due(g, g.rid(name), _day(due))
        await _set_claims(g, g.rid(name), {"sourceAttributes": encode_map({g.key(SHIP): due})})
    los_angeles = TimeAnchor.current(current_time="2026-12-20T10:00:00+00:00", timezone="America/Los_Angeles")
    binding = _binding(g, SHIP)
    for field_name in ("due", g.key(SHIP)):
        for raw, expected in (({"to": "today-1d"}, "c"), ({"from": "today", "to": "today"}, "b")):
            query = RecordQuery.model_validate({
                "where": [{"field": "source", "in": ["JIRA"]}, {"field": field_name, **raw}], "limit": 50})
            result = await run_record_query(g.graph, _context(g), query, attributes=binding, anchor=los_angeles,
                                            window=3, people_and_companies=True)
            got = {r["record_id"] for r in result.rows} & {g.rid("b"), g.rid("c")}
            assert got == {g.rid(expected)}, (field_name, raw)


async def _set_due(g: Graph, record_id: str, due: int) -> None:
    if isinstance(g.graph, Neo4jProvider):
        await g.graph.client.execute_query(
            "MATCH (:Record {id: $id})-[:IS_OF_TYPE]->(t:Ticket) SET t.dueDateTimestamp = $due",
            parameters={"id": record_id, "due": due},
        )
        return
    if g.store == "postgres":
        await g.sql("UPDATE graph.nodes SET doc = doc || jsonb_build_object('dueDateTimestamp', $3::bigint) "
                    "WHERE org_id = $1 AND coll = 'tickets' AND id = $2", record_id, due)
        return
    await g.graph.http_client.execute_aql(
        f"UPDATE {{_key: @id}} WITH {{dueDateTimestamp: @due}} IN {C.TICKETS.value}", {"id": record_id, "due": due},
    )


async def test_a_holder_probe_reads_past_hidden_holders_to_a_readable_one_and_ends_only_when_they_run_out(
    seeded: Graph,
) -> None:
    g = seeded
    # e (unreadable) is newer than i (readable): both hold ESC; only e holds ONLY_HIDDEN.
    await _set_claims(g, g.rid("e"), g.stored(Spec("HIGH", None, {SEV: "High", PTS: 13, ESC: "Tier 2",
                                                                 ONLY_HIDDEN: "x"})))
    await _set_claims(g, g.rid("i"), g.stored(Spec("HIGH", None, {SEV: "High", ESC: "Tier 1"})))
    # d's and h's values read at their version: a record not read since it changed could hold any key, and would answer
    # the probe first.
    await _set_claims(g, g.rid("h"), {"valuesAsOf": encode_map({"1": 100})})
    await _set_claims(g, g.rid("d"), {"valuesAsOf": encode_map({"1": 100})})

    async def probe(field_id: str, *, until_deadline: bool) -> Any:  # noqa: ANN401
        query = RecordQuery.model_validate({"where": [{"field": g.key(field_id), "missing": False}], "limit": 0})
        return await run_record_query(g.graph, _context(g), query, attributes=_binding(g, field_id),
                                      anchor=TimeAnchor(NOW), scan_cap=1, candidate_ceiling=1,
                                      until_deadline=until_deadline)

    bounded = await probe(ESC, until_deadline=False)
    assert (bounded.total, bounded.checked_all) == (0, False)  # a count ceiling stops on the hidden holder
    held = await probe(ESC, until_deadline=True)
    assert held.total == 1  # i, the only readable holder
    none = await probe(ONLY_HIDDEN, until_deadline=True)
    assert (none.total, none.checked_all) == (0, True)


def _probe_catalog(g: Graph, building: str) -> ra.Catalog:
    """Every key of the fixture's Jira site, ``building`` still being read and the rest ``indexed``."""
    defs = _binding(g, *DEFS).definitions

    async def coverage(_connector_id: str) -> dict[str, str]:
        return {k: BUILDING if k == g.key(building) else INDEXED for k in defs}

    return ra.Catalog(defs, list(defs.values()), coverage)


def _counting_candidates(g: Graph, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    read: list[int] = []
    scan = g.graph.get_record_query_candidates

    async def counted(org_id: str, **kw: Any) -> Any:  # noqa: ANN401
        found = await scan(org_id, **kw)
        read.append(len(found.keys))
        return found

    monkeypatch.setattr(g.graph, "get_record_query_candidates", counted)
    return read


async def _require_held(g: Graph, catalog: ra.Catalog, field_id: str) -> None:
    state = {"graph_provider": g.graph, "user_id": f"{g.org}-ann"}
    await ra.require_held(state, _context(g), catalog, [g.key(field_id)], apps=None, anchor=TimeAnchor(NOW),
                          correlation_id="it")


async def test_a_key_still_being_read_held_only_by_an_unreadable_record_does_not_exist_to_the_asker(
    seeded: Graph, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key not ``indexed`` is unknown on every record of its connector; the holder check reads only the records
    whose claim text names it (e, which Ann cannot read), decides them all and answers as a key that does not exist."""
    g = seeded
    await _set_claims(g, g.rid("e"), g.stored(Spec("HIGH", None, {SEV: "High", ESC: "Tier 2"})))
    read = _counting_candidates(g, monkeypatch)
    with pytest.raises(attr.UnknownAttribute):
        await _require_held(g, _probe_catalog(g, ESC), ESC)
    assert read == [1], "the one record fits the first scan's cap of one, so no wider scan reads it again"


async def test_a_key_still_being_read_is_found_on_the_one_readable_record_that_names_it_among_many_that_do_not(
    seeded: Graph, monkeypatch: pytest.MonkeyPatch,
) -> None:
    g = seeded
    await _add(g, {f"x{n}": Spec("HIGH", None, {SEV: "High"}) for n in range(500)}, first=-500)  # all newer than i
    await _set_claims(g, g.rid("i"), g.stored(Spec("HIGH", None, {SEV: "High", ESC: "Tier 1"})))
    read = _counting_candidates(g, monkeypatch)
    await _require_held(g, _probe_catalog(g, ESC), ESC)
    assert sum(read) == 1, read


#: An enum the way a label group is stored: each record holds an option id, the definition maps ids to labels.
KIND = "labelgroup_kind"


async def test_enum_options_are_counted_and_shown_by_label_never_by_stored_id(seeded: Graph) -> None:
    g = seeded
    d = AttributeDefinition(key=g.key(KIND), label="Kind", type=AttributeType.ENUM, connector_name="JIRA",
                            connector_id=g.apps["jira"], enum_values=(("opt-bug", "Bug"), ("opt-feat", "Feature")))
    # e is unreadable; opt-gone is an option the definition no longer lists.
    for name, option in (("a", "opt-bug"), ("b", "opt-bug"), ("c", "opt-feat"), ("g", "opt-gone"), ("e", "opt-feat")):
        spec = SPECS[name]
        await _set_claims(g, g.rid(name), g.stored(dataclasses.replace(spec, values={**(spec.values or {}), KIND: option})))
    binding = attr.AttributeBinding({d.key: d}, frozenset({d.key}))
    query = RecordQuery.model_validate({"where": [{"field": d.key, "missing": False}], "group_by": {"field": d.key},
                                        "describe": [d.key], "limit": 50})
    attr.bind(query, binding.definitions)
    result = await run_record_query(g.graph, _context(g), query, attributes=binding, anchor=TimeAnchor(NOW), window=3,
                                    people_and_companies=True)
    shown = [("Bug", 2), (attr.UNKNOWN_OPTION, 1), ("Feature", 1)]
    assert [(grp.label, grp.count) for grp in result.groups] == shown
    assert result.attribute_summaries[d.key].values == shown
    text = find_records.render(query, result, attributes=binding)
    assert '"Kind":"Bug"' in text and '"Kind":"Feature"' in text and f'"Kind":"{attr.UNKNOWN_OPTION}"' in text
    assert "opt-" not in text
    by_label = RecordQuery.model_validate({"where": [{"field": d.key, "in": ["bug"]}], "limit": 50})
    attr.bind(by_label, binding.definitions)
    matched = await run_record_query(g.graph, _context(g), by_label, attributes=binding, anchor=TimeAnchor(NOW),
                                     window=3, people_and_companies=True)
    assert {r["record_id"] for r in matched.rows} == {g.rid(n) for n in "ab"}


# ---------------------------------------------------------------- a key narrower than its connector


async def _seed_notion(g: Graph) -> tuple[str, dict[str, AttributeDefinition]]:
    """A Notion workspace of Ann's with the world's rows: three of the Tasks data source (one with no Stage), one of
    Deals and a page that is no row. Each row's parent at the source is its data source, as the connector stores it."""
    app, ann = f"{g.org}-app-notion", f"{g.org}-ann"
    kit = attribute_kit_for(app, Connectors.NOTION.value)
    found = kit.definitions(notion_world.DEFINITIONS)
    await g.graph.batch_upsert_nodes([{"id": app, "orgId": g.org, "name": "Notion", "type": "NOTION", "appGroup": "Notion",
                                       "scope": "team", "isActive": True, "createdAtTimestamp": 1, "updatedAtTimestamp": 1}],
                                     C.APPS.value)
    await g.graph.batch_create_edges([_edge(ann, C.USERS.value, app, C.APPS.value, syncState="COMPLETED",
                                            lastSyncUpdate=1)], C.USER_APP_RELATION.value)
    names = ("n-shipped", "n-retired", "n-empty", "n-deal", "n-page")
    pages = dict(zip(names, notion_world.ROWS, strict=True))
    await g.graph.batch_upsert_records([WebpageRecord(
        id=g.rid(name), org_id=g.org, external_record_id=g.rid(name), record_name=name, origin=OriginTypes.CONNECTOR,
        connector_name=Connectors.NOTION, connector_id=app, version=1, source_created_at=NOW - DAY,
        source_updated_at=NOW - i * 1000, weburl=f"https://www.notion.so/{name}", record_type=RecordType.WEBPAGE,
        indexing_status=ProgressStatus.COMPLETED.value, extraction_status=ProgressStatus.COMPLETED.value,
        parent_external_record_id=(page.get("parent") or {}).get("data_source_id") or (page.get("parent") or {}).get("page_id"),
    ) for i, (name, page) in enumerate(pages.items())])
    for name, page in pages.items():
        values = kit.values(page, found.fetched)
        await _set_claims(g, g.rid(name), {"sourceAttributes": encode_map(values) if values else None})
    await g.graph.batch_create_edges([_edge(app, C.APPS.value, g.rid(n), C.RECORDS.value, relationshipType="PARENT_CHILD")
                                      for n in names], C.NODE_RELATIONS.value)
    await g.graph.batch_create_edges([_edge(g.rid(n), C.RECORDS.value, app, C.APPS.value) for n in names],
                                     C.BELONGS_TO.value)
    await g.graph.batch_create_edges([_edge(ann, C.USERS.value, g.rid(n), C.RECORDS.value, type="USER", role="READER")
                                      for n in names], C.PERMISSION.value)
    return app, {d.key: d for d in found.definitions}


async def test_a_notion_key_is_missing_only_on_the_rows_of_its_own_data_source(seeded: Graph) -> None:
    """The Tasks Stage is a key of Tasks: the Deals row (whose Stage is another key) and the page that is no row are in
    neither ``missing: true`` nor ``missing: false``, and not unknown while the key is read. A Jira key, which names no
    narrower scope, is missing on every Jira record that holds no value, as before."""
    g = seeded
    app, defs = await _seed_notion(g)
    context = dataclasses.replace(_context(g), record_level_app_ids=frozenset({*g.apps.values(), app}))
    tasks_stage = f"{app}/{notion_world.ref(notion_world.DS_TASKS, 'St%3Ag')}"
    deals_stage = f"{app}/{notion_world.ref(notion_world.DS_DEALS, 'St%3Ag')}"

    async def ask(cond: dict[str, Any], *, answered: bool = True) -> tuple[set[str], dict[str, int]]:
        binding = attr.AttributeBinding(defs, frozenset(defs) if answered else frozenset())
        query = RecordQuery.model_validate({"where": [cond], "limit": 50})
        result = await run_record_query(g.graph, context, query, attributes=binding, anchor=TimeAnchor(NOW), window=3,
                                        people_and_companies=True)
        return {r["record_id"].removeprefix(f"{g.org}-") for r in result.rows}, dict(result.unknown)

    assert await ask({"field": tasks_stage, "missing": True}) == ({"n-empty"}, {})
    assert await ask({"field": tasks_stage, "missing": False}) == ({"n-shipped", "n-retired"}, {})
    assert await ask({"field": deals_stage, "missing": True}) == (set(), {})
    assert await ask({"field": deals_stage, "missing": False}) == ({"n-deal"}, {})
    assert await ask({"field": tasks_stage, "missing": True}, answered=False) == (set(), {tasks_stage: 3})
    # Jira's key: the readable Jira tickets with no Severity are missing it, whatever their parent.
    _, binding, result = await _run(g, {"where": [{"field": g.key(SEV), "missing": True}], "limit": 50}, SEV)
    # f holds no value; d (read before it changed) and h (never read) are unknown; z is Zendesk's, outside the key.
    assert {r["record_id"] for r in result.rows} == {g.rid("f")}
    assert result.unknown == {g.key(SEV): 2}


async def _seed_github(g: Graph) -> tuple[str, dict[str, AttributeDefinition]]:
    """A GitHub connector of Ann's with two repositories' labels: in acme/web one issue labelled ``bug`` and one with no
    label; in acme/api two issues with no label. Each issue's group at the source is its repository's work items, as
    the connector stores it."""
    app, ann = f"{g.org}-app-github", f"{g.org}-ann"
    kit = github_kit_for(app, Connectors.GITHUB.value)
    found = kit.definitions([repository_definition(101, "acme/web", [{"id": 7, "name": "bug"}], shown_to_every_reader=True),
                             repository_definition(202, "acme/api", [{"id": 8, "name": "docs"}], shown_to_every_reader=True)])
    await g.graph.batch_upsert_nodes([{"id": app, "orgId": g.org, "name": "GitHub", "type": "GITHUB", "appGroup": "GitHub",
                                       "scope": "team", "isActive": True, "createdAtTimestamp": 1, "updatedAtTimestamp": 1}],
                                     C.APPS.value)
    await g.graph.batch_create_edges([_edge(ann, C.USERS.value, app, C.APPS.value, syncState="COMPLETED",
                                            lastSyncUpdate=1)], C.USER_APP_RELATION.value)
    issues = {"gh-web-bug": (101, [{"id": 7, "name": "bug"}]), "gh-web-none": (101, []), "gh-api-1": (202, []),
              "gh-api-2": (202, [])}
    await g.graph.batch_upsert_records([TicketRecord(
        id=g.rid(name), org_id=g.org, external_record_id=g.rid(name), record_name=name, origin=OriginTypes.CONNECTOR,
        connector_name=Connectors.GITHUB, connector_id=app, version=1, source_created_at=NOW - DAY,
        source_updated_at=NOW - i * 1000, weburl=f"https://example.test/{name}", record_type=RecordType.TICKET,
        indexing_status=ProgressStatus.COMPLETED.value, extraction_status=ProgressStatus.COMPLETED.value,
        external_record_group_id=f"{repo}-work-items", status="OPEN", source_status="open",
    ) for i, (name, (repo, _)) in enumerate(issues.items())])
    for name, (repo, labels) in issues.items():
        values = kit.values(issue_record(repo, {"labels": labels}), found.fetched)
        await _set_claims(g, g.rid(name), {"sourceAttributes": encode_map(values) if values else None})
    await g.graph.batch_create_edges([_edge(app, C.APPS.value, g.rid(n), C.RECORDS.value, relationshipType="PARENT_CHILD")
                                      for n in issues], C.NODE_RELATIONS.value)
    await g.graph.batch_create_edges([_edge(g.rid(n), C.RECORDS.value, app, C.APPS.value) for n in issues],
                                     C.BELONGS_TO.value)
    await g.graph.batch_create_edges([_edge(ann, C.USERS.value, g.rid(n), C.RECORDS.value, type="USER", role="READER")
                                      for n in issues], C.PERMISSION.value)
    return app, {d.key: d for d in found.definitions}


async def test_a_github_label_key_is_missing_only_on_the_issues_of_its_own_repository(seeded: Graph) -> None:
    """acme/web's labels are a key of acme/web: acme/api's issues are in neither ``missing: true`` nor
    ``missing: false``, and not unknown while the key is read."""
    g = seeded
    app, defs = await _seed_github(g)
    context = dataclasses.replace(_context(g), record_level_app_ids=frozenset({*g.apps.values(), app}))
    (web,) = [k for k, d in defs.items() if d.label == "Labels (acme/web)"]

    async def ask(cond: dict[str, Any], *, answered: bool = True) -> tuple[set[str], dict[str, int]]:
        binding = attr.AttributeBinding(defs, frozenset(defs) if answered else frozenset())
        query = RecordQuery.model_validate({"where": [cond], "limit": 50})
        result = await run_record_query(g.graph, context, query, attributes=binding, anchor=TimeAnchor(NOW), window=3,
                                        people_and_companies=True)
        return {r["record_id"].removeprefix(f"{g.org}-") for r in result.rows}, dict(result.unknown)

    assert await ask({"field": web, "missing": True}) == ({"gh-web-none"}, {})
    assert await ask({"field": web, "missing": False}) == ({"gh-web-bug"}, {})
    assert await ask({"field": web, "missing": True}, answered=False) == (set(), {web: 2})


async def _seed_sharepoint(g: Graph) -> tuple[str, dict[str, AttributeDefinition]]:
    """A SharePoint connector of Ann's with two libraries' columns: in Contracts one file signed, one holding a choice
    since removed and one with no value, and a folder; in Invoices one file, whose Status is another key. Each file's
    group at the source is its library's drive, as the connector stores it, and a site page of the connector holds no
    column."""
    app, ann = f"{g.org}-app-sharepoint", f"{g.org}-ann"
    kit = sharepoint_kit_for(app, Connectors.SHAREPOINT_ONLINE.value)
    found = kit.definitions(sharepoint_world.DEFINITIONS)
    await g.graph.batch_upsert_nodes([{"id": app, "orgId": g.org, "name": "SharePoint", "type": "SHAREPOINT ONLINE",
                                       "appGroup": "Microsoft", "scope": "team", "isActive": True,
                                       "createdAtTimestamp": 1, "updatedAtTimestamp": 1}], C.APPS.value)
    await g.graph.batch_create_edges([_edge(ann, C.USERS.value, app, C.APPS.value, syncState="COMPLETED",
                                            lastSyncUpdate=1)], C.USER_APP_RELATION.value)
    lib_c, lib_i = sharepoint_world.LIB_CONTRACTS, sharepoint_world.LIB_INVOICES
    files = {"sp-signed": (lib_c, sharepoint_world.RECORDS[0]), "sp-archived": (lib_c, sharepoint_world.RECORDS[1]),
             "sp-bare": (lib_c, {"drive_id": lib_c, "fields": {}}), "sp-invoice": (lib_i, sharepoint_world.RECORDS[2])}
    common = {"org_id": g.org, "origin": OriginTypes.CONNECTOR, "connector_name": Connectors.SHAREPOINT_ONLINE,
              "connector_id": app, "version": 1, "source_created_at": NOW - DAY,
              "indexing_status": ProgressStatus.COMPLETED.value, "extraction_status": ProgressStatus.COMPLETED.value}
    await g.graph.batch_upsert_records([
        *[FileRecord(id=g.rid(name), external_record_id=g.rid(name), record_name=f"{name}.docx",
                     record_type=RecordType.FILE, is_file=True, extension="docx", weburl=f"https://example.test/{name}",
                     external_record_group_id=drive, source_updated_at=NOW - i * 1000, **common)
          for i, (name, (drive, _)) in enumerate(files.items())],
        WebpageRecord(id=g.rid("sp-page"), external_record_id=g.rid("sp-page"), record_name="Home",
                      record_type=RecordType.SHAREPOINT_PAGE, weburl="https://example.test/sp-page",
                      external_record_group_id=lib_c, source_updated_at=NOW, **common),
    ])
    for name, (_, payload) in files.items():
        values = kit.values(payload, found.fetched)
        await _set_claims(g, g.rid(name), {"sourceAttributes": encode_map(values) if values else None})
    names = [*files, "sp-page"]
    await g.graph.batch_create_edges([_edge(app, C.APPS.value, g.rid(n), C.RECORDS.value, relationshipType="PARENT_CHILD")
                                      for n in names], C.NODE_RELATIONS.value)
    await g.graph.batch_create_edges([_edge(g.rid(n), C.RECORDS.value, app, C.APPS.value) for n in names],
                                     C.BELONGS_TO.value)
    await g.graph.batch_create_edges([_edge(ann, C.USERS.value, g.rid(n), C.RECORDS.value, type="USER", role="READER")
                                      for n in names], C.PERMISSION.value)
    return app, {d.key: d for d in found.definitions}


async def test_a_sharepoint_column_key_is_missing_only_on_the_files_of_its_own_library(seeded: Graph) -> None:
    """Contracts' Status is a key of Contracts: the Invoices file (whose Status is another key) and the site page are in
    neither ``missing: true`` nor ``missing: false``, and not unknown while the key is read; a choice since removed
    from the column still holds the key."""
    g = seeded
    app, defs = await _seed_sharepoint(g)
    context = dataclasses.replace(_context(g), record_level_app_ids=frozenset({*g.apps.values(), app}))
    status = f"{app}/{sharepoint_world.ref(sharepoint_world.LIB_CONTRACTS, 'Status')}"
    invoice_status = f"{app}/{sharepoint_world.ref(sharepoint_world.LIB_INVOICES, 'Status')}"

    async def ask(cond: dict[str, Any], *, answered: bool = True) -> tuple[set[str], dict[str, int]]:
        binding = attr.AttributeBinding(defs, frozenset(defs) if answered else frozenset())
        query = RecordQuery.model_validate({"where": [cond], "limit": 50})
        result = await run_record_query(g.graph, context, query, attributes=binding, anchor=TimeAnchor(NOW), window=3,
                                        people_and_companies=True)
        return {r["record_id"].removeprefix(f"{g.org}-") for r in result.rows}, dict(result.unknown)

    assert await ask({"field": status, "missing": True}) == ({"sp-bare"}, {})
    assert await ask({"field": status, "missing": False}) == ({"sp-signed", "sp-archived"}, {})
    assert await ask({"field": status, "in": ["Signed"]}) == ({"sp-signed"}, {})
    assert await ask({"field": invoice_status, "missing": False}) == ({"sp-invoice"}, {})
    assert await ask({"field": status, "missing": True}, answered=False) == (set(), {status: 3})


# ---------------------------------------------------------------- a record type its connector writes no values on


async def _seed_jira_file_and_comment(g: Graph) -> None:
    """An attachment and a comment of the Jira site, readable by Ann, holding no field values: Jira writes values on its
    tickets alone."""
    app, ann = g.apps["jira"], f"{g.org}-ann"
    common = {"org_id": g.org, "origin": OriginTypes.CONNECTOR, "connector_name": Connectors.JIRA, "connector_id": app,
              "version": 1, "source_created_at": NOW - DAY, "source_updated_at": NOW - DAY,
              "indexing_status": ProgressStatus.COMPLETED.value, "extraction_status": ProgressStatus.COMPLETED.value}
    await g.graph.batch_upsert_records([
        FileRecord(id=g.rid("jfile"), external_record_id=g.rid("jfile"), record_name="spec.pdf",
                   record_type=RecordType.FILE, is_file=True, extension="pdf", weburl="https://example.test/jfile",
                   **common),
        CommentRecord(id=g.rid("jcomment"), external_record_id=g.rid("jcomment"), record_name="a comment",
                      record_type=RecordType.COMMENT, author_source_id="acct-1", weburl="https://example.test/jcomment",
                      **common),
    ])
    names = ("jfile", "jcomment")
    await g.graph.batch_create_edges([_edge(app, C.APPS.value, g.rid(n), C.RECORDS.value, relationshipType="PARENT_CHILD")
                                      for n in names], C.NODE_RELATIONS.value)
    await g.graph.batch_create_edges([_edge(g.rid(n), C.RECORDS.value, app, C.APPS.value) for n in names],
                                     C.BELONGS_TO.value)
    await g.graph.batch_create_edges([_edge(ann, C.USERS.value, g.rid(n), C.RECORDS.value, type="USER", role="READER")
                                      for n in names], C.PERMISSION.value)


async def test_a_jira_file_or_comment_neither_holds_nor_lacks_a_jira_key(seeded: Graph) -> None:
    """The attachment and the comment are in neither ``missing: true`` nor ``missing: false``, not unknown, and grouped
    apart from the tickets without a value; the tickets are as before."""
    g = seeded
    await _seed_jira_file_and_comment(g)
    _, _, missing = await _run(g, {"where": [{"field": g.key(SEV), "missing": True}], "limit": 50}, SEV)
    # f holds no value; d (read before it changed) and h (never read) are unknown; z is Zendesk's, outside the key.
    assert {r["record_id"] for r in missing.rows} == {g.rid("f")}
    assert missing.unknown == {g.key(SEV): 2}
    _, _, held = await _run(g, {"where": [{"field": g.key(SEV), "missing": False}], "limit": 50}, SEV)
    assert not {g.rid("jfile"), g.rid("jcomment")} & {r["record_id"] for r in held.rows}
    _, _, grouped = await _run(g, {"where": [{"field": "source", "in": ["JIRA"]}], "group_by": {"field": g.key(SEV)},
                                   "limit": 50}, SEV)
    lines = {u.label: u.count for u in grouped.unassigned}
    assert lines[f"({g.key(SEV)} does not apply)"] == 2
    assert lines[f"(no {g.key(SEV)})"] == 1
