"""A worker commit stays within the body size Node's commit route parses.

A recorded run: a parent resumed after its engine child and its model asked for four searches at once. Each
search's citation delta was bounded to 4 MiB (``citations.delta_bounded``), but the four read outcomes went to Node as
one ``reads`` commit, split only by event count. Node's JSON parser refused the body (``413 LargePayloadError``,
``journal.rejected reason=PAYLOAD_TOO_LARGE``), the kernel took it as ``commit_rejected`` and the run failed. The
engine path hit the same 413 on a gateway call's ``outcome`` commit. Commits are now cut by their size on the wire too.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, override

import pytest

from app.harness.journal_node.client import (
    _event_input,  # pyright: ignore[reportPrivateUsage]
    transition_wire,
)
from harness_core.context.user_compact import CONTEXT_COMPACTED_EVENT
from harness_core.engines.durable.sink import JournalEngineEventSink
from harness_core.failpoints import Arm, Nth, Raise
from harness_core.interactions.ports import RunBinding
from harness_core.journal.commit_parts import (
    CommitUnit,
    commit_bytes,
    event_bytes,
    pack,
)
from harness_core.journal.types import (
    Cancelled,
    CommitRejected,
    CommitRequest,
    Complete,
    Fail,
    NewEvent,
)
from harness_core.kernel.durable import ToolExecution
from harness_core.testing import armed
from harness_core.testing.engines.durable import (
    PROGRESS,
    EngineWorld,
    RecordingPresenter,
)
from harness_core.workspace.types import build_manifest
from tests.unit.harness_core.durable.support import RUN, Crash, World, reply, scripted

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from pydantic import JsonValue

    from harness_core.engines.durable.ports import ProgressStamp
    from harness_core.journal.types import JournalEvent, Transition
    from harness_core.kernel.core.messages import AssistantMessage
    from harness_core.kernel.durable import ToolContext
    from harness_core.kernel.durable.ports import RunEnding
    from harness_core.workspace.changes import CommitReason
    from harness_core.workspace.types import WorkspaceManifest

REPO = Path(__file__).resolve().parents[5]
INTERNAL_AUTH_TS = REPO / "backend/nodejs/apps/src/modules/agent-harness/transport/internal-auth.ts"
MIB = 1024 * 1024
AFTER_COMMIT = "worker.commit.after_ack"


def node_commit_body_limit() -> int:
    """The body Node's commit route parses (its ``attempt-token`` routes' ``express.json`` limit), in bytes."""
    found = re.search(r"'attempt-token':\s*'(\d+)(kb|mb)'", INTERNAL_AUTH_TS.read_text(encoding="utf-8"))
    assert found is not None, "internal-auth.ts no longer names the attempt-token body limit"
    return int(found.group(1)) * (1024 if found.group(2) == "kb" else MIB)


NODE_LIMIT = node_commit_body_limit()


def wire(events: Iterable[NewEvent]) -> int:
    """A commit's events as the journal client sends them (httpx: compact, UTF-8, ``ensure_ascii=False``)."""
    body = [_event_input(event) for event in events]
    return len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def as_new(event: JournalEvent) -> NewEvent:
    return NewEvent(event.type, event.data, event.critical, event.visibility, event.labels)


def big(name: str, size: int) -> NewEvent:
    return NewEvent("t", {"name": name, "blob": "x" * size})


def committed(world_commits: Iterable[tuple[str, tuple[JournalEvent, ...]]]) -> list[tuple[str, int]]:
    return [(command, wire(as_new(e) for e in events)) for command, events in world_commits]


# ---- the limit ----


def test_the_commit_limit_is_nodes_commit_route_body_limit() -> None:
    from harness_core.journal.bounds import COMMIT_EVENTS_MAX_BYTES, COMMIT_MAX_BYTES

    assert COMMIT_MAX_BYTES == NODE_LIMIT
    assert 0 < COMMIT_MAX_BYTES - COMMIT_EVENTS_MAX_BYTES <= MIB, "room for the envelope and transition, no more"


def test_an_events_size_is_its_size_in_the_clients_commit_body() -> None:
    events = [
        NewEvent("t", {"text": "plain"}),
        NewEvent("t", {"text": "naïve — 日本語   \"quoted\" \\ \n"}, critical=False, visibility="org"),
        NewEvent("t", {"n": [1, 2.5, None, True]}, labels={"sources": ["a"]}),
    ]
    for event in events:
        assert event_bytes(event) == wire([event]) - 2, event  # less the list's brackets
    assert sum(event_bytes(e) for e in events) + len(events) - 1 + 2 == wire(events)


# ---- pack ----


def test_events_too_large_for_one_commit_are_cut_into_commits_node_accepts() -> None:
    batch = [big(f"e{i}", 3 * MIB) for i in range(4)]
    parts = pack(batch)
    assert len(parts) > 1
    assert all(wire(part) < NODE_LIMIT for part in parts), [wire(part) for part in parts]
    assert [e.data["name"] for part in parts for e in part] == ["e0", "e1", "e2", "e3"], "in order, none lost"


def test_a_unit_is_never_cut_by_size_while_a_commit_can_hold_it() -> None:
    reads = [CommitUnit((big(f"i{i}", 64), big(f"o{i}", int(2.5 * MIB)))) for i in range(6)]
    parts = pack(reads)
    assert all(wire(part) < NODE_LIMIT for part in parts)
    for part in parts:
        names = [str(e.data["name"]) for e in part]
        assert [n[1:] for n in names if n[0] == "i"] == [n[1:] for n in names if n[0] == "o"], names


def test_slots_count_against_the_size_and_close_the_part_they_belong_to() -> None:
    first = CommitUnit((big("a", 600),), {"x": "s" * 300})
    second = CommitUnit((big("b", 600),), {"y": "s" * 300})
    parts = pack([first, second], max_bytes=1500)
    assert [[e.type for e in part] for part in parts] == [["t", "loop.state_saved"], ["t", "loop.state_saved"]]
    assert [part[-1].data["slots"] for part in parts] == [{"x": "s" * 300}, {"y": "s" * 300}]


def test_a_unit_larger_than_a_commit_is_cut_by_size_with_its_slots_in_its_first_piece() -> None:
    unit = CommitUnit(tuple(big(f"u{i}", 300) for i in range(5)), {"k": 1})
    parts = pack([big("lead", 300), unit, big("tail", 10)], max_bytes=1000)
    assert [[str(e.data.get("name", "slots")) for e in part] for part in parts] == [
        ["lead"],
        ["u0", "u1", "slots"],
        ["u2", "u3"],
        ["u4", "tail"],
    ]


def test_one_event_over_the_size_cannot_be_cut_and_goes_alone() -> None:
    parts = pack([big("a", 10), big("huge", 5000), big("b", 10)], max_bytes=1000)
    assert [[e.data["name"] for e in part] for part in parts] == [["a"], ["huge"], ["b"]]


# ---- the loop kernel ----

# What a search journals beside its outcome: its citation delta, inline in the commit (``citations.recorded``,
# bounded to 4 MiB each). Its content goes to the content store and the outcome holds only a reference.
CITATIONS = "x.test.citations.recorded"
CITATION_BYTES = 3 * MIB


def searching_world(citation_bytes: int = CITATION_BYTES, *also: str, max_turns: int = 8) -> World:
    writers = {CONTEXT_COMPACTED_EVENT: frozenset({"worker"}), CITATIONS: frozenset({"worker"})}
    world = World(extension_writers={**writers, **{name: frozenset({"worker"}) for name in also}})
    world.ran: Counter[str] = Counter()  # type: ignore[attr-defined]

    async def search(args: Mapping[str, JsonValue], ctx: ToolContext) -> ToolExecution:
        cited = NewEvent(CITATIONS, {"q": args["q"], "blocks": "b" * citation_bytes}, critical=False)
        return ToolExecution(status="ok", content={"q": args["q"]}, events=[cited])

    async def final(args: Mapping[str, JsonValue], ctx: ToolContext) -> ToolExecution:
        return ToolExecution(status="ok", content={"ok": True}, answer=str(args["answer"]))

    async def ask(args: Mapping[str, JsonValue], ctx: ToolContext) -> ToolExecution:
        world.ran["ask"] += 1  # type: ignore[attr-defined]
        if args.get("queue"):
            _ = world.journal.queue_input(RUN, "use the 2025 one")
        cited = [NewEvent(CITATIONS, {"q": args["q"], "blocks": "b" * citation_bytes}, critical=False)] if "q" in args else []
        return ToolExecution(status="ok", content={"asked": args["question"]}, events=cited, needs_input=True)

    world.tools.add("search", search, tags=[("category", "read")])
    world.tools.add("final", final, tags=[("effect", "read")])
    world.tools.add("ask", ask, tags=[("effect", "read")])
    world.admit(max_turns=max_turns)
    return world


def assert_reads_commit_whole(world: World, searches: int) -> None:
    """A read's intent, outcome and citations are in one commit: no commit boundary falls inside a read. Search
    ``q{i}`` is invocation ``t1.{i}``."""
    for command, events in world.journal.commit_events(RUN):
        intents = {e.data["invocationId"] for e in events if e.type == "tool.intent"}
        outcomes = {e.data["invocationId"] for e in events if e.type == "tool.outcome"}
        cited = {f"t1.{str(e.data['q'])[1:]}" for e in events if e.type == CITATIONS}
        assert intents == outcomes, f"{command}: a read commits whole"
        assert cited == outcomes & {f"t1.{i}" for i in range(searches)}, f"{command}: citations with their read"


async def test_a_turn_of_parallel_reads_larger_than_a_commit_completes_in_commits_node_accepts() -> None:
    world = searching_world()
    _, port = scripted(reply("", *[("search", {"q": f"q{i}"}) for i in range(4)]), reply("done"))
    done = await world.run(world.kernel(port))
    assert done.status == "completed"
    sizes = committed(world.journal.commit_events(RUN))
    assert all(size < NODE_LIMIT for _, size in sizes), sizes
    assert sum(1 for command, _ in sizes if ":reads:" in command) > 1
    assert_reads_commit_whole(world, 4)
    assert len(world.events("tool.outcome")) == 4
    assert len(world.events(CITATIONS)) == 4


async def test_a_read_that_ends_the_run_commits_with_its_completion_when_the_batch_is_cut_by_size() -> None:
    world = searching_world()
    calls = [("search", {"q": f"q{i}"}) for i in range(4)] + [("final", {"answer": "Twelve."})]
    _, port = scripted(reply("", *calls), reply("never"))
    done = await world.run(world.kernel(port))
    assert done.status == "completed"
    sizes = committed(world.journal.commit_events(RUN))
    assert all(size < NODE_LIMIT for _, size in sizes), sizes
    assert_reads_commit_whole(world, 4)
    (ending,) = [events for _, events in world.journal.commit_events(RUN) if any(e.type == "run.completed" for e in events)]
    assert "t1.4" in {e.data["invocationId"] for e in ending if e.type == "tool.outcome"}, "the answer ends the run"
    assert len(world.events("tool.outcome")) == len(calls)


async def test_a_question_commits_with_its_completion_when_its_reads_fill_a_commit() -> None:
    """Were the question's read committed before its completion, a crash between the two would resume a turn whose
    question nothing records: the completion keeps room for itself beside the reads that end the run."""
    calls = [("search", {"q": f"q{i}"}) for i in range(3)] + [("ask", {"question": "Which quarter?"})]
    settled = ("tool.intent", "tool.outcome", CITATIONS)

    probe = searching_world(600 * 1024)
    _, port = scripted(reply("", *calls), reply("never"))
    _ = await probe.run(probe.kernel(port))
    (completion,) = [events for command, events in probe.journal.commit_events(RUN) if ":complete:" in command]
    reads = sum(event_bytes(as_new(e)) + 1 for e in completion if e.type in settled)
    assert {e.data["invocationId"] for e in completion if e.type == "tool.outcome"} == {f"t1.{i}" for i in range(4)}

    # The reads fill a commit to within a few bytes: the completion's own events no longer fit beside them.
    world = searching_world(600 * 1024)
    _, port = scripted(reply("", *calls), reply("never"))
    done = await world.run(world.kernel(port, max_commit_bytes=reads + 16))
    assert done.status == "completed"
    (completion,) = [events for command, events in world.journal.commit_events(RUN) if ":complete:" in command]
    assert "t1.3" in {e.data["invocationId"] for e in completion if e.type == "tool.outcome"}, (
        "the question's outcome commits with the completion it leads to"
    )
    assert_reads_commit_whole(world, 3)


class _Followup:
    """An after-run step that records what it prepared and what it undid."""

    key = "followup"

    def __init__(self) -> None:
        self.discarded: list[str] = []

    async def prepare(self, ending: RunEnding) -> object | None:
        return ending.outcome

    async def run(self, prepared: object) -> None:
        return None

    async def discard(self, prepared: object) -> None:
        self.discarded.append(str(prepared))


async def test_questions_larger_together_than_a_commits_room_all_commit_with_their_completion() -> None:
    """Two questions whose reads together pass the room a commit keeps beside the completion: neither is committed
    before it, or a crash between the two commits would resume a turn whose question nothing records."""
    calls = [("search", {"q": "q0"}), ("ask", {"q": "q1", "question": "Which?"}), ("ask", {"q": "q2", "question": "When?"})]
    world = searching_world()
    _, port = scripted(reply("", *calls), reply("never"))
    done = await world.run(world.kernel(port))
    assert (done.status, done.reason) == ("completed", "needs_input")
    commits = world.journal.commit_events(RUN)
    (completion,) = [events for command, events in commits if ":complete:" in command]
    assert {e.data["invocationId"] for e in completion if e.type == "tool.outcome"} >= {"t1.1", "t1.2"}
    for command, events in commits:
        if ":complete:" not in command:
            assert not {e.data["invocationId"] for e in events if e.type == "tool.outcome"} & {"t1.1", "t1.2"}, command
    assert_reads_commit_whole(world, 3)
    assert all(size < NODE_LIMIT for _, size in committed(commits))


async def test_questions_answered_by_queued_input_commit_each_read_whole_when_they_fill_more_than_a_commit() -> None:
    """Input queued while the questions ran, seen once the search's read committed, answers them: the questions' reads
    commit with it, cut between reads only, so a crash between two commits never leaves a read without its citations."""
    calls = [
        ("search", {"q": "q0"}),
        ("ask", {"q": "q1", "question": "Which?"}),
        ("ask", {"q": "q2", "question": "When?", "queue": True}),
    ]
    world = searching_world(5 * MIB)
    _, port = scripted(reply("", *calls), reply("done"))
    done = await world.run(world.kernel(port))
    assert done.status == "completed", done
    assert len(port.calls) == 2, "the queued input answered the questions"
    assert_reads_commit_whole(world, 3)
    assert all(size < NODE_LIMIT for _, size in committed(world.journal.commit_events(RUN)))


async def test_questions_too_large_for_one_commit_with_their_completion_fail_the_run_unjournaled() -> None:
    """Questions that cannot share one commit with their completion are never split from it: the run fails and no
    question's read is journaled (the run's end closes each call as failed)."""
    calls = [("ask", {"q": f"q{i}", "question": "Which?"}) for i in range(4)]
    world = searching_world()
    _, port = scripted(reply("", *calls), reply("never"))
    step = _Followup()
    done = await world.run(world.kernel(port, after_run=[step]))
    assert (done.status, done.reason) == ("failed", "commit_rejected"), done
    assert not world.events(CITATIONS), "no question's read is journaled"
    assert step.discarded == ["needs_input"], "what was prepared to follow the ending is undone"
    assert all(size < NODE_LIMIT for _, size in committed(world.journal.commit_events(RUN)))


ENDING_SHOWN = "x.test.ending"


class _LargeEnding:
    """A finalizer whose events are larger than the room a completion keeps beside its reads."""

    def pre_run(self, slots: Mapping[str, JsonValue]) -> list[NewEvent]:
        return []

    def response(self, message: AssistantMessage) -> list[NewEvent]:
        return []

    async def finalize(self, ending: RunEnding) -> list[NewEvent]:
        return [NewEvent(ENDING_SHOWN, {"text": "e" * (3 * MIB // 2)}, critical=False)]


async def test_a_question_stays_with_its_completion_when_the_ending_is_larger_than_its_reserve() -> None:
    """The reads and an ending past its reserve cannot share a commit: the other reads commit first and the question's
    read waits for the completion. A crash between the two then runs the question again and ends ``needs_input``; it
    never resumes a turn whose question was journaled but not its completion (which would ask the model again)."""
    calls = [("search", {"q": f"q{i}"}) for i in range(3)] + [("ask", {"question": "Which quarter?"})]
    world = searching_world(int(2.8 * MIB), ENDING_SHOWN)
    model, port = scripted(reply("", *calls), reply("never"))
    kernel = world.kernel(port, presenter=_LargeEnding())
    with armed({AFTER_COMMIT: Arm(Raise(Crash), Nth(2))}):
        await world.crash(kernel)
    (reads,) = [events for command, events in world.journal.commit_events(RUN) if ":reads:" in command]
    assert {e.data["invocationId"] for e in reads if e.type == "tool.outcome"} == {"t1.0", "t1.1", "t1.2"}
    done = await world.run(kernel)
    assert (done.status, done.reason) == ("completed", "needs_input")
    assert len(port.calls) == 1 and model.remaining == 1, "the model is not asked again"
    (completion,) = [events for command, events in world.journal.commit_events(RUN) if ":complete:" in command]
    assert {e.data["invocationId"] for e in completion if e.type == "tool.outcome"} == {"t1.3"}
    assert sorted(e.data["invocationId"] for e in world.events("tool.outcome")) == [f"t1.{i}" for i in range(4)]
    assert all(size < NODE_LIMIT for _, size in committed(world.journal.commit_events(RUN)))


async def test_an_ending_larger_than_a_commit_with_no_read_that_ends_the_run_still_completes() -> None:
    """Only reads that end the run are refused a split from their completion: a run cut short by its turns has none,
    so its finalizer's events are cut by size and the run completes."""
    world = searching_world(1024, ENDING_SHOWN, max_turns=1)
    _, port = scripted(reply("Twelve.", ("search", {"q": "q0"})), reply("never"))
    done = await world.run(world.kernel(port, presenter=_LargeEnding(), max_commit_bytes=MIB))
    assert done.status == "completed", done
    assert len(world.events(ENDING_SHOWN)) == 1
    assert world.events()[-1].type == "run.completed"


async def test_a_reads_journaled_payload_fits_one_commit_beside_the_ending_reserve() -> None:
    """A read is cut only when it alone is larger than a commit, and then a crash between its pieces would lose its
    tail. What a read journals inline is bounded: its result goes to the content store (``resultRef``) and its
    citation delta is held to ``DELTA_MAX_BYTES``; together they fit one commit with room for a completion."""
    from app.harness.citations import DELTA_MAX_BYTES
    from harness_core.journal.bounds import COMMIT_EVENTS_MAX_BYTES
    from harness_core.kernel.durable.driver import ENDING_RESERVE_BYTES

    assert DELTA_MAX_BYTES + ENDING_RESERVE_BYTES + MIB <= COMMIT_EVENTS_MAX_BYTES
    world = searching_world(DELTA_MAX_BYTES - 1024)
    _, port = scripted(reply("", ("search", {"q": "q0"}), ("ask", {"question": "Which?"})), reply("never"))
    done = await world.run(world.kernel(port))
    assert (done.status, done.reason) == ("completed", "needs_input")
    assert_reads_commit_whole(world, 1)


# ---- the journal ----


async def test_the_in_memory_journal_refuses_a_commit_over_nodes_body_limit_as_node_does() -> None:
    world = searching_world()
    claim = await world.claim()
    cited = [NewEvent(CITATIONS, {"blocks": "b" * (6 * MIB)}, critical=False) for _ in range(2)]
    request = CommitRequest("c1", claim.token, tuple(cited))
    with pytest.raises(CommitRejected, match="PAYLOAD_TOO_LARGE"):
        _ = await world.journal.commit(request)
    assert world.journal.commits(RUN) == [], "nothing of a refused commit is written"


@pytest.mark.parametrize(
    "transition",
    [None, Cancelled(), Complete("answered"), Fail("engine_failed", "m" * 400)],
    ids=["none", "cancelled", "complete", "fail"],
)
async def test_the_in_memory_journal_measures_the_whole_body_as_node_does(transition: Transition | None) -> None:
    """Node refuses a body over its limit and parses one at it: the envelope and the transition count, in the form the
    client sends them (``transition_wire``: ``status`` and camelCase, defaults left out)."""
    world = searching_world()
    claim = await world.claim()

    def body(command: str, blob: str) -> tuple[CommitRequest, int]:
        event = NewEvent(CITATIONS, {"blocks": blob}, critical=False)
        request = CommitRequest(command, claim.token, (event,), transition)
        sent: dict[str, object] = {
            "commandId": command,
            "attemptId": claim.token.attempt_id,
            "fence": claim.token.fence,
            "events": [_event_input(event)],
            "legacyEvents": [],
            "outbox": [],
        }
        if transition is not None:
            sent["transition"] = transition_wire(transition)
        return request, len(json.dumps(sent, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    _, empty = body("c1", "")
    over, size = body("c1", "b" * (NODE_LIMIT - empty + 1))
    assert size == NODE_LIMIT + 1 and commit_bytes(over.events) < NODE_LIMIT, "only the envelope takes it over"
    with pytest.raises(CommitRejected, match="PAYLOAD_TOO_LARGE"):
        _ = await world.journal.commit(over)
    at, size = body("c2", "b" * (NODE_LIMIT - empty))
    assert size == NODE_LIMIT
    try:
        _ = await world.journal.commit(at)
    except CommitRejected as refused:
        # A transition the run's state does not allow is refused for that, never for its size.
        assert "PAYLOAD_TOO_LARGE" not in str(refused)


# ---- a response's presentation ----

CALL_SHOWN = "x.test.call"


class _ShowsCallsLarge:
    """One 3 MiB event a call: a response's presentation larger than one commit, with few events."""

    def pre_run(self, slots: Mapping[str, JsonValue]) -> list[NewEvent]:
        return []

    def response(self, message: AssistantMessage) -> list[NewEvent]:
        return [
            NewEvent(CALL_SHOWN, {"callId": c.id, "shown": "s" * (3 * MIB)}, critical=False)
            for c in message.tool_calls or []
        ]

    async def finalize(self, ending: RunEnding) -> list[NewEvent]:
        return []


async def test_a_crash_between_a_responses_parts_cut_by_size_still_presents_every_call_once() -> None:
    world = World(extension_writers={CONTEXT_COMPACTED_EVENT: frozenset({"worker"}), CALL_SHOWN: frozenset({"worker"})})
    world.admit()
    model, port = scripted(reply("", *[("lookup", {"q": f"q{i}"}) for i in range(4)]), reply("done"))
    kernel = world.kernel(port, presenter=_ShowsCallsLarge())
    with armed({AFTER_COMMIT: Arm(Raise(Crash), Nth(1))}):
        await world.crash(kernel)
    assert len(world.events("model.response")) == 1
    assert len(world.events(CALL_SHOWN)) < 4, "the response's first commit could not hold its whole presentation"
    done = await world.run(kernel)
    assert (done.status, model.remaining) == ("completed", 0)
    response = world.events("model.response")[0]
    shown = [str(e.data["callId"]) for e in world.events(CALL_SHOWN)]
    assert shown == [c["callId"] for c in response.data["toolCalls"]], "every call presented once, in order"  # type: ignore[index,union-attr]
    assert all(size < NODE_LIMIT for _, size in committed(world.journal.commit_events(RUN)))


# ---- the engine kernel ----


async def test_an_engine_commit_larger_than_a_commit_is_cut_by_size_with_the_transition_last() -> None:
    from harness_core.engines.durable.kernel import (
        _EngineAttemptRun,  # pyright: ignore[reportPrivateUsage]
    )

    world = EngineWorld()
    world.admit("run-big", "say hi")
    claim = await world.journal.claim("run-big", worker_id="w1")
    assert claim is not None
    kernel = world.kernel()
    run = _EngineAttemptRun(kernel, claim, kernel.clock.suspend_aware())
    events = [NewEvent(PROGRESS, {"n": n, "text": "p" * (3 * MIB)}, critical=False) for n in range(4)]
    _ = await run.commit("outcome", events, Fail("engine_failed"))
    sizes = committed(c for c in world.journal.commit_events("run-big") if ":outcome:" in c[0])
    assert len(sizes) > 1 and all(size < NODE_LIMIT for _, size in sizes), sizes
    commits = [types for command, types in world.journal.commits("run-big") if ":outcome:" in command]
    assert commits[-1][-1] == "run.failed" and all("run.failed" not in types for types in commits[:-1])
    assert [e.data["n"] for e in world.events("run-big") if e.type == PROGRESS] == [0, 1, 2, 3]


@dataclass
class _BigLines(RecordingPresenter):
    """Shows a save with four lines of 3 MiB each."""

    @override
    async def saved(self, stamp: ProgressStamp, manifest: WorkspaceManifest, reason: CommitReason) -> list[NewEvent]:
        return [self._line(stamp, "file", f"{n}:" + "p" * (3 * MIB)) for n in range(4)]


async def test_an_engine_sinks_lines_larger_than_a_commit_are_sent_in_batches_node_accepts() -> None:
    batches: list[tuple[str, list[NewEvent]]] = []

    async def commit(cid: str, events: list[NewEvent]) -> None:
        batches.append((cid, events))

    sink = JournalEngineEventSink("r", "r", _BigLines(), commit)
    sink.begin("trn_x", 3)
    saved = build_manifest("ws:s", revision=1, parent_revision=None, files={}, created_at_ms=0)
    await sink.workspace_saved(RunBinding("o", "s", "r"), saved, "autosave")
    assert len(batches) > 1 and all(wire(events) < NODE_LIMIT for _, events in batches), [
        wire(events) for _, events in batches
    ]
    assert len({cid for cid, _ in batches}) == len(batches), "each batch its own command"
    journaled = [e for _, events in batches for e in events]
    assert journaled[0].type == "workspace.committed"
    assert [str(e.data["text"]).split(":", 1)[0] for e in journaled[1:]] == ["0", "1", "2", "3"], "in order"
