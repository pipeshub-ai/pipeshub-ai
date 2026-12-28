"""Whose summary a run is given: where other people take part, only one the actor's own run wrote over their own turns.

Bob had the chat summarised while it was shared, or an owner did before the chat was handed over. Whoever's run comes
next has the turns the summary covered as it may see them, and compacts those anew. With nobody else in the chat an
earlier run's summary is used as before.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, cast

import pytest

from harness_core.contracts.generated.common import SeqRange
from harness_core.journal.inline import inline_ref
from harness_core.journal.types import CompactAsk
from harness_core.kernel.durable.audience import FOREIGN_TURN_STUB, HistoryAudience
from harness_core.kernel.durable.context_compiler import journal_context
from harness_core.kernel.durable.transcript import TranscriptRenderer
from harness_core.kernel.fold import CompactionRecord, SessionEntry, SessionState
from harness_core.testing.run_spec import minimal_run_spec
from tests.unit.harness_core.context.kernel_support import answered, compiler

from .support import ORG, SESSION, World, scripted

if TYPE_CHECKING:
    from harness_core.kernel.core.messages import Message

ALICE, BOB, NADIA = "p_alice", "p_bob", "p_nadia"
SECRET = "R-7731: the merger closes on 12 March"
SUMMARY = "a summary of the earlier conversation"


async def _turn(
    world: World,
    run_id: str,
    principal: str,
    text: str,
    audience: HistoryAudience | None = None,
    *,
    compact: bool = False,
    **kernel: Any,  # noqa: ANN401
) -> str:
    """Runs one turn; every message its model was given, as text."""
    world.journal.admit(
        run_id,
        org_id=ORG,
        session_id=SESSION,
        spec=minimal_run_spec(),
        input_text=text,
        principal_ref=principal,
        compact=CompactAsk(None) if compact else None,
    )
    _, port = scripted(answered(text=f"answer of {run_id}"))
    done = await world.run(world.kernel(port, context=compiler(), audience=audience, **kernel), run_id)
    assert done.status == "completed"
    messages: list[Message] = port.calls[0].messages
    return json.dumps([m.model_dump(mode="json") for m in messages])


def _of(principal: str, *own: str, owner: str = ALICE) -> HistoryAudience:
    return HistoryAudience(principal=principal, owner=owner, own_runs=frozenset(own))


async def _bob_summarises(world: World) -> None:
    # The reply being answered is never summarised, so there is one before it.
    _ = await _turn(world, "run-b1", BOB, f"what of this: {SECRET}", _of(BOB))
    _ = await _turn(world, "run-b2", BOB, "and then?", _of(BOB, "run-b1"))
    given = await _turn(world, "run-b3", BOB, "go on", _of(BOB, "run-b1", "run-b2"), compact=True)
    assert SUMMARY in given
    assert SECRET in given


async def _alice_summarises(world: World) -> None:
    _ = await _turn(world, "run-a1", ALICE, f"what of this: {SECRET}")
    _ = await _turn(world, "run-a2", ALICE, "and then?")
    given = await _turn(world, "run-a3", ALICE, "go on", compact=True)
    assert SUMMARY in given
    assert SECRET in given


async def test_once_the_chat_is_unshared_its_owner_is_not_given_the_summary_a_participant_made() -> None:
    world = World()
    await _bob_summarises(world)
    given = await _turn(world, "run-a", ALICE, "my turn", _of(ALICE))
    assert SECRET not in given
    assert SUMMARY not in given
    # The turns it covered stand in its place, as this run may see them.
    assert given.count(FOREIGN_TURN_STUB) == 6
    assert "my turn" in given


async def test_after_a_hand_over_the_new_owner_is_not_given_the_summary_of_the_one_before() -> None:
    world = World()
    await _alice_summarises(world)
    given = await _turn(world, "run-n", NADIA, "my turn", _of(NADIA, owner=NADIA))
    assert SECRET not in given
    assert SUMMARY not in given
    assert FOREIGN_TURN_STUB in given


async def test_the_actor_s_own_summary_over_their_own_turns_is_still_used() -> None:
    world = World()
    await _alice_summarises(world)
    _ = await _turn(world, "run-b", BOB, "bob asks", _of(BOB))
    given = await _turn(world, "run-a4", ALICE, "again", _of(ALICE, "run-a1", "run-a2", "run-a3"))
    assert SUMMARY in given
    assert SECRET in given
    assert "bob asks" not in given


async def test_with_no_audience_an_earlier_run_s_summary_is_used_as_before() -> None:
    world = World()
    await _alice_summarises(world)
    given = await _turn(world, "run-a4", ALICE, "again")
    assert SUMMARY in given
    assert SECRET in given


@pytest.mark.parametrize("answers_only", [False, True])
async def test_the_run_compacts_what_it_may_see_anew(answers_only: bool) -> None:
    world = World()
    await _bob_summarises(world)
    given = await _turn(world, "run-a", ALICE, "my turn", _of(ALICE), compact=True, answers_only_history=answers_only)
    [event] = world.events("context.compacted", run_id="run-a")
    summary = (await world.blob(cast("dict[str, Any]", event.data["summaryRef"]))).decode()
    assert SECRET not in summary
    assert FOREIGN_TURN_STUB[:40] in summary
    # Its own summary is used in the request it was made for.
    assert SUMMARY in given
    assert SECRET not in given


@pytest.mark.parametrize(
    ("imported", "writer", "used"),
    [
        pytest.param([{"role": "user_query", "content": "mine"}], "run-1", True, id="own import"),
        pytest.param(
            [{"role": "user_query", "content": "mine"}, {"role": "user_query", "content": "bob's", "sender": BOB}],
            "run-1",
            False,
            id="another person's turn in the import",
        ),
        pytest.param([{"role": "user_query", "content": "mine"}], "run-b", False, id="written by another person's run"),
        pytest.param([{"role": "user_query", "content": "mine"}], None, False, id="writer unknown"),
    ],
)
async def test_a_summary_is_the_actor_s_only_when_every_turn_and_its_writer_are(
    imported: list[dict[str, str]], writer: str | None, used: bool
) -> None:
    session = SessionState(
        stream_id=SESSION,
        seq=9,
        entries=[
            SessionEntry(seq=1, run_id="run-1", role="imported", text_ref=inline_ref(json.dumps(imported).encode())),
            SessionEntry(seq=2, run_id="run-1", role="user", text_ref=inline_ref(b"earlier question")),
            SessionEntry(seq=8, run_id="run-2", role="user", text_ref=inline_ref(b"this question")),
        ],
        compactions=[
            CompactionRecord(
                seq=5, range=SeqRange(from_seq=1, to_seq=3), summary_ref=inline_ref(b"the summary"), run_id=writer
            )
        ],
    )
    renderer = TranscriptRenderer(World().content, cast("Any", None), audience=_of(ALICE, "run-1"), run_id="run-2")
    _, compactions, _ = await journal_context(renderer, session, "run-2")
    assert [c.summary for c in compactions] == (["the summary"] if used else [])
