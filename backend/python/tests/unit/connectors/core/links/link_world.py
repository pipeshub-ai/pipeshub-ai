"""A deterministic interleaving harness for the link protocol.

``LinkDouble`` stands behind the transaction store and the provider's link methods, in one of two isolation modes:

- ``read_committed`` (Neo4j, PostgreSQL): every statement reads the latest committed state plus its own unit's
  writes; a write takes the document's lock, held to the unit's commit; a statement that needs a lock another unit
  holds waits for it (a cycle of waits fails one unit, as a deadlock does).
- ``snapshot`` (ArangoDB): a unit reads the snapshot taken when it started plus its own writes; a write to a document
  another running unit wrote, or that another unit committed since this one started, fails with a conflict.

``Scheduler`` runs the actors of a world as asyncio tasks that stop at every seam (the processor's and the double's)
and enumerates the orders depth first, up to a bound, then samples with a printed seed.

The actors call the real link code: ``record_refs`` for keys, ``link_phase1`` for the facts and digests, and
``link_phase2.LinkRunner`` and ``link_jobs`` for phase 2 and the reconciler. The double's statements implement the
provider contract the real stores implement (``IGraphDBProvider`` link methods); ``mutations`` switch on the
protocol errors the harness must catch.
"""

from __future__ import annotations

import asyncio
import contextlib
import random
import sys
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import (
    Connectors,
    MimeTypes,
    OriginTypes,
    RecordRelations,
)
from app.connectors.core.base.data_processor import link_phase2
from app.connectors.core.base.data_processor.link_phase1 import (
    collecting_link_facts,
    flush_link_facts,
    prepare_record_links,
)
from app.connectors.core.base.data_processor.link_phase2 import (
    LinkRunner,
    LinkWork,
    collecting_link_work,
    note_link_keys,
)
from app.connectors.core.base.data_processor.record_refs import (
    ADDRESS_MATCHED,
    keys_of,
    references_of,
)
from app.models.entities import Record, RecordType, RelatedExternalRecord
from app.services.graph_db.common.link_marks import OwedLinkHolder, OwedLinkKey

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

MAX_ENUMERATED_ORDERS = 50_000
SAMPLED_ORDERS = 5_000
# The first orders of an exploration run under the coverage tracer, the rest without it: they run the same code, and the
# tracer more than doubles their time.
TRACED_ORDERS = 500

ORG = "org-links-l1"
READ_COMMITTED = "read_committed"
SNAPSHOT = "snapshot"

MUTATIONS = frozenset({
    "phase2_before_commit",       # the runner runs inside the save's unit
    "probe_added_keys_only",      # a re-point sets no token on the keys it removes
    "materialise_without_lock",   # materialise reads without taking the holder's lock
    "unconditional_clear",        # work and token cleared whatever they hold now
    "capped_read_unordered",      # the capped read takes rows in insertion order
    "soft_delete_without_token",  # a soft delete moves the edges but sets no token
    "phase2_writes_record",       # materialise writes a field of the holder record
})


class Conflict(Exception):
    """A write-write conflict (snapshot mode) or a deadlock victim (read committed): the unit rolled back.
    ``blocker`` is the running unit it met, which a retry waits out."""

    def __init__(self, reason: str, blocker: object = None) -> None:
        super().__init__(reason)
        self.blocker = blocker


class Crash(BaseException):
    """The process stopped: what was not committed is gone, and nothing after it runs."""


# ---------------------------------------------------------------------------------------------------------------------
# Scheduler


@dataclass
class _Actor:
    name: str
    task: asyncio.Task | None = None
    gate: asyncio.Event = field(default_factory=asyncio.Event)
    parked: str | None = None  # the seam it waits at
    waiting_for: Any = None    # a lock it waits for
    done: bool = False


class Scheduler:
    """Runs actors one step at a time; each choice among the runnable actors is taken from ``choices`` (then the
    first), and every choice point is recorded with its number of options."""

    def __init__(self, choices: list[int]) -> None:
        self.choices = list(choices)
        self.trace: list[tuple[int, int]] = []
        self.actors: dict[str, _Actor] = {}
        self._parked = asyncio.Event()
        self.current: str | None = None
        self.locks: dict[Any, str] = {}
        self.events: list[tuple[str, str]] = []

    def actor_name(self) -> str:
        task = asyncio.current_task()
        for actor in self.actors.values():
            if actor.task is task:
                return actor.name
        return "?"

    async def point(self, seam: str) -> None:
        name = self.actor_name()
        actor = self.actors.get(name)
        if actor is None:
            return
        self.events.append((name, seam))
        actor.parked = seam
        actor.gate.clear()
        self._parked.set()
        await actor.gate.wait()

    async def wait_lock(self, lock: object, holder: object, unit: object) -> None:
        name = self.actor_name()
        actor = self.actors[name]
        actor.waiting_for = (lock, holder, unit)
        await self.point("lock_wait")

    async def wait_closed(self, blocker: object) -> None:
        """Wait until a unit another actor runs has committed or rolled back (a conflict's retry)."""
        actor = self.actors.get(self.actor_name())
        if actor is None or blocker is None or blocker.closed:
            return
        actor.waiting_for = ("closed", blocker, None)
        await self.point("conflict_wait")

    def add(self, name: str, body: Callable[[], Awaitable[None]]) -> None:
        actor = _Actor(name)
        self.actors[name] = actor

        async def run() -> None:
            await actor.gate.wait()
            try:
                await body()
            except Crash:
                pass
            finally:
                actor.done = True
                self._parked.set()

        actor.task = asyncio.get_running_loop().create_task(run())
        actor.parked = "start"

    def _runnable(self, double: LinkDouble) -> list[_Actor]:
        out = []
        for actor in self.actors.values():
            if actor.done:
                continue
            if actor.waiting_for is not None:
                lock, holder, unit = actor.waiting_for
                if lock == "closed":
                    if not holder.closed:
                        continue
                elif double.lock_holder(lock) not in (None, unit) and not unit.deadlocked:
                    continue
            out.append(actor)
        return out

    async def run(self, double: LinkDouble) -> None:
        while True:
            alive = [a for a in self.actors.values() if not a.done]
            if not alive:
                # An actor's failure fails the run (a Crash is caught in the actor): a check that reads only the
                # final state would pass over an operation that raised before it wrote.
                for actor in self.actors.values():
                    await actor.task
                return
            runnable = self._runnable(double)
            if not runnable:
                # Every live actor waits for a lock another holds: fail the last one to start waiting, as a
                # deadlock detector does.
                victim = alive[-1]
                if victim.waiting_for[0] == "closed":
                    # It waits for a unit to close whose actor waits too: on a store, a save that never returns.
                    raise AssertionError(f"{victim.name} waits for a unit that never closes", self.events)
                victim.waiting_for[2].deadlocked = True
                runnable = [victim]
            pick = self.choices[len(self.trace)] if len(self.trace) < len(self.choices) else 0
            pick %= len(runnable)
            self.trace.append((pick, len(runnable)))
            actor = runnable[pick]
            actor.waiting_for = None
            self.current = actor.name
            self._parked.clear()
            actor.gate.set()
            await self._parked.wait()


async def explore(make_world: Callable[[list[int]], Awaitable[Any]], *, seed: int = 7) -> tuple[int, int | None]:
    """Run ``make_world`` for every order, depth first, up to ``MAX_ENUMERATED_ORDERS``; past it, a seeded sample of
    ``SAMPLED_ORDERS``. ``make_world(choices)`` returns the scheduler trace after asserting the world. Returns the
    number of orders run and the seed when sampled."""
    tracer = sys.gettrace()
    try:
        return await _explore(make_world, seed)
    finally:
        sys.settrace(tracer)


async def _explore(make_world: Callable[[list[int]], Awaitable[Any]], seed: int) -> tuple[int, int | None]:
    stack: list[list[int]] = [[]]
    runs = 0
    while stack:
        prefix = stack.pop()
        trace = await make_world(prefix)
        runs += 1
        if runs == TRACED_ORDERS:
            sys.settrace(None)
        for depth in range(len(trace) - 1, len(prefix) - 1, -1):
            pick, options = trace[depth]
            stack.extend([p for p, _ in trace[:depth]] + [alternative] for alternative in range(pick + 1, options))
        if runs >= MAX_ENUMERATED_ORDERS and stack:
            break
    if not stack:
        return runs, None
    rng = random.Random(seed)
    for _ in range(SAMPLED_ORDERS):
        await make_world([rng.randrange(1 << 16) for _ in range(512)])
    print(f"link interleavings: {runs} enumerated, then {SAMPLED_ORDERS} sampled with seed {seed}")
    return runs + SAMPLED_ORDERS, seed


# ---------------------------------------------------------------------------------------------------------------------
# The store double

_RECORDS, _STATES, _KEYS, _REFERS, _LIVES, _LINKS = "records", "states", "keys", "refers", "lives", "links"


@dataclass
class Unit:
    double: LinkDouble
    start: int
    writes: dict[tuple[str, str], dict | None] = field(default_factory=dict)
    closed: bool = False
    deadlocked: bool = False

    # -- reads --------------------------------------------------------------------------------------------------------
    def get(self, coll: str, key: str) -> dict | None:
        if (coll, key) in self.writes:
            value = self.writes[(coll, key)]
            return None if value is None else dict(value)
        return self.double.committed_get(coll, key, self.start if self.double.mode == SNAPSHOT else None)

    def scan(self, coll: str) -> dict[str, dict]:
        base = self.double.committed_scan(coll, self.start if self.double.mode == SNAPSHOT else None)
        for (c, k), value in self.writes.items():
            if c != coll:
                continue
            if value is None:
                base.pop(k, None)
            else:
                base[k] = dict(value)
        return base

    # -- writes -------------------------------------------------------------------------------------------------------
    async def update(self, coll: str, key: str, change: Callable[[dict], dict]) -> dict | None:
        """Lock, then read and write: a write whose value is computed from the row read after its lock."""
        await self.double.lock(self, (coll, key))
        current = self.get(coll, key)
        if current is None:
            return None
        await self.put(coll, key, change(current))
        return self.get(coll, key)

    async def put(self, coll: str, key: str, value: dict | None) -> None:
        await self.double.lock(self, (coll, key))
        if coll == _RECORDS and value is not None:
            value = {**value, "attrRev": (self.get(coll, key) or {}).get("attrRev", 0) + 1}
        self.writes[(coll, key)] = None if value is None else dict(value)


class LinkDouble:
    """Versioned documents with per-document locks; see the module docstring for the two modes."""

    def __init__(self, mode: str, scheduler: Scheduler | None, mutations: frozenset[str] = frozenset()) -> None:
        assert mode in (READ_COMMITTED, SNAPSHOT)
        assert mutations <= MUTATIONS
        self.mode = mode
        self.scheduler = scheduler
        self.mutations = mutations
        self.version = 0
        # (coll, key) -> [(version, value or None)]
        self.history: dict[tuple[str, str], list[tuple[int, dict | None]]] = {}
        self.locks: dict[tuple[str, str], Unit] = {}
        self.open_units: list[Unit] = []
        # Phase 2 statements that failed (deadlock victim, retries exhausted): their work is the lanes'.
        self.deferred = 0

    # -- versioned state ----------------------------------------------------------------------------------------------
    def committed_get(self, coll: str, key: str, at: int | None) -> dict | None:
        for version, value in reversed(self.history.get((coll, key), [])):
            if at is None or version <= at:
                return None if value is None else dict(value)
        return None

    def committed_scan(self, coll: str, at: int | None) -> dict[str, dict]:
        out = {}
        for (c, k) in list(self.history):
            if c == coll and (value := self.committed_get(c, k, at)) is not None:
                out[k] = value
        return out

    def lock_holder(self, lock: object) -> Unit | None:
        holder = self.locks.get(lock)
        return None if holder is None or holder.closed else holder

    async def lock(self, unit: Unit, doc: tuple[str, str]) -> None:
        if unit.deadlocked:
            raise Conflict("deadlock")
        holder = self.lock_holder(doc)
        if self.mode == SNAPSHOT:
            committed_after = any(v > unit.start for v, _ in self.history.get(doc, []))
            if holder is not None and holder is not unit:
                raise Conflict("write-write conflict", holder)
            if committed_after:
                raise Conflict("write-write conflict")
            self.locks[doc] = unit
            return
        while (holder := self.lock_holder(doc)) is not None and holder is not unit:
            if self.scheduler is None:
                raise Conflict("lock held")
            await self.scheduler.wait_lock(doc, holder, unit)
            if unit.deadlocked:
                raise Conflict("deadlock")
        self.locks[doc] = unit

    def begin(self) -> Unit:
        unit = Unit(self, self.version)
        self.open_units.append(unit)
        return unit

    def commit(self, unit: Unit) -> None:
        if unit.deadlocked:
            self.rollback(unit)
            raise Conflict("deadlock")
        self.version += 1
        for doc, value in unit.writes.items():
            self.history.setdefault(doc, []).append((self.version, value))
        self._close(unit)

    def rollback(self, unit: Unit) -> None:
        self._close(unit)

    def _close(self, unit: Unit) -> None:
        unit.closed = True
        for doc in [d for d, u in self.locks.items() if u is unit]:
            del self.locks[doc]
        if unit in self.open_units:
            self.open_units.remove(unit)

    @contextlib.asynccontextmanager
    async def unit(self):  # noqa: ANN201
        unit = self.begin()
        try:
            yield unit
        except BaseException:
            self.rollback(unit)
            raise
        else:
            self.commit(unit)

    async def statement(self, body: Callable[[Unit], Awaitable[Any]], unit: Unit | None) -> Any:  # noqa: ANN401 - the body's own answer
        """A statement in ``unit``, or one that commits alone (a materialise, a probe page)."""
        if unit is not None:
            return await body(unit)
        for _attempt in range(link_phase2.MAX_LINK_TX_RETRIES):
            own = self.begin()
            try:
                result = await body(own)
                self.commit(own)
                return result
            except Conflict as conflict:
                self.rollback(own)
                if self.mode != SNAPSHOT:
                    self.deferred += 1
                    raise
                if self.scheduler is not None:
                    await self.scheduler.wait_closed(conflict.blocker)
            except BaseException:
                self.rollback(own)
                raise
        self.deferred += 1
        raise Conflict("retries exhausted")

    async def seam(self, name: str) -> None:
        if self.scheduler is not None:
            await self.scheduler.point(name)

    # -- record writes (the eligibility writers) ----------------------------------------------------------------------
    @staticmethod
    def eligible(record: dict | None) -> bool:
        return (record is not None and not record.get("isDeleted") and not record.get("isPlaceholder")
                and record.get("recordType") != RecordType.LINK.value)

    async def _token(self, unit: Unit, key: str, token: str, now: int) -> None:
        node = unit.get(_KEYS, key) or {"key": key}
        await unit.put(_KEYS, key, {**node, "token": token, "tokenAt": now, "cursor": None})

    async def upsert_record(self, unit: Unit, doc: dict) -> None:
        stored = unit.get(_RECORDS, doc["id"]) or {}
        merged = {**stored, **{k: v for k, v in doc.items() if v is not None}}
        if stored:
            merged["isDeleted"] = stored.get("isDeleted", False)
        await unit.put(_RECORDS, doc["id"], merged)

    async def set_eligibility(self, unit: Unit, ids: list[str], live: bool, token: str, now: int) -> list[str]:
        """The fragment every soft delete and restore runs in its own statement."""
        touched: list[str] = []
        lives = unit.scan(_LIVES)
        for rid in sorted(ids):
            record = unit.get(_RECORDS, rid)
            if live and not self.eligible(record):
                continue
            for edge_key, edge in sorted(lives.items()):
                if edge["record"] != rid:
                    continue
                want = "LIVES_AT" if live else "LIVED_AT"
                if edge["kind"] == want:
                    continue
                await unit.put(_LIVES, edge_key, {**edge, "kind": want})
                if "soft_delete_without_token" not in self.mutations or live:
                    await self._token(unit, edge["key"], token, now)
                    touched.append(edge["key"])
        return sorted(set(touched))

    async def soft_delete(self, unit: Unit, rid: str, token: str, now: int) -> list[str]:
        record = unit.get(_RECORDS, rid)
        await unit.put(_RECORDS, rid, {**record, "isDeleted": True})
        return await self.set_eligibility(unit, [rid], False, token, now)

    async def restore(self, unit: Unit, rid: str, token: str, now: int) -> list[str]:
        record = unit.get(_RECORDS, rid)
        await unit.put(_RECORDS, rid, {**record, "isDeleted": False})
        return await self.set_eligibility(unit, [rid], True, token, now)

    async def hard_delete(self, unit: Unit, rid: str, token: str, now: int) -> list[str]:
        touched = []
        for edge_key, edge in sorted(unit.scan(_LIVES).items()):
            if edge["record"] == rid:
                if edge["kind"] == "LIVES_AT":
                    await self._token(unit, edge["key"], token, now)
                    touched.append(edge["key"])
                await unit.put(_LIVES, edge_key, None)
        for coll, end in ((_REFERS, "holder"), (_LINKS, "from"), (_LINKS, "to")):
            for edge_key, edge in sorted(unit.scan(coll).items()):
                if edge[end] == rid:
                    await unit.put(coll, edge_key, None)
        if unit.get(_STATES, rid) is not None:
            await unit.put(_STATES, rid, None)
        await unit.put(_RECORDS, rid, None)
        return touched

    async def _decide(self, unit: Unit, row: dict, field: str) -> str:
        """``write``, ``unchanged`` (the stored digest is the row's) or ``refused`` (a row that names the digest it
        expects, and the record no longer holds it), read under the record's lock."""
        await self.lock(unit, (_RECORDS, row["id"]))
        record = unit.get(_RECORDS, row["id"])
        stored = None if record is None else record.get(field)
        if row.get("expect") is not None:
            return "write" if record is not None and stored == row["expect"].get("digest") else "refused"
        return "unchanged" if record is not None and stored == row["digest"] else "write"

    # -- the provider's link methods (transaction store side) ----------------------------------------------------------
    async def replace_record_refs(self, unit: Unit, org_id: str, rows: list[dict], token: str, now: int) -> list[str]:
        holders = []
        for row in sorted(rows, key=lambda r: r["id"]):
            if await self._decide(unit, row, "linkRefsDigest") != "write":
                continue
            for ref in sorted(row["refs"], key=lambda r: r["key"]):
                if unit.get(_KEYS, ref["key"]) is None:
                    await unit.put(_KEYS, ref["key"], {"key": ref["key"], "token": None, "cursor": None})
            for edge_key, edge in sorted(unit.scan(_REFERS).items()):
                if edge["holder"] == row["id"] and edge["part"] == row["part"]:
                    await unit.put(_REFERS, edge_key, None)
            for ref in row["refs"]:
                await unit.put(_REFERS, f"{row['id']}|{ref['key']}|{ref['relation']}|{row['part']}", {
                    "holder": row["id"], "key": ref["key"], "relation": ref["relation"],
                    "matchedBy": ref["matchedBy"], "part": row["part"],
                })
            await unit.update(_RECORDS, row["id"], lambda r, d=row["digest"]: {**r, "linkRefsDigest": d})
            state = unit.get(_STATES, row["id"])
            if state is None and not row["refs"] and not row.get("ensureState"):
                continue
            state = state or {"rev": 0, "origin": None}
            await unit.put(_STATES, row["id"], {**state, "work": token, "workAt": now})
            holders.append(row["id"])
        return holders

    async def attach_link_keys(self, unit: Unit, org_id: str, rows: list[dict], token: str, now: int) -> dict:
        owed_keys: set[str] = set()
        holders = []
        for row in sorted(rows, key=lambda r: r["id"]):
            decided = await self._decide(unit, row, "linkKeysDigest")
            if decided == "refused":
                continue
            if decided == "unchanged":
                # Nothing of the record is written; a link state another write created still learns its origin.
                state = unit.get(_STATES, row["id"])
                if state is not None and state.get("origin") != row.get("origin"):
                    await unit.put(_STATES, row["id"], {**state, "origin": row.get("origin"), "work": token,
                                                        "workAt": now})
                    holders.append(row["id"])
                continue
            record = await unit.update(_RECORDS, row["id"], lambda r, d=row["digest"]: {**r, "linkKeysDigest": d})
            if record is None:
                continue
            # Decided here from the stored record, never from what the save read.
            kind = "LIVES_AT" if self.eligible(record) else (
                "LIVED_AT" if record.get("isDeleted") and not record.get("isPlaceholder") else None)
            wanted = {k["key"]: k.get("origin") for k in row["keys"]} if kind else {}
            changed = False
            for edge_key, edge in sorted(unit.scan(_LIVES).items()):
                if edge["record"] != row["id"]:
                    continue
                same = edge["key"] in wanted and edge.get("origin") == wanted[edge["key"]] \
                    and edge.get("dependent") == row["dependent"] and edge["kind"] == kind
                if same:
                    continue
                await unit.put(_LIVES, edge_key, None)
                changed = True
                if edge["kind"] == "LIVES_AT" and "probe_added_keys_only" not in self.mutations:
                    await self._token(unit, edge["key"], token, now)
                    owed_keys.add(edge["key"])
            for key, origin in sorted(wanted.items()):
                edge_key = f"{row['id']}|{key}"
                if unit.get(_LIVES, edge_key) is not None:
                    continue
                if unit.get(_KEYS, key) is None:
                    await unit.put(_KEYS, key, {"key": key, "token": None, "cursor": None})
                await unit.put(_LIVES, edge_key, {
                    "record": row["id"], "key": key, "kind": kind, "origin": origin, "dependent": row["dependent"],
                })
                changed = True
                if kind == "LIVES_AT":
                    await self._token(unit, key, token, now)
                    owed_keys.add(key)
            state = unit.get(_STATES, row["id"])
            if state is not None and (changed or state.get("origin") != row.get("origin")):
                await unit.put(_STATES, row["id"], {**state, "origin": row.get("origin"), "work": token, "workAt": now})
                holders.append(row["id"])
        return {"keys": sorted(owed_keys), "holders": holders}

    # -- the provider's link methods (each its own unit) -------------------------------------------------------------
    def _best(self, unit: Unit, key: str, matched_by: str, holder: str, origin: str | None) -> str | None:
        rows = []
        for edge in unit.scan(_LIVES).values():
            if edge["key"] != key or edge["kind"] != "LIVES_AT":
                continue
            if not self.eligible(unit.get(_RECORDS, edge["record"])):
                continue
            rows.append(edge)
        if "capped_read_unordered" not in self.mutations:
            rows.sort(key=lambda e: (bool(e.get("dependent")), e["record"]))
        if matched_by == "key":
            free = [e for e in rows if not e.get("dependent")]
            own = [e for e in free if origin is not None and e.get("origin") == origin][:1]
            if own:
                best = own[0]["record"]
            else:
                sites = list(dict.fromkeys(e.get("origin") for e in free))[:2]
                best = free[0]["record"] if len(sites) == 1 else None
        else:
            capped = rows[:2]
            best = capped[0]["record"] if capped else None
        return None if best == holder else best

    async def materialise_links(self, org_id: str, holders: dict[str, str | None]) -> dict:
        async def body(unit: Unit) -> dict:
            await self.seam("before_materialise_lock")
            locked = []
            for hid in sorted(holders):
                state = unit.get(_STATES, hid)
                if state is None:
                    continue
                if "materialise_without_lock" not in self.mutations and await unit.update(
                        _STATES, hid, lambda st: {**st, "rev": st["rev"] + 1}) is None:
                    continue
                locked.append(hid)
            await self.seam("before_materialise_read")
            counts = {"locked": len(locked), "written": 0, "removed": 0, "cleared": 0}
            for hid in locked:
                state = unit.get(_STATES, hid)
                if state is None:
                    continue
                wanted: dict[tuple[str, str], str] = {}
                for edge in unit.scan(_REFERS).values():
                    if edge["holder"] != hid:
                        continue
                    target = self._best(unit, edge["key"], edge["matchedBy"], hid, state.get("origin"))
                    if target is not None:
                        pair = (target, edge["relation"])
                        wanted[pair] = min(wanted.get(pair, edge["matchedBy"]), edge["matchedBy"])
                have = {}
                for edge_key, edge in unit.scan(_LINKS).items():
                    if edge["from"] == hid:
                        have[(edge["to"], edge["relation"])] = (edge_key, edge)
                # Another unit may commit between this read and the writes below.
                await self.seam("after_materialise_read")
                for pair, (edge_key, edge) in sorted(have.items()):
                    if edge.get("matchedBy") in ADDRESS_MATCHED and pair not in wanted:
                        await unit.put(_LINKS, edge_key, None)
                        counts["removed"] += 1
                for pair, matched_by in sorted(wanted.items()):
                    if pair in have:
                        continue
                    if unit.get(_RECORDS, pair[0]) is None:
                        continue
                    await unit.put(_LINKS, f"{hid}|{pair[0]}|{pair[1]}", {
                        "from": hid, "to": pair[0], "relation": pair[1], "matchedBy": matched_by,
                    })
                    counts["written"] += 1
                if "phase2_writes_record" in self.mutations:
                    record = unit.get(_RECORDS, hid)
                    if record is not None:
                        await unit.put(_RECORDS, hid, record)
                state = unit.get(_STATES, hid)
                if state is None:
                    # Removed by another unit since it was read (only without the lock): an update of it writes nothing.
                    continue
                token = holders[hid]
                clears = state.get("work") is not None and (
                    "unconditional_clear" in self.mutations or (token is not None and state.get("work") == token))
                if clears:
                    state = {**state, "work": None, "workAt": None}
                    counts["cleared"] += 1
                has_refs = any(e["holder"] == hid for e in unit.scan(_REFERS).values())
                has_links = any(e["from"] == hid and e.get("matchedBy") in ADDRESS_MATCHED
                                for e in unit.scan(_LINKS).values())
                if state.get("work") is None and not has_refs and not has_links:
                    await unit.put(_STATES, hid, None)
                else:
                    await unit.put(_STATES, hid, state)
            return counts

        return await self.statement(body, None)

    async def link_referrers(self, org_id: str, key: str, after: str | None, limit: int) -> list[str]:
        async def body(unit: Unit) -> list[str]:
            ids = sorted({e["holder"] for e in unit.scan(_REFERS).values() if e["key"] == key})
            return [i for i in ids if after is None or i > after][:limit]

        return await self.statement(body, None)

    async def link_key_states(self, org_id: str, keys: list[str]) -> dict:
        async def body(unit: Unit) -> dict:
            out = {}
            for key in keys:
                node = unit.get(_KEYS, key)
                if node is not None:
                    out[key] = {"token": node.get("token"), "cursor": node.get("cursor")}
            return out

        return await self.statement(body, None)

    async def finish_key_probe(self, org_id: str, key: str, token: str | None, cursor: str | None) -> bool:
        async def body(unit: Unit) -> bool:
            # The key's lock before its token is read, as every store's finish takes it.
            if unit.get(_KEYS, key) is not None:
                await self.lock(unit, (_KEYS, key))
            node = unit.get(_KEYS, key)
            if node is None:
                return False
            if node.get("token") != token and "unconditional_clear" not in self.mutations:
                return False
            if cursor is None:
                await unit.put(_KEYS, key, {**node, "token": None, "tokenAt": None, "cursor": None})
            else:
                await unit.put(_KEYS, key, {**node, "cursor": cursor})
            return True

        return await self.statement(body, None)

    async def owed_link_holders(self, before_ms: int, limit: int) -> list[OwedLinkHolder]:
        async def body(unit: Unit) -> list[OwedLinkHolder]:
            rows = [OwedLinkHolder(ORG, hid, s["work"], s.get("workAt") or 0)
                    for hid, s in unit.scan(_STATES).items() if s.get("work") is not None and (s.get("workAt") or 0) <= before_ms]
            return sorted(rows, key=lambda r: (r.work_at, r.id))[:limit]

        return await self.statement(body, None)

    async def owed_link_keys(self, before_ms: int, limit: int) -> list[OwedLinkKey]:
        async def body(unit: Unit) -> list[OwedLinkKey]:
            rows = [OwedLinkKey(ORG, k, n.get("token"), n.get("cursor"), n.get("tokenAt") or 0)
                    for k, n in unit.scan(_KEYS).items()
                    if n.get("token") is not None and ((n.get("tokenAt") or 0) <= before_ms or n.get("cursor"))]
            return sorted(rows, key=lambda r: (r.token_at, r.key))[:limit]

        return await self.statement(body, None)

    async def link_backfill_page(self, org_id: str, after: str | None, limit: int) -> list[dict]:
        async def body(unit: Unit) -> list[dict]:
            rows = [{**r, "id": rid} for rid, r in sorted(unit.scan(_RECORDS).items()) if after is None or rid > after]
            return rows[:limit]

        return await self.statement(body, None)

    async def get_document(self, key: str, collection: str, *, raise_on_error: bool = False) -> dict | None:
        return self.committed_get("nodes:" + collection, key, None)

    async def batch_upsert_nodes(self, docs: list[dict], collection: str) -> bool:
        async def body(unit: Unit) -> bool:
            for doc in docs:
                await unit.put("nodes:" + collection, doc["_key"], doc)
            return True

        return await self.statement(body, None)

    async def replace_record_refs_direct(self, org_id: str, rows: list[dict], token: str, now: int) -> list[str]:
        return await self.statement(lambda u: self.replace_record_refs(u, org_id, rows, token, now), None)

    # -- inspection ----------------------------------------------------------------------------------------------------
    def all_keys(self) -> list[str]:
        return sorted(self.committed_scan(_KEYS, None))

    def links(self) -> set[tuple[str, str, str]]:
        return {(e["from"], e["to"], e["relation"]) for e in self.committed_scan(_LINKS, None).values()
                if e.get("matchedBy") in ADDRESS_MATCHED}

    def owed(self) -> tuple[list[str], list[str]]:
        work = [h for h, s in self.committed_scan(_STATES, None).items() if s.get("work") is not None]
        tokens = [k for k, n in self.committed_scan(_KEYS, None).items() if n.get("token") is not None]
        return work, tokens

    def record(self, rid: str) -> dict | None:
        return self.committed_get(_RECORDS, rid, None)


class _TxStore:
    """The double's transaction store, as the processor's ``tx_store``."""

    def __init__(self, double: LinkDouble, unit: Unit) -> None:
        self.double = double
        self.unit = unit
        self.explicit = True

    async def replace_record_refs(self, org_id: str, rows: list[dict], token: str, now: int) -> list[str]:
        return await self.double.replace_record_refs(self.unit, org_id, rows, token, now)

    async def attach_link_keys(self, org_id: str, rows: list[dict], token: str, now: int) -> dict:
        return await self.double.attach_link_keys(self.unit, org_id, rows, token, now)



# ---------------------------------------------------------------------------------------------------------------------
# Records and the oracle


@dataclass
class Spec:
    """A record as its connector sends it."""

    rid: str
    weburl: str | None
    mentions: list[str] = field(default_factory=list)  # addresses and bare keys its text names
    connector: Connectors = Connectors.JIRA
    record_type: RecordType = RecordType.TICKET
    dependent: bool = False
    placeholder: bool = False
    reads_links: bool = True

    def related(self) -> list[RelatedExternalRecord] | None:
        if not self.reads_links:
            return None
        out = []
        for mention in self.mentions:
            if mention.startswith("http"):
                out.append(RelatedExternalRecord(external_record_id=mention, record_type=RecordType.WEBPAGE,
                                                 relation_type=RecordRelations.LINKED_TO, weburl=mention))
            else:
                out.append(RelatedExternalRecord(external_record_id=mention, record_type=RecordType.TICKET,
                                                 relation_type=RecordRelations.LINKED_TO, issue_key=mention))
        return out

    def record(self) -> Record:
        return Record(
            id=self.rid, org_id=ORG, record_name=self.rid, record_type=self.record_type,
            external_record_id=f"ext-{self.rid}", version=1, origin=OriginTypes.CONNECTOR,
            connector_name=self.connector, connector_id=f"conn-{self.connector.name}", mime_type=MimeTypes.BLOCKS.value,
            weburl=self.weburl, is_dependent_node=self.dependent, is_placeholder=self.placeholder,
            related_external_records=self.related(),
        )


_PRESENT: dict[str, set[tuple[str, str, str]]] = {}


def all_present(specs: dict[str, Spec], deleted: set[str]) -> set[tuple[str, str, str]]:
    """The links the final records give, computed from the specs alone: the theorem's right-hand side. A world's orders
    end in few different specs, so the answer is computed once for each."""
    given = repr((specs, sorted(deleted)))
    if given not in _PRESENT:
        _PRESENT[given] = _links_given(specs, deleted)
    return _PRESENT[given]


def _links_given(specs: dict[str, Spec], deleted: set[str]) -> set[tuple[str, str, str]]:
    live = {rid: s for rid, s in specs.items() if rid not in deleted}
    at: dict[str, list[tuple[bool, str, str | None]]] = {}
    for rid, spec in live.items():
        record = spec.record()
        for key_at in keys_of(ORG, record).keys:
            at.setdefault(key_at.key, []).append((spec.dependent, rid, key_at.origin))
    out = set()
    for rid, spec in live.items():
        if not spec.reads_links:
            continue
        record = spec.record()
        origin = keys_of(ORG, record).origin
        for ref in references_of(ORG, record.related_external_records, count_generic=False):
            rows = sorted(at.get(ref.key, []))
            if ref.matched_by == "key":
                free = [r for r in rows if not r[0]]
                own = [r for r in free if origin is not None and r[2] == origin]
                best = own[0][1] if own else (free[0][1] if len({r[2] for r in free}) == 1 else None)
            else:
                best = rows[0][1] if rows else None
            if best is not None and best != rid:
                out.add((rid, best, ref.relation))
    return out


# ---------------------------------------------------------------------------------------------------------------------
# Actors


class World:
    """One run: a double, a scheduler and the actors' steps."""

    def __init__(self, mode: str, choices: list[int], mutations: frozenset[str] = frozenset()) -> None:
        self.scheduler = Scheduler(choices)
        self.double = LinkDouble(mode, self.scheduler, mutations)
        self.runner = LinkRunner(self.double, _QuietLogger(), clock=lambda: 0.0)
        self.specs: dict[str, Spec] = {}
        self.deleted: set[str] = set()
        self.clock = 1_000
        self.crashed = False
        self.last_owed = LinkWork()

    def now(self) -> int:
        self.clock += 1
        return self.clock

    async def _after_commit(self, work: LinkWork, *, crash: bool) -> None:
        await self.double.seam("after_commit")
        if crash:
            raise Crash
        await self.runner.run(work, trigger="save")

    async def _in_unit(self, write: Callable[[_TxStore], Awaitable[LinkWork]], *, crash: bool = False) -> None:
        while True:
            with collecting_link_work() as pending:
                try:
                    async with self.double.unit() as unit:
                        tx = _TxStore(self.double, unit)
                        work = await write(tx)
                        pending.merge(work)
                        await self.double.seam("after_phase1_write")
                        early = "phase2_before_commit" in self.double.mutations
                        if early:
                            token = link_phase2._PENDING_LINK_WORK.set(None)
                            try:
                                await self.runner.run(LinkWork(dict(pending.holders), set(pending.keys)), trigger="save")
                            finally:
                                link_phase2._PENDING_LINK_WORK.reset(token)
                        await self.double.seam("before_commit")
                except Conflict as conflict:
                    await self.scheduler.wait_closed(conflict.blocker)
                    continue
                owed = LinkWork() if early else LinkWork(dict(pending.holders), set(pending.keys))
            self.last_owed = LinkWork(dict(owed.holders), set(owed.keys))
            if crash:
                self.crashed = True
            await self._after_commit(owed, crash=crash)
            return

    async def save(self, spec: Spec, *, crash: bool = False, read: dict | None = None) -> None:
        """``read``: the stored row the save compares with, when it read the record before a newer save committed."""
        self.specs[spec.rid] = spec

        async def write(tx: _TxStore) -> LinkWork:
            stored = read if read is not None else tx.unit.get(_RECORDS, spec.rid)
            existing = None
            if stored is not None:
                existing = spec.record()
                existing.link_keys_digest = stored.get("linkKeysDigest")
                existing.link_refs_digest = stored.get("linkRefsDigest")
            record = spec.record()
            with collecting_link_facts(ORG) as facts:
                prepare_record_links(record, existing)
                await self.double.upsert_record(tx.unit, {
                    "id": record.id, "webUrl": record.weburl, "recordType": record.record_type.value,
                    "isPlaceholder": record.is_placeholder, "isDependentNode": record.is_dependent_node,
                    "isDeleted": False,
                })
                return await flush_link_facts(facts, tx)

        await self._in_unit(write, crash=crash)

    async def soft_delete(self, rid: str, *, crash: bool = False) -> None:
        self.deleted.add(rid)

        async def write(tx: _TxStore) -> LinkWork:
            keys = await self.double.soft_delete(tx.unit, rid, "del-" + rid, self.now())
            note_link_keys(ORG, keys)
            return LinkWork(keys={(ORG, k) for k in keys})

        await self._in_unit(write, crash=crash)

    async def restore(self, rid: str, *, crash: bool = False) -> None:
        self.deleted.discard(rid)

        async def write(tx: _TxStore) -> LinkWork:
            keys = await self.double.restore(tx.unit, rid, "rst-" + rid, self.now())
            return LinkWork(keys={(ORG, k) for k in keys})

        await self._in_unit(write, crash=crash)

    async def hard_delete(self, rid: str, *, crash: bool = False) -> None:
        self.deleted.add(rid)

        async def write(tx: _TxStore) -> LinkWork:
            keys = await self.double.hard_delete(tx.unit, rid, "hd-" + rid, self.now())
            return LinkWork(keys={(ORG, k) for k in keys})

        await self._in_unit(write, crash=crash)

    async def reconcile(self) -> None:
        """The ``holder`` and ``key`` lanes, with no grace, until nothing is owed."""
        from app.connectors.core.base.data_processor.link_jobs import LinkReconciler

        reconciler = LinkReconciler(self.double, _QuietLogger(), clock_ms=lambda: 10**15)
        for _ in range(20):
            if not await reconciler.run_dirty_lanes_once(grace_ms=0):
                return
        raise AssertionError("the lanes did not settle")

    async def backfill(self) -> None:
        from app.connectors.core.base.data_processor.link_jobs import LinkReconciler

        reconciler = LinkReconciler(self.double, _QuietLogger(), clock_ms=lambda: 10**15, transaction=self._backfill_unit)
        while not (await reconciler.backfill_org(ORG)).done:
            pass

    @contextlib.asynccontextmanager
    async def _backfill_unit(self):  # noqa: ANN202
        async with self.double.unit() as unit:
            yield _TxStore(self.double, unit)

    def assert_all_present(self) -> None:
        expected = all_present(self.specs, self.deleted)
        assert self.double.links() == expected, (self.double.links(), expected, self.scheduler.events)
        work, tokens = self.double.owed()
        assert (work, tokens) == ([], []), (work, tokens, self.scheduler.events)


class _QuietLogger:
    def __getattr__(self, _name: str) -> Callable[..., None]:
        return lambda *a, **k: None

    def isEnabledFor(self, _level: int) -> bool:
        return False


async def run_world(mode: str, choices: list[int], actors: Callable[[World], dict[str, Callable[[], Awaitable[None]]]],
                    *, setup: Callable[[World], Awaitable[None]] | None = None,
                    mutations: frozenset[str] = frozenset(),
                    check: Callable[[World], None] | None = None) -> list[tuple[int, int]]:
    world = World(mode, choices, mutations)
    if setup is not None:
        await setup(world)
    for name, body in actors(world).items():
        world.scheduler.add(name, body)
    token = link_phase2._SEAM.set(world.double.seam)
    try:
        await world.scheduler.run(world.double)
    finally:
        link_phase2._SEAM.reset(token)
    if not world.crashed and not world.double.deferred:
        # Nothing failed and nothing crashed: the inline phase 2 alone gives every link and leaves nothing owed.
        (check or World.assert_all_present)(world)
    await world.reconcile()
    (check or World.assert_all_present)(world)
    return world.scheduler.trace
