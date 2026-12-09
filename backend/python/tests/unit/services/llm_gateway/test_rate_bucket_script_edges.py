"""Edge rules run through both engines at once: after every call the Lua script and the Python reference must give the same
reply and leave the same stored strings, and the scenario then asserts the rule on the reference's reply.

A rule that only one engine implements, or that the two read differently, fails on the first call where they differ.
"""

from __future__ import annotations

import fakeredis
import pytest

from app.services.llm_gateway import rate_bucket_ops as ops
from app.services.llm_gateway.rate_bucket_lua import RATE_BUCKET_LUA
from tests.support.rate_bucket_clock import clocked_script, normalise
from tests.support.rate_bucket_sim import START_US, mutant

S, M = "{emb:e}:s", "{emb:e}:m"
HOUR_US = 3_600_000_000


class Twin:
    """One bucket held by the reference and by the script (on fakeredis), driven by one simulated clock."""

    def __init__(self, *, script: str | None = None, step_fn=ops.step) -> None:
        self.script = script or clocked_script()
        self.step_fn = step_fn
        self.redis = fakeredis.FakeAsyncRedis(decode_responses=True)
        self.state = ops.BucketState()
        self.now = float(START_US)

    async def call(self, op: str, **kw: object) -> list[object]:
        args = ops.args_of(op, **kw)  # type: ignore[arg-type]
        return await self.call_raw(args)

    async def call_raw(self, args: dict[str, str]) -> list[object]:
        self.state, expect = self.step_fn(self.state, args, None, self.now)
        argv = [args[name] for name in ops.ARG_NAMES] + [str(int(self.now))]
        got = normalise(await self.redis.eval(self.script, 2, S, M, *argv))
        assert got == expect, (args, got, expect)
        stored = await self.redis.hgetall(S)
        assert stored == {k: v for k, v in self.state.fields.items() if k in ops.KNOWN_FIELDS}, args
        return expect

    async def close(self) -> None:
        await self.redis.aclose()


# --- a backward step of the store clock --------------------------------------------------------------------------------


async def _mismatch_after_a_step_back(twin: Twin) -> float:
    """Callers disagree (200k and 1M TPM) while the clock is one hour ahead; then it steps back one hour. Returns how long,
    in seconds after the step, an over-size request kept getting BUSY_MISMATCH."""
    twin.now += HOUR_US
    await twin.call("ADMIT", tpm=200_000, member="a", cost_t=1)
    await twin.call("ADMIT", tpm=1_000_000, member="b", cost_t=1)
    twin.now -= HOUR_US
    stepped, last = twin.now, None
    for _ in range(80):
        await twin.call("ADMIT", tpm=200_000, member="a", cost_t=1)
        await twin.call("ADMIT", tpm=1_000_000, member="b", cost_t=1)
        reply = await twin.call("ADMIT", tpm=200_000, member="a", cost_t=200_000)
        if reply[0] == ops.BUSY_MISMATCH:
            last = twin.now
        twin.now += 5_000_000
    return 0.0 if last is None else (last - stepped) / 1e6


async def test_mismatch_busy_is_bounded_after_the_clock_steps_back() -> None:
    """BUSY_MISMATCH lasts at most 120 s even when the store clock stepped back an hour in the middle of it."""
    twin = Twin()
    lasted = await _mismatch_after_a_step_back(twin)
    await twin.close()
    assert 0 < lasted <= 125, lasted


async def test_negative_python_without_the_time_clamp_holds_mismatch_for_the_step() -> None:
    """control: reading stored instants as they are keeps BUSY_MISMATCH for about the size of the step."""
    broken = mutant(("return None if x is None else min(x, now)", "return x"))
    twin = Twin(step_fn=broken.step)
    with pytest.raises(AssertionError):  # the reference no longer matches the script, and
        await _mismatch_after_a_step_back(twin)
    await twin.close()
    # on the reference alone the bound is lost
    state, now, last = ops.BucketState(), float(START_US) + HOUR_US, None
    for member, tpm in (("a", 200_000), ("b", 1_000_000)):
        state, _ = broken.step(state, ops.args_of("ADMIT", tpm=tpm, member=member, cost_t=1), None, now)
    now -= HOUR_US
    stepped = now
    for _ in range(80):
        for member, tpm, cost in (("a", 200_000, 1), ("b", 1_000_000, 1), ("a", 200_000, 200_000)):
            state, raw = broken.step(state, ops.args_of("ADMIT", tpm=tpm, member=member, cost_t=cost), None, now)
        if raw[0] == ops.BUSY_MISMATCH:
            last = now
        now += 5_000_000
    assert last is not None and (last - stepped) / 1e6 > 300, "still BUSY_MISMATCH at the end of the 400 s run"


async def test_negative_script_without_the_time_clamp_diverges() -> None:
    """control: the script reading stored instants as they are is caught by the twin (the engines differ)."""
    assert "return math.min(x, now)" in RATE_BUCKET_LUA
    twin = Twin(script=clocked_script().replace("return math.min(x, now)", "return x"))
    with pytest.raises(AssertionError):
        await _mismatch_after_a_step_back(twin)
    await twin.close()


async def test_a_stale_lowest_limit_expires_after_the_clock_steps_back() -> None:
    """the lowest limit is forgotten 60 s after it was last sent, counted from the step, not from the old clock."""
    twin = Twin()
    twin.now += HOUR_US
    await twin.call("ADMIT", tpm=10_000, member="a", cost_t=1)
    twin.now -= HOUR_US
    await twin.call("ADMIT", tpm=1_000_000, member="b", cost_t=1)
    assert twin.state.fields["lo_t"] == "10000"  # still inside its 60 s
    twin.now += 61_000_000
    await twin.call("ADMIT", tpm=1_000_000, member="b", cost_t=1)
    assert twin.state.fields["lo_t"] == "1000000"
    await twin.close()


async def test_the_terminal_window_restarts_after_the_clock_steps_back() -> None:
    """the 20-per-60-s cap of terminal refusals counts from the step: 61 s later a single over-size text is refused again."""
    twin = Twin()
    await twin.call("ADMIT", tpm=10_000, member="a", cost_t=0)
    for _ in range(25):
        twin.now += 5_000_000
        await twin.call("ADMIT", tpm=10_000, member="a", cost_t=0)
    twin.now += HOUR_US
    for _ in range(21):
        await twin.call("ADMIT", tpm=10_000, member="a", cost_t=12_500, single=1)
    twin.now -= HOUR_US
    await twin.call("ADMIT", tpm=10_000, member="a", cost_t=0)
    capped = await twin.call("ADMIT", tpm=10_000, member="a", cost_t=12_500, single=1)
    assert capped[0] == ops.TOO_LARGE
    twin.now += 61_000_000
    await twin.call("ADMIT", tpm=10_000, member="a", cost_t=0)
    again = await twin.call("ADMIT", tpm=10_000, member="a", cost_t=12_500, single=1)
    assert again[0] == ops.TOO_LARGE and again[3] == 1, again
    await twin.close()


# --- the terminal cap and the pause streak on the production script -------------------------------------------------------


async def test_terminal_cap_is_20_per_60_s_on_the_script() -> None:
    """30 single over-size texts in one window: 20 refused for good, 10 capped; the script counts exactly like the reference."""
    twin = Twin()
    await twin.call("ADMIT", tpm=10_000, member="p1", cost_t=0)
    for _ in range(25):
        twin.now += 5_000_000
        await twin.call("ADMIT", tpm=10_000, member="p1", cost_t=0)
    refused = capped = 0
    for i in range(30):
        r = await twin.call("ADMIT", tpm=10_000, member=f"p{1 + i % 2}", cost_t=12_500, single=1)
        refused += r[3]
        capped += r[4]
    assert (refused, capped) == (20, 10)
    await twin.close()


async def test_negative_script_cap_of_21_is_caught() -> None:
    """control: a script that allows 21 terminal refusals differs from the reference."""
    assert "tf_n >= 20" in RATE_BUCKET_LUA
    twin = Twin(script=clocked_script().replace("tf_n >= 20", "tf_n >= 21"))
    with pytest.raises(AssertionError):
        await _run_the_cap_scenario(twin)
    await twin.close()


async def _run_the_cap_scenario(twin: Twin) -> None:
    await twin.call("ADMIT", tpm=10_000, member="p1", cost_t=0)
    for _ in range(25):
        twin.now += 5_000_000
        await twin.call("ADMIT", tpm=10_000, member="p1", cost_t=0)
    for i in range(30):
        await twin.call("ADMIT", tpm=10_000, member=f"p{1 + i % 2}", cost_t=12_500, single=1)


async def test_the_pause_streak_resets_only_after_120_s() -> None:
    """a second 429 60 s after the first still escalates (2 s, not 1 s); one 130 s later starts again at 1 s."""
    twin = Twin()
    kw = {"tpm": 200_000, "member": "a", "hint_us": 0, "rand": 0}
    first = await twin.call("THROTTLE", epoch=-1, **kw)
    assert first[1] == 1_000_000
    twin.now += 60_000_000
    second = await twin.call("THROTTLE", epoch=first[2], **kw)
    assert second[1] == 2_000_000, "inside 120 s the streak continues"
    twin.now += 130_000_000
    third = await twin.call("THROTTLE", epoch=second[2], **kw)
    assert third[1] == 1_000_000, "after 120 s of quiet it starts again"
    await twin.close()


# --- the two engines read the same text the same way -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("rpm", "0x10"), ("rpm", "٦٠٠"), ("rpm", "1_0"), ("rpm", "600 "), ("rpm", "+600"), ("rpm", "6e2"), ("rpm", "600."),
        ("rpm", ".5"), ("rpm", "inf"), ("rpm", "nan"), ("tpm", "1e400"), ("epoch", "0x0"), ("epoch", "-1"), ("epoch", "٠"),
        ("ok", "0.5"), ("ok", "1"), ("ok", "0"), ("ok", "٠"), ("single", "0.5"), ("single", "1.0"), ("cost_t", "-5"),
        ("cost_t", "1e3"), ("rand", "0.25"), ("rand", "٠.٢"),
    ],
)  # fmt: skip
async def test_argument_text_is_read_alike(name: str, text: str) -> None:
    """hex, non-ASCII digits, underscores, spaces, inf, nan and a fractional flag are refused by both engines; plain decimal
    text is read by both (and the reply and stored strings are equal either way)."""
    twin = Twin()
    args = ops.args_of("SETTLE", rpm=600, tpm=200_000, member="a", cost_r=-1, cost_t=-1, ok=1, epoch=0)
    args[name] = text
    reply = await twin.call_raw(args)
    refused = text in {"0x10", "٦٠٠", "1_0", "600 ", "inf", "nan", "1e400", "0x0", "٠", "0.5", "٠.٢", ".5"}
    if name in ("ok", "single") and text == "1.0":
        refused = False
    assert (reply[0] == ops.INVALID) == refused, (name, text, reply)
    await twin.close()


async def test_negative_script_with_tonumber_reads_hex() -> None:
    """control: the script's own ``tonumber`` accepts hex, so replacing the strict reader brings back a divergence."""
    twin = Twin(script=clocked_script().replace("local x = strict(ARGV[i])", "local x = tonumber(ARGV[i])"))
    args = ops.args_of("SETTLE", rpm=600, tpm=200_000, member="a", cost_r=-1, cost_t=-1, ok=1, epoch=0)
    args["rpm"] = "0x10"
    with pytest.raises(AssertionError):
        await twin.call_raw(args)
    await twin.close()
