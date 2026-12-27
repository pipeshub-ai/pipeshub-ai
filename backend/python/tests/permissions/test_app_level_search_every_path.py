"""The search access list of an app that opens every record (APP_LEVEL) on every read path, on a real Neo4j and ArangoDB.

The list must be exactly what ``check_access`` admits, by the reference model (``oracle.py``): a record of such an app is admitted to whoever
passes the app's gate when it belongs to the app, sits under it by the hierarchy with no deleted hop, or under a group that declares its
scope (RULE-K01, RULE-K02, R8, R12), and never when its orgId is not the request's, when it is a placeholder or when nothing places it under
the app. Every read is checked against that: through the cache, live (cache off), with a metadata filter, with a time range, inside a shared
timeline walk, as copies, pinned to some virtual record ids (cache on and off), scoped to the app, and in the record filter's walk
(which must also hold every record check_access admits of a Collection, ``collection_worlds``). A read that walks the inheritance edges
alone leaves out what is only filed under the app; a read of every record of the app names what the check denies.
(PostgreSQL: ``graph_db/postgres/test_app_level_search_every_path_pg.py``.)
Needs the throwaway stores of `tests/integration/graph_permissions/docker-compose.yml`."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest
from neo4j import AsyncGraphDatabase

from app.core.org_context import for_org
from app.services.cache.accessible_records_cache import AccessibleRecordsCache
from app.services.graph_db.dated_scope import shared_dated_scope
from app.services.graph_db.neo4j import neo4j_provider as neo4j_module
from tests.unit.services.cache.test_accessible_records_cache import FakeRedis

from . import oracle
from .graph import Namespace, compile_world
from .layers import arango_layer, neo4j_layer
from .model import Gate, Grant, Node, Parent, Principal, World

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]

CREATED = 1_700_000_000_000
CATEGORY = "app-level-every-path"
SINCE = {"source_created_after_ms": CREATED - 1}
VIEWER = "u"

# name: (filters, time range, in a shared timeline walk, as copies, pinned to the world's virtual record ids, scoped to the app)
READS: dict[str, tuple[dict | None, dict | None, bool, bool, bool, bool]] = {
    "cache off": (None, None, False, False, False, False),
    "metadata filter": ({"categories": [CATEGORY]}, None, False, False, False, False),
    "time range": (None, SINCE, False, False, False, False),
    "timeline": (None, SINCE, True, False, False, False),
    "copies": (None, None, False, True, False, False),
    "pinned": (None, None, False, False, True, False),
    "scoped": (None, None, False, False, False, True),
}
CACHED_READS = ("cache off", "pinned", "scoped")      # read again with the cache on (Neo4j, the one store that reads it)

A, B = Node("A", "app", model="APP_LEVEL"), Node("B", "app")


def _world(*nodes: Node) -> World:
    """u passes the gate of A (app-level) and B (record-level)."""
    return World(principals=(Principal(VIEWER),), nodes=(A, B, *nodes), gates=(Gate(VIEWER, "A"), Gate(VIEWER, "B")))


def worlds() -> dict[str, World]:
    return {
        # `alone` only belongs to A, `filed` sits under a group that does not inherit, `walked` inherits from A through a group
        "filed_and_walked": _world(
            Node("alone", "record", connector="A", rule="RESTRICTED", belongs=("A",)),
            Node("S", "group", connector="A", rule="RESTRICTED", parents=(Parent("A"),), belongs=("A",)),
            Node("filed", "record", connector="A", rule="RESTRICTED", parents=(Parent("S"),), belongs=("S",)),
            Node("T", "group", connector="A", parents=(Parent("A"),), inherits=("A",), belongs=("A",)),
            Node("walked", "record", connector="A", parents=(Parent("T"),), inherits=("T",), belongs=("T",)),
            Node("other", "record", connector="B", rule="RESTRICTED", belongs=("B",))),
        # a record of A whose orgId is not the request's
        "record_with_mismatched_org_id": _world(
            Node("mismatched", "record", connector="A", belongs=("A",), org="X"),
            Node("alone", "record", connector="A", belongs=("A",))),
        # a record of A with no edge to anything
        "orphan": _world(
            Node("orph", "record", connector="A", rule="RESTRICTED"),
            Node("alone", "record", connector="A", rule="RESTRICTED", belongs=("A",))),
        # a record in a group of A that is not under A
        "group_orphan": _world(
            Node("S", "group", connector="A", rule="RESTRICTED"),
            Node("inS", "record", connector="A", rule="RESTRICTED", parents=(Parent("S"),), belongs=("S",))),
        # a record under a deleted record of A, not inheriting
        "deleted_parent": _world(
            Node("D", "record", connector="A", parents=(Parent("A"),), belongs=("A",), deleted=True),
            Node("underdel", "record", connector="A", rule="RESTRICTED", parents=(Parent("D"),))),
        # a record in a group of A that declares its own scope, not granted and not reachable
        "rgl_orphan": _world(
            Node("G", "group", connector="A", model="RECORD_GROUP_LEVEL", rule="RESTRICTED"),
            Node("inG", "record", connector="A", rule="RESTRICTED", parents=(Parent("G"),), belongs=("G",))),
        # an indexed placeholder that belongs to A
        "placeholder": _world(Node("ph", "record", connector="A", belongs=("A",), placeholder=True)),
        # one virtual record id on a record of A and on a restricted record of B the user holds no grant on
        "shared_vrid": _world(
            Node("zA", "record", connector="A", belongs=("A",), vrid="dup"),
            Node("aB", "record", connector="B", rule="RESTRICTED", belongs=("B",), vrid="dup"),
            Node("onlyB", "record", connector="B", rule="RESTRICTED", belongs=("B",))),
    }


def _vrids(w: World) -> list[str]:
    return sorted({n.vrid or f"v-{n.id}" for n in w.nodes if n.kind == "record"})


def expected(w: World, prefix: str, read: str) -> Any:  # noqa: ANN401
    """What ``check_access`` admits for ``read``, by the reference model: the smallest admitted indexed record of each virtual record id
    (only A's for a read scoped to A), or for copies every admitted indexed record."""
    graph, ns = compile_world(w, prefix), Namespace(prefix)
    scoped = READS[read][5]
    if READS[read][3]:
        store = oracle.Store(graph)
        who = oracle.viewer(store, ns.id(VIEWER), ns.org)
        return {n.id for n in w.nodes if n.kind == "record" and not n.placeholder and n.indexing == "COMPLETED"
                and oracle.verdict(store, who, ns.id(n.id)).admitted}
    cited = oracle.cited(graph, ns.id(VIEWER), ns.org, [ns.id(v) for v in _vrids(w)], indexed_only=True)
    out = {ns.local(v): ns.local(r) for v, r in cited.items() if r}
    return {v: r for v, r in out.items() if not scoped or w.node(r).connector == "A"}


async def listed(provider: Any, ns: Namespace, w: World, read: str, org: str | None = None) -> Any:  # noqa: ANN401
    """What u's search access list names, read the way ``read`` says, inside ``org`` (default the world's): ``{vrid: record}``, or for
    copies the set of records."""
    filters, time_range, timeline, copies, pin, scoped = READS[read]
    org = org or ns.org
    kwargs: dict[str, Any] = {"filters": {"apps": [ns.id("A")]} if scoped else filters, "time_range": time_range}
    with for_org(org, job="permission-conformance"):
        if copies:
            found = await provider.get_accessible_virtual_record_copies(ns.id(VIEWER), org, **kwargs)
            return {ns.local(r) for ids in found.values() for r in ids}
        if pin:
            kwargs["virtual_record_ids"] = [ns.id(v) for v in _vrids(w)]
        if timeline:
            with shared_dated_scope(time_range):
                found = await provider.get_accessible_virtual_record_ids(ns.id(VIEWER), org, raise_on_error=True, **kwargs)
        else:
            found = await provider.get_accessible_virtual_record_ids(ns.id(VIEWER), org, raise_on_error=True, **kwargs)
    return {ns.local(v): ns.local(r) for v, r in found.items()}


def members(w: World, prefix: str) -> set[str]:
    """The records of A check_access admits by its open-app-member arm (R12): what the read keeps without asking it, for every user who
    passes A's gate."""
    graph, ns = compile_world(w, prefix), Namespace(prefix)
    store = oracle.Store(graph)
    who = oracle.viewer(store, ns.id(VIEWER), ns.org)
    return {n.id for n in w.nodes if n.kind == "record" and n.connector == "A"
            and oracle.verdict(store, who, ns.id(n.id)).reason == "R12:open-app-member"}


def findings(name: str, w: World, prefix: str, got: dict[str, Any]) -> list[str]:
    return [f"{name} / {read}: got {got[read]}, check_access admits {want}"
            for read in got if got[read] != (want := expected(w, prefix, read.removeprefix("cache on, ")))]


def collection_worlds() -> dict[str, World]:
    """A Collection K whose records check_access admits by every arm but membership: under a filed folder by the hierarchy alone, as an
    attachment, in a group under K, and by a grant on the record. The Collection's own walk lists only what is filed under it, so the record
    filter's walk must read its records whole to hold these."""
    k = Node("K", "app", app_type="KB")

    def records(origin: str) -> tuple[Node, ...]:
        return (
            Node("member", "record", connector="K", belongs=("K",), origin=origin),
            Node("F", "record", connector="K", parents=(Parent("K"),), belongs=("K",), origin=origin),
            Node("hier", "record", connector="K", parents=(Parent("F"),), origin=origin),
            Node("att", "record", connector="K", parents=(Parent("F", rel="ATTACHMENT"),), origin=origin),
            Node("S", "group", connector="K", parents=(Parent("K"),), belongs=("K",)),
            Node("inS", "record", connector="K", parents=(Parent("S"),), belongs=("S",), origin=origin),
            Node("granted", "record", connector="K", origin=origin))
    viewer = (Principal(VIEWER),)
    on_granted = Grant(VIEWER, "granted")
    return {
        "collection_gate": World(principals=viewer, nodes=(k, *records("UPLOAD")), gates=(Gate(VIEWER, "K"),), grants=(on_granted,)),
        "collection_direct_grant": World(principals=viewer, nodes=(k, *records("UPLOAD")), grants=(Grant(VIEWER, "K"), on_granted)),
        "collection_connector_origin": World(principals=viewer, nodes=(k, *records("CONNECTOR")), gates=(Gate(VIEWER, "K"),),
                                             grants=(on_granted,)),
    }


async def walk_findings(provider: Any, name: str, w: World, prefix: str, org: str | None = None, *, app: str = "A",  # noqa: ANN401
                        exact: bool = True) -> list[str]:
    """The record filter's walk over ``app`` (``record_filter_readable``) holds every virtual record id check_access admits of it, and
    with ``exact`` names no other: a walk may name more and stay safe (each hit is still checked), but every extra one is work and brings
    the walk nearer its ceiling."""
    ns = Namespace(prefix)
    org = org or ns.org
    with for_org(org, job="permission-conformance"):
        walk, complete = await provider.record_filter_readable(
            ns.id(VIEWER), org, connector_ids=[ns.id(app)], filters=None, time_range=None, ceiling=1000)
    got = sorted(ns.local(v) for v in walk)
    want = sorted(v for v, r in expected(w, prefix, "cache off").items() if w.node(r).connector == app)
    if not complete or not set(want) <= set(got):
        return [f"{name} / record filter walk: got {got} (complete={complete}), misses {sorted(set(want) - set(got))} check_access admits"]
    return [f"{name} / record filter walk: got {got}, check_access admits only {want}"] if exact and got != want else []


async def collection_walk_findings(provider: Any, layer: Any, org_of: Any = None, skip: tuple[str, ...] = ()) -> list[str]:  # noqa: ANN401
    """``walk_findings`` over each Collection world but ``skip``, which must admit something beyond the Collection's members."""
    ws = {name: w for name, w in collection_worlds().items() if name not in skip}
    found: list[str] = []
    try:
        await layer.preload(list(ws.values()))
        for name, w in ws.items():
            prefix = layer._prefix[w]
            admitted = set(expected(w, prefix, "cache off").values())
            assert {"hier", "att", "inS", "granted"} <= admitted, f"{name}: the reference model admits only {sorted(admitted)}"
            org = org_of(Namespace(prefix)) if org_of else None
            found += await walk_findings(provider, name, w, prefix, org, app="K", exact=False)
    finally:
        await layer.release(list(ws.values()))
    return found


async def granted_mid_walk_findings(provider: Any, layer: Any, monkeypatch: pytest.MonkeyPatch) -> list[str]:  # noqa: ANN401
    """A's gate opens between the enumeration's gate read and the walk's own: the enumeration reads nothing of A, so the walk
    must read A's records itself rather than take them as already listed."""
    w = worlds()["filed_and_walked"]
    enumerating = [False]
    enumerated: list[Any] = []
    gate, enumerate_ = provider.get_gated_apps, provider._accessible_virtual_ids

    async def gated_before_the_grant(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        apps = await gate(*args, **kwargs)
        return [a for a in apps if not enumerating[0] or str(a.get("_key") or a.get("id")) != ns.id("A")]

    async def enumeration(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        enumerating[0] = True
        try:
            enumerated.append(found := await enumerate_(*args, **kwargs))
            return found
        finally:
            enumerating[0] = False

    try:
        await layer.preload([w])
        ns = Namespace(layer._prefix[w])
        monkeypatch.setattr(provider, "get_gated_apps", gated_before_the_grant)
        monkeypatch.setattr(provider, "_accessible_virtual_ids", enumeration)
        found = await walk_findings(provider, "granted mid-walk", w, layer._prefix[w], exact=False)
        assert enumerated and not any(enumerated[0]), f"the enumeration still read A: {enumerated}"
        return found
    finally:
        await layer.release([w])


async def model_flip_findings(provider: Any, layer: Any, set_model: Any, monkeypatch: pytest.MonkeyPatch) -> list[str]:  # noqa: ANN401
    """A is record-level while the enumeration reads it and app-level again before the walk's own gate read: the enumeration took the
    walk arm, so it did not list A whole, and the walk must read A's own records itself."""
    w = worlds()["filed_and_walked"]
    enumerated: list[Any] = []
    enumerate_ = provider._accessible_virtual_ids
    try:
        await layer.preload([w])
        ns = Namespace(layer._prefix[w])

        async def enumeration(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            await set_model(ns.id("A"), None)
            try:
                enumerated.append(found := await enumerate_(*args, **kwargs))
                return found
            finally:
                await set_model(ns.id("A"), "APP_LEVEL")

        monkeypatch.setattr(provider, "_accessible_virtual_ids", enumeration)
        found = await walk_findings(provider, "model flips mid-walk", w, layer._prefix[w], exact=False)
        got = {ns.local(v) for v in enumerated[0]}
        assert "v-walked" in got and "v-alone" not in got, f"the enumeration did not take the walk arm: {got}"
        return found
    finally:
        await layer.release([w])


async def _date_and_file_neo4j(settings: dict, prefix: str) -> None:
    """Every record of the world dated and filed under one category, so a filtered read keeps all of them."""
    driver = AsyncGraphDatabase.driver(settings["uri"], auth=(settings["username"], settings["password"]))
    try:
        async with driver.session(database=settings["database"]) as session:
            await session.run(
                "MERGE (c:Categories {id: $cat, name: $name}) WITH c "
                "MATCH (r:Record) WHERE r.id STARTS WITH $prefix "
                "SET r.sourceCreatedAtTimestamp = $created, r.sourceLastModifiedTimestamp = $created "
                "MERGE (r)-[:BELONGS_TO_CATEGORY]->(c)",
                cat=f"{prefix}-category", name=CATEGORY, prefix=f"{prefix}-", created=CREATED)
    finally:
        await driver.close()


async def _date_and_file_arango(provider: Any, prefix: str) -> None:  # noqa: ANN401
    bound = {"prefix": f"{prefix}-", "cat": f"{prefix}-category", "created": CREATED}
    await provider.execute_query(
        "FOR r IN records FILTER STARTS_WITH(r._key, @prefix) UPDATE r WITH "
        "{sourceCreatedAtTimestamp: @created, sourceLastModifiedTimestamp: @created} IN records",
        bind_vars={"prefix": bound["prefix"], "created": CREATED})
    await provider.execute_query("INSERT {_key: @cat, name: @name} INTO categories", bind_vars={"cat": bound["cat"], "name": CATEGORY})
    await provider.execute_query(
        "FOR r IN records FILTER STARTS_WITH(r._key, @prefix) "
        "INSERT {_from: r._id, _to: CONCAT('categories/', @cat), createdAtTimestamp: @created} INTO belongsToCategory",
        bind_vars=bound)


async def _drop_category_arango(provider: Any, prefix: str) -> None:  # noqa: ANN401
    """The category and its edges, which the layer's release does not know."""
    await provider.execute_query(
        "FOR e IN belongsToCategory FILTER e._to == CONCAT('categories/', @cat) REMOVE e IN belongsToCategory",
        bind_vars={"cat": f"{prefix}-category"})
    await provider.execute_query("REMOVE {_key: @cat} IN categories OPTIONS {ignoreErrors: true}", bind_vars={"cat": f"{prefix}-category"})


async def test_neo4j_lists_what_the_access_check_admits_of_an_app_level_connector_on_every_path(neo4j_provider, neo4j_settings) -> None:
    layer = neo4j_layer(neo4j_provider, neo4j_settings)
    ws = worlds()
    kept = getattr(neo4j_provider, "accessible_records_cache", None)
    found: list[str] = []
    try:
        await layer.preload(list(ws.values()))
        for name, w in ws.items():
            prefix = layer._prefix[w]
            ns = Namespace(prefix)
            await _date_and_file_neo4j(neo4j_settings, prefix)
            neo4j_provider.accessible_records_cache = None
            got = {read: await listed(neo4j_provider, ns, w, read) for read in READS}
            neo4j_provider.accessible_records_cache = AccessibleRecordsCache(MagicMock(), FakeRedis(), 300, True)
            got |= {f"cache on, {read}": await listed(neo4j_provider, ns, w, read) for read in CACHED_READS}
            found += findings(name, w, prefix, got)
            found += await walk_findings(neo4j_provider, name, w, prefix)
            # the member arm the read decides itself (_CYPHER_APP_MEMBER) equals check_access's
            rows = await neo4j_provider.client.execute_query(
                f"MATCH (r:Record {{connectorId: $connectorId}}) WHERE r.orgId = $orgId AND {neo4j_module._CYPHER_APP_MEMBER} RETURN r.id AS id",
                parameters={"connectorId": ns.id("A"), "orgId": ns.org}, plain=True)
            if (got_members := {ns.local(r["id"]) for r in rows}) != members(w, prefix):
                found.append(f"{name} / members: got {got_members}, check_access admits {members(w, prefix)} by membership")
        assert expected(ws["filed_and_walked"], layer._prefix[ws["filed_and_walked"]], "cache off") == {
            "v-alone": "alone", "v-filed": "filed", "v-walked": "walked"}
        assert not found, "\n".join(found)
    finally:
        neo4j_provider.accessible_records_cache = kept
        await layer.release(list(ws.values()))


async def test_arango_lists_what_the_access_check_admits_of_an_app_level_connector_on_every_path(arango_provider, arango_settings) -> None:
    layer = arango_layer(arango_provider, arango_settings)
    ws = worlds()
    found: list[str] = []
    try:
        await layer.preload(list(ws.values()))
        for name, w in ws.items():
            prefix = layer._prefix[w]
            await _date_and_file_arango(arango_provider, prefix)
            got = {read: await listed(arango_provider, Namespace(prefix), w, read) for read in READS}    # ArangoDB reads no cache
            found += findings(name, w, prefix, got)
            found += await walk_findings(arango_provider, name, w, prefix)
        assert not found, "\n".join(found)
    finally:
        for w in ws.values():
            if w in layer._prefix:
                await _drop_category_arango(arango_provider, layer._prefix[w])
        await layer.release(list(ws.values()))


async def test_neo4j_the_record_filter_walk_holds_what_the_access_check_admits_of_a_collection(neo4j_provider, neo4j_settings) -> None:
    found = await collection_walk_findings(neo4j_provider, neo4j_layer(neo4j_provider, neo4j_settings))
    assert not found, "\n".join(found)


async def test_arango_the_record_filter_walk_holds_what_the_access_check_admits_of_a_collection(arango_provider, arango_settings) -> None:
    found = await collection_walk_findings(arango_provider, arango_layer(arango_provider, arango_settings))
    assert not found, "\n".join(found)


async def test_neo4j_the_record_filter_walk_reads_an_app_the_enumeration_did_not_list(neo4j_provider, neo4j_settings, monkeypatch) -> None:
    found = await granted_mid_walk_findings(neo4j_provider, neo4j_layer(neo4j_provider, neo4j_settings), monkeypatch)
    assert not found, "\n".join(found)


async def test_arango_the_record_filter_walk_reads_an_app_the_enumeration_did_not_list(arango_provider, arango_settings, monkeypatch) -> None:
    found = await granted_mid_walk_findings(arango_provider, arango_layer(arango_provider, arango_settings), monkeypatch)
    assert not found, "\n".join(found)


async def test_neo4j_the_record_filter_walk_reads_an_app_that_became_app_level_after_the_enumeration(
        neo4j_provider, neo4j_settings, monkeypatch) -> None:
    async def set_model(app: str, model: str | None) -> None:
        driver = AsyncGraphDatabase.driver(neo4j_settings["uri"], auth=(neo4j_settings["username"], neo4j_settings["password"]))
        try:
            async with driver.session(database=neo4j_settings["database"]) as session:
                row = await (await session.run("MATCH (a:App {id: $id}) SET a.permissionModel = $m RETURN count(a) AS n", id=app, m=model)).single()
                assert row["n"] == 1
        finally:
            await driver.close()
    found = await model_flip_findings(neo4j_provider, neo4j_layer(neo4j_provider, neo4j_settings), set_model, monkeypatch)
    assert not found, "\n".join(found)


async def test_arango_the_record_filter_walk_reads_an_app_that_became_app_level_after_the_enumeration(
        arango_provider, arango_settings, monkeypatch) -> None:
    async def set_model(app: str, model: str | None) -> None:
        got = await arango_provider.execute_query(
            "UPDATE @key WITH {permissionModel: @m} IN apps OPTIONS {keepNull: true} RETURN NEW._key", bind_vars={"key": app, "m": model})
        assert got == [app], got
    found = await model_flip_findings(arango_provider, arango_layer(arango_provider, arango_settings), set_model, monkeypatch)
    assert not found, "\n".join(found)


def stale_world() -> World:
    """u passes A's gate; five records belong to A, and one sits under a group of A without belonging to A."""
    return World(principals=(Principal(VIEWER),), gates=(Gate(VIEWER, "A"),), nodes=(
        A, *(Node(f"m{i}", "record", connector="A", belongs=("A",)) for i in range(1, 6)),
        Node("S", "group", connector="A", parents=(Parent("A"),), belongs=("A",)),
        Node("inS", "record", connector="A", parents=(Parent("S"),), belongs=("S",))))


async def test_neo4j_a_warm_cache_follows_each_change_to_a_cached_record(neo4j_provider, neo4j_settings) -> None:
    """With the accessible-records cache on, after a record stops belonging to A, is deleted, deleted at the source, or takes another
    orgId, and after u loses A's gate, the read (whole and pinned) equals check_access, with no invalidation: an app-level connector is
    read live, never from the cache."""
    layer = neo4j_layer(neo4j_provider, neo4j_settings)
    w = stale_world()
    kept = getattr(neo4j_provider, "accessible_records_cache", None)
    neo4j_provider.accessible_records_cache = AccessibleRecordsCache(MagicMock(), FakeRedis(), 300, True)
    try:
        await layer.preload([w])
        ns = Namespace(layer._prefix[w])

        async def admitted() -> dict[str, str]:
            return {v: r for v, r in (await layer.cited(w, VIEWER, _vrids(w), True)).items() if r}

        assert await listed(neo4j_provider, ns, w, "cache off") == await admitted() != {}      # the entry is written
        driver = AsyncGraphDatabase.driver(neo4j_settings["uri"], auth=(neo4j_settings["username"], neo4j_settings["password"]))
        try:
            async with driver.session(database=neo4j_settings["database"]) as session:
                await session.run("MATCH (r:Record {id: $id})-[e:BELONGS_TO]->(:App) DELETE e", id=ns.id("m1"))
                await session.run("MATCH (r:Record {id: $id}) SET r.isDeleted = true", id=ns.id("m2"))
                await session.run("MATCH (r:Record {id: $id}) SET r.isDeletedAtSource = true", id=ns.id("m3"))
                await session.run("MATCH (r:Record {id: $id}) SET r.orgId = $other", id=ns.id("m4"), other=f"{ns.org}-X")
            want = await admitted()
            assert await listed(neo4j_provider, ns, w, "cache off") == want
            assert await listed(neo4j_provider, ns, w, "pinned") == want
            async with driver.session(database=neo4j_settings["database"]) as session:
                await session.run("MATCH (:User {id: $u})-[e:USER_APP_RELATION]->(:App {id: $a}) DELETE e", u=ns.id(VIEWER), a=ns.id("A"))
            assert await listed(neo4j_provider, ns, w, "cache off") == {}
        finally:
            await driver.close()
    finally:
        neo4j_provider.accessible_records_cache = kept
        await layer.release([w])


async def test_arango_reads_a_large_connector_in_several_cursor_batches(arango_provider, arango_settings) -> None:
    """The connector read answers one cursor row per record (each saying whether the app-level arm ran), so a large connector comes back
    in cursor batches, app-level or not, never as one result that must fit in one response."""
    n = 25
    w = World(principals=(Principal(VIEWER),), gates=(Gate(VIEWER, "A"), Gate(VIEWER, "B")), nodes=(
        A, B, *(Node(f"a{i:02d}", "record", connector="A", belongs=("A",)) for i in range(n)),
        # Under B by the hierarchy too: the walk reads only the children the check can climb back up from.
        *(Node(f"b{i:02d}", "record", connector="B", parents=(Parent("B"),), inherits=("B",), belongs=("B",)) for i in range(n))))
    layer = arango_layer(arango_provider, arango_settings)
    client = arango_provider.http_client
    fetches = {"next": 0}
    real_execute, real_session = client.execute_aql, client._get_session

    async def small_batches(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        return await real_execute(*args, **{**kwargs, "batch_size": 10})

    async def counting_session() -> Any:  # noqa: ANN401
        session = await real_session()

        class Counting:
            def __getattr__(self, name: str) -> Any:  # noqa: ANN401
                return getattr(session, name)

            def put(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
                fetches["next"] += 1
                return session.put(*args, **kwargs)
        return Counting()

    try:
        await layer.preload([w])
        ns = Namespace(layer._prefix[w])
        client.execute_aql, client._get_session = small_batches, counting_session
        with for_org(ns.org, job="permission-conformance"):
            for connector in ("A", "B"):
                fetches["next"] = 0
                found = await arango_provider._get_virtual_ids_for_connector(ns.id(VIEWER), ns.org, ns.id(connector), raise_on_error=True)
                assert len(found) == n, connector
                assert fetches["next"] >= 2, f"{connector}: {fetches['next']} cursor fetches"
    finally:
        client.execute_aql, client._get_session = real_execute, real_session
        await layer.release([w])
