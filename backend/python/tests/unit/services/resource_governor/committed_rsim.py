"""Worlds for the committed-memory ledger that the QA generators of ``committed_sim`` cannot draw: a cgroup of any size, records that
finish and give their memory back (late, or in part), a light pool with a landing of its own, several workers in one cgroup, a permit
that says ``land()`` early, late or never, and the adaptive record tick wired in. The real governor and gates on a virtual clock.

World: a cgroup of ``limit`` GiB. Memory = schedule of the others' memory + the records of ``workers`` governors. A record: admitted at ``a``; its memory
rises linearly to ``per`` over ``landing`` s; ``land()`` is said at ``a + land_frac x landing`` (None: never); it is released at
``a + hold`` (None: never); after release its memory falls to ``per x retain`` after ``free_lag`` s. Pools: INDEX_HEAVY always, INDEX_LIGHT
when ``per_l`` > 0. Demand is saturated. Step 0.5 s.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import random

from app.services.resource_governor.controller import ResourceGovernor
from app.services.resource_governor.feedback import DownstreamFeedback
from app.services.resource_governor.models import Pool, ResourceSnapshot

GIB = 1024 ** 3
STEP = 0.5


@dataclass(frozen=True)
class W:
    limit: float
    cpus: float
    start: float
    per_h: float
    landing: float
    land_frac: float | None = 1.0
    hold: float | None = None
    retain: float = 0.0
    free_lag: float = 0.0
    per_l: float = 0.0
    workers: int = 1
    steps: tuple = ()
    horizon: float = 300.0
    hold_jitter: float = 0.0  # +- fraction, deterministic per record index
    landing_l: float | None = None  # the light pool's landing (default: the heavy one's)
    clock_offset: float = 0.0  # the governor's clock reads the world's time plus this (the service's clock is time.monotonic, not 0 at start)
    adaptive: bool = False  # wire a RecordTick (the default mode of the indexing service); it runs every 5 s


class Rec:
    __slots__ = ("a", "per", "landing", "land_at", "rel_at", "permit", "gate", "landed", "released")


def simulate(w: W, variant: str = "", interval: float = 15.0, *, trace: bool = False) -> dict:
    """``variant``: \"\" the governor as shipped; \"noledger\" the ledger replaced by one that reserves nothing; \"admit_all\" the ledger keeps its
    figures but ``admits`` always says yes (the negative control for the gate)."""
    return asyncio.run(_simulate(w, variant, interval, trace))


async def _simulate(w: W, variant: str, interval: float, want_trace: bool) -> dict:
    t = [0.0]
    recs: list[Rec] = []

    def used() -> float:
        now = t[0]
        others = w.start * w.limit + sum(d for t0, d in w.steps if now >= t0)
        tot = max(0.0, others)
        for r in recs:
            if r.rel_at is not None and now >= r.rel_at + w.free_lag:
                # What a record keeps is at most what it had reached when it was released: a release never creates memory.
                tot += min(r.per * w.retain, r.per * min(1.0, max(0.0, r.rel_at - r.a) / r.landing))
            else:
                end = now if r.rel_at is None else min(now, r.rel_at)
                tot += r.per * min(1.0, (end - r.a) / r.landing)
        return tot

    class Probe:
        def snapshot(self) -> ResourceSnapshot:
            u = int(used() * GIB)
            return ResourceSnapshot(cpu_quota=w.cpus, cpu_utilisation=0.3, cpu_throttled_ratio=0.0, cpu_pressure=0.0,
                                    mem_limit_bytes=int(w.limit * GIB), mem_working_set_bytes=u, mem_working_set_raw_bytes=u, source="sim")

    govs = []
    refused = [0]
    leads = []
    for _ in range(w.workers):
        kw = {"feedback": DownstreamFeedback()}  # each governor reads its own: no throttle a test before it left in the default one
        if w.adaptive:
            kw["record_sources"], lead = _record_sources()
            leads.append(lead)
        g = ResourceGovernor(logger=logging.getLogger("rsim"), probe=Probe(), sample_interval=interval, jitter=0.0,
                             clock=lambda: t[0] + w.clock_offset, sleep=asyncio.sleep, worker_count=w.workers, reserve_embedding_cpus=True, **kw)
        # Demand is saturated: every pool reports blocked acquires every interval, so the policy is limited only by its own rules.
        _drain = g._drain_all_demand
        g._drain_all_demand = lambda _d=_drain: {p: replace(d, blocked_acquires=5) for p, d in _d().items()}  # type: ignore[method-assign]
        if variant and hasattr(g, "_committed"):
            if variant == "admit_all":
                g._committed.admits = lambda pool, now: True  # type: ignore[method-assign]
            elif variant == "noledger":
                from app.services.resource_governor.committed_memory import (
                    NoCommittedMemory,
                )
                g._committed = NoCommittedMemory()
        if hasattr(g, "_committed") and variant != "noledger":
            def _adm(pool, now, _f=g._committed.admits):  # noqa: ANN202
                ok = _f(pool, now)
                if not ok:
                    refused[0] += 1
                return ok
            g._committed.admits = _adm  # type: ignore[method-assign]
        govs.append(g)
    has_look = hasattr(govs[0], "_startup_brake_once")
    events = sorted([(interval / 3, "look"), (2 * interval / 3, "look")] * has_look
                    + [(interval * k, "sample") for k in range(1, int(w.horizon / interval) + 1)]
                    + ([(5.0 * k + 2.5, "tick") for k in range(0, int(w.horizon / 5.0))] if w.adaptive else []))
    pools = [(Pool.INDEX_HEAVY, w.per_h)] + ([(Pool.INDEX_LIGHT, w.per_l)] if w.per_l > 0 else [])
    gates = [(g.gate(p), per) for g in govs for p, per in pools]
    n_adm = {Pool.INDEX_HEAVY: 0, Pool.INDEX_LIGHT: 0}
    n_done = {Pool.INDEX_HEAVY: 0, Pool.INDEX_LIGHT: 0}
    refused_mem = 0
    max_inflight_h = 0
    tr = []

    async def admit() -> None:
        nonlocal refused_mem
        for gate, per in gates:
            while gate.in_use < gate.limit:
                permit = await gate.acquire(1, timeout=0)
                if permit is None:
                    break
                r = Rec()
                r.a, r.per, r.permit, r.gate = t[0], per, permit, gate
                r.landing = w.landing if (gate._pool is Pool.INDEX_HEAVY or w.landing_l is None) else w.landing_l
                r.land_at = None if w.land_frac is None else t[0] + w.land_frac * r.landing
                k = n_adm[gate._pool] * (1 if gate._pool is Pool.INDEX_HEAVY else 7) + (0 if gate._pool is Pool.INDEX_HEAVY else 3)  # round 2: jitter keyed per pool, so two governors see the same k-th record
                jit = 1.0 + w.hold_jitter * (((k * 2654435761) % 1000) / 500.0 - 1.0)
                r.rel_at = None if w.hold is None else t[0] + w.hold * jit
                r.landed = r.released = False
                recs.append(r)
                n_adm[gate._pool] += 1

    await admit()
    i, peak, killed = 0, 0.0, None
    by150 = done150 = 0
    while t[0] <= w.horizon:
        for r in recs:
            if not r.landed and not r.released and r.land_at is not None and r.land_at <= t[0]:
                r.permit.land()
                r.landed = True
                for lead in leads:
                    lead.observe(t[0] - r.a)
            if not r.released and r.rel_at is not None and r.rel_at <= t[0]:
                r.gate.release(held_seconds=t[0] - r.a, permit=r.permit)
                r.released = True
                n_done[r.gate._pool] += 1
        while i < len(events) and events[i][0] <= t[0]:
            for g in govs:
                if events[i][1] == "look":
                    await g._startup_brake_once()
                elif events[i][1] == "tick":
                    await g.record_tick()
                else:
                    await g._sample_once()
            if want_trace:
                g0 = govs[0]
                led = getattr(g0, "_committed", None)
                tr.append((events[i][0], events[i][1][0], g0.limit(Pool.INDEX_HEAVY), gates[0][0].in_use, round(used() / w.limit, 3),
                           round(getattr(led, "ratio", 0.0), 2) if led else None,
                           round(led.outstanding_bytes(t[0]) / GIB, 2) if led else None))
            i += 1
        await admit()
        max_inflight_h = max(max_inflight_h, sum(g.in_use for g, _ in gates if g._pool is Pool.INDEX_HEAVY))
        ratio = used() / w.limit
        peak = max(peak, ratio)
        if ratio >= 1.0 and killed is None:
            killed = t[0]
        if t[0] <= 150.0:
            by150 = sum(n_adm.values())
            done150 = sum(n_done.values())
        t[0] += STEP
    led = getattr(govs[0], "_committed", None)
    for g in govs:
        g.close()
    modes = [getattr(g, "record_mode", "?") for g in govs]
    out = {"mode": modes[0], "killed_at": killed, "peak": round(peak, 3), "adm_h": n_adm[Pool.INDEX_HEAVY], "adm_l": n_adm[Pool.INDEX_LIGHT],
           "done_h": n_done[Pool.INDEX_HEAVY], "done_l": n_done[Pool.INDEX_LIGHT], "by150": by150, "done150": done150,
           "refused_mem": refused[0], "max_h": max_inflight_h, "ratio": round(getattr(led, "ratio", 0.0), 2) if led else None, "ledger": led}
    if want_trace:
        out["trace"] = tr
    return out


# ---------------- generators (reviewer's own; fresh seeds) ----------------
def gen(kind: str, rng: random.Random) -> W:
    cpus = rng.choice([2.0, 4.0, 8.0, 16.0])
    limit = rng.choice([4.0, 6.5, 8.0, 12.0, 16.0])
    if kind == "A":  # author-like envelope but own stream: never finish, land at full
        st = [(round(rng.uniform(1, 60), 1), -round(rng.uniform(0.05, 0.5) * limit, 2))] if rng.random() < 0.5 else []
        return W(limit, cpus, round(rng.uniform(0.40, 0.97), 3), round(rng.uniform(0.05, 0.8), 3), round(rng.uniform(8, 90), 1), steps=tuple(st))
    if kind == "B":  # outside the envelope: big records, long landing, land() early or never, never finish
        st = []
        if rng.random() < 0.6:
            t1 = round(rng.uniform(1, 80), 1)
            r = round(rng.uniform(0.05, 0.5) * limit, 2)
            st.append((t1, -r))
            if rng.random() < 0.6:
                st.append((round(t1 + rng.uniform(5, 150), 1), round(r * rng.uniform(0.5, 1.0), 2)))
        return W(limit, cpus, round(rng.uniform(0.40, 0.95), 3), round(rng.uniform(0.3, 1.6), 3), round(rng.uniform(30, 240), 1),
                 land_frac=rng.choice([None, 0.1, 0.3, 1.0]), steps=tuple(st))
    if kind == "C":  # records finish: hold, retention, free lag, light pool too, other processes' steps
        st = []
        if rng.random() < 0.5:
            t1 = round(rng.uniform(1, 80), 1)
            r = round(rng.uniform(0.05, 0.4) * limit, 2)
            st.append((t1, -r))
            if rng.random() < 0.7:
                st.append((round(t1 + rng.uniform(5, 120), 1), r))
        landing = round(rng.uniform(5, 120), 1)
        return W(limit, cpus, round(rng.uniform(0.30, 0.92), 3), round(rng.uniform(0.05, 1.2), 3), landing,
                 land_frac=rng.choice([None, 0.2, 1.0]), hold=round(landing * rng.uniform(0.6, 4.0), 1), retain=rng.choice([0.0, 0.0, 0.2, 0.5]),
                 free_lag=rng.choice([0.0, 0.0, 10.0, 25.0]), per_l=rng.choice([0.0, 0.02, 0.1]), steps=tuple(st), horizon=450.0, hold_jitter=0.3)
    raise ValueError(kind)


def _record_sources():  # noqa: ANN202
    from app.services.llm_gateway.embed_window import Headroom, KeyReading, KeysReading
    from app.services.resource_governor.record_wiring import RecordSources
    from app.services.resource_governor.signals import RecordLeadMeter, VectorWriteStats

    class Keys:
        """One rate-limited key with plenty of headroom: the provider never binds, so memory is what limits the pools."""

        def __init__(self) -> None:
            self.admissions = 0

        def snapshot(self) -> KeysReading:
            self.admissions += 20
            headroom = Headroom(
                share=0.3, tpm_share=0.3, rpm_share=None, slot_wait_s=0.0, slot_waits=0, byte_wait_s=0.0, byte_waits=0,
                bucket_wait_s=0.0, bucket_waits=0, waiting_batches=0, admissions=self.admissions, zero_wait_admissions=self.admissions,
                window=8, in_use=1,
            )
            return KeysReading((KeyReading("key", headroom, 4, True),))

    lead = RecordLeadMeter()
    return RecordSources(keys=Keys(), lead=lead, writes=VectorWriteStats(), feedback=DownstreamFeedback()), lead
