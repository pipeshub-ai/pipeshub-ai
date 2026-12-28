"""Generated worlds of concurrent grant writers on one connector, on any graph store: the grants they leave must be some serial order.

Each writer runs one ``GraphDataStore.execute_in_transaction`` block: it upserts its own records and replaces their grants, then, in its own
random order, one write on each shared record it touches: a replace with a set of users, a clear (a replace with nothing), an add of one
user (``batch_create_edges``), a revoke of one user (``delete_edge``) or, with ``ops="all"``, a replace with an ORG grant only (a grant the
external-collaborator reaper does not count). Each shared record is touched by two writers; every writer also adds a grant to one hot record
and replaces the grants of another. A shared record may have no node (``ghosts``): it was removed and its grants outlived it, so its
writers only revoke or clear (a grant is never inserted into a node that has no document).

The oracle: each shared record must hold what one of the orders of its writers leaves (a multiset, so a grant written twice is a violation);
where only one order explains it, that order is a constraint, and the hot replaced record's winner comes after every other writer. The
constraints must have no cycle: one serial order of all writers explains every record. A writer that failed counts as not applied.
"""
from __future__ import annotations

import asyncio
import graphlib
import itertools
import logging
import random
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any
from unittest.mock import patch

from app.connectors.core.base.data_store import graph_data_store
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.core.org_context import for_org
from tests.integration.graph_db import grant_writers_support as gw

R, U, P, ORG = gw.R, gw.U, gw.P, "organizations"
EXTRA_USERS = 8


@dataclass
class Result:
    failures: list[str]
    attempts_max: int
    violations: list[dict]
    cyclic: bool


def _grant(holder: str, record: str, coll: str = U, typ: str = "USER") -> dict:
    return {"from_id": holder, "from_collection": coll, "to_id": record, "to_collection": R, "type": typ, "role": "READER",
            "createdAtTimestamp": 1, "updatedAtTimestamp": 1}


def _apply(state: list[str], op: tuple[str, Any]) -> list[str]:
    kind, arg = op
    if kind == "replace":
        return sorted(arg)
    if kind == "add":
        return sorted(set(state) | {arg})
    return sorted(set(state) - {arg})      # revoke


def _ops(rnd: random.Random, w: gw.World, users: list[str], shared: dict[str, tuple[int, int]], initial: dict[str, list[str]],
         every: bool, ghosts: set[str]) -> dict[tuple[int, str], tuple[str, Any]]:
    kinds = ["replace", "add", "revoke", "clear"] + (["orgreplace"] if every else [])
    ops: dict[tuple[int, str], tuple[str, Any]] = {}
    for rec, pair in shared.items():
        for k in pair:
            kind = rnd.choice(["revoke", "clear"] if rec in ghosts else kinds)
            if kind == "replace":
                ops[(k, rec)] = ("replace", rnd.sample(users, rnd.choice([1, 2, 3])))
            elif kind == "orgreplace":
                ops[(k, rec)] = ("replace", [w.org])
            elif kind == "clear":
                ops[(k, rec)] = ("replace", [])
            elif kind == "add":
                ops[(k, rec)] = ("add", rnd.choice(users))
            else:
                ops[(k, rec)] = ("revoke", rnd.choice(initial[rec] or users))
    return ops


async def run_world(provider: Any, seed: int, writers: int, records_each: int, *, tracking: bool = True, ops: str = "all",  # noqa: ANN401
                    ghosts: int = 0) -> Result:
    rnd = random.Random(seed)
    w = await gw.seed(provider, writers, records_each)
    extra = [f"{w.users[0]}-x{n}" for n in range(EXTRA_USERS + writers)]
    with for_org(w.org, job="grant-writers"):
        await provider.batch_upsert_nodes([{"_key": u, "id": u, "userId": u, "orgId": w.org, "email": f"{u}@example.com", "isActive": True,
                                            "createdAtTimestamp": 1, "updatedAtTimestamp": 1} for u in extra], U)
    users = [*w.users, *extra]
    shared = {f"{w.conn}-s{n}": tuple(sorted(rnd.sample(range(writers), 2))) for n in range(max(writers, 3) * 2)}
    initial = {rec: sorted(rnd.sample(users, rnd.choice([0, 0, 1, 2, 3]))) for rec in shared}
    gone = set(list(shared)[:ghosts])
    hot_add, hot_rep = f"{w.conn}-hotadd", f"{w.conn}-hotrep"
    with for_org(w.org, job="grant-writers"):
        await provider.batch_upsert_nodes([gw._record(r, 10_000 + i, w) for i, r in enumerate([*shared, hot_add, hot_rep])], R)
        seeded = [_grant(u, rec) for rec, us in initial.items() for u in us]
        if seeded:
            await provider.batch_create_edges(seeded, P)
        if gone:      # the ghosts' nodes go; their grants stay where the store keeps them (PostgreSQL removes a node's edges with it)
            await provider.delete_nodes(sorted(gone), R)
            for rec in sorted(gone):
                initial[rec] = sorted(gw._holder(e) for e in await provider.get_edges_to_node(f"{R}/{rec}", P, raise_on_error=True))
    plan = _ops(rnd, w, users, shared, initial, ops == "all", gone)
    rep_set = {k: sorted({extra[k], extra[(k + 1) % len(extra)]}) for k in range(writers)}
    store = GraphDataStore(logging.getLogger("grant-writers"), provider)
    attempts = dict.fromkeys(range(writers), 0)

    async def writer(k: int) -> None:
        keys = gw._records_of(w, k)
        mine = [rec for (kk, rec) in plan if kk == k]
        random.Random(seed * 1000 + k).shuffle(mine)

        async def block(tx: Any) -> None:  # noqa: ANN401
            attempts[k] += 1
            await tx.batch_upsert_nodes([gw._record(key, i, w) for i, key in enumerate(keys)], R)
            for i, key in enumerate(keys):
                await tx.replace_edges_to(key, R, [_grant(u, key) for u in gw._holders(w, k, i)], P)
            for rec in mine:
                kind, arg = plan[(k, rec)]
                if kind == "replace":
                    await tx.replace_edges_to(rec, R, [_grant(u, rec, ORG, "ORG") if u == w.org else _grant(u, rec) for u in arg], P)
                elif kind == "add":
                    await tx.batch_create_edges([_grant(arg, rec)], P)
                else:
                    await tx.delete_edge(arg, U, rec, R, P)
            await tx.batch_create_edges([_grant(extra[k], hot_add)], P)
            await tx.replace_edges_to(hot_rep, R, [_grant(u, hot_rep) for u in rep_set[k]], P)
        with for_org(w.org, job="grant-writers"):
            await store.execute_in_transaction(block)

    with nullcontext() if tracking else patch.object(graph_data_store, "scope_fields_enabled", lambda: False):
        done = await asyncio.gather(*(writer(k) for k in range(writers)), return_exceptions=True)
    ok = {k for k, d in enumerate(done) if not isinstance(d, BaseException)}
    failures = [f"{type(d).__name__}: {str(d)[:160]}" for d in done if isinstance(d, BaseException)]
    try:
        with for_org(w.org, job="grant-writers"):
            final = {rec: sorted(gw._holder(e) for e in await provider.get_edges_to_node(f"{R}/{rec}", P, raise_on_error=True))
                     for rec in [*shared, hot_add, hot_rep, *(r for k in range(writers) for r in gw._records_of(w, k))]}
        violations, after = _judge(w, shared, initial, plan, ok, final, extra, rep_set, hot_add, hot_rep, writers)
        cyclic = _has_cycle(after)
    finally:
        with for_org(w.org, job="grant-writers"):
            for rec in [*shared, hot_add, hot_rep]:
                await provider.delete_edges_to(rec, R, P)
            await provider.delete_nodes([*shared, hot_add, hot_rep], R)
            await provider.delete_nodes(extra, U)
        await gw.remove(provider, w)
    return Result(failures, max(attempts.values()), violations, cyclic)


def _judge(w: gw.World, shared: dict, initial: dict, plan: dict, ok: set[int], final: dict, extra: list[str], rep_set: dict,
           hot_add: str, hot_rep: str, writers: int) -> tuple[list[dict], set[tuple[int, int]]]:
    violations: list[dict] = []
    after: set[tuple[int, int]] = set()      # (a, b): a's write came before b's
    for rec, pair in shared.items():
        applied = [k for k in pair if k in ok]
        outcomes: dict[tuple, list[tuple[int, ...]]] = {}
        for order in itertools.permutations(applied):
            state = initial[rec]
            for k in order:
                state = _apply(state, plan[(k, rec)])
            outcomes.setdefault(tuple(state), []).append(order)
        got = tuple(final[rec])
        if got not in outcomes:
            violations.append({"record": rec, "ops": [plan[(k, rec)] for k in pair], "initial": initial[rec], "got": list(got)})
        elif len(applied) == 2 and len(outcomes) > 1 and len(outcomes[got]) == 1:
            after.add(outcomes[got][0])
    if final[hot_add] != sorted(extra[k] for k in ok):
        violations.append({"record": "hot add", "got": final[hot_add]})
    winner = [k for k in ok if rep_set[k] == final[hot_rep]]
    if len(winner) != 1:
        violations.append({"record": "hot replace", "got": final[hot_rep]})
    else:
        after |= {(k, winner[0]) for k in ok if k != winner[0]}
    for k in ok:
        for i, key in enumerate(gw._records_of(w, k)):
            if final[key] != sorted(gw._holders(w, k, i)):
                violations.append({"record": key, "got": final[key]})
    return violations, after


def _has_cycle(after: set[tuple[int, int]]) -> bool:
    order = graphlib.TopologicalSorter()
    for a, b in after:
        order.add(b, a)
    try:
        order.prepare()
    except graphlib.CycleError:
        return True
    return False
