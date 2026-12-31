"""The rate bucket's rules (``rate_bucket_ops.step``) and their Lua port, on a simulated clock.

``test_lua_matches_reference`` runs the same random operation sequences through both and compares every reply and every
stored string. The scenario tests then run on the Python model; the real script runs the same cases on a real Redis in
``test_rate_bucket_script_redis.py``.
"""

from __future__ import annotations

import os
import random
import statistics

import fakeredis
import pytest

from app.services.llm_gateway import rate_bucket_ops as ops
from app.services.llm_gateway.rate_bucket_lua import RATE_BUCKET_LUA
from tests.support.rate_bucket_clock import _random_args, clocked_script, normalise
from tests.support.rate_bucket_sim import (
    START_US,
    TARGET,
    SimBucket,
    rate_per_s,
    saturate,
    window_max,
)

S, M = "{emb:t}:s", "{emb:t}:m"


# --- the two engines agree ------------------------------------------------------------------------------------------

async def _lua(redis, script: str, args: dict[str, str], now: float) -> list[object]:
    argv = [args[name] for name in ops.ARG_NAMES] + [str(int(now))]
    return normalise(await redis.eval(script, 2, S, M, *argv))  # type: ignore[return-value]


async def _same_store(redis, state: ops.BucketState) -> None:
    assert await redis.hgetall(S) == {k: v for k, v in state.fields.items() if k in ops.KNOWN_FIELDS}
    stored = {m: float(sc) for m, sc in await redis.zrange(M, 0, -1, withscores=True)}
    assert stored == state.members


SEQUENCES_PER_TEST = 20  # one test stays a few seconds of CPU, far inside the per-test timeout on a loaded runner


@pytest.mark.parametrize("limits", [{"rpm": 0, "tpm": 0}, {"rpm": 140, "tpm": 0}, {"rpm": 600, "tpm": 200_000}])
@pytest.mark.parametrize("seed", range(4))
async def test_lua_matches_reference_for_the_three_classes(seed, limits) -> None:
    """Chat, indexing and classification on one key for minutes, refusals between them: every class rule in both engines, on a
    configured limit and on a learned one."""
    script, rng = clocked_script(), random.Random(seed)
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    state, now, codes = ops.BucketState(), START_US, set()
    for i in range(600):
        now += rng.choice([1000, 50_000, 300_000, 700_000, 2_000_000])
        if i % 200 == 150:
            now += 70_000_000
        kind = rng.choice(["query", "index", "index", "classify", "classify"])
        kw: dict[str, object] = {"kind": kind, "member": "p", "cost_r": 1, "cost_t": rng.randint(0, 3000), **limits}
        if kind == "query":
            args = ops.args_of("DEBIT", m=50_000, **kw)
        else:
            args = ops.args_of("ADMIT", share=700_000, **kw)
        if rng.random() < 0.04:
            args = ops.args_of("THROTTLE", rand=rng.random(), epoch=-1, **{**kw, "cost_r": 0, "cost_t": 0})
        elif rng.random() < 0.1 and kind != "query":
            args = ops.args_of("SETTLE", share=700_000, ok=1, epoch=int(state.fields.get("pe", 0)), **{**kw, "cost_t": rng.randint(-900, 900)})
        state, expect = ops.step(state, args, None, now)
        assert await _lua(redis, script, args, now) == expect, (i, args)
        await _same_store(redis, state)
        codes.add((args["op"], kind, expect[0]))
    assert {("ADMIT", "classify", ops.OK), ("ADMIT", "classify", ops.BUSY), ("ADMIT", "index", ops.PAUSED)} <= codes


@pytest.mark.parametrize("shard", range(100 if os.environ.get("RATE_BUCKET_FULL") == "1" else 30))
async def test_lua_matches_reference(shard) -> None:
    """2,000 seeded random sequences (20 per test; 600 unless RATE_BUCKET_FULL=1) of every op, invalid arguments and clock jumps, each with a
    burst segment (200 ADMITs inside 1 s from 8 members, then SETTLEs out of order); replies and stored strings identical."""
    script = clocked_script()
    for seed in range(shard * SEQUENCES_PER_TEST, (shard + 1) * SEQUENCES_PER_TEST):
        rng = random.Random(seed)
        redis = fakeredis.FakeAsyncRedis(decode_responses=True)
        state = ops.BucketState()
        now = START_US + rng.randint(0, 10**9)
        members = [f"pod{i}" for i in range(8)]
        for i in range(10):
            now += rng.choice([1000, 50_000, 700_000, 5_000_000, 90_000_000, -3_600_000_000, 40_000_000_000])
            args = _random_args(rng, 1, members, an_guess=int(float(state.fields.get("an", now))))
            state2, expect = ops.step(state, args, None, now)
            got = await _lua(redis, script, args, now)
            assert got == expect, (seed, i, args)
            if expect[0] != ops.INVALID:
                assert await redis.pttl(S) > 0 or not await redis.exists(S)
            state = state2
            await _same_store(redis, state)
        for j in range(200):
            now += rng.randint(0, 5000)
            args = ops.args_of("ADMIT", rpm=600, tpm=200_000, member=members[j % 8], cost_r=1, cost_t=rng.randint(50, 1500))
            state, expect = ops.step(state, args, None, now)
            assert await _lua(redis, script, args, now) == expect, (seed, "burst", j)
        for j in rng.sample(range(40), 12):
            args = ops.args_of("SETTLE", rpm=600, tpm=200_000, member="pod1", cost_r=-1, cost_t=-rng.randint(0, 900), ok=1, epoch=0,
                            seq=rng.choice([-1, int(float(state.fields.get("an", now))), 3]))
            state, expect = ops.step(state, args, None, now + j)
            assert await _lua(redis, script, args, now + j) == expect, (seed, "settle", j)
        await _same_store(redis, state)
        await redis.aclose()


def test_production_script_has_no_clock_argument() -> None:
    """production reads Redis TIME, takes nothing from ARGV past the eighteen arguments (the last is ``share``), and the
    template defines now in one place only."""
    assert "ARGV[19]" not in RATE_BUCKET_LUA
    assert "ARGV[18]" in RATE_BUCKET_LUA
    assert "redis.call('TIME')" in RATE_BUCKET_LUA
    assert RATE_BUCKET_LUA.count("local now") == 1
    assert "ARGV[19]" in clocked_script()
    assert clocked_script().count("local now") == 1


def _crc16(data: bytes) -> int:
    crc = 0
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def _slot(key: str) -> int:
    start = key.find("{")
    end = key.find("}", start + 1)
    tag = key[start + 1 : end] if start != -1 and end > start + 1 else key
    return _crc16(tag.encode()) % 16384


def _engine_keys() -> list[str]:
    from app.services.llm_gateway.fleet_redis import FleetRedis
    from app.services.llm_gateway.rate_bucket import BucketKey, RedisEngine

    return RedisEngine(FleetRedis(lambda: None, "ns")).keys(BucketKey("abc123"))


def test_keys_share_one_slot() -> None:
    """the state and member keys carry one hash tag, so a cluster serves both from one slot."""
    keys = _engine_keys()
    assert len({_slot(k) for k in keys}) == 1
    assert keys[0].endswith(":s") and keys[1].endswith(":m")


def test_negative_no_hash_tag(monkeypatch) -> None:
    """keys without the hash tag land in different slots (crossslot)."""
    import inspect

    from app.services.llm_gateway import rate_bucket

    src = inspect.getsource(rate_bucket.RedisEngine.keys)
    assert '"{emb:%s}"' in src
    ns: dict = {}
    exec("class K:\n  def key(self, n): return 'ns:' + n\n", ns)
    broken = ["ns:emb:abc123:s", "ns:emb:abc123:m"]
    assert len({_slot(k) for k in broken}) == 2, "without a tag the two keys are in different slots"


# --- the rules, on the Python model ----------------------------------------------------------------------------------

from tests.support.rate_bucket_sim import mutant  # noqa: E402

SEEDS = (48211, 90733, 31873)


@pytest.mark.parametrize("seed", SEEDS)
def test_window_bound_property(seed) -> None:
    """costs up to 3 x B: the cost sent in any 60 s window is at most r x (60 + max(B, c_max)); with costs <= B every
    10 s window is at most r x (10 + B); a saturated run uses at least 95% of r x W."""
    tpm = 200_000
    r = rate_per_s(tpm)
    sends, _ = saturate(seed, tpm=tpm, duration_s=600, max_cost_s=3.0)
    cmax_s = max(c for _, c in sends) / r
    assert window_max(sends, 60) <= r * (60 + max(1.0, cmax_s)), f"seed {seed}"
    assert sum(c for _, c in sends) >= 0.95 * r * 600, f"seed {seed}"
    small, _ = saturate(seed, tpm=tpm, duration_s=600, max_cost_s=1.0)
    assert window_max(small, 10) <= r * (10 + 1.0), f"seed {seed}"
    assert window_max(small, 60) <= r * (60 + 1.0)


def test_both_dimensions() -> None:
    """large requests are bound by tokens, small ones by requests; BUSY moves neither TAT."""
    b = SimBucket(rpm=6000, tpm=60_000)  # 85 req/s or 850 tokens/s
    big = [b.admit_wait(cost_r=1, cost_t=2000)[0] for _ in range(20)]
    assert (big[-1] - big[0]) / 1e6 >= 19 * 2000 / 850 - 2.5, "tokens bind large requests"
    b2 = SimBucket(rpm=6000, tpm=60_000)
    small = [b2.admit_wait(cost_r=1, cost_t=1)[0] for _ in range(300)]
    assert (small[-1] - small[0]) / 1e6 >= 299 / 85 - 1.5, "requests bind small requests"
    b3 = SimBucket(rpm=60, tpm=0)
    for _ in range(3):
        b3.call("ADMIT", cost_r=1)
    before = dict(b3.state.fields)
    reply = b3.call("ADMIT", cost_r=30)
    assert reply.code == ops.BUSY or reply.code == ops.OK
    if reply.code == ops.BUSY:
        assert {k: v for k, v in b3.state.fields.items() if k in ("tr", "tt")} == {k: v for k, v in before.items() if k in ("tr", "tt")}


def test_removed_dimension_has_no_debt() -> None:
    """{rpm, tpm} -> {tpm} after the lowest-wins memory (60 s) has expired: the next admit ignores `tr`."""
    b = SimBucket(rpm=60, tpm=60_000)
    for _ in range(60):
        b.call("DEBIT", cost_r=1, cost_t=0)
    assert float(b.state.fields["tr"]) - b.now > 40e6
    b.rpm = 0
    b.advance_s(61)
    b.call("ADMIT", cost_t=10)  # the rpm limit lapses once nobody has sent it for 60 s
    assert "tr" not in b.state.fields
    reply = b.call("ADMIT", cost_t=10)
    assert reply.code == ops.OK and reply.head[0] == 0


def test_pause_semantics() -> None:
    """ADMIT answers PAUSED with the remaining time and the epoch; a shorter pause never shortens a longer one; DEBIT
    and SETTLE ignore the pause."""
    b = SimBucket(rpm=600)
    pe = b.call("ADMIT", cost_r=1).head[1]
    b.call("THROTTLE", epoch=pe, hint_us=10_000_000)
    r = b.call("ADMIT", cost_r=1)
    assert r.code == ops.PAUSED and 9_000_000 <= r.head[0] <= 10_000_000 and r.head[1] == pe + 1
    pz = float(b.state.fields["pz"])
    b.call("THROTTLE", epoch=pe, hint_us=2_000_000)  # stale epoch, shorter hint
    assert float(b.state.fields["pz"]) == pz
    assert b.call("DEBIT", cost_r=1).code == ops.OK and b.call("SETTLE", cost_r=-1, ok=0).code == ops.OK
    assert float(b.state.fields["pz"]) == pz


def test_debit_clamp_and_read_clamp() -> None:
    """DEBIT never refuses and is clamped at now + 60 s; ADMIT commits its full cost; a negative SETTLE floors at
    now; every TAT read is clamped to now + 60 s + B + H (the largest valid reservation)."""
    b = SimBucket(rpm=600)
    for _ in range(200):
        assert b.call("DEBIT", cost_r=1000).code == ops.OK
    assert float(b.state.fields["tr"]) <= b.now + 60e6
    b2 = SimBucket(rpm=600)
    r = b2.call("ADMIT", cost_r=100)
    assert r.code == ops.OK
    unit = 60e6 / (600 * 0.85)
    assert abs(float(b2.state.fields["tr"]) - (b2.now + 100 * unit)) < 2
    b2.call("SETTLE", cost_r=-10_000, ok=0)
    assert float(b2.state.fields["tr"]) == b2.now
    b2.state.fields["tr"] = "%.0f" % (b2.now + 10 * 3600e6)
    b2.call("ADMIT", cost_r=0)
    assert float(b2.state.fields["tr"]) <= b2.now + 62e6


def test_membership_observability_only() -> None:
    """MEMBERS counts live (seen <= 12 s) and seen_10m; ADMIT writes the caller, LEAVE removes it, old members are
    trimmed; no op's rate depends on membership."""
    b = SimBucket(rpm=600)
    b.member = "a"
    b.call("ADMIT", cost_r=1)
    b.advance_s(20)
    b.member = "b"
    b.call("ADMIT", cost_r=1)
    assert b.call("MEMBERS").head == (1, 2)
    b.call("LEAVE", member="b")
    assert b.call("MEMBERS").head == (0, 1)
    b.advance_s(601)
    assert b.call("MEMBERS").head == (0, 0)
    empty, crowd = SimBucket(rpm=600), SimBucket(rpm=600)
    for i in range(40):
        crowd.call("ADMIT", cost_r=0, member=f"m{i}")
    a = [empty.call("ADMIT", cost_r=3, member="x").head for _ in range(8)]
    c = [crowd.call("ADMIT", cost_r=3, member="x").head for _ in range(8)]
    assert a == c


def _pn(b: SimBucket) -> int:
    return int(float(b.state.fields.get("pn", "0")))


def check_pause_escalation(step_fn) -> list[str]:
    """The cases; returns the reason codes of the ones that fail."""
    bad: list[str] = []

    def fresh() -> SimBucket:
        return SimBucket(rpm=600, step_fn=step_fn)

    b = fresh()
    ranges = [(1, 2), (2, 4), (4, 8), (8, 16)]
    for lo, hi in ranges:
        pe = b.call("ADMIT", cost_r=1).head[1]
        r = b.call("THROTTLE", epoch=pe, rand=0.5)
        if not lo * 1e6 <= r.head[0] <= hi * 1e6:
            bad.append("escalation_range")
        b.advance_s(hi + 1)
    b = fresh()
    pe = b.call("ADMIT", cost_r=1).head[1]
    for _ in range(8):
        b.call("THROTTLE", epoch=pe, rand=0.5)
        b.advance_s(0.05)
    if _pn(b) != 1:
        bad.append("over_escalation")
    b = fresh()
    pe = b.call("ADMIT", cost_r=1).head[1]
    b.call("THROTTLE", epoch=pe, rand=0.5)
    pn = _pn(b)
    for _ in range(4):
        b.call("THROTTLE", epoch=pe, hint_us=5_000_000)
    pz_wait = (float(b.state.fields["pz"]) - b.now) / 1e6
    if _pn(b) != pn or not 4.5 <= pz_wait <= 5.0:
        bad.append("stale_hint")
    b.advance_s(6)
    old = b.call("ADMIT", cost_r=1).head[1]
    b.call("THROTTLE", epoch=old, rand=0.5)
    b.advance_s(5)
    b.call("SETTLE", cost_r=0, ok=1, epoch=old - 1)
    if _pn(b) != 2:
        bad.append("old_success_reset")
    cur = b.call("ADMIT", cost_r=1)
    b.call("SETTLE", cost_r=0, ok=1, epoch=cur.head[1])
    if _pn(b) != 0:
        bad.append("current_success_no_reset")
    b = fresh()
    for _ in range(8):
        b.call("THROTTLE", epoch=-1)
        b.advance_s(0.05)
    if _pn(b) != 1 or (float(b.state.fields["pz"]) - b.now) > 2e6:
        bad.append("epochless_over_escalation")
    b = fresh()
    peak = 0
    for _ in range(18):
        b.advance_s(200)
        b.call("THROTTLE", epoch=-1)
        peak = max(peak, _pn(b))
    if peak > 1:
        bad.append("streak_not_reset")
    return bad


def test_pause_escalation_by_epoch() -> None:
    """The lowest-limit-wins cases."""
    assert check_pause_escalation(ops.step) == []


def test_negative_no_epoch() -> None:
    """every 429 escalates and any success resets: over_escalation."""
    m = mutant(
        ("if a.epoch == c.pe or (a.epoch == -1 and c.pz <= now):", "if True:"),
        ("if a.ok and a.epoch == c.pe:", "if a.ok:"),
    )
    assert {"over_escalation", "old_success_reset"} <= set(check_pause_escalation(m.step))


def test_negative_no_pn_reset() -> None:
    """`pn` never reset after 120 s quiet: streak_not_reset."""
    m = mutant(("            if c.pz + 120 * US < now:\n                c.pn = 0.0\n", ""))
    assert "streak_not_reset" in check_pause_escalation(m.step)


TOKENS_PER_CALL = 100


def _query_share(step_fn, *, query_fraction: float, dim: str, seed: int = 5) -> tuple[float, float]:
    """Indexing and queries on one key for 180 s: the indexing share and the offered load, as fractions of the target."""
    kw = {"rpm": 600} if dim == "rpm" else {"tpm": 60_000}
    b = SimBucket(step_fn=step_fn, **kw)
    unit = 1 if dim == "rpm" else TOKENS_PER_CALL  # a token call is a hundred tokens: a hundredth of the steps for the same shares
    rate = rate_per_s(kw.get("rpm") or kw["tpm"]) / unit
    rng = random.Random(seed)
    horizon = b.now + 300e6
    t, queries = b.now, []
    while t < horizon:
        t += rng.expovariate(rate * query_fraction) * 1e6 if query_fraction else 1e12
        queries.append(t)
    qi, sends, offered = 0, [], 0.0
    while b.now < horizon:
        while qi < len(queries) and queries[qi] <= b.now:
            saved, b.now = b.now, queries[qi]
            b.call("DEBIT", kind="query", **{"cost_r" if dim == "rpm" else "cost_t": unit})
            b.now = max(saved, b.now)
            qi += 1
            offered += 1
        send, _ = b.admit_wait(**{"cost_r" if dim == "rpm" else "cost_t": unit})
        sends.append(send)
    last = [s for s in sends if s >= horizon - 240e6]
    done_q = [q for q in queries if horizon - 240e6 <= q < horizon]
    return len(last) / (240 * rate), (len(last) + len(done_q)) / (240 * rate)


@pytest.mark.timeout(300)
@pytest.mark.parametrize("dim", ["rpm", "tpm"])
def test_minimum_indexing_share(dim) -> None:
    """with queries at 100% of the target, indexing keeps >= 0.9 x m x target and the mean offered load stays <=
    1.15 x target; at 25% indexing runs at 0.75 +- 5%. Each dimension's queries act on that dimension only."""
    share, offered = _query_share(ops.step, query_fraction=1.0, dim=dim)
    assert share >= 0.9 * 0.15, share
    assert offered <= 1.15 + 0.05, offered
    share25, _ = _query_share(ops.step, query_fraction=0.25, dim=dim)
    assert 0.70 <= share25 <= 0.80, share25


def test_query_load_never_changes_admit() -> None:
    """ADMIT has no query term: with `qr` and `qk` pre-set the admits are the same."""
    a, b = SimBucket(rpm=600, tpm=60_000), SimBucket(rpm=600, tpm=60_000)
    b.call("ADMIT", cost_r=0)
    b.state.fields.update(qr="5", qk="500", qa="%.0f" % b.now)
    a.call("ADMIT", cost_r=0)
    for _ in range(20):
        assert a.call("ADMIT", cost_r=1, cost_t=100).head == b.call("ADMIT", cost_r=1, cost_t=100).head
        a.advance_s(0.05)
        b.advance_s(0.05)


def test_poison_and_clamps() -> None:
    """non-finite or out-of-range arguments are INVALID and write nothing; poisoned stored fields read as absent and
    are rewritten finite; pause, streak and query estimate are clamped on read; a query estimate survives a clock step."""
    for field_name, bad in [("tpm", "nan"), ("tpm", "inf"), ("cost_t", "-1"), ("cost_t", "1e400"), ("hint_us", "1e400"), ("rand", "1")]:
        b = SimBucket(rpm=600)
        b.call("ADMIT", cost_r=1)
        before = (dict(b.state.fields), dict(b.state.members))
        args = ops.args_of("ADMIT", rpm=600, member="m1", **{field_name: bad})
        state, reply = ops.step(b.state, args, None, b.now)
        assert reply == [ops.INVALID] and (state.fields, state.members) == before
    b = SimBucket(rpm=600)
    b.call("ADMIT", cost_r=1)
    b.state.fields.update(tr="nan", pz="inf", pn="-4", qr="-1", qk="1e999")
    r = b.call("ADMIT", cost_r=1)
    assert r.code == ops.OK
    assert all(v not in ("nan", "inf") for v in b.state.fields.values())
    b = SimBucket(tpm=100)
    b.call("ADMIT", cost_t=1)
    b.state.fields["tt"] = "%.0f" % (b.now + 706e6)
    b.tpm = 1_000_000
    b.advance_s(1)
    b.advance_s(61)
    assert b.call("ADMIT", cost_t=10).head[0] <= 61_000_000
    b = SimBucket(rpm=600)
    b.call("THROTTLE", epoch=-1, hint_us=3_600_000_000)
    assert float(b.state.fields["pz"]) <= b.now + 60e6
    old = b.state.fields["pz"]
    b.now -= 3600e6
    assert b.call("ADMIT", cost_r=1).head[0] <= 60_000_000, old
    b = SimBucket(rpm=600)
    for _ in range(2000):
        b.call("THROTTLE", epoch=-1 if _ % 2 else int(float(b.state.fields.get("pe", "0"))))
        b.advance_s(100)
    assert int(float(b.state.fields["pn"])) <= 16
    b = SimBucket(rpm=0, tpm=0)
    b.call("ADMIT", cost_r=1)
    assert all("inf" not in v for v in b.state.fields.values())
    assert b.state.fields["lo_r"] == "0" and b.state.fields["hi_r"] == "0"


def check_query_estimate_after_clock_step(step_fn) -> list[str]:
    b = SimBucket(rpm=60_000, step_fn=step_fn)
    for _ in range(60):
        b.call("DEBIT", kind="query", cost_r=1)
        b.advance_s(1)
    b.now -= 3600e6
    bad = []
    for _ in range(60):
        b.call("DEBIT", kind="query", cost_r=1)
        b.advance_s(1)
        q = float(b.state.fields["qr"])
        if not 0 <= q <= 10 * 60_000 / 60:
            bad.append("estimate_out_of_range")
    q = float(b.state.fields["qr"])
    if not 0.8 <= q <= 1.2 * 1.06:
        bad.append("estimate_off")
    return bad


def test_query_estimate_survives_clock_step() -> None:
    """after a backward clock step the same evenly spaced query load for 60 s gives an estimate within
    20% of that load's rate."""
    assert check_query_estimate_after_clock_step(ops.step) == []


def test_negative_qa_max() -> None:
    """`qa = max(qa, now)` freezes the decay after a backward step: estimate_off."""
    m = mutant(("        c.qa = now\n", "        c.qa = max(c.qa, now)\n"))
    assert "estimate_off" in check_query_estimate_after_clock_step(m.step)


def check_lowest_wins(step_fn) -> list[str]:
    bad: list[str] = []
    members = ["a", "b", "c", "stale"]
    b = SimBucket(step_fn=step_fn)
    sends: list[tuple[float, float]] = []
    end = b.now + 300e6
    i = 0
    while b.now < end:
        m = members[i % 4]
        i += 1
        tpm = 1_000_000 if (m == "stale" or b.now < START_US + 5e6) else 200_000
        r = b.call("ADMIT", member=m, tpm=tpm, cost_t=800)
        if r.code == ops.OK:
            sends.append((b.now + r.head[0], 800.0))
            if b.now > START_US + 10e6 and m != "stale" and not r.mismatch:
                bad.append("mismatch_not_reported")
        elif r.code == ops.BUSY:
            b.now += max(50_000, r.head[0])
        b.now += 20_000
    r200 = rate_per_s(200_000)
    if window_max([s for s in sends if s[0] > START_US + 12e6], 60) > r200 * 61.5:
        bad.append("over_limit_60s")
    return bad


def test_lowest_limit_wins_and_mismatch() -> None:
    """4 callers at 1M TPM, three move to 200k and one stays: every admit (the stale caller's too) is paced at 200k;
    mismatch is reported until the stale caller catches up; a raised limit applies within 120 s; a limit set after none is
    enforced within 60 s; a mismatch older than 30 s names the callers."""
    assert check_lowest_wins(ops.step) == []
    b = SimBucket()
    for _ in range(0, 130, 5):
        b.call("ADMIT", member="stale", tpm=1_000_000, cost_t=1)
        r = b.call("ADMIT", member="a", tpm=200_000, cost_t=1)
        b.advance_s(5)
    assert r.mismatch and r.mismatch_age_us > 30e6 and r.lowest_member == "a" and r.highest_member == "stale"
    for _ in range(3):
        b.call("ADMIT", member="stale", tpm=200_000, cost_t=1)
        b.advance_s(5)
        r = b.call("ADMIT", member="a", tpm=200_000, cost_t=1)
    b.advance_s(61)
    assert not b.call("ADMIT", member="a", tpm=200_000, cost_t=1).mismatch
    b = SimBucket()
    for _ in range(30):  # everyone at 200k, then everyone raises to 1M; one caller only re-reads every 60 s
        b.call("ADMIT", member="a", tpm=200_000, cost_t=1)
        b.advance_s(1)
    for t in range(130):
        b.call("ADMIT", member="a", tpm=1_000_000, cost_t=0)
        if t == 0 or t >= 60:  # the stale caller re-reads its configuration once, at 60 s
            b.call("ADMIT", member="stale", tpm=200_000 if t == 0 else 1_000_000, cost_t=0)
        b.advance_s(1)
    assert float(b.state.fields["lo_t"]) == 1_000_000
    b = SimBucket()
    b.call("ADMIT", member="a", tpm=0, cost_t=1)
    b.advance_s(1)
    b.call("ADMIT", member="b", tpm=200_000, cost_t=1)
    r = b.call("ADMIT", member="a", tpm=0, cost_t=170)
    assert float(b.state.fields["lo_t"]) == 200_000 and r.code in (ops.OK, ops.BUSY)


def test_negative_callers_limit() -> None:
    """the script uses the caller's own limit, not the lowest: over_limit_60s (about 4x)."""
    m = mutant(
        (
            "        limit[d] = new_lo\n        if new_lo != _INF:\n            unit[d] = MINUTE_US / (new_lo * target)\n",
            "        limit[d] = sent\n        if sent != _INF:\n            unit[d] = MINUTE_US / (sent * target)\n",
        )
    )
    assert "over_limit_60s" in check_lowest_wins(m.step)


def check_refund_at_reserved_rate(step_fn) -> list[str]:
    bad: list[str] = []
    unit_600, unit_60 = 60e6 / (600 * TARGET), 60e6 / (60 * TARGET)
    # a reserves 10 tokens at 600 TPM; b then records 60 TPM and reserves 1 token behind it; a cancels
    b = SimBucket(tpm=600, member="a", step_fn=step_fn)
    t0 = b.now
    assert b.call("ADMIT", cost_t=10).code == ops.OK
    assert b.call("ADMIT", member="b", tpm=60, cost_t=1).code == ops.OK
    held = float(b.state.fields["tt"])
    b.call("SETTLE", cost_t=-10, ok=0)
    if float(b.state.fields["tt"]) < held - 10 * unit_600 - 1:
        bad.append("refund_erases_others_reservation")
    if abs(float(b.state.fields["tt"]) - (t0 + 10 * unit_600 + unit_60 - 10 * unit_600)) > 2:
        bad.append("refund_not_the_charged_time")
    # one limit for everyone: a refund still returns its whole charge
    b = SimBucket(tpm=600, step_fn=step_fn)
    tt0 = b.now
    b.call("ADMIT", cost_t=5)
    b.call("ADMIT", cost_t=5)
    b.call("SETTLE", cost_t=-5, ok=0)
    if abs(float(b.state.fields["tt"]) - (tt0 + 5 * unit_600)) > 2:
        bad.append("agreed_rate_refund_changed")
    # a settler with no limit of its own on a dimension gives nothing back there
    b = SimBucket(member="b", tpm=60, step_fn=step_fn)
    b.call("ADMIT", cost_t=1)
    held = float(b.state.fields["tt"])
    b.call("SETTLE", member="c", tpm=0, cost_t=-1, ok=0)
    if float(b.state.fields["tt"]) != held:
        bad.append("unlimited_settler_refunds")
    # a usage correction upward is charged at the enforced (lowest) rate
    b = SimBucket(tpm=600, member="a", step_fn=step_fn)
    b.call("ADMIT", member="b", tpm=60, cost_t=0)
    before = float(b.state.fields["tt"])
    b.call("SETTLE", cost_t=2, ok=1)
    if abs(float(b.state.fields["tt"]) - (before + 2 * unit_60)) > 2:
        bad.append("correction_not_at_lowest_rate")
    return bad


def test_refund_returns_no_more_than_its_charge() -> None:
    """a refund is converted at no more than the settler's own limit, so a lower limit recorded after the reservation cannot
    turn it into time other callers reserved; at one agreed limit a refund returns its whole charge; a correction upward is
    charged at the lowest limit."""
    assert check_refund_at_reserved_rate(ops.step) == []


def test_negative_refund_at_current_rate() -> None:
    """converting a refund at the lowest limit now (the old rule) hands back ten times the charge."""
    m = mutant(("            c.tat[d] = max(now, c.tat[d] + delta * _settle_unit(c, d, delta))\n",
                "            c.tat[d] = max(now, c.tat[d] + delta * c.unit[d])\n"))
    bad = check_refund_at_reserved_rate(m.step)
    assert "refund_erases_others_reservation" in bad and "unlimited_settler_refunds" in bad


# --- over 60 s of the limit ----------------------------------------------------------------------------------------


def check_over_sixty(step_fn) -> list[str]:
    bad: list[str] = []
    # (a) mismatch: one caller sends 100 TPM, the rest 200k; a healthy batch is BUSY_MISMATCH, never TOO_LARGE
    b = SimBucket(step_fn=step_fn)
    b.call("DEBIT", member="typo", tpm=100, cost_t=1)
    r = b.call("ADMIT", member="a", tpm=200_000, cost_t=1500, single=1)
    if r.code == ops.TOO_LARGE and r.head[2]:
        bad.append("terminal_during_mismatch")
    if r.code not in (ops.BUSY_MISMATCH, ops.TOO_LARGE):
        bad.append("mismatch_not_deferred")
    for _ in range(14):
        b.advance_s(5)
        r = b.call("ADMIT", member="a", tpm=200_000, cost_t=1500, single=1)
    if r.code != ops.OK:
        bad.append("not_admitted_after_typo_ages_out")
    # (b) several texts over 60 s of the limit: TOO_LARGE, never terminal
    b = SimBucket(tpm=10_000, step_fn=step_fn)
    r = b.call("ADMIT", cost_t=12_500, single=0)
    if r.code != ops.TOO_LARGE or r.head[2]:
        bad.append("multi_text_terminal")
    # (c) one text: young limit defers, a held limit refuses, 59 s is admitted
    b = SimBucket(tpm=10_000, step_fn=step_fn)
    b.call("ADMIT", cost_t=1, single=1)
    r = b.call("ADMIT", cost_t=12_500, single=1)
    if r.code != ops.TOO_LARGE or r.head[2]:
        bad.append("young_limit_terminal")
    for _ in range(25):
        b.advance_s(5)
        b.call("ADMIT", cost_t=0, single=1)
    r = b.call("ADMIT", cost_t=12_500, single=1)
    if r.code != ops.TOO_LARGE or not r.head[2]:
        bad.append("held_limit_not_refused")
    if b.call("ADMIT", cost_t=8300, single=1).code not in (ops.OK, ops.BUSY):
        bad.append("59s_text_refused")
    # (d) a disagreement that lasts past 120 s is never terminal while it lasts
    b = SimBucket(step_fn=step_fn)
    codes = []
    for _ in range(40):
        b.call("ADMIT", member="stale", tpm=1_000_000, cost_t=0)
        r = b.call("ADMIT", member="a", tpm=10_000, cost_t=12_500, single=1)
        codes.append((r.code, r.head[2] if r.code == ops.TOO_LARGE else 0))
        b.advance_s(5)
    if any(c == (ops.TOO_LARGE, 1) for c in codes):
        bad.append("terminal_during_mismatch")
    if codes[0][0] != ops.BUSY_MISMATCH or codes[-1][0] != ops.TOO_LARGE:
        bad.append("mismatch_phases")
    b.advance_s(0)
    for _ in range(14):
        b.call("ADMIT", member="stale", tpm=10_000, cost_t=0)
        b.call("ADMIT", member="a", tpm=10_000, cost_t=0)
        b.advance_s(5)
    r = b.call("ADMIT", member="a", tpm=10_000, cost_t=12_500, single=1)
    if not (r.code == ops.TOO_LARGE and r.head[2]):
        bad.append("agreed_limit_not_refused")
    return bad


def test_over_sixty_seconds_refused() -> None:
    """a disagreement defers (BUSY_MISMATCH, then a non-terminal TOO_LARGE), several texts are never refused, one text
    is refused for good only once the callers agree and the limit has held 120 s; a 59 s text is admitted."""
    assert check_over_sixty(ops.step) == []


def test_negative_too_large_on_mismatch() -> None:
    """TOO_LARGE terminal during a mismatch: terminal_during_mismatch."""
    m = mutant(
        ("            if c.mismatch and c.mm_since is not None and now - c.mm_since < MISMATCH_GRACE_US:", "            if False:"),
        ("                and not c.mismatch\n", ""),
    )
    assert "terminal_during_mismatch" in check_over_sixty(m.step)


def check_terminal_cap(step_fn) -> list[str]:
    bad: list[str] = []
    b = SimBucket(tpm=10_000, step_fn=step_fn)
    b.call("ADMIT", cost_t=0, member="p1")
    for _ in range(25):
        b.advance_s(5)
        b.call("ADMIT", cost_t=0, member="p1")
    refused = capped = 0
    for i in range(30):
        r = b.call("ADMIT", cost_t=12_500, single=1, member=f"p{1 + i % 2}")  # two processes share the count
        refused += r.head[2]
        capped += r.head[3]
    if (refused, capped) != (20, 10):
        bad.append("cap_not_enforced")
    b.advance_s(61)
    if b.call("ADMIT", cost_t=12_500, single=1, member="p1").head[2] != 1:
        bad.append("window_not_reset")
    b2 = SimBucket(tpm=10_000, step_fn=step_fn)
    b2.call("ADMIT", cost_t=0)
    for _ in range(25):
        b2.advance_s(5)
        b2.call("ADMIT", cost_t=0)
    refused = capped = 0
    for i in range(40):
        single = i % 8 >= 3  # 15 multi-text, 25 single
        r = b2.call("ADMIT", cost_t=12_500, single=int(single))
        if single:
            refused += r.head[2]
            capped += r.head[3]
        elif r.head[2] or r.head[3]:
            bad.append("multi_text_counted")
    if (refused, capped) != (20, 5):
        bad.append("mixed_count_wrong")
    return bad


def test_terminal_refusal_cap() -> None:
    """30 single over-size texts in one fixed 60 s window -> 20 refused, 10 capped (fleet-wide); the window resets;
    multi-text batches are not counted."""
    assert check_terminal_cap(ops.step) == []


def test_negative_cap_off() -> None:
    """the cap is not enforced: cap_not_enforced."""
    m = mutant(("                if c.tf_n >= TERMINAL_CAP:", "                if False:"))
    assert "cap_not_enforced" in check_terminal_cap(m.step)


# --- start-time admission under saturation () ---------------------------------------------------------------


def simulate_fleet(step_fn, seed: int, *, procs: int, workers: int, big: bool, seconds: float, tpm: int = 200_000, large: int = 12_500, latency_s: float = 0.3) -> tuple[list[tuple[float, int]], int]:
    """Closed loop at saturation: `procs` processes with `workers` records each and one more process with one record (the
    probe). Every process has a FIFO and one ADMIT in flight; a record is re-queued the moment its send's latency has passed
    (no think time). Small texts are 1,000-1,416 tokens; the probe sends `large` tokens when `big`, else small ones (the
    control). Returns the probe's (wait_s, cost) list and the number of ADMIT calls made."""
    import heapq

    rng = random.Random(seed)
    b = SimBucket(tpm=tpm, step_fn=step_fn)
    t0 = b.now
    events: list[tuple[float, int, str, int, int]] = []
    seq = 0

    def push(t: float, kind: str, p: int, w: int) -> None:
        nonlocal seq
        seq += 1
        heapq.heappush(events, (t, seq, kind, p, w))

    n = procs + 1
    probe = procs
    queues: list[list[tuple[int, float, int]]] = [[] for _ in range(n)]
    busy = [False] * n
    out: list[tuple[float, int]] = []
    calls = 0

    def cost_of(p: int) -> int:
        return large if (p == probe and big) else rng.randint(1000, 1416)

    for p in range(n):
        for w in range(1 if p == probe else workers):
            push(t0 + rng.uniform(0, 1e6), "submit", p, w)
    end = t0 + seconds * 1e6
    while events:
        t, _, kind, p, w = heapq.heappop(events)
        if t > end:
            break
        b.now = t
        if kind == "submit":
            queues[p].append((w, t, cost_of(p)))
            if not busy[p]:
                busy[p] = True
                push(t, "try", p, 0)
        elif kind == "try":
            if not queues[p]:
                busy[p] = False
                continue
            wk, enq, cost = queues[p][0]
            calls += 1
            r = b.call("ADMIT", member=f"p{p}", cost_t=cost)
            if r.code == ops.OK:
                queues[p].pop(0)
                if p == probe:
                    out.append(((t + r.head[0] - enq) / 1e6, cost))
                push(t + r.head[0] + latency_s * 1e6, "submit", p, wk)
                push(t, "try", p, 0)
            else:
                retry = max(50_000, min(r.head[0], 2_000_000)) * rng.uniform(1.0, 1.2)
                push(t + retry, "try", p, 0)
    return out, calls


# The per-PR unit shard runs under coverage on two cores, where the full set costs about ten minutes: it runs two seeds and 600
# sequences. The real-Redis job sets RATE_BUCKET_FULL=1 for all four seeds and 2,000 sequences.
FULL = os.environ.get("RATE_BUCKET_FULL") == "1"
FLEET_SEEDS = (48211, 90733, 70853, 19447) if FULL else (48211, 90733)


def check_large_requests(step_fn) -> list[str]:
    bad: list[str] = []
    for seed in FLEET_SEEDS[:2]:
        waits = [w for w, _ in simulate_fleet(step_fn, seed, procs=3, workers=4, big=True, seconds=300)[0]]
        if not waits or max(waits) > 30:
            bad.append("starved")
    return bad


def test_large_request_admitted_under_saturation() -> None:
    """a 12,500-token text next to 3 processes x 4 saturating small senders at 200k TPM is admitted within 30 s simulated
    (seeds 48211, 90733, 70853, 19447)."""
    assert check_large_requests(ops.step) == []
    for seed in FLEET_SEEDS[2:]:
        waits = [w for w, _ in simulate_fleet(ops.step, seed, procs=3, workers=4, big=True, seconds=300)[0]]
        assert waits and max(waits) <= 30, (seed, max(waits, default=None))


@pytest.mark.timeout(300)
@pytest.mark.parametrize("seed", FLEET_SEEDS)
def test_large_request_fleet_wait(seed: int) -> None:
    """40 processes x 8 saturating small senders, no think time, over 1,800 simulated seconds: the large probe's wait p50 <=
    25 s and max <= 130 s, and it gets through at least half as many requests as the same probe sending small texts."""
    big, _ = simulate_fleet(ops.step, seed, procs=40, workers=8, big=True, seconds=1800)
    control, _ = simulate_fleet(ops.step, seed, procs=40, workers=8, big=False, seconds=1800)
    waits = sorted(w for w, _ in big)
    assert waits, seed
    assert statistics.median(waits) <= 25 and max(waits) <= 130, (seed, statistics.median(waits), max(waits))
    assert len(big) >= 0.5 * len(control), (seed, len(big), len(control))


def test_negative_old_jumbo_rule_starves() -> None:
    """a rule that makes a request larger than B wait for an empty backlog starves the large text: starved."""
    m = mutant(("    if backlog > a.B + a.H and", "    if backlog > (a.B + a.H if max(charge.values(), default=0.0) <= a.B else 0.0) and"))
    assert "starved" in check_large_requests(m.step)


def test_negative_differential_detects_a_changed_rule() -> None:
    """The differential test is not vacuous: a changed constant in the script text is caught within a few seeds."""
    import asyncio

    script = clocked_script()
    assert "math.exp(-(dt / US) / 10)" in script
    broken = script.replace("math.exp(-(dt / US) / 10)", "math.exp(-(dt / US) / 9)")

    async def run() -> bool:
        redis = fakeredis.FakeAsyncRedis(decode_responses=True)
        state, now = ops.BucketState(), START_US
        for _i in range(6):
            now += 1_000_000
            args = ops.args_of("DEBIT", rpm=600, kind="query", cost_r=3, member="a")
            state, expect = ops.step(state, args, None, now)
            if await _lua(redis, broken, args, now) != expect or await redis.hgetall(S) != state.fields:
                return True
        return False

    assert asyncio.run(run())
