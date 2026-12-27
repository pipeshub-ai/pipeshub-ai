"""The smallest record id wins for content that several accessible records share, on the PostgreSQL graph: for every reader (reaching the
records by different routes, or only some of them), every scope, and for a file held by two Collections in any order; ``check_access``
names the same record. (The same rule is pinned on Neo4j and ArangoDB in tests/integration/graph_db/test_shared_content_record_choice_real_backends.py.)
"""
from __future__ import annotations

import logging
import uuid

import pytest

from app.services.graph_db.postgres.provider import PostgresGraphProvider

from .pg_support import new_org
from .test_kg_derivation import ctx, edge

pytestmark = [pytest.mark.integration, pytest.mark.timeout(120)]
CAN = {"u": {"r0", "r1", "r2"}, "w": {"r0", "r1", "r2"}, "y": {"r2"}, "z": {"r0", "r2"}}
APP_OF = {"r0": "B", "r1": "A", "r2": "A"}


async def test_the_smallest_record_wins_for_every_reader_and_scope(pg_db, monkeypatch) -> None:
    monkeypatch.setenv("PG_KG_READ", "0")
    p, org = PostgresGraphProvider(logging.getLogger("shared-content-pg"), pg_db), new_org()
    run = uuid.uuid4().hex[:6]
    s = lambda k: f"{k}-{run}"  # noqa: E731
    problems = []
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": s(f"app{a}"), "name": f"Drive {a}", "type": "DRIVE", "orgId": org} for a in "AB"], "apps")
        await p.batch_upsert_nodes([{"_key": s(r), "recordName": r, "connectorId": s(f"app{a}"), "orgId": org, "recordType": "FILE", "origin": "CONNECTOR",
                                     "virtualRecordId": f"vr-dup-{run}", "indexingStatus": "COMPLETED", "isDeleted": False} for r, a in APP_OF.items()], "records")
        await p.batch_upsert_nodes([{"_key": s(u), "orgId": org, "email": f"{u}-{run}@example.com", "userId": s(f"{u}-uid")} for u in CAN], "users")
        await p.batch_upsert_nodes([{"_key": s(g), "name": g, "orgId": org} for g in ("ga", "gb")], "groups")
        await p.batch_create_edges([edge(s(u), "users", s(f"app{a}"), "apps", syncState="COMPLETED", lastSyncUpdate=1) for u in CAN for a in "AB"], "userAppRelation")
        perm = lambda f, fc, t, ty="USER": edge(s(f), fc, s(t), "records" if t.startswith("r") else "groups", type=ty, role="READER")  # noqa: E731
        await p.batch_create_edges([
            perm("u", "users", "r1"), perm("u", "users", "ga"), perm("ga", "groups", "r2", "GROUP"), perm("u", "users", "r0"),
            perm("w", "users", "r2"), perm("w", "users", "gb"), perm("gb", "groups", "r1", "GROUP"), perm("w", "users", "r0"),
            perm("y", "users", "r2"), perm("z", "users", "r2"), perm("z", "users", "r0"),
        ], "permission")
        vr = f"vr-dup-{run}"
        for scope in (None, ["A"], ["B"], ["B", "A"], ["A", "B"]):
            for reader, can in CAN.items():
                allowed = {r for r in can if scope is None or APP_OF[r] in scope}
                want = s(min(allowed)) if allowed else None
                filters = None if scope is None else {"apps": [s(f"app{a}") for a in scope]}
                got = (await p.get_accessible_virtual_record_ids(s(f"{reader}-uid"), org, filters)).get(vr)
                chk = (await p.check_access(s(reader), org, virtual_record_ids=[vr], indexed_only=True,
                                            connector_ids=None if scope is None else frozenset(s(f"app{a}") for a in scope))).records_by_vrid.get(vr)
                if got is not None and got.rsplit("-", 1)[0] not in allowed:
                    problems.append(f"OVER-ADMIT {reader} {scope}: {got}")
                if got != want:
                    problems.append(f"map {reader} {scope}: got {got} want {want}")
                if chk != got:
                    problems.append(f"check_access disagrees {reader} {scope}: map {got} check {chk}")
    assert not problems, problems


async def test_a_file_in_two_collections_names_the_smallest_record(pg_db, monkeypatch) -> None:
    monkeypatch.setenv("PG_KG_READ", "0")
    p, org = PostgresGraphProvider(logging.getLogger("shared-content-pg"), pg_db), new_org()
    run = uuid.uuid4().hex[:6]
    s = lambda k: f"{k}-{run}"  # noqa: E731
    recs = {"r9a": ("A", "vr-1"), "r1b": ("B", "vr-1"), "r1a": ("A", "vr-2"), "r9b": ("B", "vr-2")}
    problems = []
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": s(f"kb{a}"), "type": "KB", "name": f"Collection {a}", "orgId": org, "createdBy": s("k"),
                                     "createdAtTimestamp": 1, "updatedAtTimestamp": 2} for a in "AB"], "apps")
        await p.batch_upsert_nodes([{"_key": s(r), "recordName": r, "connectorId": s(f"kb{a}"), "orgId": org, "recordType": "FILE", "origin": "UPLOAD",
                                     "virtualRecordId": f"{v}-{run}", "indexingStatus": "COMPLETED", "isDeleted": False, "createdAtTimestamp": 5}
                                    for r, (a, v) in recs.items()], "records")
        await p.batch_upsert_nodes([{"_key": s("k"), "orgId": org, "email": f"k-{run}@example.com", "userId": s("k-uid"), "isActive": True}], "users")
        await p.batch_create_edges([edge(s("k"), "users", s(f"kb{a}"), "apps", type="USER", role="WRITER") for a in "AB"], "permission")
        await p.batch_create_edges([edge(s(r), "records", s(f"kb{a}"), "apps") for r, (a, _v) in recs.items()], "belongsTo")
        want = {f"vr-1-{run}": s("r1b"), f"vr-2-{run}": s("r1a")}
        for filters in (None, {"kb": [s("kbA"), s("kbB")]}, {"kb": [s("kbB"), s("kbA")]}, {"apps": [s("kbB"), s("kbA")]}):
            got = await p.get_accessible_virtual_record_ids(s("k-uid"), org, filters)
            got = {v: got.get(v) for v in want}
            chk = (await p.check_access(s("k"), org, virtual_record_ids=list(want), indexed_only=True)).records_by_vrid
            chk = {v: chk.get(v) for v in want}
            if got != want:
                problems.append(f"map {filters}: {got}")
            if chk != want:
                problems.append(f"check_access {filters}: {chk}")
    assert not problems, problems
