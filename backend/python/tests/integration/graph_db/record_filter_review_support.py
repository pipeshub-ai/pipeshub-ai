"""The record filter engine and the search against an independent model and the deleted world, under both drivers.

From review; not the oracle's generator. Worlds carry groups, spaces, Collections, a second connector, placeholders, internal,
deleted and not-indexed copies (some with a previous indexed copy), departments, upload-dated records, other-org
twins under the same virtual record ids and cross-org people edges.
"""
from __future__ import annotations

import json
import os
import random
from typing import Any

from app.models.source_dates import upload_times_undated
from app.modules.retrieval.people_filter import resolve_people_refs
from app.modules.retrieval.record_filter.engine import (
    Engine,
    RecordFilterTimedOut,
    RecordFilterTooBroad,
    engine_input,
)
from app.modules.retrieval.record_filter.kinds import PeopleKind
from app.services.graph_db.common.record_filter_spec import PeopleSpec
from tests.integration.graph_db.search_under_filters_support import Case, run_case
from tests.unit.modules.retrieval import people_oracle
from tests.unit.modules.retrieval.people_oracle import token
from tests.unit.modules.retrieval.people_world import Edge, World, _rec, _user

ORG, OTHER = "org-rv-a", "org-rv-b"
READER, HOLDER, AUTHOR, U3, UB = "u-rv-reader", "u-rv-holder", "u-rv-author", "u-rv-u3", "u-rv-b"
PEXT, PB = "p-rv-ext", "p-rv-bauthor"
G1, G2 = "g-rv-1", "g-rv-2"

_orig_record_doc = people_oracle._record_doc


def _record_doc(r: dict, app: str) -> dict:
    doc = _orig_record_doc(r, app)
    if r.get("tsOrigin"):
        doc["sourceTimestampOrigin"] = r["tsOrigin"]
    return doc


def install(monkeypatch: Any) -> None:  # noqa: ANN401
    monkeypatch.setattr(people_oracle, "_record_doc", _record_doc)


def gen(seed: int) -> World:
    rng = random.Random(seed * 7919 + 17)
    w = World(orgs=[ORG, OTHER])
    w.users = {
        READER: _user(READER, ORG, "reader@rv.test"), HOLDER: _user(HOLDER, ORG, "holder@rv.test"),
        AUTHOR: _user(AUTHOR, ORG, "author@rv.test"), U3: _user(U3, ORG, "u3@rv.test"),
        UB: _user(UB, OTHER, "b@rvb.test"),
    }
    w.person_nodes = {PEXT: _user(PEXT, ORG, "ext@else.test"), PB: _user(PB, OTHER, "author@rv.test")}
    if rng.random() < 0.7:
        w.grants.append({"kind": "member", "user": READER, "group": G1})
    w.grants += [{"kind": "member", "user": HOLDER, "group": G2}, {"kind": "member", "user": HOLDER, "group": G1}]
    if rng.random() < 0.6:
        w.grants.append({"kind": "space", "user": READER, "space": "s1"})
    w.grants.append({"kind": "space", "user": HOLDER, "space": "s2"})
    pool = [f"vv-{seed}-{i:03d}" for i in range(rng.randint(12, 35))]
    n = rng.randint(40, 110)
    for i in range(n):
        org = ORG if rng.random() < 0.85 else OTHER
        rid = f"r{rng.randint(0, 99):02d}x{seed % 1000:03d}x{i:04d}"
        created = rng.randint(1000, 9000) if rng.random() < 0.9 else None
        updated = (created or 2000) + rng.randint(0, 2000) if rng.random() < 0.9 else None
        rec = _rec(rid, org, rng.choice(["FILE", "WEBPAGE", "TICKET"]), created, updated)
        rec["vrid"] = rng.choice(pool) if rng.random() < 0.8 else f"vu-{seed}-{i:04d}"
        roll = rng.random()
        if org == ORG:
            if roll < 0.12:
                rec["collection"] = True
                if rng.random() < 0.7:
                    rec["tsOrigin"] = "upload"
            elif roll < 0.25:
                rec["space"] = rng.choice(["s1", "s2"])
            elif roll < 0.45:
                rec["app"] = "app2-{org}"
            if rng.random() < 0.12:
                rec["status"] = "QUEUED"
                if rng.random() < 0.5:
                    rec["indexedCopy"] = True
            for key in ("placeholder", "internal", "deleted"):
                if rng.random() < 0.06:
                    rec[key] = True
            rec["departments"] = rng.choice([[], [], ["eng"], ["ops"], ["eng", "ops"]])
        w.records[rid] = rec
        if org == OTHER:
            w.grants.append({"kind": "org", "org": OTHER, "record": rid})
            if rng.random() < 0.5:
                w.edges.append(Edge("records", rid, "person", PB, "AUTHORED_BY"))
            if rng.random() < 0.15:
                w.edges.append(Edge("records", rid, "users", AUTHOR, "AUTHORED_BY"))
            continue
        if not rec.get("collection") and not rec.get("space"):
            g = rng.random()
            if g < 0.25:
                w.grants.append({"kind": "org", "org": ORG, "record": rid})
            elif g < 0.4:
                w.grants.append({"kind": "user", "user": READER, "record": rid})
            elif g < 0.6:
                w.grants.append({"kind": "user", "user": HOLDER, "record": rid})
            elif g < 0.7:
                w.grants.append({"kind": "group", "group": G1, "record": rid})
            elif g < 0.8:
                w.grants.append({"kind": "group", "group": G2, "record": rid})
            elif g < 0.9:
                w.grants.append({"kind": "user", "user": U3, "record": rid})
        if rng.random() < 0.5:
            w.edges.append(Edge("records", rid, "users", AUTHOR, "AUTHORED_BY"))
        if rng.random() < 0.1:
            w.edges.append(Edge("records", rid, "users", AUTHOR, "CREATED_BY"))
        if rng.random() < 0.15:
            w.edges.append(Edge("records", rid, "person", PEXT, "AUTHORED_BY"))
        if rng.random() < 0.2:
            w.edges.append(Edge("users", AUTHOR, "records", rid, "MENTIONED_IN"))
        if rng.random() < 0.05:
            w.edges.append(Edge("records", rid, "person", PB, "AUTHORED_BY"))
    return w


def my_readable(w: World, reader: str = READER) -> set[str]:
    """Reviewer's model of what the reader opens (no folders, no rules): org, user, group, space, Collection."""
    org = w.users[reader]["org"]
    groups = {g["group"] for g in w.grants if g["kind"] == "member" and g["user"] == reader}
    spaces = {g["space"] for g in w.grants if g["kind"] == "space" and g["user"] == reader}
    out = set()
    for rid, rec in w.records.items():
        if rec["org"] != org:
            continue
        if rec.get("collection") or (rec.get("space") in spaces):
            out.add(rid)
    for g in w.grants:
        rid = g.get("record")
        if rid is None or w.records[rid]["org"] != org:
            continue
        if (g["kind"] == "org" and g["org"] == org) or (g["kind"] == "user" and g["user"] == reader) or (
                g["kind"] == "group" and g["group"] in groups):
            out.add(rid)
    return out


def deleted(w: World, keep: set[str]) -> World:
    return World(
        orgs=list(w.orgs), users=dict(w.users), person_nodes=dict(w.person_nodes),
        records={i: r for i, r in w.records.items() if i in keep},
        edges=[e for e in w.edges if (e.src if e.src_coll == "records" else e.dst) in keep],
        grants=[g for g in w.grants if g.get("record") is None or g["record"] in keep],
    )


# ---- queries ------------------------------------------------------------------------------------------------------

A_ID = [{"roles": ["author"], "ids": [AUTHOR]}]
QUERIES: list[dict[str, Any]] = [
    {"name": "author", "people": A_ID},
    {"name": "author_email", "people": [{"roles": ["author"], "emails": ["author@rv.test"]}]},
    {"name": "author_or_creator", "people": [{"roles": ["author", "creator"], "ids": [AUTHOR]}]},
    {"name": "mentioned", "people": [{"roles": ["mentioned"], "ids": [AUTHOR]}]},
    {"name": "author_and_mentioned", "people": [*A_ID, {"roles": ["mentioned"], "ids": [AUTHOR]}]},
    {"name": "ext", "people": [{"roles": ["author"], "ids": [PEXT]}]},
    {"name": "other_org_person", "people": [{"roles": ["author"], "ids": [PB]}]},
    {"name": "author_after", "people": A_ID, "time_range": {"source_created_after_ms": 5000}},
    {"name": "author_before", "people": A_ID, "time_range": {"source_created_before_ms": 4000}},
    {"name": "author_between", "people": A_ID, "time_range": {"source_created_after_ms": 3000, "source_created_before_ms": 7000}},
    {"name": "author_updated", "people": A_ID, "time_range": {"source_updated_after_ms": 6000}},
    {"name": "author_eng", "people": A_ID, "groups": {"departments": ["eng"]}},
    {"name": "author_app2", "people": A_ID, "groups": {"apps": ["app2-{org}"]}},
    {"name": "author_kb", "people": A_ID, "groups": {"kb": ["kb-{org}"]}},
]


def _groups(q: dict[str, Any], store: Any) -> dict[str, Any]:  # noqa: ANN401
    org = store.org(ORG)
    return json.loads(json.dumps(q.get("groups") or {}).replace("{org}", org))


def _clause_nodes(w: World, clause: dict[str, Any]) -> set[tuple[str, str]]:
    nodes: set[tuple[str, str]] = set()
    emails: set[str] = set()
    for i in clause.get("ids") or ():
        for coll, table in (("users", w.users), ("person", w.person_nodes)):
            if i in table and table[i]["org"] == ORG:
                nodes.add((coll, i))
                emails.add(table[i]["email"])
    emails |= {e.lower() for e in clause.get("emails") or ()}
    for coll, table in (("users", w.users), ("person", w.person_nodes)):
        for i, n in table.items():
            if n["org"] == ORG and n["email"] in emails:
                nodes.add((coll, i))
    return nodes


_ROLE = {"author": "AUTHORED_BY", "creator": "CREATED_BY", "mentioned": "MENTIONED_IN"}
_IN = {"MENTIONED_IN"}


def _people_ok(w: World, rid: str, clauses: list[dict[str, Any]]) -> bool:
    for clause in clauses:
        nodes = _clause_nodes(w, clause)
        types = {_ROLE[r] for r in clause["roles"]}
        ok = False
        for e in w.edges:
            if e.edge_type not in types:
                continue
            if e.edge_type in _IN:
                if e.dst_coll == "records" and e.dst == rid and (e.src_coll, e.src) in nodes:
                    ok = True
            elif e.src_coll == "records" and e.src == rid and (e.dst_coll, e.dst) in nodes:
                ok = True
        if not ok:
            return False
    return True


def _dates_ok(rec: dict, tr: dict[str, Any] | None) -> bool:
    if not tr:
        return True
    upload = rec.get("tsOrigin") == "upload" and upload_times_undated()
    vals = {"created": rec.get("created"), "updated": rec.get("updated")}
    for key, field in (("source_created_after_ms", "created"), ("source_updated_after_ms", "updated")):
        if key in tr and (vals[field] is None or vals[field] < tr[key]):
            return False
    for key, field in (("source_created_before_ms", "created"), ("source_updated_before_ms", "updated")):
        if key in tr and not ((vals[field] is not None and vals[field] <= tr[key]) or upload):
            return False
    return True


def model(w: World, q: dict[str, Any], readable: set[str]) -> dict[str, str]:
    """vrid -> smallest readable copy of ORG that passes every condition of q (reviewer's model of the rule)."""
    groups = q.get("groups") or {}
    scope = groups.get("apps") or groups.get("kb")
    deciders: dict[str, str] = {}
    for rid in sorted(readable):
        rec = w.records[rid]
        if rec["org"] != ORG or rec.get("deleted") or rec.get("placeholder") or rec.get("internal"):
            continue
        if not ((rec.get("status") or "COMPLETED") == "COMPLETED" or rec.get("indexedCopy") is True):
            continue
        connector = "kb-{org}" if rec.get("collection") else (rec.get("app") or "app-{org}")
        if scope is not None and connector not in scope:
            continue
        deps = groups.get("departments")
        if deps and not set(deps) & set(rec.get("departments") or ()):
            continue
        if not _dates_ok(rec, q.get("time_range")):
            continue
        if not _people_ok(w, rid, q["people"]):
            continue
        deciders.setdefault(rec["vrid"], rid)
    return deciders


async def engine_run(store: Any, q: dict[str, Any], driver: str, monkeypatch: Any) -> dict[str, Any]:  # noqa: ANN401
    monkeypatch.setenv("RECORD_FILTER_DRIVER", driver)
    org = store.org(ORG)
    with store.scope(ORG):
        user = await store.provider.get_user_by_user_id(token(READER), raise_on_error=True, org_id=org)
        user_key = str((user or {}).get("_key") or (user or {}).get("id") or "")
        refs = await resolve_people_refs(store.provider, org_id=org, user_id=token(READER), clauses=q["people"])
        if refs is None:
            return {"outcome": "ok", "m": {}}
        groups = _groups(q, store)
        inp = await engine_input(store.provider, org_id=org, user_key=user_key,
                                 kinds=[PeopleKind(PeopleSpec.from_ref(r)) for r in refs], filters=groups,
                                 time_range=q.get("time_range"), scopes=(), excluded=frozenset(), user_id=token(READER))
        try:
            m = await Engine(store.provider, inp).run()
        except RecordFilterTooBroad:
            return {"outcome": "too_broad"}
        except RecordFilterTimedOut:
            return {"outcome": "timeout"}
    return {"outcome": "ok", "m": dict(sorted(m.items()))}


async def store_readable(store: Any, w: World, connector_scope: list[str] | None = None) -> set[str]:  # noqa: ANN401
    """The store's own check (no access hint) on every ORG record."""
    org = store.org(ORG)
    ids = sorted(r for r, rec in w.records.items() if rec["org"] == ORG)
    out: set[str] = set()
    with store.scope(ORG):
        user = await store.provider.get_user_by_user_id(token(READER), raise_on_error=True, org_id=org)
        user_key = str((user or {}).get("_key") or (user or {}).get("id") or "")
        for i in range(0, len(ids), 200):
            batch = ids[i:i + 200]
            c = await store.provider.check_access(user_key, org, node_ids=batch, indexed_only=True,
                                                  connector_ids=frozenset(connector_scope) if connector_scope else None,
                                                  scopes=())
            out |= set((c.node_ids_in_scope - c.placeholder_ids) & frozenset(batch))
    return out


async def search(store: Any, w: World, q: dict[str, Any]) -> dict[str, Any]:  # noqa: ANN401
    groups = _groups(q, store)
    groups["people"] = q["people"]
    case = Case(q["name"], reader=READER, filter_groups=groups, time_range=q.get("time_range"), org=ORG)
    s = await run_case(store, w, case)
    s.pop("path", None)
    return s


def _eligible(w: World, rid: str) -> bool:
    rec = w.records[rid]
    return (rec["org"] == ORG and not rec.get("deleted") and not rec.get("placeholder") and not rec.get("internal")
            and ((rec.get("status") or "COMPLETED") == "COMPLETED" or rec.get("indexedCopy") is True))


async def _run_world(store: Any, w: World, small: bool, monkeypatch: Any) -> dict:  # noqa: ANN401
    await store.load(w)
    out: dict = {"readable": sorted(await store_readable(store, w)), "q": {}}
    for q in QUERIES:
        r: dict = {f"engine_{d}": await engine_run(store, q, d, monkeypatch) for d in DRIVERS}
        if not small:
            r["search"] = await search(store, w, q)
        out["q"][q["name"]] = r
    await store.clear(w)
    return out




DRIVERS = ("kind", "reader")


async def probe_store(store: Any, seeds: list[int], small: bool, monkeypatch: Any) -> tuple[list[str], list[str], dict]:  # noqa: ANN401
    """(unreadable-records problems, known differences, counts). A problem: an engine answer (either driver) that differs from the
    model or from the deleted world, or a search (the engine is its only path under people) that differs from its
    deleted world. Known difference (open): the store check admitting records the
    copies read drops."""
    problems: list[str] = []
    known: list[str] = []
    stats = {"worlds": 0, "queries": 0, "nonempty": 0, "too_broad": 0}
    k = int(os.environ.get("RECORD_FILTER_K") or 10_000)
    for seed in seeds:
        w = gen(seed)
        mine = my_readable(w)
        full = await _run_world(store, w, small, monkeypatch)
        sr = set(full["readable"])
        elig_mine = {r for r in mine if _eligible(w, r)}
        if sr != elig_mine:
            known.append(f"seed={seed} READABLE store-vs-model: store_only={sorted(sr - elig_mine)[:6]} "
                         f"model_only={sorted(elig_mine - sr)[:6]}")
        dele = await _run_world(store, deleted(w, mine), small, monkeypatch)
        stats["worlds"] += 1
        for q in QUERIES:
            name = q["name"]
            f, d = full["q"][name], dele["q"][name]
            want = model(w, q, sr)
            want_out = {"outcome": "too_broad"} if len(want) > k else {"outcome": "ok", "m": dict(sorted(want.items()))}
            stats["queries"] += 1
            stats["nonempty"] += bool(want)
            stats["too_broad"] += want_out["outcome"] == "too_broad"
            for drv in DRIVERS:
                got = f[f"engine_{drv}"]
                if got != want_out:
                    problems.append(f"seed={seed} {name} {drv} ENGINE-vs-MODEL: got={json.dumps(got)[:400]} want={json.dumps(want_out)[:400]}")
                if got != d[f"engine_{drv}"]:
                    problems.append(f"seed={seed} {name} {drv} ENGINE-vs-DELETED: full={json.dumps(got)[:300]} "
                                    f"deleted={json.dumps(d[f'engine_{drv}'])[:300]}")
            if "search" in f and f["search"] != d["search"]:
                problems.append(f"seed={seed} {name} SEARCH-vs-DELETED: full={json.dumps(f['search'])[:500]} "
                                f"deleted={json.dumps(d['search'])[:500]}")
    return problems, known, stats


SEEDS = [6101, 6102, 6103, 6104, 6105, 6106, 6107, 6108]


def setup_env(small: bool, monkeypatch: Any) -> None:  # noqa: ANN401
    install(monkeypatch)
    monkeypatch.setenv("CONTENT_DOCUMENT_DATES", "true")
    if small:
        monkeypatch.setenv("RECORD_FILTER_K", "3")
        monkeypatch.setenv("RECORD_FILTER_PAGE", "2")
        monkeypatch.setenv("RECORD_FILTER_NEO4J_WINDOW", "2")


__all__ = ["SEEDS", "probe_store", "setup_env"]
