"""The stored "highest limit seen at" and "lowest limit set at" instants are read as ``min(x, now)``, so a store clock that
stepped back does not keep them in the future.

Scenario (the same for every engine): a limit is sent while the clock is one hour ahead; the clock then steps back one hour.
A single text bigger than a minute of the limit must become a terminal refusal once the limit has been steady for 120 s.
Without the clamp on either instant the refusal never comes within 900 s, for as long as the step lasts.

The Lua script and the reference are run together (any difference between them fails on the first call); the PostgreSQL
engine runs the reference inside its transaction, so it gets the same scenario through a fake database.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import fakeredis
import pytest

from app.services.llm_gateway import rate_bucket as rb
from app.services.llm_gateway import rate_bucket_ops as ops
from app.services.llm_gateway.rate_bucket_lua import RATE_BUCKET_LUA
from app.services.pg_state import PgState
from tests.support.rate_bucket_clock import clocked_script, normalise
from tests.support.rate_bucket_sim import START_US, mutant
from tests.unit.services.llm_gateway.test_rate_bucket_pg_clock import _Db

US, HOUR = 1_000_000, 3_600_000_000
HI_CLAMP = ('at_hi = rd_time("hi_%s_at" % d)', 'at_hi = rd("hi_%s_at" % d)')
SET_CLAMP = ('lo_set[d] = rd_time("lo_%s_set" % d)', 'lo_set[d] = rd("lo_%s_set" % d)')
LUA_HI = "tnum(st['hi_' .. d .. '_at'])"
LUA_SET = "lo_set[d] = tnum(st['lo_' .. d .. '_set'])"
Admit = Callable[..., Awaitable[tuple[int, int]]]
SCENARIOS = ("hi", "set")


async def _first_terminal(admit: Admit, scenario: str) -> int | None:
    """Seconds after the step back at which the over-size single text is refused for good; None if not within 900 s.
    ``admit(offset_us, **kw)`` returns ``(code, terminal)``; offset +HOUR is the clock before the step."""
    if scenario == "hi":  # another caller once sent a higher limit while the clock was ahead
        await admit(HOUR, tpm=1_000_000, member="b", cost_t=1)
    else:  # the (same) limit was set while the clock was ahead
        await admit(HOUR, tpm=10_000, member="a", cost_t=1)
    for i in range(0, 900, 5):
        await admit(i * US, tpm=10_000, member="a", cost_t=0)
        code, terminal = await admit(i * US, tpm=10_000, member="a", cost_t=12_500, single=1)
        if code == ops.TOO_LARGE and terminal == 1:
            return i
    return None


def _reference_admit(step_fn: Callable) -> Admit:
    state = {"s": ops.BucketState()}

    async def admit(offset_us: int, **kw: object) -> tuple[int, int]:
        state["s"], raw = step_fn(state["s"], ops.args_of("ADMIT", **kw), None, float(START_US + offset_us))
        return raw[0], raw[3] if len(raw) > 3 else 0

    return admit


def _twin_admit(script: str, step_fn: Callable = ops.step) -> tuple[Admit, fakeredis.FakeAsyncRedis]:
    """Lua on fakeredis and a reference driven together; any difference in reply or stored text fails."""
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    state = {"s": ops.BucketState()}

    async def admit(offset_us: int, **kw: object) -> tuple[int, int]:
        now = float(START_US + offset_us)
        args = ops.args_of("ADMIT", **kw)
        state["s"], expect = step_fn(state["s"], args, None, now)
        argv = [args[n] for n in ops.ARG_NAMES] + [str(int(now))]
        got = normalise(await redis.eval(script, 2, "{emb:e}:s", "{emb:e}:m", *argv))
        assert got == expect, (args, got, expect)
        stored = await redis.hgetall("{emb:e}:s")
        assert stored == {k: v for k, v in state["s"].fields.items() if k in ops.KNOWN_FIELDS}, args
        return expect[0], expect[3] if len(expect) > 3 else 0

    return admit, redis


def _pg_admit(monkeypatch: pytest.MonkeyPatch, step_fn: Callable = ops.step) -> Admit:
    db = _Db()
    engine = rb.PgEngine(PgState(runtime=db))  # type: ignore[arg-type]
    monkeypatch.setattr(rb.ops, "step", step_fn)
    key = rb.BucketKey("clamp")

    async def admit(offset_us: int, **kw: object) -> tuple[int, int]:
        db.now = START_US + offset_us
        limits = rb.RateLimits(tpm=kw.pop("tpm"))  # type: ignore[arg-type]
        reply = await engine.call(key, rb._args("ADMIT", limits, **kw))
        return reply.code, reply.head[2] if reply.code == ops.TOO_LARGE else 0

    return admit


@pytest.mark.parametrize("scenario", SCENARIOS)
async def test_reference_refuses_for_good_120_s_after_a_step_back(scenario: str) -> None:
    assert await _first_terminal(_reference_admit(ops.step), scenario) == 120


@pytest.mark.parametrize("scenario", SCENARIOS)
async def test_script_refuses_for_good_120_s_after_a_step_back(scenario: str) -> None:
    admit, redis = _twin_admit(clocked_script())
    assert await _first_terminal(admit, scenario) == 120
    await redis.aclose()


@pytest.mark.parametrize("scenario", SCENARIOS)
async def test_pg_engine_refuses_for_good_120_s_after_a_step_back(scenario: str, monkeypatch) -> None:
    assert await _first_terminal(_pg_admit(monkeypatch), scenario) == 120


@pytest.mark.parametrize(("scenario", "edit"), [("hi", HI_CLAMP), ("set", SET_CLAMP)])
async def test_negative_reference_without_the_clamp_never_refuses(scenario: str, edit: tuple[str, str]) -> None:
    """control: the reference reading the stored instant as it is keeps the bucket from ever turning terminal."""
    assert await _first_terminal(_reference_admit(mutant(edit).step), scenario) is None


@pytest.mark.parametrize(("scenario", "edit"), [("hi", HI_CLAMP), ("set", SET_CLAMP)])
async def test_negative_pg_engine_without_the_clamp_never_refuses(scenario: str, edit: tuple[str, str], monkeypatch) -> None:
    """control: the PostgreSQL engine runs the reference, so removing the clamp there is caught through the engine too."""
    assert await _first_terminal(_pg_admit(monkeypatch, mutant(edit).step), scenario) is None


@pytest.mark.parametrize(("scenario", "lua"), [("hi", LUA_HI), ("set", LUA_SET)])
async def test_negative_script_without_the_clamp_diverges(scenario: str, lua: str) -> None:
    """control: the script reading the stored instant as it is differs from the reference on a call of the scenario."""
    assert RATE_BUCKET_LUA.count(lua) == 1
    broken = clocked_script().replace(lua, lua.replace("tnum(", "num("))
    admit, redis = _twin_admit(broken)
    with pytest.raises(AssertionError):
        await _first_terminal(admit, scenario)
    await redis.aclose()


@pytest.mark.parametrize(("scenario", "edit", "lua"), [("hi", HI_CLAMP, LUA_HI), ("set", SET_CLAMP, LUA_SET)])
async def test_negative_both_engines_without_the_clamp_agree_but_fail_the_bound(scenario: str, edit: tuple[str, str], lua: str) -> None:
    """control: the clamp removed in both engines, so the twin stays equal; the 120 s bound is what fails."""
    broken = clocked_script().replace(lua, lua.replace("tnum(", "num("))
    admit, redis = _twin_admit(broken, mutant(edit).step)
    assert await _first_terminal(admit, scenario) is None
    await redis.aclose()
