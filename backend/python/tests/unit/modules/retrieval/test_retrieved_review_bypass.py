"""Attempts to get past the review contract, the carried chosen records and the pre-run question options.

Generated worlds (seed from ``REVIEW_BYPASS_SEED``, else fresh and printed): a review that names a record the request
does not admit (another org's, an unreadable one, junk) is refused whole, in strict and plain requests; budgets that
are not a number of seconds; cancellation; carried chosen-record ids of every malformed shape; chosen-record sources
that fail; pre-run options that are not admitted; and logs that never carry a record's name.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import time
from typing import Any

import pytest

from app import edition_services
from app.modules.retrieval import retrieved_review as rr
from app.modules.retrieval.chosen_records import (
    CHOSEN_RECORD_IDS_STATE_KEY,
    ChosenRecords,
    apply_carried_chosen_records,
    apply_chosen_records,
)
from app.modules.retrieval.retrieved_review import (
    CallReview,
    RetrievalReview,
    RetrievedResults,
    ReviewAdmission,
    review_call,
)
from tests.support.bound_org import bind_test_org
from tests.support.log_capture import assert_text_free
from tests.support.retrieved_review_world import Rec, World, _Admission
from tests.support.review_seam import ReviewClock, stamped
from tests.support.settle import settle

SEED = int(os.environ.get("REVIEW_BYPASS_SEED") or random.SystemRandom().randrange(10**9))
print(f"REVIEW_BYPASS_SEED={SEED}")
BUDGET = 0.2
TITLE_MARK = "Doc "  # every world document's name starts with it (``World.doc``)


@pytest.fixture
def bound() -> Any:  # noqa: ANN401
    yield from bind_test_org("o1")


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> ReviewClock:
    monkeypatch.setattr(rr, "_failures", rr.Counter())
    return ReviewClock().install(monkeypatch)


def world(rng: random.Random) -> World:
    recs = {}
    for i in range(rng.randint(3, 8)):
        v = f"v{i}"
        recs[v] = Rec(v, tuple(f"r-{v}-{c}" for c in range(rng.randint(1, 3))), score=rng.random(), readable=rng.random() < 0.8)
    return World(recs)


def results(w: World, readable_only: bool = True) -> RetrievedResults:
    ranked = tuple(v for v, r in w.records.items() if r.readable or not readable_only)
    return RetrievedResults(ranked=ranked, admission=ReviewAdmission([_Admission(w, {})], {v: min(w.records[v].copies) for v in ranked}))


def install(monkeypatch: pytest.MonkeyPatch, answer: Any, budget: Any = BUDGET) -> None:  # noqa: ANN401
    """``answer``: a value, an exception to raise, or ``async (context, results) -> value``. A copy to cite is read
    first, as a real review does (one that cannot be read is left for the call to refuse)."""
    monkeypatch.setattr(edition_services, "review_budget", lambda c: budget)

    async def review(context: Any, call_id: str, res: RetrievedResults) -> Any:  # noqa: ANN401
        if isinstance(answer, BaseException):
            raise answer
        if callable(answer):
            return await answer(context, res)
        return answer

    monkeypatch.setattr(edition_services, "review_retrieved", stamped(review))


async def call(state: dict[str, Any], res: RetrievedResults, **kwargs: Any) -> CallReview:  # noqa: ANN401
    return await review_call(state, "c", res, rr.review_deadline(state), **kwargs)


FOREIGN = ["r-other-org-1", "org-b:rec-9", "r-v0-9"]


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("field", ["requery", "disclose", "cite_as"])
@pytest.mark.parametrize("n", range(20))
async def test_a_review_naming_a_record_the_request_does_not_admit_is_refused(
    monkeypatch: pytest.MonkeyPatch, bound: Any, strict: bool, field: str, n: int,  # noqa: ANN401
) -> None:
    rng = random.Random(SEED + n)
    w = world(rng)
    res = results(w)
    if not res.ranked:
        pytest.skip("no readable record in this world")
    unreadable = [c for r in w.records.values() if not r.readable for c in r.copies]
    bad = rng.choice(FOREIGN + unreadable)
    v = res.ranked[0]

    async def answer(context: Any, r: RetrievedResults) -> RetrievalReview:  # noqa: ANN401
        await r.admission.admit(list(w.records))  # a review that asks about every record first
        if field == "requery":
            return RetrievalReview(requery_record_ids=[bad])
        if field == "disclose":
            return RetrievalReview(disclose=[bad])
        return RetrievalReview(cite_as={v: bad})

    install(monkeypatch, answer)
    state: dict[str, Any] = {"review_strict": strict, "graph_provider": w}
    out = await call(state, res, records={x: w.doc(x) for x in res.ranked})
    assert out.keep is None and not out.cite_docs and not out.requery_vrids
    assert out.dropped is strict
    assert "review_disclosed" not in state


async def test_cite_as_with_no_bound_org_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    w = World({"va": Rec("va", ("r-a1", "r-a2"))})
    res = results(w)
    install(monkeypatch, RetrievalReview(cite_as={"va": "r-a2"}))
    for strict in (False, True):
        out = await call({"review_strict": strict, "graph_provider": w}, res, records={"va": w.doc("va", "r-a1")})
        assert not out.cite_docs and out.dropped is strict


async def test_strict_with_a_review_that_answers_none_drops_the_call(monkeypatch: pytest.MonkeyPatch) -> None:
    w = World({"va": Rec("va", ("r-a1",)), "vb": Rec("vb", ("r-b",))})
    install(monkeypatch, None)
    out = await call({"review_strict": True}, results(w))
    assert out.dropped, "strict: a review that answers nothing is a failed review"


@pytest.mark.parametrize("budget", [None, 0, 0.0, float("inf"), float("-inf"), float("nan"), -1, 61, "1", True, [1]])
async def test_budgets(monkeypatch: pytest.MonkeyPatch, budget: Any) -> None:  # noqa: ANN401
    w = World({"va": Rec("va", ("r-a1",))})
    install(monkeypatch, RetrievalReview(keep_vrids=frozenset({"va"})), budget=budget)
    strict = await call({"review_strict": True}, results(w))
    plain = await call({"review_strict": False}, results(w))
    usable = budget in (0, 0.0) and not isinstance(budget, bool)
    assert strict.dropped is (not usable)
    assert not plain.dropped


async def test_cancelled_review_propagates_strict_and_not(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rr, "_monotonic", time.monotonic)  # the real clock: the call is cancelled while it waits
    monkeypatch.setattr(rr, "_sleep", asyncio.sleep)
    w = World({"va": Rec("va", ("r-a1",))})

    started = asyncio.Event()

    async def slow(context: Any, r: Any) -> None:  # noqa: ANN401
        started.set()
        await asyncio.sleep(30)

    install(monkeypatch, slow, budget=10.0)
    for strict in (False, True):
        started.clear()
        state = {"review_strict": strict}
        task = asyncio.ensure_future(call(state, results(w)))
        await settle(started.wait())
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not rr.review_notice_due(state)


async def test_a_strict_drop_marks_the_answer_for_the_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    w = World({"va": Rec("va", ("r-a1",))})
    install(monkeypatch, RuntimeError("x"))
    state: dict[str, Any] = {"review_strict": True}
    out = await call(state, results(w))
    assert out.dropped
    assert rr.review_notice_due(state)


@pytest.mark.parametrize("ids", [
    [f"r{i}" for i in range(10_000)], ["r1", 2], ["r1", "r1", "r2"], [b"r1"], "r1", {"r1": 1}, None, (),
    ["x" * 129], ["../etc"], ["r1\n"], ["r1"] * 300, [None], [""],
])
@pytest.mark.parametrize("unavailable", [False, True])
def test_carried_ids_never_crash_and_only_a_usable_set_makes_the_review_strict(ids: Any, unavailable: bool) -> None:  # noqa: ANN401
    state: dict[str, Any] = {}
    apply_carried_chosen_records(state, ids, unavailable=unavailable)
    kept = state.get(CHOSEN_RECORD_IDS_STATE_KEY) or ()
    assert bool(state.get("review_strict")) is bool(kept)
    assert len(kept) <= 200 and all(isinstance(i, str) for i in kept)
    if unavailable:
        assert not kept
    if ids == ["r1", "r1", "r2"] and not unavailable:
        assert kept == ("r1", "r2")


async def test_kernel_chosen_records_failures_are_never_strict_and_always_noticed(monkeypatch: pytest.MonkeyPatch) -> None:
    answers: list[Any] = [
        RuntimeError("x"), ChosenRecords(record_ids=("r1",), unavailable=True), ChosenRecords(record_ids=("bad id",)),
        ChosenRecords(record_ids=tuple(f"r{i}" for i in range(201))), "r1", ChosenRecords(unavailable="yes"),  # type: ignore[arg-type]
    ]
    for a in answers:
        async def seam(ctx: Any, a: Any = a) -> Any:  # noqa: ANN401
            if isinstance(a, BaseException):
                raise a
            return a

        monkeypatch.setattr(edition_services, "chosen_records", seam)
        state: dict[str, Any] = {}
        await apply_chosen_records(state, org_id="o1", user_id="u1", conversation_id="c1")
        assert state.get("review_strict") is False and state.get("chosen_records_unavailable") is True, (a, state)


def test_pre_run_options_must_be_admitted_and_name_themselves() -> None:
    from app.agents.agent_loop.pre_run_questions import (
        InvalidQuestions,
        validated_questions,
    )

    def q(*opts: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"question": "Several documents match. Which one should I use?", "options": list(opts)}]

    ok = validated_questions(q({"id": "r1", "label": "Option 1"}, {"id": "r2", "label": "Option 2"}), ["r1", "r2"])
    assert ok and all(o["recordId"] == o["id"] for o in ok[0]["options"])
    for raw in (
        q({"id": "r1", "label": "Option 1"}, {"id": "r-other-org", "label": "Option 2"}),
        q({"id": "r1", "label": "Option 1", "recordId": "r2"}, {"id": "r2", "label": "Option 2"}),
        q({"id": "r1", "label": "Option 1", "recordId": "r-other-org"}, {"id": "r2", "label": "Option 2"}),
    ):
        with pytest.raises(InvalidQuestions):
            validated_questions(raw, ["r1", "r2"])


async def test_review_logs_carry_no_record_names(monkeypatch: pytest.MonkeyPatch, bound: Any, caplog: pytest.LogCaptureFixture) -> None:  # noqa: ANN401
    caplog.set_level(logging.DEBUG)
    w = World({"va": Rec("va", ("r-a1", "r-a2")), "vb": Rec("vb", ("r-b",), readable=False)})
    res = results(w)
    for answer in (RuntimeError("Doc va (r-a1) secret"), RetrievalReview(cite_as={"va": "r-b"}), RetrievalReview(disclose=["r-b"])):
        install(monkeypatch, answer)
        await call({"review_strict": True, "graph_provider": w}, res, records={"va": w.doc("va")})
    assert_text_free(caplog.records, TITLE_MARK, "secret")
