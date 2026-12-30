"""Generated interleavings of one first-index run against concurrent membership operations (each another process), on the real product code
(``open_first_index_token``, ``sync_vector_membership`` with an expectation, ``_sync_vector_membership_locked``, ``bump_before_write``, the
refused mark), under a deterministic turn scheduler so every store and graph call is an interleaving point.

Oracle: when the first-index run skips (its confirm returned True), every point of the virtual record must already hold the arrays the skip
assumes. A skip with any point at other arrays is a bad skip. Faults are drawn per operation: the vector write fails part way after the bump,
the bump is refused (the mark is written), the bump is refused and the mark write fails too, the bump is acknowledged but lost (a failover),
the process is older than the bumps, duplicate bumps; and store events: the key is evicted, the mark document is deleted. The last three
faults of the first list are residuals the design states; every other world must give no bad skip.

The seeds are fixed (``MEMBERSHIP_SCHEDULE_SEED``, ``MEMBERSHIP_SCHEDULE_WORLDS`` override them), so a failure reproduces."""
# ruff: noqa: ANN202, ANN401
from __future__ import annotations

import asyncio
import contextvars
import os
import random
import uuid
from collections import Counter
from typing import Any

import pytest

from app.core import org_context
from app.services.vector_db import membership as mb
from app.services.vector_db import membership_seq as seq
from app.services.vector_db.membership import (
    resolve_virtual_record_state,
    sync_vector_membership,
)

ORG, RID, COLL = "org-q", "rec-q", "records"
ACTOR: contextvars.ContextVar[str] = contextvars.ContextVar("qa_actor", default="?")
RESIDUAL = {"refused_and_mark_failed", "lost_bump", "old_process"}


class Sched:
    def __init__(self, rng: random.Random) -> None:
        self.rng, self.waiting, self.live, self.trace, self.parked = rng, {}, set(), [], set()

    async def park(self, event: asyncio.Event) -> None:
        actor = ACTOR.get()
        self.parked.add(actor)
        try:
            await event.wait()
        finally:
            self.parked.discard(actor)

    async def turn(self, what: str) -> None:
        actor = ACTOR.get()
        fut = asyncio.get_running_loop().create_future()
        self.waiting[actor] = (fut, what)
        await fut

    async def run(self, actors: dict[str, Any]) -> None:
        async def wrap(name: str, coro: Any) -> None:
            ACTOR.set(name)
            try:
                await coro
            finally:
                self.live.discard(name)

        self.live = set(actors)
        tasks = [asyncio.create_task(wrap(n, c), context=contextvars.copy_context()) for n, c in actors.items()]
        spins = 0
        while self.live:
            for _ in range(20):
                await asyncio.sleep(0)
            if not self.live:
                break
            ready = sorted(a for a in self.live if a in self.waiting)
            if not ready or len(ready) + len(self.parked & self.live) < len(self.live):
                spins += 1
                if spins > 5000:
                    raise RuntimeError(f"actors neither waiting nor done: {self.live - set(ready)}")
                await asyncio.sleep(0.0005)
                continue
            spins = 0
            pick = self.rng.choice(ready)
            fut, what = self.waiting.pop(pick)
            self.trace.append((pick, what))
            fut.set_result(None)
        for t in tasks:
            await t


class World:
    def __init__(self, rng: random.Random, faults: dict[str, set[str]]) -> None:
        self.rng, self.faults = rng, faults
        self.s = Sched(rng)
        self.connector = "A"
        self.points: dict[str, list[str]] = {}
        self.keys: dict[str, str] = {}
        self.mark_doc: dict[str, Any] | None = None
        self.vrid = "vr-" + uuid.uuid4().hex[:8]
        self.skip_snapshot: dict[str, list[str]] | None = None
        self.skip_state: list[str] | None = None
        self.f_token: str | None = None

    # ---- the token store ----
    async def open_token(self, vrid: str) -> str | None:
        await self.s.turn("open")
        if vrid in self.keys:
            return None
        self.keys[vrid] = t = "b:" + uuid.uuid4().hex
        return t

    async def bump(self, vrids: Any) -> None:
        await self.s.turn("bump")
        f = self.faults.get(ACTOR.get(), set())
        if "refuse" in f or "refused_and_mark_failed" in f:
            raise ConnectionError("refused")
        if "lost_bump" in f:
            return
        for v in vrids:
            if v in self.keys:
                self.keys[v] = "s:" + uuid.uuid4().hex

    async def confirm_token(self, vrid: str, token: str) -> bool:
        await self.s.turn("confirm")
        return self.keys.get(vrid) == token

    # ---- the graph ----
    async def get_document(self, key: str, collection: str, *a: Any, **k: Any) -> dict[str, Any] | None:
        await self.s.turn("graph-read:" + collection)
        if collection == "syncPoints":
            return dict(self.mark_doc) if self.mark_doc else None
        c = self.connector
        return {"_key": RID, "orgId": ORG, "connectorId": c, "connectorName": "GOOGLE_DRIVE", "recordGroupId": f"rg-{c}"} if key == RID else None

    async def batch_upsert_nodes(self, nodes: list[dict], collection: str, *a: Any, **k: Any) -> bool:
        await self.s.turn("mark-write")
        if "refused_and_mark_failed" in self.faults.get(ACTOR.get(), set()):
            return False
        self.mark_doc = dict(nodes[0])
        return True

    async def get_records_by_virtual_record_id(self, *a: Any, **k: Any) -> list[str]:
        await self.s.turn("graph-records")
        return [RID]

    async def get_edges_from_node(self, *a: Any, **k: Any) -> list:
        return []

    # ---- the vector store ----
    async def filter_collection(self, **kw: Any) -> dict[str, Any]:
        return dict(kw)

    async def set_payload(self, name: str, payload: dict[str, Any], flt: Any, refresh: bool = False) -> None:
        f = self.faults.get(ACTOR.get(), set())
        fail_at = self.rng.randrange(len(self.points) + 1) if "fail_after_bump" in f else None
        for i, pid in enumerate(sorted(self.points)):
            await self.s.turn("set_payload")
            if fail_at is not None and i == fail_at:
                raise RuntimeError("vector write failed part way")
            if "connectorIds" in payload:
                self.points[pid] = list(payload["connectorIds"])
        if fail_at is not None and fail_at == len(self.points):
            raise RuntimeError("vector write failed after its last point")


class _Locator:
    def collections_for_records(self, records: Any) -> list[str]:
        return [COLL]

    async def all_collections(self, *, fresh: bool = False, strict: bool = False) -> list[str]:
        return [COLL]


class _Quiet:
    def __getattr__(self, name: str) -> Any:
        return lambda *a, **k: None


async def _first_index(w: World, opened: asyncio.Event, n_points: int, outcome: list[str]) -> None:
    held = await seq.open_first_index_token(w.vrid)
    opened.set()
    if held is None:
        outcome.append("no_token")
        return
    state = await resolve_virtual_record_state(w, w.vrid, org_id=ORG)
    bound = mb.BoundMembership(w.vrid, ORG, tuple(state.connector_ids), tuple(state.record_group_ids), tuple(state.root_record_group_ids),
                               state.complete, state.roots_resolved, None, held[0], held[1])
    for i in range(n_points):
        await w.s.turn("upsert")
        w.points[f"p{i}"] = list(bound.connector_ids)
    w.skip_state = list(bound.connector_ids)
    await sync_vector_membership(w, _Locator(), w, w.vrid, _Quiet(), expected=bound, written_collection=COLL)
    outcome.append("skipped" if w.skip_snapshot is not None else "resynced")


async def _operation(w: World, opened: asyncio.Event, target: str, faults: set[str]) -> None:
    await w.s.park(opened)
    await w.s.turn("graph-change")
    w.connector = target
    try:
        if "dup_bump" in faults and "old_process" not in faults:
            async with seq.bump_before_write([w.vrid]):   # a duplicated bump (a retry that both landed)
                pass
        if "old_process" in faults:
            seq._sent.set({w.vrid})       # an older release: it never bumps
        await mb._sync_vector_membership_locked(w, _Locator(), w, w.vrid, _Quiet())
    except RuntimeError:
        pass


async def _event(w: World, opened: asyncio.Event, kind: str) -> None:
    await w.s.park(opened)
    await w.s.turn(kind)
    if kind == "evict":
        w.keys.pop(w.vrid, None)
    elif kind == "mark-delete":
        w.mark_doc = None


FAULTS = ["fail_after_bump", "refuse", "refused_and_mark_failed", "lost_bump", "old_process", "dup_bump"]


async def one_world(seed: int, allow_residual: bool, force: frozenset[str] = frozenset()) -> tuple[str, bool, set[str], int]:
    rng = random.Random(seed)
    n_ops = rng.randint(1, 4)
    faults: dict[str, set[str]] = {}
    for i in range(n_ops):
        f = set()
        for name, p in (("fail_after_bump", 0.25), ("refuse", 0.15), ("dup_bump", 0.1)):
            if rng.random() < p:
                f.add(name)
        if allow_residual:
            for name, p in (("refused_and_mark_failed", 0.12), ("lost_bump", 0.08), ("old_process", 0.08)):
                if rng.random() < p:
                    f.add(name)
        f |= force
        faults[f"op{i}"] = f
    w = World(rng, faults)
    opened = asyncio.Event()
    outcome: list[str] = []
    actors: dict[str, Any] = {"first": _first_index(w, opened, rng.randint(1, 4), outcome)}
    for i in range(n_ops):
        actors[f"op{i}"] = _operation(w, opened, rng.choice("AB"), faults[f"op{i}"])
    if rng.random() < 0.1:
        actors["evict"] = _event(w, opened, "evict")
    if rng.random() < 0.05:
        actors["markdel"] = _event(w, opened, "mark-delete")
    await w.s.run(actors)
    bad = False
    if w.skip_snapshot is not None:
        bad = any(v != w.skip_state for v in w.skip_snapshot.values())
    used = set().union(*faults.values()) if faults else set()
    return (outcome[0] if outcome else "none"), bad, used, n_ops


pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _wire(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(seq.ENV_RESYNC_SKIP, "on")
    # The schedule decides who runs next, not the clock: on a busy host a wait for one's turn passed these limits, and the
    # call the product then gave up was no longer there to be picked.
    monkeypatch.setattr(seq, "STORE_CALL_TIMEOUT_S", 600.0)
    monkeypatch.setattr(seq, "MARK_READ_TIMEOUT_S", 600.0)
    token = org_context.push(org_context.OrgContext(ORG, None, "job", "job:test", "-"))
    yield
    org_context.pop(token)


def _install(monkeypatch: pytest.MonkeyPatch, holder: dict[str, World]) -> None:
    class _Proxy:
        async def open_token(self, v: str) -> Any:
            return await holder["w"].open_token(v)

        async def bump(self, v: Any) -> None:
            await holder["w"].bump(v)

        async def confirm_token(self, v: str, t: str) -> bool:
            return await holder["w"].confirm_token(v, t)

    proxy = _Proxy()
    monkeypatch.setattr(seq, "membership_seq", lambda: proxy)

    class _Outcomes:
        # the skip is the moment the product counts "skipped": the points are judged as they stand then
        def inc(self, *labels: str, value: float = 1.0) -> None:
            if labels == ("skipped",):
                w = holder["w"]
                w.skip_snapshot = {p: list(v) for p, v in w.points.items()}

    monkeypatch.setattr(seq, "membership_resync", _Outcomes())


async def _sweep(monkeypatch: pytest.MonkeyPatch, allow_residual: bool, force: frozenset[str] = frozenset()) -> tuple[Counter, Counter, list[int]]:
    holder: dict[str, World] = {}
    _install(monkeypatch, holder)
    # The oracle judges membership arrays only. With the scope fields on a skip also needs the stored stamp to equal the projection, which
    # this world (no stamp graph) never gives, so no schedule would reach a skip and the probe would prove nothing.
    monkeypatch.setattr("app.services.permissions.mode.SCOPE_FIELDS_ON", False)
    base = int(os.environ.get("MEMBERSHIP_SCHEDULE_SEED", "20261208"))
    n = int(os.environ.get("MEMBERSHIP_SCHEDULE_WORLDS", "300"))
    outcomes: Counter = Counter()
    bad_by_fault: Counter = Counter()
    bad_seeds: list[int] = []
    real_world = World.__init__

    def init(self: World, *a: Any, **k: Any) -> None:
        real_world(self, *a, **k)
        holder["w"] = self
        seq.set_refused_mark_writer(self)  # type: ignore[arg-type]

    monkeypatch.setattr(World, "__init__", init)
    for i in range(n):
        seed = base + i
        out, bad, used, _ = await one_world(seed, allow_residual, force)
        outcomes[out] += 1
        if bad:
            bad_seeds.append(seed)
            for f in (used & RESIDUAL) or {"none"}:
                bad_by_fault[f] += 1
    print(f"\nbase seed {base}, worlds {n}, residual={allow_residual}: outcomes {dict(outcomes)}; bad skips by residual fault "
          f"{dict(bad_by_fault)}; first bad seeds {bad_seeds[:10]}")
    return outcomes, bad_by_fault, bad_seeds


async def test_no_bad_skip_without_a_residual_fault(monkeypatch: pytest.MonkeyPatch) -> None:
    outcomes, bad, seeds = await _sweep(monkeypatch, allow_residual=False)
    assert outcomes["skipped"] > 0, "the schedules never reached a skip: the probe proves nothing"
    assert not bad, f"bad skips {dict(bad)} at seeds {seeds[:10]}"


async def test_residual_faults_are_the_only_way_to_a_bad_skip(monkeypatch: pytest.MonkeyPatch) -> None:
    outcomes, bad, seeds = await _sweep(monkeypatch, allow_residual=True)
    assert outcomes["skipped"] > 0
    assert bad.get("none", 0) == 0, f"a bad skip with no residual fault in the world: seeds {seeds[:10]}"


async def test_the_oracle_sees_a_fleet_whose_processes_never_bump(monkeypatch: pytest.MonkeyPatch) -> None:
    """Negative control: every operation is a process older than the bumps (the unsupported mix the release order exists to avoid). The same
    schedules then show bad skips, so a clean result above means something."""
    outcomes, bad, seeds = await _sweep(monkeypatch, allow_residual=False, force=frozenset({"old_process", "fail_after_bump"}))
    assert sum(bad.values()) > 0, "the oracle found no bad skip in a fleet that never bumps: it cannot tell"
