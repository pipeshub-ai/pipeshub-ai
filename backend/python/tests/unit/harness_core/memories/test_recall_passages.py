"""Memory v2 B2: ``recall_memories`` searches the person's earlier conversations through the packet's gated search, reranked.

Pinned here: only what the gate allows is served, dated and speaker-marked; the model's own dates narrow the search and
a passage outside them is marked; an outage or the deadline is "could not be checked", never "nothing found"; an
identical query, a round that adds nothing new and the per-run cap are each told so instead of serving the same results
again; the same inputs give the same answer, byte for byte; no words reach a log line.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import pytest

from harness_core.access.token_count import dense_tokens
from harness_core.logs import HarnessLog
from harness_core.memories import InMemoryMemorySource
from harness_core.memories.packet import (
    ANSWER_RULE,
    PacketCandidate,
    PacketOff,
    PacketUnavailable,
    Passage,
    SearchFound,
    render_passage,
)
from harness_core.memories.passage_recall import (
    PASSAGES_HEADER,
    SEARCH_LIMIT,
    PassageRecall,
)
from harness_core.memories.recall_tool import (
    CAP_NOTE,
    CHECK_UNAVAILABLE_NOTE,
    DATES_NOT_APPLIED,
    MAX_RECALL_CALLS,
    NOT_REPEATED_NOTE,
    NOTES_UNAVAILABLE,
    NOTES_UNDATED,
    NOTHING_FOUND,
    NOTHING_FOUND_ANYWHERE,
    NOTHING_NEW_NOTE,
    OWN_WORDS_LABEL,
    PASSAGES_OFF_NOTE,
    PASSAGES_UNAVAILABLE,
    REPEATED_NOTE,
    RecallMemoriesTool,
)
from harness_core.memories.types import RecalledMemory
from tests.support.log_capture import assert_not_logged

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import tzinfo

    from harness_core.memories.packet import SaidPeriod

LOG = HarnessLog.named("tests.recall_passages")
DAY = 86_400_000
T0 = 1_767_225_600_000  # 2026-01-01T00:00:00Z
SECRET = "the lakeside venue"


def _passage(n: int, text: str, *, day: int = 0, origin: str = "typed") -> Passage:
    return Passage(PacketCandidate(f"sha256:{n:064x}", 0, len(text)), text, "user", T0 + day * DAY, origin)


VENUE = _passage(1, f"We picked {SECRET} for the offsite.", day=3)
BUDGET = _passage(2, "The offsite budget is 40k.", day=1)
DATE = _passage(3, "The offsite is on 12 March.", day=5)
DENIED = _passage(4, "A statement the gate refuses for this run.", day=2)


class Gate:
    """A ``PacketHost``: memory on, serving only the passages whose key is in ``allowed``."""

    def __init__(self, passages: Sequence[Passage], *, allowed: set[str] | None = None) -> None:
        self.passages = {p.candidate: p for p in passages}
        self.allowed = allowed if allowed is not None else {c.content_key for c in self.passages}
        self.down = False
        self.off = False
        self.asked: list[list[PacketCandidate]] = []

    async def probe(self) -> int | None:
        if self.down:
            raise PacketUnavailable("down")
        return None if self.off else 5

    async def serve(self, candidates: Sequence[PacketCandidate]) -> Sequence[Passage]:
        self.asked.append(list(candidates))
        if self.down:
            raise PacketUnavailable("down")
        if self.off:
            raise PacketOff
        return [self.passages[c] for c in candidates if c in self.passages and c.content_key in self.allowed]


class Index:
    """A ``PacketSearch`` answering what it holds, best first; ``outside``: said outside any period asked for."""

    def __init__(
        self, found: Sequence[Passage], *, outcome: str = "results", complete: bool = True,
        outside: Sequence[Passage] = (),
    ) -> None:
        self.found = tuple(p.candidate for p in found)
        self.outcome = outcome
        self.complete = complete
        self.outside = frozenset(p.candidate for p in outside)
        self.asked: list[tuple[str, int, SaidPeriod | None]] = []
        self.delay = 0.0
        self.down = False

    async def search(self, query: str, seq: int, limit: int, *, said: SaidPeriod | None = None) -> SearchFound:
        self.asked.append((query, limit, said))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.down:
            raise PacketUnavailable("index down")
        return SearchFound(self.outcome, self.found[:limit], complete=self.complete,  # type: ignore[arg-type]
                           outside=self.outside if said is not None else frozenset())


class Ranker:
    def __init__(self, order: Sequence[int] | None = None, *, fail: bool = False, delay: float = 0.0) -> None:
        self.fixed = order
        self.fail = fail
        self.delay = delay
        self.asked: list[list[str]] = []

    async def order(self, query: str, texts: Sequence[str]) -> Sequence[int]:
        self.asked.append(list(texts))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise RuntimeError(f"reranker refused: {query}")
        return self.fixed if self.fixed is not None else list(reversed(range(len(texts))))


def _room_for_one() -> int:
    """A budget that holds the header and any one of the passages, never two."""
    costs = [dense_tokens(render_passage(p)) + 1 for p in (VENUE, BUDGET, DATE)]
    return dense_tokens(PASSAGES_HEADER) + max(costs) + min(costs) - 1


def _tool(
    gate: Gate, index: Index, *, ranker: Ranker | None = None, source: InMemoryMemorySource | None = None,
    zone: tzinfo | None = None, given: set[str] | None = None, budget: int = 2_000, deadline_s: float = 5.0,
) -> tuple[RecallMemoriesTool, list[dict[str, Any]]]:
    labels: list[dict[str, Any]] = []
    recall = PassageRecall(gate, index, ranker=ranker, zone=zone, log=LOG, budget=budget, deadline_s=deadline_s,
                           rerank_s=0.05)
    return RecallMemoriesTool(source, labels, zone=zone, passages=recall, given=given or set()), labels


async def test_b2_serves_only_what_the_gate_allows_dated_and_speaker_marked_in_time_order() -> None:
    gate = Gate([VENUE, BUDGET, DENIED], allowed={VENUE.candidate.content_key, BUDGET.candidate.content_key})
    index = Index([VENUE, DENIED, BUDGET])
    tool, labels = _tool(gate, index)
    out = await tool.execute(query="what did we decide about the offsite")
    text = str(out.data)
    assert out.success and text.startswith(PASSAGES_HEADER)
    assert DENIED.text not in text, "what the gate refused is never served"
    assert "refuses" not in text and "withheld" not in text, "nothing is said about what the gate refused"
    budget_at, venue_at = text.index("40k"), text.index(SECRET)
    assert budget_at < venue_at, "shown in the order they were said"
    assert '<passage said="2026-01-02" speaker="user" origin="typed">' in text
    assert index.asked == [("what did we decide about the offsite", SEARCH_LIMIT, None)]
    assert labels == [
        {"skill": "memory:" + BUDGET.candidate.ref, "label": OWN_WORDS_LABEL},
        {"skill": "memory:" + VENUE.candidate.ref, "label": OWN_WORDS_LABEL},
    ], "each passage's reference is noted, so the session reads private and a redaction can find the copy"


async def test_b2_a_gate_that_allows_nothing_is_never_a_leak_and_reads_as_nothing_found() -> None:
    gate = Gate([DENIED], allowed=set())
    tool, labels = _tool(gate, Index([DENIED]))
    out = await tool.execute(query="the refused statement")
    assert out.data == NOTHING_FOUND_ANYWHERE
    assert labels == []


async def test_b2_the_models_dates_narrow_the_search_in_the_persons_zone_and_outside_passages_are_marked() -> None:
    zone = ZoneInfo("Asia/Kolkata")
    index = Index([VENUE, BUDGET], outside=[BUDGET])
    tool, _ = _tool(Gate([VENUE, BUDGET]), index, zone=zone, source=InMemoryMemorySource())
    out = await tool.execute(query="offsite", said_from="2026-01-03", said_to="2026-01-04")
    start = T0 + 2 * DAY - 19_800_000  # 2026-01-03T00:00 in Kolkata (UTC+5:30)
    assert index.asked[0][2] == (start, start + 2 * DAY), "both days whole, the end open"
    text = str(out.data)
    assert '<passage said="2026-01-02" speaker="user" origin="typed" period="outside">' in text
    assert f'origin="typed">We picked {SECRET}' in text, "a passage inside the dates is not marked"
    assert NOTES_UNDATED in text and "Dates were read in Asia/Kolkata time." in text
    one_side = await tool.execute(query="offsite budget", said_to="2026-01-01")
    assert index.asked[-1][2] == (None, T0 + DAY - 19_800_000), "either bound alone is valid"
    assert one_side.success


async def test_b2_without_a_zone_dates_are_utc_and_said_so() -> None:
    index = Index([VENUE])
    tool, _ = _tool(Gate([VENUE]), index)
    out = await tool.execute(query="venue", said_from="2026-01-04")
    assert index.asked[0][2] == (T0 + 3 * DAY, None)
    assert "Dates were read in UTC time." in str(out.data)


async def test_b2_dates_that_cannot_apply_are_said_not_applied_never_ignored_silently() -> None:
    labels: list[dict[str, Any]] = []
    note = RecalledMemory("mem-1", "user", "fact", "Plans the offsite.", {"complete": True, "sources": []})
    tool = RecallMemoriesTool(InMemoryMemorySource(findable=[note]), labels)
    out = await tool.execute(query="offsite", said_from="2026-01-01")
    assert DATES_NOT_APPLIED in str(out.data)


@pytest.mark.parametrize(
    "args",
    [{"said_from": "last week"}, {"said_to": "2026-13-01"}, {"said_from": 20260101},
     {"said_from": "2026-02-01", "said_to": "2026-01-01"}],
)
async def test_b2_a_date_the_model_did_not_write_as_a_date_is_refused_and_costs_no_call(args: dict[str, Any]) -> None:
    index = Index([VENUE])
    tool, _ = _tool(Gate([VENUE]), index)
    for _ in range(MAX_RECALL_CALLS + 1):
        out = await tool.execute(query="venue", **args)
        assert not out.success and out.error_code == "invalid_call"
    assert index.asked == [], "code never resolves a phrase into dates"
    assert (await tool.execute(query="venue")).success
    assert len(index.asked) == 1, "refused calls do not count towards the cap"


async def test_b2_an_identical_query_after_a_full_answer_is_told_so_and_not_searched_again() -> None:
    index = Index([VENUE])
    tool, labels = _tool(Gate([VENUE]), index)
    first = await tool.execute(query="The  Venue")
    again = await tool.execute(query="the venue ")
    assert SECRET in str(first.data)
    assert again.data == REPEATED_NOTE
    assert len(index.asked) == 1
    assert len(labels) == 1
    other_dates = await tool.execute(query="the venue", said_from="2026-01-01")
    assert len(index.asked) == 2, "the same words with other dates are another search"
    assert str(other_dates.data).startswith(NOTHING_NEW_NOTE)


async def test_b2_an_identical_query_after_an_outage_searches_again() -> None:
    gate = Gate([VENUE])
    index = Index([VENUE])
    tool, _ = _tool(gate, index)
    gate.down = True
    assert (await tool.execute(query="venue")).data["note"] == CHECK_UNAVAILABLE_NOTE
    gate.down = False
    out = await tool.execute(query="venue")
    assert SECRET in str(out.data)


async def test_b2_a_round_that_adds_nothing_new_says_so_and_serves_nothing_again() -> None:
    index = Index([VENUE, BUDGET])
    tool, labels = _tool(Gate([VENUE, BUDGET]), index)
    _ = await tool.execute(query="offsite")
    out = await tool.execute(query="what about the offsite plans")
    assert out.data == NOTHING_NEW_NOTE
    assert len(labels) == 2
    index.found = (DATE.candidate, VENUE.candidate)
    gate = tool._passages._host  # type: ignore[union-attr]
    gate.passages[DATE.candidate] = DATE
    gate.allowed.add(DATE.candidate.content_key)
    partly = await tool.execute(query="offsite date")
    text = str(partly.data)
    assert "12 March" in text and SECRET not in text, "only the new passage"


async def test_b2_passages_the_runs_packet_gave_are_not_served_again() -> None:
    index = Index([VENUE, BUDGET])
    given = {"packet:header", VENUE.candidate.ref}
    tool, _ = _tool(Gate([VENUE, BUDGET]), index, given=given)
    out = await tool.execute(query="offsite")
    assert SECRET not in str(out.data) and "40k" in str(out.data)
    given.add(BUDGET.candidate.ref)
    assert (await tool.execute(query="offsite budget")).data == NOTHING_NEW_NOTE


async def test_b2_kept_notes_already_shown_are_not_repeated_and_the_answer_says_so() -> None:
    note = RecalledMemory("mem-1", "user", "fact", "Plans the offsite.", {"complete": True, "sources": []})
    index = Index([VENUE])
    tool, _ = _tool(Gate([VENUE]), Index([]), source=InMemoryMemorySource(findable=[note]))
    _ = await tool.execute(query="offsite")
    tool._passages._search = index  # type: ignore[union-attr]
    out = await tool.execute(query="offsite venue")
    text = str(out.data)
    assert SECRET in text and "Plans the offsite." not in text and NOT_REPEATED_NOTE in text


async def test_b2_the_per_run_cap_stops_searching() -> None:
    index = Index([VENUE])
    tool, _ = _tool(Gate([VENUE]), index)
    for n in range(MAX_RECALL_CALLS):
        assert (await tool.execute(query=f"venue {n}")).success
    out = await tool.execute(query="one more")
    assert out.success and out.data == CAP_NOTE
    assert len(index.asked) == MAX_RECALL_CALLS


@pytest.mark.parametrize("where", ["probe", "index", "deadline"])
async def test_b2_an_outage_is_never_nothing_found_and_logs_no_words(where: str, caplog: pytest.LogCaptureFixture) -> None:
    gate, index = Gate([VENUE]), Index([VENUE])
    tool, labels = _tool(gate, index, deadline_s=0.05)
    gate.down = where == "probe"
    index.down = where == "index"
    index.delay = 1.0 if where == "deadline" else 0.0
    with caplog.at_level(logging.DEBUG):
        out = await tool.execute(query=f"where is {SECRET}")
    assert out.data == {"outcome": "incomplete", "reasons": ["check_unavailable"], "items": [], "note": CHECK_UNAVAILABLE_NOTE}
    assert out.data != NOTHING_FOUND_ANYWHERE
    assert labels == []
    assert_not_logged(caplog.records, SECRET)


async def test_b2_kept_notes_still_answer_when_passages_cannot_be_checked() -> None:
    note = RecalledMemory("mem-1", "user", "fact", "Plans the offsite.", {"complete": True, "sources": []})
    gate = Gate([VENUE])
    gate.down = True
    tool, _ = _tool(gate, Index([VENUE]), source=InMemoryMemorySource(findable=[note]))
    out = await tool.execute(query="offsite")
    text = str(out.data)
    assert "Plans the offsite." in text and PASSAGES_UNAVAILABLE in text
    gate.down = False
    again = await tool.execute(query="offsite")
    assert SECRET in str(again.data), "a partly unavailable answer is not memoised"


async def test_b2_a_lagging_index_with_nothing_is_incomplete_never_nothing_found() -> None:
    tool, _ = _tool(Gate([]), Index([], outcome="incomplete", complete=False))
    out = await tool.execute(query="venue")
    assert out.data["note"] == CHECK_UNAVAILABLE_NOTE


async def test_b2_memory_off_for_the_run_gives_no_passage_section() -> None:
    gate = Gate([VENUE])
    gate.off = True
    note = RecalledMemory("mem-1", "user", "fact", "Plans the offsite.", {"complete": True, "sources": []})
    tool, labels = _tool(gate, Index([VENUE]), source=InMemoryMemorySource(findable=[note]))
    out = await tool.execute(query="offsite")
    assert SECRET not in str(out.data) and PASSAGES_HEADER not in str(out.data)
    assert labels == [{"skill": "memory:mem-1", "label": {"complete": True, "sources": []}}]


async def test_b2_rerank_decides_which_passages_fit_the_budget() -> None:
    index = Index([VENUE, BUDGET, DATE])
    one = _room_for_one()
    fused, _ = _tool(Gate([VENUE, BUDGET, DATE]), index, budget=one)
    assert SECRET in str((await fused.execute(query="offsite")).data)
    ranker = Ranker([2, 0, 1])
    reranked, _ = _tool(Gate([VENUE, BUDGET, DATE]), Index([VENUE, BUDGET, DATE]), ranker=ranker, budget=one)
    text = str((await reranked.execute(query="offsite")).data)
    assert "12 March" in text and SECRET not in text
    assert ranker.asked == [[VENUE.text, BUDGET.text, DATE.text]], "the ranker scores the gated words, at most 50"


@pytest.mark.parametrize("ranker", [Ranker(fail=True), Ranker(delay=1.0), Ranker([7, -1])])
async def test_b2_a_ranker_that_fails_or_runs_late_keeps_the_fused_order(
    ranker: Ranker, caplog: pytest.LogCaptureFixture,
) -> None:
    one = _room_for_one()
    tool, _ = _tool(Gate([VENUE, BUDGET]), Index([VENUE, BUDGET]), ranker=ranker, budget=one)
    with caplog.at_level(logging.DEBUG):
        out = await tool.execute(query=f"offsite {SECRET}")
    assert SECRET in str(out.data), "rerank never fails a search"
    assert_not_logged(caplog.records, SECRET)


async def test_b2_the_same_inputs_give_the_same_answer_byte_for_byte() -> None:
    def run() -> RecallMemoriesTool:
        return _tool(Gate([VENUE, BUDGET, DATE]), Index([DATE, VENUE, BUDGET]), ranker=Ranker([1, 0, 2]),
                     zone=ZoneInfo("Europe/Berlin"))[0]

    first = await run().execute(query="offsite", said_from="2026-01-01")
    second = await run().execute(query="offsite", said_from="2026-01-01")
    assert first.data == second.data


async def test_b2_a_tool_with_neither_notes_nor_passages_is_never_built() -> None:
    with pytest.raises(ValueError, match="notes or passages"):
        RecallMemoriesTool(None, [])


async def test_b2_kept_notes_only_still_answers_as_before() -> None:
    tool = RecallMemoriesTool(InMemoryMemorySource(findable=[]), [])
    assert (await tool.execute(query="kafka")).data == NOTHING_FOUND


async def test_b2_results_the_index_could_not_vouch_for_are_shown_but_never_remembered_as_answered() -> None:
    index = Index([VENUE], complete=False)
    tool, _ = _tool(Gate([VENUE, BUDGET]), index)
    assert SECRET in str((await tool.execute(query="offsite")).data)
    index.found, index.complete = (VENUE.candidate, BUDGET.candidate), True
    again = await tool.execute(query="offsite")
    assert len(index.asked) == 2, "a lagging search is searched again once asked again"
    assert "40k" in str(again.data)


async def test_b2_partial_results_are_shown_with_the_unchecked_notice_and_full_results_without_it() -> None:
    partial, _ = _tool(Gate([VENUE]), Index([VENUE], complete=False))
    text = str((await partial.execute(query="offsite")).data)
    assert SECRET in text and text.endswith(PASSAGES_UNAVAILABLE), "the passages stand, followed by the notice"
    full, _ = _tool(Gate([VENUE]), Index([VENUE]))
    text = str((await full.execute(query="offsite")).data)
    assert SECRET in text and PASSAGES_UNAVAILABLE not in text


async def test_b2_memory_off_with_nothing_else_says_so_and_stays_searchable() -> None:
    gate = Gate([VENUE])
    gate.off = True
    index = Index([VENUE])
    tool, labels = _tool(gate, index)
    out = await tool.execute(query="venue", said_from="2026-01-01")
    assert out.data == f"{PASSAGES_OFF_NOTE}\n\n{DATES_NOT_APPLIED}"
    assert out.data != NOTHING_FOUND_ANYWHERE, "an unsearched section is never an absence"
    gate.off = False
    assert SECRET in str((await tool.execute(query="venue", said_from="2026-01-01")).data)
    assert labels == [{"skill": "memory:" + VENUE.candidate.ref, "label": OWN_WORDS_LABEL}]


async def test_b2_answers_without_results_still_say_how_the_dates_were_read() -> None:
    notes_only = RecallMemoriesTool(InMemoryMemorySource(findable=[]), [])
    assert (await notes_only.execute(query="kafka", said_from="2026-01-01")).data == f"{NOTHING_FOUND}\n\n{DATES_NOT_APPLIED}"
    tool, _ = _tool(Gate([VENUE]), Index([VENUE]), given={VENUE.candidate.ref})
    out = await tool.execute(query="venue", said_to="2026-01-31")
    assert out.data == f"{NOTHING_NEW_NOTE}\n\nDates were read in UTC time."


@pytest.mark.parametrize("args", [{"said_from": "1969-01-01", "said_to": "1969-01-01"}, {"said_to": "1969-12-31"}])
async def test_b2_dates_before_any_said_time_are_refused_and_cost_no_call(args: dict[str, Any]) -> None:
    index = Index([VENUE])
    tool, _ = _tool(Gate([VENUE]), index)
    out = await tool.execute(query="venue", **args)
    assert not out.success and out.error_code == "invalid_call" and "1970" in str(out.error)
    assert index.asked == [] and tool._calls == 0


async def test_b2_the_last_representable_day_leaves_the_end_open() -> None:
    index = Index([VENUE])
    tool, _ = _tool(Gate([VENUE]), index)
    out = await tool.execute(query="venue", said_from="2026-01-01", said_to="9999-12-31")
    assert out.success and index.asked[0][2] == (T0, None)


async def test_b2_only_passages_a_request_s_notes_were_resolved_with_count_as_given() -> None:
    from harness_core.memories.packet import (
        GivenPassages,
        MemoryPacketResolver,
        RoutedNoteResolver,
    )

    class Standing:
        down = False

        async def resolve(self, refs: Sequence[str]) -> dict[str, str]:
            if self.down:
                raise RuntimeError("standing memory down")
            return dict.fromkeys(refs, "note")

    given: set[str] = set()
    gate = Gate([VENUE, BUDGET], allowed={VENUE.candidate.content_key})
    passages, standing = MemoryPacketResolver(gate), Standing()
    notes = GivenPassages(RoutedNoteResolver([(passages.handles, passages), (lambda _ref: True, standing)]), given)
    refs = ["packet:header", VENUE.candidate.ref, BUDGET.candidate.ref, "memory:m1"]
    gate.down = True
    with pytest.raises(PacketUnavailable):
        await notes.resolve(refs)
    assert given == set(), "a note that could not be resolved gave the model nothing"
    gate.down, standing.down = False, True
    with pytest.raises(RuntimeError):
        await notes.resolve(refs)
    assert given == set(), "the packet resolved but the request's notes did not: the kernel shows none of them"
    standing.down = False
    texts = await notes.resolve(refs)
    assert given == {VENUE.candidate.ref} and BUDGET.candidate.ref not in texts, "a withdrawn passage was not given"


async def test_b2_two_calls_of_one_turn_never_give_the_same_passage_twice() -> None:
    release, both_in = asyncio.Event(), asyncio.Event()
    arrived: list[str] = []

    class Slow(Index):
        async def search(self, query: str, seq: int, limit: int, *, said: SaidPeriod | None = None) -> SearchFound:
            # Both calls snapshot what was shown before either search answers: the race the answer must recheck.
            arrived.append(query)
            if len(arrived) == 2:
                both_in.set()
            await release.wait()
            return await super().search(query, seq, limit, said=said)

    tool, labels = _tool(Gate([VENUE]), Slow([VENUE]))
    first = asyncio.create_task(tool.execute(query="the venue"))
    second = asyncio.create_task(tool.execute(query="where is the offsite"))
    await both_in.wait()
    release.set()
    answers = [str((await first).data), str((await second).data)]
    assert sum(SECRET in a for a in answers) == 1
    assert NOTHING_NEW_NOTE in answers
    assert labels == [{"skill": "memory:" + VENUE.candidate.ref, "label": OWN_WORDS_LABEL}]


async def test_b2_kept_notes_that_do_not_answer_in_time_are_unchecked_never_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from harness_core.memories import recall_tool

    class Hanging(InMemoryMemorySource):
        async def search(self, query: str) -> list[RecalledMemory]:  # type: ignore[override]
            await asyncio.Event().wait()
            return []

    monkeypatch.setattr(recall_tool, "DEADLINE_S", 0.05)
    tool, _ = _tool(Gate([VENUE]), Index([VENUE]), source=Hanging())
    out = await tool.execute(query="venue")
    text = str(out.data)
    assert SECRET in text and NOTES_UNAVAILABLE in text, "passages that arrived in time are kept"


async def test_b2_a_search_the_index_could_not_vouch_for_is_never_nothing_new() -> None:
    index = Index([VENUE], complete=False)
    tool, _ = _tool(Gate([VENUE]), index)
    assert SECRET in str((await tool.execute(query="venue")).data)
    out = await tool.execute(query="the offsite venue")
    assert out.data == {"outcome": "incomplete", "reasons": ["check_unavailable"], "items": [], "note": CHECK_UNAVAILABLE_NOTE}


async def test_b2_answers_are_shown_under_the_rule_for_them_and_the_person_s_words_alone_read_as_before() -> None:
    """Memory v2, answer passages: a passage of the assistant's answer comes with the rule that it is not the person's
    claim; a result of the person's words alone carries the header unchanged, byte for byte."""
    answer = Passage(PacketCandidate(f"sha256:{9:064x}", 0, 30), "I suggested the lakeside venue", "assistant", T0, "unknown")
    tool, _ = _tool(Gate([answer, BUDGET]), Index([answer, BUDGET]))
    out = await tool.execute(query="offsite")
    text = str(out.data)
    assert out.success and text.startswith(f"{PASSAGES_HEADER} {ANSWER_RULE}")
    assert 'speaker="assistant" origin="answer"' in text
    plain, _ = _tool(Gate([BUDGET]), Index([BUDGET]))
    words = str((await plain.execute(query="offsite")).data)
    assert words.startswith(PASSAGES_HEADER + "\n") and ANSWER_RULE not in words


async def test_b2_when_no_answer_fits_the_rule_s_room_goes_back_to_the_person_s_words() -> None:
    """Review of #9236: an answer that is ranked but not chosen leaves the header without its rule, and the person's
    words get the room the rule would have taken, as before answers were served."""
    words = [_passage(30 + n, "word " * 60 + str(n), day=n) for n in range(5)]
    answer = Passage(PacketCandidate(f"sha256:{99:064x}", 0, 1600), "answer " * 228, "assistant", T0, "unknown")
    # Room for the header and all five of the person's passages, not for the answer's rule as well.
    budget = dense_tokens(PASSAGES_HEADER) + sum(dense_tokens(render_passage(p)) + 1 for p in words) + 2
    assert budget < dense_tokens(f"{PASSAGES_HEADER} {ANSWER_RULE}") + sum(dense_tokens(render_passage(p)) + 1 for p in words)
    tool, _ = _tool(Gate([*words, answer]), Index([*words, answer]), budget=budget)
    recall = PassageRecall(Gate([*words, answer]), Index([*words, answer]), log=LOG, budget=budget)
    found = await recall.find("offsite")
    assert found.packet is not None and len(found.packet.shown) == 5
    assert found.packet.truncated, "an answer found and left out still counts as cut"
    text = str((await tool.execute(query="offsite")).data)
    assert ANSWER_RULE not in text and "answer answer" not in text
    assert all(f"word {n}" in text for n in range(5)), "all five of the person's passages fit, as before answers"
