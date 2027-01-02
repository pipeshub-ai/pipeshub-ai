"""A connector delete goes in steps of bounded size, and a stopped one is finished by the next call, on a real Neo4j and ArangoDB.

A statement or a transaction that grows with the connector is refused once the connector is large (Neo4j: 200 MiB per transaction
on a 4 GB server; ArangoDB: 512 MiB per stream transaction), at every retry. The worlds here are small and so are the steps: what is
checked is how much one statement takes, not the server's limit.

Runs on Neo4j and ArangoDB (backend-matrix). Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD.

  docker compose -f deployment/docker-compose/integration/docker-compose.integration.graph-db.yml \\
    up -d --wait neo4j-graph-it arango-graph-it
  cd backend/python && pytest tests/integration/graph_db/test_connector_delete_steps_real_backends.py -m integration
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import pytest

from app import edition
from app.config.constants.arangodb import CollectionNames
from app.config.constants.neo4j import collection_to_label as label
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.exceptions.graph_db_exceptions import TaxonomyNodeGoneError
from app.models.entities import Person
from app.services.graph_db.arango import connector_delete as arango_steps
from app.services.graph_db.deletion_log import DELETION_LOG_NEO4J_LABEL
from app.services.graph_db.neo4j import connector_delete as neo4j_steps
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

logger = logging.getLogger("connector-delete-steps-it")
ARANGO_DB = "connector_delete_steps_it"
C = CollectionNames
APPS, RECORDS, FILES, TOPICS, USERS = C.APPS.value, C.RECORDS.value, C.FILES.value, C.TOPICS.value, C.USERS.value
RECORD_GROUPS, GROUPS, ROLES, SYNC_POINTS, BLOCKS = C.RECORD_GROUPS.value, C.GROUPS.value, C.ROLES.value, C.SYNC_POINTS.value, C.BLOCKS.value
PEOPLE = C.PEOPLE.value
NODES = (APPS, RECORDS, FILES, TOPICS, PEOPLE, RECORD_GROUPS, GROUPS, ROLES, SYNC_POINTS, BLOCKS)
EDGES = (C.IS_OF_TYPE.value, C.BELONGS_TO.value, C.PERMISSION.value, C.USER_APP_RELATION.value, C.BELONGS_TO_TOPIC.value, C.RECORD_LINKS.value, C.ENTITY_RELATIONS.value)
PAGE, LINKS, MEMBERS, SIZE = 3, 10, 25, 7      # nodes and links per step; members of the group, users of the app, callers of the block; records
STOPS = 12


@pytest.fixture(params=["neo4j", "arango"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[IGraphDBProvider]:
    async with contextlib.AsyncExitStack() as cleanup:
        try:
            provider = await (
                connect_neo4j(logger, monkeypatch) if request.param == "neo4j" else connect_arango(logger, ARANGO_DB)
            )
        except Exception as exc:
            backend_unavailable(request.param, exc)
        cleanup.push_async_callback(provider.disconnect)
        yield provider


@pytest.fixture
def small_steps(graph: IGraphDBProvider, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(graph), "_delete_page_size", PAGE)
    monkeypatch.setattr(neo4j_steps, "NODE_DELETE_BATCH_SIZE", 2)
    monkeypatch.setattr(neo4j_steps, "LINKS_PER_DELETE", LINKS)
    monkeypatch.setattr(arango_steps, "EDGES_PER_DELETE", LINKS)


@dataclass
class World:
    """Connector ``a``, which goes, and ``b`` of the same org, which stays: ids start with their connector's id."""

    org: str
    a: str
    b: str
    shared: str      # a topic a record of each links

    @property
    def record_groups(self) -> set[str]:
        return {f"{self.a}-rg0", f"{self.a}-rg1"}

    @property
    def virtual_ids(self) -> set[str]:
        return {f"{self.a}-v{i}" for i in range(SIZE)}


def _app(org: str, key: str) -> dict[str, Any]:
    now = get_epoch_timestamp_in_ms()
    return {"id": key, "name": key, "type": "NOTION", "appGroup": "Notion", "scope": "team", "isActive": True, "orgId": org,
            "createdAtTimestamp": now, "updatedAtTimestamp": now}


async def _records(graph: IGraphDBProvider, org: str, connector: str, keys: list[str], topics: dict[str, list[str]]) -> None:
    now = get_epoch_timestamp_in_ms()
    await graph.batch_upsert_nodes([{
        "id": k, "orgId": org, "recordName": k, "externalRecordId": k, "recordType": "FILE", "origin": "CONNECTOR",
        "connectorId": connector, "connectorName": "NOTION", "virtualRecordId": k.replace("-r", "-v"),
        "createdAtTimestamp": now, "updatedAtTimestamp": now,
    } for k in keys], RECORDS)
    await graph.batch_upsert_nodes([{"id": k, "orgId": org, "name": k, "isFile": True} for k in keys], FILES)
    await _link(graph, C.IS_OF_TYPE.value, [(RECORDS, k, FILES, k) for k in keys])
    await _link(graph, C.BELONGS_TO_TOPIC.value, [(RECORDS, k, TOPICS, t) for k in keys for t in topics[k]], stamps=("createdAtTimestamp",))


async def _link(
    graph: IGraphDBProvider, collection: str, ends: list[tuple[str, str, str, str]],
    stamps: tuple[str, ...] = ("createdAtTimestamp", "updatedAtTimestamp"), transaction: str | None = None, **fields: object,
) -> None:
    now = get_epoch_timestamp_in_ms()
    await graph.batch_create_edges([
        {"from_collection": fc, "from_id": f, "to_collection": tc, "to_id": t, **dict.fromkeys(stamps, now), **fields} for fc, f, tc, t in ends
    ], collection, transaction)


async def build(graph: IGraphDBProvider) -> World:
    org = f"org-steps-{uuid.uuid4().hex[:10]}"
    w = World(org=org, a=f"{org}-a", b=f"{org}-b", shared=f"{org}-shared")
    now = get_epoch_timestamp_in_ms()
    own = {f"{w.a}-r{i}": [f"{w.a}-t{i}", w.shared] for i in range(SIZE)}
    users = [f"{org}-u{i}" for i in range(MEMBERS)]
    callers = [f"{w.b}-block{i}" for i in range(MEMBERS)]
    named = {"orgId": org, "connectorId": w.a, "connectorName": "NOTION", "createdAtTimestamp": now, "updatedAtTimestamp": now}
    await graph.batch_upsert_nodes([_app(org, w.a), _app(org, w.b)], APPS)
    await graph.batch_upsert_nodes([{"id": t, "orgId": org, "name": t} for t in [w.shared, *(ts[0] for ts in own.values())]], TOPICS)
    await graph.batch_upsert_nodes([{"id": u, "orgId": org, "email": f"{u}@example.test", "createdAtTimestamp": now} for u in users], USERS)
    await _records(graph, org, w.a, list(own), own)
    await _records(graph, org, w.b, [f"{w.b}-r0"], {f"{w.b}-r0": [w.shared]})
    await graph.batch_upsert_nodes([{"id": g, "groupName": g, "groupType": "NOTION_WORKSPACE", "externalGroupId": g, **named} for g in sorted(w.record_groups)], RECORD_GROUPS)
    await graph.batch_upsert_nodes([{"id": f"{w.a}-group", "name": "group", "externalGroupId": "g", **named}], GROUPS)
    await graph.batch_upsert_nodes([{"id": f"{w.a}-role", "name": "role", "externalRoleId": "r", **named}], ROLES)
    await graph.batch_upsert_nodes([{"id": f"{w.a}-sp{i}", "syncPointKey": f"{w.a}-sp{i}", "orgId": org, "connectorId": w.a, "syncDataPointType": "records"} for i in range(SIZE)], SYNC_POINTS)
    await graph.batch_upsert_nodes([
        {"id": f"{w.a}-block", "orgId": org, "recordId": f"{w.a}-r0", "connectorId": w.a, "name": "used"},
        *({"id": k, "orgId": org, "recordId": f"{w.b}-r0", "connectorId": w.b, "name": "caller"} for k in callers),
    ], BLOCKS)
    await _link(graph, C.BELONGS_TO.value, [(RECORDS, k, RECORD_GROUPS, f"{w.a}-rg{i % 2}") for i, k in enumerate(own)], entityType="GROUP")
    await _link(graph, C.PERMISSION.value, [(USERS, u, GROUPS, f"{w.a}-group") for u in users], type="USER", role="READER")
    await _link(graph, C.USER_APP_RELATION.value, [(USERS, u, APPS, w.a) for u in users], syncState="NOT_STARTED", lastSyncUpdate=now)
    await _link(graph, C.NODE_RELATIONS.value, [(BLOCKS, k, BLOCKS, f"{w.a}-block") for k in callers], relationshipType="CALLS", recordGroupId=f"{w.b}-rg")
    await _people(graph, w, list(own))
    return w


async def _people(graph: IGraphDBProvider, w: World, records: list[str]) -> None:
    """Who the records of ``a`` name and is no user. Only ``a`` names those whose id starts with its id: an author of each record, and outsiders with
    a grant or a membership, one with access to the app. The others stay: ``b`` names one too, one is a custom source's pen, one is another org's."""
    now = get_epoch_timestamp_in_ms()
    kept = {f"{w.org}-known": {}, f"{w.org}-pen": {"pushAddress": f"{w.org}-pen"}, f"{w.org}-foreign": {"orgId": f"{w.org}-other"}}
    authors = {k: f"{k}-author" for k in records}
    outsiders = {f"{w.a}-guest": [(GROUPS, f"{w.a}-group"), (RECORDS, records[1])], f"{w.a}-reader": [(RECORD_GROUPS, f"{w.a}-rg0")], f"{w.a}-actor": [(ROLES, f"{w.a}-role")]}
    await graph.batch_upsert_nodes([
        {"id": p, "orgId": w.org, "email": f"{p}@example.test", "fullName": p, "createdAtTimestamp": now, "updatedAtTimestamp": now, **more}
        for p, more in {**kept, **dict.fromkeys([*authors.values(), *outsiders], {})}.items()
    ], PEOPLE)
    await _link(graph, C.ENTITY_RELATIONS.value, [
        *((RECORDS, k, PEOPLE, p) for k, p in authors.items()), *((RECORDS, records[0], PEOPLE, p) for p in kept), (RECORDS, f"{w.b}-r0", PEOPLE, f"{w.org}-known"),
    ], edgeType="AUTHORED_BY")
    await _link(graph, C.PERMISSION.value, [(PEOPLE, p, c, k) for p, ends in outsiders.items() for c, k in ends], type="USER", role="READER")
    await _link(graph, C.USER_APP_RELATION.value, [(PEOPLE, f"{w.a}-guest", APPS, w.a)], syncState="NOT_STARTED", lastSyncUpdate=now, isExternalUser=True)


def _is_neo4j(graph: IGraphDBProvider) -> bool:
    return isinstance(graph, Neo4jProvider)


async def _read(graph: IGraphDBProvider, cypher: str, aql: str, **params: object) -> list[Any]:
    if _is_neo4j(graph):
        rows = await graph.client.execute_query(cypher, parameters=params)
        return [next(iter(row.values())) for row in rows]
    return await graph.http_client.execute_aql(aql, {k: v for k, v in params.items() if f"@{k}" in aql})


async def sizes(graph: IGraphDBProvider, w: World) -> dict[str, int]:
    """What of ``a`` can be large."""
    a, group, block = w.a, f"{w.a}-group", f"{w.a}-block"
    [found] = await _read(
        graph,
        f"""RETURN {{records: COUNT {{ (:{label(RECORDS)} {{connectorId: $a}}) }}, sync_points: COUNT {{ (:{label(SYNC_POINTS)} {{connectorId: $a}}) }},
            members: COUNT {{ (:{label(GROUPS)} {{id: $group}})--() }}, app_users: COUNT {{ (:{label(APPS)} {{id: $a}})--() }},
            calls: COUNT {{ (:{label(BLOCKS)} {{id: $block}})--() }}}} AS found""",
        """RETURN {records: LENGTH(FOR n IN records FILTER n.connectorId == @a RETURN 1), sync_points: LENGTH(FOR n IN syncPoints FILTER n.connectorId == @a RETURN 1),
            members: LENGTH(FOR e IN permission FILTER e._to == CONCAT('groups/', @group) RETURN 1),
            app_users: LENGTH(FOR e IN userAppRelation FILTER e._to == CONCAT('apps/', @a) RETURN 1)}""",
        a=a, group=group, block=block,
    )
    return dict(found)


async def leftovers(graph: IGraphDBProvider, w: World) -> list[str]:
    """Every node of ``a``, the delete's own notes of it, and every edge that names one of its nodes. Not the deletion log, which outlives
    the connector on purpose (``app/services/graph_db/deletion_log.py``)."""
    if _is_neo4j(graph):
        return await _read(graph, f"MATCH (n) WHERE NOT n:{DELETION_LOG_NEO4J_LABEL} AND (n.connectorId = $a OR n.id = $a OR n.id STARTS WITH $prefix) RETURN labels(n)[0] + ' ' + coalesce(n.id, '')", "",
                           a=w.a, prefix=f"{w.a}-")
    found: list[str] = []
    for c in (*NODES, arango_steps.DELETE_NOTES):
        found += await _read(graph, "", f"FOR n IN {c} FILTER n.connectorId == @a OR n._key == @a OR STARTS_WITH(n._key, @prefix) RETURN n._id", a=w.a, prefix=f"{w.a}-")
    for c in EDGES:
        found += await _read(graph, "", f"FOR e IN {c} FILTER REGEX_TEST(CONCAT(e._from, ' ', e._to, ' '), CONCAT('/', @a, '[- ]')) RETURN CONCAT('{c} ', e._from, ' ', e._to)", a=w.a)
    return found


async def what_stays(graph: IGraphDBProvider, w: World) -> dict[str, object]:
    """``b``'s documents, the topic both link and the people others keep, as stored."""
    keys = {PEOPLE: [f"{w.org}-known", f"{w.org}-pen", f"{w.org}-foreign"], APPS: [w.b], RECORDS: [f"{w.b}-r0"], FILES: [f"{w.b}-r0"], TOPICS: [w.shared], USERS: [f"{w.org}-u0"], BLOCKS: [f"{w.b}-block0"]}
    return {f"{c}/{k}": await graph.get_document(k, c) for c, ks in keys.items() for k in ks}


Runner = Any      # an async function: what a store's client sends a statement with


def _around_statements(graph: IGraphDBProvider, monkeypatch: pytest.MonkeyPatch, around: Callable[[Runner], Runner]) -> None:
    """Wrap the one method each store sends its statements with."""
    client, method = (graph.client, "execute_query") if _is_neo4j(graph) else (graph.http_client, "execute_aql")
    monkeypatch.setattr(client, method, around(getattr(client, method)))


async def test_no_statement_takes_more_than_a_step(graph, small_steps, monkeypatch) -> None:
    w = await build(graph)
    kept, last = await what_stays(graph, w), await sizes(graph, w)
    drops: dict[str, list[int]] = {k: [] for k in last}
    looking = False

    async def look() -> None:
        nonlocal last, looking
        if looking:
            return
        looking = True
        now = await sizes(graph, w)
        looking = False
        for k, n in now.items():
            if n != last[k]:
                drops[k].append(last[k] - n)
        last = now

    def watched(run: Runner) -> Runner:
        async def runner(*args: object, **kwargs: object) -> object:
            result = await run(*args, **kwargs)
            await look()
            return result
        return runner

    with monkeypatch.context() as m:
        _around_statements(graph, m, watched)
        m.setattr(graph, "commit_transaction", watched(graph.commit_transaction))
        result = await graph.delete_connector_instance(w.a, w.org)

    assert result["success"] is True, result
    assert not any(last.values()), last
    too_much = {k: d for k, d in drops.items() if max(d) > (PAGE if k in ("records", "sync_points") else LINKS)}
    assert not too_much, f"removed by one statement: {too_much}"
    assert await leftovers(graph, w) == []
    assert await what_stays(graph, w) == kept
    assert set(result["record_group_ids"]) == w.record_groups and set(result["virtual_record_ids"]) == w.virtual_ids
    assert (result["deleted_records_count"], result["deleted_record_groups_count"], result["deleted_isoftype_targets_count"], result["deleted_orphan_taxonomy_count"]) == (SIZE, 2, SIZE, SIZE)


async def _stops(graph: IGraphDBProvider, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Where to stop: a whole delete's first and last statement of each text, ``STOPS`` of them spread over the delete."""
    w, sent = await build(graph), []

    def listed(run: Runner) -> Runner:
        async def runner(*args: object, **kwargs: object) -> object:
            sent.append(args[0] if args else kwargs["query"])
            return await run(*args, **kwargs)
        return runner

    with monkeypatch.context() as m:
        _around_statements(graph, m, listed)
        assert (await graph.delete_connector_instance(w.a, w.org))["success"] is True
    ends = sorted({sent.index(text) + 1 for text in sent} | {len(sent) - sent[::-1].index(text) for text in sent})
    return ends[::max(1, len(ends) // STOPS)]


async def test_a_stopped_delete_is_finished_by_the_next_call(graph, small_steps, monkeypatch) -> None:
    """The store goes away at one statement and stays away for that call. The next call finds what is left, and its answer names what
    the first one removed: a record's topics, its group and its virtual id are reached only through the record."""
    stops = await _stops(graph, monkeypatch)
    assert len(stops) >= STOPS
    for stop_at in stops:
        w = await build(graph)
        whole, sent = await sizes(graph, w), 0

        def away(run: Runner, at: int = stop_at) -> Runner:
            async def runner(*args: object, **kwargs: object) -> object:
                nonlocal sent
                sent += 1
                if sent >= at:
                    raise ConnectionError("the store went away")
                return await run(*args, **kwargs)
            return runner

        with monkeypatch.context() as m:
            _around_statements(graph, m, away)
            stopped = await graph.delete_connector_instance(w.a, w.org)
        app_is_left = await graph.get_document(w.a, APPS) is not None
        if stopped["success"]:
            assert not app_is_left, stop_at
        else:
            # A build with nodes of its own refuses once more, in an answer that its own provider completes and its own test checks.
            partial = stopped.get("partial", bool(edition.extra_record_describing_nodes()))
            assert partial or await sizes(graph, w) == whole, f"stopped at {stop_at}: said that nothing was deleted"
        if app_is_left:
            finished = await graph.delete_connector_instance(w.a, w.org)
            assert finished["success"] is True, (stop_at, finished)
            assert set(finished["record_group_ids"]) == w.record_groups, stop_at
            assert set(finished["virtual_record_ids"]) == w.virtual_ids, stop_at
        else:      # what the late-write sweep does for a connector that is gone
            await graph.sweep_deleted_connector_writes(w.a, sorted(w.record_groups))
        assert await leftovers(graph, w) == [], f"left after a stop at {stop_at}"
        assert None not in (await what_stays(graph, w)).values(), stop_at


@pytest.mark.arango_only
async def test_a_document_another_writer_holds_is_waited_for(graph, small_steps) -> None:
    """One refused write (1200) used to end the delete with its edges gone and its nodes there, or to start it from the beginning."""
    w = await build(graph)
    [edge] = await graph.http_client.execute_aql("FOR e IN belongsTo FILTER e._from == @r RETURN e._key", {"r": f"{RECORDS}/{w.a}-r1"})
    held = await graph.begin_transaction(read=[], write=[RECORDS, SYNC_POINTS, C.BELONGS_TO.value])
    for c, key in ((RECORDS, f"{w.a}-r1"), (SYNC_POINTS, f"{w.a}-sp1"), (C.BELONGS_TO.value, edge)):
        await graph.http_client.execute_aql("UPDATE @key WITH {updatedAtTimestamp: 1} IN @@c", {"key": key, "@c": c}, txn_id=held)
    deleting = asyncio.create_task(graph.delete_connector_instance(w.a, w.org))
    try:
        await asyncio.wait({deleting}, timeout=3.5)      # longer than the first retries wait
        assert not deleting.done()
    finally:
        await graph.rollback_transaction(held)
    result = await deleting
    assert result["success"] is True and await leftovers(graph, w) == [], result
    assert (result["deleted_records_count"], result["deleted_isoftype_targets_count"]) == (SIZE, SIZE)


@pytest.mark.arango_only
async def test_a_topic_linked_while_it_was_deleted_is_there_again(graph, small_steps, monkeypatch) -> None:
    """An edge locks no node on ArangoDB: the delete does not see the link of an open transaction, nor the writer the delete."""
    w = await build(graph)
    topic = f"{w.a}-t0"
    before = await graph.get_document(topic, TOPICS)
    writer = await graph.begin_transaction(read=[], write=[C.BELONGS_TO_TOPIC.value])
    await _link(graph, C.BELONGS_TO_TOPIC.value, [(RECORDS, f"{w.b}-r0", TOPICS, topic)], stamps=("createdAtTimestamp",), transaction=writer)
    real, committed = graph.delete_unlinked_taxonomy_nodes, False

    async def then_the_writer_commits(org: str, targets: dict[str, list[str]]) -> int:
        nonlocal committed
        gone = await real(org, targets)
        if not committed and topic in targets.get(TOPICS, []):
            assert await graph.get_document(topic, TOPICS) is None
            await graph.commit_transaction(writer)
            committed = True
        return gone

    monkeypatch.setattr(graph, "delete_unlinked_taxonomy_nodes", then_the_writer_commits)
    result = await graph.delete_connector_instance(w.a, w.org)

    assert result["success"] is True and committed
    after = await graph.get_document(topic, TOPICS)
    assert {**after, "_rev": None} == {**before, "_rev": None}
    assert await leftovers(graph, w) == [f"{TOPICS}/{topic}", f"{C.BELONGS_TO_TOPIC.value} {RECORDS}/{w.b}-r0 {TOPICS}/{topic}"]


@pytest.mark.neo4j_only
async def test_a_link_to_a_topic_that_is_gone_is_an_error(graph) -> None:
    """It used to be left out without a word: the record's other links were written, and its topic was lost."""
    w = await build(graph)
    with pytest.raises(TaxonomyNodeGoneError):
        await _link(graph, C.BELONGS_TO_TOPIC.value, [(RECORDS, f"{w.b}-r0", TOPICS, t) for t in (f"{w.a}-t0", f"{w.org}-gone")], stamps=("createdAtTimestamp",))
    # any other edge to a missing node is left out, as before
    await _link(graph, C.BELONGS_TO.value, [(RECORDS, f"{w.b}-r0", RECORD_GROUPS, f"{w.org}-gone")], entityType="GROUP")


async def _owners(graph: IGraphDBProvider, w: World) -> list[str]:
    """The people who are there and own ``b``'s record."""
    return await _read(
        graph, f"MATCH (:Record {{id: $r}})-[e]->(p:{label(PEOPLE)}) WHERE e.edgeType = 'OWNED_BY' RETURN p.id",
        "FOR e IN entityRelations FILTER e._from == CONCAT('records/', @r) AND e.edgeType == 'OWNED_BY' LET p = DOCUMENT(e._to) FILTER p != null RETURN p._key",
        r=f"{w.b}-r0")


def _owned_by(w: World, person: str) -> list[dict[str, Any]]:
    now = get_epoch_timestamp_in_ms()
    return [{"_from": f"{RECORDS}/{w.b}-r0", "_to": f"{PEOPLE}/{person}", "edgeType": "OWNED_BY", "origin": "INFERRED", "createdAtTimestamp": now, "updatedAtTimestamp": now}]


def _at_the_removal_of(graph: IGraphDBProvider, monkeypatch: pytest.MonkeyPatch, person: str, go_on: asyncio.Event | None = None) -> asyncio.Event:
    """Set when a delete begins to remove ``person``: found without a link, and about to be deleted. It waits there for ``go_on``."""
    real, reached = graph._remove_people, asyncio.Event()

    async def remove(org_id: str, ids: list[str]) -> None:
        if person in ids:
            reached.set()
            if go_on:
                await go_on.wait()
        await real(org_id, ids)

    monkeypatch.setattr(graph, "_remove_people", remove)
    return reached


async def test_a_person_removed_between_the_look_up_and_the_link_is_linked_all_the_same(graph, monkeypatch) -> None:
    """Neo4j: the delete is through before the link is written, so the save runs again and makes the person anew. ArangoDB: the delete waits for the save."""
    w = await build(graph)
    author = f"{w.a}-r1-author"
    email = f"{author}@example.test"
    removing = _at_the_removal_of(graph, monkeypatch, author)
    looked_up: list[str] = []
    deleting: asyncio.Task[dict[str, Any]] | None = None

    async def save(tx: Any) -> None:      # noqa: ANN401
        nonlocal deleting
        found = await tx.get_person_by_email(email, w.org, raise_on_error=True)
        looked_up.append(found.id if found else await tx.upsert_person_by_email(Person(email=email, org_id=w.org), raise_on_error=True))
        if deleting is None:
            deleting = asyncio.create_task(graph.delete_connector_instance(w.a, w.org))
            await asyncio.wait_for(removing.wait(), 60)
            # ArangoDB: the removal has to stay held for as long as this transaction is open.
            await asyncio.wait({deleting}, timeout=None if _is_neo4j(graph) else 1)
            assert deleting.done() is _is_neo4j(graph)
        await tx.replace_record_entity_relations(f"{w.b}-r0", [USERS, PEOPLE], "INFERRED", _owned_by(w, looked_up[-1]))

    await GraphDataStore(logger, graph).execute_in_transaction(save, explicit=True)
    assert deleting is not None and (await deleting)["success"] is True
    assert looked_up[0] == author and len(looked_up) == (2 if _is_neo4j(graph) else 1)
    assert await _owners(graph, w) == [looked_up[-1]]


@pytest.mark.neo4j_only
async def test_a_link_an_open_transaction_wrote_to_a_person_of_many_links_stays(graph, monkeypatch) -> None:
    """A node that ever had many links is not locked by one more, so the delete can miss it until it deletes the node."""
    w = await build(graph)
    author = f"{w.a}-r1-author"
    many = {"id": author, "org": w.org}
    await graph.client.execute_query(f"MATCH (p:{label(PEOPLE)} {{id: $id}}) UNWIND range(1, 200) AS i CREATE (p)-[:MANY_IT]->(:ManyIt {{org: $org}})", parameters=many)
    await graph.client.execute_query("MATCH (n:ManyIt {org: $org}) DETACH DELETE n", parameters={"org": w.org})
    go_on = asyncio.Event()
    removing = _at_the_removal_of(graph, monkeypatch, author, go_on)
    deleting = asyncio.create_task(graph.delete_connector_instance(w.a, w.org))
    async with asyncio.timeout(60):
        await removing.wait()
        # Only now: a link written earlier holds up the step that removes the records, long before this one.
        writer = await graph.begin_transaction(read=[], write=[], explicit=True)
        await graph.replace_record_entity_relations(f"{w.b}-r0", [USERS, PEOPLE], "INFERRED", _owned_by(w, author), writer)
        go_on.set()
        # The removal has met the open link: it waits for the writer, or gave up on the person and the delete went on.
        while not deleting.done() and not await graph.client.execute_query("SHOW TRANSACTIONS YIELD status WHERE status STARTS WITH 'Blocked' RETURN status"):
            await asyncio.wait({deleting}, timeout=0.05)
    await graph.commit_transaction(writer)
    assert (await deleting)["success"] is True
    assert await _owners(graph, w) == [author]
