"""P7.3 PY-3, PY-5, PY-6, PY-8 (PipesHub): Node's memory routes as a ``MemorySource`` against the real
Node routes, what a run journals about what it was given, the assembler's wiring, and engines."""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import httpx
import pytest

from app.harness.assembly.assembler import _context_host, memory_notes, run_memory
from app.harness.assembly.context import MemoryPinRef
from app.harness.assembly.context_compiler import build_context_compiler
from app.harness.contracts.generated.pipeshub.events.x_pipeshub_memory_recalled import (
    PipeshubMemoryRecalledData,
)
from app.harness.engines.durable import engine_memory
from app.harness.engines.presenter import PipesHubEngineRunPresenter
from app.harness.journal_node import NodeJournal
from app.harness.memories import (
    RECALLED_EVENT,
    NodeMemorySource,
    recalled_data,
    recalled_event_for,
    source_free,
)
from harness_core.contracts import dump_contract, validate_contract
from harness_core.engines.durable.ports import ProgressStamp
from harness_core.journal.types import AttemptToken
from harness_core.logs import HarnessLog
from harness_core.memories import (
    MEMORY_SLOT,
    UNAVAILABLE_NOTE,
    InMemoryMemorySource,
    MemoryContextHost,
    MemoryRecallStep,
    RecalledMemory,
    render_memories,
)
from harness_core.memories.recall import memory_ref
from harness_core.memories.recall_tool import RecallMemoriesTool
from harness_core.testing.contracts.memories import (
    FROM_RECORD,
    MemorySourceContract,
    MemoryWorld,
)
from harness_core.testing.run_spec import minimal_run_spec
from harness_engines.claude_code.launch import FIXED_ENV
from harness_engines.codex.launch import FEATURES_OFF
from tests.unit.harness.test_node_journal_contract import (
    LEASE_MS,
    _Credential,
    node_server,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from app.harness.journal_node.client import AttemptRoute
    from harness_core.memories import MemoryScope, MemorySource
    from tests.unit.harness.test_node_journal_contract import _NodeServer

__all__ = ["node_server"]

ORG = "org-contract"
SESSION = "ses-memory"
LOG = HarnessLog.named("tests.memories")
PREF = RecalledMemory("mem_pref", "user", "preference", "Prefers German.", {"complete": True, "sources": []})


class _NodeWorld:
    """Memories as Node stores them (accepted, the run's actor's, in this session), a run whose spec pins them.
    ``unnamed_reads``: what each says of reads its label does not name; None, nothing, as one stored before they did."""

    def __init__(self, server: _NodeServer) -> None:
        self.control = server.control
        _ = self.control.post("/reset").raise_for_status()
        _ = self.control.post("/memory/policy", json={"mode": "user", "review": "auto"}).raise_for_status()
        self.journal = NodeJournal(base_url=server.base_url, credentials=_Credential(server.credential), lease_ms=LEASE_MS)
        self.runs = 0

    async def source(
        self,
        recalled: Sequence[RecalledMemory],
        write_scopes: Sequence[MemoryScope],
        *,
        unnamed_reads: bool | None = False,
        created_at: object = None,
    ) -> MemorySource:
        for i, memory in enumerate(recalled):
            _ = self.control.post(
                "/memory/seed",
                json={
                    "memoryId": memory.memory_id,
                    "scope": memory.scope,
                    "kind": memory.kind,
                    "content": memory.content,
                    "label": dict(memory.label),
                    **({} if unnamed_reads is None else {"unnamedReads": unnamed_reads}),
                    "status": "accepted",
                    "agentKey": None,
                    "sessionId": SESSION,
                    "runId": None,
                    "origin": "model",
                    "createdAt": 1_000 - i,
                    "updatedAt": 1_000 - i,
                    "reviewedBy": None,
                    "reviewedAt": None,
                },
            ).raise_for_status()
        self.runs += 1
        run_id = f"run-memory-{self.runs}"
        spec = cast("dict[str, Any]", dump_contract(minimal_run_spec()))
        spec["extensions"] = {
            "x.pipeshub": {"memory": {"recalled": [m.memory_id for m in recalled], "writeScopes": list(write_scopes)}}
        }
        _ = self.control.post(
            "/admit", json={"runId": run_id, "sessionId": SESSION, "inputText": "hi", "spec": spec, "orgId": ORG}
        ).raise_for_status()
        claim = await self.journal.claim(run_id, worker_id="w1", org_id=ORG)
        assert claim is not None
        route = self.journal.attempt_route(AttemptToken(claim.run_id, claim.attempt_id, claim.fence))
        return NodeMemorySource(
            route if created_at is None else cast("Any", _SendsCreatedAt(route, created_at)), known_query=True
        )

    async def forget(self, memory_id: str) -> None:
        _ = self.control.post("/memory/delete", json={"memoryId": memory_id}).raise_for_status()


class _SendsCreatedAt:
    """The real route, with each memory Node answers carrying ``createdAt`` as the Node follow-up will send it."""

    def __init__(self, route: AttemptRoute, created_at: object) -> None:
        self._route = route
        self._created_at = created_at

    def log(self, name: str) -> HarnessLog:
        return self._route.log(name)

    async def get(self, path: str, **kwargs: Any) -> httpx.Response:  # noqa: ANN401 - passed through
        response = await self._route.get(path, **kwargs)
        body = response.json()
        for item in body.get("memories", []):
            item["createdAt"] = self._created_at
        return httpx.Response(response.status_code, json=body)


class TestNodeMemorySource(MemorySourceContract):
    @pytest.fixture
    def memory_world(self, node_server: _NodeServer) -> MemoryWorld:
        return _NodeWorld(node_server)


async def test_a_pinned_memory_with_sources_is_only_looked_up_and_only_where_the_person_can_read_them(
    node_server: _NodeServer,
) -> None:
    unreadable = RecalledMemory(
        "mem_other", "user", "fact", "The Q4 plan names Lee.", {"complete": True, "sources": [{"kind": "indexed", "recordId": "r2"}]}
    )
    source = await _NodeWorld(node_server).source([PREF, unreadable, FROM_RECORD], ["user"])
    assert [m.memory_id for m in await source.recall()] == ["mem_pref"]
    assert [m.memory_id for m in await source.search("Who does the plan name?")] == ["mem_rec"]


@pytest.mark.parametrize("unnamed_reads", [True, None], ids=["may-rest-on-one", "stored-before-it-was-said"])
async def test_a_memory_not_known_to_be_learned_from_nothing_is_looked_up_by_its_owner_never_given(
    node_server: _NodeServer, unnamed_reads: bool | None,
) -> None:
    source = await _NodeWorld(node_server).source([PREF], ["user"], unnamed_reads=unnamed_reads)
    assert list(await source.recall()) == []
    assert [m.memory_id for m in await source.search("German")] == ["mem_pref"]


async def test_py3_a_proposal_reaches_node_pending_with_the_run_s_actor_and_session(node_server: _NodeServer) -> None:
    from harness_core.memories import MemoryProposal

    world = _NodeWorld(node_server)
    source = await world.source([], ["user"])
    proposed = await source.propose(MemoryProposal("Likes tea.", "preference", "user"))
    stored = world.control.get("/memory/get", params={"memoryId": proposed.memory_id}).json()["memory"]
    assert stored["status"] == "pending" and stored["label"] is None
    assert stored["ownerId"] == "actor-contract" and stored["sessionId"] == SESSION
    assert stored["runId"] == "run-memory-1" and stored["content"] == "Likes tea."


@pytest.mark.parametrize("accepted", [True, False], ids=["journal-accepts", "older-journal"])
@pytest.mark.parametrize("said", [{"unnamedReads": True}, {"unnamedReads": False}, {}], ids=["yes", "no", "not-said"])
async def test_what_node_says_of_a_memory_s_unnamed_reads_goes_with_its_label_where_the_journal_accepts_it(
    said: dict[str, bool], accepted: bool,
) -> None:
    item = {"memoryId": "m", "scope": "user", "kind": "fact", "content": "x", "label": {"complete": True, "sources": []}, **said}
    response = SimpleNamespace(status_code=200, json=lambda: {"memories": [item]})

    async def get(*_: object, **__: object) -> SimpleNamespace:
        return response

    source = NodeMemorySource(cast("Any", SimpleNamespace(get=get, log=lambda _: LOG)), unnamed_reads=accepted)
    label = {"complete": True, "sources": [], **(said if accepted else {})}
    for found in (await source.recall(), await source.search("x")):
        assert [dict(m.label) for m in found] == [label]
    slot = await MemoryRecallStep(source, log=LOG).run("hi")
    data = recalled_data({MEMORY_SLOT: slot})
    assert data is not None
    _ = validate_contract(PipeshubMemoryRecalledData, data)
    assert data["entries"][0]["label"] == label  # type: ignore[index, call-overload]


@pytest.mark.parametrize("standing", [True, False], ids=["node-takes-known", "older-node"])
async def test_memf_the_after_turn_reads_ask_for_known_only_of_a_node_that_takes_it(standing: bool) -> None:
    asked: list[object] = []

    async def get(_path: str, *, params: object = None, operation: str) -> SimpleNamespace:
        asked.append(params)
        return SimpleNamespace(status_code=200, json=lambda: {"memories": [], "proposed": []})

    source = NodeMemorySource(cast("Any", SimpleNamespace(get=get, log=lambda _: LOG)), known_query=standing)
    _ = await source.recall()
    _ = await source.known()
    _ = await source.turn_proposals()
    known = {"known": "true"} if standing else None
    assert asked == [None, known, known]


async def test_b3_an_unreadable_policy_makes_memory_unavailable_for_the_run(node_server: _NodeServer) -> None:
    """Node cannot read the org's memory policy: nothing is injected, the tool says the check could not run, and a
    proposal is kept pending; once the policy reads again the run's memories are served."""
    from harness_core.memories import MemoryProposal, RecallMemoriesTool
    from harness_core.memories.recall_tool import CHECK_UNAVAILABLE_NOTE

    world = _NodeWorld(node_server)
    source = await world.source([PREF], ["user"])
    _ = world.control.post("/memory/policy", json={"unreadable": True}).raise_for_status()
    slot = await MemoryRecallStep(source, log=LOG).run("hi")
    assert slot == {"text": UNAVAILABLE_NOTE, "entries": [], "chars": 0, "truncated": False, "unavailable": True}
    labels: list[dict[str, Any]] = []
    out = await RecallMemoriesTool(source, labels).execute(query="German")
    assert out.success and out.data["reasons"] == ["check_unavailable"] and out.data["note"] == CHECK_UNAVAILABLE_NOTE
    assert labels == []
    proposed = await source.propose(MemoryProposal("Likes tea.", "preference", "user"))
    assert proposed.status == "pending"
    _ = world.control.post("/memory/policy", json={"mode": "user", "review": "auto"}).raise_for_status()
    assert [m.memory_id for m in await source.recall()] == [PREF.memory_id]


async def test_py5_the_pre_run_journals_what_it_recalled_without_content() -> None:
    slot = await MemoryRecallStep(InMemoryMemorySource([PREF, FROM_RECORD]), log=LOG).run("hi")
    data = recalled_data({MEMORY_SLOT: slot})
    assert data is not None
    _ = validate_contract(PipeshubMemoryRecalledData, data)
    assert [e["memoryId"] for e in data["entries"]] == ["mem_pref", "mem_rec"]  # type: ignore[index, union-attr]
    assert "Prefers German." not in str(data)
    assert recalled_data({}) is None
    assert recalled_data({MEMORY_SLOT: {"text": "", "entries": []}}) is None


def _run(memory: MemoryPinRef | None, timezone: str | None = None, *, shared: bool = False) -> Any:  # noqa: ANN401 - only the fields read
    return SimpleNamespace(
        memory=memory,
        timezone=timezone,
        audience=SimpleNamespace() if shared else None,
        history_answers_only=False,
        history_pinned=False,
    )


def test_fl1_no_pin_adds_no_step_shaper_or_tool() -> None:
    claim = cast("Any", SimpleNamespace(journal_accepts=lambda _: False, memories=InMemoryMemorySource()))
    assert run_memory(_run(None), claim, LOG) is None
    assert run_memory(_run(MemoryPinRef()), claim, LOG) is None


def test_py6_a_pin_wires_the_run_s_source_and_granted_scopes_only() -> None:
    source = InMemoryMemorySource()
    claim = cast("Any", SimpleNamespace(journal_accepts=lambda _: False, memories=source))
    wired = run_memory(_run(MemoryPinRef(recalled=("m1",), write_scopes=("session", "org"))), claim, LOG)
    assert wired is not None and wired.source is source and wired.recalled
    assert wired.write_scopes == ("session",)
    assert run_memory(_run(MemoryPinRef(recalled=("m1",))), cast("Any", SimpleNamespace(memories=None)), LOG) is None


@pytest.mark.parametrize(
    ("run_kind", "sub_agent", "trigger", "message"),
    [("root", None, None, "keep answers short"), ("child", None, None, None),
     ("root", object(), None, None), ("root", None, object(), None)],
)
def test_f_a_claim_naming_memory_standing_guards_the_run_s_writes(
    run_kind: str, sub_agent: object, trigger: object, message: str | None
) -> None:
    from app.harness.memories import MEMORY_STANDING
    from harness_core.memories.standing import StandingGuard

    source = InMemoryMemorySource()
    claim = cast("Any", SimpleNamespace(
        journal_accepts=lambda feature: feature == MEMORY_STANDING, memories=source,
        spec=SimpleNamespace(run_kind=run_kind), trigger_context=trigger,
    ))
    run = _run(MemoryPinRef(recalled=("m1",), write_scopes=("user",)))
    run.query, run.sub_agent = "keep answers short", sub_agent
    wired = run_memory(run, claim, LOG)
    assert wired is not None and isinstance(wired.source, StandingGuard)
    # Only a person's own message is read as typed; a child's or a fired run's writes no directive.
    assert wired.source._message == message


async def test_py8_an_engine_is_given_only_memories_derived_from_no_record_as_instruction_text() -> None:
    claim = cast("Any", SimpleNamespace(journal_accepts=lambda _: False, memories=InMemoryMemorySource([PREF, FROM_RECORD])))
    run = cast("Any", _run(MemoryPinRef(recalled=("mem_pref", "mem_rec"))))
    rendered = await engine_memory(run, claim, LOG)
    assert [m.memory_id for m in rendered.shown] == ["mem_pref"]
    assert rendered.text == render_memories([PREF]).text
    assert source_free([PREF, FROM_RECORD]) == [PREF]
    nothing = await engine_memory(cast("Any", _run(None)), claim, LOG)
    assert nothing.text == ""
    down = InMemoryMemorySource([PREF])
    down.down = True
    # A store that cannot be reached is told to the engine, never silence it would read as nothing remembered.
    assert (await engine_memory(run, cast("Any", SimpleNamespace(journal_accepts=lambda _: False, memories=down)), LOG)).text == UNAVAILABLE_NOTE


async def test_b3_a_pin_marked_unavailable_tells_the_model_and_answers_every_memory_tool_incomplete() -> None:
    """Admitted while memory could not be checked: the run gets the recall step (the note before the input), the
    memory tools answering incomplete (check_unavailable), no forget tool, nothing that reaches Node; an engine gets
    the note in its instructions."""
    from app.agents.agent_loop.skills.labelled_manager import SKILL_LABELS_STATE
    from app.harness.assembly.assembler import (
        forget_memory_tool,
        recall_memories_tool,
        remember_tool,
    )
    from harness_core.memories import MemoryRecallStep as Step
    from harness_core.tools.registry import ToolRegistry

    pin = MemoryPinRef(unavailable=True)
    claim = cast("Any", SimpleNamespace(memories=None, spec=SimpleNamespace(run_kind="root"), trigger_context=None))
    memory = run_memory(_run(pin), claim, LOG)
    assert memory is not None and memory.unavailable and memory.recalled
    slot = await Step(memory.source, log=LOG).run("hi")
    assert slot["unavailable"] is True and slot["text"] == UNAVAILABLE_NOTE and slot["entries"] == []
    registry = ToolRegistry()
    assert recall_memories_tool(memory, registry, {SKILL_LABELS_STATE: []}) is not None
    assert remember_tool(memory, registry) is not None
    assert forget_memory_tool(memory, registry, cast("Any", SimpleNamespace(sub_agent=None)), claim) is None
    searched = await registry.resolve_by_name("recall_memories").execute(query="German")  # type: ignore[attr-defined]
    kept = await registry.resolve_by_name("remember").execute(  # type: ignore[attr-defined]
        memories=[{"content": "Likes tea.", "kind": "preference", "scope": "user"}]
    )
    for out in (searched, kept):
        assert out.data["outcome"] == "incomplete" and out.data["reasons"] == ["check_unavailable"]
    rendered = await engine_memory(cast("Any", _run(pin)), claim, LOG)
    assert rendered.text == UNAVAILABLE_NOTE and rendered.shown == ()


def test_py8_the_engine_s_first_turn_journals_what_it_was_given() -> None:
    rendered = render_memories([PREF])
    event = recalled_event_for(rendered.shown, rendered.chars, truncated=False)
    assert event is not None and event.type == RECALLED_EVENT and not event.critical
    presenter = PipesHubEngineRunPresenter(recalled=event)
    counter = iter(range(100))
    stamp = ProgressStamp(task_id="t", turn_id="turn-1", allocate=lambda: next(counter))
    started = presenter.started(stamp, "do it")
    assert [e.type for e in started][-1] == RECALLED_EVENT
    assert [e.type for e in PipesHubEngineRunPresenter().started(stamp, "do it")] != [RECALLED_EVENT]
    assert recalled_event_for((), 0, truncated=False) is None


def test_py8_engines_keep_their_own_memories_off() -> None:
    assert "memories" in FEATURES_OFF
    assert FIXED_ENV["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"
    # A CLAUDE.md in the workspace would be a memory the engine could rewrite.
    assert FIXED_ENV["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] == "1"


def test_cb3_with_the_compiler_flag_on_a_run_given_memories_compiles_through_the_memory_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HARNESS_CONTEXT_COMPILER", "true")
    shaper = cast("Any", SimpleNamespace(bands=None))
    model = cast("Any", SimpleNamespace(context_length=8_000, transport=None))
    source = InMemoryMemorySource()
    claim = cast("Any", SimpleNamespace(journal_accepts=lambda _: False, memories=source))
    recalled = run_memory(_run(MemoryPinRef(recalled=("m1",), write_scopes=("user",))), claim, LOG)
    compiled = build_context_compiler(model, "scripted-1", _context_host(shaper, recalled))
    assert compiled is not None and isinstance(compiled.host, MemoryContextHost)
    writes_only = run_memory(_run(MemoryPinRef(write_scopes=("user",))), claim, LOG)
    assert _context_host(shaper, writes_only) is shaper
    assert _context_host(shaper, None) is shaper
    monkeypatch.setenv("HARNESS_CONTEXT_COMPILER", "false")
    assert build_context_compiler(model, "scripted-1", _context_host(shaper, recalled)) is None


DONE = RecalledMemory("mem-done", "user", "fact", "Is the CTO of PipesHub.", {"complete": True, "sources": []})


async def test_node_s_learned_time_reaches_recall_and_search_and_a_node_that_does_not_send_it_still_serves(
    node_server: _NodeServer,
) -> None:
    """Reader first: today's Node sends no ``createdAt`` and the memory is served undated; once it does, both reads carry it."""
    plain = await _NodeWorld(node_server).source([DONE], ["user"])
    assert [m.learned_at for m in await plain.recall()] == [None]
    assert [m.learned_at for m in await plain.search("CTO")] == [None]
    dated = await _NodeWorld(node_server).source([DONE], ["user"], created_at=1_797_811_199_999)
    assert [m.learned_at for m in await dated.recall()] == [1_797_811_199_999]
    assert [m.learned_at for m in await dated.search("CTO")] == [1_797_811_199_999]
    bad = await _NodeWorld(node_server).source([DONE], ["user"], created_at="1797811199999")
    assert [(m.memory_id, m.learned_at) for m in await bad.recall()] == [("mem-done", None)]


# 2026-12-21T04:00Z: 20:00 on 2026-12-20 in Los Angeles.
EVENING_IN_LA = 1_797_825_600_000


async def test_every_reader_renders_the_learned_day_in_the_run_s_zone_and_utc_without_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The run's zone, passed explicitly: the worker's own zone (Tokyo here, a day ahead of UTC) never decides it."""
    try:
        with monkeypatch.context() as m:
            m.setenv("TZ", "Asia/Tokyo")
            time.tzset()
            kept = RecalledMemory("mem_la", "user", "fact", "Moved to Lisbon.", {"complete": True, "sources": []}, EVENING_IN_LA)
            claim = cast("Any", SimpleNamespace(journal_accepts=lambda _: False, memories=InMemoryMemorySource([kept])))
            pin = MemoryPinRef(recalled=("mem_la",))
            for timezone, day in (("America/Los_Angeles", "2026-12-20"), (None, "2026-12-21"), ("Not/AZone", "2026-12-21")):
                wired = run_memory(_run(pin, timezone), claim, LOG)
                assert wired is not None
                notes = memory_notes(wired, LOG)
                assert notes is not None
                note = await notes.resolve([memory_ref("mem_la")])
                assert f'learned="{day}"' in note[memory_ref("mem_la")], timezone
                labels: list[dict[str, Any]] = []
                found = await RecallMemoriesTool(wired.source, labels, zone=wired.zone).execute(query="Lisbon")
                assert f'learned="{day}"' in str(found.data), timezone
                assert f'learned="{day}"' in (await engine_memory(_run(pin, timezone), claim, LOG)).text, timezone
    finally:
        time.tzset()


def test_b3_no_after_turn_extraction_for_a_run_whose_memory_could_not_be_checked() -> None:
    """No model call over the person's message when their switch, or the policy, could not be
    read: the unavailable run grants no write scope, so the extraction step is never built."""
    from app.harness.assembly.memory_extraction import memory_extraction_steps

    memory = run_memory(_run(MemoryPinRef(unavailable=True)), cast("Any", SimpleNamespace(memories=None)), LOG)
    assert memory is not None and memory.write_scopes == ()
    steps = memory_extraction_steps(
        cast("Any", object()), memory.source, memory.write_scopes, message="I moved to Berlin", child=False, fired=False, log=LOG
    )
    assert steps == []


def test_b3_remember_is_offered_only_with_the_scopes_the_chat_allows() -> None:
    from app.harness.assembly.assembler import remember_tool
    from harness_core.tools.registry import ToolRegistry

    for shared, scopes in ((False, ["user", "session"]), (True, ["session"])):
        memory = run_memory(_run(MemoryPinRef(unavailable=True), shared=shared), cast("Any", SimpleNamespace(memories=None)), LOG)
        registry = ToolRegistry()
        assert remember_tool(memory, registry) is not None
        tool = registry.resolve_by_name("remember")
        offered = [p.items["properties"]["scope"]["enum"] for p in tool.parameters if p.name == "memories"]  # type: ignore[index]
        assert offered == [scopes], shared


def test_b3_the_person_is_told_when_memory_fails_after_admission_and_not_twice_when_it_failed_at_admission() -> None:
    from app.harness.assembly.code_task import NOTICE
    from app.harness.citations import CitationJournal
    from app.harness.presentation import PipesHubPresenter
    from harness_core.tools.registry import ToolRegistry

    def notices(slot: dict[str, Any], *, accepted: bool = True) -> list[Any]:
        context = SimpleNamespace(tool_state={}, root_agent_spec=None, conversation_id=None)
        presenter = PipesHubPresenter(context, ToolRegistry(), citations=CitationJournal(context), memory_notice=accepted)
        return [e.data for e in presenter.pre_run({MEMORY_SLOT: slot}) if e.type == NOTICE]

    after = {"text": UNAVAILABLE_NOTE, "entries": [], "chars": 0, "truncated": False, "unavailable": True}
    assert notices(after) == [{"code": "memory_unavailable"}]
    # A Node that predates the notice refuses its code: the worker leaves it out (the model still gets the note).
    assert notices(after, accepted=False) == []
    assert notices({**after, "atAdmission": True}) == []
    assert notices({"text": "", "entries": [], "chars": 0, "truncated": False}) == []


async def test_b3_an_engine_run_whose_recall_fails_after_admission_tells_the_person_once() -> None:
    """The same notice as the loop path, from the same builder, journaled once with the engine's first turn; none
    for a run pinned unavailable at admission (Node told the person) or a run whose memory was read."""
    from app.harness.engines.durable import memory_unchecked_after_admission
    from app.harness.memories import memory_unavailable_notice

    down = InMemoryMemorySource([PREF])
    down.down = True
    checked = cast("Any", _run(MemoryPinRef(recalled=("mem_pref",))))
    failed = await engine_memory(checked, cast("Any", SimpleNamespace(journal_accepts=lambda _: False, memories=down)), LOG)
    assert memory_unchecked_after_admission(checked, failed)
    read = await engine_memory(checked, cast("Any", SimpleNamespace(journal_accepts=lambda _: False, memories=InMemoryMemorySource([PREF]))), LOG)
    assert not memory_unchecked_after_admission(checked, read)
    at_admission = cast("Any", _run(MemoryPinRef(unavailable=True)))
    assert not memory_unchecked_after_admission(
        at_admission, await engine_memory(at_admission, cast("Any", SimpleNamespace(memories=None)), LOG)
    )
    from app.harness.engines.durable import engine_memory_notice

    accepting = cast("Any", SimpleNamespace(journal_accepts=lambda feature: feature == "memory_unavailable_notice"))
    older = cast("Any", SimpleNamespace(journal_accepts=lambda _feature: False))
    assert engine_memory_notice(checked, accepting, failed) is not None
    assert engine_memory_notice(checked, older, failed) is None
    assert engine_memory_notice(checked, accepting, read) is None
    notice = memory_unavailable_notice()
    assert notice.type == "x.pipeshub.run.notice" and notice.data == {"code": "memory_unavailable"}
    counter = iter(range(100))
    stamp = ProgressStamp(task_id="t", turn_id="turn-1", allocate=lambda: next(counter))
    started = PipesHubEngineRunPresenter(memory_notice=notice).started(stamp, "do it")
    assert [e.data for e in started if e.type == "x.pipeshub.run.notice"] == [{"code": "memory_unavailable"}]
