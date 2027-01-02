"""StreamRetention keeps up with the ack rate: a pass repeats a stream's capped XTRIM while it still hits the cap.

One ``XTRIM ~`` removes at most its LIMIT (10,000), and a pass used to make one call per stream, so a stream acked
faster than about 166 entries/s grew without bound. These tests pin the loop, its bounds, and that every repeat is
justified by a fresh read of the groups (so a group created, or a consumer that joined, mid-pass is never trimmed under).
The real-Redis counterpart is tests/integration/messaging/test_redis_retention_throughput_it.py.
"""
import asyncio
import logging
from collections.abc import AsyncIterator, Callable

import fakeredis
import pytest

from app.services.messaging.redis_streams import retention as retention_module
from app.services.messaging.redis_streams.retention import (
    MAX_TRIM_LIMIT,
    TRIM_LIMIT,
    StreamRetention,
    run_retention_loop,
)
from app.services.redis.lease_outcome import LeaseOutcome
from tests.support.log_capture import logged_line

from .test_redis_streams_retention import Hooked, Lease, OutcomeLease

S = "record-events.0"
log = logging.getLogger("retention-throughput-test")


@pytest.fixture
async def redis() -> AsyncIterator[fakeredis.FakeAsyncRedis]:
    r = fakeredis.FakeAsyncRedis(decode_responses=True)
    yield r
    await r.aclose()


class Counted(Hooked):
    """Counts pipeline round trips and records every XTRIM."""

    def __init__(self, inner) -> None:
        super().__init__(inner)
        self.round_trips = 0

    def pipeline(self, transaction: bool = False) -> object:
        self.round_trips += 1
        return super().pipeline(transaction)

    def note(self, name, a, k) -> None:
        self.log.append((name, a, k))

    def xtrims(self, stream: str | None = None) -> list[dict]:
        """Every trim a pass sent, as the arguments it carried (a script run, or an XTRIM before the trim became a script)."""
        out = []
        for name, a, k in self.log:
            if name == "execute_command" and a[0] == "EVAL" and (stream is None or a[3] == stream):
                out.append({"stream": a[3], "mode": a[4], "limit": int(a[5]) or None, "approximate": a[4] != "exact"})
            elif name == "xtrim" and (stream is None or a[0] == stream):
                out.append({"stream": a[0], "mode": "main", "limit": k.get("limit"), "approximate": k.get("approximate", True)})
        return out


class Hooking(Counted):
    """Runs ``before`` right before and ``after`` right after every trim of a pass."""

    async def before(self, stream: str) -> None: ...

    async def after(self, stream: str) -> None: ...

    async def _trim(self, method: str, stream: str, a: tuple, k: dict) -> object:
        await self.before(stream)
        out = await getattr(self._inner, method)(*a, **k)
        await self.after(stream)
        return out

    async def xtrim(self, name, *a, **k) -> object:
        self.note("xtrim", (name, *a), k)
        return await self._trim("xtrim", name, (name, *a), k)

    async def execute_command(self, *a, **k) -> object:
        if a[0] != "EVAL":
            return await self._inner.execute_command(*a, **k)
        self.note("execute_command", a, k)
        return await self._trim("execute_command", a[3], a, k)


async def acked(r, stream: str, total: int, *, pending: int = 0, group: str = "g") -> list[str]:
    ids: list[str] = []
    for start in range(0, total, 5000):
        pipe = r.pipeline()
        for i in range(start, min(total, start + 5000)):
            pipe.xadd(stream, {"v": str(i)})
        ids += await pipe.execute()
    await r.xgroup_create(stream, group, id="0")
    await r.xreadgroup(group, "c", {stream: ">"}, count=total)
    for i in ids[: total - pending]:
        await r.xack(stream, group, i)
    return ids


@pytest.fixture
def small_limit(monkeypatch) -> None:
    monkeypatch.setattr(retention_module, "TRIM_LIMIT", 500)


# the loop, and no extra work when not behind
async def test_a_pass_clears_a_backlog_many_times_the_cap_and_every_call_carries_a_limit(redis, small_limit) -> None:
    ids = await acked(redis, S, 3_000, pending=5)  # 6 x the (test) cap of 500; the real cap is covered on real Redis
    client = Counted(redis)
    trimmed = await StreamRetention(client, log, Lease()).trim_once([S])
    left = await redis.xlen(S)
    assert left <= 5 + 200, left  # the pending entries plus under one node of the rest
    assert trimmed[S] >= 2_700
    assert len(client.xtrims(S)) >= 5
    assert all(k.get("limit") == 500 for k in client.xtrims(S))
    assert [e["message_id"] for e in await redis.xpending_range(S, "g", "-", "+", 10)] == ids[-5:]


async def test_a_small_backlog_gets_exactly_one_call_and_the_commands_are_the_same_as_before(redis) -> None:
    await acked(redis, S, 3_000)
    client = Counted(redis)
    await StreamRetention(client, log, Lease()).trim_once([S])
    assert len(client.xtrims(S)) == 1
    assert {n for n, _, _ in client.log} <= {"xinfo_groups", "xinfo_stream", "xpending", "execute_command", "xlen"}


async def test_a_stream_that_hit_the_cap_is_trimmed_again_but_a_caught_up_one_is_not(redis, small_limit) -> None:
    await acked(redis, S, 6_000)
    await acked(redis, "other.0", 100)
    client = Counted(redis)
    await StreamRetention(client, log, Lease()).trim_once([S, "other.0"])
    assert len(client.xtrims("other.0")) == 1
    assert len(client.xtrims(S)) >= 10


# round trips (round one: groups and info, pending, scripts, lengths; a repeat round: the scripts)
async def test_round_one_of_22_streams_of_small_entries_costs_four_round_trips(redis) -> None:
    streams = [f"stream-{i}.0" for i in range(22)]
    for s in streams:
        await acked(redis, s, 50)
        await redis.xgroup_create(s, "second", id="$")
    client = Counted(redis)
    await StreamRetention(client, log, Lease()).trim_once(streams)
    assert client.round_trips == 4  # groups+info, pending, ONE trip for all 22 scripts, lengths


async def test_a_repeat_round_is_one_round_trip_for_any_number_of_streams(redis, small_limit) -> None:
    await acked(redis, S, 3_000)
    client = Counted(redis)
    await StreamRetention(client, log, Lease()).trim_once([S])
    repeats = len(client.xtrims(S)) - 1
    assert repeats >= 3
    assert client.round_trips == 4 + repeats  # one round trip per repeat round: the scripts read the groups themselves


# budget
async def test_repeats_stop_at_the_budget_and_the_next_pass_goes_on(redis, small_limit, monkeypatch) -> None:
    monkeypatch.setattr(retention_module, "TRIM_BUDGET_SECONDS", 2.0)
    await acked(redis, S, 4_000)
    now = [0.0]

    class Clocked(Hooking):
        async def after(self, stream: str) -> None:
            now[0] += 1.0

    client = Clocked(redis)
    r = StreamRetention(client, log, Lease(), monotonic=lambda: now[0])
    await r.trim_once([S])
    first = len(client.xtrims(S))
    assert r.behind and 3 <= first <= 5
    for _ in range(10):
        await r.trim_once([S])
        if not r.behind:
            break
    assert not r.behind and await redis.xlen(S) <= 200


async def test_a_slow_first_round_does_not_eat_the_budget_and_is_never_cut(redis, small_limit, monkeypatch) -> None:
    monkeypatch.setattr(retention_module, "TRIM_BUDGET_SECONDS", 2.0)
    await acked(redis, S, 2_000)
    now = [0.0]
    calls = [0]

    class Clocked(Hooking):
        async def after(self, stream: str) -> None:
            calls[0] += 1
            now[0] += 1000.0 if calls[0] == 1 else 1.0

    client = Clocked(redis)
    await StreamRetention(client, log, Lease(), monotonic=lambda: now[0]).trim_once([S])
    assert len(client.xtrims(S)) >= 3  # round one plus repeats, although round one lasted 1000 s


# fairness
async def test_round_one_always_completes_even_with_no_budget_left(redis, small_limit, monkeypatch) -> None:
    monkeypatch.setattr(retention_module, "TRIM_BUDGET_SECONDS", 0.0)
    streams = [f"s{i}.0" for i in range(5)]
    for s in streams:
        await acked(redis, s, 1_200)
    client = Counted(redis)
    r = StreamRetention(client, log, Lease())
    await r.trim_once(streams)
    assert all(len(client.xtrims(s)) == 1 for s in streams)
    assert r.behind


async def test_a_huge_backlog_does_not_starve_a_small_one(redis, small_limit) -> None:
    await acked(redis, "huge.0", 4_000)
    await acked(redis, "small.0", 800)
    client = Counted(redis)
    await StreamRetention(client, log, Lease()).trim_once(["huge.0", "small.0"])
    order = [k["stream"] for k in client.xtrims()]
    last_small = max(i for i, s in enumerate(order) if s == "small.0")
    assert last_small < len(order) - 1 and order.count("huge.0") > order.count("small.0")
    assert order[:2] == ["huge.0", "small.0"]  # round robin: the small stream is served right after the first call


# fail closed
async def test_one_streams_error_leaves_the_others_trimmed(redis, small_limit, caplog) -> None:
    from redis.exceptions import ReadOnlyError

    await acked(redis, "bad.0", 2_000)
    await acked(redis, "good.0", 2_000)

    class Fails(Counted):
        async def execute_command(self, *a, **k) -> object:
            self.note("execute_command", a, k)
            if a[3] == "bad.0":
                raise ReadOnlyError("READONLY")
            return await self._inner.execute_command(*a, **k)

    with caplog.at_level(logging.WARNING):
        await StreamRetention(Fails(redis), log, Lease()).trim_once(["bad.0", "good.0"])
    assert await redis.xlen("good.0") <= 200 and await redis.xlen("bad.0") == 2_000
    logged_line(caplog.records, logging.WARNING, "skipped bad.0")


async def test_a_redis_without_limit_is_called_as_before_and_the_latch_is_logged_once(redis, caplog) -> None:
    from redis.exceptions import ResponseError

    await acked(redis, S, 3_000)

    class NoLimit(Counted):
        async def execute_command(self, *a, **k) -> object:
            self.note("execute_command", a, k)
            if a[4] != "exact" and int(a[5]):
                raise ResponseError("syntax error")
            return await self._inner.execute_command(*a, **k)

    client = NoLimit(redis)
    r = StreamRetention(client, log, Lease())
    with caplog.at_level(logging.ERROR):
        assert (await r.trim_once([S]))[S] >= 2_800
        await acked(redis, "again.0", 500)
        await r.trim_once([S, "again.0"])
    logged_line(caplog.records, logging.ERROR, "LIMIT failed")
    assert all(k["limit"] is None for k in client.xtrims()[-3:])


async def test_a_call_that_removes_nothing_with_a_backlog_is_named_in_a_warning(redis, small_limit, caplog) -> None:
    await acked(redis, S, 3_000)

    class Stuck(Counted):
        async def execute_command(self, *a, **k) -> object:
            self.note("execute_command", a, k)
            return ["minid", 0]  # Redis refuses to remove a radix node larger than LIMIT

    with caplog.at_level(logging.WARNING):
        await StreamRetention(Stuck(redis), log, Lease()).trim_once([S])
    line = logged_line(caplog.records, logging.WARNING, "removed nothing", "radix nodes")
    # A MINID trim also removes nothing while the first node still holds an entry a group has not acknowledged: the line
    # names that cause too, so the node settings are not tuned for it.
    assert "not acknowledged" in line.getMessage()


def test_the_limit_follows_the_average_node_size_and_is_capped() -> None:
    f = StreamRetention._limit_for.__get__(StreamRetention(None, log, Lease()))
    assert f({"length": 1_000_000, "radix-tree-keys": 10_000}) == TRIM_LIMIT
    assert f({"length": 4_000_000, "radix-tree-keys": 50}) == MAX_TRIM_LIMIT
    assert f({"length": 400_000, "radix-tree-keys": 20}) == 40_000
    assert f({"length": 0, "radix-tree-keys": 0}) == TRIM_LIMIT
    assert f({}) == TRIM_LIMIT


# external streams: the exact age trim is bounded
async def test_the_age_trim_is_a_bounded_loop_and_the_exact_call_finds_under_a_node(redis, small_limit) -> None:
    now_ms = 2_000_000_000_000
    for i in range(3_000):
        await redis.xadd(S, {"v": "x"}, id=f"{now_ms - 10_000_000 + i}-0")
    client = Counted(redis)
    r = StreamRetention(client, log, Lease(), clock=lambda: now_ms / 1000)
    trimmed = await r.trim_once([S], {S: 1_000})
    assert await redis.xlen(S) == 0 or trimmed[S] >= 2_900
    calls = client.xtrims(S)
    approx = [k for k in calls if k.get("approximate", True)]
    exact = [k for k in calls if k.get("approximate") is False]
    assert len(approx) >= 4 and all(k.get("limit") == 500 for k in approx)
    assert len(exact) == 1 and calls[-1] is exact[0] or calls.index(exact[0]) == len(calls) - 1


async def test_the_exact_age_call_waits_for_the_next_pass_when_the_budget_cut_the_loop(redis, small_limit, monkeypatch) -> None:
    monkeypatch.setattr(retention_module, "TRIM_BUDGET_SECONDS", 0.0)
    now_ms = 2_000_000_000_000
    for i in range(3_000):
        await redis.xadd(S, {"v": "x"}, id=f"{now_ms - 10_000_000 + i}-0")
    client = Counted(redis)
    r = StreamRetention(client, log, Lease(), clock=lambda: now_ms / 1000)
    await r.trim_once([S], {S: 1_000})
    assert r.behind
    assert not [k for k in client.xtrims(S) if k.get("approximate") is False]


# behind and the loop
async def test_behind_does_not_outlive_a_pass(redis, small_limit, monkeypatch) -> None:
    monkeypatch.setattr(retention_module, "TRIM_BUDGET_SECONDS", 0.0)
    await acked(redis, S, 3_000)
    leases = [LeaseOutcome.HELD, LeaseOutcome.NOT_HELD]

    class Flip:
        async def acquire(self) -> object:
            return leases.pop(0)

        async def try_acquire(self) -> bool:
            return False

    r = StreamRetention(redis, log, Flip())
    await r.trim_once([S])
    assert r.behind
    await r.trim_once([S])  # not the holder any more
    assert not r.behind


async def test_the_loop_sleeps_a_short_while_after_a_pass_that_ended_behind_and_the_interval_otherwise(monkeypatch) -> None:
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        if len(slept) == 4:
            raise asyncio.CancelledError

    monkeypatch.setattr(retention_module.asyncio, "sleep", fake_sleep)
    answers = iter([True, False, "raise", False])

    class Fake:
        behind = False

        async def trim_once(self, streams, max_age_ms=None) -> dict:
            answer = next(answers)
            if answer == "raise":
                raise RuntimeError("boom")
            self.behind = answer
            return {}

        def report_failure(self, error) -> None:
            self.behind = False

    with pytest.raises(asyncio.CancelledError):
        await run_retention_loop(Fake(), [S], interval=60.0)
    assert slept == [retention_module.CATCH_UP_DELAY_SECONDS, 60.0, 60.0, 60.0]


# the memory-capped lease runs the same loop
async def test_a_lease_refused_at_the_memory_cap_runs_the_loop_and_a_non_holder_trims_nothing(redis, small_limit) -> None:
    await acked(redis, S, 4_000)
    assert await StreamRetention(redis, log, OutcomeLease(LeaseOutcome.NOT_HELD)).trim_once([S]) == {}
    assert await redis.xlen(S) == 4_000
    await StreamRetention(redis, log, OutcomeLease(LeaseOutcome.MEMORY_CAPPED)).trim_once([S])
    assert await redis.xlen(S) <= 200


def _evals(client: Counted) -> list[tuple]:
    return [a for n, a, _ in client.log if n == "execute_command" and a[0] == "EVAL"]


async def _trip_sizes(redis, streams: list[str]) -> list[int]:
    sizes: list[int] = []

    class Sizes(Counted):
        def pipeline(self, transaction: bool = False) -> object:
            pipe = super().pipeline(transaction)
            execute = pipe.execute

            async def counted(raise_on_error: bool = True) -> list:
                sizes.append(sum(1 for n, a, _ in pipe._calls if n == "execute_command" and a[0] == "EVAL"))
                return await execute(raise_on_error)

            pipe.execute = counted
            return pipe

    await StreamRetention(Sizes(redis), log, Lease()).trim_once(streams)
    return [n for n in sizes if n]


# The bound on what a trim script holds Redis for is a clock inside the script, never a guess at the bytes it frees
# (a guess from a few entries is wrong for a stream of mixed sizes).
async def test_scripts_share_a_round_trip_up_to_the_cap_and_a_round_trip_never_exceeds_it(redis, monkeypatch) -> None:
    monkeypatch.setattr(retention_module, "MAX_SCRIPTS_PER_TRIP", 4)
    streams = [f"s{i}.0" for i in range(10)]
    for s in streams:
        await acked(redis, s, 300)
    assert await _trip_sizes(redis, streams) == [4, 4, 2]


async def test_the_scripts_of_a_round_trip_share_the_trip_byte_budget(redis, monkeypatch) -> None:
    streams = [f"s{i}.0" for i in range(5)]
    for s in streams:
        await acked(redis, s, 300)
    client = Counted(redis)
    await StreamRetention(client, log, Lease()).trim_once(streams)
    budgets = {int(a[-2]) for a in _evals(client)}
    assert budgets == {retention_module.TRIM_TRIP_BUDGET_BYTES // 5}  # 5 scripts in the one trip
    alone = Counted(redis)
    await StreamRetention(alone, log, Lease()).trim_once([streams[0]])
    assert {int(a[-2]) for a in _evals(alone)} == {retention_module.TRIM_TRIP_BUDGET_BYTES}


async def test_a_pass_over_more_streams_than_the_cap_uses_more_round_trips_with_the_real_constants(redis) -> None:
    """No monkeypatching: with the real cap, 30 streams are a trip of MAX_SCRIPTS_PER_TRIP and a trip of the rest, and every
    script's share is the trip budget over the scripts in its own trip."""
    cap = retention_module.MAX_SCRIPTS_PER_TRIP
    assert cap == 24
    streams = [f"s{i}.0" for i in range(cap + 6)]
    for s in streams:
        await acked(redis, s, 200)
    client = Counted(redis)
    await StreamRetention(client, log, Lease()).trim_once(streams)
    shares = sorted(int(a[-2]) for a in _evals(client))
    assert shares == [retention_module.TRIM_TRIP_BUDGET_BYTES // cap] * cap + [retention_module.TRIM_TRIP_BUDGET_BYTES // 6] * 6


async def test_a_script_whose_byte_budget_is_spent_stops_after_one_chunk_and_reports_more_to_do(redis, small_limit) -> None:
    """The budget is measured inside the script: with no byte budget left it removes one chunk (not its whole LIMIT) and says it stopped."""
    await acked(redis, S, 4_000)
    work_chunk = retention_module.MIN_TRIM_CHUNK
    r = StreamRetention(redis, log, Lease())
    rounds = await r._round_one([S], None)
    work = rounds[0]
    assert work.limit == 500 and work.chunk == work_chunk
    kind, removed, more = await r._trim_call(work, await redis.execute_command("EVAL", *r._script_args(work, budget_bytes=0)))
    assert (kind, more) == ("maxlen" if work.plan.kind == "maxlen" else "minid", True)
    assert 0 < removed <= work_chunk + 100, removed  # one chunk (whole nodes of 100 entries), not the 500 of the LIMIT
    kind, removed2, more = await r._trim_call(work, await redis.execute_command("EVAL", *r._script_args(work, budget_bytes=10**9)))
    assert removed2 >= 300  # with budget, one script goes on to its LIMIT


async def test_a_script_stopped_by_its_budget_is_repeated_until_the_backlog_is_gone(redis, small_limit, monkeypatch) -> None:
    """A pass over a backlog whose scripts always run out of budget still clears it, one chunk per script."""
    monkeypatch.setattr(retention_module, "TRIM_TRIP_BUDGET_BYTES", 0)
    await acked(redis, S, 3_000)
    client = Counted(redis)
    await StreamRetention(client, log, Lease()).trim_once([S])
    assert await redis.xlen(S) <= 200
    assert len(_evals(client)) >= 3_000 // (retention_module.MIN_TRIM_CHUNK + 100)


def test_a_call_is_a_few_nodes_and_never_more_than_the_limit() -> None:
    chunk = StreamRetention(None, log, Lease())._chunk_for  # type: ignore[arg-type]
    assert chunk({"length": 100_000, "radix-tree-keys": 1_000}, 10_000) == retention_module.MIN_TRIM_CHUNK  # 100-entry nodes
    assert chunk({"length": 100_000, "radix-tree-keys": 10}, 30_000) == 20_000  # 10,000-entry nodes: twice a node
    assert chunk({"length": 100_000, "radix-tree-keys": 10}, 5_000) == 5_000  # never above the limit
    assert chunk({}, 10_000) == 10_000  # nothing known about the nodes: one call, as before


async def test_draining_a_backlog_does_not_claim_the_trim_is_stuck(redis, small_limit, caplog) -> None:
    """The last call of a drained stream removes nothing (what is left is under one node): not a stuck stream."""
    await acked(redis, S, 3_000)
    with caplog.at_level(logging.WARNING):
        await StreamRetention(Counted(redis), log, Lease()).trim_once([S])
    assert not [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]  # an empty capture is the pass


async def _old_entries(redis, n: int, now_ms: int) -> list[str]:
    return [await redis.xadd(S, {"v": "x"}, id=f"{now_ms - 10_000_000 + i}-0") for i in range(n)]


async def test_a_consumer_joining_between_the_main_trim_and_the_age_trim_keeps_its_pending_entries(redis, small_limit) -> None:
    """The age trim is for a stream nobody reads. The script checks that again when it runs; a check done only before it
    would trim, as too old, the entries a consumer that joined in between has been given."""
    now_ms = 2_000_000_000_000
    await _old_entries(redis, 1_200, now_ms)

    class Joins(Hooking):
        joined = False

        async def after(self, stream: str) -> None:
            if not self.joined:
                self.joined = True
                await redis.xgroup_create(S, "g", id="0")
                await redis.xreadgroup("g", "c", {S: ">"}, count=500)

    await StreamRetention(Joins(redis), log, Lease(), clock=lambda: now_ms / 1000).trim_once([S], {S: 1_000})
    pending = [e["message_id"] for e in await redis.xpending_range(S, "g", "-", "+", 1_000)]
    present = {i for i, _ in await redis.xrange(S)}
    assert len(pending) == 500 and set(pending) <= present


async def test_a_consumer_joining_between_the_age_trim_and_the_exact_trim_keeps_its_pending_entries(redis, small_limit) -> None:
    now_ms = 2_000_000_000_000
    await _old_entries(redis, 250, now_ms)  # under the limit: the main trim, the age trim and the exact trim are three calls
    for i in range(50):
        await redis.xadd(S, {"v": "new"}, id=f"{now_ms - 500 + i}-0")  # newer than the age limit: they stay

    class Joins(Hooking):
        calls = 0

        async def after(self, stream: str) -> None:
            self.calls += 1
            if self.calls == 2:  # the age trim is done
                await redis.xgroup_create(S, "g", id="0")
                await redis.xreadgroup("g", "c", {S: ">"}, count=200)

    client = Joins(redis)
    await StreamRetention(client, log, Lease(), clock=lambda: now_ms / 1000).trim_once([S], {S: 1_000})
    assert client.calls == 3
    pending = [e["message_id"] for e in await redis.xpending_range(S, "g", "-", "+", 1_000)]
    present = {i for i, _ in await redis.xrange(S)}
    assert any(int(i.split("-")[0]) < now_ms - 1_000 for i in pending), "nothing old was left for the exact trim to take"
    assert set(pending) <= present


async def test_a_script_is_told_the_largest_limit_a_zero_removal_call_may_grow_to(redis) -> None:
    """The growth cap is the module's maximum limit, not the limit of the script."""
    await acked(redis, S, 300)
    client = Counted(redis)
    await StreamRetention(client, log, Lease()).trim_once([S])
    assert {int(a[-1]) for a in _evals(client)} == {retention_module.MAX_TRIM_LIMIT}


def test_the_load_gate_reads_the_scripts_hold_from_the_slow_log_as_redis_py_returns_it() -> None:
    """redis-py returns SLOWLOG commands as bytes even under decode_responses, and retention runs in EVAL: the hold is the
    longest EVAL or XTRIM row, and rows of other commands do not count."""
    from tests.support.retention_load import trim_hold_ms

    slow = [
        {"duration": 70_000, "command": b"EVAL if redis.replicate_commands then ... 1 s.0 main 10000"},
        {"duration": 30_000, "command": b"XTRIM s.0 MINID ~ 5-0 LIMIT 100"},
        {"duration": 90_000, "command": b"XADD s.0 * d x"},
        {"duration": 20_000, "command": "EVALSHA abc 1 s.0"},
    ]
    assert trim_hold_ms(slow) == 70.0
    assert trim_hold_ms([{"duration": 90_000, "command": b"XADD s.0 * d x"}]) == 0.0


def _gate(at: Callable[[int], int]) -> list[str]:
    """The gate's answer for one stream at 3,000/s with a pass every 5 s, ``at`` giving its length at each second."""
    from tests.support.retention_load import Result, Scenario, violations

    return violations(Result({"s": [at(t) for t in range(60)]}, 0.0, 0.0), Scenario(rates=[3000], seconds=60, interval=5.0))


def test_the_load_gate_allows_one_late_pass_near_the_end() -> None:
    """The lengths of a CI run: 13,217 at the start, and 20,839 once when a pass ran two seconds late."""
    assert _gate(lambda t: 20_839 if t == 50 else 13_217 - 3_000 * (4 - t % 5)) == []


def test_the_load_gate_sees_growth_that_stays_under_the_bound() -> None:
    (problem,) = _gate(lambda t: 5_000 + 300 * t)
    assert "still growing" in problem


def test_the_load_gate_refuses_a_single_sample_over_the_bound() -> None:
    (problem,) = _gate(lambda t: 24_501 if t == 50 else 13_000)
    assert "over the bound" in problem
