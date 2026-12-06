"""The narrowed second search of a reviewed knowledge search, checked against a reference model over generated worlds.

Each world has records with copies, apps, source dates, scores and readers; a call with its own scope, narrowing and
date bounds; and a review that chooses records, some of which the call did not retrieve. The reference model says
which records may be shown from the second search (those the chosen set, the call's own narrowing, its filters
and its bounds all admit, and the review keeps) and when no second search may run at all.

Seeds are fresh each run and printed; ``REVIEW_MODEL_SEED=<n>`` replays one run. Two deliberately broken implementations of the
second search (one replaces the call's narrowing instead of intersecting it, one passes an empty set on) must each fail
the narrowing check on worlds the real one passes.
"""

from __future__ import annotations

import os
import random
from typing import Any

import pytest

from app import edition_services
from app.agents.actions.knowledge_graph.ops import search as search_mod
from app.agents.actions.knowledge_graph.ops.search import execute_search
from app.modules.retrieval.retrieved_review import RetrievalReview, RetrievedResults
from tests.support.bound_org import bind_test_org
from tests.support.retrieved_review_world import (
    Rec,
    Rendering,
    World,
    _Admission,
    search_state,
    shown_vrids,
)
from tests.support.review_seam import ReviewClock, stamped


@pytest.fixture(autouse=True)
def _review_clock(monkeypatch: pytest.MonkeyPatch) -> ReviewClock:
    """Reviews run on a clock the test drives: a call waits for its deadline without really waiting."""
    return ReviewClock().install(monkeypatch)



@pytest.fixture(autouse=True)
def _bound_org():  # noqa: ANN202 - a pytest fixture
    """The org the request is bound to; the world's records live there."""
    yield from bind_test_org("o1")

WORLDS = 60
#: Leads every failure of the check on what the second search was asked for.
NARROWING = "narrowing"
DATES = {"created_after": "2026-01-01", "created_before": "2026-01-12"}
INSIDE = ("2026-01-02", "2026-01-05", "2026-01-09")
OUTSIDE = ("2025-11-03", "2026-02-20")


def base_seed() -> int:
    chosen = os.environ.get("REVIEW_MODEL_SEED")
    seed = int(chosen) if chosen else random.SystemRandom().randrange(2**32)
    print(f"REVIEW_MODEL_SEED={seed}")
    return seed


class Case:
    """One generated world, its call, its review and what the model says about them."""

    def __init__(self, seed: int, *, outside: bool = False) -> None:
        self.seed = seed
        # A world built so that the review can name records outside the call's own narrowing.
        self.outside = outside
        rnd = random.Random(seed)
        n = rnd.randint(5, 10)
        recs: dict[str, Rec] = {}
        for i in range(n):
            copies = tuple(f"r{i}-{c}" for c in range(rnd.randint(1, 3)))
            recs[f"v{i}"] = Rec(
                f"v{i}", copies, app=rnd.choice(["app-1", "app-1", "app-2"]),
                created=rnd.choice([*INSIDE, *INSIDE, *OUTSIDE]), score=round(rnd.random(), 6), readable=rnd.random() > 0.15,
            )
        self.world = World(recs)
        self.dated = rnd.random() < 0.5
        vrids = list(recs)
        self.narrowing = None if (rnd.random() < 0.4 and not outside) else rnd.sample(vrids, rnd.randint(2, n - 2))
        # An admission that does not apply the call's narrowing: the search's own check must hold regardless.
        self.wide_admission = outside or rnd.random() < 0.5
        self.cap = rnd.randint(2, 4)
        self.dropped = {v for v in vrids if rnd.random() < 0.2}
        self.cite_choice = rnd.random() < 0.7
        self.invalid_request = rnd.random() < 0.1
        self.rnd = rnd
        self.phase = "first"
        self.chosen: dict[str, str] = {}  # vrid -> the copy chosen for it

    # -- the reference model -------------------------------------------------------------------------------
    def model_admits(self, vrid: str) -> bool:
        rec = self.world.records[vrid]
        if not rec.readable or rec.app != "app-1":
            return False
        if self.dated and not ("2026-01-01" <= rec.created <= "2026-01-12"):
            return False
        return self.narrowing is None or vrid in self.narrowing

    def model_requery_vrids(self) -> set[str]:
        """What the second search is asked for: the chosen records within the call's own narrowing."""
        return {v for v in self.chosen if self.narrowing is None or v in self.narrowing}

    def model_requery_hits(self) -> set[str]:
        """What it may return: of those, what the call's scope, filters and bounds admit."""
        return {v for v in self.model_requery_vrids() if self.model_admits(v)}

    # -- the review under test -----------------------------------------------------------------------------
    async def review(self, context: Any, call_id: str, results: RetrievedResults) -> RetrievalReview:  # noqa: ANN401
        keep = frozenset(set(results.vrids) - self.dropped)
        if not results.allow_requery:
            cite = {v: self.chosen[v] for v in results.ranked if v in self.chosen and self.cite_choice}
            return RetrievalReview(keep_vrids=keep, cite_as=cite)
        everything = list(self.world.records)
        admitted = await results.admission.admit(everything)
        candidates = list(admitted.copies)
        if self.outside and self.narrowing is not None:
            candidates = [v for v in candidates if v not in self.narrowing] or candidates
        picked = self.rnd.sample(candidates, self.rnd.randint(0, min(3, len(candidates)))) if candidates else []
        self.chosen = {v: self.rnd.choice(admitted.copies[v]) for v in picked}
        ids = list(self.chosen.values())
        if self.invalid_request:
            ids.append("r-never-admitted")
        self.phase = "after review"
        cite = {v: c for v, c in self.chosen.items() if v in results.ranked and self.cite_choice}
        return RetrievalReview(keep_vrids=keep, requery_record_ids=ids, cite_as=cite)

    async def run(self, monkeypatch: pytest.MonkeyPatch) -> tuple[str, dict[str, Any]]:
        original = self.world.search_with_filters

        async def recording(**kwargs: Any) -> Any:  # noqa: ANN401
            sink = kwargs.get("admission_sink")
            result = await original(**kwargs)
            self.world.calls[-1]["phase"] = self.phase
            if self.wide_admission and sink:
                sink[-1] = _Admission(_Wide(self.world), kwargs)
            return result

        self.world.cap = self.cap
        self.world.search_with_filters = recording  # type: ignore[method-assign]
        monkeypatch.setattr(edition_services, "review_budget", lambda context: 0.0)
        monkeypatch.setattr(edition_services, "review_retrieved", stamped(self.review))
        monkeypatch.setenv("TARGETED_RETRIEVAL", "false")
        state = search_state(self.world)
        scope = list(self.narrowing) if self.narrowing is not None else None
        with Rendering():
            text = await execute_search(
                state, "q", scope_virtual_record_ids=scope, **(DATES if self.dated else {}),
            )
        return text if isinstance(text, str) else "", state

    # -- the check -----------------------------------------------------------------------------------------
    def check(self, text: str, state: dict[str, Any]) -> None:
        where = f"seed={self.seed}"
        again = [c for c in self.world.calls if c.get("phase") == "after review"]
        if self.invalid_request:
            assert not again, f"an invalid answer ran a second search ({where})"
            return
        expected = self.model_requery_vrids()
        assert len(again) == (1 if expected else 0), f"{NARROWING}: {len(again)} second searches for {sorted(expected)} ({where})"
        for call in again:
            narrowed = call["virtual_record_ids_from_tool"]
            assert narrowed, f"{NARROWING}: an empty narrowing set reached the search ({where})"
            assert set(narrowed) == expected, f"{NARROWING}: the search was asked for {narrowed}, not {sorted(expected)} ({where})"
        # What was shown is the call's own kept hits, or what the second search may add.
        first_hits = {
            v for v in self.world.records
            if self.model_admits(v) and self._within_cap(v)
        }
        shown = shown_vrids(state)
        allowed = (first_hits | self.model_requery_hits()) - self.dropped
        assert shown <= allowed, f"shown {sorted(shown - allowed)} outside the model ({where})"
        assert not (shown & self.dropped), f"a dropped record was shown ({where})"
        if self.cite_choice:
            for vrid, copy in self.chosen.items():
                if vrid in shown:
                    others = set(self.world.records[vrid].copies) - {copy}
                    assert f"Record ID: {copy}" in text, f"{vrid}: the chosen copy {copy} is not the one cited ({where})"
                    assert not any(f"Record ID: {o}\n" in text for o in others), f"{vrid}: another copy cited ({where})"

    def _within_cap(self, vrid: str) -> bool:
        admitted = sorted(
            (v for v in self.world.records if self.model_admits(v)), key=lambda v: -self.world.records[v].score,
        )
        return vrid in admitted[: self.cap]


class _Wide:
    """The world as an admission that ignores the call's narrowing."""

    def __init__(self, world: World) -> None:
        self.records = world.records
        self._world = world

    def admits(self, vrid: str, kwargs: dict[str, Any]) -> bool:
        return self._world.admits(vrid, {**kwargs, "virtual_record_ids_from_tool": None})


async def run_worlds(
    monkeypatch: pytest.MonkeyPatch, count: int = WORLDS, seed: int | None = None,
) -> list[tuple[Case, AssertionError | None]]:
    seed = base_seed() if seed is None else seed
    out: list[tuple[Case, AssertionError | None]] = []
    for i in range(count):
        with pytest.MonkeyPatch.context() as mp:
            case = Case(seed + i, outside=i % 4 == 3)
            text, state = await case.run(mp)
            try:
                case.check(text, state)
                out.append((case, None))
            except AssertionError as exc:
                out.append((case, exc))
    return out


async def caught_by_the_narrowing_check(monkeypatch: pytest.MonkeyPatch, broken: Any) -> list[int]:  # noqa: ANN401
    """The seeds of worlds that pass with the real second search and fail the narrowing check with ``broken``."""
    seed = base_seed()
    passing = {case.seed for case, exc in await run_worlds(monkeypatch, 120, seed) if exc is None}
    monkeypatch.setattr(search_mod, "requery_chosen", broken)
    return [
        case.seed for case, exc in await run_worlds(monkeypatch, 120, seed)
        if case.seed in passing and exc is not None and str(exc).startswith(NARROWING)
    ]


class TestTheSecondSearchStaysInsideTheCall:
    @pytest.mark.asyncio
    async def test_every_generated_world_agrees_with_the_reference_model(self, monkeypatch: pytest.MonkeyPatch) -> None:
        failures = [(case.seed, str(exc)) for case, exc in await run_worlds(monkeypatch) if exc is not None]
        assert not failures, failures[:3]

    @pytest.mark.asyncio
    async def test_the_worlds_include_second_searches_and_empty_sets(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The check above would pass vacuously over worlds that never exercise the second search.
        results = await run_worlds(monkeypatch)
        ran = [c for c, _ in results if any(call.get("phase") == "after review" for call in c.world.calls)]
        empty = [c for c, _ in results if c.chosen and not c.model_requery_vrids() and not c.invalid_request]
        assert len(ran) >= WORLDS // 6, [c.seed for c, _ in results]
        assert len(empty) >= 2, [c.seed for c, _ in results]

    @pytest.mark.asyncio
    async def test_a_second_search_that_replaces_the_calls_narrowing_instead_of_intersecting_it_is_caught(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        real = search_mod.requery_chosen

        async def replacing(context: Any, call_id: str, review: Any, fetch: Any, *, narrowing: Any) -> Any:  # noqa: ANN401
            return await real(context, call_id, review, fetch, narrowing=None)

        caught = await caught_by_the_narrowing_check(monkeypatch, replacing)
        assert caught, "no generated world noticed that the narrowing was replaced"

    @pytest.mark.asyncio
    async def test_an_empty_set_passed_on_as_no_restriction_is_caught(self, monkeypatch: pytest.MonkeyPatch) -> None:
        real = search_mod.requery_chosen

        async def passing_empty(context: Any, call_id: str, review: Any, fetch: Any, *, narrowing: Any) -> Any:  # noqa: ANN401
            result = await real(context, call_id, review, fetch, narrowing=narrowing)
            if review.requery_vrids and not result.called:
                await fetch([])  # the vector query reads [] as no restriction at all
            return result

        caught = await caught_by_the_narrowing_check(monkeypatch, passing_empty)
        assert caught, "no generated world noticed that an empty set was passed on"


def test_an_empty_narrowing_list_is_no_restriction_in_the_search_itself() -> None:
    """The fact the empty-set rule exists for: the vector query reads ``[]`` as no narrowing at all. Only the search's
    own admission keeps it to no record (``test_search_admission_equivalence.py`` checks the hits)."""
    from types import SimpleNamespace

    from app.modules.retrieval.retrieval_service import RetrievalService

    containers = SimpleNamespace(app_ids={"kb-1"}, record_group_ids=set(), root_group_ids=set(), direct_records=set())
    narrowed = RetrievalService._build_container_clauses(None, "org", containers, ["v-chosen"], None)
    empty = RetrievalService._build_container_clauses(None, "org", containers, [], None)
    assert narrowed[0] == {"orgId": "org", "virtualRecordId": ["v-chosen"]}
    assert empty[0] == {"orgId": "org"}

