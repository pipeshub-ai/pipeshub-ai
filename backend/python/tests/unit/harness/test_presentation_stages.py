"""A tool result's presentation is built stage by stage: one stage that cannot be built is logged and dropped,
never the artifacts and citation sources the others journal."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

import pytest

from app.harness.citations import EVENT as CITATIONS_EVENT
from app.harness.citations import CitationJournal, citations_event
from app.harness.labels import citation_sources
from app.harness.presentation import SEARCH_TOOLS, PipesHubPresenter
from app.utils.chat_helpers import CitationRefMapper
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
    assert event.data == {"callId": "c1", "knownRecordIds": [""], **({"asAgent": True} if as_agent else {})}
    assert not citation_sources(event.data).complete
    assert [r for r in caplog.records if getattr(r, "harness_event", "") == "presentation.dropped"]


def test_a_record_the_search_could_not_fetch_leaves_the_others_recorded() -> None:
    context, presenter = _presenter()
    context.tool_state["virtual_record_id_to_result"] = {"v1": {"id": "r1"}, "v2": None}
    event = presenter.citations_for("c1")
    assert event is not None
    assert event.data == {"callId": "c1", "records": {"v1": {"id": "r1"}}}
