"""The text step of a record query: the filter decides the matches, the text ranks them and tests phrases on their own text.

Under the store's exact-scan cap the matches are ranked by one exact search narrowed to their virtual records; above it, or when
the store refuses, the most relevant passages of the user's scope are kept where they belong to a match (``top_passages``), and
none kept says "narrow the filter". A phrase is counted per matching record (every copy of a shared text), looked up by its most
specific word inside the matches and checked on word boundaries; a lookup that fills its limit is split in halves until none
does, within a bounded number of lookups, else the count is "at least"."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from types import SimpleNamespace

import pytest

from app.modules.retrieval.lexical_search import LexicalHit, LexicalSearchResult
from app.modules.retrieval.record_query import text_step as ts
from app.modules.retrieval.record_query.model import TextPart
from app.modules.retrieval.record_query.text_step import Hits, Match, run_text_step
from tests.support.log_capture import assert_not_logged

ABOUT = "checkout latency"


@dataclass
class Fake:
    """Chunks per virtual record; the relevance order of virtual records for the hybrid search."""

    chunks: dict[str, list[str]] = field(default_factory=dict)
    order: list[str] = field(default_factory=list)
    owner: dict[str, str] = field(default_factory=dict)          # vrid -> record id search names
    cap: int = 100
    points: int | None = None
    lookup_limit: int = 3
    hybrid_state: str = "ok"
    exact_state: str | None = None
    words_only: bool = False
    lookup_degraded: bool = False
    slow: float = 0.0
    calls: list[tuple] = field(default_factory=list)
    dense_bys: list[float | None] = field(default_factory=list)

    def exact_cap(self) -> int:
        return self.cap

    async def count_points(self, vrids: list[str]) -> int:
        self.calls.append(("count", tuple(vrids)))
        return self.points if self.points is not None else sum(len(self.chunks.get(v, [])) for v in vrids)

    async def hybrid(self, query: str, vrids: list[str] | None, *, exact: bool, limit: int, dense_by: float | None = None) -> Hits:
        self.calls.append(("hybrid", query, None if vrids is None else tuple(vrids), exact, limit))
        self.dense_bys.append(dense_by)
        await asyncio.sleep(self.slow)
        state = (self.exact_state or self.hybrid_state) if exact else self.hybrid_state
        if state != "ok":
            return Hits([], state)
        keep = [v for v in self.order if vrids is None or v in vrids]
        return Hits([(self.owner.get(v, f"rec-{v}"), v) for v in keep][:limit], words_only=self.words_only)

    async def lexical(self, word: str, vrids: list[str] | None) -> LexicalSearchResult:
        self.calls.append(("lexical", word, None if vrids is None else tuple(vrids)))
        hits = [LexicalHit(v, text, 1.0) for v, texts in self.chunks.items() if vrids is None or v in vrids
                for text in texts if word.casefold() in text.casefold().split()]
        return LexicalSearchResult(hits=[hits[: self.lookup_limit]], capped=[len(hits) >= self.lookup_limit],
                                   empty_query=[False], degraded=self.lookup_degraded)


def _matches(*vrids: str | None, indexed: bool = True) -> list[Match]:
    return [Match(f"r{i}", v, indexed) for i, v in enumerate(vrids)]


async def _run(fake: Fake, matches: list[Match] | None, **text: object) -> ts.TextOutcome:
    return await run_text_step(TextPart.model_validate(text or {"about": ABOUT}), matches, fake, limit=10)


# ---- ranking ----

async def test_under_the_cap_one_exact_search_inside_the_matches_ranks_them() -> None:
    fake = Fake(chunks={"a": ["x"], "b": ["y"], "c": ["z"]}, order=["c", "zz", "a", "b"])
    out = await _run(fake, _matches("a", "b", "a", "c"))
    hybrid = [c for c in fake.calls if c[0] == "hybrid"]
    assert hybrid == [("hybrid", ABOUT, ("a", "b", "c"), True, 10)]
    # A text shared by two matching copies is ranked once, on the copy the filter listed first.
    assert out.ranked == ["r3", "r0", "r1"]
    assert (out.step, out.ranked_within) == (ts.TextStep.RAN, ts.RankedWithin.FILTER)


async def test_points_over_the_cap_keep_the_top_passages_that_belong_to_a_match() -> None:
    fake = Fake(chunks={"a": ["x"] * 3, "b": ["y"] * 3}, order=["out1", "b", "out2", "a"], cap=4)
    out = await _run(fake, _matches("a", "b"))
    assert [c for c in fake.calls if c[0] == "hybrid"] == [("hybrid", ABOUT, None, False, ts.TOP_PASSAGES_DEPTH)]
    assert out.ranked == ["r1", "r0"] and out.ranked_within is ts.RankedWithin.TOP_PASSAGES


async def test_more_records_than_the_cap_skip_the_count() -> None:
    fake = Fake(order=["a"], cap=1)
    out = await _run(fake, _matches("a", "b"))
    assert not [c for c in fake.calls if c[0] == "count"]
    assert out.ranked_within is ts.RankedWithin.TOP_PASSAGES


async def test_a_stopped_count_ranks_only_among_the_top_passages() -> None:
    fake = Fake(chunks={"a": ["x"]}, order=["a"])
    out = await run_text_step(TextPart(about=ABOUT), _matches("a"), fake, approximate=True, limit=10)
    assert out.ranked_within is ts.RankedWithin.TOP_PASSAGES


async def test_no_top_passage_in_the_matches_says_narrow_the_filter() -> None:
    fake = Fake(order=["out1", "out2"], cap=0)
    out = await _run(fake, _matches("a"))
    assert (out.step, out.ranked) == (ts.TextStep.NARROW_TO_RANK, [])


async def test_a_store_that_refuses_the_exact_scan_falls_back_to_the_top_passages() -> None:
    fake = Fake(chunks={"a": ["x"]}, order=["a"], exact_state="refused")
    out = await _run(fake, _matches("a"))
    assert out.ranked == ["r0"] and out.ranked_within is ts.RankedWithin.TOP_PASSAGES


@pytest.mark.parametrize("state", ["degraded", "failed"])
async def test_a_partial_or_failed_search_is_no_ranking(state: str) -> None:
    fake = Fake(chunks={"a": ["x"]}, order=["a"], hybrid_state=state)
    out = await _run(fake, _matches("a"))
    assert (out.step, out.ranked, out.reason) == (ts.TextStep.DID_NOT_RUN, [], state)


# ---- the question's meaning came too late: words only ----

@pytest.mark.parametrize(("cap", "matches", "within"), [
    (100, ("a", "b"), ts.RankedWithin.FILTER),
    (1, ("a", "b"), ts.RankedWithin.TOP_PASSAGES),
    (100, None, ts.RankedWithin.SCOPE),
])
async def test_a_search_ranked_by_its_words_alone_is_a_words_only_ranking_not_did_not_run(
    cap: int, matches: tuple[str, ...] | None, within: ts.RankedWithin,
) -> None:
    fake = Fake(chunks={"a": ["x"], "b": ["y"]}, order=["b", "a"], cap=cap, words_only=True)
    out = await _run(fake, None if matches is None else _matches(*matches))
    assert (out.step, out.ranked_within, out.reason) == (ts.TextStep.WORDS_ONLY, within, None)
    assert out.ranked == (["rec-b", "rec-a"] if matches is None else ["r1", "r0"])


async def test_a_store_with_no_sparse_leg_keeps_did_not_run_when_the_meaning_is_late() -> None:
    fake = Fake(chunks={"a": ["x"]}, order=["a"], hybrid_state="timeout")
    out = await _run(fake, _matches("a"))
    assert (out.step, out.ranked, out.reason) == (ts.TextStep.DID_NOT_RUN, [], "timeout")


async def test_a_words_only_search_with_no_match_among_its_top_passages_still_asks_to_narrow() -> None:
    fake = Fake(chunks={"a": ["x"] * 3}, order=["elsewhere"], cap=1, words_only=True)
    assert (await _run(fake, _matches("a"))).step is ts.TextStep.NARROW_TO_RANK


async def test_past_the_deadline_the_step_did_not_run_and_the_call_still_answers() -> None:
    fake = Fake(chunks={"a": ["x"]}, order=["a"], slow=1.0)
    out = await run_text_step(TextPart(about=ABOUT), _matches("a"), fake, limit=10, deadline_seconds=0.01)
    assert (out.step, out.reason) == (ts.TextStep.DID_NOT_RUN, "timeout")


@dataclass
class _Hanging(Fake):
    started: asyncio.Event = field(default_factory=asyncio.Event)
    cancelled: list[str] = field(default_factory=list)

    async def hybrid(self, query: str, vrids: list[str] | None, *, exact: bool, limit: int, dense_by: float | None = None) -> Hits:
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled.append(query)
            raise
        raise AssertionError("never answers")


async def test_a_step_its_caller_cancels_cancels_its_searches_and_still_raises() -> None:
    fake = _Hanging(chunks={"a": ["x"]}, order=["a"])
    step = asyncio.ensure_future(run_text_step(TextPart(about=ABOUT), _matches("a"), fake, limit=10,
                                               deadline_seconds=60))
    await fake.started.wait()
    step.cancel()
    with pytest.raises(asyncio.CancelledError):
        await step
    assert fake.cancelled == [ABOUT]


async def test_matches_without_searchable_text_are_counted_apart() -> None:
    fake = Fake(chunks={"a": ["x"]}, order=["a"])
    matches = [*_matches("a"), Match("r-pending", "p", False), Match("r-empty", None, False), Match("r-novrid", None, True)]
    out = await _run(fake, matches)
    assert out.no_searchable_text == 3


async def test_no_filter_ranks_within_the_users_scope() -> None:
    fake = Fake(order=["a", "b"])
    out = await _run(fake, None)
    assert [c for c in fake.calls if c[0] == "hybrid"] == [("hybrid", ABOUT, None, False, 10)]
    assert out.ranked == ["rec-a", "rec-b"] and out.ranked_within is ts.RankedWithin.SCOPE


# ---- phrases ----

async def test_a_phrase_is_counted_on_every_copy_and_only_on_word_boundaries() -> None:
    fake = Fake(chunks={
        "a": ["the ERR_PAYMENT_502   error came back"],
        "b": ["no such code here"],
        "c": ["xERR_PAYMENT_502 is a longer token"],
        "d": ["err_payment_502 again, in lower case"],
    }, lookup_limit=50)
    out = await _run(fake, _matches("a", "b", "c", "d", "a"), phrases=["ERR_PAYMENT_502"])
    [count] = out.contains
    assert (count.phrase, count.count, count.complete) == ("ERR_PAYMENT_502", 3, True)


async def test_a_phrase_is_looked_up_by_its_most_specific_word_inside_the_matches_only() -> None:
    fake = Fake(chunks={"a": ["refund was denied twice"], "z": ["refund was denied twice"]}, lookup_limit=50)
    out = await _run(fake, _matches("a"), phrases=["refund was denied"])
    lookups = [c for c in fake.calls if c[0] == "lexical"]
    assert lookups == [("lexical", "refund", ("a",))]
    assert (out.contains[0].count, out.contains[0].complete) == (1, True)


async def test_a_full_lookup_is_halved_until_none_is_full() -> None:
    vrids = [f"v{i}" for i in range(8)]
    fake = Fake(chunks={v: ["gateway timeout seen"] for v in vrids}, lookup_limit=3)
    out = await _run(fake, _matches(*vrids), phrases=["gateway timeout"])
    lookups = [c for c in fake.calls if c[0] == "lexical"]
    assert all(set(c[2]) <= set(vrids) for c in lookups), "every lookup stays inside the matches"
    assert len(lookups) <= ts.MAX_PHRASE_LOOKUPS
    assert (out.contains[0].count, out.contains[0].complete) == (8, True)


async def test_a_record_that_alone_fills_the_lookup_counts_once_it_verified() -> None:
    fake = Fake(chunks={"heavy": ["gateway timeout"] * 10, "b": ["gateway timeout"]}, lookup_limit=3)
    out = await _run(fake, _matches("heavy", "b"), phrases=["gateway timeout"])
    assert (out.contains[0].count, out.contains[0].complete) == (2, True)


async def test_lookups_spent_leave_an_at_least_count() -> None:
    vrids = [f"v{i}" for i in range(400)]
    fake = Fake(chunks={v: ["gateway"] for v in vrids}, lookup_limit=1, cap=1_000)
    out = await _run(fake, _matches(*vrids), phrases=["gateway"])
    [count] = out.contains
    assert not count.complete and count.reason == "lookups_spent" and 0 < count.count < 400
    assert len([c for c in fake.calls if c[0] == "lexical"]) <= ts.MAX_PHRASE_LOOKUPS


async def test_a_phrase_of_stop_words_only_is_not_looked_up() -> None:
    fake = Fake(chunks={"a": ["to be or not"]})
    out = await _run(fake, _matches("a"), phrases=["to be"])
    assert (out.contains[0].complete, out.contains[0].reason) == (False, "too_common")
    assert not [c for c in fake.calls if c[0] == "lexical"]


async def test_a_partial_lookup_never_reads_as_complete() -> None:
    fake = Fake(chunks={"a": ["gateway"]}, lookup_degraded=True, lookup_limit=50)
    out = await _run(fake, _matches("a"), phrases=["gateway"])
    assert not out.contains[0].complete and out.contains[0].reason == "lookup_incomplete"


@pytest.mark.parametrize("why", ["over_the_cap", "approximate", "count_failed"])
async def test_a_phrase_is_looked_up_inside_the_matches_whatever_the_ranking_path(why: str) -> None:
    """A lookup over the user's whole scope says it was full from chunks counted before the access check, so whether a phrase read
    "N" or "at least N" could depend on records the user cannot read. With matches, every lookup is narrowed to them."""

    class CountFails(Fake):
        async def count_points(self, vrids: list[str]) -> int:
            raise RuntimeError("busy")

    fake = (CountFails if why == "count_failed" else Fake)(
        chunks={"a": ["gateway"], "out": ["gateway"] * 5}, cap=0 if why == "over_the_cap" else 100, lookup_limit=3)
    out = await run_text_step(TextPart(phrases=["gateway"]), _matches("a"), fake, approximate=why == "approximate", limit=10)
    assert [c for c in fake.calls if c[0] == "lexical"] == [("lexical", "gateway", ("a",))]
    assert out.contains[0].count == 1 and out.contains[0].complete is (why != "approximate")


async def test_phrases_alone_count_no_points_so_a_slow_count_leaves_their_lookups_the_whole_deadline() -> None:
    class SlowCount(Fake):
        async def count_points(self, vrids: list[str]) -> int:
            await asyncio.sleep(10)
            return 1

    fake = SlowCount(chunks={"a": ["gateway"]})
    out = await run_text_step(TextPart(phrases=["gateway"]), _matches("a"), fake, limit=10, deadline_seconds=0.5)
    assert not [c for c in fake.calls if c[0] == "count"]
    assert out.contains[0].count == 1 and out.contains[0].complete


async def test_hidden_chunks_never_change_a_phrase_count_or_its_completeness() -> None:
    """Twins that differ only in records the user cannot read answer the same."""

    class Twin(Fake):
        hidden: int = 0

        async def lexical(self, word: str, vrids: list[str] | None) -> LexicalSearchResult:
            result = await super().lexical(word, vrids)
            if vrids is None and self.hidden:
                result.capped = [True]        # the store's limit reached by chunks the access check then drops
            return result

    answers = []
    for hidden in (0, 1):
        fake = Twin(chunks={"a": ["ERR_502 here"]}, cap=0, lookup_limit=50)
        fake.hidden = hidden
        answers.append((await _run(fake, _matches("a", "b"), phrases=["ERR_502"])).contains[0])
    assert answers[0] == answers[1]


async def test_a_long_list_of_matches_is_looked_up_in_parts_no_larger_than_the_cap() -> None:
    vrids = [f"v{i}" for i in range(10)]
    fake = Fake(chunks={v: ["gateway"] for v in vrids[:2]}, cap=4, lookup_limit=50)
    out = await _run(fake, _matches(*vrids), phrases=["gateway"])
    parts = [c[2] for c in fake.calls if c[0] == "lexical"]
    assert all(len(p) <= 4 for p in parts) and sorted(v for p in parts for v in p) == sorted(vrids)
    assert (out.contains[0].count, out.contains[0].complete) == (2, True)


async def test_without_a_filter_a_phrase_count_is_never_complete() -> None:
    fake = Fake(chunks={"a": ["gateway"], "b": ["gateway"]}, lookup_limit=50)
    out = await _run(fake, None, phrases=["gateway"])
    [count] = out.contains
    assert (count.count, count.complete, count.reason) == (2, False, "no_filter")


# ---- a busy store is not "too many" ----

async def test_a_store_too_busy_to_scan_exactly_leaves_the_ranking_undone_not_narrow_the_filter() -> None:
    fake = Fake(chunks={"a": ["x"], "b": ["y"]}, order=["out"], exact_state="busy")
    out = await _run(fake, _matches("a", "b"))
    assert (out.step, out.reason, out.ranked) == (ts.TextStep.DID_NOT_RUN, "busy", [])
    assert [c[3] for c in fake.calls if c[0] == "hybrid"] == [True], "no top-passages search in its place"


async def test_a_point_count_that_fails_leaves_the_ranking_undone() -> None:
    class CountFails(Fake):
        async def count_points(self, vrids: list[str]) -> int:
            raise TimeoutError

    fake = CountFails(chunks={"a": ["x"]}, order=["out"])
    out = await _run(fake, _matches("a"))
    assert (out.step, out.reason) == (ts.TextStep.DID_NOT_RUN, "busy")
    assert not [c for c in fake.calls if c[0] == "hybrid"]


async def test_text_step_logs_counts_and_enums_never_the_text(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger=ts.logger.name)
    fake = Fake(chunks={"a": ["secret project hydra"]}, order=["a"], lookup_limit=50)
    await run_text_step(TextPart(about="secret project hydra", phrases=["project hydra"]), _matches("a"), fake, limit=10)
    assert_not_logged(caplog.records, "hydra", "secret")


async def test_a_search_that_raises_leaves_the_ranking_undone_and_the_call_answers() -> None:
    class Raising(Fake):
        async def hybrid(self, query: str, vrids: list[str] | None, *, exact: bool, limit: int, dense_by: float | None = None) -> Hits:
            raise RuntimeError("store down")

    out = await _run(Raising(chunks={"a": ["x"]}), _matches("a"))
    assert (out.step, out.reason) == (ts.TextStep.DID_NOT_RUN, "failed")


async def test_a_match_that_is_not_searchable_is_never_counted_by_its_old_points() -> None:
    """Re-indexing a record written before its indexed copy was marked, or a copy sharing another's virtual record, leaves
    points behind; the text step reads only searchable matches, so a phrase count stays among them."""
    fake = Fake(chunks={"v1": ["the timeout again"], "v2": ["a timeout here"]}, order=["v1", "v2"])
    matches = [Match("r-done", "v1", True), Match("r-pending", "v2", False), Match("r-copy", "v1", False)]
    out = await run_text_step(TextPart(about="timeout", phrases=["timeout"]), matches, fake, limit=10)
    assert (out.contains[0].count, out.contains[0].complete) == (1, True)
    assert out.ranked == ["r-done"]


async def test_a_failed_part_lookup_ends_its_sibling_lookups_before_the_step_returns() -> None:
    """A lookup that fails while another part's lookup is pending must not leave that one running unowned after the step."""
    left_running: list[str] = []

    class Split(Fake):
        async def lexical(self, word: str, vrids: list[str] | None) -> LexicalSearchResult:
            if vrids == ["a"]:
                raise RuntimeError("down")
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                raise
            finally:
                left_running.append("ended")
            raise AssertionError("unreachable")

    fake = Split(chunks={"a": ["gateway"], "b": ["gateway"]}, cap=1, points=2)
    out = await run_text_step(TextPart.model_validate({"phrases": ["gateway"]}), _matches("a", "b"), fake, limit=10,
                              deadline_seconds=0.2)
    assert left_running == ["ended"]
    [phrase] = out.contains
    assert not phrase.complete


# ---- holders over the whole scope ----

async def test_with_no_filter_a_text_only_records_left_out_hold_is_not_counted_and_every_phrase_shares_one_read() -> None:
    fake = Fake(chunks={"a": ["gateway roadmap"], "b": ["gateway notes"], "c": ["roadmap old"]})
    reads: list[set[str]] = []

    async def keep(vrids: set[str]) -> set[str]:
        reads.append(set(vrids))
        return vrids - {"c"}

    out = await run_text_step(TextPart.model_validate({"phrases": ["gateway", "roadmap"]}), None, fake, keep_holders=keep)
    assert [(c.phrase, c.count, c.complete) for c in out.contains] == [("gateway", 2, False), ("roadmap", 1, False)]
    assert reads == [{"a", "b", "c"}]


async def test_holders_that_cannot_be_read_count_none_and_say_why() -> None:
    fake = Fake(chunks={"a": ["gateway"]})

    async def keep(vrids: set[str]) -> set[str]:
        raise RuntimeError("graph down")

    out = await run_text_step(TextPart.model_validate({"phrases": ["gateway"]}), None, fake, keep_holders=keep)
    assert [(c.count, c.complete, c.reason) for c in out.contains] == [(0, False, "lookup_failed")]


async def test_matches_already_filtered_never_ask_for_holders() -> None:
    fake = Fake(chunks={"a": ["gateway"]})

    async def keep(vrids: set[str]) -> set[str]:
        raise AssertionError("not called inside the matches")

    out = await run_text_step(TextPart.model_validate({"phrases": ["gateway"]}), _matches("a"), fake, keep_holders=keep)
    assert out.contains[0].count == 1


# ---- the embed's wait and the step's deadline ----

@dataclass
class Timed(Fake):
    """A store whose count and searches take time, on a clock only they move."""

    now: float = 1000.0
    count_takes: float = 0.25
    search_takes: float = 0.5

    async def count_points(self, vrids: list[str]) -> int:
        self.now += self.count_takes
        return await super().count_points(vrids)

    async def hybrid(self, query: str, vrids: list[str] | None, *, exact: bool, limit: int, dense_by: float | None = None) -> Hits:
        hits = await super().hybrid(query, vrids, exact=exact, limit=limit, dense_by=dense_by)
        self.now += self.search_takes
        return hits


async def test_time_spent_counting_the_matches_comes_off_the_embeds_wait_not_the_searches(monkeypatch: pytest.MonkeyPatch) -> None:
    """The count and the scope read come before the embed. Its wait ends early enough to search, or a ranking by words runs out
    of the deadline and the answer says the text step did not run."""
    fake = Timed(chunks={"a": ["x"]}, order=["a"])
    monkeypatch.setattr(ts, "time", SimpleNamespace(monotonic=lambda: fake.now))
    await _run(fake, _matches("a"))
    assert fake.dense_bys == [pytest.approx(1000.0 + ts.TEXT_DEADLINE_SECONDS - ts.TEXT_SEARCH_RESERVE_SECONDS)]
    assert ts.TEXT_EMBED_WAIT_SECONDS + ts.TEXT_SEARCH_RESERVE_SECONDS < ts.TEXT_DEADLINE_SECONDS


async def test_the_search_after_an_exact_refusal_does_not_wait_for_the_embed_a_second_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two waits of 2 s are the whole deadline: the second search of the same question keeps the first one's end."""
    fake = Timed(chunks={"a": ["x"]}, order=["a"], exact_state="refused", words_only=True)
    monkeypatch.setattr(ts, "time", SimpleNamespace(monotonic=lambda: fake.now))
    out = await _run(fake, _matches("a"))
    first, second = fake.dense_bys
    assert out.step is ts.TextStep.WORDS_ONLY
    first_wait_ends = 1000.0 + fake.count_takes + ts.TEXT_EMBED_WAIT_SECONDS
    # A wait begun again after the refusal would end `search_takes` later, still before the step's own limit.
    assert first_wait_ends + fake.search_takes < first
    assert second == pytest.approx(first_wait_ends)
