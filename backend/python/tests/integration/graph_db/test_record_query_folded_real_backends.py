"""``count_record_query_rows`` on Neo4j 5.26, ArangoDB 3.12 and PostgreSQL 17 and 18: it says of the admitted records what their rows say, each
combination once with its count; values that a tile can tell apart are never one; and the plan is the one it was written for.

Started as ``test_record_query_real_backends.py`` is, whose records it reads.
"""

from __future__ import annotations

import json
from collections import Counter
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import CollectionNames as C
from app.modules.retrieval.entity_permissions import _MINT, AdmittedIds
from app.modules.retrieval.record_query.engine import run_record_query
from app.modules.retrieval.record_query.folded import (
    RowFields,
    _typed,
    fold_rows,
    folds,
    row_fields,
)
from app.modules.retrieval.record_query.model import RecordQuery
from app.modules.retrieval.record_query.pushdown import Pushdown, pushdown
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.integration.graph_db.test_record_query_real_backends import (
    SPECS,
    Graph,
    _commenter_edges,
    _context,
    _operators,
    seeded,  # noqa: F401 - the fixture
)
from tests.unit.modules.retrieval.test_record_query_folded import (
    STORED,
    answered,
    ordered,
    queries,
)

if TYPE_CHECKING:
    from app.modules.retrieval.record_query.evaluate import Row

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]
every_store = pytest.mark.parametrize("seeded", ["neo4j", "arango", "postgres"], indirect=True)


def admitted(g: Graph, ids: list[str]) -> AdmittedIds:
    return AdmittedIds(g.org, g.rid("nobody"), tuple(ids), _MINT)


def as_counts(found: list[tuple[Row, int]]) -> Counter[Any]:
    out: Counter[Any] = Counter()
    for row, n in found:
        out[_typed(row)] += n
    return out


async def counted(g: Graph, query: RecordQuery, fields: RowFields, ids: list[str]) -> list[tuple[Row, int]]:
    return await g.graph.count_record_query_rows(g.org, admitted=admitted(g, ids), pushdown=pushdown(query), fields=fields)


@every_store
async def test_the_counts_say_what_the_rows_say_for_every_field(seeded: Graph) -> None:  # noqa: F811
    g = seeded
    ids = [g.rid(name) for name in SPECS]
    rows = await g.graph.get_record_query_rows(g.org, admitted=admitted(g, ids), pushdown=Pushdown())
    assert 5 < len(rows) < len(ids)  # a deleted one and one of another organization are named too, and counted nowhere
    for name in STORED:
        for query in queries(name):
            fields = row_fields(query)
            found = await counted(g, query, fields, [*ids, *ids[:3]])
            assert as_counts(found) == as_counts(fold_rows(rows, fields)), (name, query)
            classes = [fields.asked_row(row, times) for row, times in found]
            assert ordered(answered(query, classes, named=False)) == ordered(answered(query, rows, named=True)), (name, query)


@every_store
@pytest.mark.parametrize("asked", [
    {"where": [{"person": {"role": "assignee", "ids": ["me"]}}]}, {"where": [{"not": {"person": {"ids": ["me"]}}}]},
    {"group_by": {"person_role": "assignee"}}, {"group_by": {"by_person": True}}, {"group_by": {"person_role": "reporter"}, "top": 2},
    {"where": [{"person": {"role": "commenter", "ids": ["me"]}}]}, {"group_by": {"person_role": "commenter"}},
    {"group_by": {"field": "state_category"}}, {"group_by": {"month": "created"}}, {"aggregate": {"op": "sum", "field": "amount"}},
])
async def test_a_whole_question_gets_one_answer_folded_and_not(seeded: Graph, asked: dict[str, Any]) -> None:  # noqa: F811
    g = seeded
    query = RecordQuery.model_validate({**asked, "limit": 0})
    assert folds(query)
    # Of one ticket every commenter is linked. Another counted three, and one of them is of another organization.
    for name, people in (("t1", ["ann"]), ("t4", ["ann", "pete", "zed"])):
        await g.graph.batch_create_entity_relations(_commenter_edges(g, name, *people))
        await g.graph.batch_update_nodes([{"id": g.rid(name), "commenterCount": len(people)}], C.RECORDS.value)
    said = []
    for folded in (True, False):
        result = await run_record_query(g.graph, _context(g), query, people_and_companies=True, folded=folded, window=4)
        assert (result.matched_ids is None) is folded
        said.append(ordered(result.model_dump(exclude={"not_classified"})))
    assert said[0] == said[1]
    assert said[0]["total"]


# What a source can hold, two by two: letter case, blanks, composed and decomposed letters, a ligature, characters nobody sees.
TEXTS = [("Open", "open"), ("a", "a "), ("caf\u00e9", "cafe\u0301"), ("\ufb01", "fi"), ("ab", "a\u200bb"), ("ab", "a\u00adb"), ("a", "a\u0001"),
         ("A", "\uff21"), ("1", "1.0"), ("", " "), ("true", "True")]
LISTS = [(["a", "b"], ["b", "a"]), (["a"], ["a", "a"]), ([], None), (["a"], ["A"]), (["caf\u00e9"], ["cafe\u0301"]), ([], [""])]
NUMBERS = [(0.1 + 0.2, 0.3), (2**53, 2**53 - 1), (0, None), (1, 1.0), (0.0, -0.0)]


@every_store
async def test_values_a_tile_tells_apart_are_never_one(seeded: Graph) -> None:  # noqa: F811
    """Only the same number written in two ways is one combination, which no tile tells apart."""
    g = seeded
    one, other = _two_tickets(g)
    for prop, pairs in (("sourceStatus", TEXTS), ("labels", LISTS), ("storyPoints", NUMBERS)):
        fields = RowFields((("recordType", "recordType"),), {"ticket": ((prop, prop),)})
        for a, b in pairs:
            for record, value in ((one, a), (other, b)):
                await _set_on_ticket(g, record, prop, value)
            found = await counted(g, RecordQuery.model_validate({"limit": 0}), fields, [one, other])
            alike = prop == "storyPoints" and a == b
            assert sorted(n for _, n in found) == ([2] if alike else [1, 1]), (prop, a, b)
            if not alike:
                assert {repr(row["ticket"][prop]) for row, _ in found} == {repr(a), repr(b)}


def _two_tickets(g: Graph) -> list[str]:
    alive = [g.rid(name) for name, s in SPECS.items() if s.kind == "ticket" and not (s.deleted or s.placeholder or s.other_org)]
    return alive[:2]


async def _set_on_ticket(g: Graph, record: str, prop: str, value: Any) -> None:  # noqa: ANN401
    if isinstance(g.graph, Neo4jProvider):
        await g.graph.client.execute_query(
            f"MATCH (:Record {{id: $id}})-[:IS_OF_TYPE]->(t:Ticket) SET t.{prop} = $value", {"id": record, "value": value})
        return
    if g.store == "postgres":
        await g.sql("""UPDATE graph.nodes n SET doc = n.doc || $4::text::jsonb FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'isOfType' AND e.from_id = $2
            AND e.to_coll = $3 AND n.org_id = $1 AND n.coll = $3 AND n.id = e.to_id""", record, C.TICKETS.value, json.dumps({prop: value}))
        return
    await g.graph.http_client.execute_aql(
        f"""FOR v IN 1..1 OUTBOUND @start {C.IS_OF_TYPE.value} FILTER IS_SAME_COLLECTION("{C.TICKETS.value}", v)
            UPDATE v WITH {{ {prop}: @value }} IN {C.TICKETS.value} OPTIONS {{ keepNull: true }}""",
        bind_vars={"start": f"{C.RECORDS.value}/{record}", "value": value})


# On PostgreSQL the plan is held by postgres/test_record_query_plans_pg.py.
@pytest.mark.parametrize("seeded", ["neo4j", "arango"], indirect=True)
@pytest.mark.parametrize("asked", [{"group_by": {"field": "priority"}}, {"group_by": {"person_role": "assignee"}}, {"group_by": {"field": "state_category"}}])
async def test_the_plan_seeks_each_record_by_its_id_and_groups_by_hash(seeded: Graph, asked: dict[str, Any]) -> None:  # noqa: F811
    g = seeded
    query = RecordQuery.model_validate({**asked, "limit": 0})
    fields = row_fields(query)
    names = {"org_id": g.org, "record_ids": [g.rid("t1")], "record_fields": fields.record_properties,
             **{f"fields_of_{s}": fields.section_properties(s) for s in fields.sections}}
    if fields.person:
        names |= {"person_edges": [], "fact_people": [], "fact_person_edges": []}
    if isinstance(g.graph, Neo4jProvider):
        for statement in g.graph._generate_performance_indexes():
            if "Record" in statement:
                await g.graph.client.execute_query(statement)
        await g.graph.client.execute_query("CALL db.awaitIndexes(300)")
        async with g.graph.client.driver.session(database=g.graph.client.database) as session:
            summary = await (await session.run(f"EXPLAIN {g.graph._count_record_query_cypher(fields)}", names)).consume()
        operators = [op["operatorType"].split("@")[0] for op in _operators(summary.plan)]
        assert "NodeUniqueIndexSeek" in operators, operators
        assert not [op for op in operators if "Scan" in op], operators
        return
    client = g.graph.http_client
    session = await client._get_session()
    async with session.post(f"{client.base_url}/_db/{client.database}/_api/explain",
                            json={"query": g.graph._count_record_query_aql(fields), "bindVars": names}) as resp:
        nodes = (await resp.json())["plan"]["nodes"]
    assert [n["collectOptions"]["method"] for n in nodes if n["type"] == "CollectNode"] == ["hash"]
    assert not [n for n in nodes if n["type"] == "EnumerateCollectionNode"]


def test_questions_about_the_same_nodes_are_one_text_to_a_store() -> None:
    """A store plans each new text once, which takes longer than reading: Neo4j half a second to one and a half."""
    provider = object.__new__(Neo4jProvider)
    texts = {provider._count_record_query_cypher(row_fields(q)) for name in STORED for q in queries(name)}
    assert len(texts) <= 8  # the record alone, and one for each set of nodes that a field is told by
