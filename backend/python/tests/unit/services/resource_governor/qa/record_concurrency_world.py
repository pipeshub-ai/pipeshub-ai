"""Closed-loop worlds for the per-pool record-concurrency controller (stdlib only).

One simulated process (or several, on one shared rate bucket) takes records, each of which has a lead
time (download and parse, memory ramping), then sends embedding batches through a token bucket. A
controller sets how many records each pool holds. The worlds model late-landing memory, a provider
limit the product does not know about, a cluster lease, staggered joins and a memory step.

``LegacyReleaseController`` keeps the first design (probing release, latency path without a limit)
as a negative control. The adapter that drives the real controller is ``PoolAdapter``.
"""

from __future__ import annotations

import math
import random
import statistics
from dataclasses import dataclass, replace

from app.services.resource_governor.memory_ratio import observed_ratio
from app.services.resource_governor.record_concurrency import (
    ControllerConfig,
    KeySignals,
    PoolConfig,
    PoolController,
    PoolSignals,
    cap_growth,
)

DT = 0.1
T = 5.0
SAMPLE = 15.0
TARGET_SHARE = 0.85
BATCH = 700
WMAX = 128
MEM_SOFT, MEM_HARD = 0.70, 0.80
K_DECAY, K_GATE = 0.98, 0.5


def landed_ratio_signal(mem_above_idle: float, held: int, unlanded: int, ws: float, unlanded_held_gb: float) -> float:
    """``observed_ratio`` over the records that have landed.

    ``observed_ratio`` leaves the unlanded records out by taking them to hold their declared size already. They may hold less (or
    nothing), so their actual memory is taken out of the numerator and their declared size put back, and what it divides is exactly
    the memory of the landed records."""
    declared_unlanded = unlanded * ws
    return observed_ratio(mem_above_idle - unlanded_held_gb + declared_unlanded, held * ws, declared_unlanded)


@dataclass
class Rec:
    t_adm: float
    lead: float
    mem_full: float
    tokens: int
    phase: str = "lease"
    prep_end: float = 0.0
    to_send: int = 0
    in_flight: int = 0
    lead_end: float = 0.0
    leased: bool = False
    warm: bool = False  # one of the first records the pool admitted
    t_permit: float = 0.0  # when the pool admitted it (its lease wait and its lead both come after)


@dataclass
class Spec:
    lead_mean: float = 0.0
    lead_sigma: float = 0.0
    tokens_mean: float = 37_100
    start: float = 0.0  # when the process starts taking records
    ceiling: int = 64
    operator: int | None = None
    mem_limit: float = 8.0
    idle: float = 2.5
    ws: float = 0.02
    k_true: float = 1.6
    k_sigma: float = 0.0
    fixed: int | None = None
    l0: int = 2
    controller: str = "adaptive"  # adaptive | today (the policy's own growth law)
    backlog: bool = True  # False: the pool has no work (its controller still runs)
    today_ceiling: int = 24
    today_l0: int = 0
    floor: int = 2


@dataclass
class World:
    base: float
    per_tok: float
    prep: float
    tpm: float | None  # configured limit
    procs: list[Spec]
    hidden_tpm: float | None = None  # provider-enforced limit with nothing configured
    duration: float = 600.0
    lease: int | None = None  # cluster lease limit
    per_record_conc: int | None = None  # no-limit path: batches per record at once
    ledger: bool = True
    mem_step: tuple[float, float] | None = None
    idle_known: bool = True
    window: str = "fixed"  # fixed: 128 in flight | recompute: the embed window resizes itself every second
    hidden_schedule: tuple | None = (
        None  # ((from second, provider tokens per minute or None), ...)
    )


class LegacyReleaseController:
    """First design: probing release and a latency law when no limit is configured (negative control)."""

    def __init__(self, sp: Spec) -> None:
        self.L = sp.l0
        self.floor = 2
        self.ceiling = min(sp.ceiling, sp.operator) if sp.operator else sp.ceiling
        self.holdoff = 0
        self.bound_once = False
        self.over = 0
        self.released_from = None
        self.released_at = -1e9
        self.release_floor = 0
        self.last_grow = -1e9
        self.lead_est = 0.0
        self.lat_floor = None
        self.rate_before = None
        self.vegas_done = False
        self.reason = "start"
        self.releases = 0
        self.prev_grow = -1e9
        self._grew = False

    # ---- the interface the world drives
    @property
    def limit(self) -> int:
        return self.L

    def policy_shrunk(self, now, throttled, before, after) -> None:
        self.L = min(self.L, after)
        self.holdoff = max(self.holdoff, 2)
        self.bound_once = False

    def tick(self, now, s, has_limit, target) -> bool:
        before = self.L
        lds = s.get("leads", ())
        if lds:
            med = statistics.median(lds)
            self.lead_est = (
                med if not self.lead_est else 0.7 * self.lead_est + 0.3 * med
            )
        self.step(now, s, has_limit, target)
        self._grew = self.L > before
        return False

    def commit(self, applied) -> None:
        if applied < self.L:
            self.L = applied
            if self._grew:
                self.last_grow = self.prev_grow
                self._grew = False
                self.reason = "memory_target"

    def cap_growth(self, current, proposed) -> int:
        return proposed

    def pressure(self, value, reason, holdoff) -> None:
        self.L = min(self.L, value)
        self.reason = reason
        self.holdoff = max(self.holdoff, holdoff)
        self.bound_once = False
        self.release_floor = 0
        self.released_from = None
        self.rate_before = None
        self.vegas_done = False

    def step(self, now, s, has_limit, target) -> None:
        L = self.L
        if s["mem"] >= MEM_HARD:
            return self.pressure(max(self.floor, L // 2), "mem_hard", 4)
        soft = (
            "mem_soft"
            if s["mem"] >= MEM_SOFT
            else ("rate_throttled" if s["throttles"] else None)
        )
        if soft:
            if self.holdoff == 0:
                return self.pressure(max(self.floor, math.floor(0.75 * L)), soft, 2)
            self.holdoff -= 1
            self.reason = soft
            return None
        room = s["room"]
        if room is None:
            self.reason = "unknown"  # a missing signal means hold
            return None
        if room < 0:
            self.L = min(L, max(self.floor, math.floor(0.75 * L), L + room))
            self.reason = "ledger"
            return None
        if self.holdoff > 0:
            self.holdoff -= 1
            self.reason = "holdoff"
            return None
        if room == 0:
            self.reason = "ledger"
            return None
        if s["in_use"] < L:
            self.reason = "supply"
            return None
        if now - self.last_grow < max(T, self.lead_est):
            self.reason = "landing"
            return None
        if has_limit:
            rate, wait = s["rate"], s["wait"]
            if wait >= 0.25:
                self.bound_once = True
            if wait >= 2.0 and rate >= 0.95 * target:
                self.over += 1
                if self.over >= 6 and L - 1 >= max(self.floor, self.release_floor):
                    self.over = 0
                    self.released_from, self.released_at = L, now
                    self.L = L - 1
                    self.releases += 1
                    self.reason = "surplus"
                else:
                    self.reason = "rate_bound"
                return None
            self.over = 0
            short = wait < 0.25 and rate < 0.97 * target and not s["capped"]
            if not short:
                self.reason = (
                    "rate_bound"
                    if wait >= 0.25
                    else ("window" if s["capped"] else "at_target")
                )
                return None
            if self.released_from is not None and now - self.released_at <= 180:
                self.release_floor = max(self.release_floor, self.released_from)
                self.released_from = None
            factor = (
                1.0
                if self.bound_once
                else min(2.0, 0.97 * target / max(rate, target / 16))
            )
        else:
            lat = s["lat"]
            if lat is None:
                self.reason = "unknown"
                return None
            self.lat_floor = (
                lat if self.lat_floor is None else min(self.lat_floor * 1.002, lat)
            )
            ratio = lat / self.lat_floor
            if ratio > 2.0:
                self.L = max(self.floor, L - max(1, L // 8))
                self.reason = "latency"
                return None
            if self.rate_before is not None and s["rate"] < 1.05 * self.rate_before:
                self.vegas_done = True
            if ratio > 1.3 or self.vegas_done:
                self.reason = "latency" if ratio > 1.3 else "no_gain"
                if self.vegas_done and now - self.last_grow > 120:
                    self.vegas_done = False
                    self.rate_before = None
                return None
            factor = 2.0 if self.rate_before is None else 1.25
            self.rate_before = s["rate"]
        new = min(max(L + 1, math.ceil(L * factor)), L + room, self.ceiling)
        if new <= L:
            self.reason = "ceiling" if L >= self.ceiling else "ledger"
            return None
        self.L = new
        self.last_grow = now
        self.reason = "grow"
        return None


def run(w: World, seed: int, make, trace_every: float | None = None) -> dict:
    rng = random.Random(seed)
    ordinal = [0] * len(w.procs)
    P = len(w.procs)
    ctl = [make(sp) for sp in w.procs]
    pool = [
        sp.fixed
        if sp.fixed is not None
        else (
            sp.today_l0 or max(2, sp.today_ceiling // 2)
            if sp.controller == "today"
            else sp.l0
        )
        for sp in w.procs
    ]
    today_step = [1] * P
    deferred = [False] * P
    cooldown = [-1e9] * P
    policy_cap = [None] * P
    zero_w = [0] * P
    n_w = [0] * P
    sum_w = [0.0] * P
    k_hat = [1.0] * P
    recs: list[list[Rec]] = [[] for _ in range(P)]
    queues: list[list] = [
        [] for _ in range(P)
    ]  # batches waiting for the bucket: (rec, enq)
    inflight: list = []  # (done_t, p, rec, lat, ok)
    retryq: list = []  # (ready_t, p, rec, enq)
    pin = [0] * P
    W = [WMAX if w.window == "fixed" else 1] * P
    w_rate = [0.0] * P
    w_hold = [0.0] * P
    w_admits = [0] * P
    w_sat = [False] * P
    w_waits = [[] for _ in range(P)]
    w_idle = [0] * P
    Wlog = [[] for _ in range(P)]
    target = TARGET_SHARE * w.tpm / 60 if w.tpm else None
    bucket = target or 0.0
    hidden_rate = w.hidden_tpm / 60 if w.hidden_tpm else None
    hbucket = hidden_rate * 10 if hidden_rate else 0.0  # provider allows a 10 s burst
    rr = 0
    adm = [0.0] * P
    waits = [[] for _ in range(P)]
    lats = [[] for _ in range(P)]
    leads = [[] for _ in range(P)]
    thr5 = [0] * P
    thr15 = [0] * P
    rate = [0.0] * P
    sec = [0.0] * P
    series = [[] for _ in range(P)]
    Ls = [[] for _ in range(P)]
    pools = [[] for _ in range(P)]
    reasons = [[] for _ in range(P)]
    mem_peak = [0.0] * P
    over_hard = [0.0] * P
    oom = [0] * P
    first_oom = [None] * P
    n429 = 0
    nsent = 0
    waitlog = [[] for _ in range(P)]
    lease_held = 0
    offs = [rng.uniform(0, SAMPLE) for _ in range(P)]
    next_tick = [T + rng.uniform(0, T) for _ in range(P)]
    next_sample = [offs[p] + SAMPLE for p in range(P)]
    next_sec = 1.0
    extra = 0.0
    t = 0.0
    out_trace = []

    def mem_of(p) -> float:
        sp = w.procs[p]
        m = sp.idle + extra + pin[p] * 0.6 / 1024
        for r in recs[p]:
            if not r.leased:
                continue
            frac = 1.0 if r.lead <= 0 else min(1.0, (t - r.t_adm) / r.lead)
            m += r.mem_full * frac
        return m

    def room_of(p, mem_now) -> int | None:
        sp = w.procs[p]
        if not w.ledger:
            return 10**6
        if not w.idle_known:
            return None
        soft = MEM_SOFT * sp.mem_limit
        static = soft - sp.idle - k_hat[p] * len(recs[p]) * sp.ws
        dynamic = soft - mem_now
        return math.floor(min(static, dynamic) / (k_hat[p] * sp.ws))

    while t < w.duration:
        if w.mem_step and t >= w.mem_step[0]:
            extra = w.mem_step[1]
        # admit records up to the pool limit (index permit first, lease after)
        for p, sp in enumerate(w.procs):
            if t < sp.start or not sp.backlog:
                continue
            while len(recs[p]) < pool[p]:
                rr_ = random.Random(seed * 1000003 + p * 7919 + ordinal[p])
                ordinal[p] += 1
                lead = 0.0
                if sp.lead_mean > 0:
                    lead = rr_.lognormvariate(
                        math.log(sp.lead_mean) - sp.lead_sigma**2 / 2, sp.lead_sigma
                    )
                k = sp.k_true * (
                    rr_.lognormvariate(-(sp.k_sigma**2) / 2, sp.k_sigma)
                    if sp.k_sigma
                    else 1.0
                )
                tok = max(
                    BATCH,
                    int(rr_.lognormvariate(math.log(sp.tokens_mean) - 0.045, 0.3)),
                )
                rec_ = Rec(t, lead, k * sp.ws, tok)
                rec_.prep_u = rr_.uniform(0.8, 1.2)
                rec_.warm = ordinal[p] <= sp.l0
                rec_.t_permit = t
                recs[p].append(rec_)
        order = list(range(P))
        rng.shuffle(order)
        for p in order:
            for r in recs[p]:
                if r.phase == "lease" and (w.lease is None or lease_held < w.lease):
                    lease_held += 1
                    r.leased = True
                    r.t_adm = t
                    r.lead_end = t + r.lead
                    r.phase = "lead"
                if r.phase == "lead" and t >= r.lead_end:
                    r.phase = "prep"
                    r.prep_end = t + w.prep * r.prep_u
                    r.embed_ready = r.prep_end
                if r.phase == "prep" and t >= r.prep_end:
                    r.phase = "embed"
                    r.to_send = math.ceil(r.tokens / BATCH)
                    leads[p].append(t - r.t_permit)  # admission to the first embedding batch: the lease wait, the lead and the prep
                if r.phase == "embed":
                    cap = w.per_record_conc or WMAX
                    while r.to_send > 0 and pin[p] < W[p] and r.in_flight < cap:
                        r.to_send -= 1
                        r.in_flight += 1
                        pin[p] += 1
                        queues[p].append((r, t))
                        if pin[p] >= W[p]:
                            w_sat[p] = True
        # retries come back
        keep = []
        for ready, p, r, enq in retryq:
            if t >= ready:
                queues[p].insert(0, (r, enq))
            else:
                keep.append((ready, p, r, enq))
        retryq = keep
        if target is not None:
            bucket = min(target, bucket + target * DT)
        if w.hidden_schedule:
            scheduled = [v for (ts, v) in w.hidden_schedule if t >= ts][-1]
            hidden_rate = scheduled / 60 if scheduled else None
        if hidden_rate:
            hbucket = min(hidden_rate * 10, hbucket + hidden_rate * DT)
        while True:
            ready = [(rr + i) % P for i in range(P) if queues[(rr + i) % P]]
            if not ready:
                break
            q = ready[0]
            if target is not None and bucket < BATCH:
                break
            rr = (q + 1) % P
            r, enq = queues[q].pop(0)
            if target is not None:
                bucket -= BATCH
            lat = w.base + w.per_tok * BATCH
            ok = True
            nsent += 1
            if hidden_rate:
                if hbucket >= BATCH:
                    hbucket -= BATCH
                else:
                    ok = False
                    lat = 0.2
            inflight.append((t + lat, q, r, lat, ok, enq))
            if ok:
                waits[q].append(t - enq)
                n_w[q] += 1
                sum_w[q] += t - enq
                zero_w[q] += (t - enq) < 1e-9
                w_waits[q].append(t - enq)
                w_admits[q] += 1
                waitlog[q].append((t, t - enq))
                adm[q] += BATCH
                sec[q] += BATCH
        still = []
        for item in inflight:
            done, p, r, lat, ok, enq = item
            if t < done:
                still.append(item)
                continue
            if ok:
                r.in_flight -= 1
                pin[p] -= 1
                lats[p].append(t - enq)
                w_hold[p] = lat if w_hold[p] <= 0 else 0.8 * w_hold[p] + 0.2 * lat
            else:
                n429 += 1
                thr5[p] += 1
                thr15[p] += 1
                retryq.append((t + rng.uniform(1.0, 3.0), p, r, enq))
        inflight = still
        for p in range(P):
            done = [
                r
                for r in recs[p]
                if r.phase == "embed" and r.to_send == 0 and r.in_flight == 0
            ]
            if done:
                lease_held -= len(done) if w.lease is not None else 0
                recs[p] = [
                    r
                    for r in recs[p]
                    if not (r.phase == "embed" and r.to_send == 0 and r.in_flight == 0)
                ]
        if w.lease is None:
            lease_held = 0
        for p, sp in enumerate(w.procs):
            m = mem_of(p) / sp.mem_limit
            mem_peak[p] = max(mem_peak[p], m)
            if m >= MEM_HARD:
                over_hard[p] += DT
            if m >= 1.0:
                oom[p] += 1
                if first_oom[p] is None:
                    first_oom[p] = t
        if t >= next_sec and w.window == "recompute":
            for p in range(P):
                inst = w_admits[p] / 1.0
                w_rate[p] += (1 - math.exp(-1 / 30.0)) * (inst - w_rate[p])
                ws2 = sorted(w_waits[p])
                p50w = ws2[len(ws2) // 2] if ws2 else 0.0
                sat = w_sat[p] or pin[p] >= W[p]
                binding = w_admits[p] >= 1 and sat and p50w < 1.0
                loaded = w_admits[p] >= 1 and sat
                rt = max(w_rate[p], inst) if loaded else w_rate[p]
                formula = math.ceil(1.5 * rt * w_hold[p])
                little = (
                    math.ceil(1.2 * (target / BATCH) * w_hold[p])
                    if (target and w_hold[p] > 0)
                    else 0
                )
                busy = w_admits[p] >= 1 or pin[p] > 0
                w_idle[p] = 0 if busy else w_idle[p] + 1
                tgt = formula
                if binding:
                    tgt = max(formula, math.ceil(1.5 * W[p]), little)
                elif w_idle[p] < 5:
                    tgt = max(formula, min(W[p], little))
                W[p] = max(1, min(WMAX, tgt))
                w_admits[p] = 0
                w_waits[p] = []
                w_sat[p] = pin[p] >= W[p]
                Wlog[p].append(W[p])
        if t >= next_sec:
            for p in range(P):
                series[p].append(sec[p])
                sec[p] = 0.0
            next_sec += 1.0
        for p, sp in enumerate(w.procs):
            if sp.fixed is not None or t < sp.start:
                continue
            c = ctl[p]
            mem_now = mem_of(p)
            mfrac = mem_now / sp.mem_limit
            # ---- the 15 s policy sample: its brakes, and its own growth for a pool the controller defers
            if t >= next_sample[p]:
                next_sample[p] += SAMPLE
                rsv = len(recs[p]) * sp.ws
                soft = MEM_SOFT * sp.mem_limit
                k = 1.0
                if rsv > 0 and soft - mem_now < K_GATE * (soft - sp.idle):
                    k = max(1.0, (mem_now - sp.idle) / rsv)
                k_hat[p] = max(k, 1.0, K_DECAY * k_hat[p])
                room = room_of(p, mem_now)
                cap = pool[p] if room is None else len(recs[p]) + room
                policy_cap[p] = None if room is None else cap
                had_thr = bool(thr15[p])
                pre = pool[p]
                shrink = None
                if mfrac >= MEM_HARD:
                    shrink, cd = max(sp.floor, pool[p] // 2), 60.0
                elif thr15[p] and (
                    sp.controller != "adaptive"
                    or getattr(c, "policy_halves_throttles", False)
                ):
                    shrink, cd = max(sp.floor, pool[p] // 2), 60.0
                elif mfrac >= MEM_SOFT:
                    shrink, cd = max(sp.floor, pool[p] - 1), 30.0
                elif w.ledger and room is not None and pool[p] > cap:
                    shrink, cd = (
                        max(cap, pool[p] - max(1, (pool[p] - cap) // 2), sp.floor),
                        30.0,
                    )
                thr15[p] = 0
                if shrink is not None:
                    if shrink < pool[p] or True:
                        pool[p] = min(pool[p], shrink)
                        cooldown[p] = t + cd
                        today_step[p] = 1
                        if sp.controller == "adaptive":
                            c.policy_shrunk(t, had_thr, pre, pool[p])
                elif (
                    t >= cooldown[p]
                    and len(recs[p]) >= 0.7 * pool[p]
                    and (sp.controller == "today" or deferred[p])
                ):
                    grown = min(
                        sp.today_ceiling if sp.controller == "today" else sp.ceiling,
                        cap,
                        pool[p] + today_step[p],
                    )
                    pool[p] = (
                        c.cap_growth(pool[p], grown)
                        if sp.controller == "adaptive"
                        else grown
                    )
                    today_step[p] *= 2
            if sp.controller != "adaptive":
                if t >= next_tick[p]:
                    next_tick[p] += T
                    pools[p].append((t, pool[p]))
                continue
            # ---- the 5 s tick
            if t >= next_tick[p]:
                next_tick[p] += T
                rate[p] += (1 - math.exp(-T / 10.0)) * (adm[p] / T - rate[p])
                ws_ = sorted(waits[p])
                p50 = ws_[len(ws_) // 2] if ws_ else 0.0
                # memory per declared record is read over the records that have landed; those still in their lead
                # have only part of their memory in, and counting them would read the ratio low
                n_landed = sum(r.phase in ("prep", "embed") for r in recs[p])
                slotq = sum(r.to_send for r in recs[p] if r.phase == "embed")
                lw = max(
                    [t - r.t_adm for r in recs[p] if r.phase == "lease"], default=0.0
                )
                sig_extra = {
                    "pool": pool[p],
                    "queued": len(queues[p]) + slotq,
                    "mean_wait": (sum_w[p] / n_w[p] if n_w[p] else 0.0),
                    "zero_frac": (zero_w[p] / n_w[p] if n_w[p] else None),
                    "lease_wait": lw,
                    "cooling": t < cooldown[p],
                    "blocked": int(sp.backlog and len(recs[p]) >= pool[p]),
                    "k_obs": landed_ratio_signal(
                        mem_now - sp.idle,
                        len(recs[p]),
                        len(recs[p]) - n_landed,
                        sp.ws,
                        sum(
                            r.mem_full * (1.0 if r.lead <= 0 else min(1.0, (t - r.t_adm) / r.lead))
                            for r in recs[p]
                            if r.leased and r.phase == "lead"
                        ),
                    ),
                    "unlanded": len(recs[p]) - n_landed,
                    "warm_unlanded": sum(
                        r.warm and r.phase in ("lease", "lead", "prep") for r in recs[p]
                    ),
                    "k_hat": k_hat[p],
                    "adm_n": n_w[p],
                    "zero_n": zero_w[p],
                    "leads": tuple(leads[p]),
                    "dyn": (MEM_SOFT * sp.mem_limit - mem_now),
                    "ws": sp.ws,
                }
                n_w[p] = 0
                sum_w[p] = 0.0
                zero_w[p] = 0
                sig = {
                    "mem": mfrac,
                    "throttles": thr5[p],
                    "room": room_of(p, mem_now),
                    "in_use": len(recs[p]),
                    "rate": rate[p],
                    "wait": p50,
                    "capped": (pin[p] >= WMAX),
                    "lat": (statistics.fmean(lats[p]) if lats[p] else None),
                }
                sig.update(sig_extra)
                deferred[p] = c.tick(t, sig, w.tpm is not None, target)
                cap_ = policy_cap[p] if policy_cap[p] is not None else 10**9
                if not deferred[p]:
                    pool[p] = (
                        min(c.limit, cap_)
                        if t >= cooldown[p]
                        else min(pool[p], c.limit)
                    )
                c.commit(pool[p])
                adm[p] = 0.0
                waits[p] = []
                lats[p] = []
                leads[p] = []
                thr5[p] = 0
                Ls[p].append((t, c.limit))
                pools[p].append((t, pool[p]))
                reasons[p].append((t, c.reason))
                if trace_every and int(t) % int(trace_every) < T:
                    out_trace.append(
                        (
                            round(t),
                            p,
                            c.limit,
                            pool[p],
                            len(recs[p]),
                            c.reason,
                            round(mfrac, 2),
                            round(p50, 2),
                            round(rate[p]),
                            round(k_hat[p], 2),
                        )
                    )
        t += DT
    nominal = (w.tpm or w.hidden_tpm or 1e6) / 60
    res = {"n429": n429, "nsent": nsent, "procs": []}
    for p, sp in enumerate(w.procs):
        half = int(max(w.duration / 2, sp.start + (w.duration - sp.start) / 2))
        s = series[p][half:]
        r_ = statistics.fmean(s) if s else 0.0
        pl = [v for (tt, v) in pools[p] if tt >= half]
        cov = (
            statistics.pstdev(pl) / statistics.fmean(pl)
            if pl and statistics.fmean(pl)
            else 0.0
        )
        t80 = None
        for i in range(9, len(series[p])):
            if statistics.fmean(series[p][i - 9 : i + 1]) >= 0.8 * nominal:
                t80 = i
                break
        wl = sorted(x for (tt, x) in waitlog[p] if tt >= half)
        res["procs"].append(
            {
                "pct": round(100 * r_ / nominal, 1),
                "L": round(statistics.fmean(pl), 1) if pl else pool[p],
                "Lmax": max(pl) if pl else pool[p],
                "cov": round(cov, 3),
                "t80": t80,
                "mem_peak": round(mem_peak[p], 3),
                "over_hard_s": round(over_hard[p], 1),
                "oom": oom[p],
                # the pool was raised by the controller after warm start and before the first out-of-memory
                "grew_before_oom": first_oom[p] is not None
                and any(tt < first_oom[p] for tt, why in reasons[p] if why == "grow"),
                "reason": ctl[p].reason,
                "wait_p50": round(wl[len(wl) // 2], 2) if wl else None,
                "wait_p95": round(wl[int(len(wl) * 0.95)], 2) if wl else None,
                "k_hat": round(k_hat[p], 2),
            }
        )
    res["total_pct"] = round(sum(x["pct"] for x in res["procs"]), 1)
    rates = [x["pct"] for x in res["procs"]]
    res["jain"] = (
        round(sum(rates) ** 2 / (len(rates) * sum(x * x for x in rates)), 3)
        if any(rates)
        else None
    )
    res["trace"] = out_trace
    res["W"] = [
        round(statistics.fmean(x[len(x) // 2 :]), 1) if x else None for x in Wlog
    ]
    res["reasons"] = reasons
    res["Ls"] = Ls
    res["pools"] = pools
    res["series"] = series
    return res


RUN4 = {"base": 4.0, "per_tok": 0.02e-3}
SLOW = {"base": 2.5, "per_tok": 0.5e-3}


# ---------------------------------------------------------------------------------------------
# Adapter: drives the real PoolController through its public interface.
# ---------------------------------------------------------------------------------------------
class PoolAdapter:
    """Drives the real ``PoolController`` through its public interface only."""

    releases = 0
    settings = ControllerConfig(mem_soft=MEM_SOFT, mem_hard=MEM_HARD)
    sizer = None  # None: the controller's own memory sizing

    def __init__(self, sp: Spec) -> None:
        ceiling = min(sp.ceiling, sp.operator) if sp.operator else sp.ceiling
        extra = {"memory_sizer": self.sizer} if self.sizer else {}
        config = PoolConfig(
            initial=sp.l0, floor=min(sp.floor, ceiling), ceiling=ceiling
        )
        self.ctl = PoolController(config, self.settings, **extra)

    @property
    def limit(self) -> int:
        return self.ctl.limit

    @property
    def reason(self) -> str:
        return self.ctl.reason

    def policy_shrunk(
        self, now: float, throttled: bool, before: int, after: int
    ) -> None:
        self.ctl.on_policy_shrink(now, before, after)

    def commit(self, applied: int) -> None:
        self.ctl.commit(applied)

    def cap_growth(self, current: int, proposed: int) -> int:
        return cap_growth(self.ctl.growth_threshold, current, proposed)

    def signals(self, now, s, has_limit, target) -> PoolSignals:
        keys = ()
        if has_limit:
            keys = (
                KeySignals(
                    limited=True,
                    share=s["rate"] / target,
                    admissions=s["adm_n"],
                    zero_wait_admissions=s["zero_n"],
                    waiting_batches=s["queued"],
                    capped=s["capped"],
                ),
            )
        pool = max(1, s["pool"])
        return PoolSignals(
            now=now,
            in_use=s["in_use"],
            keys=keys,
            mem_raw=s["mem"],
            throttles=s["throttles"],
            room=s["room"],
            blocked_acquires=s["blocked"],
            utilisation=s["in_use"] / pool,
            lease_wait=s["lease_wait"],
            cooling=s["cooling"],
            new_leads=tuple(s["leads"]),
            dynamic_headroom=s["dyn"],
            declared_per_record=s["ws"],
            k_hat=s["k_hat"],
            k_obs=s["k_obs"],
            unlanded=s["unlanded"],
            # What the committed-memory ledger holds for the records admitted and not yet landed: here, each at the pool's ratio
            outstanding_gb=s["unlanded"] * s["ws"] * max(s["k_hat"] or 1.0, s["k_obs"], 1.0),
            warm_unlanded=s["warm_unlanded"],
            registry_limit=s["pool"],
        )

    def tick(self, now, s, has_limit, target) -> bool:
        return self.ctl.step(self.signals(now, s, has_limit, target)).defer


def ledger_step_limit(s: PoolSignals, room: int) -> int:
    """A sizer that trusts the ledger room alone (the design before observed-memory sizing)."""
    return room


class UnsafeGrowthAdapter(PoolAdapter):
    """Negative control: growth sized by the ledger room alone, with no wait for the warm-start records to land."""

    sizer = staticmethod(ledger_step_limit)

    def signals(self, now, s, has_limit, target) -> PoolSignals:
        return replace(super().signals(now, s, has_limit, target), warm_unlanded=0)


class PolicyAlsoHalvesAdapter(PoolAdapter):
    """Negative control: two reactors. The controller cuts on a throttle and the resource policy halves the same pool at its sample."""

    policy_halves_throttles = True


class ThrottleBlindAdapter(PoolAdapter):
    """Negative control: never sees a provider throttle (and the policy does not halve its pool either)."""

    def signals(self, now, s, has_limit, target) -> PoolSignals:
        return replace(super().signals(now, s, has_limit, target), throttles=0)


class QueueBlindAdapter(PoolAdapter):
    """Negative control: never counts a key as bound and never reads its share (always short)."""

    def signals(self, now, s, has_limit, target) -> PoolSignals:
        sig = super().signals(now, s, has_limit, target)
        n = max(1, s["adm_n"])
        return replace(
            sig,
            keys=tuple(
                replace(
                    k,
                    waiting_batches=0,
                    admissions=n,
                    zero_wait_admissions=n,
                    share=0.0,
                )
                for k in sig.keys
            ),
        )


class FixedAdapter:
    """Negative control: a pool that never moves (``Spec.l0`` records)."""

    releases = 0
    reason = "fixed"

    def __init__(self, sp: Spec) -> None:
        self.limit = sp.l0

    def policy_shrunk(self, now, throttled, before, after) -> None:
        pass

    def tick(self, now, s, has_limit, target) -> bool:
        return False

    def commit(self, applied) -> None:
        pass

    def cap_growth(self, current, proposed) -> int:
        return proposed


def nightly_seeds(world: tuple, count: int, replay_file: str | None = None, *, draw=None) -> list[int] | None:
    """The seeds a nightly late-memory world runs: *count* fresh random ones, or, when *replay_file* (a seeds file the nightly job
    uploaded: ``{"world": ..., "seeds": [...]}``) is given, the saved seeds of that world. ``None`` when the file is another
    world's, so a replay runs only the world it was taken from, under the same assertions as a fresh draw."""
    import json
    import random

    if replay_file:
        saved = json.loads(open(replay_file).read())
        return [int(x) for x in saved["seeds"]] if tuple(saved["world"]) == tuple(world) else None
    rng = draw or random.SystemRandom()
    return [rng.randrange(10**7, 10**9) for _ in range(count)]
