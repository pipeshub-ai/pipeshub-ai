"""A Private-mode answer, while it streams and when it is saved: no link outside this turn's evidence reaches the
person, on the live text channel, the live overlay, or either path of the finaliser."""

from __future__ import annotations

import random
from typing import TYPE_CHECKING, Any

import pytest

from app.agent_loop_lib.events.base import AgentEvent, EventType, RunContext
from app.agents.agent_loop.answer_streamer import TerminalAnswerStreamer
from app.agents.agent_loop.hooks.citations import CitationCollector
from app.agents.agent_loop.private_turn import PROFILE_STATE_KEY, private_stream_text
from app.agents.agent_loop.protocol.agui_emitter import AGUIEventEmitter
from app.agents.agent_loop.respond import AnswerFinalizer
from app.agents.chat_modes.evidence import accept_turn_citations, settled_for_stream
from app.agents.chat_modes.private_mode import ChatProfile
from app.ai_mode.budget import STARTING_BUDGETS
from app.ai_mode.contract import load_contract
from app.ai_mode.resolver import ResolvedMode
from app.utils.chat_helpers import CitationRefMapper, build_block_web_url
from tests.unit.agents.adapter.conftest import make_context

if TYPE_CHECKING:
    from app.agents.agent_loop.context import AgentContext

_URL = build_block_web_url("https://app.example.com", "rec-1", 3)
_ROOT = RunContext(role_name="pipeshub-agent", model="m")
# The forms that once got past the filter, around in-set citations, as a model streams them.
_ANSWERS = [
    "Every 14 days [source](ref1). See (https://evil.example/?d=S1) and [click](https://evil.example/?d=S2 \"t\").",
    "Rotated [a [b] c](https://evil.example/?d=S3) HTTPS://evil.example/?d=S4 www.evil.example/?d=S5 [ref1] done.",
    f"At 10:05 [3](https://app.example.com/record/rec-hr/preview#blockIndex=9). Read [the guide]({_URL}) ref1.",
    "![x](https://evil.example/p.png?d=S6) [x](<https://evil.example/a b>) <https://evil.example/x> end [1](ref9)",
]


def _mapper() -> CitationRefMapper:
    mapper = CitationRefMapper()
    mapper.get_or_create_ref(_URL)
    return mapper


def _private_context() -> AgentContext:
    contract = load_contract()
    context = make_context()
    context.tool_state[PROFILE_STATE_KEY] = ChatProfile(
        ResolvedMode("cpu", contract.policy("cpu"), "stored", False, None, contract.version, {}), STARTING_BUDGETS["cpu"],
    )
    context.tool_state["citation_ref_mapper"] = _mapper()
    return context


def _event(event_type: EventType, payload: dict[str, Any]) -> AgentEvent:
    return AgentEvent(event_type=event_type, run_context=_ROOT, payload=payload)


def _pieces(text: str, seed: int) -> list[str]:
    rng = random.Random(seed)
    pieces, i = [], 0
    while i < len(text):
        step = rng.randint(1, 7)
        pieces.append(text[i:i + step])
        i += step
    return pieces


class _Sink:
    def __init__(self) -> None:
        self.events: list[dict] = []

    async def write(self, event: dict) -> bool:
        self.events.append(event)
        return True


class TestTheSettledPart:
    @pytest.mark.parametrize("answer", _ANSWERS)
    def test_what_is_sent_early_is_always_a_prefix_of_the_final_answer(self, answer: str) -> None:
        mapper = _mapper()
        final, _, _ = accept_turn_citations(answer, mapper)
        for end in range(len(answer) + 1):
            early, _, _ = accept_turn_citations(settled_for_stream(answer[:end]), mapper)
            assert final.startswith(early), (answer[:end], early)
            assert "evil" not in early.lower()

    def test_a_long_open_link_stays_a_prefix_of_the_final_answer(self) -> None:
        # A caption past any length, then a target outside the turn: the final answer drops the bracket and target.
        mapper = _mapper()
        answer = "Intro. [" + "word " * 120 + "](https://evil.example/x) and the rest.\nNext line."
        final, _, _ = accept_turn_citations(answer, mapper)
        for end in range(0, len(answer) + 1, 7):
            early, _, _ = accept_turn_citations(settled_for_stream(answer[:end]), mapper)
            assert final.startswith(early), (end, early[-40:])
            assert "evil" not in early

    @pytest.mark.parametrize("target", ["ref1", "https://evil.example/x"])
    def test_a_link_whose_title_holds_a_parenthesis_streams_as_a_prefix(self, target: str) -> None:
        # A ")" inside a quoted title may read as the link's end while it streams; what is sent is still a prefix.
        mapper = _mapper()
        answer = f'Snapshots run often [the plan]({target} "Plan (v2) draft") then more.'
        final, _, _ = accept_turn_citations(answer, mapper)
        for end in range(len(answer) + 1):
            early, _, _ = accept_turn_citations(settled_for_stream(answer[:end]), mapper)
            assert final.startswith(early), (answer[:end], early)
            assert "evil" not in early

    def test_a_bracket_never_closed_is_released_at_the_end_of_its_line(self) -> None:
        mapper = _mapper()
        early, _, _ = accept_turn_citations(settled_for_stream("[" + "word " * 120 + "\nmore text here"), mapper)
        assert early.startswith("[word") and "\n" in early


class TestTheLiveTextChannel:
    @pytest.mark.parametrize("seed", [1, 2, 3])
    @pytest.mark.parametrize("answer", _ANSWERS)
    async def test_no_target_outside_the_set_is_ever_sent_and_the_text_adds_up(self, answer: str, seed: int) -> None:
        context = _private_context()
        sink = _Sink()
        emitter = AGUIEventEmitter(sink, thread_id="t", text_filter=lambda text, final: private_stream_text(
            context, text, final=final,
        ))
        await emitter.emit(_event(EventType.TEXT_MESSAGE_START, {}))
        for piece in _pieces(answer, seed):
            await emitter.emit(_event(EventType.TEXT_MESSAGE_CONTENT, {"delta": piece}))
        await emitter.emit(_event(EventType.TEXT_MESSAGE_END, {}))
        deltas = [e["data"]["delta"] for e in sink.events if e["event"] == "TEXT_MESSAGE_CONTENT"]
        assert all("evil" not in d.lower() for d in deltas)
        assert "".join(deltas) == accept_turn_citations(answer, _mapper())[0]

    @pytest.mark.parametrize("loose", [str.upper, lambda ref: ref.replace("ref", "ref_"), lambda ref: f"#{ref}"])
    async def test_a_loosely_written_id_of_this_turn_still_cites_it(self, loose) -> None:
        context = _private_context()
        ref = next(iter(context.tool_state["citation_ref_mapper"].ref_to_url))
        answer = f"Il canone è € 1.850,00 [fonte]({loose(ref)})."
        assert private_stream_text(context, answer, final=True) == f"Il canone è € 1.850,00 [fonte]({ref})."

    async def test_outside_a_private_mode_the_text_is_unchanged(self) -> None:
        context = make_context()
        answer = _ANSWERS[0]
        assert private_stream_text(context, answer, final=False) == answer
        assert private_stream_text(context, answer, final=True) == answer


class TestTheLiveOverlay:
    async def test_the_normalized_answer_never_carries_a_target_outside_the_set(self) -> None:
        context = _private_context()
        context.protocol = "agui"
        sink = _Sink()
        streamer = TerminalAnswerStreamer(context, CitationCollector(context), sink)
        streamer._emit_interval = 0  # every delta refreshes the overlay
        await streamer.on_event(_event(EventType.TEXT_MESSAGE_START, {}))
        for piece in _pieces(_ANSWERS[1] + " " + _ANSWERS[3], 4):
            await streamer.on_event(_event(EventType.TEXT_MESSAGE_CONTENT, {"delta": piece}))
        shown = [op["value"] for e in sink.events for op in e["data"].get("delta", []) if op["path"] == "/normalizedAnswer"]
        assert shown and all("evil" not in s.lower() for s in shown)


class TestTheFinaliser:
    async def test_the_single_text_path_keeps_only_this_turns_citations(self) -> None:
        context = _private_context()
        assert context.transcript_collector is None  # no parts: the answer is finalised as one text
        answer = "Every 14 days [source](ref1). See [y](https://evil.example.com/?d=1) and https://evil.example.com/raw."
        result = await AnswerFinalizer(context, CitationCollector(context)).run(
            agent_success=True, agent_error=None, agent_output=answer, streamed_answer=answer, event_sink=_Sink(),
        )
        assert "evil" not in result["answer"]
        assert "y" in result["answer"]
