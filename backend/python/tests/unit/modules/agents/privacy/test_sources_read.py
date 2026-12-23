"""What an answer's tools read, cited or not (`sourcesRead`): Node shows another person's answer to a reader only when
every record named is readable to them. A search that returned a private record and an answer that states it without
citing it still carries the record."""

from __future__ import annotations

import copy

import pytest

from app.agents.agent_loop.hooks.citations import CitationCollector
from app.agents.agent_loop.protocol.formatter import AGUIFormatter, LegacyFormatter
from app.agents.agent_loop.respond import AnswerFinalizer
from app.modules.agents.privacy.sources_read import (
    MAX_SOURCES_READ,
    sources_read,
    sources_read_of_state,
)
from tests.unit.agents.adapter.conftest import make_context

_PRIVATE = "rec-private-plan"
_BLOCK = {"virtual_record_id": "v1", "block_index": 0, "metadata": {"recordId": _PRIVATE, "origin": "CONNECTOR"}}
_WEB = {"metadata": {"recordId": "https://example.com", "origin": "WEB_SEARCH"}}


class _Sink:
    def __init__(self) -> None:
        self.events: list[dict] = []

    async def write(self, event: dict) -> bool:
        self.events.append(event)
        return True


class TestSourcesRead:
    def test_names_every_record_the_tools_returned(self) -> None:
        read = sources_read(
            records={"v1": {"id": _PRIVATE}, "v2": None, "v3": {"record_id": "rec-b"}},
            final_results=[_BLOCK, _WEB],
            tool_records=[{"_key": "rec-c"}],
            known_record_ids={"rec-d"},
        )
        assert read == {"recordIds": ["rec-b", "rec-c", "rec-d", _PRIVATE], "complete": True}

    def test_nothing_read_is_none_and_web_results_name_nothing(self) -> None:
        assert sources_read() is None
        assert sources_read(final_results=[_WEB]) is None

    def test_an_item_naming_no_record_leaves_it_incomplete(self) -> None:
        assert sources_read(final_results=[{"content": "text"}, _BLOCK]) == {"recordIds": [_PRIVATE], "complete": False}
        assert sources_read(tool_records=["bare"]) == {"recordIds": [], "complete": False}

    def test_past_the_cap_it_is_incomplete(self) -> None:
        read = sources_read(known_record_ids=[f"r{i:05d}" for i in range(MAX_SOURCES_READ + 1)])
        assert read is not None
        assert len(read["recordIds"]) == MAX_SOURCES_READ
        assert read["complete"] is False

    def test_of_a_request_state(self) -> None:
        assert sources_read_of_state({"final_results": [_BLOCK], "known_record_ids": {"rec-d"}}) == {
            "recordIds": ["rec-d", _PRIVATE],
            "complete": True,
        }
        assert sources_read_of_state({}) is None
        assert sources_read_of_state(None) is None

    def test_reading_the_state_leaves_it_as_the_model_had_it(self) -> None:
        # It only describes what was read: the tool state the model's next call is built from stays as it was.
        state = {
            "final_results": [_BLOCK, {"content": "text"}],
            "virtual_record_id_to_result": {"v1": {"id": _PRIVATE}, "v2": None},
            "tool_records": [_WEB, "bare"],
            "known_record_ids": {"rec-d"},
        }
        before = copy.deepcopy(state)
        sources_read_of_state(state)
        assert state == before


class TestTheAnswerCarriesIt:
    async def test_an_uncited_answer_carries_what_its_search_read(self) -> None:
        context = make_context()
        context.tool_state["final_results"] = [_BLOCK]
        result = await AnswerFinalizer(context, CitationCollector(context)).run(
            agent_success=True, agent_error=None, agent_output="CODE-4T7", streamed_answer="CODE-4T7",
            event_sink=_Sink(),
        )
        assert result["citations"] == []
        assert result["sourcesRead"] == {"recordIds": [_PRIVATE], "complete": True}

    async def test_an_answer_that_used_code_says_that_its_list_names_all(self) -> None:
        context = make_context()
        context.tool_state["final_results"] = [_BLOCK]
        context.tool_state["all_tool_results"] = [{"tool_name": "run_code", "status": "success"}]
        result = await AnswerFinalizer(context, CitationCollector(context)).run(
            agent_success=True, agent_error=None, agent_output="Done.", streamed_answer="Done.", event_sink=_Sink(),
        )
        assert result["sourcesRead"] == {"recordIds": [_PRIVATE], "complete": True, "namesAll": True}

    @pytest.mark.parametrize(("label", "says"), [({"complete": False, "sources": []}, True), ({"complete": True, "sources": []}, False)])
    async def test_it_is_left_unsaid_where_the_answer_s_label_says_it(
        self, monkeypatch: pytest.MonkeyPatch, label: dict, says: bool,
    ) -> None:
        monkeypatch.setattr("app.agents.agent_loop.respond.request_label", lambda _context: label)
        context = make_context()
        context.tool_state["final_results"] = [_BLOCK]
        context.tool_state["all_tool_results"] = [{"tool_name": "run_code", "status": "success"}]
        result = await AnswerFinalizer(context, CitationCollector(context)).run(
            agent_success=True, agent_error=None, agent_output="Done.", streamed_answer="Done.", event_sink=_Sink(),
        )
        assert ("namesAll" in result["sourcesRead"], result["label"]) == (says, label)

    async def test_a_stopped_answer_carries_it_too(self) -> None:
        context = make_context()
        context.tool_state["virtual_record_id_to_result"] = {"v1": {"id": _PRIVATE}}
        result = await AnswerFinalizer(context, CitationCollector(context)).run(
            agent_success=False, agent_error="Cancelled", agent_output=None, streamed_answer="CODE",
            event_sink=_Sink(), agent_cancelled=True,
        )
        assert result["status"] == "stopped"
        assert result["sourcesRead"] == {"recordIds": [_PRIVATE], "complete": True}

    async def test_an_answer_whose_tools_read_no_record_says_so(self) -> None:
        context = make_context()
        result = await AnswerFinalizer(context, CitationCollector(context)).run(
            agent_success=True, agent_error=None, agent_output="Yes.", streamed_answer="Yes.", event_sink=_Sink(),
        )
        assert result["sourcesRead"] == {"recordIds": [], "complete": True}


class TestNeverForwarded:
    def test_the_browsers_snapshot_leaves_it_out_and_nodes_frame_keeps_it(self) -> None:
        context = make_context(protocol="agui", run_id="run-1", conversation_id="thread-1")
        completion = {"answer": "42", "citations": [], "sourcesRead": {"recordIds": [_PRIVATE], "complete": True}}
        snapshot, finished = AGUIFormatter().answer_final(context, completion_data=dict(completion))
        assert "sourcesRead" not in snapshot["data"]["snapshot"]
        assert finished["data"]["result"]["sourcesRead"] == completion["sourcesRead"]

    def test_the_legacy_complete_frame_is_nodes_to_save(self) -> None:
        context = make_context()
        completion = {"answer": "42", "citations": [], "sourcesRead": {"recordIds": [_PRIVATE], "complete": True}}
        [frame] = LegacyFormatter().answer_final(context, completion_data=dict(completion))
        assert frame["data"]["sourcesRead"] == completion["sourcesRead"]
