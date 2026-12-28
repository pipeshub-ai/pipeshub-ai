"""Memory v2 B1: the pre-run memory packet. Passages the search found and the gate allows reach the model as a resolved
note of their own, dated and speaker-marked in time order within a token budget; an outage or the deadline is the fixed
"could not be checked" note, never "nothing remembered"; the journal holds references and a hash, never the words."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import pytest

from harness_core.access.token_count import dense_tokens
from harness_core.context.notes import (
    MISSING_NOTE_ITEM,
    RESOLVED_NOTES_FOLD_VERSION,
    UNAVAILABLE_NOTE_ITEM,
    note_message,
)
from harness_core.logs import HarnessLog
from harness_core.memories.packet import (
    ANSWER_SHARE,
    NONE_NOTE,
    PACKET_HEADER,
    PACKET_HEADER_REF,
    PACKET_SLOT,
    MemoryPacketResolver,
    MemoryPacketStep,
    PacketCandidate,
    PacketContextHost,
    PacketContextShaper,
    PacketOff,
    PacketUnavailable,
    Passage,
    RoutedNoteResolver,
    SearchFound,
    choose,
    gave_passages,
    packet_note,
    packet_query,
    render_passage,
)
from harness_core.memories.unavailable import UNAVAILABLE_NOTE
from harness_core.testing.durable_ports import PassThroughTurnShaper
from harness_core.testing.run_spec import minimal_run_spec
from tests.support.log_capture import assert_not_logged
from tests.unit.harness_core.context.kernel_support import Host, answered, compiler
from tests.unit.harness_core.context.test_resolved_notes import _journal_text
from tests.unit.harness_core.durable.support import World, scripted

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from harness_core.kernel.durable.ports import ModelCall

LOG = HarnessLog.named("tests.memory_packet")
DAY = 86_400_000
T0 = 1_767_225_600_000  # 2026-01-01T00:00:00Z
KEY = "a" * 64


def _passage(n: int, text: str, *, speaker: str = "user", day: int = 0, origin: str = "unknown") -> Passage:
    return Passage(PacketCandidate(f"{n:064x}", 0, len(text)), text, speaker, T0 + day * DAY, origin)


class Gate:
    """A ``PacketHost``: memory on with ``seq``, serving only the passages in ``allowed`` (by content key)."""

    def __init__(self, passages: Sequence[Passage], *, allowed: set[str] | None = None, seq: int | None = 5) -> None:
        self.passages = {p.candidate: p for p in passages}
        self.allowed = allowed if allowed is not None else {c.content_key for c in self.passages}
        self.seq = seq
        self.down: str | None = None
        self.off_on_serve = False
        self.asked: list[list[PacketCandidate]] = []

    async def probe(self) -> int | None:
        if self.down == "probe":
            raise PacketUnavailable("down")
        return self.seq

    async def serve(self, candidates: Sequence[PacketCandidate]) -> Sequence[Passage]:
        self.asked.append(list(candidates))
        if self.down == "serve":
            raise PacketUnavailable("down")
        if self.off_on_serve:
            raise PacketOff
        return [self.passages[c] for c in candidates if c in self.passages and c.content_key in self.allowed]


class Index:
    """A ``PacketSearch`` answering the candidates it holds, best first."""

    def __init__(self, found: Sequence[Passage], outcome: str = "results", *, complete: bool = True) -> None:
        self.found = SearchFound(outcome, tuple(p.candidate for p in found), complete=complete)  # type: ignore[arg-type]
        self.queries: list[tuple[str, int]] = []
        self.delay = 0.0
        self.down = False

    async def search(self, query: str, seq: int, limit: int) -> SearchFound:
        self.queries.append((query, seq))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.down:
            raise PacketUnavailable("index down")
        return SearchFound(self.found.outcome, self.found.candidates[:limit], complete=self.found.complete)


VENUE = _passage(1, "We picked the lakeside venue for the offsite.", day=3)
DATE = _passage(2, "The offsite is on the 14th of March.", day=1, origin="typed")
ANSWER = _passage(3, "You said the lakeside venue holds 40 people.", speaker="assistant", day=2)
BOB = _passage(4, "Bob's private note about his salary.", day=4)


def _step(gate: Gate, index: Index, **kw: Any) -> MemoryPacketStep:  # noqa: ANN401
    return MemoryPacketStep(gate, index, run_id="run-1", log=LOG, **kw)


async def test_pk1_the_packet_is_a_note_of_references_in_time_order_and_holds_no_words() -> None:
    gate = Gate([VENUE, DATE])
    slot = await _step(gate, Index([VENUE, DATE])).run("where is the offsite?")
    assert isinstance(slot, dict) and slot["outcome"] == "results"
    note = packet_note(slot)
    assert note is not None and note.key == "memory.packet.run-1"
    # Said on day 1 then day 3: time order, whatever the rank.
    assert note.refs == (PACKET_HEADER_REF, DATE.candidate.ref, VENUE.candidate.ref)
    assert "lakeside" not in json.dumps(slot) and "14th" not in json.dumps(slot)
    assert "text" not in slot, "a packet with results carries no fixed note"
    assert gave_passages(slot)


async def test_pk2_the_gate_decides_nothing_it_refuses_is_served_or_named() -> None:
    gate = Gate([VENUE, BOB], allowed={VENUE.candidate.content_key})
    slot = await _step(gate, Index([BOB, VENUE])).run("salary")
    note = packet_note(slot)
    assert note is not None and note.refs == (PACKET_HEADER_REF, VENUE.candidate.ref)
    assert BOB.candidate.content_key not in json.dumps(slot)
    assert set(slot) <= {"outcome", "note", "tokens", "truncated"}, "no withheld count or reason"


@pytest.mark.parametrize("where", ["probe", "serve", "search"])
async def test_pk3_an_outage_is_the_fixed_could_not_be_checked_note_never_nothing(where: str) -> None:
    gate, index = Gate([VENUE]), Index([VENUE])
    if where == "search":
        index.down = True
    else:
        gate.down = where
    slot = await _step(gate, index).run("venue?")
    assert slot == {"outcome": "incomplete", "text": UNAVAILABLE_NOTE}
    assert not gave_passages(slot)


async def test_pk4_a_search_past_the_deadline_is_could_not_be_checked() -> None:
    index = Index([VENUE])
    index.delay = 1.0
    slot = await _step(Gate([VENUE]), index, deadline_s=0.05).run("venue?")
    assert slot == {"outcome": "incomplete", "text": UNAVAILABLE_NOTE}


async def test_pk5_memory_off_gives_the_model_nothing_and_searches_nothing() -> None:
    index = Index([VENUE])
    slot = await _step(Gate([VENUE], seq=None), index).run("venue?")
    assert slot == {"outcome": "off"}
    assert index.queries == []


async def test_pk5b_memory_turned_off_after_the_probe_is_off_never_nothing_found() -> None:
    gate = Gate([VENUE])
    gate.off_on_serve = True
    assert await _step(gate, Index([VENUE])).run("venue?") == {"outcome": "off"}
    # A note resolved while memory is off reads its passages as withdrawn (the kernel's marker), the header kept.
    texts = await MemoryPacketResolver(gate).resolve([PACKET_HEADER_REF, VENUE.candidate.ref])
    assert texts == {PACKET_HEADER_REF: PACKET_HEADER}


async def test_pk6b_passages_the_gate_allowed_that_the_budget_cannot_hold_are_not_nothing_found() -> None:
    huge = _passage(7, "a passage far longer than the packet's budget " * 200)
    slot = await _step(Gate([huge]), Index([huge])).run("x")
    assert slot == {"outcome": "incomplete", "text": UNAVAILABLE_NOTE}


async def test_pk6_none_only_when_the_index_vouched_for_the_whole_search() -> None:
    assert await _step(Gate([]), Index([], "none")).run("x") == {"outcome": "none", "text": NONE_NOTE}
    # Found something the gate refused, on a caught-up index: nothing new, said as none.
    assert (await _step(Gate([BOB], allowed=set()), Index([BOB])).run("x"))["outcome"] == "none"  # type: ignore[index]
    # The same on a lagging index (or a leg down) is not none.
    lagging = Index([BOB], complete=False)
    assert await _step(Gate([BOB], allowed=set()), lagging).run("x") == {"outcome": "incomplete", "text": UNAVAILABLE_NOTE}
    assert await _step(Gate([]), Index([], "incomplete")).run("x") == {"outcome": "incomplete", "text": UNAVAILABLE_NOTE}


async def test_pk7_the_budget_keeps_whole_passages_the_person_s_own_words_first() -> None:
    long_answer = _passage(9, "an assistant answer " * 40, speaker="assistant", day=0)
    mine = [_passage(10 + n, f"my own words number {n} about the plan", day=n + 1) for n in range(6)]
    budget = dense_tokens(PACKET_HEADER) + sum(dense_tokens(render_passage(p)) + 1 for p in mine[:4])
    packet = choose([long_answer, *mine], budget)
    assert [p.candidate.content_key for p in packet.shown] == [p.candidate.content_key for p in mine[:4]]
    assert packet.truncated and 0 < packet.tokens <= budget
    # A passage is never cut: each one shown is whole.
    assert all(p.text.endswith("about the plan") for p in packet.shown)
    roomy = choose([ANSWER, VENUE], 10_000)
    assert [p.speaker for p in roomy.shown] == ["assistant", "user"], "shown in time order once chosen"


async def test_pk7b_answers_take_at_most_half_the_budget_before_the_person_s_words_then_fill_what_is_left() -> None:
    """Memory v2, answer passages: ranked above the person's words, answers still leave them half the budget; with
    room to spare, a second pass gives it to answers; with no answer, the person's words by rank as before."""
    answers = [_passage(20 + n, f"the assistant answered point {n} of the plan in detail", speaker="assistant", day=n)
               for n in range(6)]
    mine = [_passage(30 + n, f"my own words number {n} about the plan", day=n) for n in range(6)]
    cost = {p: dense_tokens(render_passage(p)) + 1 for p in (*answers, *mine)}
    budget = dense_tokens(PACKET_HEADER) + 4 * max(cost.values())
    packet = choose([*answers, *mine], budget)
    spent = sum(cost[p] for p in packet.shown if p.speaker == "assistant")
    assert spent <= budget * ANSWER_SHARE and any(p.speaker == "user" for p in packet.shown)
    assert packet.tokens <= budget
    roomy = choose([*answers[:2], mine[0]], 10_000)
    assert len(roomy.shown) == 3, "the second pass fills what the person's words left"
    tight = dense_tokens(PACKET_HEADER) + cost[mine[0]] + cost[answers[0]] + 2
    filled = choose([answers[0], mine[0], answers[1]], tight)
    assert {p.speaker for p in filled.shown} == {"user", "assistant"}
    words_only = choose(mine, budget)
    assert [p.candidate for p in words_only.shown] == sorted(
        (p.candidate for p in mine[: len(words_only.shown)]), key=lambda c: c.content_key)


async def test_pk7c_an_answer_renders_as_the_assistant_s_never_as_text_of_unrecorded_origin() -> None:
    answer = _passage(40, "I suggested the lakeside venue", speaker="assistant")
    assert render_passage(answer) == (
        '<passage said="2026-01-01" speaker="assistant" origin="answer">I suggested the lakeside venue</passage>'
    )
    assert 'origin="not recorded"' in render_passage(_passage(41, "my words"))


async def test_pk8_the_same_inputs_give_the_same_slot_byte_for_byte() -> None:
    slots = [await _step(Gate([VENUE, DATE, ANSWER]), Index([ANSWER, VENUE, DATE])).run("offsite") for _ in range(3)]
    assert len({json.dumps(s, sort_keys=True) for s in slots}) == 1


async def test_pk9_a_passage_the_conversation_was_given_before_is_not_given_again() -> None:
    gate = Gate([VENUE, DATE])
    slot = await _step(gate, Index([VENUE, DATE])).run_after_notes("offsite", ["memory:header", VENUE.candidate.ref])
    note = packet_note(slot)
    assert note is not None and note.refs == (PACKET_HEADER_REF, DATE.candidate.ref)
    assert gate.asked == [[DATE.candidate]]


async def test_pk9b_another_passage_of_a_message_given_before_may_be_given_but_not_one_inside_it() -> None:
    text = "First we booked the lakeside venue. Then we agreed the offsite is on the 14th of March."
    key = "e" * 64
    whole = Passage(PacketCandidate(key, 0, len(text)), text, "user", T0, "unknown")
    first = Passage(PacketCandidate(key, 0, 35), text[:35], "user", T0, "unknown")
    second = Passage(PacketCandidate(key, 36, len(text)), text[36:], "user", T0, "unknown")
    gate = Gate([whole, first, second])
    slot = await _step(gate, Index([second, first])).run_after_notes("offsite", [PACKET_HEADER_REF, first.candidate.ref])
    note = packet_note(slot)
    assert note is not None and note.refs == (PACKET_HEADER_REF, second.candidate.ref)
    # The whole message was given: none of its spans is given again.
    gate.asked.clear()
    slot = await _step(gate, Index([second, first])).run_after_notes("offsite", [PACKET_HEADER_REF, whole.candidate.ref])
    assert slot == {"outcome": "none", "text": NONE_NOTE} and gate.asked == []


async def test_pk10_the_query_is_the_request_and_the_person_s_previous_message() -> None:
    index = Index([])
    await _step(Gate([]), index, previous="we are planning the offsite").run("where is it?")
    assert index.queries == [("we are planning the offsite\nwhere is it?", 5)]
    assert packet_query("only this", None) == "only this"


async def test_pk11_a_line_says_the_day_in_the_person_s_zone_whose_words_and_where_they_came_from() -> None:
    assert render_passage(VENUE) == (
        '<passage said="2026-01-04" speaker="user" origin="not recorded">'
        "We picked the lakeside venue for the offsite.</passage>"
    )
    late = Passage(PacketCandidate(KEY, 0, 5), "a <b>", "assistant", T0 - 3_600_000, "typed")
    assert render_passage(late, ZoneInfo("Asia/Kolkata")) == (
        '<passage said="2026-01-01" speaker="assistant" origin="typed">a &lt;b&gt;</passage>'
    )


async def test_pk12_the_resolver_serves_what_the_gate_still_allows_and_marks_the_rest() -> None:
    gate = Gate([VENUE, DATE])
    resolver = MemoryPacketResolver(gate)
    refs = [PACKET_HEADER_REF, DATE.candidate.ref, VENUE.candidate.ref]
    assert await resolver.resolve(refs) == {
        PACKET_HEADER_REF: PACKET_HEADER,
        DATE.candidate.ref: render_passage(DATE),
        VENUE.candidate.ref: render_passage(VENUE),
    }
    gate.allowed = {DATE.candidate.content_key}
    assert VENUE.candidate.ref not in await resolver.resolve(refs)
    gate.down = "serve"
    with pytest.raises(PacketUnavailable):
        await resolver.resolve(refs)
    assert PacketCandidate.of_ref("passage:x:5-2") is None and PacketCandidate.of_ref("memory:x") is None


async def test_pk13_one_resolver_routes_each_reference_to_its_own() -> None:
    class Standing:
        async def resolve(self, refs: Sequence[str]) -> Mapping[str, str]:
            return {ref: f"standing {ref}" for ref in refs}

    packet = MemoryPacketResolver(Gate([VENUE]))
    routed = RoutedNoteResolver([(packet.handles, packet), (lambda _r: True, Standing())])
    texts = await routed.resolve(["memory:header", "memory:m1", VENUE.candidate.ref])
    assert texts == {"memory:header": "standing memory:header", "memory:m1": "standing memory:m1",
                     VENUE.candidate.ref: render_passage(VENUE)}


async def test_pk14_logs_carry_counts_never_words(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG):
        await _step(Gate([VENUE]), Index([VENUE]), previous="secret previous words").run("secret request words")
        down = Gate([VENUE])
        down.down = "serve"
        await _step(down, Index([VENUE])).run("secret request words")
    assert_not_logged(caplog.records, "lakeside", "secret request", "secret previous")


def _spec() -> Any:  # noqa: ANN401 - the contracts' spec type
    return minimal_run_spec(max_turns=30, fold_version=RESOLVED_NOTES_FOLD_VERSION)


def _texts(call: ModelCall) -> list[str]:
    return [m.content for m in call.messages if isinstance(m.content, str)]


async def test_pk15_compiler_each_run_s_packet_stays_in_history_and_a_passage_is_not_given_twice() -> None:
    world = World()
    gate = Gate([VENUE, DATE])
    for run_id, found in (("run-1", [VENUE]), ("run-2", [VENUE, DATE])):
        world.admit(run_id, text="offsite?", spec=_spec())
        _, port = scripted(answered(100))
        kernel = world.kernel(
            port,
            pre_run=[MemoryPacketStep(gate, Index(found), run_id=run_id, log=LOG)],
            context=compiler(PacketContextHost(Host())),
            notes=MemoryPacketResolver(gate),
        )
        assert (await world.run(kernel, run_id)).status == "completed"
    noted = [(e.data["key"], e.data["refs"]) for e in world.events("context.noted")]
    assert noted == [
        ("memory.packet.run-1", [PACKET_HEADER_REF, VENUE.candidate.ref]),
        ("memory.packet.run-2", [PACKET_HEADER_REF, DATE.candidate.ref]),
    ]
    last = _texts(port.calls[-1])
    assert note_message([PACKET_HEADER, render_passage(VENUE)]) in last, "run-1's packet is left in history"
    assert note_message([PACKET_HEADER, render_passage(DATE)]) in last
    journal = await _journal_text(world)
    assert "lakeside" not in journal and "14th" not in journal


async def test_pk16_without_the_compiler_the_shaper_puts_the_packet_before_the_input_resolved_each_request() -> None:
    world = World()
    gate = Gate([VENUE, DATE])
    world.admit("run-1", text="offsite?", spec=_spec())
    _, port = scripted(answered(100))

    class Withdraws(MemoryPacketResolver):
        async def resolve(self, refs: Sequence[str]) -> Mapping[str, str]:
            gate.allowed = {DATE.candidate.content_key}
            return await super().resolve(refs)

    shaper = PacketContextShaper(PassThroughTurnShaper(), Withdraws(gate), log=LOG)
    kernel = world.kernel(port, pre_run=[MemoryPacketStep(gate, Index([VENUE, DATE]), run_id="run-1", log=LOG)], shaper=shaper)
    assert (await world.run(kernel, "run-1")).status == "completed"
    call = port.calls[0]
    at = call.input_index
    assert at is not None
    assert call.messages[at - 1].content == note_message([PACKET_HEADER, render_passage(DATE), MISSING_NOTE_ITEM])
    assert "lakeside" not in await _journal_text(world)


async def test_pk17_the_shaper_gives_the_fixed_note_once_and_reads_an_outage_as_unavailable() -> None:
    world = World()
    gate = Gate([VENUE])
    gate.down = "probe"
    world.admit("run-1", text="offsite?", spec=_spec())
    _, port = scripted(answered(100))
    shaper = PacketContextShaper(PassThroughTurnShaper(), MemoryPacketResolver(gate), log=LOG)
    kernel = world.kernel(port, pre_run=[MemoryPacketStep(gate, Index([VENUE]), run_id="run-1", log=LOG)], shaper=shaper)
    assert (await world.run(kernel, "run-1")).status == "completed"
    assert _texts(port.calls[0]).count(UNAVAILABLE_NOTE) == 1
    # A note whose resolver fails mid-run reads as unavailable, never as withdrawn.
    gate.down = "serve"
    slot = {"outcome": "results", "note": {"key": "memory.packet.r", "refs": [PACKET_HEADER_REF, VENUE.candidate.ref],
                                           "hash": "sha256:" + "0" * 64}}
    message = await shaper._message(packet_note(slot), {PACKET_SLOT: slot})
    assert message is not None and message.content == note_message([UNAVAILABLE_NOTE_ITEM] * 2)
