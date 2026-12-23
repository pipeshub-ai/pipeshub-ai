"""A refund of an unsent ticket takes back its time only when no grant came after it.

The reported case: two admissions of 34 requests at 1,200 requests a minute start at +0 s and +1.70 s. If the first is refunded
as unsent, the key's next admission must not start inside the second's slot. The rule is carried by ``seq`` (the grant's number,
returned by an OK admission and sent back with the refund) against the stored count of grants ``an``. After-send corrections
keep the rule they always had, and a test pins how much of the next slot they can take.
"""

from __future__ import annotations

import asyncio
import random
from typing import Any

import fakeredis
import pytest

from app.services.llm_gateway import rate_bucket as rb
from app.services.llm_gateway import rate_bucket_ops as ops
from tests.support import rate_bucket_v1_lua as v1_lua
from tests.support import rate_bucket_v1_ops as v1_ops
from tests.support.rate_bucket_clock import CLOCK_ARGV_INDEX, clocked_script, normalise
from tests.support.rate_bucket_fakes import FakeStore, make_bucket, run_virtual

T0 = 1_800_000_000_000_000.0
CHARGE_S = 34 * 0.05  # 34 requests at 1,200 a minute and a 100% target is 1.7 s of the rate


class Key:
    """One bucket key on the reference (or the frozen previous reference), on a clock the test moves."""

    def __init__(self, step=ops.step, *, rpm: int = 1200) -> None:
        self.step, self.state, self.now, self.kw = step, ops.BucketState(), T0, {"rpm": rpm, "target": 1_000_000}

    def call(self, op: str, member: str = "a", **kw: object) -> list[object]:
        args = ops.args_of(op, member=member, **{**self.kw, **kw})
        self.state, reply = self.step(self.state, args, None, self.now)
        return reply

    def admit(self, member: str = "a", **kw: object) -> dict[str, float]:
        while True:
            r = self.call("ADMIT", member, **kw)
            if r[0] == ops.BUSY:
                self.now += max(50_000, int(r[1]))
                continue
            assert r[0] == ops.OK, r
            return {"start": (self.now + int(r[1]) - T0) / 1e6, "seq": int(r[7]) if len(r) > 7 else -1}

    def ahead(self) -> float:
        return (float(self.state.fields["tr"]) - self.now) / 1e6


def _two() -> tuple[Key, dict[str, float], dict[str, float]]:
    k = Key()
    return k, k.admit(cost_r=34), k.admit(cost_r=34)


def test_an_unsent_refund_of_an_earlier_ticket_does_not_reopen_a_later_send_time() -> None:
    k, a1, a2 = _two()
    assert (a1["start"], a2["start"]) == (0.0, pytest.approx(CHARGE_S, abs=0.01))
    k.call("SETTLE", cost_r=-34, seq=a1["seq"])  # the first is cancelled unsent while the second holds the key's tail
    a3 = k.admit(cost_r=34)
    assert a3["start"] >= a2["start"] + CHARGE_S - 0.01, "the third admission started inside the second's slot"


def test_the_refund_without_a_seq_keeps_the_rule_it_always_had() -> None:
    k, a1, a2 = _two()
    k.call("SETTLE", cost_r=-34)  # no seq: the old caller, or a store that numbered nothing
    assert k.admit(cost_r=34)["start"] == pytest.approx(a2["start"], abs=0.01)


def test_the_tail_ticket_gets_all_of_its_time_back() -> None:
    k, a1, a2 = _two()
    k.call("SETTLE", cost_r=-34, seq=a2["seq"])
    assert k.ahead() == pytest.approx(CHARGE_S, abs=0.01)  # only the second's slot came back; the first's is still ahead
    k.call("SETTLE", cost_r=-34, seq=a1["seq"])  # no longer the tail: nothing more comes back
    assert k.ahead() == pytest.approx(CHARGE_S, abs=0.01)
    solo = Key()
    t = solo.admit(cost_r=34)
    solo.call("SETTLE", cost_r=-34, seq=t["seq"])
    assert solo.ahead() == pytest.approx(0.0, abs=0.01)


def test_an_after_send_correction_takes_back_at_most_what_it_corrects() -> None:
    """After a send the correction keeps today's rule. It can take time back from a later slot, but never more than the amount
    corrected: here 33 of the first ticket's 34 requests were never sent, 1.65 s, so the next start is at most that far
    before the second slot's end."""
    k, a1, a2 = _two()
    k.now += 300_000
    k.call("SETTLE", cost_r=1 - 34, ok=1, epoch=0)
    a3 = k.admit(cost_r=34)
    assert a3["start"] >= (a2["start"] + CHARGE_S) - 33 * 0.05 - 0.01


def test_a_key_with_no_count_starts_it_from_the_clock_so_a_stale_ticket_cannot_match() -> None:
    k = Key()
    first = k.admit(cost_r=34)
    assert first["seq"] == int(T0) + 1
    k.state = ops.BucketState()  # the store lost the key (failover, flush, expiry) with the ticket outstanding
    k.now += 5_000_000
    stranger = k.admit(cost_r=34)
    assert stranger["seq"] > first["seq"]
    k.call("SETTLE", cost_r=-34, seq=first["seq"])
    assert k.admit(cost_r=34)["start"] >= stranger["start"] + CHARGE_S - 0.01


def test_a_ticket_whose_key_has_no_count_refunds_nothing() -> None:
    k = Key()
    k.call("SETTLE", cost_r=-34, seq=3)  # the key was never admitted on: nothing granted can be this ticket
    k.call("ADMIT", cost_r=34)
    ahead = k.ahead()
    k.call("SETTLE", cost_r=-34, seq=3)
    assert k.ahead() == ahead


@pytest.mark.parametrize("raw,seq", [([0, 0, 0, 0, 0, "", ""], -1), ([0, 0, 0, 0, 0, "", "", 7], 7), ([b"0", b"5", b"1", b"0", b"0", b"", b"", b"9"], 9)])
def test_a_reply_is_read_with_and_without_the_trailing_number(raw: list[Any], seq: int) -> None:
    assert rb.parse_reply(raw).seq == seq


# --- two versions of the script over one stored state (a rolling upgrade) ---------------------------------------------

def test_the_previous_and_current_reference_alternate_over_one_state() -> None:
    rng = random.Random(7)
    k = Key()
    for i in range(300):
        old = i % 2 == 0
        k.step = v1_ops.step if old else ops.step
        op = rng.choice(["ADMIT", "ADMIT", "SETTLE", "DEBIT", "MEMBERS", "THROTTLE"])
        kw: dict[str, object] = {"cost_r": rng.choice([1, 5, 34]), "member": f"p{i % 3}"}
        if op == "SETTLE":
            kw["cost_r"] = -rng.choice([1, 5, 34])
            kw["seq"] = rng.choice([-1, int(k.state.fields.get("an", 0) or 0), 5])
        reply = k.call(op, **kw)
        assert reply[0] != ops.INVALID, (i, op, kw)
        k.now += rng.choice([1_000, 100_000, 2_000_000])
        if i == 0:
            continue
        assert "an" in k.state.fields or old, "the current version writes its count"


def test_the_previous_version_keeps_the_count_and_does_not_add_its_own_grants() -> None:
    k = Key()
    first = k.admit(cost_r=34)  # current
    k.step = v1_ops.step
    k.admit(member="old", cost_r=34)  # an old pod's grant: nobody counts it
    assert k.state.fields["an"] == str(first["seq"])
    k.step = ops.step
    third = k.admit(cost_r=34)
    assert third["seq"] == first["seq"] + 1


async def _eval(redis: fakeredis.FakeAsyncRedis, script: str, args: dict[str, str], now: float) -> list[object]:
    argv = [args[n] for n in ops.ARG_NAMES] + [str(int(now))]
    return normalise(await redis.eval(script, 2, "{emb:v}:s", "{emb:v}:m", *argv))  # type: ignore[return-value]


async def test_the_previous_and_current_script_alternate_over_one_hash() -> None:
    old_script = v1_lua.render(f"local now = tonumber(ARGV[{CLOCK_ARGV_INDEX}])")
    new_script = clocked_script()
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    rng = random.Random(11)
    now = T0
    for i in range(200):
        old = i % 2 == 0
        op = rng.choice(["ADMIT", "ADMIT", "SETTLE", "DEBIT", "THROTTLE"])
        kw: dict[str, object] = {"cost_r": rng.choice([1, 5, 34]), "member": f"p{i % 3}", "rpm": 1200, "target": 1_000_000}
        if op == "SETTLE":
            kw["cost_r"] = -rng.choice([1, 5, 34])
            kw["seq"] = rng.choice([-1, 5, int(float(await redis.hget("{emb:v}:s", "an") or 0))])
        args = ops.args_of(op, **kw)
        reply = await _eval(redis, old_script if old else new_script, args, now)
        assert reply[0] != ops.INVALID, (i, op, kw, reply)
        now += rng.choice([1_000, 100_000, 2_000_000])
    assert "an" in await redis.hgetall("{emb:v}:s"), "an old script's write dropped the count"
    await redis.aclose()


async def test_a_script_call_with_the_last_argument_left_out_is_valid() -> None:
    """The script reads ``seq`` only when it is sent, so a call built before the argument existed is not refused."""
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    args = ops.args_of("ADMIT", rpm=1200, target=1_000_000, member="a", cost_r=1)
    argv = [args[n] for n in ops.ARG_NAMES][:16]
    reply = normalise(await redis.eval(clocked_script().replace(f"ARGV[{CLOCK_ARGV_INDEX}]", "ARGV[17]"), 2, "{emb:x}:s", "{emb:x}:m", *argv, str(int(T0))))
    assert reply[0] == ops.OK  # type: ignore[index]
    await redis.aclose()


# --- the admitter ------------------------------------------------------------------------------------------------------

LIMITS = rb.RateLimits(tpm=200_000)


@pytest.mark.parametrize("batch", [False, True], ids=["redis-shaped", "batched-store"])
def test_a_cancelled_head_is_refunded_before_the_next_admission(batch: bool) -> None:
    """A is cancelled while its ADMIT is in flight and B is queued behind it: the refund reaches the store before B's ADMIT,
    or B's grant would follow it and the refund would miss the key's tail."""

    async def main() -> None:
        store = FakeStore()
        b = make_bucket(store, "p0", LIMITS, batch_writes=batch)
        a = asyncio.create_task(b.admit(rb.Cost(1, 5000)))
        for _ in range(3):
            await asyncio.sleep(0)
        c = asyncio.create_task(b.admit(rb.Cost(1, 5000)))
        await asyncio.sleep(0)
        a.cancel()
        with pytest.raises(asyncio.CancelledError):
            await a
        await c
        await asyncio.sleep(1)
        await b.drain()
        assert [op for _, _, op in store.log][:3] == ["ADMIT", "SETTLE", "ADMIT"], store.log

    run_virtual(main)


@pytest.mark.parametrize("batch", [False, True], ids=["redis-shaped", "batched-store"])
def test_only_the_last_grant_of_a_process_sends_its_unsent_refund(batch: bool) -> None:
    async def main() -> None:
        store = FakeStore()
        b = make_bucket(store, "p0", LIMITS, batch_writes=batch)
        first = await b.admit(rb.Cost(1, 5000))
        second = await b.admit(rb.Cost(1, 5000))
        assert second.seq > first.seq >= 0
        before = rb.METRICS["embed_rate_refund_not_tail_total"]
        tat = float(store.state.fields["tt"])
        await b.settle(first, None, ok=False)  # not the last grant: nothing can match, nothing is sent
        await asyncio.sleep(1)
        await b.drain()
        assert store.calls_by_op.get("SETTLE", 0) == 0 and float(store.state.fields["tt"]) == tat
        assert rb.METRICS["embed_rate_refund_not_tail_total"] == before + 1
        await b.settle(second, None, ok=False)  # the last grant: the one refund goes, and the TAT comes back
        await asyncio.sleep(1)
        await b.drain()
        assert store.calls_by_op["SETTLE"] == 1
        assert float(store.state.fields["tt"]) < tat

    run_virtual(main)


@pytest.mark.parametrize("batch", [False, True], ids=["redis-shaped", "batched-store"])
def test_a_burst_of_cancellations_costs_one_settle(batch: bool) -> None:
    async def main() -> None:
        store = FakeStore()
        b = make_bucket(store, "p0", LIMITS, batch_writes=batch)
        tickets = [await b.admit(rb.Cost(1, 1000)) for _ in range(20)]
        for t in tickets:
            await b.settle(t, None, ok=False)
        await asyncio.sleep(1)
        await b.drain()
        assert store.calls_by_op.get("SETTLE", 0) == 1

    run_virtual(main)
