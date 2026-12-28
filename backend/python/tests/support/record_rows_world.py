"""A graph that answers record rows' reads from the permission oracle, the rows the oracle expects, and hidden crowds.

``RowsGraph`` is what the rows unit tests run on: ``check_access`` is the interface's own body
(``IGraphDBProvider.check_access``), fed by a ``_kh_v3_accessible_rows`` that answers from the oracle
(``tests/permissions/oracle.py``), so the filters ``check_access`` applies (indexed only, connectors, placeholders) are the
product's, not a copy. The listing enumerates as the stores do (``RowsGraph._enumerated``): grant seeds and the App, an
inheritance walk below them, the declared arm, and every record of an app that opens everything, so it misses what theirs
would miss; it also names every record of a gated connector the viewer cannot open, which the rows must drop. Projection reads
answer every record, unchecked, as a store does. A node check also admits every asked
placeholder (a store admits a stub the walk reaches), which the rows must drop.

``expected`` is the oracle's answer: per document, the smallest copy the viewer may open that is indexed and in scope.
``with_crowd`` adds records the viewer cannot open under containers the viewer is granted: copies of readable documents
with smaller ids, values before, among and after the readable ones in every sort, and values of their own.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import zlib
from typing import TYPE_CHECKING, Any

from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.services.graph_db.interface.graph_db_provider import (
    RECORD_KEY_FIELDS,
    IGraphDBProvider,
    record_projection,
)
from app.utils.store_deadline import store_timeout
from tests.permissions.graph import Graph, Namespace, compile_world
from tests.permissions.model import Node, Parent, World, opens_every_record
from tests.permissions.oracle import (
    HIERARCHY,
    MAX_HOPS,
    SEARCHABLE,
    Store,
    _is_rgl_of,
    from_app,
    verdict,
    viewer,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

MIMES = ("application/pdf", "text/plain", "application/msword")
HIDDEN_MIME = "application/x-zq-hidden"
DAY_MS = 86_400_000
BASE_MS = 1_764_547_200_000  # 2025-12-01 UTC
CROWD_TAG = "zq"


def _h(text: str) -> int:
    return zlib.crc32(text.encode())


def enrich_record(props: dict[str, Any]) -> dict[str, Any]:
    """A record's content fields, derived from its id so every layer stores the same ones."""
    rid = str(props["id"])
    local = rid.split("-", 1)[-1]  # the world-local id: a world loaded under another prefix gets the same fields
    h = _h(local)
    crowd = CROWD_TAG in rid
    return {
        **props,
        "mimeType": HIDDEN_MIME if crowd and h % 2 else MIMES[h % len(MIMES)],
        # a crowd record lands anywhere in a wider span: before, among and after the readable ones
        "sourceLastModifiedTimestamp": BASE_MS + (h % (400 if crowd else 120) - (140 if crowd else 0)) * DAY_MS,
        "sourceCreatedAtTimestamp": BASE_MS - (h % 300) * DAY_MS,
        # DRIVE keeps its links; ONEDRIVE's spell folders, so a row gives the record's page
        "connectorName": "DRIVE" if h % 3 else "ONEDRIVE",
        "webUrl": f"https://source.example.test/{local}",
        "sizeInBytes": h % 10_000,
    }


def enrich(graph: Graph) -> Graph:
    return {
        "nodes": [{**n, "props": enrich_record(n["props"])} if n["kind"] == "Record" else n for n in graph["nodes"]],
        "edges": graph["edges"],
    }


class RowsGraph:
    """The reads of the rows engine, answered by the oracle over ``world``. ``faults``: methods that raise (an outage);
    ``delay``: seconds every read waits."""

    check_access = IGraphDBProvider.check_access
    record_rows_max = 25_000
    copies_indexed_only = True  # False: a copies read that also names copies not indexed

    def __init__(self, world: World, prefix: str = "w", *, faults: Iterable[str] = (), delay: float = 0.0,
                 listing_scoped: bool = True) -> None:
        self.ns = Namespace(prefix)
        self.graph = enrich(compile_world(world, prefix))
        self.store = Store(self.graph)
        self.logger = logging.getLogger("record-rows.standin")
        self.faults = frozenset(faults)
        self.delay = delay
        self.revoked: set[str] = set()  # records a revocation took away since the world was built
        self.listing_scoped = listing_scoped  # False: a listing that names records outside the asked connectors
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.records = {n["id"]: dict(n["props"]) for n in self.graph["nodes"] if n["kind"] == "Record"}
        self.apps = {n["id"]: dict(n["props"]) for n in self.graph["nodes"] if n["kind"] == "App"}

    async def _enter(self, name: str, **kw: Any) -> None:  # noqa: ANN401
        self.calls.append((name, {**kw, "store_limit": store_timeout(None)}))  # the server-side limit this read would carry
        if self.delay:
            await asyncio.sleep(self.delay)
        if name in self.faults:
            raise PermissionVerificationUnavailableError() if name == "check_access_rows" else ConnectionError(name)

    def _viewer(self, user_key: str, org_id: str) -> Any:  # noqa: ANN401
        return viewer(self.store, user_key, org_id)

    def _row(self, rid: str) -> dict[str, Any]:
        p = self.records[rid]
        return {"id": rid, "name": p.get("recordName"), "vrid": p.get("virtualRecordId"), "connectorId": p.get("connectorId"),
                "indexingStatus": p.get("indexingStatus"), "hasIndexedCopy": p.get("hasIndexedCopy"),
                "isPlaceholder": p.get("isPlaceholder")}

    async def _kh_v3_accessible_rows(self, user_key: str, org_id: str, node_ids: list[str], virtual_record_ids: list[str], *,
                                     access: dict[str, Any] | None, transaction: str | None, timeout: float | None = None,
                                     ) -> list[dict[str, Any]]:
        await self._enter("check_access_rows", nodes=len(node_ids), vrids=len(virtual_record_ids), access=access, timeout=timeout)
        v = self._viewer(user_key, org_id)
        out: dict[str, dict[str, Any]] = {}
        for rid in node_ids:
            if rid in self.records and (self.records[rid].get("isPlaceholder") and not self.records[rid].get("isDeleted")
                                        or verdict(self.store, v, rid).admitted):
                out[rid] = self._row(rid)
        if virtual_record_ids:
            wanted = set(virtual_record_ids)
            for rid, p in self.records.items():
                if p.get("virtualRecordId") in wanted and verdict(self.store, v, rid).admitted:
                    out[rid] = self._row(rid)
        return [row for rid, row in out.items() if rid not in self.revoked]

    async def get_user_by_user_id(self, user_id: str, *, raise_on_error: bool = False, org_id: str | None = None) -> dict | None:
        await self._enter("get_user_by_user_id", user_id=user_id, org_id=org_id)
        node = self.store.by_id.get(user_id)
        if node is None or node["kind"] != "User":
            return None
        return {"_key": user_id, "id": user_id, **node["props"]}

    async def get_knowledge_hub_access_v3(self, user_key: str, org_id: str, *, transaction: str | None = None,
                                          timeout: float | None = None) -> dict[str, Any]:
        await self._enter("get_knowledge_hub_access_v3", user_key=user_key, org_id=org_id, timeout=timeout)
        return {"standin_access_for": user_key}

    def readable(self, user_key: str, org_id: str) -> set[str]:
        v = self._viewer(user_key, org_id)
        return {rid for rid in self.records if verdict(self.store, v, rid).admitted}

    def _enumerated(self, user_id: str, org_id: str) -> set[str]:
        """The records the stores' listing reaches, arm by arm (``_get_virtual_ids_for_connector``), so a missing arm shows as a
        document the oracle admits and the rows leave out: of an app that opens everything (APP_LEVEL, or a Collection, read here
        as a real install's collection edges give it), its records; of any other gated app, the records an inheritance walk up to
        ``MAX_HOPS`` reaches from the app and the user's grants in it, and the members of the groups under a declaration the user
        is granted or reaches from the app (the declared arm). Plus an upload in no app the oracle admits, which the stores leave
        out and the rows drop on their own (an unscoped request reads every app of the org)."""
        s, v = self.store, self._viewer(user_id, org_id)
        out: set[str] = set()
        for app in v.apps:
            if s.kind(app) != "App":
                continue
            ap = s.p(app)
            own = {rid for rid, p in self.records.items() if p.get("connectorId") == app}
            if opens_every_record(ap.get("permissionModel"), ap.get("accessLimit"), ap.get("type")):
                out |= own
                continue
            seen = {app} | {g for g in v.granted if s.p(g).get("connectorId") == app}
            frontier = set(seen)
            for _ in range(MAX_HOPS):
                frontier = {e["from"] for n in frontier for e in s.inc[("INHERIT_PERMISSIONS", n)]} - seen
                seen |= frontier
            scope = {n["id"] for n in s.nodes if _is_rgl_of(s, n["id"], app) and not s.p(n["id"]).get("isDeleted")
                     and (n["id"] in v.granted or from_app(s, v, n["id"], app, False))}
            frontier = set(scope)
            for _ in range(MAX_HOPS):
                frontier = {e["to"] for g in frontier for e in s.out[("NODE_RELATION", g)]
                            if e["props"].get("relationshipType") in HIERARCHY and s.kind(e["to"]) == "RecordGroup"
                            and not s.p(e["to"]).get("isDeleted")} - scope
                scope |= frontier
            members = {e["from"] for g in scope for e in s.inc[("BELONGS_TO", g)]}
            out |= own & (seen | members)
        unattached = {rid for rid, p in self.records.items() if s.kind(p.get("connectorId")) != "App"}
        return out | (unattached & self.readable(user_id, org_id))

    def _listed(self, user_id: str, org_id: str, filters: dict | None, exclude_app_ids: frozenset[str]) -> dict[str, list[str]]:
        scope = {*((filters or {}).get("apps") or ()), *((filters or {}).get("kb") or ())}
        # Wider than the arms on purpose, by records the viewer cannot open only: the rows must drop those, and a readable
        # record no arm reaches stays out, as on a store.
        gated = self._viewer(user_id, org_id).apps
        readable = self.readable(user_id, org_id)
        unreadable = {rid for rid, p in self.records.items() if p.get("connectorId") in gated and rid not in readable}
        named = sorted(self._enumerated(user_id, org_id) | unreadable)
        out: dict[str, list[str]] = {}
        for rid in named:
            p = self.records[rid]
            if p.get("isDeleted") or p.get("orgId") != org_id or p.get("connectorId") in exclude_app_ids:
                continue
            if scope and self.listing_scoped and p.get("connectorId") not in scope:
                continue
            out.setdefault(str(p["virtualRecordId"]), []).append(rid)
        return out

    async def get_accessible_virtual_record_ids(self, user_id: str, org_id: str, filters: dict | None = None,
                                                time_range: dict | None = None, *, raise_on_error: bool = False,
                                                exclude_app_ids: frozenset[str] = frozenset(), **_: object) -> dict[str, str]:
        await self._enter("get_accessible_virtual_record_ids", filters=filters, exclude_app_ids=exclude_app_ids,
                          raise_on_error=raise_on_error)
        return {v: rids[0] for v, rids in self._listed(user_id, org_id, filters, exclude_app_ids).items()}

    async def get_accessible_virtual_record_copies(self, user_id: str, org_id: str, filters: dict | None = None,
                                                   time_range: dict | None = None, *,
                                                   exclude_app_ids: frozenset[str] = frozenset()) -> dict[str, tuple[str, ...]]:
        await self._enter("get_accessible_virtual_record_copies", filters=filters, exclude_app_ids=exclude_app_ids)
        return {v: tuple(rids) for v, rids in self._listed(user_id, org_id, filters, exclude_app_ids).items()}

    async def record_filter_readable(self, user_id: str, org_id: str, *, connector_ids: list[str], filters: dict | None,
                                     time_range: dict | None, exclude_app_ids: frozenset[str] = frozenset(),
                                     ceiling: int) -> tuple[list[str], bool]:
        await self._enter("record_filter_readable", connector_ids=list(connector_ids), exclude_app_ids=exclude_app_ids,
                          ceiling=ceiling)
        if not connector_ids:
            return [], True
        found = sorted(self._listed(user_id, org_id, {"apps": list(connector_ids)}, exclude_app_ids))
        return (found, True) if len(found) <= ceiling else ([], False)

    async def get_vrid_copies(self, org_id: str, vrids: list[str], *, metadata_filters: dict | None, time_range: dict | None,
                              after: tuple[str, str] | None, limit: int) -> list[tuple[str, str, str, str]]:
        await self._enter("get_vrid_copies", n=len(vrids), after=after, limit=limit)
        wanted = set(vrids)
        rows = sorted((str(p["virtualRecordId"]), rid) for rid, p in self.records.items()
                      if p.get("virtualRecordId") in wanted and p.get("orgId") == org_id and not p.get("isDeleted")
                      and not p.get("isPlaceholder")
                      and (not self.copies_indexed_only or p.get("indexingStatus") in SEARCHABLE or p.get("hasIndexedCopy")))
        rows = [r for r in rows if after is None or r > after][:limit]
        return [(rid, v, str(self.records[rid].get("connectorId")), str(self.records[rid].get("origin") or "")) for v, rid in rows]

    async def get_records_by_record_ids(self, record_ids: list[str], org_id: str, *_: object, raise_on_error: bool = False,
                                        fields: list[str] | None = None, timeout: float | None = None,
                                        **__: object) -> list[dict[str, Any]]:
        await self._enter("get_records_by_record_ids", n=len(record_ids), raise_on_error=raise_on_error, fields=fields,
                          timeout=timeout)
        wanted = None if fields is None else {*record_projection(fields), *RECORD_KEY_FIELDS}
        return [{k: v for k, v in {"_key": r, **self.records[r]}.items() if wanted is None or k in wanted} for r in record_ids
                if r in self.records and self.records[r].get("orgId") == org_id and not self.records[r].get("isDeleted")]

    async def get_document(self, document_key: str, collection: str, *_: object, **__: object) -> dict[str, Any] | None:
        await self._enter("get_document", key=document_key, collection=collection)
        app = self.apps.get(document_key) if collection == "apps" else None
        return None if app is None else {"_key": document_key, **app}

    async def get_org_apps(self, org_id: str, *, active_only: bool = True, app_type: str | None = None,
                           raise_on_error: bool = False, app_ids: list[str] | None = None) -> list[dict]:
        await self._enter("get_org_apps", app_type=app_type, app_ids=app_ids)
        return [{"_key": i, **p} for i, p in self.apps.items() if p.get("orgId") == org_id
                and (app_type is None or p.get("type") == app_type) and (app_ids is None or i in app_ids)]


def expected(graph: Graph, user_key: str, org_id: str, *, scope: frozenset[str] | None = None,
             excluded: frozenset[str] = frozenset()) -> dict[str, dict[str, Any]]:
    """Per virtual record id, the record the oracle cites: the smallest one the viewer may open that is indexed, in
    ``scope`` (connector or collection ids) and not in ``excluded``."""
    store = Store(graph)
    v = viewer(store, user_key, org_id)
    out: dict[str, dict[str, Any]] = {}
    for n in sorted(graph["nodes"], key=lambda n: n["id"]):
        p = n["props"]
        if n["kind"] != "Record" or not (p.get("indexingStatus") in SEARCHABLE or p.get("hasIndexedCopy")):
            continue
        if p.get("connectorId") in excluded or (scope is not None and p.get("connectorId") not in scope):
            continue
        if verdict(store, v, n["id"]).admitted:
            out.setdefault(str(p["virtualRecordId"]), {"_key": n["id"], **p})
    return out


def with_crowd(world: World, user: str, size: int, prefix: str = "w") -> World:
    """``world`` plus up to ``size`` records ``user`` cannot open, placed under the containers ``user`` can open and
    under every app: every third one a smaller-id copy of a readable document. Records the oracle
    would let ``user`` open are left out, so the twin differs from ``world`` only by what ``user`` cannot see."""
    ns = Namespace(prefix)
    graph = compile_world(world, prefix)
    store = Store(graph)
    v = viewer(store, ns.id(user), ns.org)
    containers = sorted(
        n.id for n in world.nodes
        if (n.kind == "group" and not n.deleted and verdict(store, v, ns.id(n.id)).admitted)
        or n.kind == "app"  # gated or not: an open app admits all it holds, so a world may have no hidden place inside the viewer's reach
    )
    readable_docs = sorted({str(n.vrid or f"v-{n.id}") for n in world.nodes if n.kind == "record"
                            and verdict(store, v, ns.id(n.id)).admitted})
    if not containers:
        return world
    connector_of = {n.id: (n.id if n.kind == "app" else n.connector) for n in world.nodes}
    crowd: list[Node] = []
    for i in range(size):
        c = containers[i % len(containers)]
        # "0..." sorts before every generated id, "zz..." after (a key ArangoDB takes): the listing meets a hidden copy before and after the readable one
        rid = f"{'0' if i % 2 else 'zz'}{CROWD_TAG}{i}"
        vrid = readable_docs[i % len(readable_docs)] if readable_docs and i % 3 == 0 else None
        crowd.append(Node(rid, "record", connector_of[c], "RESTRICTED", parents=(Parent(c),),
                          belongs=(c,) if c != connector_of[c] else (), vrid=vrid))
    twin = dataclasses.replace(world, nodes=(*world.nodes, *crowd))
    tgraph = compile_world(twin, prefix)
    tstore = Store(tgraph)
    tv = viewer(tstore, ns.id(user), ns.org)
    hidden = {n.id for n in crowd if not verdict(tstore, tv, ns.id(n.id)).admitted}
    return dataclasses.replace(world, nodes=(*world.nodes, *(n for n in crowd if n.id in hidden)))


def answer_view(answer: Mapping[str, Any]) -> dict[str, Any]:
    """An answer without its clock."""
    return {k: v for k, v in answer.items() if k != "asOf"}
