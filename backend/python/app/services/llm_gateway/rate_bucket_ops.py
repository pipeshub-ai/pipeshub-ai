"""The operations of the shared rate bucket, in pure Python.

``step`` is the whole rule set: the PostgreSQL engine runs it inside an advisory-locked transaction, and it is the reference
model for the Lua text in ``rate_bucket_lua`` (a differential test feeds both the same random operation sequences and
compares replies and stored strings).

Every value is a float of microseconds or a count. The bucket is a generic cell-rate algorithm per dimension (requests and
tokens): ``tr`` / ``tt`` is the theoretical arrival time of the next unit, ``B`` the burst allowance and ``H`` the head room
a caller may wait on top of it. Time is always the store's clock; ``now`` is an argument here, never read.

State is stored as strings (times ``%.0f``, query estimates ``%.17g``) so both engines write identical text. A stored value
that is not a finite, non-negative number reads as absent, so a corrupted field heals on the next write instead of poisoning
the bucket. A limit of 0 means "none" and is stored as 0, never as ``inf``.

Three classes share a bucket. ``query`` is only counted (DEBIT) and never waits. ``index`` and ``classify`` ask (ADMIT); a
caller that sends ``share`` puts its call under the class rules (``_yields``):

* while a query was counted in the last ``QUERY_ACTIVE_US``, ``index`` may use ``share`` of the limit, and ``classify`` goes only
  while all three together use less than ``share``;
* where no limit is configured, the first refusal teaches one: the requests of all classes in the minute before it. ``index`` then
  goes while the last minute holds less than ``target`` of that, ``classify`` too, or less than ``share`` while people ask. What was
  learned grows by ``LEARNED_GROWTH`` a minute, so a raised limit is found again, and is forgotten after ``LEARNED_TTL_US``;
* ``classify`` lets a waiting ``index`` call go first and comes back ``RESUME_LAG_US`` after a pause ended;
* a refused query (THROTTLE of kind ``query``) pauses both for at least ``QUERY_REFUSED_US`` from its last refusal, so that what the
  provider frees goes to the queries;
* whatever these rules say, one ``classify`` call goes every ``TRICKLE_US`` (at most ``TRICKLE_SHARE`` of the limit), so it never
  stops for good, and one ``index`` call every ``INDEX_FLOOR_US`` under a learned limit, which may be too low. Only the provider's own
  pause stops those too.

``share`` 0 (the default) is a caller without class rules; its replies and its effect on the bucket are what they always were.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Final

# reply codes (the first element of every reply)
OK: Final = 0
BUSY: Final = 1
BUSY_MISMATCH: Final = 2
PAUSED: Final = 3
TOO_LARGE: Final = 4
INVALID: Final = 5

OPS: Final = ("ADMIT", "SETTLE", "THROTTLE", "DEBIT", "MEMBERS", "LEAVE")

# The positional arguments every call carries, in order. SETTLE sends its deltas in ``cost_r`` / ``cost_t``.
ARG_NAMES: Final = (
    "op", "rpm", "tpm", "target", "B", "H", "cost_r", "cost_t", "kind",
    "member", "hint_us", "epoch", "ok", "rand", "m", "single", "seq", "share",
)  # fmt: skip

US: Final = 1_000_000.0
MINUTE_US: Final = 60 * US
TAU_S: Final = 10.0
KEY_TTL_S: Final = 900
MEMBER_TTL_US: Final = 600 * US
MEMBER_LIVE_US: Final = 12 * US
MISMATCH_GRACE_US: Final = 120 * US
BUSY_MISMATCH_RETRY_US: Final = 5 * US
TERMINAL_CAP: Final = 20

KINDS: Final = ("query", "index", "classify")
QUERY_ACTIVE_US: Final = 60 * US
INDEX_WAITING_US: Final = 6 * US
RESUME_LAG_US: Final = 10 * US
LEARNED_MIN: Final = 30
LEARNED_GROWTH: Final = 0.03
LEARNED_TTL_US: Final = 900 * US
INDEX_FLOOR_US: Final = 2 * US
QUERY_REFUSED_US: Final = 10 * US
TRICKLE_US: Final = 10 * US
TRICKLE_SHARE: Final = 0.05
YIELD_RETRY_MAX_US: Final = 2 * US

# numeric fields (written ``%.0f``), query estimates (``%.17g``) and text fields
NUM_FIELDS: Final = (
    "tr", "tt", "pz", "pn", "pe",
    "lo_r", "lo_t", "lo_r_at", "lo_t_at", "hi_r", "hi_t", "hi_r_at", "hi_t_at",
    "lo_r_set", "lo_t_set", "mm_since", "tf_n", "tf_at", "qa", "an",
    "ql", "iw", "cg", "ig", "ua", "n0", "n1", "nw", "ll", "la",
)  # fmt: skip
EST_FIELDS: Final = ("qr", "qk", "ur", "uk", "vr", "vk")
STR_FIELDS: Final = ("lo_r_m", "lo_t_m", "hi_r_m", "hi_t_m")
KNOWN_FIELDS: Final = frozenset(NUM_FIELDS + EST_FIELDS + STR_FIELDS)

_INF: Final = math.inf
_DIMS: Final = ("r", "t")


@dataclass
class BucketState:
    """What the store holds for one key: the hash fields (strings) and the member set (member -> last seen, µs)."""

    fields: dict[str, str] = field(default_factory=dict)
    members: dict[str, float] = field(default_factory=dict)

    def copy(self) -> BucketState:
        return BucketState(dict(self.fields), dict(self.members))


def args_of(op: str, **kw: object) -> dict[str, str]:
    """The full argument map with defaults, all as strings (what ARGV carries)."""
    base: dict[str, object] = {
        "op": op, "rpm": 0, "tpm": 0, "target": 850_000, "B": 1_000_000, "H": 1_000_000,
        "cost_r": 0, "cost_t": 0, "kind": "index", "member": "", "hint_us": 0, "epoch": -1,
        "ok": 0, "rand": 0, "m": 150_000, "single": 0, "seq": -1, "share": 0,
    }  # fmt: skip
    base.update(kw)
    unknown = set(base) - set(ARG_NAMES)
    if unknown:
        raise ValueError(f"unknown rate bucket arguments: {sorted(unknown)}")
    return {k: str(v) for k, v in base.items()}


# Plain decimal text only (ASCII digits, an optional point and exponent): the script accepts exactly this too, so both
# engines read every stored or sent string the same way (no hex, no non-ASCII digits, no "inf" or "nan", no "_").
_DECIMAL = re.compile(r"[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", re.ASCII)


def _decimal(s: str) -> float | None:
    if _DECIMAL.fullmatch(s) is None:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _num(s: str | None) -> float | None:
    """A stored or sent number as a float, or None when it is absent, not a number, not finite or negative."""
    if s is None:
        return None
    x = _decimal(s)
    if x is None:
        return None
    if x != x or x in (_INF, -_INF) or x < 0:
        return None
    return x


def _arg(s: str, lo: float, hi: float) -> float | None:
    x = _decimal(s)
    if x is None:
        return None
    if x != x or x < lo or x > hi:
        return None
    return x


def _flag(s: str) -> float | None:
    """0 or 1 and nothing between (a half is not a yes)."""
    x = _arg(s, 0, 1)
    return x if x in (0.0, 1.0) else None


@dataclass(frozen=True)
class _Args:
    op: str
    rpm: float
    tpm: float
    target: float
    B: float
    H: float
    cost_r: float
    cost_t: float
    kind: str
    member: str
    hint_us: float
    epoch: float
    ok: float
    rand: float
    m: float
    single: float
    seq: float
    share: float


def _parse(a: dict[str, str]) -> _Args | None:
    """The arguments as numbers, or None when any is non-finite, negative or out of range (the INVALID reply)."""
    op = a.get("op", "")
    if op not in OPS:
        return None
    delta = op == "SETTLE"
    lim = (-1e12 if delta else 0.0, 1e12)
    v = {
        "rpm": _arg(a.get("rpm", "0"), 0, 1e9),
        "tpm": _arg(a.get("tpm", "0"), 0, 1e9),
        "target": _arg(a.get("target", "850000"), 1, 1e6),
        "B": _arg(a.get("B", "1000000"), 0, 3600 * US),
        "H": _arg(a.get("H", "1000000"), 0, 3600 * US),
        "cost_r": _arg(a.get("cost_r", "0"), *lim),
        "cost_t": _arg(a.get("cost_t", "0"), *lim),
        "hint_us": _arg(a.get("hint_us", "0"), 0, 3600 * US),
        "epoch": _arg(a.get("epoch", "-1"), -1, 1e15),
        "ok": _flag(a.get("ok", "0")),
        "rand": _arg(a.get("rand", "0"), 0, 0.999999999),
        "m": _arg(a.get("m", "150000"), 0, 1e6),
        "single": _flag(a.get("single", "0")),
        "seq": _arg(a.get("seq", "-1"), -1, 9e15),
        "share": _arg(a.get("share", "0"), 0, 1e6),
    }
    if any(x is None for x in v.values()):
        return None
    for name in ("rpm", "tpm"):
        x = v[name]
        if x is not None and x != 0 and x < 1:
            return None
    kind = a.get("kind", "index")
    member = a.get("member", "")
    if kind not in KINDS or len(member) > 256:
        return None
    if op in ("ADMIT", "LEAVE") and not member:
        return None
    return _Args(op=op, kind=kind, member=member, **{k: float(x) for k, x in v.items() if x is not None})  # type: ignore[arg-type]


def fmt_time(x: float) -> str:
    return "%.0f" % x


def fmt_est(x: float) -> str:
    return "%.17g" % x


@dataclass
class _Ctx:
    """The working copy of one call: parsed state with the common per-dimension and pause processing applied."""

    now: float
    a: _Args
    tat: dict[str, float]
    lo: dict[str, float]
    hi: dict[str, float]
    lo_at: dict[str, float]
    hi_at: dict[str, float]
    lo_set: dict[str, float | None]
    lo_m: dict[str, str | None]
    hi_m: dict[str, str | None]
    limit: dict[str, float]
    unit: dict[str, float]
    q: dict[str, float]
    pz: float
    pn: float
    pe: float
    qa: float
    mismatch: bool
    mm_since: float | None
    tf_n: float
    tf_at: float
    an: float
    ql: float  # the last query, the last index call told to wait, the last classify and index grant (0: never)
    iw: float
    cg: float
    ig: float
    n0: float  # requests of all classes in the minute that began at ``nw``, and in the one before it (kept while no limit is set)
    n1: float
    nw: float
    ll: float  # the requests a minute the provider was seen to serve when it last refused, and when that was
    la: float
    u: dict[str, float]  # what index and classify used lately, per second, as ``q`` is for queries
    v: dict[str, float]
    ua: float | None


def _common(st: dict[str, str], a: _Args, now: float) -> _Ctx:
    def rd(name: str) -> float | None:
        return _num(st.get(name))

    def rd_time(name: str) -> float | None:
        """A stored instant, never later than now: after the store's clock steps back, an instant from before the step would
        otherwise outlive the window it opens (the same rule as ``pz`` and the TATs)."""
        x = rd(name)
        return None if x is None else min(x, now)

    tat: dict[str, float] = {}
    lo: dict[str, float] = {}
    hi: dict[str, float] = {}
    lo_at: dict[str, float] = {}
    hi_at: dict[str, float] = {}
    lo_set: dict[str, float | None] = {}
    lo_m: dict[str, str | None] = {}
    hi_m: dict[str, str | None] = {}
    limit: dict[str, float] = {}
    unit: dict[str, float] = {}
    q: dict[str, float] = {}
    target = a.target / US
    for d in _DIMS:
        # The largest valid reservation: a backlog of at most B + H, then one charge of at most a minute.
        tat[d] = min(rd("t" + d) or 0.0, now + MINUTE_US + a.B + a.H)
        sent = (a.rpm if d == "r" else a.tpm) or _INF
        stored_lo = rd("lo_" + d)
        stored_hi = rd("hi_" + d)
        cur_lo = (_INF if stored_lo == 0 else stored_lo) if stored_lo is not None else _INF
        cur_hi = (_INF if stored_hi == 0 else stored_hi) if stored_hi is not None else _INF
        at_lo = rd_time("lo_%s_at" % d)
        at_hi = rd_time("hi_%s_at" % d)
        lo_m[d] = st.get("lo_%s_m" % d)
        hi_m[d] = st.get("hi_%s_m" % d)
        lo_set[d] = rd_time("lo_%s_set" % d)
        new_lo, new_lo_at = cur_lo, at_lo
        if at_lo is None or at_lo < now - MINUTE_US or sent <= cur_lo:
            new_lo, new_lo_at = sent, now
        if stored_lo is None or new_lo != cur_lo:
            lo_set[d] = now
            lo_m[d] = a.member
        new_hi, new_hi_at = cur_hi, at_hi
        if at_hi is None or at_hi < now - MINUTE_US or sent >= cur_hi:
            new_hi, new_hi_at = sent, now
        if stored_hi is None or new_hi != cur_hi:
            hi_m[d] = a.member
        lo[d], hi[d] = new_lo, new_hi
        lo_at[d] = new_lo_at if new_lo_at is not None else now
        hi_at[d] = new_hi_at if new_hi_at is not None else now
        limit[d] = new_lo
        if new_lo != _INF:
            unit[d] = MINUTE_US / (new_lo * target)
        q[d] = rd("qr" if d == "r" else "qk") or 0.0
        if new_lo != _INF:
            q[d] = min(q[d], 10 * new_lo / 60)
    pz = min(rd("pz") or 0.0, now + MINUTE_US)
    pn = min(rd("pn") or 0.0, 16.0)
    mismatch = any(lo[d] != hi[d] for d in _DIMS)
    mm_prev = rd_time("mm_since")
    mm_since = (mm_prev if mm_prev is not None else now) if mismatch else None
    qa = rd("qa")
    n0, n1, nw = rd("n0") or 0.0, rd("n1") or 0.0, rd_time("nw") or now
    if now - nw >= 2 * MINUTE_US:
        n0, n1, nw = 0.0, 0.0, now
    elif now - nw >= MINUTE_US:
        n0, n1, nw = 0.0, n0, nw + MINUTE_US
    ll, la = rd("ll") or 0.0, rd_time("la") or 0.0
    if any(limit[d] != _INF for d in _DIMS) or now - la > LEARNED_TTL_US:
        ll, la = 0.0, 0.0
    return _Ctx(
        now=now, a=a, tat=tat, lo=lo, hi=hi, lo_at=lo_at, hi_at=hi_at, lo_set=lo_set, lo_m=lo_m, hi_m=hi_m,
        limit=limit, unit=unit, q=q, pz=pz, pn=pn, pe=rd("pe") or 0.0, qa=qa if qa is not None else now,
        mismatch=mismatch, mm_since=mm_since, tf_n=rd("tf_n") or 0.0, tf_at=rd_time("tf_at") or 0.0,
        an=_admissions(rd("an"), now),
        ql=rd_time("ql") or 0.0, iw=rd_time("iw") or 0.0, cg=rd_time("cg") or 0.0, ig=rd_time("ig") or 0.0, n0=n0, n1=n1, nw=nw, ll=ll, la=la,
        u=_estimate(rd, "u", limit), v=_estimate(rd, "v", limit), ua=rd_time("ua"),
    )  # fmt: skip


def _estimate(rd, name: str, limit: dict[str, float]) -> dict[str, float]:  # noqa: ANN001 - the field reader above
    return {
        d: 0.0 if limit[d] == _INF else min(rd(name + ("r" if d == "r" else "k")) or 0.0, 10 * limit[d] / 60) for d in _DIMS
    }


def _faded(c: _Ctx, x: float, at: float | None) -> float:
    """An estimate last written at ``at``, as it is now."""
    return x if at is None else x * math.exp(-(max(0.0, c.now - at) / US) / TAU_S)


def _use(c: _Ctx, kind: str, cost: dict[str, float]) -> None:
    """Count ``cost`` (a correction may be negative) in the class's estimate."""
    for d in _limited(c):
        c.u[d] = _faded(c, c.u[d], c.ua)
        c.v[d] = _faded(c, c.v[d], c.ua)
        mine = c.u if kind == "index" else c.v
        mine[d] = max(0.0, mine[d] + cost[d] / TAU_S)
    c.ua = c.now


def _yields(c: _Ctx, cost: dict[str, float]) -> float:
    """How long (µs) this call lets others go first under the class rules; 0 is not at all."""
    a, now = c.a, c.now
    classify = a.kind == "classify"
    active = c.ql > 0 and now - c.ql < QUERY_ACTIVE_US
    wait = 0.0
    if classify:
        if c.pz > 0:
            wait = max(wait, c.pz + RESUME_LAG_US - now)
        if c.iw > 0:
            wait = max(wait, c.iw + INDEX_WAITING_US - now)
    if c.ll > 0:
        part = a.share if classify and active else a.target
        if _last_minute(c) + cost["r"] > c.ll * (1 + LEARNED_GROWTH * (now - c.la) / MINUTE_US) * part / US:
            wait = YIELD_RETRY_MAX_US
    if active:
        for d in _limited(c):
            cap = a.share / US * c.limit[d] / 60
            used = _faded(c, c.u[d], c.ua)
            if classify:
                used = used + _faded(c, c.v[d], c.ua) + _faded(c, c.q[d], c.qa)
            # A stream of calls of this cost that uses exactly ``cap`` finds this much left of its last call when the next is due.
            step_up = cost[d] / TAU_S
            floor = step_up / (math.exp(min(50.0, step_up / cap)) - 1) if step_up > 0 else cap
            if used > floor:
                wait = max(wait, TAU_S * US * math.log(used / floor))
    return min(max(0.0, wait), YIELD_RETRY_MAX_US)


def _last_minute(c: _Ctx) -> float:
    return c.n0 + c.n1 * (1 - (c.now - c.nw) / MINUTE_US)


def _trickle_due(c: _Ctx, cost: dict[str, float]) -> bool:
    if c.a.kind == "index":
        return c.ll > 0 and c.now - c.ig >= INDEX_FLOOR_US
    every = TRICKLE_US
    for d in _limited(c):
        every = max(every, cost[d] * c.unit[d] / TRICKLE_SHARE)
    return c.now - c.cg >= every


def _admissions(stored: float | None, now: float) -> float:
    """How many admissions the key has granted. A key that has none stored starts from the store's clock in microseconds, so a
    key whose state was lost never hands out a number an outstanding ticket may still hold."""
    return math.floor(now) if stored is None else stored


def _limited(c: _Ctx) -> list[str]:
    return [d for d in _DIMS if c.limit[d] != _INF]


def _trailer(c: _Ctx) -> list[object]:
    """What every reply carries after its head: mismatch, how long it has lasted (µs), and who sent the lowest and highest."""
    who_lo = who_hi = ""
    for d in _DIMS:
        if c.lo[d] != c.hi[d]:
            who_lo, who_hi = c.lo_m[d] or "", c.hi_m[d] or ""
            break
    age = math.floor(c.now - c.mm_since) if c.mm_since is not None else 0
    return [1 if c.mismatch else 0, age, who_lo, who_hi]


def _write(st: dict[str, str], c: _Ctx) -> None:
    def put(name: str, x: float | None, f=fmt_time) -> None:  # noqa: ANN001
        if x is None:
            st.pop(name, None)
        else:
            st[name] = f(x)

    for d in _DIMS:
        lim = c.limit[d] != _INF
        put("t" + d, c.tat[d] if lim else None)
        put("lo_" + d, 0.0 if c.lo[d] == _INF else c.lo[d])
        put("hi_" + d, 0.0 if c.hi[d] == _INF else c.hi[d])
        put("lo_%s_at" % d, c.lo_at[d])
        put("hi_%s_at" % d, c.hi_at[d])
        put("lo_%s_set" % d, c.lo_set[d])
        for key, src in (("lo_%s_m" % d, c.lo_m[d]), ("hi_%s_m" % d, c.hi_m[d])):
            if src is None:
                st.pop(key, None)
            else:
                st[key] = src
        k = "r" if d == "r" else "k"
        put("q" + k, c.q[d] if lim else None, fmt_est)
        for name, est in (("u", c.u), ("v", c.v)):
            put(name + k, est[d] if lim and c.ua is not None else None, fmt_est)
    put("pz", c.pz)
    put("pn", c.pn)
    put("pe", c.pe)
    put("qa", c.qa)
    put("mm_since", c.mm_since)
    put("tf_n", c.tf_n)
    put("tf_at", c.tf_at)
    put("an", c.an)
    for name, at in (("ql", c.ql), ("iw", c.iw), ("cg", c.cg), ("ig", c.ig), ("ll", c.ll), ("la", c.la)):
        put(name, at if at > 0 else None)
    counts = c.n0 + c.n1 > 0 and not _limited(c)
    for name, n in (("n0", c.n0), ("n1", c.n1), ("nw", c.nw)):
        put(name, n if counts else None)
    put("ua", c.ua)


def _head(c: _Ctx) -> list[object]:
    return [OK, math.floor(max(0.0, c.pz - c.now)), math.floor(c.pe)]


def step(state: BucketState, op: str | dict[str, str], args: dict[str, str] | None, now: float) -> tuple[BucketState, list[object]]:
    """Run one operation. ``op`` is the operation name (with ``args`` the string map, ``op`` filled in) or the full map.

    Returns the new state and the reply: ``[code, ...head, mismatch, mismatch_age_us, lowest_member, highest_member]`` (the
    head depends on the code; INVALID is ``[5]`` and leaves the state untouched).
    """
    if isinstance(op, dict):
        raw = dict(op)
    else:
        raw = dict(args or {})
        raw["op"] = op
    a = _parse(raw)
    if a is None:
        return state, [INVALID]
    now = float(now)
    out = state.copy()
    c = _common(out.fields, a, now)
    reply: list[object]

    if a.op == "ADMIT":
        out.members[a.member] = now
        reply = _admit(c)
        if a.share > 0:
            if reply[0] in (OK, BUSY, PAUSED):  # what the caller steers its own calls in flight by
                reply += [-1] if reply[0] != OK else []
                reply.append(int(c.ql > 0 and now - c.ql < QUERY_ACTIVE_US))
            if reply[0] == BUSY and a.kind == "index":
                c.iw = now
    elif a.op == "SETTLE":
        for d in _limited(c):
            delta = a.cost_r if d == "r" else a.cost_t
            if delta < 0 and a.seq >= 0 and a.seq != c.an:
                continue  # an unsent refund of a ticket that is not the last one granted: a later slot may hold the time
            c.tat[d] = max(now, c.tat[d] + delta * _settle_unit(c, d, delta))
        if a.share > 0 and a.kind != "query":
            _use(c, a.kind, {"r": a.cost_r, "t": a.cost_t})
        if a.ok and a.epoch == c.pe:
            c.pn = 0.0
        reply = _head(c) + _trailer(c)
    elif a.op == "THROTTLE":
        if not _limited(c) and now - c.la > RESUME_LAG_US:  # one incident teaches once: later its own pause lowers the count
            c.ll, c.la = math.floor(max(LEARNED_MIN, _last_minute(c))), now
        if a.epoch == c.pe or (a.epoch == -1 and c.pz <= now):
            if c.pz + 120 * US < now:
                c.pn = 0.0
            c.pn = min(c.pn + 1, 16.0)
            c.pe += 1
            base = a.hint_us if a.hint_us > 0 else (1 + a.rand) * US
            c.pz = max(c.pz, now + min(MINUTE_US, base * 2.0 ** (c.pn - 1)))
        elif a.hint_us > 0:
            c.pz = max(c.pz, now + min(a.hint_us, MINUTE_US))
        if a.kind == "query":
            c.pz = max(c.pz, now + QUERY_REFUSED_US)
        if c.pz > now:
            for d in _limited(c):
                c.tat[d] = max(c.tat[d], c.pz + a.B)
        reply = _head(c) + _trailer(c)
    elif a.op == "DEBIT":
        _debit(c)
        reply = _head(c) + _trailer(c)
    elif a.op == "MEMBERS":
        for m in [m for m, seen in out.members.items() if seen < now - MEMBER_TTL_US]:
            del out.members[m]
        live = sum(1 for seen in out.members.values() if seen >= now - MEMBER_LIVE_US)
        reply = [OK, live, len(out.members), *_trailer(c)]
    else:  # LEAVE
        out.members.pop(a.member, None)
        reply = _head(c) + _trailer(c)

    _write(out.fields, c)
    return out, reply


def _settle_unit(c: _Ctx, d: str, delta: float) -> float:
    """Time per unit for a settlement. A refund is converted at no more than the settler's own limit: its reservation was
    charged at the lowest limit then, which is never above its own, while a lower limit recorded since by another caller would
    turn the refund into time that other callers reserved. A settler with no limit of its own on ``d`` refunds nothing there."""
    if delta >= 0:
        return c.unit[d]
    own = c.a.rpm if d == "r" else c.a.tpm
    if own == 0:
        return 0.0
    return min(c.unit[d], MINUTE_US / (own * (c.a.target / US)))


def _admit(c: _Ctx) -> list[object]:
    a, now = c.a, c.now
    cost = {"r": a.cost_r, "t": a.cost_t}
    trailer = _trailer
    if c.pz > now:
        return [PAUSED, math.floor(c.pz - now), math.floor(c.pe), *trailer(c)]
    for d in _limited(c):
        if cost[d] * c.unit[d] > MINUTE_US:
            if c.mismatch and c.mm_since is not None and now - c.mm_since < MISMATCH_GRACE_US:
                return [BUSY_MISMATCH, math.floor(BUSY_MISMATCH_RETRY_US), *trailer(c)]
            terminal = (
                a.single == 1
                and not c.mismatch
                and c.lo_set[d] is not None
                and now - c.lo_set[d] >= MISMATCH_GRACE_US  # type: ignore[operator]
            )
            capped = False
            if terminal:
                if c.tf_at < now - MINUTE_US:
                    c.tf_n, c.tf_at = 0.0, now
                if c.tf_n >= TERMINAL_CAP:
                    terminal, capped = False, True
                else:
                    c.tf_n += 1
            dim = 1 if d == "r" else 2
            return [TOO_LARGE, dim, math.floor(c.lo[d]), 1 if terminal else 0, 1 if capped else 0, *trailer(c)]
    yields = _yields(c, cost) if a.share > 0 else 0.0
    trickle = a.share > 0 and _trickle_due(c, cost)
    if yields > 0 and not trickle:
        return [BUSY, math.floor(yields), *trailer(c)]
    lim = _limited(c)
    start = now
    charge: dict[str, float] = {}
    for d in lim:
        charge[d] = cost[d] * c.unit[d]
        start = max(start, c.tat[d] + charge[d] - max(a.B, charge[d]))
    backlog = max((c.tat[d] for d in lim), default=now) - now
    if backlog > a.B + a.H and not trickle:
        return [BUSY, math.floor(backlog - (a.B + a.H)), *trailer(c)]
    for d in lim:
        c.tat[d] = max(c.tat[d], start) + charge[d]
    if a.share > 0:
        _use(c, a.kind, cost)
        c.n0 += cost["r"]
        if a.kind == "classify":
            c.cg = now
        else:
            c.ig = now
    c.an += 1
    return [OK, math.floor(start - now), math.floor(c.pe), *trailer(c), math.floor(c.an)]


def _debit(c: _Ctx) -> None:
    a, now = c.a, c.now
    cost = {"r": a.cost_r, "t": a.cost_t}
    lim = _limited(c)
    c.n0 += cost["r"]
    f = dict.fromkeys(_DIMS, 1.0)
    if a.kind == "query":
        c.ql = now
        dt = max(0.0, now - c.qa)
        for d in lim:
            c.q[d] = c.q[d] * math.exp(-(dt / US) / TAU_S) + cost[d] / TAU_S
        c.qa = now
        m = a.m / US
        for d in lim:
            share = c.q[d] * c.unit[d] / US
            f[d] = min(1.0, (1 - m) / max(1e-9, share))
    for d in lim:
        c.tat[d] = min(max(c.tat[d], now) + f[d] * cost[d] * c.unit[d], now + MINUTE_US)
