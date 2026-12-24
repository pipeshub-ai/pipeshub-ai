"""A connector's declaration on its node, on a real Neo4j and a real ArangoDB (PostgreSQL: ``postgres/test_connector_declarations.py``).

The same calls and answers on every store: none stored reads as None, a write is one conditional update that writes
nothing when the text is unchanged, two connectors of one type keep their own declarations, and another org's
connector is neither read nor written. On ArangoDB the strict app rule must admit the property, and later app writes
must still pass it.
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from typing import TYPE_CHECKING

import pytest

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.interfaces.connector.declaration import (
    ConnectorDeclaration,
    FieldDeclaration,
    Membership,
    RecordTypeDeclaration,
    RoleDeclaration,
    SourceField,
    parse_declaration,
)
from app.exceptions.graph_db_exceptions import GraphQueryError
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(180)]

ARANGO_DB = "connector_declarations_it"
logger = logging.getLogger("connector-declarations-it")
APPS = CollectionNames.APPS.value


def _site(points_field: str) -> ConnectorDeclaration:
    return ConnectorDeclaration(version=1, record_types=(
        RecordTypeDeclaration(
            "TICKET",
            roles=(RoleDeclaration("ASSIGNED_TO"), RoleDeclaration("REPORTED_BY")),
            fields=(FieldDeclaration("points", (SourceField(points_field, "Story Points"),)),),
            membership=Membership.parent_child(),
        ),
        RecordTypeDeclaration("ITERATION", membership=Membership.in_property("iterationIds")),
    ))


class World:
    def __init__(self, graph: IGraphDBProvider, org: str) -> None:
        self.graph, self.org, self.other = graph, org, f"{org}-other"
        self.a, self.b, self.c, self.foreign = (f"{org}-app-{n}" for n in ("a", "b", "c", "foreign"))


async def _cleanup(graph: IGraphDBProvider, org: str) -> None:
    if isinstance(graph, Neo4jProvider):
        await graph.client.execute_query("MATCH (n:App) WHERE n.id STARTS WITH $org DETACH DELETE n", parameters={"org": org})
        return
    await graph.http_client.execute_aql(f"FOR d IN {APPS} FILTER STARTS_WITH(d._key, @org) REMOVE d IN {APPS}", {"org": org})


@pytest.fixture(params=["neo4j", "arango"])
async def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    async with contextlib.AsyncExitStack() as stack:
        try:
            graph = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j" else connect_arango(logger, ARANGO_DB))
        except Exception as exc:
            backend_unavailable(request.param, exc)
        if (disconnect := getattr(graph, "disconnect", None)) is not None:
            stack.push_async_callback(disconnect)
        org = f"org-cd-{uuid.uuid4().hex[:10]}"
        w = World(graph, org)
        stack.push_async_callback(_cleanup, graph, org)
        await graph.batch_upsert_nodes([
            {"id": key, "orgId": owner, "name": "Jira", "type": "JIRA", "appGroup": "Atlassian", "scope": "team",
             "isActive": True, "createdAtTimestamp": 1, "updatedAtTimestamp": 1}
            for key, owner in ((w.a, org), (w.b, org), (w.c, org), (w.foreign, w.other))
        ], APPS)
        yield w


async def _declared(w: World, app_ids: list[str]) -> dict[str, ConnectorDeclaration]:
    found = {k: parse_declaration(v) for k, v in (await w.graph.get_connector_declarations(w.org, app_ids)).items()}
    return {k: v for k, v in found.items() if v is not None}


async def _stored(w: World, app: str) -> str | None:
    if isinstance(w.graph, Neo4jProvider):
        rows = await w.graph.client.execute_query("MATCH (a:App {id: $id}) RETURN a.connectorDeclaration AS t", parameters={"id": app})
        return rows[0]["t"]
    rows = await w.graph.http_client.execute_aql(f"RETURN DOCUMENT('{APPS}/{app}').connectorDeclaration", {})
    return rows[0]


async def test_none_is_stored_until_a_connector_writes_one(world: World) -> None:
    w = world
    assert await w.graph.get_connector_declarations(w.org, [w.a, w.b]) == {w.a: None, w.b: None}
    assert await _declared(w, [w.a, w.b]) == {}


async def test_a_written_declaration_reads_back_and_an_equal_one_writes_nothing(world: World) -> None:
    w = world
    text = _site("customfield_10016").validate()
    assert await w.graph.set_connector_declaration(w.org, w.a, text) is True
    assert await w.graph.set_connector_declaration(w.org, w.a, text) is False
    assert await w.graph.get_connector_declarations(w.org, [w.a]) == {w.a: text}
    assert await _declared(w, [w.a]) == {w.a: _site("customfield_10016")}


async def test_a_changed_declaration_replaces_the_stored_one(world: World) -> None:
    w = world
    await w.graph.set_connector_declaration(w.org, w.a, _site("customfield_1").validate())
    assert await w.graph.set_connector_declaration(w.org, w.a, _site("customfield_2").validate()) is True
    assert await _stored(w, w.a) == _site("customfield_2").to_json()


async def test_two_connectors_of_one_type_keep_their_own_declarations(world: World) -> None:
    w = world
    await w.graph.set_connector_declaration(w.org, w.a, _site("customfield_10016").validate())
    await w.graph.set_connector_declaration(w.org, w.b, _site("customfield_10106").validate())
    found = await _declared(w, [w.a, w.b, w.c])
    assert found == {w.a: _site("customfield_10016"), w.b: _site("customfield_10106")}


async def test_another_org_s_connector_is_neither_read_nor_written(world: World) -> None:
    w = world
    text = _site("customfield_1").validate()
    assert await w.graph.set_connector_declaration(w.org, w.foreign, text) is None
    assert await _stored(w, w.foreign) is None
    assert await w.graph.set_connector_declaration(w.org, f"{w.org}-app-missing", text) is None
    assert await w.graph.get_connector_declarations(w.org, [w.foreign, w.a]) == {w.a: None}


async def test_another_org_s_declaration_is_not_read(world: World) -> None:
    w = world
    await w.graph.set_connector_declaration(w.other, w.foreign, _site("customfield_1").validate())
    assert await _stored(w, w.foreign) == _site("customfield_1").to_json()
    assert await w.graph.get_connector_declarations(w.org, [w.foreign]) == {}
    assert await w.graph.get_connector_declarations(w.other, [w.foreign]) == {w.foreign: _site("customfield_1").to_json()}


async def test_a_failed_read_raises_and_is_never_read_as_undeclared(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    w = world

    async def down(*_: object, **__: object) -> None:
        raise ConnectionError("store down")

    # Undone before the fixture's cleanup, which needs the store.
    with monkeypatch.context() as m:
        if isinstance(w.graph, Neo4jProvider):
            m.setattr(w.graph.client, "execute_query", down)
        else:
            m.setattr(w.graph.http_client, "execute_aql", down)
        with pytest.raises(GraphQueryError):
            await w.graph.get_connector_declarations(w.org, [w.a])


async def test_no_connectors_reads_nothing(world: World) -> None:
    assert await world.graph.get_connector_declarations(world.org, []) == {}


async def test_the_app_node_still_takes_other_writes_once_it_holds_a_declaration(world: World) -> None:
    w = world
    text = _site("customfield_1").validate()
    await w.graph.set_connector_declaration(w.org, w.a, text)
    # The status write every sync makes; on ArangoDB the strict app rule validates the whole document.
    await w.graph.batch_upsert_nodes([{"id": w.a, "status": "SYNCING", "updatedAtTimestamp": 2}], APPS)
    assert await _stored(w, w.a) == text
