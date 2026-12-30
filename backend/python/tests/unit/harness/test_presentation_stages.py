"""A tool result's presentation is built stage by stage: one stage that cannot be built is logged and dropped,
never the artifacts and citation sources the others journal."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

import pytest

from app.harness.citations import EVENT as CITATIONS_EVENT
from app.harness.citations import CitationJournal, citations_event
from app.harness.gateway.citations import JournalCitationSink
from app.harness.labels import citation_sources
from app.harness.presentation import SEARCH_TOOLS, PipesHubPresenter
from app.utils.chat_helpers import CitationRefMapper
from harness_core.contracts import canonical_json
from harness_core.kernel.core.messages import ToolCall
from harness_core.kernel.core.types import ToolResult
from harness_core.logs import HarnessLog
from harness_core.tools.registry import ToolRegistry

URL = "https://kb.example/record/r1/block/0"


def _presenter() -> tuple[Any, PipesHubPresenter]:
    context = SimpleNamespace(tool_state={}, root_agent_spec=None, conversation_id=None)
    return context, PipesHubPresenter(context, ToolRegistry(), citations=CitationJournal(context))


async def test_m6_1_a_stage_that_fails_keeps_the_result_and_citation_sources(caplog: pytest.LogCaptureFixture) -> None:
    context, presenter = _presenter()
    mapper = CitationRefMapper()
    context.tool_state["citation_ref_mapper"] = mapper
    _ = mapper.get_or_create_ref(URL)
    call = ToolCall(id="t1.0", name=SEARCH_TOOLS, arguments={"query": "jira"})
    # The tool search's unavailable hits come back malformed: that one stage cannot be built.
    result = ToolResult(tool_call_id="t1.0", name=SEARCH_TOOLS, content={"tools": [], "unavailable": 5})

    with caplog.at_level(logging.WARNING):
        events = await presenter.result(call, result)

    assert [e.type for e in events] == ["x.pipeshub.tool.result_presented", CITATIONS_EVENT]
    assert events[1].data["refs"] == [{"url": URL, "ref": "ref1"}]
    failed = [r for r in caplog.records if getattr(r, "harness_event", "") == "presentation.failed"]
    assert [r.harness["stage"] for r in failed] == ["unavailable"]  # type: ignore[attr-defined]


BAD_ENTRY = {"name": "x", "label": {"complete": True, "sources": []}}


@pytest.mark.parametrize("as_agent", [False, True])
@pytest.mark.parametrize("sender", ["presenter", "engine"])
def test_a_citations_event_its_schema_refuses_says_something_unnamed_was_read(
    sender: str, as_agent: bool, caplog: pytest.LogCaptureFixture
) -> None:
    _, presenter = _presenter()
    data = {
        "callId": "c1",
        "records": {"v1": {"id": "r1"}},
        "skillLabels": [BAD_ENTRY],
        **({"asAgent": True} if as_agent else {}),
    }
    with caplog.at_level(logging.WARNING):
        if sender == "presenter":
            event = presenter._event(CITATIONS_EVENT, data)
        else:
            event = citations_event(data, log=HarnessLog.named("test.citations"))

    assert event is not None and event.type == CITATIONS_EVENT
    # What can be recorded stays: the record keeps its name.
    assert event.data == {
        "callId": "c1",
        "records": {"v1": {"id": "r1"}},
        "knownRecordIds": [""],
        **({"asAgent": True} if as_agent else {}),
    }
    assert not citation_sources(event.data).complete
    assert [r for r in caplog.records if getattr(r, "harness_event", "") == "presentation.dropped"]


def test_a_record_the_search_could_not_fetch_leaves_the_others_recorded() -> None:
    context, presenter = _presenter()
    context.tool_state["virtual_record_id_to_result"] = {"v1": {"id": "r1"}, "v2": None}
    event = presenter.citations_for("c1")
    assert event is not None
    assert event.data == {"callId": "c1", "records": {"v1": {"id": "r1"}}}


async def _loop_event(context: Any, call_id: str) -> Any:  # noqa: ANN401 - the journal event's data
    presenter = context.presenter
    call = ToolCall(id=call_id, name="knowledge", arguments={})
    events = await presenter.result(call, ToolResult(tool_call_id=call_id, name="knowledge", content="found"))
    [event] = [e for e in events if e.type == CITATIONS_EVENT]
    return event.data


async def _engine_event(context: Any, call_id: str) -> Any:  # noqa: ANN401 - as above
    def citations_for(invocation_id: str) -> Any:  # noqa: ANN401 - as the durable engine builds it
        delta = context.journal.delta(invocation_id)
        return citations_event(delta, log=HarnessLog.named("test.citations")) if delta is not None else None

    [event] = JournalCitationSink(context.tool_state, citations_for).record(call_id)
    return event.data


def _run() -> Any:  # noqa: ANN401 - the legacy AgentContext
    context = SimpleNamespace(tool_state={}, root_agent_spec=None, conversation_id=None)
    context.journal = CitationJournal(context)
    context.presenter = PipesHubPresenter(context, ToolRegistry(), citations=context.journal)
    return context


@pytest.mark.parametrize("event_of", [_loop_event, _engine_event], ids=["loop", "engine"])
@pytest.mark.parametrize("value", [float("nan"), float("inf"), 2**60 + 1, "a\ud800"], ids=["nan", "inf", "int", "surrogate"])
async def test_a_record_the_journal_cannot_hold_is_named_and_later_calls_are_recorded(event_of: Any, value: object) -> None:  # noqa: ANN401
    context = _run()
    context.tool_state["virtual_record_id_to_result"] = {"v1": {"id": "r1", "size": value}, "v2": {"id": "r2"}}
    first = await event_of(context, "c1")
    assert first == {"callId": "c1", "records": {"v1": {"id": "r1", "trimmed": True}, "v2": {"id": "r2"}}}
    assert {s.record_id for s in citation_sources(first).sources} == {"r1", "r2"}

    context.tool_state["known_record_ids"] = {"r3"}
    assert await event_of(context, "c2") == {"callId": "c2", "knownRecordIds": ["r3"]}


@pytest.mark.parametrize("event_of", [_loop_event, _engine_event], ids=["loop", "engine"])
async def test_a_block_the_journal_cannot_hold_is_named_and_the_next_ones_are_recorded(event_of: Any) -> None:  # noqa: ANN401
    context = _run()
    blocks: list[Any] = [{"metadata": {"recordId": "r1"}, "content": "a\ud800"}, {"metadata": {"recordId": "r2"}, "content": "b"}]
    context.tool_state["final_results"] = blocks
    first = await event_of(context, "c1")
    assert first == {"callId": "c1", "finalResults": [{"metadata": {"recordId": "r1"}, "trimmed": True}, blocks[1]]}

    # One without an id it can keep says something was read that no id names; it is said once.
    blocks.append({"metadata": {"recordId": "r\ud800"}, "content": "c"})
    second = await event_of(context, "c2")
    assert second["knownRecordIds"] == [""]
    assert not citation_sources(second).complete
    blocks.append({"metadata": {"recordId": "r4"}, "content": "d"})
    assert await event_of(context, "c3") == {"callId": "c3", "finalResults": [blocks[-1]]}


@pytest.mark.parametrize("event_of", [_loop_event, _engine_event], ids=["loop", "engine"])
async def test_a_delta_that_cannot_be_built_whole_keeps_the_ids_that_can_be_found(event_of: Any) -> None:  # noqa: ANN401
    context = _run()
    context.tool_state["known_record_ids"] = {"r1", "r\ud800"}
    context.tool_state["tool_records"] = [{"id": "r2"}]
    data = await event_of(context, "c1")
    assert data == {"callId": "c1", "toolRecords": [{"id": "r2"}], "knownRecordIds": ["", "r1"]}
    _ = canonical_json(data)


def test_a_childs_sources_the_journal_cannot_hold_still_reach_its_parent() -> None:
    from app.harness.assembly.deep import DeepCitations

    context = _run()
    adopted = DeepCitations(context.journal, context, HarnessLog.named("test.citations"))
    _, events = adopted.adopt({"records": {"v1": {"id": "r1", "size": float("nan")}}, "knownRecordIds": [""]}, "done", "c1")
    [event] = events
    assert event.data["records"] == {"v1": {"id": "r1", "trimmed": True}}
    assert event.data["knownRecordIds"] == [""]


def test_a_long_link_on_a_page_costs_the_answer_nothing() -> None:
    from app.web.addresses import MAX_LINK_CHARS, web_addresses

    context = _run()
    long_link = "https://a.example/?q=" + "z" * MAX_LINK_CHARS
    web = web_addresses(context.tool_state)
    web.note_result({"url": "https://a.example/x", "blocks": [{"content": f"see {long_link} and https://b.example/y"}]})
    web.note_result({"url": long_link, "blocks": [{"content": "https://c.example/z"}]})
    event = context.presenter.citations_for("c1")
    assert event is not None
    assert event.data["webLinks"] == [
        {"page": "https://a.example/x", "links": ["https://b.example/y"]},
        {"page": "", "links": ["https://c.example/z"]},
    ]
    assert citation_sources(event.data).complete


def test_a_chat_message_is_never_listed_as_a_record() -> None:
    data = {"toolRecords": [{"id": "m1", "sourceKind": "chat"}, {"id": "r1"}, None]}
    event = citations_event(data, log=HarnessLog.named("test.citations"))
    assert event.data == {"knownRecordIds": ["", "r1"]}
