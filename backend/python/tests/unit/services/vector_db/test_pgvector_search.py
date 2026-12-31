"""The pure parts of the pgvector search path: the tier chooser, fusion, the knobs and the membership fragments."""

from __future__ import annotations

import dataclasses
import logging
import re
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from app.core.db import (
    ConnectionLost,
    DbError,
    DbTimeout,
    PoolTimeout,
    TooManyConnections,
)
from app.services.vector_db.pgvector import dense, fusion, validate
from app.services.vector_db.pgvector.errors import PgVectorError
from app.services.vector_db.pgvector.tuning import Tuning
from app.services.vector_db.pgvector.visibility import Scope
from tests.support.eventually import done_without_waiting

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable
    from contextlib import AbstractAsyncContextManager

T = Tuning()
N = T.n_e0


def sizing(n: int, *, own: bool = False, leaf: int = 10_000_000, capped: bool = False) -> dense.Sizing:
    return dense.Sizing(n, capped, own, leaf)


@pytest.mark.parametrize(("sz", "tier"), [
    (sizing(0), dense.Tier.E0),
    (sizing(N), dense.Tier.E0),                                              # up to n_e0: exact, in any leaf at any share
    (sizing(N, leaf=N), dense.Tier.E0),
    (sizing(N + 1, own=True), dense.Tier.H),                                 # an org that owns its leaf: the vector index
    (sizing(N + 1, leaf=100_000_000), dense.Tier.H),                         # a shared leaf, share far below theta
    (sizing(N + 1, leaf=N + 1000), dense.Tier.E0X),                          # awaiting promotion: exact up to 4 x n_e0
    (sizing(4 * N, leaf=5 * N), dense.Tier.E0X),
    (sizing(4 * N + 1, leaf=5 * N), dense.Tier.H_DEEP),                      # ... and a deeper index tier above
    (sizing(4 * N + 1, own=True, capped=True), dense.Tier.H),
    (sizing(4 * N + 1, leaf=100_000_000, capped=True), dense.Tier.H),        # capped but a tiny share of a shared leaf: the index
    (sizing(4 * N + 1, leaf=500_000, capped=True), dense.Tier.H_DEEP),       # capped and 32 % of a shared leaf: awaiting promotion
    (sizing(N + 1, leaf=0), dense.Tier.H),                                   # a leaf never analysed: share unknown, not "due"
])
def test_the_tier_follows_candidates_leaf_and_share(sz: dense.Sizing, tier: dense.Tier) -> None:
    assert dense.choose(sz, 40, T).tier is tier


def test_the_rerank_depth_and_budgets() -> None:
    assert dense.choose(sizing(N + 1, own=True), 40, T).r == 800                       # max(800, 20 x leg)
    assert dense.choose(sizing(N + 1, own=True), 120, T).r == 2400
    assert dense.choose(sizing(4 * N + 1, leaf=5 * N), 40, T).r == 4000                # max(4000, 50 x leg)
    assert dense.choose(sizing(4 * N + 1, leaf=5 * N), 120, T).r == 6000
    assert [dense.choose(sizing(N + 1, own=True), leg, T).timeout_ms for leg in (40, 100, 120, 600)] == [1000, 1500, 1500, 3000]
    assert dense.choose(sizing(5), 40, T).timeout_ms == 300


def test_only_a_big_exact_scan_or_the_vector_index_takes_an_admission_slot() -> None:
    assert dense.choose(sizing(9_999), 40, T).slot is None
    assert dense.choose(sizing(10_001), 40, T).slot == "e0"
    assert dense.choose(sizing(N + 1, own=True), 40, T).slot == "h"


def test_a_space_that_failed_its_recall_check_is_served_exactly_above_n_e0() -> None:
    assert dense.choose(sizing(N + 1, own=True), 40, T, bq_ok=False).tier is dense.Tier.E0X
    assert dense.choose(sizing(5), 40, T, bq_ok=False).tier is dense.Tier.E0


def test_share_bands() -> None:
    assert dense.share_band(sizing(1, own=True), 0.05) == "own_leaf"
    assert dense.share_band(sizing(10, leaf=10_000), 0.05) == "lt_1pct"
    assert dense.share_band(sizing(300, leaf=10_000), 0.05) == "1pct_to_theta"
    assert dense.share_band(sizing(500, leaf=10_000), 0.05) == "awaiting_promotion"


def test_fusion_matches_the_one_leg_and_two_leg_scores_of_qdrant() -> None:
    assert fusion.rrf([["a", "b", "c"]], 2) == [("a", 0.5), ("b", pytest.approx(1 / 3))]
    both = dict(fusion.rrf([["a", "b"], ["b", "c"]], 10))
    assert both == {"b": pytest.approx(1 / 3 + 1 / 2), "a": 0.5, "c": pytest.approx(1 / 3)}
    assert fusion.rrf([["b"], ["a"]], 2) == [("a", 0.5), ("b", 0.5)]                    # equal scores: by id, every time


def test_every_knob_has_a_default_and_a_value_that_is_not_one_is_refused() -> None:
    assert Tuning.from_dict(None) == Tuning() and Tuning.from_dict({}).n_e0 == 40_000
    t = Tuning.from_dict({"validate_quantization": "off", "e0_slots": "12", "r_min": 900.0})
    assert t.validate_quantization is False
    assert (t.e0_slots, t.r_min) == (12, 900)                                      # good values pass, strings and floats included
    for bad in ({"n_e0": "lots"}, {"promotion_share": float("nan")}, {"validate_quantization": "maybe"}, {"h_slots": -3}, {"sampler_rate": 7},
                {"ef_cap": 5000}):                                                 # not a number or a switch, or outside the range: refused
        with pytest.raises(ValueError, match="PGVECTOR_"):
            Tuning.from_dict(bad)


def test_environment_variables_set_knobs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PGVECTOR_H_SLOTS", "7")
    monkeypatch.setenv("PGVECTOR_VALIDATE_QUANTIZATION", "false")
    t = Tuning.from_dict({})
    assert t.h_slots == 7 and t.validate_quantization is False


@pytest.mark.parametrize(("work_mem_mb", "multiplier"), [(64, 4), (4, 2), (64, 1), (1024, 1), (7, 3)])
def test_scan_memory_is_at_least_256_mb_for_any_setting(work_mem_mb: int, multiplier: int) -> None:
    mb, mult = Tuning(scan_work_mem_mb=work_mem_mb, scan_mem_multiplier=multiplier).scan_memory()
    assert mb * mult >= 256




def test_sql_of_every_tier_binds_every_parameter_it_is_sent() -> None:
    q = dense.Query("a" * 24, 1, 1, 8, "cosine", "[1]", Scope(["c"], [], [], [], None), 10)
    for sql in (dense.exact_sql(q), dense.index_sql(q), dense.bounded_sql(q, narrow=False), dense.count_sql(q)):
        assert "$4::ext.halfvec" in sql and "$9::text[]" in sql                          # all of $4..$9 typed, used or not
        assert "OPERATOR(ext.<=>)" in sql or "count(*)" in sql
    assert "<~>" in dense.index_sql(q) and "<~>" not in dense.exact_sql(q) and "+ 0" in dense.exact_sql(q)
    assert "ORDER BY p.point_sk DESC" in dense.bounded_sql(q, narrow=False)
    dot = dense.Query("a" * 24, 1, 1, 8, "dot", "[1]", Scope(), 10)
    assert "OPERATOR(ext.<#>)" in dense.exact_sql(dot)




class _Tx:
    def __init__(self, answers: list) -> None:
        self.answers, self.calls = answers, 0

    async def fetchval(self, sql: str, *args: object) -> object:
        self.calls += 1
        return self.answers.pop(0) if self.answers else None


async def test_admission_retries_until_a_slot_frees_and_gives_up_after_the_wait() -> None:
    tx = _Tx([None, None, 5])
    await dense.admit(tx, "h", 8, 1000)
    assert tx.calls == 3
    full = _Tx([])
    with pytest.raises(dense.Rejected):
        await dense.admit(full, "e0", 8, 30)
    assert full.calls >= 2                                         # it did retry inside the wait
    none = _Tx([])
    with pytest.raises(dense.Rejected):
        await dense.admit(none, "h", 8, 0)
    assert none.calls == 1


def test_sampled_recall_is_measured_against_the_exact_rows_of_the_same_candidates() -> None:
    from app.services.vector_db.pgvector.sampler import recall

    exact = list(range(100, 160))
    assert recall(frozenset(exact[:40]), exact, 40) == 1.0
    assert recall(frozenset(exact[20:60]), exact, 40) == 0.5
    assert recall(frozenset(exact[40:80]), exact, 40) == 0.0                 # planted rows of exact ranks 40-80 do not pass
    assert recall(frozenset(range(1, 41)), exact, 40) == 0.0                 # planted rows that are not neighbours at all
    assert recall(frozenset(exact[:3]), exact[:3], 40) == 1.0                # fewer candidates than the leg: the divisor is what exists
    assert recall(frozenset(), [], 40) is None                               # nothing to compare


def test_the_sampler_slows_down_when_its_own_database_time_is_too_high() -> None:
    from app.services.vector_db.pgvector.sampler import RATE_FLOOR, Sampler

    now = [1000.0]
    s = Sampler(object(), Tuning.from_dict({"sampler_rate": 1.0}), clock=lambda: now[0], cores=2)
    assert s._throttle() == 1.0
    s._busy.append((now[0], 18.0))                                          # 3x the allowance (5 % of two cores for a minute = 6 s)
    assert s._throttle() == pytest.approx(1 / 3)
    s._busy.append((now[0], 10_000.0))
    assert s._throttle() == RATE_FLOOR
    now[0] += 61
    assert s._throttle() == 1.0                                              # the minute passed


def test_the_quantisation_check_scans_less_on_a_big_leaf() -> None:
    from app.services.vector_db.pgvector.validate import samples_for

    assert samples_for(T, 5_000) == 50
    assert samples_for(T, 1_000_000) == 30
    assert samples_for(T, 100_000_000) == 5


# ---- round 2 -----------------------------------------------------------------------------------------------------------------------



def test_an_own_leaf_uses_the_index_above_n_own_when_the_filter_keeps_a_tenth_of_the_leaf() -> None:
    assert dense.count_cap(T) == 4 * N + 1
    assert dense.count_cap(T, (False, 1_000_000)) == 4 * N + 1                      # a shared leaf
    assert dense.count_cap(T, (True, 25_000)) == 10_001                             # n_own + 1 already is 40 % of this leaf
    assert dense.count_cap(T, (True, 400_000)) == 40_000                            # 10 % of the leaf
    assert dense.count_cap(T, (True, 5_000_000)) == N + 1                           # never past n_e0 + 1
    assert dense.count_cap(T, (True, 0)) == 4 * N + 1                               # leaf size unknown
    assert dense.choose(sizing(10_001, own=True, leaf=25_000, capped=True), 40, T).tier is dense.Tier.H
    assert dense.choose(sizing(30_000, own=True, leaf=1_000_000), 40, T).tier is dense.Tier.E0         # narrow filter: exact up to n_e0
    assert dense.choose(sizing(10_000, own=True, leaf=25_000), 40, T).tier is dense.Tier.E0
    assert dense.choose(sizing(N + 1, own=True, leaf=5_000_000), 40, T).tier is dense.Tier.H
    assert dense.choose(sizing(30_000, leaf=60_000), 40, T).tier is dense.Tier.E0                      # shared leaf: exact up to n_e0 at any share


def test_a_space_that_failed_its_check_is_never_scanned_without_bound() -> None:
    big = dense.choose(sizing(4 * N + 1, own=True, capped=True), 40, T, bq_ok=False)
    assert big.tier is dense.Tier.H_DEEP and big.flag == "quantization" and big.r == 2 * 4000
    mid = dense.choose(sizing(2 * N, own=True, leaf=2 * N), 40, T, bq_ok=False)
    assert mid.tier is dense.Tier.E0X and mid.flag == "quantization"
    assert dense.choose(sizing(5), 40, T, bq_ok=False).flag is None


def test_the_degraded_path_works_by_groups_when_the_filter_is_narrow() -> None:
    q = dense.Query("a" * 24, 1, 1, 8, "cosine", "[1]", Scope(["c"], [], [], []), 10)
    assert "IN (SELECT m.group_key" in dense.bounded_sql(q, narrow=True) and "group_members" in dense.bounded_sql(q, narrow=True) and "EXISTS (SELECT 1 FROM retrieval.group_members" not in dense.bounded_sql(q, narrow=True)
    assert "EXISTS (SELECT 1 FROM retrieval.group_members" in dense.bounded_sql(q, narrow=False)
    assert "= ANY (SELECT t.point_sk" in dense.exact_sql(q)          # tombstones: one hashed set, not a probe per row


def test_a_degraded_sample_does_not_count_against_the_org(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from app.services.vector_db.pgvector import sampler

    async def exact(*a: object, **kw: object) -> list[tuple[int, str]]:
        return [(i, str(i)) for i in range(20)]

    monkeypatch.setattr(dense, "exact", exact)
    s = sampler.Sampler(object(), Tuning.from_dict({"sampler_rate": 1.0}))
    q = dense.Query("a" * 24, 1, 1, 8, "cosine", "[1]", Scope(), 20)
    asyncio.run(s.measure(sampler.Sample(q, frozenset(), "degraded", "own_leaf", 5)))
    assert s.org_recall("a" * 24) is None
    asyncio.run(s.measure(sampler.Sample(q, frozenset(range(20)), "h", "own_leaf", 5)))
    assert s.org_recall("a" * 24) == (1.0, 1)


def test_a_search_result_says_whether_it_is_complete() -> None:
    from app.services.vector_db.models import SearchResult

    assert SearchResult(id="a", score=1.0).degraded is None
    assert SearchResult(id="a", score=1.0, degraded="admission").degraded == "admission"
    assert SearchResult(id="a", score=1.0, degraded="admission") == SearchResult(id="a", score=1.0)       # a flag is not part of the ranking


def test_tombstones_are_tested_as_one_hashed_set_only_while_that_is_safe() -> None:
    q = dense.Query("a" * 24, 1, 1, 8, "cosine", "[1]", Scope(), 10)
    anti = dataclasses.replace(q, anti=True)
    assert "= ANY (SELECT t.point_sk" in dense.exact_sql(q) and "NOT EXISTS" not in dense.exact_sql(q)
    assert "NOT EXISTS (SELECT 1 FROM retrieval.point_tombstones" in dense.exact_sql(anti) and "= ANY (SELECT t.point_sk" not in dense.index_sql(anti)
    for narrow in (True, False):                                  # the degraded path is bounded whatever the count
        assert "NOT EXISTS (SELECT 1 FROM retrieval.point_tombstones" in dense.bounded_sql(q, narrow=narrow)


def test_the_index_tiers_membership_probe_is_per_row_not_a_hashed_read_of_every_admitted_row() -> None:
    from app.services.vector_db.pgvector import visibility

    s = Scope(["c"], ["g"], [], [])
    assert "OFFSET 0)" in s.probe() and "OFFSET" not in s.candidates()
    assert visibility.PER_ROW_PROBE is True


def test_the_index_tier_always_tests_tombstones_one_row_at_a_time() -> None:
    q = dense.Query("a" * 24, 1, 1, 8, "cosine", "[1]", Scope(), 10)
    for query in (q, dataclasses.replace(q, anti=True)):
        sql = dense.index_sql(query)
        assert "t.point_sk = p.point_sk OFFSET 0)" in sql and "= ANY (SELECT t.point_sk" not in sql


# ---- one statement per search ----------------------------------------------------------------------------------------------------------

def _fused_plan(tier: dense.Tier) -> dense.Plan:
    return dense.Plan(tier, 800, 1000, None, "own_leaf")






async def test_a_rolled_sample_is_queued_without_a_second_throw() -> None:
    from app.services.vector_db.pgvector.sampler import Sample, Sampler

    draws = iter([0.0, 0.9])
    s = Sampler(object(), Tuning.from_dict({"sampler_rate": 0.5}), rng=lambda: next(draws), cores=2)
    q = dense.Query("a" * 24, 1, 1, 8, "cosine", "[1]", Scope(), 10)
    sample = Sample(q, frozenset(), "h", "own_leaf", 1)
    assert s.roll() is True and s.roll() is False
    assert s.offer(sample, rolled=True) is True                                # no draw is taken for a sample that was rolled before
    assert Sampler(object(), Tuning.from_dict({"sampler_rate": 0.0}), cores=2).roll() is False


async def test_queries_of_one_filter_that_miss_together_share_one_measurement() -> None:
    import asyncio

    class _Db:
        runs = 0

        async def run(self, fn: object, **_: object) -> tuple:
            _Db.runs += 1
            await asyncio.sleep(0.01)
            return ("points_o_x", 5_000_000), 12_345, False, 0

    q = dense.Query("o" * 24, 1, 1, 4, "cosine", "[0,0,0,0]", Scope([], ["g"], [], []), 40)
    sizer = dense.Sizer(_Db(), T)
    got = await asyncio.gather(*(sizer.of(q) for _ in range(4)))
    assert _Db.runs == 1 and len({*got}) == 1                       # one count, the same Sizing for every waiter
    assert got[0] == dense.Sizing(12_345, False, True, 5_000_000, 0)
    assert dense.choose(got[0], q.leg, T) == dense.choose(await sizer.of(q), q.leg, T)
    assert _Db.runs == 1 and not sizer._inflight                    # and the later query is a cache hit


# ---- the organisation in every statement, and the statements that are built --------------------------------------------------------------
ORG = "a" * 24


def query(scope: Scope | None = None, metric: str = "cosine") -> dense.Query:
    return dense.Query(ORG, 1, 1, 8, metric, "[1]", scope or Scope(["c"], ["g"], [], ["r"], ["m"]), 10)


def test_every_statement_of_the_dense_path_pins_the_org_the_collection_and_the_space() -> None:
    points = {
        "exact": dense.exact_sql(query()),
        "exact, whole org": dense.exact_sql(query(Scope())),
        "index": dense.index_sql(query()),
        "bounded, narrow": dense.bounded_sql(query(), narrow=True),
        "bounded, by probe": dense.bounded_sql(query(), narrow=False),
        "count": dense.count_sql(query()),
    }
    for name, sql in points.items():
        assert "p.org_id = $1 AND p.collection_id = $2 AND p.space_id = $3" in sql, name
        assert "t.org_id = $1" in sql or "count(*)" in sql, name                       # the tombstone test is the org's own
    from app.services.vector_db.pgvector import lexical

    assert "p.org_id = $1 AND p.point_sk = s.point_sk" in lexical.lexical_sql("")                 # the function takes the org from the unit of work; the join pins it again
    assert "p.org_id = $1" in lexical.lexical_sql(" AND (p.ent_type = ANY($12::text[]))")
    for sql in (dense._TOMBSTONES, dense._CONNECTORS, dense._UNCONNECTED, dense._LEAF, validate._BOUNDS, validate._NEXT):
        assert "org_id = $1" in sql, sql[:60]
    # every table reference carries its own alias-qualified predicate (a substring check would pass with one of several removed)
    assert dense._TOMBSTONES.count("t.org_id = $1") == 1 and dense._LEAF.count("p.org_id = $1") == 1
    assert dense._UNCONNECTED.count("p.org_id = $1") == 1 and dense._UNCONNECTED.count("m.org_id = $1") == 1
    assert dense._CONNECTORS.count("m.org_id = $1 AND m.collection_id = $2") == 2 and dense._CONNECTORS.count("org_id") == 2
    for sql in (validate._BOUNDS, validate._NEXT):
        assert "p.org_id = $1 AND p.collection_id = $2 AND p.space_id = $3" in sql
    assert "m.org_id = $1" in dense.exact_sql(query()) and "m.collection_id = $2" in dense.exact_sql(query())     # the membership probe too
    for sql in (validate._LOAD, validate._SAVE, validate._CLAIM):
        assert "org_id" in sql and "$1" in sql


def test_the_admission_statement_uses_the_registered_lock_class_and_an_unknown_metric_is_refused() -> None:
    assert f"pg_try_advisory_xact_lock({dense.ADMISSION_CLASS}," in dense._ADMIT
    with pytest.raises(PgVectorError, match="metric"):
        dense.exact_sql(query(metric="euclid"))


def _built_statements(source: str) -> dict[str, int]:
    """Statement texts built from parts in ``source``, by the function that builds them: an f-string with values, ``"..." % x``,
    ``"..." + x`` and ``"...".format(x)`` whose constant text holds a SQL keyword."""
    import ast
    import re

    keywords = re.compile(r"\bselect\b|\binsert\s+into\b|\bupdate\s+\S+\s+set\b|\bdelete\s+from\b", re.I)
    tree = ast.parse(source)
    owner: dict[ast.AST, str] = {}
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
            for n in ast.walk(fn):
                owner[n] = fn.name
    found: dict[str, int] = {}
    for n in ast.walk(tree):
        text, built = "", False
        if isinstance(n, ast.JoinedStr):
            built = any(isinstance(v, ast.FormattedValue) for v in n.values)
            text = "".join(v.value for v in n.values if isinstance(v, ast.Constant))
        elif isinstance(n, ast.BinOp) and isinstance(n.op, ast.Mod | ast.Add) and isinstance(n.left, ast.Constant):      # "..." % x, "..." + x
            built = not isinstance(n.right, ast.Constant)
            text = n.left.value if isinstance(n.left.value, str) else ""
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "format" and isinstance(n.func.value, ast.Constant):
            built, text = True, str(n.func.value.value)                                                                    # "...".format(x)
        if built and keywords.search(text):
            found[owner.get(n, "<module>")] = found.get(owner.get(n, "<module>"), 0) + 1
    return found


def test_the_detector_of_built_statements_sees_every_way_of_building_one() -> None:
    assert _built_statements('def f(x):\n    return f"SELECT {x}"') == {"f": 1}
    assert _built_statements('def f(x):\n    return "SELECT %s" % x') == {"f": 1}
    assert _built_statements('def f(x):\n    return "SELECT * FROM t WHERE a = " + x') == {"f": 1}
    assert _built_statements('def f(x):\n    return "SELECT {}".format(x)') == {"f": 1}
    assert _built_statements('def f(x):\n    return "SELECT 1 " + "FROM t"') == {}          # constants joined are not built


def test_the_statements_the_search_builds_from_parts_are_exactly_these() -> None:
    """Every statement text of the search path that is built from parts, by file and function. A statement built anywhere else in these
    modules fails here (the shared SQL guard sees only a statement built where it is passed to ``fetch``)."""
    from pathlib import Path

    root = Path(dense.__file__).parent
    found: dict[tuple[str, str], int] = {}
    for path in sorted(root.glob("*.py")):
        if path.name in ("writes.py", "reads.py"):          # their built statements are pinned by test_pgvector_writes.py
            continue
        for fn, count in _built_statements(path.read_text()).items():
            found[(path.name, fn)] = count
    # the four statements of the dense path, the choice of the counted points, and the fragments they and the filters are made of (membership probes and the payload
    # conditions and the scope filter's condition in its two forms, admitting and deferring, and the range on a ranged column with its
    # payload probe for rows the column predates: fixed text, every column from a constant map, every value a ``$n``)
    assert found == {("dense.py", "exact_sql"): 1, ("dense.py", "index_sql"): 1, ("dense.py", "bounded_sql"): 1, ("dense.py", "count_sql"): 4,
                     ("lexical.py", "lexical_sql"): 1, ("counted.py", "_first_groups"): 1, ("counted.py", "first_points_sql"): 1, ("counted.py", "by_group_sql"): 1, ("counted.py", "counted_sql"): 1, ("scope_filter.py", "predicate"): 2, ("sql_filters.py", "_match"): 3,
                     ("sql_filters.py", "_range"): 1,
                     ("visibility.py", "admitted"): 1, ("visibility.py", "probe"): 1,
                     # the record index writer's statements, each its table's constant name and fixed text
                     ("record_index.py", "<module>"): 8}, found


@pytest.mark.asyncio
async def test_exact_leaves_the_statement_budget_to_the_unit_of_work() -> None:
    """The sampler and the check run under ``timeout_ms`` of the unit of work, which never exceeds the org's own limit; setting
    ``statement_timeout`` again inside could raise it."""
    seen: list[str] = []

    class Tx:
        async def fetchval(self, sql: str, *args: object) -> int:
            seen.append(sql)
            return 1

        async def fetch(self, sql: str, *args: object) -> list:
            seen.append(sql)
            return []

    class Db:
        async def run(self, fn, **opts: object) -> object:
            seen.append(f"timeout_ms={opts['timeout_ms']}")
            return await fn(Tx())

    assert await dense.exact(Db(), query(), timeout_ms=5000, t=T) == []
    assert not any("statement_timeout" in s for s in seen) and "timeout_ms=5000" in seen


@pytest.mark.asyncio
async def test_a_check_stops_taking_samples_after_its_deadline_and_never_sets_the_statement_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    rows = iter(range(1000))

    class Tx:
        async def fetchval(self, sql: str, *args: object) -> int:
            seen.append(sql)
            return 1

        async def fetchrow(self, sql: str, *args: object) -> object:
            seen.append(sql)
            return (1, 100) if "min(" in sql else {"point_sk": next(rows), "v": "[1]"}

        async def fetch(self, sql: str, *args: object) -> list:
            return []

    class Db:
        async def run(self, fn, **opts: object) -> object:
            assert opts["timeout_ms"] == 60_000                      # per statement, and never above the org's limit
            return await fn(Tx())

        def uow(self, **opts: object) -> AbstractAsyncContextManager[Tx]:
            from contextlib import asynccontextmanager

            @asynccontextmanager
            async def one() -> AsyncIterator[Tx]:
                assert opts["timeout_ms"] == 60_000                  # per statement, and never above the org's limit
                yield Tx()

            return one()

    assert await validate.bit_recall(Db(), T, ORG, 1, 1, 8, "cosine", samples=5) is None          # no exact neighbours: no verdict, 5 samples read
    assert sum("check_next" in s for s in seen) == 5 and not any("statement_timeout" in s for s in seen)
    seen.clear()
    monkeypatch.setattr(validate, "CHECK_DEADLINE_S", -1)
    await validate.bit_recall(Db(), T, ORG, 1, 1, 8, "cosine", samples=50)
    assert not any("check_next" in s for s in seen)                                                   # the deadline had passed: no sample started


@pytest.mark.asyncio
async def test_a_check_runs_once_and_its_deadline_starts_before_its_setup(monkeypatch: pytest.MonkeyPatch) -> None:
    """The claim's lease covers one attempt: a conflict ends the check (no re-run of its scans), and time spent on the pool, the slot
    and the bounds counts against the deadline."""
    from contextlib import asynccontextmanager

    from app.core.db import KernelDB, SerializationConflict

    clock = [0.0]
    monkeypatch.setattr(validate, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    seen: list[str] = []

    class Tx:
        def __init__(self, conflict: bool) -> None:
            self.conflict = conflict

        async def fetchval(self, sql: str, *args: object) -> int:
            if self.conflict:
                raise SerializationConflict("could not serialize access")
            return 1

        async def fetchrow(self, sql: str, *args: object) -> object:
            seen.append(sql)
            if "min(" in sql:
                clock[0] += validate.CHECK_DEADLINE_S + 1                      # a slow bounds read
                return (1, 100)
            return {"point_sk": 1, "v": "[1]"}

        async def fetch(self, sql: str, *args: object) -> list:
            return []

    class Db:
        def __init__(self, conflict: bool = False) -> None:
            self.conflict, self.attempts = conflict, 0

        @asynccontextmanager
        async def uow(self, **opts: object) -> AsyncIterator[Tx]:
            assert opts["timeout_ms"] == validate.CHECK_STATEMENT_MS
            self.attempts += 1
            yield Tx(self.conflict)

        async def run(self, fn, **opts: object) -> object:
            return await KernelDB.run(self, fn, **opts)                      # the runtime's own re-run on a conflict

    db = Db(conflict=True)
    with pytest.raises(SerializationConflict):
        await validate.bit_recall(db, T, ORG, 1, 1, 8, "cosine", samples=5)
    assert db.attempts == 1                                                  # not re-run past the claim's lease
    assert await validate.bit_recall(Db(), T, ORG, 1, 1, 8, "cosine", samples=5) is None
    assert not any("check_next" in s for s in seen)                          # the bounds read used up the deadline: no sample started
    assert validate.CHECK_LEASE_S >= validate.CHECK_DEADLINE_S + 4 * validate.CHECK_STATEMENT_MS / 1000      # and the save's statement
    db = Db(conflict=True)
    with pytest.raises(SerializationConflict):
        await validate.save(db, ORG, 1, 0.99, 5)
    assert db.attempts == 1                                                  # the save is one attempt too: inside the lease


@pytest.mark.asyncio
async def test_connector_checks_that_miss_together_share_one_read() -> None:
    import asyncio

    from app.core import org_context

    reads_made: list[int] = []

    class Db:
        async def run(self, fn, **opts: object) -> object:
            reads_made.append(1)
            await asyncio.sleep(0.05)

            class Tx:
                async def fetch(self, sql: str, *a: object) -> list:
                    return [{"member_id": "c1"}]

                async def fetchval(self, sql: str, *a: object) -> bool:
                    return False

            return await fn(Tx())

    sizer = dense.Sizer(Db(), T)
    with org_context.bind(org_context.OrgContext(ORG, None, "service", "t", "-")):
        got = await asyncio.gather(*[sizer.connectors(ORG, 1) for _ in range(8)])
        assert got == [None] * 8 and len(reads_made) == 1                             # the arms apply while the one check runs
        await asyncio.sleep(0.1)
        assert await sizer.connectors(ORG, 1) == frozenset({"c1"})
        assert len(reads_made) == 1                                                   # and the answer is reused for its ttl


@pytest.mark.asyncio
async def test_the_unconnected_points_scan_runs_only_for_a_user_who_reads_every_connector() -> None:
    """The scan of the org's points (22 s at 10 M points, so it always ran out of its budget) ran for every user with a connector arm, though
    only a user who reads every connector can have the arms dropped."""
    import asyncio

    from app.core import org_context

    asked: list[str] = []

    class Db:
        async def run(self, fn, **opts: object) -> object:
            class Tx:
                async def fetch(self, sql: str, *a: object) -> list:
                    asked.append("list")
                    return [{"member_id": "c1"}, {"member_id": "c2"}]

                async def fetchval(self, sql: str, *a: object) -> object:
                    asked.append("scan" if "unconnected" in sql else "budget")
                    return False

            return await fn(Tx())

    for apps, scanned, found in ((["c1"], False, None), (["c1", "c2", "c9"], True, frozenset({"c1", "c2"}))):
        asked.clear()
        sizer = dense.Sizer(Db(), T)
        with org_context.bind(org_context.OrgContext(ORG, None, "service", "t", "-")):
            assert await sizer.connectors(ORG, 1, apps) is None
            await asyncio.wait_for(asyncio.gather(*sizer._connectors_inflight.values()), 10)
            assert ("scan" in asked) is scanned and await sizer.connectors(ORG, 1, apps) == found


class _SlowPoolDb:
    """A unit of work like the kernel's: it first waits ``wait_s`` for a pooled connection, and a caller's ``timeout_ms`` covers that wait
    and the statements together (a wait longer than it is a timeout). The checked org has one connector and no unconnected point."""

    def __init__(self, wait_s: float, *, fail: Exception | None = None) -> None:
        self.wait_s, self.fail, self.runs, self.budgets, self.waited = wait_s, fail, 0, [], 0

    async def run(self, fn, **opts: object) -> object:
        import asyncio

        from app.core.db import DbTimeout

        self.runs += 1
        await asyncio.sleep(self.wait_s)
        self.waited += 1
        timeout_ms = opts.get("timeout_ms")
        if timeout_ms is not None and self.wait_s * 1000 >= timeout_ms:
            raise DbTimeout("the statement ran out of the budget the pool wait used up")
        if self.fail is not None:
            raise self.fail
        budgets = self.budgets

        class Tx:
            async def fetch(self, sql: str, *a: object) -> list:
                return [{"member_id": "c1"}]

            async def fetchval(self, sql: str, *a: object) -> object:
                if "statement_timeout" in sql:
                    budgets.append(a)
                    return None
                return False

        return await fn(Tx())


@pytest.mark.asyncio
async def test_a_search_never_waits_for_the_connector_check_and_a_slow_pool_does_not_make_it_fail() -> None:
    """Under load the wait for a pooled connection used up the check's whole budget, so it failed and the arms stayed on for
    ``connector_fail_ttl_s``. The check now runs beside the searches, and its budget is the statements' own."""
    import asyncio

    from app.core import org_context

    db = _SlowPoolDb(0.3)                                                             # longer than connector_check_ms (150 ms by default)
    sizer = dense.Sizer(db, dataclasses.replace(T, connector_check_ms=150))
    with org_context.bind(org_context.OrgContext(ORG, None, "service", "t", "-")):
        assert done_without_waiting(sizer.connectors(ORG, 1)) is None                 # the search goes on with the arms
        await asyncio.wait_for(asyncio.gather(*sizer._connectors_inflight.values()), 10)
        assert await sizer.connectors(ORG, 1) == frozenset({"c1"})                     # the check finished despite the wait
        assert db.runs == 1 and db.budgets == [(150,)]


@pytest.mark.asyncio
async def test_a_failed_connector_check_keeps_the_arms_and_only_a_statement_timeout_waits_the_long_back_off() -> None:
    import asyncio

    from app.core import org_context
    from app.core.db import ConnectionLost, DbTimeout, PoolTimeout

    t = dataclasses.replace(T, connector_ttl_s=0.0, connector_fail_ttl_s=300.0)
    # a connection the server dropped (a restart, a failover) says nothing about the org's size either: asked again soon, as a busy pool is
    for fail, again in ((PoolTimeout("no pooled connection"), True), (ConnectionLost("connection was closed in the middle of operation", retry_safe=True), True),
                        (DbTimeout("canceling statement due to statement timeout"), False)):
        db = _SlowPoolDb(0.0, fail=fail)
        sizer = dense.Sizer(db, t)
        with org_context.bind(org_context.OrgContext(ORG, None, "service", "t", "-")):
            assert await sizer.connectors(ORG, 1) is None
            await asyncio.wait_for(asyncio.gather(*sizer._connectors_inflight.values()), 10)     # the first check has finished
            assert await sizer.connectors(ORG, 1) is None                              # fails closed: the arms stay on
            # a busy pool or a lost connection is asked again soon (a second check runs); a big org is not (none is scheduled)
            assert bool(sizer._connectors_inflight) is again, fail
            await asyncio.wait_for(asyncio.gather(*sizer._connectors_inflight.values()), 10)
            assert db.runs == (2 if again else 1), fail


# ---- the lexical leg -------------------------------------------------------------------------------------------------------------------
def test_lexical_terms_are_distinct_unsigned_32_bit_ids_with_finite_weights() -> None:
    from app.services.vector_db.models import SparseVector
    from app.services.vector_db.pgvector import lexical

    assert lexical.terms_of(SparseVector([3, 3, 4294967295], [1.0, 2.0, 0.5])) == ([3, 4294967295], [2.0, 0.5])     # a repeated id keeps its last weight
    for bad in (SparseVector([], []), SparseVector([-1], [1.0]), SparseVector([2**32], [1.0]), SparseVector([1], [float("nan")]),
                SparseVector(list(range(lexical.MAX_TERMS + 1)), [1.0] * (lexical.MAX_TERMS + 1))):
        with pytest.raises(ValueError):
            lexical.terms_of(bad)


def test_a_lexical_leg_asks_for_more_rows_only_when_the_extra_conditions_filter_them_afterwards() -> None:
    from app.services.vector_db.models import FieldCondition, FilterExpression
    from app.services.vector_db.pgvector import lexical

    assert lexical.rows_asked(40, Scope(), T) == 40
    extra = Scope(extra=FilterExpression(must=[FieldCondition(key="metadata.entityType", value="x")]))
    assert lexical.rows_asked(40, extra, T) == 40 * T.lexical_overfetch
    assert lexical.rows_asked(900, extra, T) == lexical.MAX_LEG


class _LexTx:
    """A fake transaction behind ``lexical._run``: the function's raw rows (``total`` of them, best first), ``ok`` for the ones the extra
    conditions admit; records the arguments of every statement."""

    def __init__(self, total: int, ok: object) -> None:
        self.total, self.ok, self.calls, self.counted = total, ok, [], []

    async def fetch(self, sql: str, *args: object) -> list[dict]:
        if "lexical_counted" in sql:                                        # which points the words are counted over
            self.counted.append((sql, args))
            return [{"point_sk": i, "groups": 3, "group_key": "g"} for i in range(3)]
        self.calls.append((sql, args))
        asked = args[9]                                                     # $10
        return [{"point_sk": i, "point_id": f"id{i}", "ok": self.ok(i)} for i in range(min(asked, self.total))]


class _LexDb:
    def __init__(self, tx: _LexTx | None = None, raises: Exception | None = None) -> None:
        self.tx, self.raises, self.opts = tx, raises, []

    async def run(self, fn: object, **opts: object) -> object:
        self.opts.append(opts)
        if self.raises:
            raise self.raises
        return await fn(self.tx)


def _extra() -> Scope:
    from app.services.vector_db.models import FieldCondition, FilterExpression

    return Scope(extra=FilterExpression(must=[FieldCondition(key="metadata.entityType", value="x")]))


async def test_the_lexical_statement_gets_the_org_the_collection_the_terms_and_the_overfetched_row_count() -> None:
    from app.services.vector_db.models import SparseVector
    from app.services.vector_db.pgvector import lexical

    tx = _LexTx(1000, lambda i: True)
    rows, degraded = await lexical.search(_LexDb(tx), ORG, 7, 1, SparseVector([4, 5], [1.0, 2.0]), _extra(), 20, T)
    (sql, args), = tx.calls
    assert args[:4] == (ORG, 7, [4, 5], [1.0, 2.0]) and args[9] == 20 * T.lexical_overfetch      # the org, not only the SQL text; the overfetch, not ``leg``
    assert len(rows) == 20 and degraded is None
    tx = _LexTx(1000, lambda i: True)
    await lexical.search(_LexDb(tx), ORG, 7, 1, SparseVector([4], [1.0]), Scope(), 20, T)
    assert tx.calls[0][1][9] == 20                                          # no extra conditions: no overfetch


async def test_words_are_counted_over_the_points_the_request_admits_and_over_the_organisation_only_when_it_admits_all() -> None:
    from app.services.vector_db.filters import ScopeFilter
    from app.services.vector_db.models import SparseVector
    from app.services.vector_db.pgvector import lexical

    async def asked(scope: Scope, own: Scope | None = None) -> tuple[object, list]:
        tx = _LexTx(5, lambda i: True)
        await lexical.search(_LexDb(tx), ORG, 7, 4, SparseVector([4], [1.0]), scope, 20, T, asked=own)
        return tx.calls[0][1][10], tx.counted

    assert await asked(Scope()) == (None, [])
    assert (await asked(Scope(must_vrids=["r1"])))[0] == (await asked(_extra()))[0] == (await asked(Scope(["c1"], [], [], [])))[0] == [0, 1, 2]
    # a reader of every connector is searched without the arms, and counted with them
    over, ((_, args),) = await asked(Scope(), Scope(["c1"], [], [], []))
    assert over == [0, 1, 2] and args[:3] == (ORG, 7, 4) and args[4] == ["c1"]
    # a deferring filter searches points no stamp decides, and counts only the ones a stamp admits
    deferring = ScopeFilter(current=frozenset({"c1"}), version=5, generation=3, defer=True)
    over, ((sql, _),) = await asked(Scope(scope_filter=deferring))
    assert over == [0, 1, 2] and "COALESCE((SELECT" not in sql
    assert await asked(Scope(scope_filter=dataclasses.replace(deferring, generation=-2))) == ([], [])


async def test_the_statements_of_a_keyword_search_share_one_time_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """PostgreSQL's own limit starts again at every statement; each gets what the ones before it left."""
    from app.services.vector_db.models import SparseVector
    from app.services.vector_db.pgvector import lexical
    from app.utils import store_deadline

    clock, left = [100.0], []
    monkeypatch.setattr(store_deadline.time, "monotonic", lambda: clock[0])

    class Tx(_LexTx):
        async def fetch(self, sql: str, *args: object) -> list[dict]:
            left.append(store_deadline.store_timeout(None))
            clock[0] += 0.3
            return await super().fetch(sql, *args)

    await lexical.search(_LexDb(Tx(5, lambda i: True)), ORG, 7, 1, SparseVector([4], [1.0]), Scope(["c1"], [], [], []), 20, T)
    assert len(left) >= 2 and left == pytest.approx([T.h_timeout_ms(20) / 1000 - 0.3 * i for i in range(len(left))])
    assert store_deadline.store_timeout(None) is None


async def test_the_points_to_count_over_are_looked_for_in_more_groups_only_when_the_conditions_dropped_too_many() -> None:
    from app.services.vector_db.pgvector import counted

    class Tx:
        def __init__(self, *answers: tuple[int, int]) -> None:
            self.answers, self.groups = list(answers), []

        async def fetch(self, _: str, *args: object) -> list[dict]:
            self.groups.append(args[10])
            points, groups = self.answers.pop(0)
            return [{"point_sk": i, "groups": groups} for i in range(points)]

    scope = Scope(["c1"], [], [], [])
    first, second, every = counted.GROUPS
    for answers, read in (([(counted.MAX_POINTS, first)], [first]), ([(7, 7)], [first]), ([(7, first), (counted.MAX_POINTS, second)], [first, second]),
                          ([(7, first), (9, second), (12, 40_000)], [first, second, every]), ([(0, 0), (0, 0), (0, 0)], [first, second, every])):
        tx = Tx(*answers)
        assert len(await counted.points(tx, ORG, 7, 1, scope)) == answers[-1][0] and tx.groups == read


async def test_a_condition_on_point_columns_asks_group_by_group_only_when_long_records_filled_the_first_answer() -> None:
    from app.services.vector_db.pgvector import counted

    class Tx:
        def __init__(self, groups: list[str]) -> None:
            self.first, self.asked = [{"point_sk": i, "group_key": g} for i, g in enumerate(groups)], []

        async def fetch(self, sql: str, *_: object) -> list[dict]:
            self.asked.append("by_group" in sql)
            return [{"point_sk": -1}] if self.asked[-1] else self.first

    async def ask(groups: list[str]) -> tuple[list[int], list[bool]]:
        tx = Tx(groups)
        return await counted.points(tx, ORG, 7, 1, _extra()), tx.asked

    assert await ask([]) == ([], [False])
    assert await ask(["a"] * 20 + ["b"]) == ([*range(16), 20], [False])                                    # every point was seen
    many = [f"g{i // 16}" for i in range(counted.MAX_POINTS)]
    assert await ask(many) == (list(range(counted.MAX_POINTS)), [False])
    assert await ask(["a"] * 17 + many[17:]) == ([-1], [False, True])


async def test_a_selective_condition_pages_further_into_the_function_rows_and_says_so_when_the_bound_is_reached() -> None:
    from app.services.vector_db.models import SparseVector
    from app.services.vector_db.pgvector import lexical

    sparse = SparseVector([4], [1.0])
    tx = _LexTx(5000, lambda i: i in (300, 301, 302))                          # the matches are far down the function's order
    rows, degraded = await lexical.search(_LexDb(tx), ORG, 7, 1, sparse, _extra(), 3, T)
    assert [r[0] for r in rows] == [300, 301, 302] and degraded is None
    assert [c[1][9] for c in tx.calls] == [12, 48, 192, 768]                  # four times as many each time, until 3 are kept
    tx = _LexTx(5000, lambda i: i in (300, 301, 302))
    rows, degraded = await lexical.search(_LexDb(tx), ORG, 7, 1, sparse, _extra(), 10, T)
    assert [r[0] for r in rows] == [300, 301, 302] and degraded == "partial"  # fewer than wanted, and the function had more past the bound
    tx = _LexTx(5000, lambda i: i in (3000, 3001))                             # beyond the bound
    rows, degraded = await lexical.search(_LexDb(tx), ORG, 7, 1, sparse, _extra(), 10, T)
    assert rows == [] and degraded == "partial" and tx.calls[-1][1][9] == lexical.MAX_LEG
    tx = _LexTx(50, lambda i: i == 7)                                          # the function has nothing more: complete, not partial
    rows, degraded = await lexical.search(_LexDb(tx), ORG, 7, 1, sparse, _extra(), 10, T)
    assert [r[0] for r in rows] == [7] and degraded is None
    tx = _LexTx(5000, lambda i: True)                                          # enough kept in the first statement: one statement
    rows, degraded = await lexical.search(_LexDb(tx), ORG, 7, 1, sparse, _extra(), 10, T)
    assert len(rows) == 10 and len(tx.calls) == 1


@pytest.mark.parametrize(("error", "reason"), [("DbTimeout", "timeout"), ("PoolTimeout", "timeout"), ("DbError", "error")])
async def test_a_lexical_leg_that_fails_answers_nothing_and_says_why(error: str, reason: str, caplog: pytest.LogCaptureFixture) -> None:
    import logging

    from app.core.db import errors
    from app.services.vector_db.models import SparseVector
    from app.services.vector_db.pgvector import lexical

    exc = getattr(errors, error)("down")
    caplog.set_level(logging.WARNING)
    rows, degraded = await lexical.search(_LexDb(raises=exc), ORG, 7, 1, SparseVector([4], [1.0]), Scope(), 20, T)
    assert rows == [] and degraded == reason
    assert any(r.levelno >= (logging.ERROR if reason == "error" else logging.WARNING) for r in caplog.records)


async def test_a_lexical_leg_that_cannot_reach_the_database_fails_the_search_without_an_error_line(caplog: pytest.LogCaptureFixture) -> None:
    from app.services.vector_db.models import SparseVector
    from app.services.vector_db.pgvector import lexical

    lost = ConnectionLost("cannot connect", retry_safe=True)
    caplog.set_level(logging.WARNING)
    with pytest.raises(ConnectionLost) as raised:
        await lexical.search(_LexDb(raises=lost), ORG, 7, 1, SparseVector([4], [1.0]), Scope(), 20, T)
    assert raised.value is lost and not caplog.records      # the search retry answers it as unavailable; no traceback here


class _ScriptedDb:
    """``run`` raises the next scripted error: the sizing read first, then the bounded degraded read."""

    def __init__(self, *errors: Exception) -> None:
        self.errors = list(errors)

    async def run(self, fn: object, **_: object) -> object:
        raise self.errors.pop(0)


async def test_the_wait_for_a_connection_is_not_charged_to_a_legs_statement_budget() -> None:
    """Charged to it, a busy process sent most legs to the degraded path, which needs a connection too."""
    from app.core import org_context
    from app.services.vector_db.models import SparseVector
    from app.services.vector_db.pgvector import lexical
    from app.services.vector_db.pgvector.tuning import POOL_WAIT_MS

    asked: list[tuple[object, object]] = []

    class Db:
        async def run(self, fn: object, **opts: object) -> object:
            asked.append((opts["timeout_ms"], opts["pool_wait_ms"]))
            raise PoolTimeout("busy")

    with org_context.bind(org_context.OrgContext(ORG, None, "service", "t", "-")):
        await dense.search(Db(), dense.Sizer(Db(), T), query(), T)
        await lexical.search(Db(), ORG, 7, 1, SparseVector([4], [1.0]), Scope(), 20, T)
    assert asked == [(T.e0_timeout_ms * 3, POOL_WAIT_MS), (T.degraded_timeout_ms, POOL_WAIT_MS), (T.h_timeout_ms(20), POOL_WAIT_MS)]


def _lost() -> ConnectionLost:
    return ConnectionLost("cannot connect", retry_safe=True)


@pytest.mark.parametrize("first", [None, PoolTimeout("busy")], ids=["sizing-read", "degraded-read"])
async def test_a_dense_leg_that_cannot_reach_the_database_fails_instead_of_answering_an_empty_degraded_leg(first) -> None:
    db = _ScriptedDb(*([first] if first else []), _lost())
    with pytest.raises(ConnectionLost):
        await dense.search(db, dense.Sizer(db, T), query(), T)


async def test_a_dense_leg_that_hits_another_database_failure_still_answers_an_empty_overload_leg() -> None:
    db = _ScriptedDb(PoolTimeout("busy"), DbError("no slot"))
    leg, _ = await dense.search(db, dense.Sizer(db, T), query(), T)
    assert leg.rows == [] and leg.degraded == "overload"


def _rows(n: int) -> list[tuple[int, str]]:
    return [(i, f"p{i}") for i in range(n)]


async def test_a_count_that_runs_out_of_its_budget_is_remembered_as_too_many_and_the_index_serves_the_filter() -> None:
    """At 10M points a broad filter's count never fit its budget: every query spent it again, then took the degraded path, and
    under load that path failed too and the search answered nothing."""
    q = query()
    db = _AnswersDb(DbTimeout("canceling statement due to statement timeout"), _rows(q.leg), _rows(q.leg))
    sizer = dense.Sizer(db, T)
    for _ in range(2):
        leg, sz = await dense.search(db, sizer, q, T)
        assert leg.degraded is None and leg.plan.tier is dense.Tier.H and leg.rows == _rows(q.leg)
        assert sz.assumed and sz.capped and sz.tombstones > T.tombstone_hash_max      # tombstones unread: the anti-join, safe at any count
    assert db.answers == []                                                           # one count for both queries


async def test_a_short_index_answer_after_an_assumed_count_is_read_exactly_by_groups(monkeypatch: pytest.MonkeyPatch) -> None:
    narrow: list[bool] = []
    real = dense._bounded

    async def spy(tx, q, t, *, narrow: bool) -> list:
        narrow_seen.append(narrow)
        return await real(tx, q, t, narrow=narrow)

    narrow_seen = narrow
    monkeypatch.setattr(dense, "_bounded", spy)

    class _Tx:
        async def fetch(self, sql: str, *a: object) -> list:
            return [{"point_sk": i, "point_id": f"p{i}"} for i in range(5)]

    class _Db(_AnswersDb):
        async def run(self, fn: object, **_: object) -> object:
            answer = self.answers.pop(0)
            if answer is _Tx:
                return await fn(_Tx())                                                # the exact path runs its own statement
            if isinstance(answer, Exception):
                raise answer
            return answer

    db = _Db(DbTimeout("statement timeout"), _rows(2), _Tx)                           # the count, the index tier, the exact path
    leg, _ = await dense.search(db, dense.Sizer(db, T), query(), T)
    assert leg.rows == _rows(5) and leg.degraded == "sizing"                          # flagged: the size was never counted
    assert db.answers == [] and narrow == [True]                                      # by groups: only the few candidates are read


async def test_a_short_index_answer_is_kept_when_the_exact_read_cannot_run() -> None:
    """The exact read after a short index answer ran out of time: the leg answered nothing, though the index had found rows."""
    db = _AnswersDb(DbTimeout("statement timeout"), _rows(2), PoolTimeout("no connection"))
    leg, _ = await dense.search(db, dense.Sizer(db, T), query(), T)
    assert leg.rows == _rows(2) and leg.degraded == "overload"
    db = _AnswersDb(DbTimeout("statement timeout"), _rows(2), _lost())
    with pytest.raises(ConnectionLost):
        await dense.search(db, dense.Sizer(db, T), query(), T)


async def test_an_assumed_count_is_reused_for_its_ttl_even_when_the_leaf_it_keeps_is_older(monkeypatch: pytest.MonkeyPatch) -> None:
    """A leaf read earlier and expired since kept its old deadline, so every query of the minute ran the count again."""
    clock = [1000.0]
    monkeypatch.setattr(dense.time, "monotonic", lambda: clock[0])
    q = query()
    db = _AnswersDb((("points_o_x", 5_000_000), 10, False, 0), _rows(q.leg))         # first: counted, ten candidates
    sizer = dense.Sizer(db, T)
    await dense.search(db, sizer, q, T)
    clock[0] += T.leaf_ttl_s + 1                                                      # leaf and count expired
    db.answers = [DbTimeout("statement timeout"), _rows(q.leg), _rows(q.leg)]          # the count runs out of time once
    for _ in range(2):
        leg, sz = await dense.search(db, sizer, q, T)
        assert sz.assumed and sz.own_leaf and sz.leaf_rows == 5_000_000               # the leaf keeps what was known
    assert db.answers == []                                                           # the second query reused the assumed count


@pytest.mark.parametrize("busy", [PoolTimeout("no connection"), DbError("other")], ids=["pool", "error"])
async def test_a_count_that_could_not_run_is_not_remembered(busy) -> None:
    db = _AnswersDb(busy, _rows(3), busy, _rows(3))
    sizer = dense.Sizer(db, T)
    for _ in range(2):
        leg, _ = await dense.search(db, sizer, query(), T)
        assert leg.degraded == "sizing"
    assert db.answers == []                                                           # asked again: a busy pool says nothing about the filter


async def test_a_pgvector_search_that_cannot_reach_the_database_ends_unavailable_after_one_retry() -> None:
    from unittest.mock import AsyncMock, MagicMock, patch

    from app.services.vector_db.models import SearchFailureKind
    from app.services.vector_db.pgvector.errors import classify_pg_search_error
    from app.services.vector_db.search_retry import (
        VectorSearchUnavailableError,
        query_nearest_points_with_retry,
    )

    service = MagicMock()
    service.query_nearest_points = AsyncMock(side_effect=[_lost(), _lost()])
    service.transient_search_error = classify_pg_search_error
    service.get_service_name = MagicMock(return_value="pgvector-f58f")
    with patch("app.utils.retry.asyncio.sleep", new_callable=AsyncMock), pytest.raises(VectorSearchUnavailableError) as raised:
        await query_nearest_points_with_retry(service, "records", ["req"], logger=logging.getLogger("t"))
    assert raised.value.kind is SearchFailureKind.UNAVAILABLE and service.query_nearest_points.await_count == 2


@pytest.mark.parametrize(("lost", "attempts", "recovers"), [
    pytest.param(TooManyConnections(), 1, False, id="53300-full-server"),
    pytest.param(ConnectionLost("connection lost", retry_safe=False), 2, True, id="loss-after-a-statement"),
])
async def test_a_full_server_gets_one_search_attempt_and_any_other_connection_loss_two(lost, attempts, recovers) -> None:
    from unittest.mock import AsyncMock, MagicMock, patch

    from app.services.vector_db.models import SearchFailureKind
    from app.services.vector_db.pgvector.errors import classify_pg_search_error
    from app.services.vector_db.search_retry import (
        VectorSearchUnavailableError,
        query_nearest_points_with_retry,
    )

    results = [[MagicMock()]]
    service = MagicMock()
    service.query_nearest_points = AsyncMock(side_effect=[lost, results])
    service.transient_search_error = classify_pg_search_error
    service.get_service_name = MagicMock(return_value="pgvector-f58f-full")
    with patch("app.utils.retry.asyncio.sleep", new_callable=AsyncMock):
        if recovers:      # a read search is safe to run again, whatever retry_safe said about the unit
            assert await query_nearest_points_with_retry(service, "records", ["req"], logger=logging.getLogger("t")) is results
        else:             # unavailable, as the plan says, but no second attempt on a server with no slot left
            with pytest.raises(VectorSearchUnavailableError) as raised:
                await query_nearest_points_with_retry(service, "records", ["req"], logger=logging.getLogger("t"))
            assert raised.value.kind is SearchFailureKind.UNAVAILABLE and raised.value.__cause__ is lost
    assert service.query_nearest_points.await_count == attempts


def test_a_weight_that_does_not_fit_a_32_bit_float_is_refused() -> None:
    from app.services.vector_db.models import SparseVector
    from app.services.vector_db.pgvector import lexical

    with pytest.raises(ValueError, match="32-bit"):
        lexical.terms_of(SparseVector([1], [1e39]))
    assert lexical.terms_of(SparseVector([1], [3.0e38]))[1] == [3.0e38]


async def test_a_lexical_leg_for_a_filter_that_trusts_nothing_asks_nothing_and_is_complete() -> None:
    from app.services.vector_db.filters import ScopeFilter
    from app.services.vector_db.models import SparseVector
    from app.services.vector_db.pgvector import lexical

    for flt in (ScopeFilter(current=frozenset({"c1"}), version=5, generation=-2), ScopeFilter(current=frozenset(), version=5, generation=3)):
        tx = _LexTx(5000, lambda i: False)                     # what "AND false" would answer: many rows, none admitted
        db = _LexDb(tx)
        rows, degraded = await lexical.search(db, ORG, 7, 1, SparseVector([4], [1.0]), Scope(scope_filter=flt), 20, T)
        assert (rows, degraded, tx.calls, db.opts) == ([], None, [], [])
    live = ScopeFilter(current=frozenset({"c1"}), version=5, generation=3)                 # a filter that can trust something still asks
    tx = _LexTx(5000, lambda i: False)
    rows, degraded = await lexical.search(_LexDb(tx), ORG, 7, 1, SparseVector([4], [1.0]), Scope(scope_filter=live), 20, T)
    assert tx.calls and degraded == "partial"


# ---- leg latency by tier ------------------------------------------------------------------------------------------------------------------
class _AnswersDb:
    """``run`` answers the scripted values in order (an exception is raised): the sizing read, then the leg's read."""

    def __init__(self, *answers: object) -> None:
        self.answers = list(answers)

    async def run(self, fn: object, **_: object) -> object:
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture
def leg_seconds(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], float]:
    from app.plugins.telemetry.backend import PrometheusBackend
    from app.plugins.telemetry.modules import pgvector_search_metrics

    backend = PrometheusBackend()
    monkeypatch.setattr(pgvector_search_metrics, "LEG_SECONDS", backend.histogram("t_leg_seconds", "t", ["tier", "leg_band"], (0.1, 1.0)))

    def count(tier: str) -> float:
        line = f't_leg_seconds_count{{leg_band="40",tier="{tier}"}} '
        return next((float(x.split()[-1]) for x in backend.serialize().splitlines() if x.startswith(line)), 0.0)

    return count


async def test_a_dense_leg_is_timed_under_the_tier_that_answered_it(leg_seconds) -> None:
    db = _AnswersDb((None, 10, False, 0), [(1, "p1")])          # ten candidates: the exact tier
    leg, _ = await dense.search(db, dense.Sizer(db, T), query(), T)
    assert leg.plan.tier is dense.Tier.E0 and leg.rows == [(1, "p1")]
    assert (leg_seconds("e0"), leg_seconds("degraded")) == (1, 0)


@pytest.mark.parametrize("answers", [
    pytest.param((DbError("sizing"), []), id="sizing-failed"),
    pytest.param(((None, 10, False, 0), DbTimeout("busy"), []), id="tier-timed-out"),
    pytest.param(((None, 10, False, 0), DbTimeout("busy"), DbError("no slot")), id="overload"),
])
async def test_a_degraded_dense_leg_is_timed_as_degraded_not_under_its_tier(leg_seconds, answers) -> None:
    db = _AnswersDb(*answers)
    leg, _ = await dense.search(db, dense.Sizer(db, T), query(), T)
    assert leg.degraded in ("sizing", "timeout", "overload")
    assert (leg_seconds("degraded"), leg_seconds("e0")) == (1, 0)


async def test_a_lexical_leg_is_timed_whether_it_answers_or_runs_out_of_time(leg_seconds) -> None:
    from app.services.vector_db.models import SparseVector
    from app.services.vector_db.pgvector import lexical

    await lexical.search(_LexDb(_LexTx(5, lambda i: True)), ORG, 7, 1, SparseVector([4], [1.0]), Scope(), 20, T)
    await lexical.search(_LexDb(raises=DbTimeout("busy")), ORG, 7, 1, SparseVector([4], [1.0]), Scope(), 20, T)
    nothing = dataclasses.replace(Scope(), scope_filter=SimpleNamespace(matches_nothing=True))
    db = _LexDb(raises=AssertionError("a scope that matches nothing asks the database nothing"))
    assert await lexical.search(db, ORG, 7, 1, SparseVector([4], [1.0]), nothing, 20, T) == ([], None)
    with pytest.raises(ConnectionLost):
        await lexical.search(_LexDb(raises=_lost()), ORG, 7, 1, SparseVector([4], [1.0]), Scope(), 20, T)
    assert leg_seconds("lexical") == 4 and db.opts == []


class _SettingsTx:
    """Records each statement of a unit of work, in order."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, tuple[object, ...]]] = []

    async def fetchval(self, sql: str, *args: object) -> None:
        self.sent.append((sql, args))

    async def fetch(self, sql: str, *args: object) -> list:
        self.sent.append((sql, args))
        return []


@pytest.mark.parametrize("tier", [dense.Tier.H, dense.Tier.H_DEEP])
async def test_every_vector_index_statement_sets_its_own_hnsw_scan_settings_first(tier) -> None:
    # The server's defaults differ between pgvector versions (1.0 turned iterative scans on for HNSW), so each setting an HNSW scan
    # reads is set for the statement's own transaction, before it: the answer is the same on every version.
    tx, r = _SettingsTx(), 600
    q = dense.Query("a" * 24, 1, 1, 8, "cosine", "[1]", Scope(), 10)
    await dense._run(tx, q, dense.Plan(tier, r, 1_000, None, "own_leaf"), T)
    (settings, args), (statement, _) = tx.sent
    assert "pipeshub:pgvector.dense_index" in statement
    sent = {name: args[int(v[1:]) - 1] if v.startswith("$") else v.strip("'")
            for name, v in re.findall(r"set_config\('([\w.]+)', (\$\d+|'[^']*'), true\)", settings)}
    assert settings.count("set_config(") == len(sent)                    # every one local to the transaction
    mb, mult = T.scan_memory()
    assert sent == {"hnsw.ef_search": str(min(r, T.ef_cap)), "hnsw.iterative_scan": "relaxed_order", "hnsw.max_scan_tuples": str(max(200_000, 2 * r)),
                    "hnsw.scan_mem_multiplier": str(mult), "work_mem": f"{mb}MB"}


def test_the_exact_statements_never_take_the_vector_index() -> None:
    # Only the index tier reads the HNSW index (with its settings above); the exact and degraded paths order by a distance the index
    # cannot serve, so what the server's defaults say about index scans never reaches them.
    q = dense.Query("a" * 24, 1, 1, 8, "cosine", "[1]", Scope(["c"], [], [], []), 10)
    for sql in (dense.exact_sql(q), dense.bounded_sql(q, narrow=True), dense.bounded_sql(q, narrow=False)):
        assert re.search(r"ORDER BY \([^)]*OPERATOR\(ext\.<=>\)[^)]*\) \+ 0", sql), sql
