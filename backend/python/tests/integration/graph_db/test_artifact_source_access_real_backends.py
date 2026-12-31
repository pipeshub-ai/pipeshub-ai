"""A file made in a chat follows its reader's present access to what it was made from, on Neo4j and ArangoDB, through
the real registry. The PostgreSQL twin is postgres/test_artifact_source_access_pg.py; the cases are in
artifact_source_access_support.py.

Runs in backend-matrix on both graph jobs. Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL,
ARANGO_IT_PASSWORD; without them each case skips.
"""

from __future__ import annotations

import contextlib
import itertools
import logging
import re
import uuid
from functools import partial
from typing import TYPE_CHECKING

import pytest

from app.config.constants.arangodb import CollectionNames
from app.services.artifact_registry.access import ArtifactNotFoundError, reader_edge
from app.services.artifact_registry.gallery import ArtifactGalleryService
from tests.integration.graph_db import artifact_source_access_support as cases
from tests.integration.graph_db.authenticator_link_support import failing
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)
from tests.support.shared_chats import SharedChats

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

ARANGO_DB = "artifact_source_access_it"

logger = logging.getLogger("artifact-source-access-it")


async def _nothing_set(_key: str, default: object = None, **_: object) -> object:
    """Every setting as it is before anyone changes it: what decides who opens a file reads one."""
    return default


@pytest.fixture(params=["neo4j", "arango"])
async def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[cases.SourceWorld]:
    async with contextlib.AsyncExitStack() as cleanup:
        try:
            graph = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j" else connect_arango(logger, ARANGO_DB))
        except Exception as exc:
            backend_unavailable(request.param, exc)
        if (disconnect := getattr(graph, "disconnect", None)) is not None:
            cleanup.push_async_callback(disconnect)
        monkeypatch.setattr(graph.config_service, "get_config", _nothing_set)
        run = uuid.uuid4().hex[:10]
        w = cases.SourceWorld(graph, f"org-artsrc-{run}", run, monkeypatch)

        async def remove() -> None:
            for collection, keys in {**w.seeded(), CollectionNames.ORGS.value: [w.org_id]}.items():
                with contextlib.suppress(Exception):
                    await graph.delete_nodes_and_edges(keys, collection)

        cleanup.push_async_callback(remove)      # before seeding: a seed that fails partway is cleaned up too
        # A grant on a file that belongs to no connector is written under its organization's document.
        assert await graph.batch_upsert_nodes(
            [{"id": w.org_id, "name": "Acme", "accountType": "individual", "isActive": True}], CollectionNames.ORGS.value,
        )
        await w.seed(with_foreign=True)
        yield w


def _owner_read_fails(w: cases.SourceWorld) -> contextlib.AbstractContextManager[None]:
    """The single-edge read fails below the provider, where its own error handling runs."""
    if hasattr(w.graph, "http_client"):
        return failing(w.graph.http_client, "execute_aql", when=lambda query, *_a, **_k: "FILTER edge._from == @from_node" in query)
    return failing(w.graph.client, "execute_query", when=lambda query, *_a, **_k: "properties(r) AS r" in query)


async def test_the_maker_loses_the_file_with_its_source_and_gets_it_back(world: cases.SourceWorld) -> None:
    await cases.the_maker_loses_the_file_with_its_source_and_gets_it_back(world)


async def test_a_reader_is_judged_by_their_own_access(world: cases.SourceWorld) -> None:
    await cases.a_reader_is_judged_by_their_own_access(world)


async def test_a_file_of_unknown_sources_is_the_maker_s_while_the_named_ones_open(world: cases.SourceWorld) -> None:
    await cases.a_file_of_unknown_sources_is_the_maker_s_while_the_named_ones_open(world)


async def test_a_reader_is_given_what_is_known_to_have_no_source_and_not_what_is_unknown(world: cases.SourceWorld) -> None:
    await cases.a_reader_is_given_what_is_known_to_have_no_source_and_not_what_is_unknown(world)


async def test_a_record_of_another_organization_opens_nothing(world: cases.SourceWorld) -> None:
    await cases.a_record_of_another_organization_opens_nothing(world)


async def test_the_files_page_follows_the_same_rule(world: cases.SourceWorld) -> None:
    await cases.the_files_page_follows_the_same_rule(world)


async def test_a_source_lost_while_the_run_works_is_named_and_a_deleted_one_is_not(world: cases.SourceWorld) -> None:
    await cases.a_source_lost_while_the_run_works_is_named_and_a_deleted_one_is_not(world)


async def test_a_failed_owner_read_is_no_answer_and_no_copy_is_made_on_it(world: cases.SourceWorld) -> None:
    await cases.a_failed_owner_read_is_no_answer_and_no_copy_is_made_on_it(world, partial(_owner_read_fails, world))


async def test_of_several_files_of_a_name_the_one_written_to_last_is_taken(world: cases.SourceWorld) -> None:
    await cases.of_several_files_of_a_name_the_one_written_to_last_is_taken(world)


async def test_a_turn_kept_to_its_own_files_saves_onto_its_own_among_many(world: cases.SourceWorld) -> None:
    await cases.a_turn_kept_to_its_own_files_saves_onto_its_own_among_many(world)


async def test_a_file_is_found_by_name_with_one_read_a_hundred(world: cases.SourceWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    await cases.a_file_is_found_by_name_with_one_read_a_hundred(world, monkeypatch)


async def test_every_grant_on_a_file_is_read_with_many(world: cases.SourceWorld) -> None:
    await cases.every_grant_on_a_file_is_read_with_many(world)


async def _one_more_edge(w: cases.SourceWorld, edge: dict[str, object]) -> None:
    """Beside the one that is there. No write of the product makes a second, and nothing in these stores forbids one."""
    ends = {"u": edge["from_id"], "r": edge["to_id"]}
    doc = {k: v for k, v in edge.items() if v is not None and k not in ("from_id", "from_collection", "to_id", "to_collection")}
    if hasattr(w.graph, "http_client"):
        await w.graph.http_client.execute_aql(
            "INSERT MERGE(@doc, {_from: CONCAT('users/', @u), _to: CONCAT('records/', @r)}) INTO permission", bind_vars={**ends, "doc": doc},
        )
    else:
        await w.graph.client.execute_query(
            "MATCH (u:User {id: $u}), (r:Record {id: $r}) CREATE (u)-[e:PERMISSION]->(r) SET e = $doc", parameters={**ends, "doc": doc},
        )


async def test_a_file_held_by_two_edges_is_the_same_among_many_as_alone(
    world: cases.SourceWorld, monkeypatch: pytest.MonkeyPatch,
) -> None:
    w, held, unlike = world, {}, {}
    SharedChats(monkeypatch)
    for first, then in itertools.permutations(("chat", "direct", "owner"), 2):
        artifact_id = held[first, then] = await w.make(["src"])
        for how in (first, then):
            edge = reader_edge(w.key("reader"), artifact_id, direct=how == "direct", chat=how == "chat", now=1)
            await _one_more_edge(w, {**edge, "role": "OWNER"} if how == "owner" else edge)
    gallery = ArtifactGalleryService(w.graph)
    many = {detail.artifact_id: detail for detail in await gallery.open_among(w.reader, list(held.values()))}
    for edges, artifact_id in held.items():
        try:
            alone = await gallery.get(w.reader, artifact_id)
        except ArtifactNotFoundError:
            alone = None
        if many.get(artifact_id) != alone:
            unlike[edges] = many.get(artifact_id), alone
    assert not unlike


@pytest.fixture
def statements(world: cases.SourceWorld, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """What the store is asked from here on."""
    asked: list[str] = []
    client = world.graph.http_client if hasattr(world.graph, "http_client") else world.graph.client
    for name in ("execute_aql", "execute_query", "get_document"):
        if real := getattr(client, name, None):
            async def recorded(statement: str, *args: object, _real: Callable[..., Awaitable[object]] = real, **kwargs: object) -> object:
                # Neo4j is also asked now and then, whatever the request, for a plan and for when it was started.
                if not re.search(r"^(CYPHER .*)?EXPLAIN|dbms\.queryJmx", statement):
                    asked.append(statement)
                return await _real(statement, *args, **kwargs)
            monkeypatch.setattr(client, name, recorded)
    return asked


async def test_opening_many_files_costs_the_statements_of_one(
    world: cases.SourceWorld, statements: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    await cases.opening_many_files_costs_the_statements_of_one(world, lambda: len(statements), monkeypatch)
