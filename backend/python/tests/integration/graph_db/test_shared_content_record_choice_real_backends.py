"""Readers with the same access get the same record for content that several records share, whatever grant reaches it.

Two records of one connector carry one virtualRecordId (the same content). Three readers can read both:
  U: a direct grant on the first record, a group's grant on the second;
  W: a group's grant on the first record, a direct grant on the second;
  X: an organisation-wide share on the first record, a direct grant on the second.
The record a citation names must be the smallest accessible record id for all of them, so the same question gives the same
sources whichever way a reader was given access. Real Neo4j and ArangoDB.

Runs in backend-matrix on both graph jobs. Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from typing import TYPE_CHECKING

import pytest

from app.models.permission import ORG_SHARE_PERMISSION_TYPES
from app.services.graph_db.dated_scope import shared_dated_scope
from tests.integration.graph_permissions.fixture_graph import (
    DRIVE,
    KB,
    ORG,
    TS,
    _node,
    app,
    bt,
    perm,
    rec,
    user_app,
)
from tests.integration.graph_permissions.loaders import EDGE_TARGETS, NODE_TARGETS
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
    write_org,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

# The graph_fixed_keys files seed fixed node keys into one shared Neo4j and ArangoDB, so two xdist workers would
# overwrite each other's world. One group keeps them on one worker under `--dist loadgroup` (CI runs them serially).
pytestmark = [pytest.mark.integration, pytest.mark.timeout(300), pytest.mark.xdist_group("graph_fixed_keys")]

ARANGO_DB = "shared_content_choice_it"
logger = logging.getLogger("shared-content-choice-it")
CONNECTOR = "dup-app"
OTHER_CONNECTOR = "dup-app-2"
READERS = ("u", "w", "x")


async def _connect(backend: str, monkeypatch: pytest.MonkeyPatch, cleanup: contextlib.AsyncExitStack) -> IGraphDBProvider:
    try:
        provider = await (connect_neo4j(logger, monkeypatch) if backend == "neo4j" else connect_arango(logger, ARANGO_DB))
    except Exception as exc:
        backend_unavailable(backend, exc)
    cleanup.push_async_callback(provider.disconnect)
    return provider


@pytest.fixture(params=["neo4j", "arango"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[IGraphDBProvider]:
    async with contextlib.AsyncExitStack() as cleanup:
        yield await _connect(request.param, monkeypatch, cleanup)


@pytest.fixture(params=[("neo4j", False), ("neo4j", True), ("arango", False)], ids=["neo4j-uncached", "neo4j-cached", "arango-uncached"])
async def collections_graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[IGraphDBProvider]:
    """The Collection read on each store; only Neo4j has an accessible-records cache, so it alone is also read with the cache on."""
    backend, cached = request.param
    async with contextlib.AsyncExitStack() as cleanup:
        provider = await _connect(backend, monkeypatch, cleanup)
        if cached:
            provider.accessible_records_cache = _PassThroughCache()
        yield provider


def _world() -> tuple[list[dict], list[dict]]:
    nodes = [_node("User", u, email=f"{u}@example.com", fullName=u.upper(), userId=f"{u}-uid") for u in READERS]
    nodes += [
        app(CONNECTOR, "Drive", connector=DRIVE, app_group="G"), app(OTHER_CONNECTOR, "Drive 2", connector=DRIVE, app_group="G"),
        _node("Group", "ga", name="GA"), _node("Group", "gb", name="GB"),
        _node("Organization", "orgnode", with_org=False, name="Org", accountType="enterprise", isActive=True),
    ]
    # Ids chosen so that no route's order (grant order, name order) agrees with the id order by accident: "r1" < "r2" < "r3".
    for r in ("r1", "r2"):
        nodes.append(rec(r, r, connector_id=CONNECTOR, virtualRecordId="vr-dup", indexingStatus="COMPLETED"))
    # The same content again in a second connector every reader can open, with the smallest id of all.
    nodes.append(rec("r0", "r0", connector_id=OTHER_CONNECTOR, virtualRecordId="vr-dup", indexingStatus="COMPLETED"))
    edges = [user_app(u, a) for u in READERS for a in (CONNECTOR, OTHER_CONNECTOR)]
    edges += [
        perm("u", "r1"), perm("u", "ga"), perm("ga", "r2", grant_type="GROUP"),
        perm("w", "r2"), perm("w", "gb"), perm("gb", "r1", grant_type="GROUP"),
        bt("x", "orgnode", entity_type="ORGANIZATION"), perm("orgnode", "r1", grant_type=ORG_SHARE_PERMISSION_TYPES[0]), perm("x", "r2"),
    ]
    edges += [perm(u, "r0") for u in READERS]
    return nodes, edges


async def _load(graph: IGraphDBProvider, nodes: list[dict], edges: list[dict], sid, org: str) -> None:
    await write_org(graph, org)
    kind_of = {n["id"]: n["kind"] for n in nodes}
    for kind, coll in NODE_TARGETS.items():
        rows = [
            {
                **n["props"], "id": sid(n["id"]), "_key": sid(n["id"]),
                **({"orgId": org} if "orgId" in n["props"] else {}),
                **({"userId": sid(n["props"]["userId"])} if n["props"].get("userId") else {}),
                **({"connectorId": sid(n["props"]["connectorId"])} if n["props"].get("connectorId") else {}),
            }
            for n in nodes if n["kind"] == kind
        ]
        if rows:
            assert await graph.batch_upsert_nodes(rows, collection=coll)
    for edge_type, coll in EDGE_TARGETS.items():
        rows = [
            {
                "from_id": sid(e["from"]), "from_collection": NODE_TARGETS[kind_of[e["from"]]], "to_id": sid(e["to"]),
                "to_collection": NODE_TARGETS[kind_of[e["to"]]], **e["props"],
            }
            for e in edges if e["type"] == edge_type
        ]
        if rows:
            assert await graph.batch_create_edges(rows, collection=coll)


async def test_the_grant_route_does_not_pick_the_record(graph: IGraphDBProvider) -> None:
    run = uuid.uuid4().hex[:8]

    def sid(i: str) -> str:
        return f"{i}-{run}"

    org = f"{ORG}-{run}"
    nodes, edges = _world()
    await _load(graph, nodes, edges, sid, org)
    got: dict[str, dict[str, str]] = {}
    for scope in (None, [sid(CONNECTOR)]):
        filters = None if scope is None else {"apps": scope}
        for reader in READERS:
            mapped = await graph.get_accessible_virtual_record_ids(sid(f"{reader}-uid"), org, filters)
            got.setdefault(str(scope), {})[reader] = mapped.get("vr-dup", "")

    smallest = {None: sid("r0"), str([sid(CONNECTOR)]): sid("r1")}  # r0 is in the other connector, so out of a scope that names only this one
    for scope, by_reader in got.items():
        assert all(by_reader.values()), f"a reader lost the content: {by_reader}"
        assert set(by_reader.values()) == {smallest[None if scope == "None" else scope]}, by_reader


# ---- every reader, scope and time range; the smallest record, the same as check_access ----

A, B = "scope-app-a", "scope-app-b"
CAN = {"u": {"r0", "r1", "r2"}, "w": {"r0", "r1", "r2"}, "y": {"r2"}, "z": {"r0", "r2"}}
APP_OF = {"r0": B, "r1": A, "r2": A}


def _scoped_world() -> tuple[list[dict], list[dict]]:
    nodes = [_node("User", u, email=f"{u}@example.com", fullName=u.upper(), userId=f"{u}-uid") for u in CAN]
    nodes += [app(A, "Drive A", connector=DRIVE, app_group="G"), app(B, "Drive B", connector=DRIVE, app_group="G"),
              _node("Group", "ga", name="GA"), _node("Group", "gb", name="GB")]
    for r, a in APP_OF.items():
        nodes.append(rec(r, r, connector_id=a, virtualRecordId="vr-dup", indexingStatus="COMPLETED",
                         sourceCreatedAtTimestamp=TS, sourceLastModifiedTimestamp=TS))
    edges = [user_app(u, a) for u in CAN for a in (A, B)]
    edges += [perm("u", "r1"), perm("u", "ga"), perm("ga", "r2", grant_type="GROUP"), perm("u", "r0"),
              perm("w", "r2"), perm("w", "gb"), perm("gb", "r1", grant_type="GROUP"), perm("w", "r0"),
              perm("y", "r2"), perm("z", "r2"), perm("z", "r0")]
    return nodes, edges


async def _read_both(graph: IGraphDBProvider, sid, org: str, reader: str, scope: list[str] | None, dated: bool) -> tuple[str | None, str | None]:
    filters = None if scope is None else {"apps": [sid(a) for a in scope]}
    if dated:
        tr = {"source_created_after_ms": TS - 1, "source_created_before_ms": TS + 1}
        with shared_dated_scope(tr):
            m = await graph.get_accessible_virtual_record_ids(sid(f"{reader}-uid"), org, filters, time_range=tr)
    else:
        m = await graph.get_accessible_virtual_record_ids(sid(f"{reader}-uid"), org, filters)
    chk = await graph.check_access(sid(reader), org, virtual_record_ids=["vr-dup"], indexed_only=True,
                                   connector_ids=None if scope is None else frozenset(sid(a) for a in scope))
    return m.get("vr-dup"), chk.records_by_vrid.get("vr-dup")


async def test_the_smallest_record_wins_for_every_reader_scope_and_time_range(graph: IGraphDBProvider) -> None:
    """Content in r1 < r2 (one app) and r0 (another). u and w reach all three by different routes, y only r2, z r2 and r0. For every scope
    (none, each app, both orders), live and as a timeline read: the map names a record the reader may read inside the scope, the smallest
    such record, and the one check_access names; then the smallest copy is deleted and both move to the next."""
    run = uuid.uuid4().hex[:8]

    def sid(i: str) -> str:
        return f"{i}-{run}"

    org = f"{ORG}-{run}"
    nodes, edges = _scoped_world()
    await _load(graph, nodes, edges, sid, org)
    problems: list[str] = []
    for dated in (False, True):
        for scope in (None, [A], [B], [B, A], [A, B]):
            for reader, can in CAN.items():
                allowed = {r for r in can if scope is None or APP_OF[r] in scope}
                want = sid(min(allowed)) if allowed else None
                got, chk = await _read_both(graph, sid, org, reader, scope, dated)
                if got is not None and got.removesuffix(f"-{run}") not in allowed:
                    problems.append(f"over-admit {reader} scope={scope} dated={dated}: {got}")
                if got != want:
                    problems.append(f"map {reader} scope={scope} dated={dated}: got {got} want {want}")
                if chk != got:
                    problems.append(f"check_access disagrees {reader} scope={scope} dated={dated}: map {got} check {chk}")
    # The smallest copy of the first app goes away: both reads move to the next, and the old id fetches nothing.
    before, _ = await _read_both(graph, sid, org, "u", [A], False)
    if hasattr(graph, "client"):
        await graph.client.execute_query("MATCH (r:Record {id: $id}) SET r.isDeleted = true", parameters={"id": sid("r1")})
    else:
        await graph.http_client.execute_aql("UPDATE {_key: @k} WITH {isDeleted: true} IN records", {"k": sid("r1")})
    after, chk = await _read_both(graph, sid, org, "u", [A], False)
    if after != sid("r2") or chk != sid("r2"):
        problems.append(f"after the delete: map {after} check {chk}")
    if await graph.get_records_by_record_ids([before], org):
        problems.append("a deleted record id still fetches")
    assert not problems, problems


# ---- a file held by two Collections, with the accessible-records cache on and off ----

KB_A, KB_B = "kb-a", "kb-b"


class _PassThroughCache:
    """The accessible-records cache enabled, computing every map on demand."""

    enabled = True

    async def get_or_compute_kb(self, org_id: str, kb_id: str, loader) -> dict[str, str]:
        return await loader()

    async def get_or_compute_app_connector(self, org_id: str, connector_id: str, loader) -> dict[str, str]:
        return await loader()

    async def get_or_compute_user_connector(self, org_id: str, connector_id: str, user_id: str, loader) -> dict[str, str]:
        return await loader()


def _collections_world() -> tuple[list[dict], list[dict]]:
    """Two Collections the reader holds. vr-1 is held as r9 by the first and r1 by the second; vr-2 the other way round, so whichever
    Collection a read happens to take first, a first-seen merge gets one of the two wrong."""
    item = {"origin": "UPLOAD", "indexingStatus": "COMPLETED"}
    nodes = [
        _node("User", "k", email="k@example.com", fullName="K", userId="k-uid"),
        app(KB_A, "Collection A", connector=KB, app_group="Local Storage", scope="personal", hideConnector=True),
        app(KB_B, "Collection B", connector=KB, app_group="Local Storage", scope="personal", hideConnector=True),
        rec("r9a", "x", connector_id=KB_A, virtualRecordId="vr-1", **item), rec("r1b", "x", connector_id=KB_B, virtualRecordId="vr-1", **item),
        rec("r1a", "y", connector_id=KB_A, virtualRecordId="vr-2", **item), rec("r9b", "y", connector_id=KB_B, virtualRecordId="vr-2", **item),
    ]
    edges = [perm("k", KB_A, role="WRITER"), perm("k", KB_B, role="WRITER"),
             bt("r9a", KB_A, "KB"), bt("r1b", KB_B, "KB"), bt("r1a", KB_A, "KB"), bt("r9b", KB_B, "KB")]
    return nodes, edges


async def test_a_file_in_two_collections_names_the_smallest_record(collections_graph: IGraphDBProvider) -> None:
    run = uuid.uuid4().hex[:8]

    def sid(i: str) -> str:
        return f"{i}-{run}"

    org = f"{ORG}-{run}"
    nodes, edges = _collections_world()
    await _load(collections_graph, nodes, edges, sid, org)
    got = await collections_graph.get_accessible_virtual_record_ids(sid("k-uid"), org)
    assert got.get("vr-1") == sid("r1b"), got
    assert got.get("vr-2") == sid("r1a"), got


async def test_the_smallest_record_is_the_smallest_by_code_point_whatever_the_stores_collation(graph: IGraphDBProvider) -> None:
    """Mixed-case, non-UUID record ids: "Zeta" sorts before "alpha" by code point (as check_access and the merge compare), after it by a
    locale-aware collation. Every store must name the same one, and the one check_access names."""
    run = uuid.uuid4().hex[:8]

    def sid(i: str) -> str:
        return f"{i}-{run}"

    org = f"{ORG}-{run}"
    nodes = [
        _node("User", "m", email="m@example.com", fullName="M", userId="m-uid"),
        app(CONNECTOR, "Drive", connector=DRIVE, app_group="G"),
        rec("Zeta", "x", connector_id=CONNECTOR, virtualRecordId="vr-mixed", indexingStatus="COMPLETED"),
        rec("alpha", "x", connector_id=CONNECTOR, virtualRecordId="vr-mixed", indexingStatus="COMPLETED"),
        rec("beta-2", "y", connector_id=CONNECTOR, virtualRecordId="vr-mixed-2", indexingStatus="COMPLETED"),
        rec("Beta-1", "y", connector_id=CONNECTOR, virtualRecordId="vr-mixed-2", indexingStatus="COMPLETED"),
    ]
    edges = [user_app("m", CONNECTOR)] + [perm("m", r) for r in ("Zeta", "alpha", "beta-2", "Beta-1")]
    await _load(graph, nodes, edges, sid, org)

    got = await graph.get_accessible_virtual_record_ids(sid("m-uid"), org)
    checked = await graph.check_access(
        sid("m"), org, virtual_record_ids=["vr-mixed", "vr-mixed-2"], indexed_only=True, connector_ids=None,
    )

    assert got == {"vr-mixed": sid("Zeta"), "vr-mixed-2": sid("Beta-1")}, got
    assert checked.records_by_vrid == got


# ---- an app left out of the search never names the record, a Collection included ----

KB_OFF = "kb-off"


def _excluded_collection_world() -> tuple[list[dict], list[dict]]:
    """The reader holds a Collection that is left out of the search, with the smallest copy "a" of vr-shared and the only copy of vr-off,
    and a connector, kept in, with the copy "z" of vr-shared."""
    item = {"origin": "UPLOAD", "indexingStatus": "COMPLETED", "sourceCreatedAtTimestamp": TS, "sourceLastModifiedTimestamp": TS}
    nodes = [
        _node("User", "e", email="e@example.com", fullName="E", userId="e-uid"),
        app(KB_OFF, "Collection off", connector=KB, app_group="Local Storage", scope="personal", hideConnector=True),
        app(CONNECTOR, "Drive", connector=DRIVE, app_group="G"),
        rec("a", "x", connector_id=KB_OFF, virtualRecordId="vr-shared", **item),
        rec("b", "y", connector_id=KB_OFF, virtualRecordId="vr-off", **item),
        rec("z", "x", connector_id=CONNECTOR, virtualRecordId="vr-shared", indexingStatus="COMPLETED",
            sourceCreatedAtTimestamp=TS, sourceLastModifiedTimestamp=TS),
    ]
    edges = [perm("e", KB_OFF, role="WRITER"), bt("a", KB_OFF, "KB"), bt("b", KB_OFF, "KB"),
             user_app("e", CONNECTOR), perm("e", "z")]
    return nodes, edges


async def test_an_excluded_collection_never_names_the_record(collections_graph: IGraphDBProvider) -> None:
    """With the Collection excluded, vr-shared names the connector's "z" (not the smaller "a"), and vr-off is not mapped: unscoped,
    scoped by either key, and as a timeline read. Without the exclusion the Collection's copies come back, so the world is reachable."""
    run = uuid.uuid4().hex[:8]

    def sid(i: str) -> str:
        return f"{i}-{run}"

    org = f"{ORG}-{run}"
    nodes, edges = _excluded_collection_world()
    await _load(collections_graph, nodes, edges, sid, org)
    off = frozenset({sid(KB_OFF)})
    tr = {"source_created_after_ms": TS - 1, "source_created_before_ms": TS + 1}

    async def read(filters: dict | None, exclude: frozenset[str], dated: bool) -> dict[str, str]:
        if not dated:
            return await collections_graph.get_accessible_virtual_record_ids(sid("e-uid"), org, filters, exclude_app_ids=exclude)
        with shared_dated_scope(tr):
            return await collections_graph.get_accessible_virtual_record_ids(
                sid("e-uid"), org, filters, time_range=tr, exclude_app_ids=exclude,
            )

    assert await read(None, frozenset(), False) == {"vr-shared": sid("a"), "vr-off": sid("b")}
    problems: list[str] = []
    for dated in (False, True):
        for filters, want in (
            (None, {"vr-shared": sid("z")}),
            ({"apps": [sid(KB_OFF), sid(CONNECTOR)]}, {"vr-shared": sid("z")}),
            ({"kb": [sid(KB_OFF)]}, {}),
        ):
            got = await read(filters, off, dated)
            if got != want:
                problems.append(f"filters={filters} dated={dated}: got {got} want {want}")
    assert not problems, problems
    # Every copy, and the row-limited walk the record filter reads, leave it out too (its rows never count toward the limit).
    assert await collections_graph.get_accessible_virtual_record_copies(sid("e-uid"), org, exclude_app_ids=off) == {"vr-shared": (sid("z"),)}
    assert await collections_graph.record_filter_readable(
        sid("e-uid"), org, connector_ids=[sid(KB_OFF), sid(CONNECTOR)], filters=None, time_range=None, exclude_app_ids=off, ceiling=1,
    ) == (["vr-shared"], True)
