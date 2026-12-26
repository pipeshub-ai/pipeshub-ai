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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from app.agents.actions.knowledge_graph.ops.record_query import render as engine_render
from app.modules.retrieval.entity_permissions import EntityAccessContext
from app.modules.retrieval.record_query import engine
from app.modules.retrieval.record_query.model import RecordQuery
from app.services.graph_db.common.record_query_rows import (
    CandidateKey,
    RecordCandidates,
    WalkEdge,
    bounded_walk,
)
from app.services.graph_db.interface.graph_db_provider import AccessCheck
from tests.support.log_capture import assert_not_logged
from tests.unit.modules.retrieval.record_query_reference import world as w

PR_CASES = 200
TOP = 20  # groups shown, the most a query may ask for
SAVED_SEEDS: tuple[int, ...] = ()
# Parents asked for together of which one lies below another: too rare for the first cases to hold any.
SAVED_HIERARCHY_SEEDS: tuple[int, ...] = (397, 1084, 2530, 3345)
BUDGETS = json.loads((Path(__file__).parent / "budgets.json").read_text())


@dataclass
class Counters:
    grants_reads: int = 0
    admission_calls: int = 0
    ids_per_admission: list[int] = field(default_factory=list)
    scans: int = 0
    row_reads: int = 0
    facts_read: list[str] = field(default_factory=list)


class GrantsProvider:
    """A graph provider over a world: keys-only scans, an access check that
    computes each record's grants top-down from its containers (the reference
    walks bottom-up), and a row read that records every id it is given."""

    def __init__(self, records: list[w.Record], *, fail: str | None = None) -> None:
        self.records = {r.id: r for r in records}
        self.fail = fail
        self.counters = Counters()
        effective: dict[str, frozenset[str]] = {}
        for cid in _top_down(w.CONTAINERS):
            c = w.CONTAINERS[cid]
            effective[cid] = c.grants | (effective[c.parent] if c.parent and c.inherits else frozenset())
        self._acl = {r.id: r.direct | (effective[r.container] if r.inherits else frozenset()) for r in records}

    def _maybe_fail(self, step: str) -> None:
        if self.fail == step:
            raise RuntimeError(f"{step} failed")

    async def get_knowledge_hub_access_v3(self, user_key: str, org_id: str, **_: Any) -> dict[str, Any]:  # noqa: ANN401
        self.counters.grants_reads += 1
        self._maybe_fail("grants")
        groups, todo = {user_key}, [user_key]
        while todo:
            for g in w.MEMBER_OF.get(todo.pop(), ()):
                if g not in groups:
                    groups.add(g)
                    todo.append(g)
        return {"grantees": frozenset(groups), "apps": w.APP_GRANTS[user_key]}

    async def check_access(self, user_key: str, org_id: str, *, node_ids: Any, access: Any, **_: Any) -> AccessCheck:  # noqa: ANN401
        self.counters.admission_calls += 1
        self.counters.ids_per_admission.append(len(list(node_ids)))
        self._maybe_fail("check")
        admitted = set()
        for rid in node_ids:
            r = self.records.get(rid)
            if r is None:
                continue
            if (r.app in access["apps"]) if r.app == w.APP_LEVEL_APP else bool(self._acl[rid] & access["grantees"]):
                admitted.add(rid)
        return AccessCheck(node_ids=frozenset(admitted), node_ids_in_scope=frozenset())

    def _walk(self, spec: dict[str, Any], cap: int) -> tuple[tuple[WalkEdge, ...], bool]:
        """PARENT_CHILD edges down from the roots, one level past the depth, access aside (the engine prunes)."""
        edges, frontier = [], set(spec["ids"])
        for _ in range(int(spec["depth"]) + 1):
            step = [r for r in self.records.values() if r.parent in frontier]
            edges += [WalkEdge(r.id, str(r.parent), r.app) for r in step]
            frontier = {r.id for r in step}
        return bounded_walk(list(spec["ids"]), edges, min(cap, int(spec.get("max_nodes") or cap)))

    async def get_record_query_candidates(self, org_id: str, **kw: Any) -> RecordCandidates:  # noqa: ANN401
        self.counters.scans += 1
        self._maybe_fail("scan")
        rows = sorted((r for r in self.records.values() if r.app in kw["connector_ids"]),
                      key=lambda r: (-r.updated, r.id))
        walk, walk_capped = (), False
        if "walk" in kw["pushdown"]:
            walk, walk_capped = self._walk(kw["pushdown"]["walk"], kw["scan_cap"])
            rows = [r for r in rows if r.id in {e.id for e in walk}]
        capped = len(rows) >= kw["scan_cap"]
        return RecordCandidates([CandidateKey(r.id, r.updated) for r in rows[: kw["scan_cap"]]], capped=capped,
                                walk=walk, walk_capped=walk_capped)

    async def get_record_query_rows(
        self, org_id: str, *, admitted: Any, pushdown: Any = None, **_: Any,  # noqa: ANN401
    ) -> list[dict[str, Any]]:
        self.counters.row_reads += 1
        self._maybe_fail("rows")
        admitted.check_org(org_id)
        self.counters.facts_read.extend(admitted.ids)
        parents = bool(((pushdown or {}).get("facts") or {}).get("parents"))
        return [_row(self.records[i], parents=parents) for i in admitted.ids if i in self.records]


def _top_down(containers: dict[str, w.Container]) -> list[str]:
    order: list[str] = []
    while len(order) < len(containers):
        order += [c for c, v in containers.items() if c not in order and (v.parent is None or v.parent in order)]
    return order


def _row(r: w.Record, *, parents: bool = False) -> dict[str, Any]:
    return ({"parentIds": [r.parent] if r.parent else []} if parents else {}) | {
        "_key": r.id, "recordName": r.name, "recordType": "TICKET", "connectorName": "TRACKER", "connectorId": r.app,
        "recordGroupId": r.container, "createdAt": r.updated, "updatedAt": r.updated,
        "ticket": {"status": r.status, "sourceStatus": r.status.title(), "priority": r.priority,
                   "labels": list(r.labels), "storyPoints": r.points},
        "people": list(r.people), "organizations": [], "links": [],
    }


def _context(asker: str) -> EntityAccessContext:
    return EntityAccessContext(
        org_id=w.ORG, user_key=asker,
        app_level_app_ids=frozenset({w.APP_LEVEL_APP}) if asker == w.ADMIN else frozenset(),
        record_level_app_ids=frozenset({w.RECORD_LEVEL_APP}), record_group_ids=frozenset(),
        app_names={w.APP_LEVEL_APP: "All", w.RECORD_LEVEL_APP: "Tracker"},
    )


def _query(tree: dict[str, Any], hierarchy: dict[str, Any] | None = None, group_by: str = "status") -> RecordQuery:
    return RecordQuery.model_validate({"where": [tree, *([hierarchy] if hierarchy else [])],
                                       "group_by": {"field": group_by}, "limit": 50, "top": TOP})


async def _run(
    records: list[w.Record], tree: dict[str, Any], asker: str, *, hierarchy: dict[str, Any] | None = None,
    group_by: str = "status", engine_kw: dict[str, Any] | None = None, **kw: Any,  # noqa: ANN401
) -> tuple[Any, GrantsProvider]:
    provider = GrantsProvider(records, **kw)
    result = await engine.run_record_query(provider, _context(asker), _query(tree, hierarchy, group_by),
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
    candidates = sum(r.app in _context(asker).app_ids for r in records)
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
