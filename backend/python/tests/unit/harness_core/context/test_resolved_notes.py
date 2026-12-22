"""MEM-V2 V1.5 (T-18f, kernel half): a resolved note is journaled as its key, references and hash
(``context.noted``), never its text, and resolved through the host's ``NoteResolver`` on every compile. A run pinned
below fold version 9 takes the same notes in the per-request tail, so an older worker can still claim it."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

import pytest

from harness_core.context.notes import (
    INVALID_NOTE,
    MISSING_NOTE_ITEM,
    REPLACED_NOTE,
    RESOLVED_NOTES_FOLD_VERSION,
    UNAVAILABLE_NOTE_ITEM,
    note_message,
    note_reference,
)
from harness_core.context.types import ResolvedNote
from harness_core.journal.types import RESOLVED_NOTES, JournalEvent
from harness_core.kernel.core.messages import UserMessage
from harness_core.kernel.durable.audience import HistoryAudience
from harness_core.kernel.fold import FOLD_VERSION, FoldIncompatible, fold_session
from harness_core.testing.run_spec import minimal_run_spec
from tests.support.log_capture import assert_text_free, logged_line
from tests.unit.harness_core.durable.support import World, scripted

from .kernel_support import Host, answered, compiler, dump, looked_up

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from pydantic import JsonValue

    from harness_core.context.types import HostBands
    from harness_core.kernel.durable.ports import ModelCall
    from harness_core.kernel.fold import RunState

STANDING = ResolvedNote("standing", ("item_1", "item_2"), "sha256:" + "1" * 64)
TEXTS = {"item_1": "Kept: answer in French.", "item_2": "Kept: the team is Atlas."}


@dataclass
class Resolver:
    """The host's resolver: ``texts`` as it stands at each call, and every call's references."""

    texts: dict[str, str] = field(default_factory=lambda: dict(TEXTS))
    calls: list[tuple[str, ...]] = field(default_factory=list[tuple[str, ...]])
    withdraw_at: tuple[int, str] | None = None

    async def resolve(self, refs: Sequence[str]) -> Mapping[str, str]:
        self.calls.append(tuple(refs))
        if self.withdraw_at is not None and len(self.calls) == self.withdraw_at[0]:
            _ = self.texts.pop(self.withdraw_at[1])
        return {ref: self.texts[ref] for ref in refs if ref in self.texts}


@dataclass
class NotedHost(Host):
    """``Host`` with no tail; its resolved notes are ``notes``, or ``notes_at[turn]`` from that turn on."""

    notes: tuple[ResolvedNote, ...] = (STANDING,)
    notes_at: dict[int, tuple[ResolvedNote, ...]] = field(default_factory=dict[int, tuple[ResolvedNote, ...]])

    async def bands(self, call: ModelCall, turn: int, state: RunState) -> HostBands:
        bands = await super().bands(call, turn, state)
        notes = self.notes
        for since, later in self.notes_at.items():
            if turn >= since:
                notes = later
        return replace(bands, tail=(), resolved_notes=notes)


def _spec(fold_version: int = RESOLVED_NOTES_FOLD_VERSION) -> Any:  # noqa: ANN401
    return minimal_run_spec(max_turns=30, fold_version=fold_version)


async def _run(
    world: World,
    host: Host,
    resolver: Resolver,
    run_id: str,
    *replies: object,
    text: str = "look it up",
    fold_version: int = RESOLVED_NOTES_FOLD_VERSION,
    **kernel: object,
) -> list[ModelCall]:
    world.admit(run_id, text=text, spec=_spec(fold_version))
    _, port = scripted(*replies)  # type: ignore[arg-type]
    durable = world.kernel(port, context=compiler(host), notes=resolver, **kernel)
    assert (await world.run(durable, run_id)).status == "completed"
    return port.calls


def _noted(world: World) -> list[JournalEvent]:
    return world.events("context.noted")


async def _journal_text(world: World) -> str:
    """Every event and every blob an event names, as one string."""
    out: list[str] = []

    async def walk(value: JsonValue) -> None:
        if isinstance(value, dict):
            if isinstance(value.get("ref"), str) and isinstance(value.get("hash"), str):
                out.append((await world.blob(value)).decode("utf-8", "replace"))
            for inner in value.values():
                await walk(inner)
        elif isinstance(value, list):
            for inner in value:
                await walk(inner)

    for event in world.events():
        out.append(json.dumps(event.data))
        await walk(event.data)
    return "\n".join(out)


def _users(call: ModelCall) -> list[str]:
    return [str(m.content) for m in call.messages if isinstance(m, UserMessage)]


STANDING_TEXT = note_message([TEXTS["item_1"], TEXTS["item_2"]])


async def test_rn1_a_run_at_fold_9_journals_references_and_resolves_them_on_every_request() -> None:
    world, resolver = World(), Resolver()
    calls = await _run(world, NotedHost(), resolver, "run-1", looked_up(300, "a"), looked_up(300, "b"), answered())
    [noted] = _noted(world)
    assert noted.data == {"key": "standing", "refs": ["item_1", "item_2"], "hash": STANDING.hash}
    assert noted.critical, "an older worker must not skip it: it changes what the model is sent"
    journal = await _journal_text(world)
    assert TEXTS["item_1"] not in journal and TEXTS["item_2"] not in journal, "the journal holds no note text"
    for call in calls:
        assert _users(call)[:2] == ["look it up", STANDING_TEXT], "right after the run's input"
    for before, after in zip(calls, calls[1:], strict=False):
        assert dump(after.messages)[: len(before.messages)] == dump(before.messages), "each request extends the last"
    # One awaited call per request: its reduction check and its compile share it; the final transcript asks none.
    assert len(resolver.calls) == len(calls)


async def test_rn2_an_item_withdrawn_mid_run_is_a_marker_at_the_next_request() -> None:
    # Calls 1 and 2 serve requests 1 and 2; the item is withdrawn before the third request's call.
    world, resolver = World(), Resolver(withdraw_at=(3, "item_2"))
    calls = await _run(world, NotedHost(), resolver, "run-1", looked_up(300, "a"), looked_up(300, "b"), answered())
    assert [_users(call)[1] for call in calls[:2]] == [STANDING_TEXT, STANDING_TEXT]
    for call in calls[2:]:
        assert _users(call)[1] == note_message([TEXTS["item_1"], MISSING_NOTE_ITEM])
        assert all(TEXTS["item_2"] not in text for text in _users(call))
    assert len(_noted(world)) == 1, "the hash did not change: nothing journaled again"


async def test_rn3_a_note_is_journaled_once_per_session_and_again_only_when_its_hash_changes() -> None:
    world, resolver = World(), Resolver()
    host = NotedHost()
    _ = await _run(world, host, resolver, "run-1", looked_up(300, "a"), answered())
    second = await _run(world, host, resolver, "run-2", looked_up(300, "c"), answered(), text="and again")
    assert len(_noted(world)) == 1
    assert _users(second[-1]).count(STANDING_TEXT) == 1, "run 2 reads run 1's note where it was journaled"
    resolver.texts["item_3"] = "Kept: weekly report on Fridays."
    host.notes = (ResolvedNote("standing", ("item_1", "item_3"), "sha256:" + "2" * 64),)
    third = await _run(world, host, resolver, "run-3", looked_up(300, "d"), answered(), text="once more")
    assert [e.data["hash"] for e in _noted(world)] == [STANDING.hash, "sha256:" + "2" * 64]
    users = _users(third[-1])
    assert note_message([REPLACED_NOTE]) in users, "the earlier version is not shown beside the new one"
    assert STANDING_TEXT not in users
    assert users.count(note_message([TEXTS["item_1"], "Kept: weekly report on Fridays."])) == 1
    for before, after in zip(third, third[1:], strict=False):
        assert dump(after.messages)[: len(before.messages)] == dump(before.messages)


async def test_rn4_a_run_pinned_below_9_takes_its_resolved_notes_in_the_tail_and_journals_none() -> None:
    world, resolver = World(), Resolver()
    calls = await _run(
        world, NotedHost(), resolver, "run-1", looked_up(300, "a"), answered(), fold_version=RESOLVED_NOTES_FOLD_VERSION - 1
    )
    assert _noted(world) == []
    for call in calls:
        last = call.messages[-1]
        assert isinstance(last, UserMessage) and last.injected
        assert f"{TEXTS['item_1']}\n\n{TEXTS['item_2']}" in str(last.content), "today's tail path"
    assert TEXTS["item_1"] not in await _journal_text(world)


# rn5 (requests below fold 9 are main's) is test_fold8_request_goldens.py, against main's recorded goldens.


def test_rn6_a_worker_that_does_not_know_the_event_releases_the_run_instead_of_misrendering_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import harness_core.kernel.fold as fold

    event = JournalEvent.from_envelope(
        {
            "orgId": "org_1",
            "sessionId": "ses_1",
            "streamId": "ses_1",
            "seq": 1,
            "runId": "run_1",
            "type": "context.noted",
            "schemaVersion": 1,
            "critical": True,
            "ts": "2026-10-01T12:00:00.123Z",
            "writer": "worker",
            "visibility": "owner",
            "data": {"key": "standing", "refs": ["item_1"], "hash": STANDING.hash},
            "attemptId": "att_1",
            "fence": 3,
        }
    )
    [entry] = fold_session([event], stream_id="ses_1").entries
    assert entry.role == "note" and entry.note is not None and entry.note.refs == ["item_1"]
    assert FOLD_VERSION >= RESOLVED_NOTES_FOLD_VERSION
    def unknown(event_type: str) -> None:
        return None

    monkeypatch.setattr(fold, "_data_model", unknown)
    with pytest.raises(FoldIncompatible, match="unknown critical event type"):
        _ = fold_session([event], stream_id="ses_1")


async def test_rn7_a_summary_never_holds_a_note_s_text_and_the_note_is_journaled_again_after_it() -> None:
    world, resolver = World(), Resolver()
    usages = [300] * 5 + [9_000] + [300]
    calls = await _run(
        world, NotedHost(), resolver, "run-1", *(looked_up(u, f"q{i}") for i, u in enumerate(usages)), answered()
    )
    assert len(world.events("context.compacted")) == 1
    assert TEXTS["item_1"] not in await _journal_text(world), "not in the summary either"
    assert len(_noted(world)) == 2
    after = _users(calls[-1])
    assert after.count(STANDING_TEXT) == 1, "once in the request"
    summary = next(i for i, text in enumerate(after) if "a summary of the earlier conversation" in text)
    assert summary < after.index(STANDING_TEXT), "journaled again after the summary"


async def test_rn8_a_resumed_attempt_sends_the_same_bytes_and_journals_the_note_once() -> None:
    from harness_core.failpoints import Arm, Nth, Raise
    from harness_core.testing import armed
    from tests.unit.harness_core.durable.support import Crash

    async def requests(crash: bool) -> tuple[list[str], int]:
        world = World()
        replies = [looked_up(300, "a"), looked_up(300, "b"), answered()]
        world.admit(spec=_spec())
        if crash:
            _, port = scripted(*replies)
            with armed({"worker.model.after_response_commit": Arm(Raise(Crash), Nth(1))}):
                await world.crash(world.kernel(port, context=compiler(NotedHost()), notes=Resolver()))
            replies = replies[len(list(world.events("model.response"))) :]
        _, port = scripted(*replies)
        kernel = world.kernel(port, context=compiler(NotedHost()), notes=Resolver())
        assert (await world.run(kernel)).status == "completed"
        return [str(e.data["contextDigest"]) for e in world.events("model.request")], len(_noted(world))

    assert await requests(True) == await requests(False)


async def test_rn9_without_a_resolver_every_reference_is_the_missing_marker() -> None:
    world = World()
    world.admit("run-1", text="look it up", spec=_spec())
    _, port = scripted(answered())
    assert (await world.run(world.kernel(port, context=compiler(NotedHost())), "run-1")).status == "completed"
    assert _users(port.calls[0])[1] == note_message([MISSING_NOTE_ITEM, MISSING_NOTE_ITEM])


@dataclass
class ParticipantHost(Host):
    """``Host`` of one participant of a shared session: one note of its own, under ``key``."""

    who: str = "a"
    key: str = "standing"

    async def bands(self, call: ModelCall, turn: int, state: RunState) -> HostBands:
        bands = await super().bands(call, turn, state)
        digest = "sha256:" + ("a" if self.who == "a" else "b") * 64
        return replace(bands, tail=(), resolved_notes=(ResolvedNote(self.key, (f"{self.who}_item",), digest),))


def _texts_of(calls: Sequence[ModelCall]) -> str:
    return "\n".join(str(m.content) for call in calls for m in call.messages)


async def _shared_session(key_of: Callable[[str], str]) -> tuple[World, dict[str, Resolver], list[list[ModelCall]]]:
    """Participants a and b take turns in one shared session (a owns it), each with its own resolver."""
    world = World()
    resolvers = {who: Resolver(texts={f"{who}_item": f"{who.upper()}-ONLY kept note"}) for who in "ab"}
    runs: dict[str, list[str]] = {"a": [], "b": []}
    calls: list[list[ModelCall]] = []
    for i, who in enumerate("abab"):
        run_id = f"run-{who}{i}"
        audience = HistoryAudience(principal=who, owner="a", own_runs=frozenset(runs[who]))
        runs[who].append(run_id)
        host = ParticipantHost(who=who, key=key_of(who))
        calls.append(
            await _run(world, host, resolvers[who], run_id, looked_up(300, f"x{i}"), answered(), audience=audience)
        )
    return world, resolvers, calls


async def test_rn10_another_participant_s_note_is_never_resolved_or_shown() -> None:
    _, resolvers, calls = await _shared_session(lambda who: f"standing-{who}")
    for who, run_calls in zip("abab", calls, strict=True):
        other = "b" if who == "a" else "a"
        assert f"{other.upper()}-ONLY" not in _texts_of(run_calls), "the other participant's note text"
        assert f"{who.upper()}-ONLY" in _texts_of(run_calls)
    for who, resolver in resolvers.items():
        other = "b" if who == "a" else "a"
        assert all(f"{other}_item" not in refs for refs in resolver.calls), "never asked for another's references"


async def test_rn11_answers_only_and_pinned_runs_never_resolve_an_earlier_run_s_note() -> None:
    for mode in ({"answers_only_history": True}, {"pinned_history": ()}):
        world = World()
        earlier = Resolver(texts={"old_item": "EARLIER-RUN kept note"})
        old = NotedHost(notes=(ResolvedNote("standing-old", ("old_item",), "sha256:" + "3" * 64),))
        _ = await _run(world, old, earlier, "run-1", looked_up(300, "a"), answered())
        resolver = Resolver()
        calls = await _run(world, NotedHost(), resolver, "run-2", looked_up(300, "b"), answered(), text="again", **mode)
        assert "EARLIER-RUN" not in _texts_of(calls), mode
        assert all("old_item" not in refs for refs in resolver.calls), mode
        assert _users(calls[-1]).count(STANDING_TEXT) == 1, mode


async def test_rn12_participants_sharing_a_key_each_keep_their_own_note_journaled_once() -> None:
    world, _, calls = await _shared_session(lambda who: "standing")
    assert len(_noted(world)) == 2, "one per participant, not one per run"
    for run_calls in calls[2:]:
        assert all(note_message([REPLACED_NOTE]) not in _users(call) for call in run_calls)


@dataclass
class FailingResolver(Resolver):
    """A resolver whose store is down: its error message quotes what it was reading."""

    async def resolve(self, refs: Sequence[str]) -> Mapping[str, str]:
        self.calls.append(tuple(refs))
        raise RuntimeError(f"store down while reading {TEXTS['item_1']}")


async def test_rn13_a_resolver_outage_shows_the_unavailable_marker_and_the_run_goes_on(
    caplog: pytest.LogCaptureFixture,
) -> None:
    world = World()
    with caplog.at_level(logging.DEBUG):
        calls = await _run(world, NotedHost(), FailingResolver(), "run-1", looked_up(300, "a"), answered())
    for call in calls:
        assert _users(call)[1] == note_message([UNAVAILABLE_NOTE_ITEM, UNAVAILABLE_NOTE_ITEM])
    assert len(_noted(world)) == 1, "the note is journaled by reference all the same"
    assert_text_free(caplog.records, TEXTS["item_1"])
    # One line per request, each asking again: the failure is the request's, never kept for the run.
    lines = [r for r in caplog.records if r.getMessage().startswith("context.notes_unavailable")]
    assert len(lines) == len(calls)
    for request in range(len(calls)):
        _ = logged_line([lines[request]], logging.WARNING, "context.notes_unavailable", "RuntimeError")


@pytest.mark.parametrize(
    "note",
    [
        ResolvedNote("k", tuple(f"i{n}" for n in range(257)), STANDING.hash),
        ResolvedNote("has space/!", ("item_1",), STANDING.hash),
        ResolvedNote("k", ("item_1",), "md5:abc"),
        ResolvedNote("k", ("not an id",), STANDING.hash),
    ],
    ids=["257_refs", "bad_key", "bad_hash", "bad_ref"],
)
async def test_rn14_a_malformed_note_is_dropped_before_the_model_call_and_the_run_completes(
    note: ResolvedNote, caplog: pytest.LogCaptureFixture
) -> None:
    world = World()
    with caplog.at_level(logging.DEBUG):
        calls = await _run(world, NotedHost(notes=(note, STANDING)), Resolver(), "run-1", answered())
    assert _noted(world)[0].data["key"] == "standing" and len(_noted(world)) == 1
    assert note_message([INVALID_NOTE]) in _users(calls[0])
    assert _users(calls[0])[1] == STANDING_TEXT, "the well-formed note is untouched"
    _ = logged_line(caplog.records, logging.WARNING, "context.note_dropped", "malformed")


async def test_rn14b_a_note_naming_nothing_is_no_note() -> None:
    world = World()
    calls = await _run(world, NotedHost(notes=(ResolvedNote("cards", (), STANDING.hash),)), Resolver(), "run-1", answered())
    assert _noted(world) == [] and _users(calls[0]) == ["look it up"]


async def test_rn15_a_trace_records_a_note_s_references_never_its_text() -> None:
    from harness_core.models.transports.opik_tracing import OpikTracingTransport
    from tests.support.opik_client import opik_spans_recorded
    from tests.unit.harness.security.test_qa14_opik_traces import _Transport  # pyright: ignore[reportPrivateUsage]

    world = World()
    calls = await _run(world, NotedHost(), Resolver(), "run-1", looked_up(300, "a"), answered())
    tail = await _run(
        World(), NotedHost(), Resolver(), "run-1", answered(), fold_version=RESOLVED_NOTES_FOLD_VERSION - 1
    )
    for call in (calls[-1], tail[-1]):
        noted = [m for m in call.messages if isinstance(m, UserMessage) and m.note_refs]
        assert [m.note_refs for m in noted] == [STANDING.refs], "the note's message carries its references"
        with opik_spans_recorded() as recorded:
            transport = OpikTracingTransport(_Transport(answer="ok"))  # type: ignore[arg-type]
            _ = await transport.complete(messages=list(call.messages), system=call.system)
        traced = str([(r.opened, vars(r.span)) for r in recorded])
        assert TEXTS["item_1"] not in traced and TEXTS["item_2"] not in traced
        assert "item_1" in traced and "item_2" in traced, "its references stand in"


async def test_rn16_under_a_node_that_does_not_name_resolved_notes_the_run_takes_the_tail_path() -> None:
    for accepts, journaled in ((frozenset[str](), 0), (frozenset({RESOLVED_NOTES}), 1)):
        world = World(journal_accepts=accepts)
        world.admit("run-1", text="look it up", spec=_spec())
        _, port = scripted(looked_up(300, "a"), answered())
        kernel = world.kernel(port, context=compiler(NotedHost()), notes=Resolver())
        assert (await world.run(kernel, "run-1")).status == "completed"
        assert len(_noted(world)) == journaled
        last = port.calls[-1].messages[-1]
        assert (str(last.content) == STANDING_TEXT) is (journaled == 0), "the tail carries it only when not journaled"


async def test_rn17_the_final_transcript_holds_references_not_text() -> None:
    world = World()
    world.admit("run-1", text="look it up", spec=_spec())
    _, port = scripted(answered())
    resolver = Resolver()
    disposition = await world.run(world.kernel(port, context=compiler(NotedHost()), notes=resolver), "run-1")
    transcript = "\n".join(str(m.content) for m in disposition.transcript)
    assert TEXTS["item_1"] not in transcript
    assert note_reference(STANDING.refs) in transcript
    assert len(resolver.calls) == len(port.calls)


async def test_rn18_when_the_fleet_gate_turns_off_the_request_shows_one_version_of_a_note() -> None:
    """Run 1 journals ``standing`` at one hash; then Node stops naming ``resolved_notes`` and run 2's
    host holds the key at a new hash, which takes the tail. The journaled version reads as replaced."""
    world = World(journal_accepts=frozenset({RESOLVED_NOTES}))
    resolver = Resolver(texts={"item_1": "OLD version", "item_3": "NEW version"})
    _ = await _run(world, NotedHost(notes=(ResolvedNote("standing", ("item_1",), STANDING.hash),)), resolver, "run-1", answered())
    world.journal._accepts = frozenset()  # pyright: ignore[reportPrivateUsage] - Node stops naming it
    newer = ResolvedNote("standing", ("item_3",), "sha256:" + "4" * 64)
    calls = await _run(world, NotedHost(notes=(newer,)), resolver, "run-2", looked_up(300, "a"), answered(), text="again")
    assert len(_noted(world)) == 1, "nothing journaled with the gate off"
    for call in calls:
        users = _users(call)
        assert not any("OLD version" in u for u in users), "the journaled version is not shown beside the new one"
        assert users.count(note_message(["NEW version"])) == 1
        assert note_message([REPLACED_NOTE]) in users


async def test_rn19_a_request_reads_every_note_from_one_answer() -> None:
    """The history's note and a fresh note naming the same item read it the same way, even when the item is withdrawn
    between the request's first rendering and the fresh note's resolution."""
    world = World()
    resolver = Resolver()
    old = ResolvedNote("standing", ("item_1",), STANDING.hash)
    _ = await _run(world, NotedHost(notes=(old,)), resolver, "run-1", answered())
    resolver.withdraw_at = (len(resolver.calls) + 2, "item_1")
    cards = ResolvedNote("cards-run-2", ("item_1", "item_2"), "sha256:" + "5" * 64)
    calls = await _run(world, NotedHost(notes=(old, cards)), resolver, "run-2", looked_up(300, "a"), answered(), text="again")
    for call in calls:
        notes = [str(m.content) for m in call.messages if isinstance(m, UserMessage) and m.note_refs]
        assert len(notes) == 2
        assert all(TEXTS["item_1"] not in n for n in notes), "one answer: withdrawn in both, never shown in one"
