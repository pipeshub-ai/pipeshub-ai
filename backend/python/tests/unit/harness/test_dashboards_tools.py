"""The two dashboard tools in an agent harness run: the same verdict and words as in the classic chat, the proposal in the
run's journal with the call that made it, the run's label, and who is not offered them. The tools themselves are tested in
``tests/unit/agents/actions/test_dashboards_tools.py``."""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agents.actions.dashboards import tools, words
from app.agents.agent_loop.hooks.citations import CitationCollector
from app.agents.agent_loop.knowledge_graph_policy import (
    KNOWLEDGE_GRAPH_POLICY_STATE_KEY,
)
from app.agents.agent_loop.protocol.transcript_collector import TranscriptCollector
from app.agents.agent_loop.respond import AnswerFinalizer
from app.harness.assembly.assembler import (
    PipesHubRuntimeAssembler,
    dashboard_tools,
)
from app.harness.assembly.context import RunContext
from app.harness.citations import CitationJournal
from app.harness.contracts.generated.pipeshub.event_catalog import EVENT_MODELS
from app.harness.journal_node.client import node_accepts
from app.harness.labels import own_work_label, tool_kind
from app.harness.presentation import PipesHubPresenter
from app.harness.testing_adapters import ScriptedModelTransport
from app.harness.tool_provenance import platform_rule
from app.modules.dashboards import availability
from app.modules.dashboards.contract import check_draft
from app.modules.dashboards.viewer import Viewer
from app.modules.demo_data.chat import EXCLUDED_APP_IDS_STATE_KEY
from app.services.featureflag.platform_settings import KnowledgeGraphFlags
from app.services.graph_db.postgres.provider import PostgresGraphProvider
from harness_core.contracts import canonical_json, validate_contract
from harness_core.journal.types import DASHBOARD_PROPOSALS
from harness_core.kernel.core.messages import ToolCall
from harness_core.kernel.core.types import ToolResult
from harness_core.provenance.rules import OPAQUE_RULE
from harness_core.testing import ModelScript
from harness_core.testing.durable import ScriptedModelPort
from harness_core.testing.model_script import Reply, ToolCallSpec, Turn
from harness_core.testing.scripted_model import ScriptedModel
from harness_core.tools.registry import ToolRegistry
from tests.harness_replay import durable_driver, legacy_driver
from tests.harness_replay.legacy_driver import DriveSpec
from tests.support.bound_org import another_request
from tests.support.log_capture import assert_text_free
from tests.unit.harness.assembly import world as hw
from tests.unit.modules.dashboards import in_run, served
from tests.unit.modules.dashboards.in_run import COUNT, FULL, TICKETS, chat, dashboard
from tests.unit.modules.dashboards.worlds import tickets
from tests.unit.modules.retrieval.record_query_reference import world as w

if TYPE_CHECKING:
    from collections.abc import Iterator

EVENT = "x.pipeshub.dashboard.proposed"
CANARY = "zz-canary-41"
RECORDS = tickets("t", 5, labels=[CANARY])
for _record in RECORDS:
    _record.name = f"{CANARY} title"
LIMIT = {"kb": [w.RECORD_LEVEL_APP]}
BESIDE = tickets("beside", 3, app=w.APP_LEVEL_APP, container="c-app")


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[served.Leases]:
    """Both loops offer the tools, and what they count is the reference world: a run's own state otherwise, limited to one
    collection. Time is the host's, as the loops read it."""
    leases = served.Leases()
    monkeypatch.setattr(tools, "TOOLS_OFFERED", True)
    monkeypatch.setattr(availability, "DASHBOARDS_AVAILABLE", True)
    monkeypatch.setattr(availability, "read_platform_feature_flag", AsyncMock(return_value=True))
    monkeypatch.setattr(tools.MessagingFactory, "create_lease_manager", lambda *_: leases)
    monkeypatch.setattr(tools.MessagingUtils, "_get_redis_config", AsyncMock())
    monkeypatch.setattr(RunContext, "web_app", True)
    flags = AsyncMock(return_value=KnowledgeGraphFlags(tools=True, people_and_companies=True, named_entities=False, record_query=True))
    monkeypatch.setattr("app.agents.agent_loop.knowledge_graph_policy.knowledge_graph_flags", flags)
    store = served.Store([*RECORDS, *BESIDE])

    async def of_run(state: dict[str, Any]) -> Viewer:
        assert state[KNOWLEDGE_GRAPH_POLICY_STATE_KEY].record_query, "the run's own policy was decided"
        with another_request(w.ORG, w.ADMIN):
            return await Viewer.of_run({
                "org_id": w.ORG, "user_id": w.ADMIN, "graph_provider": store, "config_service": served.config(include_demo=False),
                "current_time": state["current_time"], "timezone": state["timezone"], "filters": LIMIT,
                "has_knowledge": state["has_knowledge"],
                EXCLUDED_APP_IDS_STATE_KEY: [w.DEMO_APP], KNOWLEDGE_GRAPH_POLICY_STATE_KEY: FULL})

    monkeypatch.setattr(tools, "Viewer", SimpleNamespace(of_run=of_run))
    yield leases
    assert leases.places("answers") == 0


GOOD = dashboard(
    COUNT, {"type": "table", "title": f"{CANARY} table", "width": "full", "query": "q", "columns": ["title", "due"], "sort": "newest", "rows": 5},
    {"type": "bar", "title": "By label", "width": "half", "query": "q", "group_by": {"field": "labels"}},
    where=[TICKETS, {"field": "labels", "in": [CANARY]}], title=f"{CANARY} dashboard")
DEFINITIONS: dict[str, dict[str, Any]] = {
    "good": GOOD,
    "nothing found": dashboard(where=[{"field": "priority", "in": ["HIGHEST"]}]),
    "an average of nothing": dashboard({**COUNT, "measure": {"op": "avg", "field": "points"}}),
    "another name": dashboard(where=[{"field": "issue_type", "in": ["BUG"]}]),
    "money": dashboard({**COUNT, "measure": {"op": "sum", "field": "amount"}}),
    "an address": dashboard(title="See https://evil.example"),
}


def _calls(name: str, definitions: dict[str, dict[str, Any]]) -> Turn:
    return Turn(reply=Reply(tool_calls=[ToolCallSpec(id=f"{name}-{n}", name=name, args={"definition": d})
                                        for n, d in enumerate(definitions.values())]))


async def _driven(driver: Any, definitions: dict[str, dict[str, Any]], *, source: bool = True) -> Any:  # noqa: ANN401 - a DriveResult
    script = ModelScript(id="dash", turns=[
        _calls(tools.PREVIEW_TOOL, definitions), _calls(tools.PROPOSE_TOOL, definitions), Turn(reply=Reply(text="Here it is."))])
    return await driver.drive(DriveSpec(
        scenario="dashboards", query="Show my tickets as a dashboard", script=script, fake_toolsets=(), timezone="UTC",
        current_time=w.NOW.isoformat(), knowledge_search=source))


def _answers(driven: Any) -> dict[str, tuple[str, str | None, Any]]:  # noqa: ANN401
    """What the model read of each call, without the id each proposal gets anew."""
    out = {}
    for step in driven.recording.steps:
        if step.kind == "tool":
            result = {k: v for k, v in step.result.items() if k != "proposalId"} if isinstance(step.result, dict) else step.result
            out[step.call_id] = (step.status, step.error, result)
    return out


def _frames(sse: str) -> list[dict[str, Any]]:
    bodies = [json.loads(line[len("data: "):]) for line in sse.split("\n") if line.startswith("data: ")]
    return [body["value"] for body in bodies if body.get("name") == tools.PROPOSED_FRAME]


# --- both loops ------------------------------------------------------------------------------------------------------------------


async def test_both_loops_give_one_definition_one_verdict_and_one_wording(world: served.Leases) -> None:
    classic, harness = [await _driven(driver, DEFINITIONS) for driver in (legacy_driver, durable_driver)]
    said, also_said = _answers(classic), _answers(harness)
    assert len(said) == 2 * len(DEFINITIONS)
    assert said == also_said
    assert [said[f"{tools.PREVIEW_TOOL}-{n}"][0] for n in range(len(DEFINITIONS))] == ["succeeded"] * 3 + ["failed"] * 3
    # Counted inside the run's own limit: the three beside it are not among them.
    assert said[f"{tools.PREVIEW_TOOL}-0"][2]["tiles"][0]["value"] == 5
    # The proposals a person sees are the same too, and only of what could be proposed. Calls made side by side end in any order.
    journaled, streamed = ({canonical_json(value["definition"]) for value in values} for values in (
        [e.data for e in harness.events if e.type == EVENT], _frames(classic.sse)))
    assert journaled == streamed == {
        canonical_json(check_draft(DEFINITIONS[name]).data) for name in ("good", "nothing found", "an average of nothing")}


@pytest.mark.parametrize("driver", [legacy_driver, durable_driver], ids=["classic", "harness"])
async def test_a_run_without_a_source_has_neither_tool_in_either_loop(world: served.Leases, driver: Any) -> None:  # noqa: ANN401
    driven = await _driven(driver, {"good": GOOD}, source=False)
    for status, _error, result in _answers(driven).values():
        assert status != "succeeded" and "tiles" not in (result or {})
    assert _frames(driven.sse) == []
    assert not [e for e in getattr(driven, "events", None) or () if e.type == EVENT]


async def test_a_proposal_is_journaled_with_the_call_that_made_it_and_holds_no_number(world: served.Leases) -> None:
    driven = await _driven(durable_driver, {"good": GOOD, "again": GOOD})
    events = driven.events
    proposed = [e for e in events if e.type == EVENT]
    assert [set(e.data) for e in proposed] == [{"proposalId", "definition"}] * 2
    assert len({e.data["proposalId"] for e in proposed}) == 2
    assert {(e.writer, e.visibility, e.critical) for e in proposed} == {("worker", "owner", False)}
    # Each in the commit of its own call's outcome, so a call is never made again for a proposal that was kept.
    outcomes = {e.seq for e in events if e.type == "tool.outcome"}
    for event in proposed:
        before = max(seq for seq in outcomes if seq < event.seq)
        assert not [e for e in events if before < e.seq < event.seq and e.type in ("tool.intent", "model.response")]


@pytest.mark.parametrize("definition", ["good", "nothing found"])
async def test_what_the_run_read_is_not_known_to_be_whole(world: served.Leases, definition: str) -> None:
    """What it tells of the records it counted, and that there are none, is on no list."""
    driven = await _driven(durable_driver, {definition: DEFINITIONS[definition]})
    assert not own_work_label(driven.events, durable_driver.RUN).complete


def test_no_rule_speaks_for_what_the_tools_tell() -> None:
    assert {platform_rule(name, tool_id) for name, tool_id in tools.TOOL_IDS.items()} == {OPAQUE_RULE}
    assert {tool_kind(name) for name in tools.TOOL_IDS} == {"opaque"} != {tool_kind("knowledgegraph__find_records")}


@pytest.mark.parametrize("definition", ["good", "nothing found"])
async def test_the_answer_of_the_classic_chat_says_so_too(world: served.Leases, definition: str) -> None:
    driven = await _driven(legacy_driver, {definition: DEFINITIONS[definition]})
    read = legacy_driver.final_result(driven.sse)["sourcesRead"]
    assert (read["complete"], read.get("allNamed", False)) == (False, False)
    assert not {r.id for r in RECORDS} & set(read["recordIds"]), "counted, and in none of its words"


async def test_the_journal_names_what_the_words_name(world: served.Leases) -> None:
    """A record named by its id is in the run's journal with its name, which is what a deletion of it looks for; those counted
    are not, and nothing of them is in the run's words."""
    under = dashboard(where=[{"parent": {"ids": ["gone", RECORDS[0].id]}}])
    driven = await _driven(durable_driver, {"under": under})
    noted = [e.data for e in driven.events if e.type == "x.pipeshub.citations.recorded"]
    assert {n["id"]: n["name"] for data in noted for n in data.get("knownRecordNames", ())} == {RECORDS[0].id: RECORDS[0].name}
    whole = await _driven(durable_driver, {"good": GOOD})
    # An empty id is the journal's word for "and what no id names".
    assert {i for e in whole.events if e.type == "x.pipeshub.citations.recorded" for i in e.data.get("knownRecordIds", ())} == {""}


async def test_no_line_of_a_run_holds_a_word_of_a_dashboard_or_a_record(world: served.Leases, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    driven = await _driven(durable_driver, {"good": GOOD, "refused": {**GOOD, "refreshSeconds": 1}})
    assert [e for e in driven.events if e.type == EVENT]
    assert any(r.getMessage() == "dashboards.evaluated" for r in caplog.records)
    assert_text_free(caplog.records, CANARY)


# --- what is kept of it -------------------------------------------------------------------------------------------------------------


async def test_the_classic_chat_keeps_a_proposal_as_a_part_of_its_answer_and_nowhere_else(world: served.Leases) -> None:
    driven = await _driven(legacy_driver, {"good": GOOD, "refused": {**GOOD, "refreshSeconds": 1}})
    answer = legacy_driver.final_result(driven.sse)
    (part,) = [p for p in answer["parts"] if p["type"] == "dashboard_proposal"]
    (shown,) = _frames(driven.sse)
    assert part == {"type": "dashboard_proposal", **shown}
    # Beside its parts the answer holds no word of it: a field would be copied to other readers with the rest of the row.
    assert CANARY not in json.dumps({k: v for k, v in answer.items() if k != "parts"})
    assert CANARY not in json.dumps([p for p in answer["parts"] if p["type"] not in ("dashboard_proposal", "tool_call")])


@pytest.mark.parametrize("ended", [{"agent_success": False, "agent_error": "down"}, {"agent_success": True, "agent_error": None, "agent_cancelled": True}],
                         ids=["failed", "stopped"])
async def test_an_answer_that_failed_or_was_stopped_keeps_what_it_proposed(monkeypatch: pytest.MonkeyPatch, ended: dict[str, Any]) -> None:
    with in_run.offering(monkeypatch):
        context = chat(served.Store(RECORDS))
        context.transcript_collector = TranscriptCollector()
        made = await in_run.propose(context, GOOD)
        completion = await AnswerFinalizer(context, CitationCollector(context)).run(event_sink=in_run.Sink(), **ended)
    assert [p["proposalId"] for p in completion["parts"] if p["type"] == "dashboard_proposal"] == [made.data["proposalId"]]


# --- the presenter ----------------------------------------------------------------------------------------------------------------


OPEN: dict[str, Any] = {"id": "65f0c0ffee00000000000001", "version": 7, "definition": {
    **GOOD, "title": "As it was saved", "tiles": [{**tile, "id": f"t{n}"} for n, tile in enumerate(GOOD["tiles"], 1)]}}


def _heard(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """What each call of the model is sent."""
    asked: list[dict[str, Any]] = []
    stream = ScriptedModelTransport.stream

    def listening(self: ScriptedModelTransport, messages: list[Any], *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        asked.append({"messages": [str(m.content) for m in messages], "rest": str((args, kwargs))})
        return stream(self, messages, *args, **kwargs)

    monkeypatch.setattr(ScriptedModelTransport, "stream", listening)
    return asked


@pytest.mark.parametrize(("route", "mode"), [
    (legacy_driver.CHAT_ROUTE, "internal_search"), (legacy_driver.CHAT_ROUTE, "agent"), (legacy_driver.AGENT_ROUTE, "quick")])
async def test_a_turn_about_an_open_dashboard_proposes_a_change_of_it(
    world: served.Leases, monkeypatch: pytest.MonkeyPatch, route: str, mode: str,
) -> None:
    """Through each route of the classic chat, as Node calls it: the model has the definition before its first call, and the
    card and the saved part name the dashboard and the version that Node read."""
    asked = _heard(monkeypatch)
    sent, saved = OPEN, OPEN["definition"]
    changed = {**saved, "title": "Changed", "tiles": saved["tiles"][1:]}
    script = ModelScript(id="edit", turns=[_calls(tools.PROPOSE_TOOL, {"change": changed}), Turn(reply=Reply(text="Here it is."))])
    driven = await legacy_driver.drive(DriveSpec(
        scenario="dashboards", query="Leave the first one out", script=script, fake_toolsets=(), timezone="UTC", route=route, chat_mode=mode,
        current_time=w.NOW.isoformat(), knowledge_search=True, dashboard=sent))
    (shown,) = _frames(driven.sse)
    final = legacy_driver.final_result(driven.sse)
    (kept,) = [part for part in final["parts"] if part["type"] == tools.PROPOSAL_PART]
    assert (shown["dashboardId"], shown["baseVersion"]) == (kept["dashboardId"], kept["baseVersion"]) == (sent["id"], 7)
    assert [tile["id"] for tile in shown["definition"]["tiles"]] == ["t2", "t3"]
    assert final["sourcesRead"]["complete"] is False
    # The last message of the first call is the person's, with the definition after their words.
    said = asked[0]["messages"][-1]
    assert said.startswith("Leave the first one out") and words.ATTACHED in said and json.dumps("As it was saved") in said
    assert tools.PROPOSE_TOOL in asked[0]["rest"]
    assert sent["id"] not in str(asked), "the model is never told which dashboard it is"


async def test_a_run_that_is_not_offered_the_tools_is_not_told_what_the_dashboard_says(
    world: served.Leases, monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = _heard(monkeypatch)

    async def none(*_args: Any, **_kwargs: Any) -> None: ...  # noqa: ANN401

    monkeypatch.setattr("app.agents.agent_loop.factory.register_dashboard_tools", none)
    await legacy_driver.drive(DriveSpec(
        scenario="dashboards", query="Leave the first one out", script=ModelScript(id="edit", turns=[Turn(reply=Reply(text="No."))]), fake_toolsets=(),
        timezone="UTC", route=legacy_driver.CHAT_ROUTE, chat_mode="internal_search", current_time=w.NOW.isoformat(), knowledge_search=True, dashboard=OPEN))
    said = asked[0]["messages"][-1]
    assert words.NOT_CHANGEABLE in said
    assert OPEN["definition"]["title"] not in str(asked)


async def test_the_answer_to_a_question_card_comes_with_the_dashboard(world: served.Leases, monkeypatch: pytest.MonkeyPatch) -> None:
    """The run goes on under the card, with no message of the person to read the dashboard after."""
    asked = _heard(monkeypatch)
    card = {"tool_id": "ask-1", "tool_name": "internaltools__ask_user_question", "status": "success",
            "result": json.dumps({"questions": [{"question": "Which one?"}]})}
    await legacy_driver.drive(DriveSpec(
        scenario="dashboards", query='User selections:\n1. "Which one?" \u2192 The first', script=ModelScript(id="edit", turns=[Turn(reply=Reply(text="Done."))]),
        fake_toolsets=(), timezone="UTC", route=legacy_driver.AGENT_ROUTE, chat_mode="quick", current_time=w.NOW.isoformat(), knowledge_search=True,
        dashboard=OPEN, previous_turns=[
            {"role": "user_query", "content": "Leave one out"},
            {"role": "bot_response", "content": "Which one?", "tool_results": [card]}]))
    assert "The first" in str(asked[0]["messages"]), "the answer is there"
    assert OPEN["definition"]["title"] in str(asked[0]["messages"])


async def test_calls_that_run_side_by_side_each_journal_their_own_proposal() -> None:
    context = chat(served.Store([]))
    presenter = PipesHubPresenter(context, ToolRegistry(), citations=CitationJournal(context))
    sink = context.tool_state["event_sink"]
    values = [{"proposalId": f"dpr_{n}", "definition": check_draft(GOOD).data} for n in range(2)]
    for value in values:
        await sink.write({"event": "CUSTOM", "data": {"type": "CUSTOM", "name": tools.PROPOSED_FRAME, "value": value}})

    async def journaled(n: int, name: str = tools.PROPOSE_TOOL, content: object = None) -> list[Any]:
        call = ToolCall(id=f"c{n}", name=name, arguments={})
        result = ToolResult(tool_call_id=call.id, name=name, content=content or {"proposalId": f"dpr_{n}"})
        return [e.data for e in await presenter.result(call, result) if e.type == EVENT]

    assert await journaled(7, "other_tool", {"text": "done"}) == []
    assert [await journaled(1), await journaled(0), await journaled(0)] == [[values[1]], [values[0]], []]


def test_the_event_is_the_contracts() -> None:
    data = EVENT_MODELS[EVENT].model_fields["data"].annotation
    validate_contract(data, {"proposalId": "dpr_1", "definition": check_draft(GOOD).data})


# --- who is not offered them ---------------------------------------------------------------------------------------------------------


def _claim(**said: Any) -> Any:  # noqa: ANN401 - what the offer reads of a NodeClaim
    accepts = said.pop("accepts", frozenset({DASHBOARD_PROPOSALS}))
    return SimpleNamespace(**{"spec": SimpleNamespace(run_kind="interactive"), "trigger_context": None,
                              "journal_accepts": lambda feature: feature in accepts, **said})


async def _offered(monkeypatch: pytest.MonkeyPatch, claim: Any, run: Any = None, *, graph: Any = None, **turn: Any) -> list[str]:  # noqa: ANN401
    with in_run.offering(monkeypatch):
        registry = ToolRegistry()
        context = chat(graph or served.Store([]), harness_run=True, durable_run_id="run-1", **turn)
        got = await dashboard_tools(context, run or SimpleNamespace(sub_agent=None, web_app=True), claim, registry)
        assert [t.name for t in got] == registry.names()
        assert {t.tool_id for t in got} <= set(tools.TOOL_IDS.values())
        return [t.name for t in got]


async def test_a_persons_run_in_the_web_app_is_offered_both(monkeypatch: pytest.MonkeyPatch) -> None:
    assert await _offered(monkeypatch, _claim()) == [tools.PREVIEW_TOOL, tools.PROPOSE_TOOL]


async def test_not_offered_on_a_graph_store_that_cannot_count(monkeypatch: pytest.MonkeyPatch) -> None:
    store = served.Store([])
    store.served = False
    assert await _offered(monkeypatch, _claim(), graph=store) == []


async def test_offered_where_the_graph_is_in_postgresql(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = PostgresGraphProvider(logging.getLogger("t"), MagicMock())
    assert await _offered(monkeypatch, _claim(), graph=graph) == [tools.PREVIEW_TOOL, tools.PROPOSE_TOOL]


@pytest.mark.parametrize("claim", [
    {"spec": SimpleNamespace(run_kind="child")}, {"trigger_context": {"kind": "once"}}, {"accepts": frozenset()},
], ids=["a child", "a fired run", "a journal that does not take a proposal"])
async def test_not_offered_where_no_proposal_can_be_shown(monkeypatch: pytest.MonkeyPatch, claim: dict[str, Any]) -> None:
    assert await _offered(monkeypatch, _claim(**claim)) == []


@pytest.mark.parametrize("said", [
    None, {}, {"harnessMajor": 2}, {"harnessMajor": 2, "features": []}, {"harnessMajor": 2, "features": DASHBOARD_PROPOSALS}, {"features": None}, "x",
    {"harnessMajor": 2, "features": [DASHBOARD_PROPOSALS[:-1]]}, {"harnessMajor": 2, "features": [None, 1]},
], ids=str)
async def test_not_offered_under_a_node_that_says_something_else_of_itself_or_nothing(monkeypatch: pytest.MonkeyPatch, said: object) -> None:
    accepts = node_accepts(said, SimpleNamespace(warning=lambda *_a, **_k: None))
    assert await _offered(monkeypatch, _claim(journal_accepts=lambda feature: accepts is None or feature in accepts)) == []


@pytest.mark.parametrize("run", [{"sub_agent": "a part of the work", "web_app": True}, {"sub_agent": None, "web_app": False}], ids=str)
async def test_not_offered_to_a_sub_agent_or_outside_the_web_app(monkeypatch: pytest.MonkeyPatch, run: dict[str, Any]) -> None:
    assert await _offered(monkeypatch, _claim(), SimpleNamespace(**run)) == []


@pytest.mark.parametrize("reads_as", [{"service_agent": True}, {"knowledge_user_id": "u-agent"}, {"is_service_account": True}], ids=str)
async def test_not_offered_to_a_run_that_reads_with_an_account_of_its_own(monkeypatch: pytest.MonkeyPatch, reads_as: dict[str, Any]) -> None:
    assert await _offered(monkeypatch, _claim(), **reads_as) == []


@pytest.mark.parametrize("dashboards_on", [False, True])
async def test_a_run_of_this_build_has_neither_tool_whatever_the_switch(monkeypatch: pytest.MonkeyPatch, dashboards_on: bool) -> None:
    monkeypatch.setattr(availability, "DASHBOARDS_AVAILABLE", dashboards_on)
    monkeypatch.setattr(RunContext, "web_app", True)
    with hw.deployment():
        port = ScriptedModelPort(ScriptedModel(ModelScript(id="t", turns=[Turn(reply=Reply(text="ok"))])))
        assembler = PipesHubRuntimeAssembler(hw.Services(), model_factory=hw.model_factory(port))
        runtime = await assembler.build(hw.claim(hw.pinned_spec(tool_ids=[])))
        try:
            assert [name for name in runtime.tools.names if name.startswith("dashboards__")] == []
        finally:
            await runtime.close()


# --- the names Node keeps it private by --------------------------------------------------------------------------------------------


def test_node_knows_the_tools_the_part_the_event_and_the_frame_by_the_names_written_here() -> None:
    """Node keeps a suggestion from everybody but its person by these names: one that differs would be shown to them."""
    harness = Path(__file__).resolve().parents[4] / "nodejs/apps/src/modules/agent-harness"
    said = (harness / "domain/dashboard-proposals.ts").read_text(encoding="utf-8")
    theirs = re.search(r"DASHBOARD_TOOL = /(.+)/;", said)
    assert theirs and all(re.search(theirs.group(1), name) for name in (*tools.TOOL_IDS, tools.TOOLSET))
    assert not any(re.search(theirs.group(1), name) for name in ("knowledgegraph__find_records", "call_tool"))
    assert f"DASHBOARD_PROPOSAL_PART = '{tools.PROPOSAL_PART}'" in said
    assert f"DASHBOARD_PROPOSED = '{EVENT}'" in said
    assert f"DASHBOARD_PROPOSED: '{tools.PROPOSED_FRAME}'" in (harness / "projection/frames.ts").read_text(encoding="utf-8")
    assert f"= '{DASHBOARD_PROPOSALS}'" in (harness / "domain/node-capabilities.ts").read_text(encoding="utf-8")
