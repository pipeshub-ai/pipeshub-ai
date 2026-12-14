"""The timeline search's narrowed second search, over generated worlds.

For each world the review drops some records and asks for a second search over some of the copies it was told were
admitted (it asks ``admit`` first, as a review must). Checked in every world:

- every second search is narrowed to a non-empty subset of the chosen records, inside the dates asked for, with the
  call's own filters (apps);
- nothing shown (the tool records, the record ids cited in the text) is dropped, unreadable, of another app, or (in
  the tool records) outside the dates.

Seeds: a fixed range, plus fresh ones per run, the same in every xdist worker of the run (``REQUERY_SEED`` replays
one world).
"""

from __future__ import annotations

import os
import random
import re
from typing import Any

import pytest

from app import edition_services
from app.agents.actions.knowledge_graph.ops.timeline import execute_timeline_search
from app.modules.retrieval.retrieved_review import RetrievalReview, RetrievedResults
from tests.support.bound_org import bind_test_org
from tests.support.retrieved_review_world import Rec, Rendering, World, ms, search_state
from tests.support.review_seam import ReviewClock, stamped


@pytest.fixture(autouse=True)
def _review_clock(monkeypatch: pytest.MonkeyPatch) -> ReviewClock:
    """Reviews run on a clock the test drives: a call waits for its deadline without really waiting."""
    return ReviewClock().install(monkeypatch)


DAYS = ["2025-11-10", "2026-01-20", "2026-02-10", "2026-03-05", "2026-04-15", "2026-05-20", "2026-07-02"]
START, END = "2026-02-01", "2026-05-31"
FIXED = list(range(60))
_RUN = os.environ.get("PYTEST_XDIST_TESTRUNUID") or str(random.SystemRandom().random())
FRESH = [random.Random(f"{_RUN}:{i}").randrange(10**6, 10**9) for i in range(20)]
SEEDS = [int(os.environ["REQUERY_SEED"])] if os.environ.get("REQUERY_SEED") else FIXED + FRESH


@pytest.fixture(autouse=True)
def _bound_org():  # noqa: ANN202
    yield from bind_test_org("o1")


async def one_world(seed: int, monkeypatch: pytest.MonkeyPatch) -> tuple[list[str], bool]:
    rnd = random.Random(seed)
    recs = {}
    for i in range(rnd.randint(4, 9)):
        recs[f"v{i}"] = Rec(f"v{i}", tuple(f"r{i}-{c}" for c in range(rnd.randint(1, 3))),
                            app=rnd.choice(["app-1", "app-1", "app-2"]), created=rnd.choice(DAYS),
                            score=round(rnd.random(), 5), readable=rnd.random() > 0.2)
    w = World(recs, cap=rnd.randint(1, 3))
    w.hidden = frozenset(v for v in recs if rnd.random() < 0.3)
    dropped = {v for v in recs if rnd.random() < 0.25}
    chosen: dict[str, str] = {}
    phase = {"p": "first"}
    orig = w.search_with_filters

    async def rec_search(**kw: Any) -> Any:  # noqa: ANN401
        out = await orig(**kw)
        w.calls[-1]["phase"] = phase["p"]
        return out

    w.search_with_filters = rec_search  # type: ignore[method-assign]

    async def review(context: Any, call_id: str, results: RetrievedResults) -> Any:  # noqa: ANN401
        keep = frozenset(set(results.vrids) - dropped)
        if not results.allow_requery:
            return RetrievalReview(keep_vrids=keep)
        adm = await results.admission.admit(list(recs))
        cand = list(adm.copies)
        for v in rnd.sample(cand, rnd.randint(0, min(3, len(cand)))):
            chosen[v] = rnd.choice(adm.copies[v])
        phase["p"] = "again"
        return RetrievalReview(keep_vrids=keep, requery_record_ids=list(chosen.values()))

    monkeypatch.setattr(edition_services, "review_budget", lambda c: 0.0)
    monkeypatch.setattr(edition_services, "review_retrieved", stamped(review))
    monkeypatch.setenv("TARGETED_RETRIEVAL", "false")
    state = search_state(w)
    with Rendering():
        text = await execute_timeline_search(state, "q", start=START, end=END)
    text = text if isinstance(text, str) else ""
    bad: list[str] = []
    ran = any(c.get("phase") == "again" for c in w.calls)
    lo, hi = ms(START), ms(END) + 86_400_000
    for call in (c for c in w.calls if c.get("phase") == "again"):
        n = call.get("virtual_record_ids_from_tool")
        if not n or not set(n) <= set(chosen):
            bad.append(f"seed={seed} second search narrowed to {n}, chosen {sorted(chosen)}")
        tr = call.get("time_range") or {}
        if not tr or any((k.endswith("after_ms") and v < lo) or (k.endswith("before_ms") and v > hi) for k, v in tr.items()):
            bad.append(f"seed={seed} second search outside the span: {tr}")
        if (call.get("filter_groups") or {}).get("apps") != ["app-1"]:
            bad.append(f"seed={seed} second search lost the call's filters: {call.get('filter_groups')}")
    ok_any = {v for v, r in recs.items() if r.readable and r.app == "app-1"} - dropped
    for r in state.get("tool_records", []):
        v = r.get("virtualRecordId")
        if v not in ok_any or not (lo <= ms(recs[v].created) <= hi):
            bad.append(f"seed={seed} tool record {v} outside the model")
    for rid in re.findall(r"Record ID: (\S+)", text):
        v = w.record_of_copy(rid)
        if v not in ok_any:
            bad.append(f"seed={seed} text cites {rid} ({v}) outside the model")
    return bad, ran


@pytest.mark.parametrize("seed", SEEDS)
async def test_a_second_search_stays_inside_what_the_call_and_the_review_allow(
    seed: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    bad, _ = await one_world(seed, monkeypatch)
    assert not bad, bad[:5]


async def test_the_worlds_include_ones_that_run_a_second_search(monkeypatch: pytest.MonkeyPatch) -> None:
    """Negative control: the property above is not met by worlds that never search again."""
    ran = 0
    for seed in FIXED:
        with pytest.MonkeyPatch.context() as mp:
            _, searched = await one_world(seed, mp)
        ran += searched
    assert ran >= 10
