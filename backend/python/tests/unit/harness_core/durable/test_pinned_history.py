"""A run whose host pinned its earlier turns (``pinned_history``): its model is given exactly those turns and the run's
own entries, never anything else the session's journal holds.

Ada's first run searched and read a private document; Bob's run comes later in the same session. The host chose
Bob's earlier turns itself and pinned them on his run, so his model is given those, then his own question and what his
own tools return. Nothing of Ada's run reaches it, nor the history the session imported, nor a summary an earlier run
wrote. A run without a pin renders the journal as before.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, cast

from harness_core.contracts.generated.common import SeqRange
from harness_core.journal import LegacyImport
from harness_core.journal.inline import inline_ref
from harness_core.kernel.core.messages import AssistantMessage, ToolMessage, UserMessage
from harness_core.kernel.durable.audience import HistoryAudience
from harness_core.kernel.durable.context_compiler import journal_context
from harness_core.kernel.durable.transcript import (
    PlainImportedHistory,
    TranscriptRenderer,
)
from harness_core.kernel.fold import CompactionRecord, SessionEntry, SessionState
from harness_core.testing.run_spec import minimal_run_spec

from .support import ORG, SESSION, World, reply, scripted

if TYPE_CHECKING:
    from harness_core.kernel.core.messages import Message

ADA, BOB = "p_ada", "p_bob"
PRIVATE = "Alpha budget 4.2M, the board has not seen it"
IMPORTED_SECRET = "an imported answer Bob may not be told"
ADA_ANSWER = "Ada's answer from the Alpha plan"
PINNED = [
    {"role": "user_query", "content": "what is the launch date?"},
    {"role": "bot_response", "content": "The launch is on 3 May.", "_ref": "row-2", "_ver": "v1"},
]
LEGACY = [
    {"role": "user_query", "content": "an imported question"},
    {"role": "bot_response", "content": IMPORTED_SECRET},
]


def _admit(world: World, run_id: str, principal: str, text: str, **extra: Any) -> None:  # noqa: ANN401
    world.journal.admit(
        run_id, org_id=ORG, session_id=SESSION, spec=minimal_run_spec(), input_text=text, principal_ref=principal, **extra
    )


def _texts(messages: list[Message]) -> list[str]:
    out: list[str] = []
    for message in messages:
        if isinstance(message, AssistantMessage):
            out.append(message.text)
        elif isinstance(message, UserMessage):
            out.append(message.content if isinstance(message.content, str) else "")
        elif isinstance(message, ToolMessage):
            out.append(f"tool:{message.content}")
    return out


def _all_text(messages: list[Message]) -> str:
    return json.dumps([m.model_dump(mode="json") for m in messages])


async def _results() -> Any:  # noqa: ANN401
    from harness_core.kernel.durable import ToolExecution

    return ToolExecution(status="ok", content={"results": [{"title": "Alpha", "text": PRIVATE}]})


async def _ada_searches(world: World) -> None:
    world.tools.add("search", lambda args, ctx: _results(), tags=[("category", "read")])  # type: ignore[arg-type, return-value]
    _admit(world, "run-1", ADA, "what do our plans say?", imported=LegacyImport(LEGACY, 4))
    _, port = scripted(reply("", ("search", {"query": "plans"})), reply(ADA_ANSWER))
    assert (await world.run(world.kernel(port), "run-1")).status == "completed"


async def test_a_pinned_run_s_model_is_given_the_pinned_turns_then_its_own_question_and_nothing_else() -> None:
    world = World()
    await _ada_searches(world)
    _admit(world, "run-2", BOB, "and the budget?")
    _, port = scripted(reply("I can't tell from what I have."))
    kernel = world.kernel(port, pinned_history=tuple(PINNED))
    assert (await world.run(kernel, "run-2")).status == "completed"
    messages = port.calls[0].messages
    assert _texts(messages) == ["what is the launch date?", "The launch is on 3 May.", "and the budget?"]
    text = _all_text(messages)
    for withheld in (PRIVATE, ADA_ANSWER, IMPORTED_SECRET, "what do our plans say?", "an imported question"):
        assert withheld not in text
    assert not any(isinstance(m, ToolMessage) for m in messages)


async def test_the_pin_wins_over_the_session_s_audience_and_answers_only() -> None:
    world = World()
    await _ada_searches(world)
    _admit(world, "run-2", BOB, "and the budget?")
    _, port = scripted(reply("ok"))
    audience = HistoryAudience(principal=BOB, owner=BOB, own_runs=frozenset({"run-1"}), visible_runs=frozenset())
    kernel = world.kernel(port, pinned_history=tuple(PINNED), audience=audience, answers_only_history=True)
    assert (await world.run(kernel, "run-2")).status == "completed"
    assert _texts(port.calls[0].messages) == [
        "what is the launch date?",
        "The launch is on 3 May.",
        "and the budget?",
    ]


async def test_an_empty_pin_gives_the_model_only_the_run_s_own_question() -> None:
    world = World()
    await _ada_searches(world)
    _admit(world, "run-2", BOB, "first question here")
    _, port = scripted(reply("ok"))
    assert (await world.run(world.kernel(port, pinned_history=()), "run-2")).status == "completed"
    assert _texts(port.calls[0].messages) == ["first question here"]


async def test_the_pinned_run_s_own_tool_results_reach_its_model_whole() -> None:
    world = World()
    await _ada_searches(world)
    _admit(world, "run-2", BOB, "search for the Alpha budget")
    _, port = scripted(reply("", ("search", {"query": "Alpha"})), reply("Found it, cited."))
    assert (await world.run(world.kernel(port, pinned_history=tuple(PINNED)), "run-2")).status == "completed"
    first, second = (call.messages for call in port.calls)
    assert PRIVATE not in _all_text(first)
    # The second call carries this run's own search, after the pinned turns and its own question.
    assert PRIVATE in _all_text(second)
    assert _texts(second)[:3] == ["what is the launch date?", "The launch is on 3 May.", "search for the Alpha budget"]
    assert ADA_ANSWER not in _all_text(second)


async def test_the_pinned_turns_go_through_the_host_s_history_rendering_once_unprojected() -> None:
    seen: list[list[dict[str, Any]]] = []

    class _Recorder(PlainImportedHistory):
        async def messages(self, transcript: bytes) -> list[Message]:
            seen.append(cast("list[dict[str, Any]]", json.loads(transcript)))
            return await super().messages(transcript)

    world = World()
    audience = HistoryAudience(principal=BOB, owner=ADA, own_runs=frozenset())
    renderer = TranscriptRenderer(
        world.content, cast("Any", None), _Recorder(), audience, "run-2", pinned=tuple(PINNED)
    )
    state = SessionState(stream_id=SESSION, seq=1, entries=[])
    _ = await renderer.render_items(state, "run-2")
    _ = await renderer.render_items(state, "run-2")
    # The pinned turns as the host gave them: no projection by sender, rendered once per attempt.
    assert seen == [PINNED]


def _session(compacted_at: int) -> SessionState:
    return SessionState(
        stream_id=SESSION,
        seq=10,
        entries=[
            SessionEntry(seq=1, run_id="run-1", role="user", text_ref=inline_ref(b"earlier question")),
            SessionEntry(seq=5, run_id="run-2", role="user", text_ref=inline_ref(b"this question")),
        ],
        compactions=[
            CompactionRecord(
                seq=compacted_at,
                range=SeqRange(from_seq=1, to_seq=3),
                summary_ref=inline_ref(f"summary that quotes {PRIVATE}".encode()),
            )
        ],
    )


async def test_a_summary_an_earlier_run_wrote_is_not_used_by_a_pinned_run() -> None:
    world = World()
    pinned = TranscriptRenderer(world.content, cast("Any", None), run_id="run-2", pinned=())
    items, compactions, _ = await journal_context(pinned, _session(compacted_at=4), "run-2")
    assert compactions == ()
    # Only this run's own entry: the earlier run's question is not read.
    assert [_texts(list(i.messages)) for i in items] == [["this question"]]


async def test_a_summary_the_pinned_run_wrote_is_used() -> None:
    world = World()
    pinned = TranscriptRenderer(world.content, cast("Any", None), run_id="run-2", pinned=())
    _, compactions, _ = await journal_context(pinned, _session(compacted_at=7), "run-2")
    assert len(compactions) == 1


def _imported_session() -> SessionState:
    return SessionState(
        stream_id=SESSION,
        seq=2,
        entries=[SessionEntry(seq=1, run_id="run-1", role="imported", text_ref=inline_ref(json.dumps(LEGACY).encode()))],
    )


async def test_a_resumed_pinned_run_primes_its_pinned_turns_and_never_the_session_s_imported_history() -> None:
    seen: list[list[dict[str, Any]]] = []

    class _Recorder(PlainImportedHistory):
        async def messages(self, transcript: bytes) -> list[Message]:
            seen.append(cast("list[dict[str, Any]]", json.loads(transcript)))
            return await super().messages(transcript)

    world = World()
    renderer = TranscriptRenderer(world.content, cast("Any", None), _Recorder(), None, "run-2", pinned=tuple(PINNED))
    await renderer.prime(_imported_session())
    # A resume (approval, card answer, worker restart) seeds the product's citation refs from what the model is given:
    # the pinned turns, never rows of the conversation the asker may not see.
    assert seen == [PINNED]
    assert IMPORTED_SECRET not in json.dumps(seen)


async def test_a_resumed_run_with_no_pin_still_primes_the_imported_history() -> None:
    seen: list[list[dict[str, Any]]] = []

    class _Recorder(PlainImportedHistory):
        async def messages(self, transcript: bytes) -> list[Message]:
            seen.append(cast("list[dict[str, Any]]", json.loads(transcript)))
            return await super().messages(transcript)

    world = World()
    renderer = TranscriptRenderer(world.content, cast("Any", None), _Recorder(), None, "run-2")
    await renderer.prime(_imported_session())
    assert seen == [LEGACY]
