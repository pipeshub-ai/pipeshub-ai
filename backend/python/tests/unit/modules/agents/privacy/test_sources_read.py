"""What an answer's tools read, cited or not (`sourcesRead`): Node shows another person's answer to a reader only when
every record named is readable to them. A search that returned a private record and an answer that states it without
citing it still carries the record."""

from __future__ import annotations

import copy
import re
from pathlib import Path

import pytest

from app.agents.actions.knowledge_graph.entity_search_surface import (
    FIND_RECORDS_TOOL_NAME,
)
from app.agents.agent_loop.artifact_provenance import answer_sources_read
from app.agents.agent_loop.hooks.citations import CitationCollector
from app.agents.agent_loop.protocol.formatter import AGUIFormatter, LegacyFormatter
from app.agents.agent_loop.respond import AnswerFinalizer
from app.harness.labels import known_tools
from app.modules.agents.privacy.ledger import (
    note_named,
    note_unnamed,
    remember_counted,
    remember_tallied,
)
from app.modules.agents.privacy.sources_read import (
    MAX_SOURCES_READ,
    only_counted,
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

    def test_a_chat_message_leaves_it_incomplete_and_is_never_listed_as_a_record(self) -> None:
        for kind in ("chat", " Chat "):
            chat = {"metadata": {"recordId": "chat-1", "sourceKind": kind}}
            assert sources_read(final_results=[chat, _BLOCK]) == {"recordIds": [_PRIVATE], "complete": False}
            assert sources_read(tool_records=[chat]) == {"recordIds": [], "complete": False}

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

    def test_what_a_listing_shows_by_name_alone_is_named_too(self) -> None:
        state: dict = {"known_record_ids": {"rec-d"}}
        note_named(state, records=["rec-e"], nodes=["folder-1", "app-1"])
        assert sources_read_of_state(state) == {
            "recordIds": ["app-1", "folder-1", "rec-d", "rec-e"], "complete": True,
        }

    @pytest.mark.parametrize(("known", "named"), [({"rec-d"}, ["rec-d"]), (set(), [])])
    def test_something_no_id_can_name_leaves_it_incomplete(self, known: set, named: list) -> None:
        state: dict = {"known_record_ids": known}
        note_unnamed(state)
        assert sources_read_of_state(state) == {"recordIds": named, "complete": False}

    @pytest.mark.parametrize("held", [
        {"virtual_record_id_to_result": {"v": {"id": "r1"}, "gone": None}},
        {"final_results": [{"metadata": {"recordId": "r1"}}]},
        {"tool_records": [{"_key": "r1"}]},
        {"known_record_ids": {"r1"}},
        {"attachments": [{"recordId": "r1"}]},
    ])
    def test_a_counted_record_any_call_also_returned_is_not_only_counted(self, held: dict) -> None:
        state = dict(held)
        remember_counted(state, ["r1", "r2"])
        assert only_counted(state) == {"r2"}

    @pytest.mark.parametrize("held", [
        {"tool_records": [{"_key": "r1"}]}, {"known_record_ids": {"r1"}}, {"attachments": [{"recordId": "r1"}]}, {"counted_record_ids": {"r1"}},
    ])
    def test_what_only_a_figure_rests_on_is_told_apart_until_a_call_says_more_of_it(self, held: dict) -> None:
        state = dict(held)
        remember_tallied(state, ["r1", "r2", ""])
        read = sources_read_of_state(state)
        assert read is not None and (read["recordIds"], read["complete"], read["tallied"]) == (["r1", "r2"], True, ["r2"])
        note_unnamed(state)
        assert sources_read_of_state(state) == {**read, "complete": False}

    def test_figures_that_rest_on_too_many_leave_the_list_as_it_was_and_not_whole(self) -> None:
        state: dict = {"known_record_ids": {"z"}}
        remember_tallied(state, [f"r{i}" for i in range(MAX_SOURCES_READ)])
        assert sources_read_of_state(state) == {"recordIds": ["z"], "complete": False}

    def test_says_when_a_service_agent_read_it_as_itself(self) -> None:
        state = {"known_record_ids": {"rec-d"}, "user_id": "asker", "knowledge_user_id": "agent-account"}
        assert sources_read_of_state({**state, "service_agent": True}) == {"recordIds": ["rec-d"], "complete": True, "asAgent": True}
        assert sources_read_of_state(state) == {"recordIds": ["rec-d"], "complete": True}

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


_BACKEND = Path(__file__).resolve().parents[6]
_NODE_LISTS = _BACKEND / "nodejs/apps/src/modules/enterprise_search/utils/viewer-redaction.ts"
_KNOWLEDGE_TOOL = re.compile(r'"/tools/(knowledgegraph|knowledgehub|retrieval|codegraph)/(\w+)"')
# Knowledge tools that show something `sourcesRead` does not name (totals, names taken from records the result does not
# list) or that nobody has checked: an answer after one of them is not shown to another reader. Of the record query Node
# goes by the list alone, where its calls were counted (`RECORD_QUERY`).
_SHOWS_MORE_THAN_IT_NAMES = {
    "knowledgegraph__find_members",
    "knowledgegraph__find_records",
    "knowledgegraph__find_records_by_entity",
    "knowledgegraph__find_records_by_person",
    "knowledgegraph__find_records_by_value",
    "knowledgegraph__find_co_mentioned_entities",
    "knowledgegraph__search_by_entities",
}


def _node_list(name: str) -> set[str]:
    source = _NODE_LISTS.read_text(encoding="utf-8")
    found = re.search(rf"const {name}: ReadonlySet<string> = new Set\(\[(.*?)\]\)", source, re.DOTALL)
    assert found, f"{name} is no longer in {_NODE_LISTS.name}"
    return set(re.findall(r"'([^']+)'", found.group(1)))


class TestWhichToolsNameAllTheyShow:
    """Node keeps the names of the tools whose results come only from what `sourcesRead` names (`RECORD_TOOLS`,
    `LISTING_TOOLS`)."""

    def test_every_knowledge_tool_is_on_one_side(self) -> None:
        app = _BACKEND / "python/app"
        registered = {
            f"{toolset}__{tool}"
            for path in app.rglob("*.py")
            for toolset, tool in _KNOWLEDGE_TOOL.findall(path.read_text(encoding="utf-8"))
        }
        assert "knowledgegraph__search" in registered
        named = _node_list("RECORD_TOOLS") | _node_list("LISTING_TOOLS")
        unchecked = {t for t in registered if t.startswith("codegraph__")}
        assert not named & (_SHOWS_MORE_THAN_IT_NAMES | unchecked)
        missing = registered - named - _SHOWS_MORE_THAN_IT_NAMES - unchecked
        assert not missing, (
            f"{sorted(missing)}: if `sourcesRead` names all they show, add them to LISTING_TOOLS in {_NODE_LISTS.name}; "
            "else to _SHOWS_MORE_THAN_IT_NAMES here"
        )

    def test_the_record_query_goes_by_what_the_list_says_of_it(self) -> None:
        source = _NODE_LISTS.read_text(encoding="utf-8")
        name = re.search(r"const RECORD_QUERY = '(\w+)'", source)
        assert name is not None and name.group(1) == FIND_RECORDS_TOOL_NAME
        call = {"all_tool_results": [{"tool_name": FIND_RECORDS_TOOL_NAME, "status": "success"}]}
        assert answer_sources_read(call)["complete"] is True
        note_unnamed(call)
        assert answer_sources_read(call)["complete"] is False

    def test_node_opens_no_tool_a_run_s_label_leaves_unknown(self) -> None:
        records, no_content, public = known_tools()
        assert _node_list("RECORD_TOOLS") | _node_list("LISTING_TOOLS") <= records
        # The names steps had before, and the run's own answer.
        own_words = {"ask_user_question", "final_answer", "web_search", "fetch_url"}
        assert _node_list("OPEN_TOOLS") - own_words <= no_content | public

    @pytest.mark.parametrize("name", ["QUIET_TOOLS", "TOLD_TOOLS", "OPEN_TOOLS", "RECORD_TOOLS", "LISTING_TOOLS", "SUB_AGENT_TOOLS"])
    def test_node_and_the_service_count_the_same_tools_as_named(self, name: str) -> None:
        for tool in _node_list(name) - {"ask_user_question", "final_answer", "web_search", "fetch_url"}:
            read = answer_sources_read({"all_tool_results": [{"tool_name": tool, "status": "success"}]})
            assert read["complete"] is True, tool


class TestTheAnswerCarriesIt:
    async def test_an_uncited_answer_carries_what_its_search_read(self) -> None:
        context = make_context()
        context.tool_state["final_results"] = [_BLOCK]
        result = await AnswerFinalizer(context, CitationCollector(context)).run(
            agent_success=True, agent_error=None, agent_output="CODE-4T7", streamed_answer="CODE-4T7",
            event_sink=_Sink(),
        )
        assert result["citations"] == []
        assert result["sourcesRead"] == {"recordIds": [_PRIVATE], "complete": True, "callsCounted": True}

    async def test_an_answer_that_used_code_says_that_its_list_names_all(self) -> None:
        context = make_context()
        context.tool_state["final_results"] = [_BLOCK]
        context.tool_state["all_tool_results"] = [{"tool_name": "run_code", "status": "success"}]
        result = await AnswerFinalizer(context, CitationCollector(context)).run(
            agent_success=True, agent_error=None, agent_output="Done.", streamed_answer="Done.", event_sink=_Sink(),
        )
        assert result["sourcesRead"] == {"recordIds": [_PRIVATE], "complete": True, "allNamed": True, "callsCounted": True}

    @pytest.mark.parametrize(("calls", "complete"), [
        ([("mcp_tracker_1__get_issue", "success")], False),
        ([("mcp_tracker_1__get_issue", "success"), ("knowledgegraph__search", "success")], False),
        ([("knowledgegraph__search", "success"), ("mcp_tracker_1__get_issue", "success")], False),
        ([("mcp_tracker_1__get_issue", "error")], False),
        ([("jira__get_issue", "success")], False),
        ([("internal_exploration_agent", "success"), ("knowledgegraph__search", "success")], True),
        ([("internal_exploration_agent", "success"), ("jira__get_issue", "success")], False),
        ([("knowledgegraph__search", "success"), ("dynamic__web_search", "success")], True),
        ([("list_toolsets", "success"), ("search_tools", "success"), ("calculator__evaluate_expression", "success")], True),
        ([("date_calculator__parse_holiday_dates", "success"), ("image_generator__generate_image", "success")], True),
        # A call that waits to be allowed, or was refused, ran nothing: it is not among the results.
        ([], True),
    ])
    async def test_a_list_is_whole_only_where_every_call_names_what_it_read(self, calls: list, complete: bool) -> None:
        context = make_context()
        context.tool_state["final_results"] = [_BLOCK]
        context.tool_state["all_tool_results"] = [{"tool_name": name, "status": status} for name, status in calls]
        result = await AnswerFinalizer(context, CitationCollector(context)).run(
            agent_success=True, agent_error=None, agent_output="Done.", streamed_answer="Done.", event_sink=_Sink(),
        )
        read = {key: value for key, value in result["sourcesRead"].items() if key != "allNamed"}
        assert read == {"recordIds": [_PRIVATE], "complete": complete, "callsCounted": True}

    async def test_a_stopped_answer_carries_it_too(self) -> None:
        context = make_context()
        context.tool_state["virtual_record_id_to_result"] = {"v1": {"id": _PRIVATE}}
        result = await AnswerFinalizer(context, CitationCollector(context)).run(
            agent_success=False, agent_error="Cancelled", agent_output=None, streamed_answer="CODE",
            event_sink=_Sink(), agent_cancelled=True,
        )
        assert result["status"] == "stopped"
        assert result["sourcesRead"] == {"recordIds": [_PRIVATE], "complete": True, "callsCounted": True}

    async def test_an_answer_whose_tools_read_no_record_says_so(self) -> None:
        context = make_context()
        result = await AnswerFinalizer(context, CitationCollector(context)).run(
            agent_success=True, agent_error=None, agent_output="Yes.", streamed_answer="Yes.", event_sink=_Sink(),
        )
        assert result["sourcesRead"] == {"recordIds": [], "complete": True, "callsCounted": True}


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
