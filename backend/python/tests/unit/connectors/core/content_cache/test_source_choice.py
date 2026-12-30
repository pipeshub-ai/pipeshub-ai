"""Source choice: pure decision table, properties, and the owed ledger."""

from __future__ import annotations

import asyncio
import math
import random
from dataclasses import replace
from typing import TYPE_CHECKING, Never

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.connectors.core.base.content_cache import learned
from app.connectors.core.base.content_cache.git_spawn import FetchObservation
from app.connectors.core.base.content_cache.rss_ledger import FittedRss, RssModel
from app.connectors.core.base.content_cache.source_choice import (
    BOOTSTRAP_GIT,
    SLACK,
    AccountWindow,
    AmortisedOutstanding,
    DeltaRates,
    GitRates,
    LedgerUnavailable,
    ObservedRates,
    OwedLedger,
    Reason,
    SourceInputs,
    api_time,
    choose_delta,
    choose_source,
    chunk_capacity,
    chunk_expected_bytes,
    data_deadline_s,
    fetch_limits,
    first_byte_limit_s,
    git_rates,
    kill_sample_bps,
    ledger_key,
    observe_fetch,
    owed_keys_of_connector,
    path_below,
    use_size_walk,
    wait_or_defer,
)
from app.connectors.core.base.content_cache.types import Budget, ContentSource, RepoKey
from tests.support.config_double import bridge_cas_class

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

GIT, API = ContentSource.GIT, ContentSource.API
MB, GB = 10**6, 10**9
KEY = RepoKey('o', 'c', '1')
BIG = Budget(disk_bytes=50 * GB, mem_anon_bytes=GB, mem_cache_bytes=GB, inodes=10**6)
RATES = GitRates(connect_s=1.0, build_s=50.0, throughput_bps=20 * MB, want_factor=2.4)


def window(remaining=4500, reset_in=1800.0, limit=5000, reserve=10) -> AccountWindow:
    return AccountWindow(limit=limit, remaining=remaining, reset_in_s=reset_in, window_s=3600.0, reserve_percent=reserve)


def inputs(n_need, *, known_bytes=0, n_known=None, unknown=MB, outstanding=0, acct=None, git=RATES, budget=BIG, **kw) -> SourceInputs:
    n_known = n_need if n_known is None and known_bytes else (n_known or 0)
    return SourceInputs(
        n_need=n_need, n_known=n_known, known_bytes=known_bytes, unknown_blob_bytes=unknown,
        outstanding=outstanding, account=acct or window(), git=git, budget=budget, fetch_anon_bytes=120 * MB, **kw,
    )


# ---- named counter-examples ---------------------------------------------------------------------------------

def test_price_is_window_over_usable() -> None:
    assert window().price == pytest.approx(3600 / 4500)


def test_chromium_first_sync_goes_to_git() -> None:
    d = choose_source(inputs(315_000, known_bytes=4 * GB))
    assert d.source is GIT and d.reason is Reason.CHEAPER
    assert d.t_api_s > 60 * 3600  # about 70 windows of calls


def test_c1_drained_window_small_delta_stays_on_api() -> None:
    """Another tool drained the pool: 5 files must not download a repository just because the API route waits."""
    d = choose_source(inputs(5, acct=window(remaining=500 + 3, reset_in=3000)))
    assert d.source is API and d.reason is Reason.DEARER
    assert d.t_git_s < d.t_api_s  # git is sooner, and still wrong: it costs more than 5 calls


def test_c2_spent_calls_are_not_counted_twice() -> None:
    """The ledger is state: owed calls already spent are gone, so 100 files with a fresh pool are API at once."""
    d = choose_source(inputs(100, outstanding=0))
    assert d.source is API and d.reason is Reason.SLOWER and d.t_api_s == 0


def test_c3_second_connector_small_archive_goes_to_git_large_stays_api() -> None:
    acct = window(remaining=4300 + 500, reset_in=1800)
    small = choose_source(inputs(4000, known_bytes=3 * GB, outstanding=4000, acct=acct))
    assert small.source is GIT and small.t_api_s == pytest.approx(1800)
    large = choose_source(
        inputs(4000, known_bytes=40 * GB, outstanding=4000, acct=acct, git=replace(RATES, throughput_bps=5 * MB))
    )
    assert large.source is API and large.reason is Reason.SLOWER


def test_c3_over_commit_is_what_the_ledger_prevents() -> None:
    acct = window(remaining=4800)
    alone = choose_source(inputs(4000, known_bytes=40 * GB, acct=acct, git=replace(RATES, throughput_bps=5 * MB)))
    assert alone.source is API and alone.t_api_s == 0
    behind = choose_source(
        inputs(4000, known_bytes=40 * GB, outstanding=4000, acct=acct, git=replace(RATES, throughput_bps=5 * MB))
    )
    assert behind.t_api_s == pytest.approx(1800)  # the owed calls come first, so the second connector waits


@pytest.mark.parametrize("n", [1, 2, 10, 50])
def test_small_deltas_with_a_fresh_pool_are_api(n) -> None:
    assert choose_source(inputs(n)).source is API


def test_want_factor_flips_a_borderline_choice() -> None:
    """with factor 1 git wins; with the observed 2.4 it is slower than the calls."""
    acct = window(remaining=4500, reset_in=700)
    n, size = 4600, 30 * GB
    fast = choose_source(inputs(n, known_bytes=size, acct=acct, git=replace(RATES, want_factor=1.0, throughput_bps=100 * MB)))
    slow = choose_source(inputs(n, known_bytes=size, acct=acct, git=replace(RATES, want_factor=2.4, throughput_bps=100 * MB)))
    assert fast.t_git_s < fast.t_api_s == slow.t_api_s < slow.t_git_s
    assert fast.source is GIT and slow.source is API


def test_sweep_seed_20261127_small_deltas_rarely_take_git() -> None:
    rng = random.Random(20261127)
    hits = 0
    draws = 20_000
    for _ in range(draws):
        n = rng.randint(1, 50)
        usable_now = rng.randint(0, 4500)
        d = choose_source(
            inputs(
                n, unknown=rng.lognormvariate(math.log(100_000), 1.5),
                acct=window(remaining=450 + usable_now, reset_in=rng.uniform(1, 3600)),
                git=replace(RATES, throughput_bps=rng.uniform(1, 100) * MB),
            )
        )
        hits += d.source is GIT
    assert hits / draws < 0.01


def test_sweep_mid_deltas_never_pick_git_when_the_pool_has_the_calls() -> None:
    rng = random.Random(20261127)
    for _ in range(5000):
        n = rng.randint(51, 4000)
        d = choose_source(inputs(n, unknown=rng.lognormvariate(math.log(100_000), 1.5), acct=window(remaining=4950)))
        assert d.source is API  # t_api is 0: git cannot finish sooner


# ---- inputs that cannot be priced fail closed ---------------------------------------------------------------

@pytest.mark.parametrize("bad", [0.0, -1.0, math.nan, math.inf])
def test_unusable_throughput_is_unpriced(bad) -> None:
    d = choose_source(inputs(315_000, known_bytes=4 * GB, git=replace(RATES, throughput_bps=bad)))
    assert d.source is API and d.reason is Reason.UNPRICED


def test_budget_that_never_admits_is_unpriced() -> None:
    starved = Budget(disk_bytes=0, mem_anon_bytes=0, mem_cache_bytes=0, inodes=0)
    d = choose_source(inputs(315_000, known_bytes=4 * GB, budget=starved))
    assert d.source is API and d.reason is Reason.UNPRICED


def test_a_long_admission_wait_makes_api_win_a_short_one_does_not() -> None:
    """T_wait is priced; memory or disk wait that is long loses to the calls."""
    low_mem = Budget(disk_bytes=50 * GB, mem_anon_bytes=10 * MB, mem_cache_bytes=0, inodes=10**6)
    base = {"known_bytes": 60 * GB, "acct": window(remaining=4500, reset_in=600)}
    short = choose_source(inputs(30_000, budget=low_mem, admit_wait_s=60, **base))
    long_ = choose_source(inputs(30_000, budget=low_mem, admit_wait_s=10 * 3600, **base))
    assert short.source is GIT and long_.source is API and long_.reason is Reason.SLOWER


def test_no_usable_pool_leaves_git_when_it_is_priced() -> None:
    dead = AccountWindow(limit=5000, remaining=0, reset_in_s=100, window_s=3600, reserve_percent=100)
    assert choose_source(inputs(10, acct=dead)).source is GIT
    assert choose_source(inputs(10, acct=dead, git=replace(RATES, throughput_bps=0))).source is API


def test_modes_are_forced_and_no_work_is_api() -> None:
    i = inputs(5)
    assert choose_source(i, "git").source is GIT and choose_source(i, "api").source is API
    assert choose_source(inputs(0)).reason is Reason.NO_WORK


def test_inconsistent_counts_raise() -> None:
    with pytest.raises(ValueError):
        choose_source(replace(inputs(5), n_known=6))


def test_chunks_follow_the_disk_budget_and_a_huge_chunk_never_fails() -> None:
    small_disk = Budget(disk_bytes=2 * GB, mem_anon_bytes=GB, mem_cache_bytes=0, inodes=10**6)
    assert chunk_capacity(small_disk, 2.4) == int(2 * GB / 2.4)
    d = choose_source(inputs(1000, known_bytes=10 * GB, budget=small_disk))
    assert d.chunks == math.ceil(10 * GB / chunk_capacity(small_disk, 2.4)) and d.chunks > 1


def test_api_time_windows() -> None:
    acct = window(remaining=5000, reset_in=100)
    assert api_time(inputs(4500, acct=acct)) == 0
    assert api_time(inputs(4501, acct=acct)) == pytest.approx(100)
    assert api_time(inputs(9000 + 1, acct=acct)) == pytest.approx(100 + 3600)
    assert api_time(inputs(1, acct=replace(acct, reset_in_s=0, remaining=0))) == 0  # reset passed: fresh pool


# ---- wait vs defer, size walk, delta ------------------------------------------------------------------------

def test_wait_vs_defer() -> None:
    assert wait_or_defer(10, 100) == "wait"
    assert wait_or_defer(100, 100) == "wait"
    assert wait_or_defer(101, 100) == "defer"
    assert wait_or_defer(math.inf, 1e9) == "defer"


def test_size_walk_pricing() -> None:
    price = window().price
    # 33 oversize blobs, 345 MB: the download costs 2.4*345e6/20e6 = 41 s; a walk of 50 calls costs 40 s
    assert use_size_walk(50, price, 345 * MB, RATES) is True
    assert use_size_walk(60, price, 345 * MB, RATES) is False
    assert use_size_walk(60, price, 345 * MB, RATES, chunks_saved=1) is True  # tighter chunks count
    assert use_size_walk(0, price, 345 * MB, RATES) is False


def test_delta_vs_full_sync() -> None:
    r = DeltaRates(delta_per_path_s=0.01, full_listing_s=30, full_per_path_s=0.0005)
    assert choose_delta(10, 300_000, r) == "delta"
    assert choose_delta(300_000, 350_000, r) == "full_sync"  # a 300k-path branch switch
    assert choose_delta(10, 300_000, replace(r, delta_per_path_s=math.nan)) == "full_sync"


# ---- observed rates -----------------------------------------------------------------------------------------

def test_observed_rates_bootstrap_and_want_factor() -> None:
    r = ObservedRates()
    assert r.estimate("want_factor", 1.0) == 1.0
    r.observe_want_factor(2_400, 1_000)
    assert r.estimate("want_factor", 1.0) == pytest.approx(2.4)
    r.observe_want_factor(5, 0)
    r.observe("throughput", math.nan)
    assert r.estimate("throughput", 7.0) == 7.0


def test_one_slow_observation_does_not_loosen_the_estimate_for_good() -> None:
    r = ObservedRates()
    r.observe("ttfb", 60.0)
    for _ in range(20):
        r.observe("ttfb", 2.0)
    assert r.estimate("ttfb", 0) == 2.0
    assert r.estimate("ttfb", 0, quantile=0.99) == 2.0 or r.estimate("ttfb", 0, quantile=0.99) == 60.0


def test_observed_rates_round_trip_and_junk() -> None:
    r = ObservedRates()
    for v in (1, 2, 3, 10):
        r.observe("x", v)
    again = ObservedRates.from_dict(r.to_dict())
    assert again.estimate("x", 0) == r.estimate("x", 0)
    junk = ObservedRates.from_dict({"x": [True, "a", 5], 3: [1]})  # type: ignore[dict-item]
    assert junk.to_dict() == {"x": [5.0]}


# ---- ledger -------------------------------------------------------------------------------------------------

class FakeKV:
    def __init__(self, fail: str | None = None) -> None:
        self.data: dict[str, object] = {}
        self.fail = fail
        self.deleted: list[str] = []

    async def get_config(self, key, default=None, *, raise_on_error=False, **kw) -> object:
        if self.fail == "get":
            raise ConnectionError("down")
        return self.data.get(key, default)

    async def set_config(self, key, value, **kw) -> bool:
        self.data[key] = value
        return True

    async def delete_config(self, key) -> bool:
        self.deleted.append(key)
        return self.data.pop(key, None) is not None

    async def list_keys_in_directory(self, directory) -> list[str]:
        if self.fail == "list":
            raise ConnectionError("down")
        return [k for k in self.data if k.startswith(directory)]


bridge_cas_class(FakeKV)


def run(coro) -> object:
    return asyncio.run(coro)


def pending_of(counts: dict[str, int], calls: list | None = None) -> Callable[[RepoKey], Awaitable[int]]:
    async def count(key: RepoKey) -> int:
        if calls is not None:
            calls.append(key)
        return counts[key.repo_id]
    return count


A, B = RepoKey("o1", "cA", "r1"), RepoKey("o1", "cB", "r2")


def test_outstanding_is_min_of_snapshot_and_pending_for_persisted_snapshots() -> None:
    kv = FakeKV()
    la, lb = OwedLedger(kv, org_id="o1", connector_id="cA"), OwedLedger(kv, org_id="o1", connector_id="cB")
    run(la.write("acct", A, 4000, persisted=True))
    run(lb.write("acct", B, 700, persisted=True))
    assert run(lb.sum_for_account("acct", "o1", pending_of({"r1": 3000, "r2": 900}))) == 3000 + 700
    assert run(lb.sum_for_account("acct", "o1", pending_of({"r1": 9000, "r2": 0}))) == 4000 + 0


def test_unpersisted_snapshot_is_not_reduced_and_pending_not_asked() -> None:
    """A's records are not written yet, pending_now is 0, and B must still see the 4000."""
    kv = FakeKV()
    run(OwedLedger(kv, org_id="o1", connector_id="cA").write("acct", A, 4000, persisted=False))
    calls: list = []
    assert run(OwedLedger(kv, org_id="o1", connector_id="cB").sum_for_account("acct", "o1", pending_of({"r1": 0}, calls))) == 4000
    assert calls == []


def test_other_org_snapshot_counts_in_full_and_nothing_is_deleted_by_readers() -> None:
    kv = FakeKV()
    other = RepoKey("o2", "cZ", "r9")
    run(OwedLedger(kv, org_id="o2", connector_id="cZ").write("acct", other, 500, persisted=True))
    calls: list = []
    reader = OwedLedger(kv, org_id="o1", connector_id="cB")
    assert run(reader.sum_for_account("acct", "o1", pending_of({"r9": 0}, calls))) == 500
    assert calls == [] and kv.deleted == []
    assert ledger_key("acct", other) in kv.data


def test_accounts_are_separate_and_org_is_in_the_key() -> None:
    kv = FakeKV()
    run(OwedLedger(kv, org_id="o1", connector_id="cA").write("alice", A, 10, persisted=False))
    assert "/o1/cA/r1" in ledger_key("alice", A)
    assert run(OwedLedger(kv, org_id="o1", connector_id="cA").sum_for_account("bob", "o1", pending_of({}))) == 0


def test_only_the_owner_writes_and_deletes() -> None:
    kv = FakeKV()
    la, lb = OwedLedger(kv, org_id="o1", connector_id="cA"), OwedLedger(kv, org_id="o1", connector_id="cB")
    run(la.write("acct", A, 5, persisted=True))
    with pytest.raises(PermissionError):
        run(lb.delete("acct", A))
    with pytest.raises(PermissionError):
        run(lb.write("acct", A, 1, persisted=True))
    assert ledger_key("acct", A) in kv.data
    run(la.write("acct", A, 3, persisted=True))  # the owner overwrites
    assert kv.data[ledger_key("acct", A)] == {"snapshot": 3, "persisted": True}
    run(la.delete("acct", A))
    assert ledger_key("acct", A) not in kv.data


def test_scope_removal_drops_the_owed_calls() -> None:
    kv = FakeKV()
    la = OwedLedger(kv, org_id="o1", connector_id="cA")
    run(la.write("acct", A, 4000, persisted=True))
    run(la.delete("acct", A))
    assert run(la.sum_for_account("acct", "o1", pending_of({"r1": 4000}))) == 0


@pytest.mark.parametrize("fail", ["list", "get"])
def test_an_unreadable_store_is_not_zero(fail) -> None:
    kv = FakeKV()
    run(OwedLedger(kv, org_id="o1", connector_id="cA").write("acct", A, 5, persisted=True))
    kv.fail = fail
    with pytest.raises(LedgerUnavailable):
        run(OwedLedger(kv, org_id="o1", connector_id="cA").sum_for_account("acct", "o1", pending_of({"r1": 5})))


def test_a_failed_graph_count_falls_back_to_the_snapshot_and_a_bad_key_is_ignored() -> None:
    kv = FakeKV()
    la = OwedLedger(kv, org_id="o1", connector_id="cA")
    run(la.write("acct", A, 40, persisted=True))
    kv.data[ledger_key("acct", B)] = {"snapshot": -3, "persisted": True}
    kv.data["/services/connectors/github/owed/acct/not-a-key"] = {"snapshot": 99}

    async def boom(key) -> Never:
        raise RuntimeError("graph down")

    # B's negative snapshot is malformed: one full window (merge note); the unparsable key is not a ledger key
    assert run(la.sum_for_account("acct", "o1", boom, full_window=100)) == 40 + 100


def test_hostile_segments_cannot_escape_the_key() -> None:
    key = RepoKey("o1", "c/../x", "..")
    path = ledger_key("a/b", key)
    assert path.count("/") == ledger_key("a", A).count("/")
    assert "/../" not in path and not path.endswith("/..")
    with pytest.raises(ValueError):
        ledger_key("", A)


# ---- properties ---------------------------------------------------------------------------------------------

@st.composite
def source_inputs(draw) -> SourceInputs:
    n = draw(st.integers(0, 400_000))
    n_known = draw(st.integers(0, n))
    acct = window(
        remaining=draw(st.integers(0, 5000)), reset_in=draw(st.floats(0, 3600)),
        reserve=draw(st.integers(0, 50)),
    )
    git = GitRates(
        connect_s=draw(st.floats(0, 30)), build_s=draw(st.floats(0, 120)),
        throughput_bps=draw(st.floats(1e5, 5e8)), want_factor=draw(st.floats(0.5, 5)),
    )
    budget = Budget(disk_bytes=draw(st.integers(0, 10**11)), mem_anon_bytes=draw(st.integers(0, 2 * GB)), mem_cache_bytes=0, inodes=1)
    return SourceInputs(
        n_need=n, n_known=n_known, known_bytes=draw(st.integers(0, 10**11)) if n_known else 0,
        unknown_blob_bytes=draw(st.floats(0, 5e7)), outstanding=draw(st.integers(0, 50_000)), account=acct,
        git=git, budget=budget, fetch_anon_bytes=120 * MB, admit_wait_s=draw(st.floats(0, 1e5)),
        api_call_s=draw(st.floats(0, 1)),
    )


@settings(max_examples=300, deadline=None)
@given(source_inputs())
def test_git_only_when_sooner_and_cheaper(inp) -> None:
    d = choose_source(inp)
    if d.source is GIT:
        assert d.t_git_s < d.t_api_s or not math.isfinite(d.cost_api_s)
        assert d.cost_git_s < d.cost_api_s or not math.isfinite(d.cost_api_s)
        assert inp.n_need > 0 and d.reason is Reason.CHEAPER


@settings(max_examples=300, deadline=None)
@given(source_inputs(), st.integers(1, 20_000))
def test_more_owed_calls_never_move_a_choice_from_git_to_api(inp, extra) -> None:
    if choose_source(inp).source is GIT:
        assert choose_source(replace(inp, outstanding=inp.outstanding + extra)).source is GIT


@settings(max_examples=300, deadline=None)
@given(source_inputs(), st.floats(1.0, 10.0))
def test_faster_git_never_loses_a_git_choice(inp, factor) -> None:
    if choose_source(inp).source is GIT:
        faster = replace(inp, git=replace(inp.git, throughput_bps=inp.git.throughput_bps * factor))
        assert choose_source(faster).source is GIT


@settings(max_examples=300, deadline=None)
@given(source_inputs(), st.integers(0, 10**10))
def test_more_bytes_never_move_a_choice_from_api_to_git(inp, extra) -> None:
    if choose_source(inp).source is API and inp.n_known:
        more = replace(inp, known_bytes=inp.known_bytes + extra)
        assert choose_source(more).source is API


@settings(max_examples=200, deadline=None)
@given(source_inputs())
def test_forced_modes_and_determinism(inp) -> None:
    assert choose_source(inp, "git").source is GIT and choose_source(inp, "api").source is API
    assert choose_source(inp) == choose_source(inp)


@settings(max_examples=200, deadline=None)
@given(st.lists(st.floats(0, 1e9), min_size=1, max_size=100), st.floats(0, 1))
def test_estimate_stays_inside_the_observations(values, q) -> None:
    r = ObservedRates()
    for v in values:
        r.observe("k", v)
    tail = values[-64:]
    assert min(tail) <= r.estimate("k", -1, q) <= max(tail)


@settings(max_examples=100, deadline=None)
@given(st.lists(st.tuples(st.integers(0, 10_000), st.booleans(), st.integers(0, 10_000)), max_size=12))
def test_outstanding_is_between_pending_floor_and_snapshot_sum(rows) -> None:
    kv = FakeKV()
    pend = {}
    keys = []
    for i, (snap, persisted, pending) in enumerate(rows):
        k = RepoKey("o1", "cA", f"r{i}")
        keys.append(k)
        pend[k.repo_id] = pending
        kv.data[ledger_key("acct", k)] = {"snapshot": snap, "persisted": persisted}
    total = run(OwedLedger(kv, org_id="o1", connector_id="cB").sum_for_account("acct", "o1", pending_of(pend)))
    assert total <= sum(s for s, _, _ in rows)
    assert total >= sum(min(s, p) for s, _, p in rows)
    assert total == sum(min(s, p) if per else s for s, per, p in rows)


def test_a_malformed_ledger_value_counts_as_a_full_window() -> None:
    """Merge note: a value that is not a snapshot is a whole window of owed calls, not 0 (conservative for REST)."""
    kv = FakeKV()
    run(OwedLedger(kv, org_id="o1", connector_id="cA").write("acct", A, 700, persisted=False))
    bad = ledger_key("acct", RepoKey("o1", "cC", "r7"))
    run(kv.set_config(bad, {"snapshot": "lots"}))
    reader = OwedLedger(kv, org_id="o1", connector_id="cB")
    assert run(reader.sum_for_account("acct", "o1", pending_of({}), full_window=1234)) == 700 + 1234
    run(kv.set_config(bad, "not a dict"))
    assert run(reader.sum_for_account("acct", "o1", pending_of({}), full_window=1234)) == 700 + 1234
    assert run(reader.sum_for_account("acct", "o1", pending_of({}))) == 700 + 5000


# ---- round 2: the source choice learns from real fetches, derived liveness, the owed reader ----------------------------------

def chunk_fetch(**kw) -> FetchObservation:
    base = {"kind": "chunk", "bytes_received": 9_700_000, "blob_bytes": 36_400_000, "elapsed_s": 2.7, "first_progress_s": 0.7}
    return FetchObservation(**(base | kw))


def test_the_prior_does_not_price_a_pack_above_the_blob_bytes_it_carries() -> None:
    """The live probe: 2,000 wants gave 9.7 MB of pack for 36.4 MB of blobs (0.27). A pack is compressed; the 2.4 of the
    first round priced git about nine times too dear in bytes."""
    assert BOOTSTRAP_GIT.want_factor <= 1.0


def test_a_want_mode_fetch_feeds_every_rate_the_decision_reads() -> None:
    rates = ObservedRates()
    observe_fetch(rates, chunk_fetch())
    got = git_rates(rates)
    assert got.want_factor == pytest.approx(9_700_000 / 36_400_000)
    assert got.connect_s == pytest.approx(0.7) and got.build_s == 0.0
    assert got.throughput_bps == pytest.approx(9_700_000 / (2.7 - 0.7))
    assert git_rates(ObservedRates()) == BOOTSTRAP_GIT, "what was never seen stays at the prior"


def test_a_tree_only_listing_feeds_the_latency_and_its_own_rate_but_never_the_want_factor_or_throughput() -> None:
    rates = ObservedRates()
    observe_fetch(rates, chunk_fetch(kind="listing", blob_bytes=0))
    assert rates.to_dict().keys() == {"connect_s", "after_first_byte_s", "listing_bps"}


def test_the_decision_changes_when_the_observed_want_factor_does() -> None:
    """Observed bytes per blob byte decide git against the API at the margin: a fetch priced from observation, not constants."""
    heavy = replace(BOOTSTRAP_GIT, want_factor=9.0, throughput_bps=1 * MB)
    light = replace(BOOTSTRAP_GIT, want_factor=0.27, throughput_bps=1 * MB)
    n = 40_000
    assert choose_source(inputs(n, known_bytes=5 * GB, git=heavy, acct=window(remaining=5000, reset_in=0))).source is API
    assert choose_source(inputs(n, known_bytes=5 * GB, git=light, acct=window(remaining=5000, reset_in=0))).source is GIT


def _seen(first_bytes=(0.3, 0.35, 0.4, 0.3, 0.5), units=(7_000, 7_000, 40_000, 97_000, 20_000)) -> ObservedRates:
    rates = ObservedRates()
    for first, n in zip(first_bytes, units, strict=True):
        observe_fetch(rates, chunk_fetch(kind="listing", first_progress_s=first, elapsed_s=first * 4, units=n, bytes_received=n * 35))
    return rates


def test_the_first_byte_wait_grows_with_the_size_of_the_work_and_never_with_anything_a_host_prints() -> None:
    """Chromium's first byte came at 1.4-1.75 s after small repositories had taught 0.3-0.5 s: the wait is a function of
    the units of work (tree entries), from the account's own first-byte times and their growth per unit."""
    rates = _seen()
    small, linux, chromium = (first_byte_limit_s(rates, n) for n in (1_000, 97_000, 520_000))
    assert small < linux < chromium
    assert chromium >= 1.75, "a limit learned from small repositories must still pass a 520k-entry listing"
    assert first_byte_limit_s(ObservedRates(), 0) == 2 * 12.5, "the prior until something has been seen"


def test_a_chunk_is_not_priced_by_what_a_listing_taught() -> None:
    """A listing's first byte (0.4 s for 23,662 tree entries) taught nothing about building a pack of 9,333 blobs, which the
    host took 3.84 s to start sending: the chunk's wait is per want, at least the prior, and never below the floor."""
    rates = ObservedRates()
    observe_fetch(rates, chunk_fetch(kind="listing", first_progress_s=0.4, elapsed_s=1.6, units=23_662, bytes_received=800_000))
    first = fetch_limits(rates, units=9_333, expected_bytes=9_333 * 2**20, key="run_bps", kind="chunk").first_byte_s
    assert first >= SLACK * 3.84, first
    assert first >= SLACK * 12.5, "a chunk is never given less than the slowest honest first byte the priors measure"


def test_a_finished_chunk_teaches_its_per_want_wait() -> None:
    """A host three times slower than the prior: after the sync's listing (first byte 0.4 s), one finished chunk (9,333 wants,
    first byte at 11.5 s) prices a 50,000-want chunk at what it showed per want beyond that latency, not at the prior."""
    rates = ObservedRates()
    observe_fetch(rates, chunk_fetch(kind="listing", first_progress_s=0.4, elapsed_s=1.6, units=23_662, bytes_received=800_000))
    observe_fetch(rates, chunk_fetch(first_progress_s=11.5, elapsed_s=20.0, units=9_333))
    per_want = (11.5 - 0.4) / 9_333
    assert first_byte_limit_s(rates, 50_000, kind="chunk") >= SLACK * per_want * 50_000
    assert first_byte_limit_s(rates, 50_000, kind="chunk") > first_byte_limit_s(ObservedRates(), 50_000, kind="chunk")
    assert len(rates.to_dict()["first_byte_per_unit_s"]) == 1, "a chunk taught the listing's per-entry wait"


def test_small_finished_chunks_teach_latency_not_a_per_want_wait() -> None:
    """Three 1-want chunks whose first byte (0.13 s) is round trip, not pack build: divided by one want it would have priced a
    silent 9,333-want chunk at about 2,400 s a kill. The wait beyond the fastest first byte is zero, so the prior prices it."""
    rates = ObservedRates()
    for _ in range(3):
        observe_fetch(rates, chunk_fetch(first_progress_s=0.13, elapsed_s=0.2, units=1))
    assert first_byte_limit_s(rates, 9_333, kind="chunk") == pytest.approx(SLACK * 12.5)
    grown = fetch_limits(rates, units=9_333, expected_bytes=9_333 * 2**20, key="run_bps", factor=4.0, kind="chunk").first_byte_s
    assert grown <= 4 * SLACK * 12.5, grown


def test_a_small_chunk_slower_than_the_listing_teaches_no_per_want_wait() -> None:
    """A 1-want chunk that starts 0.14 s after the listing did is round-trip jitter: priced per want it would give a silent
    9,333-want chunk about 2,600 s a kill instead of the floor."""
    rates = ObservedRates()
    observe_fetch(rates, chunk_fetch(kind="listing", first_progress_s=0.06, elapsed_s=0.5, units=500, bytes_received=20_000))
    for first in (0.20, 0.35, 0.11):
        observe_fetch(rates, chunk_fetch(first_progress_s=first, elapsed_s=first + 0.1, units=1))
    assert "first_byte_per_want_s" not in rates.to_dict()
    assert first_byte_limit_s(rates, 9_333, kind="chunk") == pytest.approx(SLACK * 12.5)


def test_rates_saved_before_the_per_want_key_price_listings_as_before_and_chunks_at_the_prior() -> None:
    rates = ObservedRates.from_dict({"connect_s": [0.4], "first_byte_per_unit_s": [1e-5]})
    assert first_byte_limit_s(rates, 97_000) == pytest.approx(SLACK * (0.4 + 97_000 * 1e-5))
    assert first_byte_limit_s(rates, 9_333, kind="chunk") == pytest.approx(max(SLACK * (0.4 + 9_333 * 0.5e-3), SLACK * 12.5))
    observe_fetch(rates, chunk_fetch(kind="listing", first_progress_s=0.5, elapsed_s=2.0, units=1_000, bytes_received=35_000))
    assert "first_byte_per_want_s" not in rates.to_dict(), "a listing taught the chunk's per-want wait"


def test_the_data_deadline_is_the_expected_bytes_over_a_low_percentile_of_the_observed_rate() -> None:
    rates = ObservedRates()
    assert data_deadline_s(rates, 1_100_000_000, "run_bps") >= 2_000, "prior: the slowest gate measured (1.1 GB in about 1,000 s)"
    for rate in (10e6,) * 8 + (1e6, 1e6):  # a host that is usually fast and was twice slow, the latest runs
        rates.observe("run_bps", rate)
    fast = data_deadline_s(rates, 100e6, "run_bps")
    after = 2 * 12.5  # the prior for the fixed work after the first byte, twice
    assert fast == pytest.approx(2 * 100e6 / 1e6 + after), "the low percentile (the slow runs), not the median (10 MB/s)"
    assert data_deadline_s(rates, 200e6, "run_bps") - after == pytest.approx(2 * (fast - after))


def test_fetch_limits_bound_what_a_hostile_host_can_cost() -> None:
    """``first_byte <= deadline`` always, and a kill's factor cannot push the first-byte wait past the data deadline."""
    rates = _seen()
    first, total = fetch_limits(rates, units=520_000, expected_bytes=20e6, key="listing_bps")[:2]
    assert 0 < first <= total
    grown, grown_total = fetch_limits(rates, units=520_000, expected_bytes=20e6, key="listing_bps", factor=2**20)[:2]
    data = data_deadline_s(rates, 20e6, "listing_bps")
    worst = 2 * (20e6 / 1e6 + 12.5)  # the slowest honest case the priors measure for these bytes
    assert grown <= max(2 * first, data, worst) and grown_total <= grown + max(data, worst) + 1e-9


@settings(max_examples=60, deadline=None)
@given(st.integers(0, 2_000_000), st.floats(0, 5e9), st.floats(1, 2**20))
def test_fetch_limits_are_finite_ordered_and_monotone(units, nbytes, factor) -> None:
    rates = _seen()
    first, total = fetch_limits(rates, units=units, expected_bytes=nbytes, key="run_bps", factor=factor)[:2]
    assert math.isfinite(first) and math.isfinite(total) and 0 < first <= total
    assert fetch_limits(rates, units=units + 1000, expected_bytes=nbytes, key="run_bps", factor=factor)[0] >= first
    assert fetch_limits(rates, units=units, expected_bytes=nbytes * 2, key="run_bps", factor=factor)[1] >= total


def test_the_rss_model_is_fitted_from_observed_peaks_and_never_below_the_bootstrap_it_cannot_estimate() -> None:
    boot = RssModel(32 * MB, 4096.0, 1.0)
    fitted = FittedRss(boot)
    assert fitted.expected(1000, 10**6) == boot.expected(1000, 10**6)
    for objects, largest in ((100, 10**5), (5000, 10**6), (20000, 5 * 10**6), (40000, 10**7), (1000, 10**7), (30000, 10**5)):
        fitted.observe(objects, largest, 40 * MB + 6000 * objects + 2 * largest)
    assert fitted.model != boot
    assert abs(fitted.expected(10_000, 10**6) - (40 * MB + 6000 * 10_000 + 2 * 10**6)) < 4 * MB
    again = FittedRss(boot, samples=fitted.to_list())
    assert again.model == fitted.model, "the samples are what is saved"
    FittedRss(boot).observe(0, 0, 0)  # an unmeasured peak teaches nothing


async def test_what_an_account_learned_is_saved_and_loaded_and_an_unreadable_store_starts_fresh() -> None:
    kv = FakeKV()
    rates = ObservedRates()
    observe_fetch(rates, chunk_fetch())
    rss = FittedRss(RssModel(1, 1, 1))
    rss.observe(100, 1000, 10 * MB)
    await learned.save(kv, "org1", "acct/1", rates, rss)
    assert list(kv.data) == [learned.learned_key("org1", "acct/1")] and "acct/1" not in learned.learned_key("org1", "acct/1")
    got_rates, got_rss = await learned.load(kv, "org1", "acct/1", RssModel(1, 1, 1))
    assert got_rates.to_dict() == rates.to_dict() and got_rss.to_list() == rss.to_list()
    fresh_rates, fresh_rss = await learned.load(FakeKV(fail="get"), "org1", "acct/1", RssModel(1, 1, 1))
    assert fresh_rates.to_dict() == {} and fresh_rss.to_list() == []
    unread = await learned.stalled_syncs(FakeKV(fail="get"), "org1", "acct/1", "github", connector_id="a", repo_id="1")
    assert unread is None, "an unreadable store answered a count"


async def test_each_stall_count_is_written_alone_and_never_read_by_another_connector() -> None:
    """Two connectors on one account share the learned record, and one connector's workers share its counts: a save sets only
    the repositories it names (0 ends one) and keeps every other count as stored, so a worker never writes back an older copy
    of another sync's count. A malformed count is dropped, not read."""
    kv = FakeKV()
    rates, rss = ObservedRates(), FittedRss(RssModel(1, 1, 1))

    async def count(connector: str, repo: str) -> int | None:
        return await learned.stalled_syncs(kv, "org1", "acct", "github", connector_id=connector, repo_id=repo)

    assert await count("a", "1") is None, "with no saved record the caller keeps its own count"
    await learned.save(kv, "org1", "acct", rates, rss, connector_id="a", stalled={"1": 2})
    await learned.save(kv, "org1", "acct", rates, rss, connector_id="a", stalled={"2": 1})
    await learned.save(kv, "org1", "acct", rates, rss, connector_id="b", stalled={"1": 1})
    assert [await count("a", "1"), await count("a", "2"), await count("b", "1"), await count("b", "2")] == [2, 1, 1, 0]
    await learned.save(kv, "org1", "acct", rates, rss, connector_id="a", stalled={"1": 0})
    assert [await count("a", "1"), await count("a", "2"), await count("b", "1")] == [0, 1, 1]
    await learned.save(kv, "org1", "acct", rates, rss)  # a save with no connector leaves every count as it was
    assert [await count("a", "2"), await count("b", "1")] == [1, 1]
    kv.data[learned.learned_key("org1", "acct")]["stalled"] = {"b": {"1": "3", "2": True, "3": -1, "4": 2}}
    assert [await count("b", r) for r in "1234"] == [0, 0, 0, 2]


async def test_the_owed_sum_is_read_at_most_as_often_as_the_read_pays_for_itself() -> None:
    clock = [0.0]
    reads: list[int] = []

    async def read() -> int:
        reads.append(1)
        clock[0] += 2.0  # the read itself takes two seconds
        return 30

    owed = AmortisedOutstanding(read, overhead=10.0, monotonic=lambda: clock[0])
    assert await owed.get() == 30
    for _ in range(5):
        clock[0] += 1.0
        assert await owed.get() == 30
    assert len(reads) == 1, "reused inside ten read-times"
    owed.adjust(+7)
    assert await owed.get() == 37, "the owner's own write adjusts the sum in place"
    clock[0] += 25.0
    assert await owed.get() == 30 and len(reads) == 2, "and the sum is read again once the read has paid for itself"


async def test_an_unreadable_ledger_is_never_cached() -> None:
    calls = [0]

    async def read() -> int:
        calls[0] += 1
        if calls[0] == 1:
            raise LedgerUnavailable("down")
        return 5

    owed = AmortisedOutstanding(read)
    with pytest.raises(LedgerUnavailable):
        await owed.get()
    assert await owed.get() == 5


async def test_a_connectors_keys_under_other_accounts_are_removed_and_nobody_elses() -> None:
    kv = FakeKV()
    me = OwedLedger(kv, org_id="o1", connector_id="c1")
    await me.write("acct-new", RepoKey("o1", "c1", "1"), 5, persisted=False)
    kv.data["/services/connectors/github/owed/oldhash/o1/c1/1"] = {"snapshot": 4, "persisted": False}
    kv.data["/services/connectors/github/owed/oldhash/o1/c1/2"] = {"snapshot": 4, "persisted": False}
    kv.data["/services/connectors/github/owed/oldhash/o2/c9/1"] = {"snapshot": 8, "persisted": False}
    assert await me.forget_other_accounts("acct-new") == 2
    assert "/services/connectors/github/owed/oldhash/o2/c9/1" in kv.data and ledger_key("acct-new", RepoKey("o1", "c1", "1")) in kv.data
    with pytest.raises(LedgerUnavailable):
        await OwedLedger(FakeKV(fail="list"), org_id="o1", connector_id="c1").forget_other_accounts("x")


class ScopedKV(FakeKV):
    """A store that files and lists every key under a scope of its own, and takes a listed key as it is."""

    @staticmethod
    def _at(key: str) -> str:
        return f"o1{key}" if key.startswith("/") else key

    async def get_config(self, key, default=None, **kw) -> object:
        return await super().get_config(self._at(key), default, **kw)

    async def update_config(self, key, mutate, **kw) -> bool:
        self.data[self._at(key)] = mutate(self.data.get(self._at(key)))
        return True

    async def delete_config(self, key) -> bool:
        return await super().delete_config(self._at(key))

    async def list_keys_in_directory(self, directory) -> list[str]:
        return await super().list_keys_in_directory(self._at(directory))


async def test_a_ledger_listed_under_a_scope_is_summed_found_and_cleared() -> None:
    kv = ScopedKV()
    me = OwedLedger(kv, org_id="o1", connector_id="cA")
    await me.write("acct", A, 40, persisted=False)
    await me.write("old", A, 7, persisted=False)
    await OwedLedger(kv, org_id="o1", connector_id="cB").write("acct", B, 2, persisted=False)

    assert await me.sum_for_account("acct", "o1", pending_of({})) == 42
    assert sorted(await owed_keys_of_connector(kv, "cA")) == [f"o1{ledger_key('acct', A)}", f"o1{ledger_key('old', A)}"]
    assert await me.forget_other_accounts("acct") == 1
    assert set(kv.data) == {f"o1{ledger_key('acct', A)}", f"o1{ledger_key('acct', B)}"}


def test_a_key_that_only_holds_the_directory_further_in_is_not_below_it() -> None:
    assert path_below("/d/", "/d/a/b") == "a/b"
    assert path_below("/d/", "o1/d/a/b") == "a/b"
    assert path_below("/d/", "o1/x/d/a") is None and path_below("/d/", "/e/a") is None


def test_a_fetch_that_ended_at_its_first_sign_teaches_latency_never_bandwidth() -> None:
    """dividing the bytes by a flowing time near zero gave 130 GB/s, a tiny chunk over a whole run 2 kB/s."""
    rates = ObservedRates()
    observe_fetch(rates, chunk_fetch(elapsed_s=0.2, first_progress_s=0.2, bytes_received=1_000_000, blob_bytes=3_000_000))
    observe_fetch(rates, chunk_fetch(elapsed_s=0.2000001, first_progress_s=0.2, bytes_received=9_000_000, blob_bytes=9_000_000))
    assert rates.estimate("connect_s", -1) == pytest.approx(0.2)
    assert "throughput_bps" not in rates.to_dict()
    assert git_rates(rates).throughput_bps == BOOTSTRAP_GIT.throughput_bps


def test_throughput_is_read_only_from_runs_where_the_bytes_took_longer_than_the_wait() -> None:
    rates = ObservedRates()
    observe_fetch(rates, chunk_fetch(elapsed_s=10.0, first_progress_s=1.0, bytes_received=90_000_000, blob_bytes=100_000_000))
    assert rates.estimate("throughput_bps", -1) == pytest.approx(10_000_000)


def _bare_sync() -> object:
    from app.connectors.core.base.content_cache.rss_ledger import FittedRss
    from app.connectors.core.base.content_cache.size_budget import BootstrapRss
    from app.connectors.sources.github_teams.git_sync import GitSync

    sync = GitSync.__new__(GitSync)
    sync.rates = ObservedRates()
    sync.rss = FittedRss(BootstrapRss())
    sync._stall_factor, sync._kill_bps, sync._retry_bps, sync._held_listing, sync._size_kb = {}, {}, {}, {}, {}
    sync._dead, sync._given_first_byte = {}, {}
    sync.rates = _seen()  # a healthy account: first bytes under half a second for small repositories
    sync._last_paths = {KEY: 1000}  # a repository listed before: the tests below are about its limits
    return sync


def test_a_stall_kill_doubles_the_next_limit_of_its_kind_and_is_not_fed_to_the_rates() -> None:
    sync = _bare_sync()
    before = sync._listing_limits(KEY)[0]
    seen = dict(sync.rates.to_dict())
    sync._learn_listing_stall()
    assert sync._listing_limits(KEY)[0] == pytest.approx(2 * before)
    assert sync.rates.to_dict() == seen, "a kill is not a finished fetch: it is not evidence of how long a host takes"


def test_a_host_that_stalls_every_time_is_held_no_longer_than_the_data_deadline() -> None:
    """each kill doubles the first-byte wait, and ``fetch_limits`` stops it at the data deadline of the same
    fetch (derived from the bytes expected and the account's low-percentile rate), on a slow account as on a fast one."""
    for sync in (_bare_sync(), _slow_sync()):
        limits = []
        for _ in range(12):
            limits.append(sync._listing_limits(KEY))
            sync._learn_listing_stall()
        assert limits[1][0] > limits[0][0] or limits[0][0] >= limits[0][1] / 2, "a kill did not raise the retry's limit"
        assert max(pair[0] for pair in limits) <= max(pair[1] for pair in limits)
        assert limits[-1] == limits[-2], "the growth must stop"


def _slow_sync() -> object:
    sync = _bare_sync()
    sync.rates = ObservedRates()
    for first in (40.0, 55.0, 60.0, 45.0):  # a far or busy host: tens of seconds to the first byte
        sync.rates.observe("connect_s", first)
    for rate in (0.2e6, 0.3e6, 0.25e6):
        sync.rates.observe("listing_bps", rate)
    return sync


def test_after_a_stall_the_retry_gets_a_longer_limit_even_on_a_slow_account() -> None:
    """the same-sync retry is bounded relative to the account's own limit, not to the priors'."""
    sync = _slow_sync()
    before = sync._listing_limits(KEY)[0]
    sync._learn_listing_stall()
    assert sync._listing_limits(KEY)[0] > before


def test_a_stalled_chunk_does_not_stretch_the_listing_limit_nor_the_other_way() -> None:
    from app.connectors.core.base.content_cache.size_budget import ChunkPlan

    sync = _bare_sync()
    listing_before = sync._listing_limits(KEY)[0]
    big = ChunkPlan(0, tuple(f"{i:040x}" for i in range(2000)), 0, 0, False, 0, tuple((f"{i:040x}", 1 << 20) for i in range(2000)), 0)
    chunk_before = sync._chunk_limits(big)[0]
    sync._learn_chunk_stall(big)
    assert sync._listing_limits(KEY)[0] == listing_before
    chunk_after = sync._chunk_limits(big)[0]
    assert chunk_after > chunk_before
    sync._learn_listing_stall()
    assert sync._chunk_limits(big)[0] == chunk_after


def test_a_finished_fetch_eases_the_factor_back() -> None:
    sync = _bare_sync()
    sync._learn_listing_stall()
    sync._learn_listing_stall()
    assert sync._stall_factor["listing"] == 4.0
    sync._relearn_after_success("listing")
    assert sync._stall_factor["listing"] == 2.0


def test_a_chunks_unknown_members_are_priced_at_the_observed_mean_not_at_the_floor() -> None:
    """Waiting for 1,000 members of unknown size as if each were 100 MiB would hold a stalled fetch for hours."""
    rates = ObservedRates()
    for _ in range(5):
        rates.observe("blob_mean_bytes", 20_000.0)
        rates.observe("run_bps", 5_000_000.0)
    assert chunk_expected_bytes(rates, [], 1000, 1 << 20) == 20_000_000
    assert chunk_expected_bytes(ObservedRates(), [], 1000, 1 << 20) == 1000 * (1 << 20)
    assert fetch_limits(rates, units=1000, expected_bytes=20e6, key="run_bps")[1] < 60.0


def test_what_two_orgs_learned_about_one_account_is_kept_apart() -> None:
    """LK1: the learned key carries the org (an org-bound store binds it from the key)."""
    assert learned.learned_key("org-1", "acct") != learned.learned_key("org-2", "acct")
    assert learned.learned_key("org-1", "acct").split("/")[-2:] == ["org-1", "acct"]


def test_a_deadline_kill_gives_the_retry_a_longer_deadline_but_never_past_the_slowest_honest_case() -> None:
    """Under load a fetch of a tiny chunk can take far longer than the account's p99 of idle runs: the retry's deadline
    doubles with the factor, bounded by what the prior rate and fixed work allow for these bytes."""
    rates = _seen()
    for _ in range(5):
        rates.observe("run_bps", 20e6)
        rates.observe("after_first_byte_s", 0.2)
    first, total = fetch_limits(rates, units=50, expected_bytes=2e5, key="run_bps")[:2]
    first2, total2 = fetch_limits(rates, units=50, expected_bytes=2e5, key="run_bps", factor=2)[:2]
    assert total2 - first2 > total - first, "the data phase got no longer"
    worst = 2 * (2e5 / 1e6 + 12.5)
    for factor in (2, 8, 2**20):
        f, t = fetch_limits(rates, units=50, expected_bytes=2e5, key="run_bps", factor=factor)[:2]
        assert t - f <= max(total - first, worst) + 1e-9


def test_an_honest_host_slower_than_the_history_is_passed_within_a_few_kills_even_when_the_data_is_small() -> None:
    """a host whose first byte comes at 6 s when the account has seen 0.3-0.5 s. A kill is not fed to the rates, so only the
    factor can raise the limit; the first-byte wait must follow the same fetch's grown deadline, or it stalls below the host
    for ever (it did: 1.2 s for four syncs while the deadline grew to 26 s). Counted in kills, not seconds."""
    sync = _bare_sync()
    sync._last_paths = {KEY: 50}  # a small repository: its data deadline is short, so only the factor can raise the first-byte wait
    kills = 0
    while sync._listing_limits(KEY).first_byte_s < 6.0 and kills < 20:
        sync._learn_listing_stall()
        kills += 1
    assert sync._listing_limits(KEY).first_byte_s >= 6.0 and kills <= 6, kills


def test_a_first_byte_kill_that_is_followed_by_a_finished_fetch_teaches_the_slower_host() -> None:
    rates = _seen()
    before = first_byte_limit_s(rates, 100)
    observe_fetch(rates, chunk_fetch(kind="listing", first_progress_s=3.0, elapsed_s=6.0, units=100, bytes_received=3_500))
    assert first_byte_limit_s(rates, 100) >= 2 * 3.0 > before


def test_the_worst_first_byte_seen_not_the_median_sets_the_wait() -> None:
    """U3: seven fast first bytes and one slow one: the limit follows the slow one (a loaded host shows as an outlier)."""
    rates = ObservedRates()
    for first in (0.2,) * 7 + (5.0,):
        rates.observe("connect_s", first)
    assert first_byte_limit_s(rates, 0) >= 10.0


def test_a_rate_is_read_only_from_runs_whose_bytes_outlast_their_first_byte() -> None:
    """O1: a run that ended at its first byte says how long the host takes to answer, not how fast it sends."""
    rates = ObservedRates()
    observe_fetch(rates, chunk_fetch(elapsed_s=0.7, first_progress_s=0.7, bytes_received=9_000_000))
    observe_fetch(rates, chunk_fetch(kind="listing", elapsed_s=0.7, first_progress_s=0.7, bytes_received=9_000_000))
    assert "run_bps" not in rates.to_dict() and "listing_bps" not in rates.to_dict()


def test_the_data_deadline_grows_with_each_kill_but_never_past_the_slowest_honest_case() -> None:
    """F3: a deadline that never grows would end the retry the same way. The data part is the deadline less the first-byte wait
    (which grows with the factor too)."""
    rates = _seen()

    def data_part(factor: float) -> float:
        first, total = fetch_limits(rates, units=50, expected_bytes=2e6, key="run_bps", factor=factor)[:2]
        return total - first

    parts = [data_part(f) for f in (1, 2, 4, 2**20)]
    assert parts[1] > parts[0] and parts == sorted(parts)
    assert parts[-1] <= max(parts[0], 2 * (2e6 / 1e6 + 12.5)) + 1e-9


def test_a_slow_honest_link_is_learned_from_the_fetch_that_was_killed_at_its_deadline() -> None:
    """20 MB over 120 kB/s needs about 170 s. With no history the first deadline is the prior's (about 65 s); the kill had
    received real bytes at a real rate, so the retry's deadline (``kill_bps``) is the bytes over that rate and the link
    completes. The prior is a prior, not a minimum link speed."""
    rates = ObservedRates()
    expected = 20e6
    first_limits = fetch_limits(rates, units=1, expected_bytes=expected, key="run_bps")
    assert first_limits.deadline_s < 170, "the premise: the prior alone would kill this honest link"
    received = int(120e3 * first_limits.deadline_s)
    killed = chunk_fetch(
        kind="chunk", killed=True, bytes_received=received, elapsed_s=first_limits.deadline_s, first_progress_s=0.5,
        expected_bytes=expected,
    )
    sample = kill_sample_bps(killed)
    assert sample is not None
    retry = fetch_limits(rates, units=1, expected_bytes=expected, key="run_bps", factor=2, kill_bps=sample)
    assert retry.deadline_s >= expected / 120e3, retry


def test_a_kill_is_never_a_sample_of_the_accounts_history() -> None:
    """the rate a killed fetch showed lengthens only its own retry (``kill_bps``). ``observe_fetch`` of a kill changes
    nothing, so a host that sends a quarter of the bytes and holds cannot teach the history a rate."""
    rates = ObservedRates()
    observe_fetch(rates, chunk_fetch(kind="chunk", killed=True, bytes_received=5_000_000, elapsed_s=60.0, first_progress_s=0.5, expected_bytes=20e6))
    observe_fetch(rates, chunk_fetch(kind="listing", killed=True, bytes_received=5_000_000, elapsed_s=60.0, first_progress_s=0.5, expected_bytes=20e6))
    assert rates.to_dict() == {}


def test_a_host_that_drips_cannot_buy_time_with_a_kill_sample() -> None:
    """The sample exists only for a fetch that had a quarter of what it was expected to bring: a drip never gets there, so the
    retry's deadline stays at what the priors allow, however slowly it sent."""
    drip = chunk_fetch(kind="chunk", killed=True, bytes_received=500, elapsed_s=60.0, first_progress_s=0.5, expected_bytes=20e6)
    assert kill_sample_bps(drip) is None
    capped = fetch_limits(ObservedRates(), units=1, expected_bytes=20e6, key="run_bps", factor=2**20, kill_bps=kill_sample_bps(drip))
    assert capped.deadline_s <= 2 * (20e6 / 1e6 + 12.5) + capped.first_byte_s + 1e-9


def test_a_per_unit_rate_is_the_real_count_not_an_estimate_so_one_small_repository_does_not_price_a_large_one() -> None:
    """after a 1-entry and a 287-entry listing, a 100,000-entry repository is priced from the per-entry wait those
    really showed (the second's 0.14 s beyond the fastest over its 287 entries), not from a per-entry wait that divided its
    whole first-byte time by an estimate of 1."""
    rates = ObservedRates()
    observe_fetch(rates, chunk_fetch(kind="listing", first_progress_s=0.06, elapsed_s=0.5, units=1, bytes_received=300))
    observe_fetch(rates, chunk_fetch(kind="listing", first_progress_s=0.2, elapsed_s=0.5, units=287, bytes_received=14_035))
    first = fetch_limits(rates, units=100_000, expected_bytes=100_000 * 50.0, key="listing_bps").first_byte_s
    assert first <= SLACK * (0.2 + 100_000 * (0.14 / 287) * 1.0001), first


def test_one_outlier_among_the_per_unit_samples_does_not_price_every_later_repository() -> None:
    """the per-entry first-byte wait is read at a high quantile, not the maximum: a single noisy first byte on a small
    repository (a loaded host) among twenty ordinary ones does not set the wait of a very large one."""
    rates = ObservedRates()
    observe_fetch(rates, chunk_fetch(kind="listing", first_progress_s=0.2, elapsed_s=1.0, units=1_000, bytes_received=50_000))
    observe_fetch(rates, chunk_fetch(kind="listing", first_progress_s=5.0, elapsed_s=6.0, units=10, bytes_received=500))
    for n in range(20):
        observe_fetch(rates, chunk_fetch(kind="listing", first_progress_s=0.2 + 0.001 * n, elapsed_s=1.0, units=1_000, bytes_received=50_000))
    ordinary = fetch_limits(rates, units=100_000, expected_bytes=1e6, key="listing_bps").first_byte_s
    per_entry_part = ordinary - SLACK * 5.0  # the worst first byte seen (5 s) is priced as itself; the rest is the per-entry wait
    assert per_entry_part < 10.0, f"the outlier priced the large repository: {per_entry_part} s"


def test_a_small_fetch_teaches_latency_only_and_cannot_set_the_rate_later_deadlines_are_divided_by() -> None:
    """a one-blob chunk (250 B in 0.5 s, first byte at 0.2 s) is latency and fixed work, not bandwidth."""
    rates = ObservedRates()
    observe_fetch(rates, chunk_fetch(bytes_received=28_000_000, blob_bytes=30_000_000, elapsed_s=2.0, first_progress_s=0.3))
    before = fetch_limits(rates, units=2000, expected_bytes=30e6, key="run_bps").deadline_s
    for elapsed, first in ((0.5, 0.2), (0.45, 0.1), (0.3, 0.05)):
        observe_fetch(rates, chunk_fetch(bytes_received=250, blob_bytes=13, elapsed_s=elapsed, first_progress_s=first))
    assert fetch_limits(rates, units=2000, expected_bytes=30e6, key="run_bps").deadline_s <= 4 * before
    assert len(rates.to_dict()["run_bps"]) == 1 and len(rates.to_dict()["connect_s"]) == 4, "it taught latency, not bandwidth"
