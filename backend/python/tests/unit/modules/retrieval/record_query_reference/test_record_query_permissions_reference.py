"""The record query against a reference that shares no code with it, for three
askers on a world with grants (``docs/record-query.md``, Permissions).

- Reference: random condition trees over seeded worlds; each tree runs as an
  admin, a restricted asker and an asker with no access, and the whole answer
  (total, matched ids, groups) must equal the reference's.
- Hidden twin: for the restricted asker, the world and the world without the
  records they cannot read give the same answer.
- Canary and ledger: a sentinel in every field of a hidden record never reaches
  the answer or a log line, and no record fact is read for an id the access
  check did not admit.
- Faults: a failed grants read, access check, scan or row read raises; no total.
- Counters: grants reads, access-check calls, ids per call, facts read for
  unadmitted ids and store calls stay within the stored budgets.

A counterexample is a found bug: it fails the build, and its seed is kept in
``SAVED_SEEDS`` or ``SAVED_HIERARCHY_SEEDS`` for ever once fixed.
"""

from __future__ import annotations

import json
import logging
import math
import random
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from app.agents.actions.knowledge_graph.ops.record_query import render as engine_render
from app.modules.retrieval.record_query import engine
from app.modules.retrieval.record_query.model import RecordQuery
from tests.support.log_capture import assert_not_logged
from tests.unit.modules.retrieval.record_query_reference import world as w
from tests.unit.modules.retrieval.record_query_reference.memory_store import (
    GrantsProvider,
    context,
)

PR_CASES = 200
TOP = 20  # groups shown, the most a query may ask for
SAVED_SEEDS: tuple[int, ...] = ()
# Parents asked for together of which one lies below another: too rare for the first cases to hold any.
SAVED_HIERARCHY_SEEDS: tuple[int, ...] = (397, 1084, 2530, 3345)
BUDGETS = json.loads((Path(__file__).parent / "budgets.json").read_text())


def _query(tree: dict[str, Any], hierarchy: dict[str, Any] | None = None, group_by: str = "status") -> RecordQuery:
    return RecordQuery.model_validate({"where": [tree, *([hierarchy] if hierarchy else [])],
                                       "group_by": {"field": group_by}, "limit": 50, "top": TOP})


async def _run(
    records: list[w.Record], tree: dict[str, Any], asker: str, *, hierarchy: dict[str, Any] | None = None,
    group_by: str = "status", engine_kw: dict[str, Any] | None = None, **kw: Any,  # noqa: ANN401
) -> tuple[Any, GrantsProvider]:
    provider = GrantsProvider(records, **kw)
    result = await engine.run_record_query(provider, context(asker), _query(tree, hierarchy, group_by),
                                           people_and_companies=True, **(engine_kw or {}))
    return result, provider


def _case(seed: int) -> tuple[list[w.Record], dict[str, Any]]:
    return w.generate(seed), w.random_tree(random.Random(seed * 7919 + 1))


def _hierarchy_case(seed: int) -> tuple[list[w.Record], dict[str, Any], dict[str, Any] | None, str]:
    """A case with a top-level hierarchy condition on some seeds, grouped by parent on every other seed."""
    records, tree = _case(seed)
    rng = random.Random(seed * 104_729 + 3)
    return records, tree, w.random_hierarchy(rng, records), "parent" if seed % 2 else "status"


def _parts(result: Any) -> int:  # noqa: ANN401
    return sum(g.count for g in [*result.groups, *result.unassigned, *([result.other] if result.other else [])])


def _answer(result: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"total": result.total, "approximate": result.approximate, "ids": result.matched_ids,
            "groups": sorted((g.key, g.label, g.count) for g in result.groups),
            "unassigned": [(g.label, g.count) for g in result.unassigned],
            "other": result.other.count if result.other else None, "not_exact": result.not_exact,
            "stopped_before_any": result.stopped_before_any, "unknown": result.unknown,
            "lacking": result.lacking, "notes": result.notes,
            "rows": sorted(str(r.get("record_id") or r.get("_key")) for r in result.rows)}


@pytest.mark.parametrize("seed", [*range(PR_CASES), *SAVED_SEEDS])
async def test_every_asker_gets_the_reference_answer_and_nothing_unadmitted_is_read(seed: int) -> None:
    records, tree = _case(seed)
    for asker in w.ASKERS:
        want = w.expected(records, tree, asker)
        result, provider = await _run(records, tree, asker)
        assert (result.total, result.matched_ids, result.approximate) == (want.total, want.ids, False), (asker, tree)
        assert {g.key: g.count for g in result.groups} == want.by_status, (asker, tree)
        assert set(provider.counters.facts_read) <= w.readable_ids(records, asker), asker


@pytest.mark.parametrize("seed", [*range(PR_CASES), *SAVED_HIERARCHY_SEEDS])
async def test_hierarchy_conditions_and_grouping_by_parent_get_the_reference_answer(seed: int) -> None:
    records, tree, hierarchy, group_by = _hierarchy_case(seed)
    for asker in w.ASKERS:
        want = w.expected(records, tree, asker, hierarchy)
        result, provider = await _run(records, tree, asker, hierarchy=hierarchy, group_by=group_by)
        case = (asker, tree, hierarchy, group_by)
        assert (result.total, result.matched_ids, result.approximate) == (want.total, want.ids, False), case
        assert bool(result.not_exact) is want.unconfirmed_zero, case
        if group_by == "parent":
            parents = {k: n for k, n in want.by_parent.items() if k}
            shown = {g.key: g.count for g in result.groups}
            assert len(shown) == min(TOP, len(parents)) and all(parents.get(k) == n for k, n in shown.items()), case
            # The groups shown are a top: none left out holds more records than one shown.
            assert max((n for k, n in parents.items() if k not in shown), default=0) <= min(shown.values(), default=0)
            assert sum(g.count for g in result.unassigned) == want.by_parent.get(None, 0), case
            assert _parts(result) == result.total, case
        assert set(provider.counters.facts_read) <= w.readable_ids(records, asker), asker


@pytest.mark.parametrize("seed", range(0, PR_CASES, 4))
async def test_the_restricted_answer_is_the_same_without_the_records_it_cannot_read(seed: int) -> None:
    records, tree, hierarchy, group_by = _hierarchy_case(seed)
    full, _ = await _run(records, tree, w.RESTRICTED, hierarchy=hierarchy, group_by=group_by)
    twin, _ = await _run(w.without_unreadable(records, w.RESTRICTED), tree, w.RESTRICTED, hierarchy=hierarchy,
                         group_by=group_by)
    assert _answer(full) == _answer(twin), (tree, hierarchy, group_by)


@pytest.mark.parametrize("seed", range(0, PR_CASES, 4))
async def test_a_hidden_record_leaves_no_trace_in_the_answer_or_the_logs(
    seed: int, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    for asker in (w.RESTRICTED, w.NO_ACCESS):
        records, _ = _case(seed)
        # Every hidden record matches, so a leak cannot hide behind a condition that drops it.
        tree = {"any_of": [{"field": "points", "missing": True}, {"field": "points", "missing": False}]}
        canaried = w.with_canaries(records, asker)
        for group_by in ("status", "parent"):
            result, _ = await _run(canaried, tree, asker, group_by=group_by)
            text = engine_render(_query(tree, group_by=group_by), result)
            assert w.SENTINEL not in result.model_dump_json() + repr(result.matched_ids) + text
    # Every record's message, fields and stack text: a value logged as a structured field is not in caplog.text.
    assert_not_logged(caplog.records, w.SENTINEL)


@pytest.mark.parametrize("step", ["grants", "check", "scan", "rows"])
async def test_a_failed_read_or_check_raises_and_gives_no_total(step: str) -> None:
    records, _ = _case(1)
    tree = {"field": "points", "missing": False}
    with pytest.raises(Exception) as caught:
        await _run(records, tree, w.RESTRICTED, fail=step)
    assert "total" not in str(caught.value).lower()


def _counters(provider: GrantsProvider, records: list[w.Record], asker: str) -> dict[str, int]:
    c = provider.counters
    return {"grants_reads": c.grants_reads, "admission_calls": c.admission_calls,
            "max_ids_per_admission": max(c.ids_per_admission, default=0), "scans": c.scans,
            "row_reads": c.row_reads,
            "facts_read_unadmitted": len(set(c.facts_read) - w.readable_ids(records, asker))}


@pytest.mark.parametrize("asker", w.ASKERS)
async def test_store_and_access_counters_stay_within_budget(asker: str) -> None:
    budget = BUDGETS[asker]
    records = w.generate(seed=budget["seed"], size=budget["records"])
    tree = {"field": "points", "missing": False}
    _, provider = await _run(records, tree, asker)
    got = _counters(provider, records, asker)
    # One grants read per request; admission in windows, never one call per candidate.
    assert got["grants_reads"] <= 1 and got["facts_read_unadmitted"] == 0
    candidates = sum(r.app in context(asker).app_ids for r in records)
    assert got["admission_calls"] <= math.ceil(candidates / engine.WINDOW)
    assert {k: v for k, v in got.items() if v > budget["counters"][k]} == {}, got


def test_the_generated_worlds_exercise_every_asker_and_grant_path() -> None:
    seen: Counter[str] = Counter()
    for seed in range(PR_CASES):
        for r in w.generate(seed):
            for asker in w.ASKERS:
                seen[f"{asker}:{w.readable(r, asker)}"] += 1
            seen["break" if not r.inherits else "inherits"] += 1
            seen["direct" if r.direct else "no-direct"] += 1
            seen[r.container] += 1
    assert all(seen[k] for k in (f"{w.ADMIN}:True", f"{w.RESTRICTED}:True", f"{w.RESTRICTED}:False",
                                 f"{w.NO_ACCESS}:False", "break", "direct", "c-under-hidden", "c-app"))
    assert seen[f"{w.NO_ACCESS}:True"] == 0
