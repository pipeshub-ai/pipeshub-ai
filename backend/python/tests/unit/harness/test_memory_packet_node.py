"""Memory v2 B1 (PipesHub): Node's packet gate as the run's ``PacketHost``, the worker's memory index as its
``PacketSearch``, the assembler's choice of which runs get a packet, and the flow rule's memory fact."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import httpx
import pytest

from app.harness.assembly.assembler import packet_steps, run_notes, run_packet
from app.harness.labels import SessionSourceLedger
from app.harness.memories import MEMORY_PACKET, MEMORY_PACKET_ANSWERS
from app.harness.memory_packet import IndexPacketSearch, NodePacketHost, SearchRanker
from app.modules.memory_index.index import MemoryHit, SaidRange
from app.modules.memory_index.passages import passages
from app.modules.memory_index.search import FoundPart, SearchAnswer, SearchOutcome
from harness_core.journal.types import JournalEvent, JournalUnavailable
from harness_core.logs import HarnessLog
from harness_core.memories.packet import (
    PACKET_SLOT,
    GivenPassages,
    MemoryPacketResolver,
    MemoryPacketStep,
    PacketCandidate,
    PacketOff,
    PacketUnavailable,
    RoutedNoteResolver,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

LOG = HarnessLog.named("tests.memory_packet")
KEY = "b" * 64
LONG = " ".join(f"word{n}" for n in range(1200))


class Route:
    """An attempt route answering the packet route from ``answers`` (one per call), recording the bodies sent."""

    def __init__(self, *answers: object) -> None:
        self.answers = list(answers)
        self.bodies: list[dict[str, Any]] = []

    def log(self, name: str) -> HarnessLog:
        return HarnessLog.named(name)

    async def post(self, suffix: str, *, body: dict[str, Any], operation: str) -> httpx.Response:
        assert (suffix, operation) == ("/memories/packet", "memory.packet")
        self.bodies.append(body)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        status, payload = answer if isinstance(answer, tuple) else (200, answer)
        return httpx.Response(status, json=payload)


def _part(text: str, key: str = KEY, **over: object) -> dict[str, object]:
    return {"contentKey": key, "text": text, "speaker": "user", "saidAt": 1_767_225_600_000, "origin": "unknown", **over}


async def test_np1_the_probe_reads_the_sequence_or_off_and_an_outage_raises() -> None:
    assert await NodePacketHost(Route({"outcome": "checked", "seq": 9, "parts": []})).probe() == 9  # type: ignore[arg-type]
    assert await NodePacketHost(Route({"outcome": "off"})).probe() is None  # type: ignore[arg-type]
    for answer in ({"outcome": "incomplete"}, (503, {"error": "x"}), {"outcome": "checked"}, JournalUnavailable("down"), (200, [])):
        with pytest.raises(PacketUnavailable):
            await NodePacketHost(Route(answer)).probe()  # type: ignore[arg-type]
    route = Route({"outcome": "checked", "seq": 1, "parts": []})
    await NodePacketHost(route).probe()  # type: ignore[arg-type]
    assert route.bodies == [{"contentKeys": []}]


async def test_np2_serve_cuts_only_a_passage_the_index_would_write_from_the_words_node_read() -> None:
    first = passages(LONG)[0]
    route = Route({"outcome": "checked", "seq": 1, "parts": [_part(LONG)]})
    served = await NodePacketHost(route).serve([  # type: ignore[arg-type]
        PacketCandidate(KEY, *first),
        PacketCandidate(KEY, 0, len(LONG)),
        PacketCandidate(KEY, 3, 9),  # a span no passage has: stale or forged, never cut
        PacketCandidate("c" * 64, 0, 4),  # not served: left out, unnamed
    ])
    assert [(p.candidate.start, p.candidate.end) for p in served] == [first, (0, len(LONG))]
    assert served[0].text == LONG[first[0]:first[1]] and served[0].origin == "unknown"
    assert route.bodies == [{"contentKeys": [KEY, "c" * 64]}]


async def test_np3_serve_asks_fifty_keys_a_call_and_memory_turned_off_meanwhile_is_off() -> None:
    keys = [f"{n:064x}" for n in range(60)]
    route = Route({"outcome": "checked", "seq": 1, "parts": [_part("hi", k) for k in keys[:50]]},
                  {"outcome": "checked", "seq": 1, "parts": [_part("hi", k) for k in keys[50:]]})
    served = await NodePacketHost(route).serve([PacketCandidate(k, 0, 2) for k in keys])  # type: ignore[arg-type]
    assert len(served) == 60 and [len(b["contentKeys"]) for b in route.bodies] == [50, 10]
    # Memory turned off since the probe is "off", never "the gate allowed nothing".
    with pytest.raises(PacketOff):
        await NodePacketHost(Route({"outcome": "off"})).serve([PacketCandidate(KEY, 0, 2)])  # type: ignore[arg-type]
    with pytest.raises(PacketUnavailable):
        await NodePacketHost(Route({"outcome": "checked", "parts": [_part("hi", saidAt="x")]})).serve(  # type: ignore[arg-type]
            [PacketCandidate(KEY, 0, 2)])


class _Search:
    def __init__(self, answer: SearchAnswer | Exception) -> None:
        self.answer = answer
        self.asked: list[tuple[Any, ...]] = []
        self.periods: list[SaidRange | None] = []

    async def search(
        self, org_id: str, partition: Any, query: str, *, authority_seq: int, limit: int, speakers: Sequence[str] = (),  # noqa: ANN401
        said: SaidRange | None = None,
    ) -> SearchAnswer:
        self.asked.append((org_id, str(partition), query, authority_seq, limit, tuple(speakers)))
        self.periods.append(said)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def _found(*spans: tuple[int, int]) -> tuple[FoundPart, ...]:
    return tuple(FoundPart(MemoryHit(KEY, "part", 1, span, "t", "personal", "active")) for span in spans)


async def test_np4_the_index_search_is_the_person_s_own_partition_and_says_when_it_cannot_vouch() -> None:
    search = _Search(SearchAnswer(SearchOutcome.RESULTS, (), _found((0, 5))))

    async def factory() -> Any:  # noqa: ANN401
        return search

    packet = IndexPacketSearch(factory, org_id="org-1", actor_id="alice", logger=LOG._logger)  # type: ignore[attr-defined]
    found = await packet.search("venue", 7, 20)
    assert found.outcome == "results" and found.complete and found.candidates == (PacketCandidate(KEY, 0, 5),)
    # The person's own words by default: an answer the gate would refuse never takes the search's places.
    assert search.asked == [("org-1", "person:alice", "venue", 7, 20, ("user",))]
    search.answer = SearchAnswer(SearchOutcome.RESULTS, ("index_lagging",), _found((0, 5)))
    assert not (await packet.search("venue", 7, 20)).complete
    search.answer = SearchAnswer(SearchOutcome.INCOMPLETE, ("dense_unavailable", "lexical_unavailable"), ())
    assert (await packet.search("venue", 7, 20)).outcome == "incomplete"
    search.answer = RuntimeError("store said: secret query text")
    with pytest.raises(PacketUnavailable):
        await packet.search("venue", 7, 20)


async def test_np4b_a_period_reaches_the_index_and_parts_outside_it_come_back_marked() -> None:
    """Memory v2 B2: ``recall_memories``'s dates become the index's said range; a part said outside it is marked."""
    inside = FoundPart(MemoryHit(KEY, "part", 1, (0, 5), "t", "personal", "active"))
    outside = FoundPart(MemoryHit("c" * 64, "part", 1, (0, 4), "t", "personal", "active"), outside_period=True)
    search = _Search(SearchAnswer(SearchOutcome.RESULTS, (), (inside, outside)))

    async def factory() -> Any:  # noqa: ANN401
        return search

    packet = IndexPacketSearch(factory, org_id="org-1", actor_id="alice", logger=LOG._logger)  # type: ignore[attr-defined]
    found = await packet.search("venue", 7, 50, said=(1_000, None))
    assert search.periods == [SaidRange(1_000, None)]
    assert found.outside == frozenset({PacketCandidate("c" * 64, 0, 4)})
    _ = await packet.search("venue", 7, 50)
    assert search.periods[-1] is None


async def test_np8_the_recall_tool_names_itself_to_node_and_the_packet_body_stays_as_b1_sent_it() -> None:
    route = Route({"outcome": "checked", "seq": 1, "parts": []})
    await NodePacketHost(route, via="tool").probe()  # type: ignore[arg-type]
    await NodePacketHost(route).probe()  # type: ignore[arg-type]
    assert route.bodies == [{"contentKeys": [], "via": "tool"}, {"contentKeys": []}]


class _Reranker:
    model_name = "test"

    def __init__(self) -> None:
        self.asked: list[list[str]] = []

    async def rerank(self, query: str, documents: Sequence[str], top_n: int | None = None) -> list[Any]:
        self.asked.append(list(documents))
        return [SimpleNamespace(index=1, score=0.9), SimpleNamespace(index=0, score=0.1)]


def _mode(private: bool, reranker_class: str = "cpu_small") -> Any:  # noqa: ANN401
    return SimpleNamespace(private=private, policy=SimpleNamespace(reranker_class=reranker_class))


async def test_np9_the_ranker_is_search_s_choice_for_the_org_and_an_unread_mode_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.ai_mode import runtime
    from app.modules.reranker import factory
    from app.modules.retrieval import evidence_plan

    local, hosted = _Reranker(), _Reranker()
    mode: list[Any] = [_mode(private=True)]

    class Resolver:
        async def resolve_for_chat(self, org_id: str) -> Any:  # noqa: ANN401
            if isinstance(mode[0], Exception):
                raise mode[0]
            return mode[0]

    async def hosted_choice(config: object) -> Any:  # noqa: ANN401
        return hosted

    monkeypatch.setattr(runtime, "shared_resolver", lambda config: Resolver())
    monkeypatch.setattr(factory, "reranker_for_class", lambda cls, config: local if cls == "cpu_small" else None)
    monkeypatch.setattr(evidence_plan, "hosted_reranker", hosted_choice)
    ranker = SearchRanker(object(), "org-1")  # type: ignore[arg-type]
    assert list(await ranker.order("which venue did we pick", ["a", "b"])) == [1, 0]
    assert local.asked == [["a", "b"]] and hosted.asked == []
    assert list(await ranker.order("quel lieu avons-nous choisi pour le séminaire", ["a", "b"])) == [0, 1], (
        "the local cross-encoder is English only, as in search"
    )
    mode[0] = _mode(private=False)
    assert list(await ranker.order("which venue", ["a", "b"])) == [1, 0] and hosted.asked == [["a", "b"]]
    mode[0] = RuntimeError("mode store down")
    assert list(await ranker.order("which venue", ["a", "b"])) == [0, 1]
    assert len(hosted.asked) == 1, "an unread mode never falls through to the hosted service"


def _claim(*, features: Sequence[str] = (MEMORY_PACKET,), run_kind: str = "top", trigger: object = None) -> Any:  # noqa: ANN401
    return SimpleNamespace(
        attempt_route=Route({"outcome": "off"}),
        spec=SimpleNamespace(run_kind=run_kind),
        trigger_context=trigger,
        journal_accepts=lambda name: name in features,
    )


def _run(**over: object) -> Any:  # noqa: ANN401
    base = {"org_id": "org-1", "actor_id": "alice", "run_id": "run-1", "sub_agent": None, "timezone": None,
            "previous_conversations": ({"role": "user_query", "content": "planning the offsite"},
                                       {"role": "bot_response", "content": "sure"})}
    return SimpleNamespace(**{**base, **over})


async def _search() -> Any:  # noqa: ANN401
    raise AssertionError("not searched here")


def test_np5_only_a_person_s_own_top_level_run_under_a_node_that_serves_it_gets_a_packet() -> None:
    assert run_packet(_run(), _claim(), _search) is not None
    assert run_packet(_run(), _claim(), None) is None, "no memory index in this process"
    assert run_packet(_run(), _claim(features=()), _search) is None, "Node does not serve the packet"
    assert run_packet(_run(), _claim(run_kind="child"), _search) is None
    assert run_packet(_run(sub_agent=object()), _claim(), _search) is None
    assert run_packet(_run(), _claim(trigger={"kind": "schedule"}), _search) is None
    (step,) = packet_steps(run_packet(_run(), _claim(), _search), _run(), LOG)
    assert isinstance(step, MemoryPacketStep) and step._previous == "planning the offsite"
    assert packet_steps(None, _run(), LOG) == ()


def test_np6_the_run_s_notes_route_passages_to_the_packet_and_the_rest_to_the_standing_note() -> None:
    packet = run_packet(_run(), _claim(), _search)
    alone = run_notes(None, packet, LOG)
    assert isinstance(alone, GivenPassages) and isinstance(alone._inner, MemoryPacketResolver)
    memory = SimpleNamespace(source=object(), zone=None, recalled=True)
    routed = run_notes(memory, packet, LOG)  # type: ignore[arg-type]
    assert isinstance(routed, GivenPassages) and isinstance(routed._inner, RoutedNoteResolver)
    assert run_notes(None, None, LOG) is None


def _event(seq: int, type_: str, data: dict[str, Any], run_id: str = "run-1") -> JournalEvent:
    return JournalEvent(org_id="org-1", session_id="s1", stream_id="s1", seq=seq, run_id=run_id, type=type_,
                        critical=False, ts="2026-01-01T00:00:00.000Z", writer="worker", data=data)


def test_np7_a_run_given_passages_makes_its_session_private_for_the_flow_rule() -> None:
    ledger = SessionSourceLedger()
    ledger.apply([
        _event(1, "run.admitted", {"runKind": "interactive", "principalRef": "user:alice"}),
        _event(2, "loop.state_saved", {"slots": {PACKET_SLOT: {"outcome": "none", "text": "x"}}}),
    ])
    assert ledger.source_records("run-1") == frozenset()
    ledger.apply([_event(3, "loop.state_saved", {"slots": {PACKET_SLOT: {
        "outcome": "results", "note": {"key": "memory.packet.run-1", "refs": ["packet:header", f"passage:{KEY}:0-5"],
                                       "hash": "sha256:" + "0" * 64}}}})])
    assert ledger.source_records("run-1") == frozenset({"memory:user:alice"})


def test_np8_the_packet_s_budget_and_candidates_are_bounded_deployment_settings_with_unchanged_defaults() -> None:
    from app.harness.assembly.assembler import PacketSettings, packet_settings_from_env

    assert packet_settings_from_env({}) == PacketSettings(tokens=1_500, candidates=20), "unset: the shipped defaults"
    assert packet_settings_from_env({"HARNESS_MEMORY_PACKET_TOKENS": " ", "HARNESS_MEMORY_PACKET_CANDIDATES": ""}) == (
        PacketSettings(1_500, 20))
    assert packet_settings_from_env({"HARNESS_MEMORY_PACKET_TOKENS": "28000", "HARNESS_MEMORY_PACKET_CANDIDATES": "50"}) == (
        PacketSettings(28_000, 50))
    assert packet_settings_from_env({"HARNESS_MEMORY_PACKET_TOKENS": "500", "HARNESS_MEMORY_PACKET_CANDIDATES": "1"}) == (
        PacketSettings(500, 1))
    assert packet_settings_from_env({"HARNESS_MEMORY_PACKET_TOKENS": "32000"}).tokens == 32_000
    for name, bad in [("HARNESS_MEMORY_PACKET_TOKENS", "499"), ("HARNESS_MEMORY_PACKET_TOKENS", "32001"),
                      ("HARNESS_MEMORY_PACKET_TOKENS", "1.5k"), ("HARNESS_MEMORY_PACKET_CANDIDATES", "0"),
                      ("HARNESS_MEMORY_PACKET_CANDIDATES", "51"), ("HARNESS_MEMORY_PACKET_CANDIDATES", "-3")]:
        with pytest.raises(ValueError, match=name):
            packet_settings_from_env({name: bad})


async def test_np9_the_step_asks_the_search_for_its_candidates_and_fits_its_budget() -> None:
    from app.harness.assembly.assembler import PacketSettings

    packet = run_packet(_run(), _claim(), _search)
    (default,) = packet_steps(packet, _run(), LOG)
    assert (default._budget, default._candidates) == (1_500, 20)
    (wide,) = packet_steps(packet, _run(), LOG, PacketSettings(28_000, 50))
    assert (wide._budget, wide._candidates) == (28_000, 50)

    class Host:
        async def probe(self) -> int:
            return 7

        async def serve(self, candidates: Sequence[PacketCandidate]) -> tuple[()]:
            return ()

    limits: list[int] = []

    class Search:
        async def search(self, query: str, seq: int, limit: int, **_: object) -> Any:  # noqa: ANN401
            limits.append(limit)
            from harness_core.memories.packet import SearchFound
            return SearchFound("none", ())

    await MemoryPacketStep(Host(), Search(), run_id="run-1", log=LOG, candidates=50).run("plans")
    assert limits == [50]


def test_np10_only_recall_memories_searches_answers_and_only_under_a_node_that_serves_them() -> None:
    """Memory v2, answer passages: the pushed packet stays the person's words (ADR-MEM-06 E11); the tool's search takes
    answers too only where Node names ``memory_packet_answers``, so a refused answer never takes a candidate's place."""
    plain = run_packet(_run(), _claim(), _search)
    assert plain is not None and plain.search._speakers == ("user",)
    assert plain.tool_search is plain.search
    both = run_packet(_run(), _claim(features=(MEMORY_PACKET, MEMORY_PACKET_ANSWERS)), _search)
    assert both is not None and both.search._speakers == ("user",)
    assert both.tool_search is not None and both.tool_search._speakers == ("user", "assistant")
    assert run_packet(_run(), _claim(features=(MEMORY_PACKET_ANSWERS,)), _search) is None, "no packet, no answers"


async def test_np11_a_permitted_answer_reaches_the_model_through_recall_memories_marked_as_the_assistant_s() -> None:
    """Worker path end to end: the tool's index search over both speakers, Node's gate answer (an answer it allowed),
    the recall tool, and the kernel: the next model call reads the answer as the assistant's, under the rule for it."""
    from harness_core.kernel.durable import ToolExecution
    from harness_core.memories.packet import ANSWER_RULE
    from harness_core.memories.passage_recall import PassageRecall
    from harness_core.memories.recall_tool import RecallMemoriesTool
    from harness_core.testing import Reply, ToolCallSpec
    from harness_core.testing.run_spec import minimal_run_spec
    from tests.unit.harness_core.context.kernel_support import answered
    from tests.unit.harness_core.durable.support import World, scripted

    said = "I suggested the lakeside venue for the offsite."
    search = _Search(SearchAnswer(SearchOutcome.RESULTS, (), _found((0, len(said)))))

    async def factory() -> Any:  # noqa: ANN401
        return search

    route = Route({"outcome": "checked", "seq": 3, "parts": []},
                  {"outcome": "checked", "seq": 3, "parts": [_part(said, speaker="assistant")]})
    recall = PassageRecall(
        NodePacketHost(route, via="tool"),  # type: ignore[arg-type]
        IndexPacketSearch(factory, org_id="org-1", actor_id="alice", logger=LOG._logger,  # type: ignore[attr-defined]
                          speakers=("user", "assistant")),
        log=LOG,
    )
    labels: list[dict[str, Any]] = []
    tool = RecallMemoriesTool(None, labels, passages=recall, given=set())

    async def recall_memories(args: Any, _ctx: Any) -> ToolExecution:  # noqa: ANN401
        out = await tool.execute(**dict(args))
        return ToolExecution(status="ok" if out.success else "error", content={"result": out.data})

    world = World()
    world.tools.add("recall_memories", recall_memories, tags=[("category", "read")])
    world.admit("run-1", text="what did you suggest for the offsite?", spec=minimal_run_spec(max_turns=5))
    _, port = scripted(
        Reply(tool_calls=[ToolCallSpec(id="call-1", name="recall_memories", args={"query": "offsite venue"})]),
        answered(100),
    )
    assert (await world.run(world.kernel(port), "run-1")).status == "completed"
    assert search.asked[0][-1] == ("user", "assistant")
    assert route.bodies[-1] == {"contentKeys": [KEY], "via": "tool"}
    (result,) = [json.loads(m.content)["result"] for m in port.calls[-1].messages if m.role == "tool"]
    assert '<passage said="2026-01-01" speaker="assistant" origin="answer">' + said + "</passage>" in result
    assert ANSWER_RULE in result
    # The answer's reference joins the run's label: an answer made of it is never served again.
    assert [entry["skill"] for entry in labels] == [f"memory:passage:{KEY}:0-{len(said)}"]


async def test_np12_an_answer_brings_the_passages_it_rested_on_into_the_run_s_label_flat() -> None:
    """AS2, no recursion: a run given an answer names the answer's reference and every ``passage:`` reference its label
    named (``restsOn``), so its own answer rests on them directly and erasing any withdraws it too."""
    from harness_core.memories.passage_recall import PassageRecall
    from harness_core.memories.recall_tool import RecallMemoriesTool

    said = "Your sister is called Mira."
    rested = [f"passage:{'c' * 64}:0-24", f"passage:{'d' * 64}:3-9"]
    search = _Search(SearchAnswer(SearchOutcome.RESULTS, (), _found((0, len(said)))))

    async def factory() -> Any:  # noqa: ANN401
        return search

    def tool_for(*answers: object) -> tuple[RecallMemoriesTool, list[dict[str, Any]]]:
        recall = PassageRecall(
            NodePacketHost(Route(*answers), via="tool"),  # type: ignore[arg-type]
            IndexPacketSearch(factory, org_id="org-1", actor_id="alice", logger=LOG._logger,  # type: ignore[attr-defined]
                              speakers=("user", "assistant")),
            log=LOG,
        )
        labels: list[dict[str, Any]] = []
        return RecallMemoriesTool(None, labels, passages=recall, given=set()), labels

    probe = {"outcome": "checked", "seq": 3, "parts": []}
    tool, labels = tool_for(probe, {"outcome": "checked", "seq": 3,
                                    "parts": [_part(said, speaker="assistant", restsOn=[*rested, rested[0]])]})
    assert (await tool.execute(query="sister")).success
    assert [entry["skill"] for entry in labels] == [f"memory:passage:{KEY}:0-{len(said)}", *(f"memory:{r}" for r in rested)]
    assert all(entry["label"] == {"complete": True, "sources": []} for entry in labels)
    # A malformed list is an invalid answer, never a part served with nothing it rests on.
    for bad in (["mem-1"], "passage:x:0-1", [7]):
        with pytest.raises(PacketUnavailable):
            await NodePacketHost(Route({"outcome": "checked", "seq": 1, "parts": [_part("hi", restsOn=bad)]})).serve(  # type: ignore[arg-type]
                [PacketCandidate(KEY, 0, 2)])
