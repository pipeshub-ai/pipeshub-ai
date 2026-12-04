"""Every access path the gate honours, under both record-filter drivers (LLD 3.8).

``check_access`` is the product's access rule. The reader driver's walk (``record_filter_readable``) must hold every
virtual record id ``check_access`` admits in the search's connectors (a superset is fine: each hit still goes through
``check_access``), or report itself incomplete so the kind driver runs.

Each case adds a second Collection ``kbx`` with three uploads by one author, and exactly one way for the reader to reach
it: a direct permission, a group's, a role's, the org's, a user-app relation, an app-level connector, an access limit,
the reader as the Collection's creator with only a user-app relation left, or none. For each case and each scope (no
scope, the Collection as ``kb``, as ``apps``):

- the kind driver, the reader driver and the model (the base world's records plus the uploads ``check_access`` admits)
  give the same answer, and the reader driver really ran;
- the deleted world (the uploads ``check_access`` does not admit removed) gives the same answer on both drivers;
- the walk holds every virtual record id ``check_access`` admits.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import AccessLimit, Connectors
from app.modules.retrieval.entity_permissions import _person_ref
from app.modules.retrieval.person_roles import edge_types_for
from app.modules.retrieval.record_filter.engine import (
    Engine,
    RecordFilterTooBroad,
    engine_input,
)
from app.modules.retrieval.record_filter.kinds import PeopleKind
from app.services.graph_db.common.record_filter_spec import PeopleSpec
from tests.unit.modules.retrieval.people_oracle import token
from tests.unit.modules.retrieval.people_world import Edge, World, _rec, _user

if TYPE_CHECKING:
    from tests.integration.graph_db.title_store_support import Store

ORG, OTHER = "org-rfap-a", "org-rfap-b"
READER, HOLDER, AUTHOR, OUTSIDER = "u-rfap-reader", "u-rfap-holder", "u-rfap-author", "u-rfap-b"
GROUP, ROLE = "g-rfap-kbgrp", "role-rfap-kb"
UPLOADS = ("rfap-x0", "rfap-x1", "rfap-x2")
_T = 1_700_000_000_000

# Each a single way to reach the Collection. ``none`` must be admitted nowhere; every other one is whatever
# check_access says, and both drivers must say the same.
VARIANTS = ("direct", "none", "group", "role", "uar", "orgperm", "applevel", "access_limit_org", "access_limit_creator",
            "removed_creator")
SCOPES = ("unscoped", "kb", "apps")


def kbx(org: str) -> str:
    return f"kbx-{org}"


def vrid(record_id: str) -> str:
    return f"v-{record_id}"


def base_world() -> World:
    """Four org-wide records and one in the org's Collection, all by the author, all readable by the reader."""
    w = World(orgs=[ORG, OTHER])
    w.users = {READER: _user(READER, ORG, "reader@rfap.test"), HOLDER: _user(HOLDER, ORG, "holder@rfap.test"),
               AUTHOR: _user(AUTHOR, ORG, "author@rfap.test"), OUTSIDER: _user(OUTSIDER, OTHER, "b@rfapb.test")}
    w.grants.append({"kind": "member", "user": READER, "group": GROUP})
    for i in range(4):
        rid = f"rfap-c{i}"
        w.records[rid] = _rec(rid, ORG, "FILE", 1000 + 1000 * i, None)
        w.edges.append(Edge("records", rid, "users", AUTHOR, "AUTHORED_BY"))
        w.grants.append({"kind": "org", "org": ORG, "record": rid})
    w.records["rfap-k0"] = {**_rec("rfap-k0", ORG, "FILE", 2000, None), "collection": True}
    w.edges.append(Edge("records", "rfap-k0", "users", AUTHOR, "AUTHORED_BY"))
    return w


BASE_VRIDS = sorted(vrid(r) for r in ("rfap-c0", "rfap-c1", "rfap-c2", "rfap-c3", "rfap-k0"))


def _edge(src: tuple[str, str], dst: tuple[str, str], **kw: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"from_collection": src[0], "from_id": src[1], "to_collection": dst[0], "to_id": dst[1], **kw}


async def add_kbx(store: Store, variant: str) -> None:
    """Writes Collection (or app-level connector) ``kbx`` with the author's three uploads, and the one path ``variant`` names."""
    org = store.org(ORG)
    p = store.provider
    app_level = variant in ("applevel", "access_limit_org", "access_limit_creator")
    app: dict[str, Any] = {"_key": kbx(org), "name": "Side", "type": "KB", "orgId": org, "appGroup": "Local Storage",
                           "scope": "team", "isActive": True, "createdAtTimestamp": _T}
    if app_level:
        app |= {"name": "Web", "type": "WEB", "appGroup": "Web", "permissionModel": "APP_LEVEL"}
    if variant == "access_limit_org":
        app["accessLimit"] = AccessLimit.ORG.value
    if variant == "access_limit_creator":
        app |= {"accessLimit": AccessLimit.CREATOR.value, "createdBy": token(READER)}
    if variant == "removed_creator":
        app["createdBy"] = token(READER)
    with store.scope(ORG):
        await p.batch_upsert_nodes([app], "apps")
        await p.batch_upsert_nodes([
            {"_key": i, "orgId": org, "recordName": i, "connectorId": kbx(org),
             "recordType": "WEBPAGE" if app_level else "FILE", "origin": "CONNECTOR" if app_level else "UPLOAD",
             "externalRecordId": i, "createdAtTimestamp": _T, "virtualRecordId": vrid(i), "isDeleted": False,
             "indexingStatus": "COMPLETED", "sourceCreatedAtTimestamp": 3000}
            for i in UPLOADS], "records")
        await p.batch_create_edges([_edge(("records", i), ("apps", kbx(org)), createdAtTimestamp=_T) for i in UPLOADS], "belongsTo")
        await p.batch_create_edges([_edge(("organizations", org), ("apps", kbx(org)), createdAtTimestamp=_T)], "orgAppRelation")
        await p.batch_create_entity_relations([
            _edge(("records", i), ("users", AUTHOR), edgeType="AUTHORED_BY", origin="CONNECTOR", createdAtTimestamp=_T)
            for i in UPLOADS])
        uar = _edge(("users", READER), ("apps", kbx(org)), syncState="NOT_STARTED", lastSyncUpdate=_T,
                    createdAtTimestamp=_T, updatedAtTimestamp=_T)
        if variant == "direct":
            await p.batch_create_edges([_edge(("users", READER), ("apps", kbx(org)), type="USER", role="READER")], "permission")
        elif variant == "group":
            await p.batch_create_edges([_edge(("groups", GROUP), ("apps", kbx(org)), type="GROUP", role="READER")], "permission")
        elif variant == "role":
            await p.batch_upsert_nodes([{"_key": ROLE, "orgId": org, "name": "Readers", "connectorId": kbx(org),
                                         "connectorName": Connectors.KNOWLEDGE_BASE.value, "externalRoleId": ROLE,
                                         "createdAtTimestamp": _T}], "roles")
            await p.batch_create_edges([
                _edge(("users", READER), ("roles", ROLE), type="USER", role="READER", createdAtTimestamp=_T)], "permission")
            await p.batch_create_edges([
                _edge(("roles", ROLE), ("apps", kbx(org)), type="ROLE", role="READER", createdAtTimestamp=_T)], "permission")
        elif variant in ("uar", "applevel", "removed_creator"):
            await p.batch_create_edges([uar], "userAppRelation")
        elif variant == "orgperm":
            await p.batch_create_edges([_edge(("organizations", org), ("apps", kbx(org)), type="ORG", role="READER")], "permission")
        elif variant not in ("none", "access_limit_org", "access_limit_creator"):
            raise AssertionError(variant)


async def clear_kbx(store: Store) -> None:
    """ArangoDB keeps nodes the world's clear does not know; the other stores clear by org."""
    if store.kind != "arango":
        return
    from tests.integration.graph_db.title_store_support import EDGE_COLLECTIONS
    org = store.org(ORG)
    handles = [f"apps/{kbx(org)}", f"roles/{ROLE}", *(f"records/{i}" for i in UPLOADS)]
    client = store.provider.http_client
    for coll in EDGE_COLLECTIONS:
        await client.execute_aql(f"FOR e IN {coll} FILTER e._from IN @h OR e._to IN @h REMOVE e IN {coll}", {"h": handles})
    await client.execute_aql("FOR d IN apps FILTER d._key == @k REMOVE d IN apps", {"k": kbx(org)})
    await client.execute_aql("FOR d IN roles FILTER d._key == @k REMOVE d IN roles", {"k": ROLE})
    await client.execute_aql("FOR d IN records FILTER d._key IN @k REMOVE d IN records", {"k": list(UPLOADS)})


def _author_kind() -> PeopleKind:
    return PeopleKind(PeopleSpec.from_ref(_person_ref([("users", AUTHOR)], edge_types_for(["author"]))))


async def _user_key(store: Store) -> str:
    user = await store.provider.get_user_by_user_id(token(READER), raise_on_error=True, org_id=store.org(ORG))
    return str((user or {}).get("_key") or (user or {}).get("id") or "")


def _filters(store: Store, scope: str) -> dict[str, list[str]]:
    return {} if scope == "unscoped" else {scope: [kbx(store.org(ORG))]}


async def _run(store: Store, scope: str, driver: str, monkeypatch: Any) -> tuple[Any, Any]:  # noqa: ANN401
    """The engine's answer for the author's records, and the driver that ran ("no connectors" when the search reads none:
    the engine answers empty without a driver)."""
    monkeypatch.setenv("RECORD_FILTER_DRIVER", driver)
    org = store.org(ORG)
    with store.scope(ORG):
        inp = await engine_input(store.provider, org_id=org, user_key=await _user_key(store), kinds=[_author_kind()],
                                 filters=_filters(store, scope), time_range=None, scopes=(), excluded=frozenset(),
                                 user_id=token(READER))
        engine = Engine(store.provider, inp)
        try:
            answer: Any = ("ok", sorted(await engine.run()))
        except RecordFilterTooBroad:
            answer = ("too_broad",)
        return answer, engine.stats.get("driver") or ("no connectors" if not inp.connectors else "")


async def _admitted(store: Store) -> list[str]:
    """The uploads ``check_access`` admits for the reader."""
    org = store.org(ORG)
    with store.scope(ORG):
        check = await store.provider.check_access(await _user_key(store), org, node_ids=list(UPLOADS), indexed_only=True)
    return sorted(check.node_ids_in_scope)


async def _walk(store: Store, scope: str) -> tuple[list[str], bool]:
    org = store.org(ORG)
    with store.scope(ORG):
        inp = await engine_input(store.provider, org_id=org, user_key=await _user_key(store), kinds=[],
                                 filters=_filters(store, scope), time_range=None, scopes=(), excluded=frozenset(),
                                 user_id=token(READER))
        return await store.provider.record_filter_readable(
            token(READER), org, connector_ids=sorted(inp.connectors), filters=_filters(store, scope), time_range=None,
            exclude_app_ids=frozenset(), ceiling=50_000)


async def check_access_path(store: Store, variant: str, monkeypatch: Any) -> str:  # noqa: ANN401
    """Both drivers equal the model and the deleted world for the Collection reached through ``variant``. Returns what
    check_access admitted, for the log."""
    world = base_world()
    diffs: list[str] = []
    await store.load(world)
    try:
        await add_kbx(store, variant)
        admitted = await _admitted(store)
        assert admitted in ([], sorted(UPLOADS)), f"{store.kind} {variant}: check_access admitted part of a Collection {admitted}"
        if variant == "none":
            assert not admitted, f"{store.kind} none: check_access admitted {admitted} with no path"
        if variant == "direct":
            assert admitted == sorted(UPLOADS), f"{store.kind} direct: check_access admitted {admitted}"
        extra = [vrid(i) for i in admitted]
        full: dict[tuple[str, str], Any] = {}
        for scope in SCOPES:
            model = ("ok", sorted((BASE_VRIDS if scope == "unscoped" else []) + extra))
            for driver in ("kind", "reader"):
                answer, ran = await _run(store, scope, driver, monkeypatch)
                full[(scope, driver)] = answer
                if answer != model:
                    diffs.append(f"{variant} {scope} {driver} (ran {ran}): {answer} != model {model}")
                # A search with no connector to read (the gate keeps the reader out of the app) runs no driver; then the
                # answer must be empty, which the model check above holds it to.
                if driver == "reader" and ran != "reader" and not (ran == "no connectors" and not model[1]):
                    diffs.append(f"{variant} {scope}: the reader driver did not run ({ran})")
            walk, complete = await _walk(store, scope)
            if not complete or not set(extra) <= set(walk):
                diffs.append(f"{variant} {scope}: walk (complete={complete}) misses {sorted(set(extra) - set(walk))}")
    finally:
        await store.clear(world)
        await clear_kbx(store)
    # The deleted world: the uploads check_access does not admit are gone; nothing else changes.
    await store.load(world)
    try:
        if admitted:
            await add_kbx(store, variant)
        for scope in SCOPES:
            for driver in ("kind", "reader"):
                answer, _ = await _run(store, scope, driver, monkeypatch)
                if answer != full[(scope, "kind")]:
                    diffs.append(f"{variant} {scope} deleted world {driver}: {answer} != {full[(scope, 'kind')]}")
    finally:
        await store.clear(world)
        await clear_kbx(store)
    assert not diffs, f"{store.kind}:\n" + "\n".join(diffs)
    return f"{store.kind} {variant}: check_access admitted {len(admitted)} of {len(UPLOADS)}"


__all__ = ["SCOPES", "VARIANTS", "check_access_path"]
