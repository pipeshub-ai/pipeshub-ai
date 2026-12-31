"""``AccessCheck.all_records_by_vrid`` on real stores: every copy of a content the asking reader may read, and nothing else.

One content (one virtualRecordId) is held by many records, each reached by a different route:
  r1  connector A, granted to U directly;
  r2  connector A, granted to V only (another reader's grant);
  r3  connector B, granted to U through a group;
  r4  connector OFF, turned off by an admin with its records hidden while off, granted to U;
  r6  connector DEL, being deleted, granted to U;
  r8  connector IDLE, inactive but set to keep its records served while off, granted to U;
  r5  a connector whose App is gone (deleted), granted to U;
  r7  connector A, granted to U, deleted;
  r9  connector A, granted to U, a placeholder;
  rx  the same content in another organization, granted there (and to U, where a store can hold such an edge).
U must get exactly (r1, r3, r8), V exactly (r2,). The list has the keys of ``records_by_vrid`` and starts with the record it
cites. A check that cannot read the store raises; it never answers an empty "no access". Neo4j, ArangoDB and PostgreSQL.
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from typing import TYPE_CHECKING, Any

import pytest

from app.services.graph_db.interface.graph_db_provider import (
    PermissionVerificationUnavailableError,
)
from tests.integration.graph_permissions.fixture_graph import (
    DRIVE,
    TS,
    _node,
    app,
    perm,
    rec,
    user_app,
)
from tests.integration.graph_permissions.loaders import EDGE_TARGETS, NODE_TARGETS
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
    connect_postgres,
    write_org,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

ARANGO_DB = "all_records_by_vrid_it"
logger = logging.getLogger("all-records-by-vrid-it")
VRID = "vr-copies"
A, B, OFF, DEL, IDLE, GONE = "app-a", "app-b", "app-off", "app-del", "app-idle", "app-gone"
U_SEES = ("r1", "r3", "r8")
V_SEES = ("r2",)


class _Store:
    def __init__(self, graph: IGraphDBProvider, org: str, other: str, other_graph: IGraphDBProvider, kind: str) -> None:
        self.graph, self.org, self.other, self.other_graph, self.kind = graph, org, other, other_graph, kind
        run = uuid.uuid4().hex[:8]
        self.sid: Callable[[str], str] = lambda i: f"{i}-{run}"

    def raw(self) -> Any:  # noqa: ANN401
        """The provider itself, under PostgreSQL's per-org wrapper."""
        return getattr(self.graph, "_p", self.graph)


@pytest.fixture(params=["neo4j", "arango", "postgres"])
async def store(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Store]:
    async with contextlib.AsyncExitStack() as stack:
        if request.param == "postgres":
            from tests.integration.graph_db.postgres.pg_support import OrgBound, new_org

            graph, _db, org = await stack.enter_async_context(connect_postgres(logger))
            other = new_org()
            yield _Store(graph, org, other, OrgBound(graph._p, other), "postgres")
            return
        try:
            graph = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j" else connect_arango(logger, ARANGO_DB))
        except Exception as exc:
            backend_unavailable(request.param, exc)
        stack.push_async_callback(graph.disconnect)
        org = f"org-arv-{uuid.uuid4().hex[:8]}"
        yield _Store(graph, org, f"{org}-x", graph, request.param)


def _with(node: dict, **props: Any) -> dict:  # noqa: ANN401
    return {**node, "props": {**node["props"], **props}}


def _world() -> tuple[list[dict], list[dict]]:
    nodes = [
        _node("User", "u", email="u@example.com", fullName="U", userId="u-uid"),
        _node("User", "v", email="v@example.com", fullName="V", userId="v-uid"),
        _node("Group", "gu", name="GU"),
        app(A, "Drive A", connector=DRIVE, app_group="G"),
        app(B, "Drive B", connector=DRIVE, app_group="G"),
        _with(app(OFF, "Drive off", connector=DRIVE, app_group="G"), isActive=False, recordsWhenOff="hide", adminOffAt=TS),
        _with(app(DEL, "Drive deleting", connector=DRIVE, app_group="G"), status="DELETING"),
        # Off is not hidden by itself: a connector serves its records while off unless it says to hide them.
        _with(app(IDLE, "Drive idle", connector=DRIVE, app_group="G"), isActive=False, recordsWhenOff="keep"),
    ]
    done = {"virtualRecordId": VRID, "indexingStatus": "COMPLETED"}
    nodes += [
        rec("r1", "r1", connector_id=A, **done), rec("r2", "r2", connector_id=A, **done),
        rec("r3", "r3", connector_id=B, **done), rec("r4", "r4", connector_id=OFF, **done),
        rec("r5", "r5", connector_id=GONE, **done), rec("r6", "r6", connector_id=DEL, **done),
        rec("r8", "r8", connector_id=IDLE, **done), rec("r7", "r7", connector_id=A, isDeleted=True, **done),
        rec("r9", "r9", connector_id=A, isPlaceholder=True, **done),
    ]
    edges = [user_app(user, a) for user in ("u", "v") for a in (A, B, OFF, DEL, IDLE)]
    edges += [
        perm("u", "r1"), perm("v", "r2"), perm("u", "gu"), perm("gu", "r3", grant_type="GROUP"),
        perm("u", "r4"), perm("u", "r5"), perm("u", "r6"), perm("u", "r8"), perm("u", "r7"), perm("u", "r9"),
    ]
    return nodes, edges


def _other_world() -> tuple[list[dict], list[dict]]:
    """The same content in another organization: its own connector, its own reader, granted to everyone there."""
    nodes = [
        _node("User", "w", email="w@example.com", fullName="W", userId="w-uid"),
        app("app-x", "Drive X", connector=DRIVE, app_group="G"),
        rec("rx", "rx", connector_id="app-x", virtualRecordId=VRID, indexingStatus="COMPLETED"),
    ]
    return nodes, [user_app("w", "app-x"), perm("w", "rx")]


async def _load(graph: IGraphDBProvider, nodes: list[dict], edges: list[dict], sid: Callable[[str], str], org: str) -> None:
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


async def _seeded(s: _Store) -> None:
    await _load(s.graph, *_world(), s.sid, s.org)
    await _load(s.other_graph, *_other_world(), s.sid, s.other)
    if s.kind != "postgres":
        # A grant that crosses organizations: on PostgreSQL an org's rows cannot reach another's, so there is no such edge to write.
        assert await s.graph.batch_create_edges([{
            "from_id": s.sid("u"), "from_collection": NODE_TARGETS["User"], "to_id": s.sid("rx"),
            "to_collection": NODE_TARGETS["Record"], **perm("u", "rx")["props"],
        }], collection=EDGE_TARGETS["PERMISSION"])


async def _copies(s: _Store, reader: str, **kwargs: Any) -> tuple[tuple[str, ...], str | None]:  # noqa: ANN401
    check = await s.graph.check_access(s.sid(reader), s.org, virtual_record_ids=[VRID], indexed_only=True, **kwargs)
    assert set(check.all_records_by_vrid) == set(check.records_by_vrid), check
    for vrid, ids in check.all_records_by_vrid.items():
        assert ids == tuple(sorted(ids)) and ids[0] == check.records_by_vrid[vrid], check
    return tuple(i.rsplit("-", 1)[0] for i in check.all_records_by_vrid.get(VRID, ())), check.records_by_vrid.get(VRID)


async def test_each_reader_gets_only_the_copies_they_may_read(store: _Store) -> None:
    await _seeded(store)
    got_u, cited_u = await _copies(store, "u")
    got_v, cited_v = await _copies(store, "v")
    assert got_u == U_SEES, f"{store.kind}: U's copies {got_u}"
    assert got_v == V_SEES, f"{store.kind}: V's copies {got_v}"
    assert cited_u == store.sid("r1") and cited_v == store.sid("r2")


async def test_another_organization_s_copy_never_appears(store: _Store) -> None:
    await _seeded(store)
    for reader in ("u", "v", "w"):
        got, _ = await _copies(store, reader)
        assert "rx" not in got, f"{store.kind}: {reader} got the other org's copy"
    other = await store.other_graph.check_access(store.sid("w"), store.other, virtual_record_ids=[VRID], indexed_only=True)
    assert other.all_records_by_vrid == {VRID: (store.sid("rx"),)}, other


async def test_a_hidden_off_deleting_gone_deleted_or_placeholder_copy_never_appears(store: _Store) -> None:
    await _seeded(store)
    got, _ = await _copies(store, "u")
    assert not {"r4", "r5", "r6", "r7", "r9"} & set(got), f"{store.kind}: {got}"


async def test_the_connector_scope_narrows_the_list(store: _Store) -> None:
    await _seeded(store)
    assert (await _copies(store, "u", connector_ids=frozenset({store.sid(B)})))[0] == ("r3",)
    assert (await _copies(store, "u", connector_ids=frozenset()))[0] == ()


async def test_a_store_that_cannot_answer_raises_and_never_reads_as_no_access(
    store: _Store, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seeded(store)

    async def down(*_a: Any, **_k: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        raise ConnectionError("graph unreachable")

    monkeypatch.setattr(store.raw(), "_kh_v3_accessible_rows", down)
    with pytest.raises(PermissionVerificationUnavailableError):
        await store.graph.check_access(store.sid("u"), store.org, virtual_record_ids=[VRID], indexed_only=True)
