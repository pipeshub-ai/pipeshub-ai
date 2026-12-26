"""Record rows' time depends on what the viewer can read only.

One viewer, one Drive connector, one record group the viewer is granted, and ``READABLE`` records the viewer can open under it
(their file node, the group's PARENT_CHILD edge and an inheritance edge). A crowd world adds ``HIDDEN`` records in the same
group that the viewer cannot open, in one of two shapes:

- ``inherit_only``: an inheritance edge to the group but no hierarchy edge and no file node. The search walk follows the
  inheritance edge; the access check walks the hierarchy and refuses them.
- ``restricted``: under the group (hierarchy edge, file node) with no inheritance edge and no grant of their own.
- ``inherit_restricted``: both edges, but a RESTRICTED access rule, which stops inheritance at the record.

The answer must be the same in both worlds, and the crowd world's median time within ``RATIO`` of the base world's
(runs interleaved, so host load hits both alike).
"""
from __future__ import annotations

import os
import statistics
import time
import uuid
from typing import Any

import pytest

from app.config.constants.arangodb import CollectionNames as C
from app.core.org_context import for_org
from app.modules.record_rows.engine import RowsRequest, compute_rows
from app.modules.record_rows.ext import NO_ROWS_EXT

READABLE = int(os.environ.get("RECORD_ROWS_HIDDEN_READABLE") or 1_000)
HIDDEN = int(os.environ.get("RECORD_ROWS_HIDDEN_N") or 100_000)
RATIO = 2.0
RUNS = 3
CHUNK = 2_000
BASE_MS = 1_764_547_200_000


def _e(frm: tuple[str, str], to: tuple[str, str], **kw: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"from_collection": frm[0], "from_id": frm[1], "to_collection": to[0], "to_id": to[1], "createdAtTimestamp": 1, **kw}


def _record(rid: str, org: str, app: str, rule: str | None = None) -> dict[str, Any]:
    return {**({"accessRule": rule} if rule else {}), "id": rid, "orgId": org, "recordName": rid, "externalRecordId": rid, "recordType": "FILE", "origin": "CONNECTOR",
            "connectorName": "DRIVE", "connectorId": app, "virtualRecordId": "v" + rid, "isDeleted": False,
            "mimeType": "text/plain", "indexingStatus": "COMPLETED", "version": 1, "sizeInBytes": 10, "createdAtTimestamp": 1,
            "updatedAtTimestamp": 1, "sourceLastModifiedTimestamp": BASE_MS, "sourceCreatedAtTimestamp": BASE_MS}


async def _records(p: Any, org: str, app: str, grp: str, ids: list[str], *, inherit: bool, hierarchy: bool,  # noqa: ANN401
                   rule: str | None = None) -> None:
    for i in range(0, len(ids), CHUNK):
        chunk = ids[i:i + CHUNK]
        await p.batch_upsert_nodes([_record(r, org, app, rule) for r in chunk], C.RECORDS.value)
        await p.batch_create_edges([_e((C.RECORDS.value, r), (C.APPS.value, app)) for r in chunk], C.BELONGS_TO.value)
        await p.batch_create_edges([_e((C.RECORDS.value, r), (C.RECORD_GROUPS.value, grp)) for r in chunk], C.BELONGS_TO.value)
        if inherit:
            await p.batch_create_edges([_e((C.RECORDS.value, r), (C.RECORD_GROUPS.value, grp)) for r in chunk],
                                       C.INHERIT_PERMISSIONS.value)
        if hierarchy:
            await p.batch_upsert_nodes([{"id": "f" + r, "name": r, "isFile": True} for r in chunk], C.FILES.value)
            await p.batch_create_edges([_e((C.RECORDS.value, r), (C.FILES.value, "f" + r)) for r in chunk], C.IS_OF_TYPE.value)
            await p.batch_create_edges([_e((C.RECORD_GROUPS.value, grp), (C.RECORDS.value, r), relationshipType="PARENT_CHILD")
                                        for r in chunk], C.NODE_RELATIONS.value)


_NEO4J_CLONE = """
MATCH (r0:Record {id: $template})
UNWIND $ids AS nid
CREATE (x:Record) SET x = r0 {.*, id: nid, virtualRecordId: 'v' + nid, externalRecordId: nid, recordName: nid}, x.accessRule = $rule
WITH r0, x
CALL (r0, x) { MATCH (r0)-[e:BELONGS_TO]->(n) CREATE (x)-[c:BELONGS_TO]->(n) SET c = properties(e) }
CALL (r0, x) { WITH r0, x WHERE $inherit MATCH (r0)-[e:INHERIT_PERMISSIONS]->(n) CREATE (x)-[c:INHERIT_PERMISSIONS]->(n) SET c = properties(e) }
CALL (r0, x) { WITH r0, x WHERE $hierarchy MATCH (n)-[e:NODE_RELATION]->(r0) CREATE (n)-[c:NODE_RELATION]->(x) SET c = properties(e) }
"""
_ARANGO_CLONE = """
LET r0 = DOCUMENT(CONCAT(@records, '/', @template))
FOR k IN @ids
  INSERT MERGE(UNSET(r0, '_key', '_id', '_rev'), {_key: k, virtualRecordId: CONCAT('v', k), externalRecordId: k, recordName: k},
               @rule == null ? {} : {accessRule: @rule}) INTO @@records
"""
_ARANGO_EDGES = """
FOR k IN @ids
  FOR e IN @@edges FILTER e.@end == CONCAT(@records, '/', @template)
    INSERT MERGE(UNSET(e, '_key', '_id', '_rev'), {@end: CONCAT(@records, '/', k)}) INTO @@edges
"""


async def _hidden(p: Any, org: str, app: str, grp: str, template: str, ids: list[str], shape: str) -> None:  # noqa: ANN401
    """``ids`` as copies of the readable record ``template`` (the provider wrote it, so every stored field is the product's), with its
    app and group membership and only the edge ``shape`` keeps: the inheritance edge (``inherit_only``) or the group's hierarchy edge
    (``restricted``). Written in bulk on Neo4j and ArangoDB, where the provider's edge writes take minutes per thousand; through the
    provider on PostgreSQL, whose writes also feed its projection."""
    inherit, hierarchy = shape in ("inherit_only", "inherit_restricted"), shape in ("restricted", "inherit_restricted")
    rule = "RESTRICTED" if shape == "inherit_restricted" else None
    big = 10_000
    if hasattr(p, "client") and hasattr(p.client, "execute_query"):
        small = 2_000      # 10,000 copies with their edges reach the server's limit of one transaction's memory
        for i in range(0, len(ids), small):
            await p.client.execute_query(_NEO4J_CLONE, parameters={"template": template, "ids": ids[i:i + small], "inherit": inherit,
                                                                   "hierarchy": hierarchy, "rule": rule})
        return
    if hasattr(p, "http_client"):
        records = C.RECORDS.value
        edges = [(C.BELONGS_TO.value, "_from"), *([(C.INHERIT_PERMISSIONS.value, "_from")] if inherit else []),
                 *([(C.NODE_RELATIONS.value, "_to")] if hierarchy else [])]
        for i in range(0, len(ids), big):
            chunk = ids[i:i + big]
            await p.http_client.execute_aql(_ARANGO_CLONE, {"records": records, "@records": records, "template": template, "ids": chunk,
                                                              "rule": rule})
            for coll, end in edges:
                await p.http_client.execute_aql(_ARANGO_EDGES, {"@edges": coll, "end": end, "records": records, "template": template,
                                                                 "ids": chunk})
        return
    await _records(p, org, app, grp, ids, inherit=inherit, hierarchy=hierarchy, rule=rule)


def _identity() -> dict[str, str]:
    """A world's org and key prefix, known before anything of it is written so that its cleanup can be registered first."""
    pre = f"h{uuid.uuid4().hex[:6]}-"
    return {"org": uuid.uuid4().hex[:24], "pre": pre, "uid": pre + "u-m"}


async def world(p: Any, w: dict[str, str], shape: str | None) -> None:  # noqa: ANN401
    """Write the world ``w`` names, in its own org: ``READABLE`` readable records, plus ``HIDDEN`` of ``shape`` (None: none)."""
    org, pre, uid = w["org"], w["pre"], w["uid"]
    user, app, grp = pre + "u", pre + "app", pre + "g"
    with for_org(org, job="rows_hidden_volume"):
        await p.batch_upsert_nodes([{"id": org, "name": "Acme", "accountType": "individual", "isActive": True}], C.ORGS.value)
        await p.batch_upsert_nodes([{"id": user, "userId": uid, "orgId": org, "email": f"{user}@example.com", "fullName": user,
                                     "isActive": True}], C.USERS.value)
        await p.batch_create_edges([_e((C.USERS.value, user), (C.ORGS.value, org), entityType="ORGANIZATION")], C.BELONGS_TO.value)
        await p.batch_upsert_nodes([{"id": app, "orgId": org, "name": "Drive", "type": "DRIVE", "appGroup": "g", "scope": "team",
                                     "isActive": True, "createdBy": uid, "createdAtTimestamp": 1}], C.APPS.value)
        await p.batch_create_edges([_e((C.ORGS.value, org), (C.APPS.value, app))], C.ORG_APP_RELATION.value)
        await p.batch_create_edges([_e((C.USERS.value, user), (C.APPS.value, app), syncState="COMPLETED", lastSyncUpdate=1)],
                                   C.USER_APP_RELATION.value)
        await p.batch_upsert_nodes([{"id": grp, "orgId": org, "groupName": grp, "groupType": "DRIVE", "connectorName": "DRIVE",
                                     "connectorId": app, "createdAtTimestamp": 1}], C.RECORD_GROUPS.value)
        await p.batch_create_edges([_e((C.RECORD_GROUPS.value, grp), (C.APPS.value, app))], C.BELONGS_TO.value)
        await p.batch_create_edges([_e((C.USERS.value, user), (C.RECORD_GROUPS.value, grp), type="USER", role="READER")],
                                   C.PERMISSION.value)
        readable = [f"{pre}r{j:07d}" for j in range(READABLE)]
        await _records(p, org, app, grp, readable, inherit=True, hierarchy=True)
        if shape is not None:
            await _hidden(p, org, app, grp, readable[0], [f"{pre}x{j:07d}" for j in range(HIDDEN)], shape)


async def answer(p: Any, w: dict[str, str]) -> tuple[float, dict[str, Any]]:  # noqa: ANN401
    """Seconds for one default rows answer, and the answer without its clock."""
    with for_org(w["org"], job="rows_hidden_volume"):
        req = RowsRequest.parse({"limit": 20, "groupBy": ["connector"]}, NO_ROWS_EXT)
        started = time.monotonic()
        out = await compute_rows(p, NO_ROWS_EXT, req, org_id=w["org"], user_id=w["uid"], config_service=None,
                                 deadline=time.monotonic() + 600)
        took = time.monotonic() - started
    out.pop("asOf", None)
    return took, out


def _view(out: dict[str, Any]) -> tuple[Any, ...]:
    return out["total"], tuple(g["count"] for g in out["groups"]), len(out["rows"])


async def ready(p: Any) -> None:  # noqa: ANN401
    """The product's schema with every index online: a timing on a store without them measures label scans."""
    await p.ensure_schema()
    if hasattr(p, "client") and hasattr(p.client, "execute_query"):
        await p.client.execute_query("CALL db.awaitIndexes(600)")


# Shapes where the store still reads each unreadable child of a granted container, so the time grows with them: measured, not yet
# within RATIO (ArangoDB's traversal expands every inheritance edge, as PRUNE cannot test the hierarchy edge; PostgreSQL's walk reads each
# hierarchy child and refuses it in SQL; Neo4j with both edges on every child reads them all for the rule). Not strict: a quiet host can pass.
OPEN = {("arango", "inherit_only"), ("arango", "inherit_restricted"), ("neo4j", "inherit_restricted"),
        ("postgres", "inherit_only"), ("postgres", "restricted"), ("postgres", "inherit_restricted")}
OPEN_REASON = "the store still reads each unreadable child here; time grows with them (measured)"


async def _drop(p: Any, w: dict[str, str]) -> None:  # noqa: ANN401
    """Everything of the world, so a run of every shape keeps no 100k-record world the store must hold in memory. On Neo4j and
    ArangoDB the records and their file nodes go in bulk first (the generic org erase walks them a page at a time); then the
    org erase every store implements removes the rest: the org, user, app and group nodes with their edges, and on PostgreSQL
    the whole partition."""
    org = w["org"]
    if hasattr(p, "client") and hasattr(p.client, "execute_query"):
        await p.client.execute_query("MATCH (n:Record {orgId: $org}) OPTIONAL MATCH (n)-[:IS_OF_TYPE]->(f) "
                                     "CALL (n, f) { DETACH DELETE n, f } IN TRANSACTIONS OF 10000 ROWS", parameters={"org": org})
    elif hasattr(p, "http_client"):
        await p.http_client.execute_aql(
            f"FOR r IN {C.RECORDS.value} FILTER r.orgId == @org FOR e IN {C.IS_OF_TYPE.value} FILTER e._from == r._id "
            f"REMOVE PARSE_IDENTIFIER(e._to).key IN {C.FILES.value} OPTIONS {{ignoreErrors: true}}", {"org": org})
        for coll, end in ((C.BELONGS_TO.value, "_from"), (C.INHERIT_PERMISSIONS.value, "_from"), (C.NODE_RELATIONS.value, "_to"),
                          (C.IS_OF_TYPE.value, "_from")):
            await p.http_client.execute_aql(
                f"FOR r IN {C.RECORDS.value} FILTER r.orgId == @org FOR e IN {coll} FILTER e.{end} == r._id REMOVE e IN {coll}",
                {"org": org})
        await p.http_client.execute_aql(f"FOR r IN {C.RECORDS.value} FILTER r.orgId == @org REMOVE r IN {C.RECORDS.value}",
                                        {"org": org})
    with for_org(org, job="rows_hidden_volume"):
        while await p.delete_org_data_page(org, 5_000):
            pass


async def check_hidden_volume(p: Any, store: str, shape: str) -> str:  # noqa: ANN401
    """The crowd world answers as the base world does, within ``RATIO`` of its median time. Returns the numbers, for the log.
    A wrong answer always fails; a time over ``RATIO`` on a shape in ``OPEN`` is an expected failure, on any other a failure."""
    await ready(p)
    worlds: list[dict[str, str]] = []
    try:
        for kind in (None, shape):
            w = _identity()
            worlds.append(w)  # before its first write: a world that fails half-written is dropped too
            await world(p, w, kind)
        base, crowd = worlds
        times: dict[str, list[float]] = {"base": [], "crowd": []}
        views = set()
        await answer(p, base)  # one warm call each, so the plans are cached for both
        await answer(p, crowd)
        for _ in range(RUNS):
            for name, w in (("base", base), ("crowd", crowd)):
                took, out = await answer(p, w)
                times[name].append(took)
                views.add(_view(out))
        b, c = statistics.median(times["base"]), statistics.median(times["crowd"])
        load = os.getloadavg()[0]
        line = (f"{store} {shape}: readable {READABLE}, hidden {HIDDEN}: base median {b:.2f}s {times['base']}, "
                f"crowd median {c:.2f}s {times['crowd']}, ratio {c / b:.2f}, load {load:.1f}")
        print("ROWS_HIDDEN_VOLUME", line, flush=True)
        assert views == {(READABLE, (READABLE,), 20)}, f"{line}: answers {views}"
        if c > RATIO * b:
            if (store, shape) in OPEN:
                pytest.xfail(f"{OPEN_REASON}: {line}")
            raise AssertionError(line)
        return line
    finally:
        for w in worlds:
            await _drop(p, w)
