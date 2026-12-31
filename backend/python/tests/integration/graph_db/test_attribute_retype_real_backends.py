"""Against real servers: a Jira custom field retyped in place, on Neo4j 5.26, PostgreSQL 18 and ArangoDB 3.12.

The catalog raised the key's ``type_gen``; records hold values stamped with the generation their writer took before its
source call (``"g<chunk>"`` in ``valuesAsOf``). Each record read under the old type is unknown, never a match, a miss or
missing, in the graph's answer and in the index document built from the same stored node; the counts agree. A record
the scan would have pruned as a known miss reaches the evaluator. A record read again holds its value.

  cd backend/python && pytest tests/integration/graph_db/test_attribute_retype_real_backends.py -m integration

(``test_record_query_attributes_real_backends.py`` says how to start each store.)
"""

from __future__ import annotations

import contextlib
import dataclasses
import uuid
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import CollectionNames
from app.modules.attributes import values_pass as vp
from app.modules.attributes.claims import encode_map
from app.modules.attributes.definition import (
    AttributeDefinition,
    AttributeType,
    Cardinality,
)
from app.modules.record_index.projection import project_record
from app.modules.retrieval.record_query import attributes as attr
from app.modules.retrieval.record_query.engine import run_record_query
from app.modules.retrieval.record_query.model import RecordQuery
from app.modules.retrieval.record_query.pushdown import pushdown
from app.modules.retrieval.record_query.relative_time import TimeAnchor
from tests.integration.graph_db import (
    test_record_query_attributes_real_backends as base,
)
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
    connect_postgres,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

RECORDS = CollectionNames.RECORDS.value
RISK, TIER = "customfield_20001", "customfield_20002"
#: The scope's type generation before and after the retype, as the catalog counts them.
OLD_GEN, NEW_GEN = 1_800_000_000, 1_800_000_001
VERSION = 100


@dataclasses.dataclass
class World:
    g: base.Graph
    names: list[str]


def _spec() -> base.Spec:
    return base.Spec("HIGH", None, None)


async def _seed(g: base.Graph, names: list[str]) -> None:
    graph = g.graph
    await graph.batch_upsert_nodes([
        {"id": key, "orgId": g.org, "name": name.upper(), "type": name.upper(), "appGroup": name.upper(),
         "scope": "team", "isActive": True, "createdAtTimestamp": 1, "updatedAtTimestamp": 1}
        for name, key in g.apps.items()
    ], base.C.APPS.value)
    ann = f"{g.org}-ann"
    await graph.batch_upsert_nodes([{"id": ann, "userId": ann, "orgId": g.org, "email": f"ann@{g.org}.test",
                                     "fullName": "Ann", "isActive": True}], base.C.USERS.value)
    await graph.batch_create_edges([base._edge(ann, base.C.USERS.value, key, base.C.APPS.value, syncState="COMPLETED",
                                               lastSyncUpdate=1) for key in g.apps.values()],
                                   base.C.USER_APP_RELATION.value)
    await base._add(g, {n: _spec() for n in names})


NAMES = ["old3", "reread", "noclaim", "oldbuild", "late", "upsert"]


@pytest.fixture(params=["neo4j", "postgres", "arango"])
async def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    async with contextlib.AsyncExitStack() as stack:
        if request.param == "postgres":
            graph, _db, org = await stack.enter_async_context(connect_postgres(base.logger))
            g = base.Graph(graph, org, {"jira": f"{org}-app-jira", "zendesk": f"{org}-app-zendesk"}, "postgres")
        else:
            try:
                graph = await (connect_neo4j(base.logger, monkeypatch) if request.param == "neo4j"
                               else connect_arango(base.logger, base.ARANGO_DB))
            except Exception as exc:
                backend_unavailable(request.param, exc)
            disconnect = getattr(graph, "disconnect", None)
            if disconnect is not None:
                stack.push_async_callback(disconnect)
            org = f"org-rqt-{uuid.uuid4().hex[:10]}"
            g = base.Graph(graph, org, {"jira": f"{org}-app-jira", "zendesk": f"{org}-app-zendesk"}, request.param)
            stack.push_async_callback(base._cleanup, graph, org)
        await _seed(g, NAMES)
        yield World(g, NAMES)


def _definition(g: base.Graph, field_id: str, kind: AttributeType, *, type_gen: int,
                cardinality: Cardinality = Cardinality.ONE) -> AttributeDefinition:
    return AttributeDefinition(key=g.key(field_id), label=field_id, type=kind, connector_name="JIRA",
                               connector_id=g.apps["jira"], cardinality=cardinality, values_chunk=1,
                               type_gen=type_gen)


def _stamps(gen: int | None, version: int = VERSION) -> dict[str, Any]:
    as_of: dict[str, Any] = {"1": version}
    if gen is not None:
        as_of["g1"] = gen
    return {"sourceVersion": version, "valuesAsOf": encode_map(as_of)}


async def _write(g: base.Graph, name: str, value: object, read_gen: int) -> None:
    """The claim writer's chunk-1 write of ``value`` for the key, as a sync stamps it."""
    key = g.key(RISK)
    out = await vp.write_chunk(g.graph, RECORDS, 1, [key], [vp.ChunkRead(g.rid(name), {key: value}, VERSION, read_gen)],
                               connector_id=g.apps["jira"])
    assert out.written == [g.rid(name)]


async def _retyped_world(g: base.Graph) -> None:
    """Risk was text and is now a number; each record holds what one kind of writer left."""
    key = g.key(RISK)
    # (1) "3" written under the old type, not read since.
    await base._set_claims(g, g.rid("old3"), {"sourceAttributes": encode_map({key: "3"}), **_stamps(OLD_GEN)})
    # (5) read again after the retype.
    await base._set_claims(g, g.rid("reread"), {"sourceAttributes": encode_map({key: "3"}), **_stamps(OLD_GEN)})
    await _write(g, "reread", 5, NEW_GEN)
    # (3) no claim, chunk stamped before the retype.
    await base._set_claims(g, g.rid("noclaim"), _stamps(OLD_GEN))
    # (6) a build without the guard wrote a newer version and kept the gen entry as it read it.
    await base._set_claims(g, g.rid("oldbuild"), {"sourceAttributes": encode_map({key: 7}), **_stamps(OLD_GEN, 200)})
    # (4) a read that took its gen before the catalog's save and wrote after it.
    await base._set_claims(g, g.rid("late"), {"sourceVersion": VERSION})
    await _write(g, "late", 9, OLD_GEN)
    # A map written with the record itself: no version, no stamps.
    await base._set_claims(g, g.rid("upsert"), {"sourceAttributes": encode_map({key: 11})})


async def _graph(w: World, raw: dict[str, Any], d: AttributeDefinition) -> Any:  # noqa: ANN401
    query = RecordQuery.model_validate(raw)
    binding = attr.AttributeBinding({d.key: d}, frozenset({d.key}))
    return await run_record_query(w.g.graph, base._context(w.g), query, attributes=binding,
                                  anchor=TimeAnchor(base.NOW), window=3, people_and_companies=True)


async def _index_unknown(w: World, d: AttributeDefinition) -> set[str]:
    """The records whose index document, built from the node as the store holds it, lists the key unknown."""
    nodes = await w.g.graph.get_nodes_to_compare_and_set(RECORDS, [w.g.rid(n) for n in w.names])
    assert len(nodes) == len(w.names)
    out = set()
    for node in nodes:
        projected = project_record(node, {"recordType": "TICKET"}, org_id=w.g.org, connector_id=w.g.apps["jira"],
                                   proj_epoch=1, definitions={d.key: d})
        part = projected.document.attributes
        assert projected.rv is not None
        listed = vp.key_is_unknown(part["attr_unknown"], d, present=part["attr_present"])
        assert listed == vp.key_is_unknown(projected.rv.values["rv_unknown"], d)
        if listed:
            out.add(str(node.get("_key") or node.get("id")))
    return out


async def test_1_3_4_6_records_read_under_the_old_type_are_unknown_on_both_paths_and_5_a_reread_one_holds_its_value(
    world: World,
) -> None:
    g = world.g
    await _retyped_world(g)
    risk = _definition(g, RISK, AttributeType.NUMBER, type_gen=NEW_GEN)
    stale = {g.rid(n) for n in ("old3", "noclaim", "oldbuild", "late", "upsert")}

    matched = await _graph(world, {"where": [{"field": risk.key, "from": 1}], "limit": 50}, risk)
    assert {r["record_id"] for r in matched.rows} == {g.rid("reread")}
    assert matched.unknown == {risk.key: len(stale)}
    missing = await _graph(world, {"where": [{"field": risk.key, "missing": True}], "limit": 50}, risk)
    assert missing.total == 0 and missing.unknown == {risk.key: len(stale)}
    assert await _index_unknown(world, risk) == stale

    # The control: never retyped, the same records answer from what they hold.
    plain = dataclasses.replace(risk, type_gen=0)
    control = await _graph(world, {"where": [{"field": risk.key, "from": 1}], "limit": 50}, plain)
    assert {r["record_id"] for r in control.rows} == {g.rid(n) for n in ("old3", "reread", "oldbuild", "late", "upsert")}
    assert await _index_unknown(world, plain) == set()


async def test_2_a_record_holding_an_old_value_the_ask_does_not_match_survives_the_scan_and_counts_unknown(
    world: World,
) -> None:
    g = world.g
    key = g.key(TIER)
    await base._set_claims(g, g.rid("old3"), {"sourceAttributes": encode_map({key: "Low"}), **_stamps(OLD_GEN)})
    query = RecordQuery.model_validate({"where": [{"field": key, "in": ["High"]}], "limit": 50})
    was = _definition(g, TIER, AttributeType.KEYWORD, type_gen=0)
    now = _definition(g, TIER, AttributeType.KEYWORD, type_gen=NEW_GEN, cardinality=Cardinality.MANY)

    async def candidates(d: AttributeDefinition) -> set[str]:
        found = await g.graph.get_record_query_candidates(
            g.org, connector_ids=[g.apps["jira"]], pushdown=pushdown(query, attr.AttributeBinding({key: d}, frozenset({key}))),
            scan_cap=100, timeout_seconds=30)
        return {k.id for k in found.keys}

    assert g.rid("old3") not in await candidates(was), "the control: a current record holding another value is pruned"
    assert g.rid("old3") in await candidates(now)
    result = await _graph(world, {"where": [{"field": key, "in": ["High"]}], "limit": 50}, now)
    assert result.total == 0
    # Every record of the connector was read before the retype: none holds a value read under the new type.
    assert result.unknown == {key: len(world.names)}
