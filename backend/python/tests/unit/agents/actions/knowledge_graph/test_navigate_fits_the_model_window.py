"""The agent loop cuts the middle out of a tool result past the cap for the model's window (`batch_result_cap`), and a
listing's next cursor resumes after the whole page: the rows cut out could not be read. `navigate` lists fewer rows
instead, and a later cut of a listing already sent says which rows are missing and how to list them again."""

from __future__ import annotations

import re
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agent_loop_lib.agent import Agent
from app.agent_loop_lib.agent.loops import ReActLoop
from app.agent_loop_lib.agent.spec import AgentSpec, ModelSpec
from app.agent_loop_lib.context.base import ContextBudget
from app.agent_loop_lib.core.messages import (
    AssistantMessage,
    ToolCall,
    ToolMessage,
    UserMessage,
)
from app.agent_loop_lib.core.types import Goal
from app.agent_loop_lib.hooks.middleware.builtin.budget_reduction import (
    shape_budget_reduction,
)
from app.agent_loop_lib.hooks.middleware.context import ModelCallContext
from app.agent_loop_lib.runtime.runtime import AgentRuntime
from app.agent_loop_lib.tools.base import Tool, ToolOutput, ToolParameter
from app.agent_loop_lib.tools.registry import ToolRegistry
from app.agent_loop_lib.tools.toolset import ToolsetBuilder
from app.agent_loop_lib.transport.registry import TransportRegistry
from app.agents.actions.knowledge_graph.knowledge_graph import (
    TURN_DATES_NOTE,
    KnowledgeGraph,
    _keep_rows_that_fit,
)
from app.agents.actions.knowledge_graph.models import NavigationView, NodeRef
from app.agents.actions.knowledge_graph.ops.page_handles import PAGE_HANDLES_KEY
from app.agents.actions.knowledge_graph.views import (
    _CITATION_CHARS,
    _CURSOR_CHARS,
    LISTING_RESERVE_CHARS,
    NAVIGATE_TOOL_NAME,
    NO_CURSOR_NOTE,
    NO_ROOM_NOTE,
    NO_SHORTER_PAGE_NOTE,
    listing_fits,
    render_navigation_view_with_ids,
    rows_within,
)
from app.modules.agents.privacy.ledger import NAMED_STATE_KEY
from app.modules.retrieval.turn_filters import TURN_TIME_RANGE_STATE_KEY
from harness_core.context.compiler import _render
from harness_core.context.results import (
    BATCH_RESULT_FLOOR,
    EMPTY_RESULT_TOKENS,
    RESULT_CAP_SLOT,
    RESULT_CAP_STATE,
    batch_result_cap,
    cap_result,
    cap_text,
    fitting_result_cap,
    note_result_room,
    result_batch,
    running_result_cap,
)
from harness_core.context.types import HistoryItem, HostBands
from harness_core.context.wrap_up import fit_wrap_up
from harness_core.failpoints import Arm, Nth, Raise
from harness_core.gateway.result_cap import cap_engine_result
from harness_core.gateway.types import McpResult
from harness_core.kernel.core.tokens import CHARS_PER_TOKEN, count_message_tokens
from harness_core.kernel.durable import ToolExecution
from harness_core.testing import armed
from tests.unit.agents.actions.knowledge_graph.test_knowledge_graph_navigate import (
    _grant_asked,
    _make_state,
)
from tests.unit.agents.actions.knowledge_graph.test_navigate_rows_complete import (
    _ROW_ID,
    _graph,
    _node_row,
    _stored_row,
    _view,
)
from tests.unit.agents.adapter.support.scripted_transport import ScriptedTransport
from tests.unit.harness_core.context.kernel_support import compiler
from tests.unit.harness_core.context.test_request_too_large import Window, _no_wait
from tests.unit.harness_core.durable.support import Crash, World, reply, scripted

_ROWS = 454
# The listing service signs its cursors, so they carry dots.
_CURSOR = re.compile(r'cursor="([^"]+)"(?:, depth=\d)?\) for more')


def _tool(rows: list[dict], **state_values: object) -> tuple[KnowledgeGraph, AsyncMock]:
    """The agent's tool over the real listing service and a store that pages by keyset."""
    graph = _graph(rows)
    graph.check_access.side_effect = _grant_asked
    graph.get_selection_nodes.return_value = {"groups": [], "records": []}
    graph.get_knowledge_hub_filter_options.return_value = {"apps": [{"id": "app1", "name": "Jira", "type": "JIRA"}]}
    config = MagicMock()
    config.get_config = AsyncMock(return_value={"scopedJwtSecret": "test-secret"})
    state = _make_state(
        graph_provider=graph, config_service=config, enable_record_id_shortening=False, **state_values,
    )
    return KnowledgeGraph(state=state), graph


def _leave_cursors_unsigned(tool: KnowledgeGraph) -> None:
    """The listing service hands out no cursors when it is given no settings to sign them with. Settings that hold no
    signing secret are a server fault instead, and the listing fails."""
    tool.state["config_service"] = None


def _cap(text: str, limit: int) -> str:
    """``text`` as the loop's cap leaves a navigate result."""
    return cap_result(ToolMessage(content=text, tool_call_id="c"), limit, NAVIGATE_TOOL_NAME).content


async def _walk(
    tool: KnowledgeGraph, *, window: int, batch: int, limit: int, page: int = 1, count_pages: bool = False,
) -> list:
    """Follow the printed cursor to the end; each answer goes through the loop's real cap. ``count_pages``: the
    rows of each page instead of the ids."""
    seen: list[str] = []
    pages: list[int] = []
    cursor = None
    for _ in range(_ROWS):
        with result_batch(batch, window):
            success, text = await tool.navigate(node_id="space-1", limit=limit, page=page, cursor=cursor)
        assert success, text
        cap = batch_result_cap(batch, window)
        assert _cap(text, cap) == text, (len(text), cap)
        ids = _ROW_ID.findall(text)
        header = re.search(r"Children (\d+)-(\d+)", text)
        assert int(header.group(2)) - int(header.group(1)) + 1 == len(ids)
        assert int(header.group(1)) == (page - 1) * limit + len(seen) + 1
        seen += ids
        follow = _CURSOR.search(text)
        pages.append(len(ids))
        if not follow:
            return pages if count_pages else seen
        cursor = follow.group(1)
    raise AssertionError("the walk did not end")


class TestEveryRowIsReachableInTheAgentLoop:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("window", "batch"), [(200_000, 1), (128_000, 2), (64_000, 1), (32_000, 1), (32_000, 4), (8_000, 8)],
    )
    @pytest.mark.parametrize("limit", [50, 100, 200])
    async def test_nothing_is_cut_and_no_row_is_skipped(self, window: int, batch: int, limit: int) -> None:
        rows = [_stored_row(i, 1) for i in range(_ROWS)]
        tool, _ = _tool(rows)

        assert await _walk(tool, window=window, batch=batch, limit=limit) == [row["id"] for row in rows]

    @pytest.mark.asyncio
    async def test_a_later_page_asked_by_number_starts_where_it_did(self) -> None:
        rows = [_stored_row(i, 1) for i in range(_ROWS)]
        tool, _ = _tool(rows)

        seen = await _walk(tool, window=32_000, batch=2, limit=100, page=3)

        assert seen == [row["id"] for row in rows[200:]]

    @pytest.mark.asyncio
    async def test_a_narrow_window_lists_fewer_rows_not_less_of_each(self) -> None:
        rows = [_stored_row(i, 1) for i in range(200)]
        tool, _ = _tool(rows)
        with result_batch(1, 32_000):
            _, narrow = await tool.navigate(node_id="space-1", limit=200)

        listed = [line for line in narrow.splitlines() if line.startswith("- ")]
        assert 0 < len(listed) < 200
        # Each as its source has it, link included, though the whole page of them would have had to drop it.
        assert all(f"url=/record/rec-{i:05d}" in line for i, line in enumerate(listed))

    @pytest.mark.asyncio
    async def test_a_shortened_page_is_read_once(self) -> None:
        for window in (1_000_000, 32_000):
            tool, graph = _tool([_stored_row(i, 1) for i in range(_ROWS)])
            with result_batch(1, window):
                await tool.navigate(node_id="space-1", limit=100)

            assert graph.get_knowledge_hub_connector_page_v3.await_count == 1

    @pytest.mark.asyncio
    async def test_without_signed_cursors_the_page_is_left_whole(self) -> None:
        # The rows left out could not be asked for, so none are.
        tool, _ = _tool([_stored_row(i, 1) for i in range(_ROWS)])
        tool.state["config_service"] = None

        with result_batch(1, 32_000):
            success, text = await tool.navigate(node_id="space-1", limit=100)

        assert success and len(_ROW_ID.findall(text)) == 100 and not _CURSOR.search(text)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("cap", range(5_000, 6_200, 60))
    async def test_what_the_tool_writes_after_the_listing_still_fits(self, cap: int) -> None:
        tool, _ = _tool([_stored_row(i, 1) for i in range(_ROWS)], **{RESULT_CAP_STATE: cap})

        async def cited(_state: object, _graph: object, _org: str, facts: dict, **_: object) -> dict:
            return dict.fromkeys(facts, "ref99999")

        module = "app.agents.actions.knowledge_graph.knowledge_graph"
        with patch(f"{module}._nameable_rows", lambda _state, rows: (rows, 2)), patch(
            f"{module}.cite_listed_records", cited,
        ), result_batch(1, 200_000):
            _, text = await tool.navigate(node_id="space-1", limit=200)

        assert "2 other sources not listed" in text and len(text) <= cap

    @pytest.mark.asyncio
    async def test_metadata_longer_than_the_cap_is_clipped_by_the_tool_not_cut_by_the_loop(self) -> None:
        block = f"Record ID : cur-1\nName      : Epic\nSummary: {'s' * 9_000}\n* Status: Blocked"
        view = _view([_node_row(i) for i in range(50)], 0, 50, 50, context_block=block)
        view.current = NodeRef(id="cur-1", name="Epic", node_type="record", sub_type="EPIC", is_record=True)
        view.cursor_after = lambda row_id: f"after-{row_id}"
        tool, _ = _tool([], **{RESULT_CAP_STATE: 4_500})

        with patch(
            "app.agents.actions.knowledge_graph.knowledge_graph.GraphNavigator.navigate",
            AsyncMock(return_value=view),
        ), result_batch(1, 200_000):
            success, text = await tool.navigate(node_id="cur-1", limit=50)

        assert success and len(text) <= 4_500
        assert "\n* Status: Blocked\n" in text and _ROW_ID.findall(text)[:1] == ["rec-00000"]

    def test_the_first_page_counts_its_header_among_what_must_fit(self) -> None:
        block = f"Record ID : cur-1\nName      : Epic\nDescription: {'d' * 2_000}"
        view = _view([_node_row(i) for i in range(50)], 0, 50, 50, context_block=block)
        view.current = NodeRef(id="cur-1", name="Epic", node_type="record", sub_type="EPIC", is_record=True)
        view.cursor_after = lambda row_id: f"after-{row_id}"
        tool, _ = _tool([], **{RESULT_CAP_STATE: 4_500})

        with result_batch(1, 200_000):
            _keep_rows_that_fit(tool.state, view, 1)
            text, _ = render_navigation_view_with_ids(view, 1, max_chars=4_000)

        assert 0 < len(view.rows) < 50 and block in text and len(text) <= 4_000

    @pytest.mark.asyncio
    async def test_a_page_shortened_to_two_rows_is_not_called_sparse(self) -> None:
        tool, _ = _tool([_stored_row(i, 1) for i in range(_ROWS)], **{RESULT_CAP_STATE: 1_300})

        with result_batch(1, 200_000):
            _, text = await tool.navigate(node_id="space-1", limit=50, modified_after="2020-01-01")

        assert len(_ROW_ID.findall(text)) < 3 and "time range" not in text

    @pytest.mark.asyncio
    async def test_outside_a_loop_the_page_is_as_asked(self) -> None:
        tool, graph = _tool([_stored_row(i, 1) for i in range(_ROWS)])

        _, text = await tool.navigate(node_id="space-1", limit=200)

        assert len(_ROW_ID.findall(text)) == 200
        assert graph.get_knowledge_hub_connector_page_v3.await_count == 1

    @pytest.mark.asyncio
    async def test_a_tighter_cap_set_after_a_refusal_is_followed(self) -> None:
        tool, _ = _tool([_stored_row(i, 1) for i in range(_ROWS)], **{RESULT_CAP_STATE: 6_000})

        with result_batch(1, 200_000):
            _, text = await tool.navigate(node_id="space-1", limit=200)

        assert len(text) <= 6_000 and _ROW_ID.findall(text)


def test_an_opened_records_long_metadata_is_clipped_to_the_cap_with_its_fields_and_a_row() -> None:
    block = f"Record ID : cur-1\nName      : Epic\nSummary: {'s' * 9_000}\n* Status: Blocked"
    view = _view([_node_row(i) for i in range(50)], 0, 50, 50, context_block=block)
    view.current = NodeRef(id="cur-1", name="Epic", node_type="record", sub_type="EPIC", is_record=True)
    view.rows = view.rows[: rows_within(view, 1, 3_500)]

    text, _ = render_navigation_view_with_ids(view, 1, max_chars=3_500)

    assert len(text) <= 3_500
    assert "\n* Status: Blocked\n" in text and _ROW_ID.findall(text)[0] == "rec-00000"


def _related_view(**row_values: object) -> NavigationView:
    related = [_node_row(900 + i, **row_values) for i in range(10)]
    view = _view([_node_row(0)], 0, 50, 1, related=related)
    view.current = NodeRef(id="cur-1", name="Epic", node_type="record", sub_type="EPIC", is_record=True)
    return view


def test_related_items_that_do_not_fit_are_counted_not_lost() -> None:
    text, _ = render_navigation_view_with_ids(_related_view(name="n" * 80, url=300), 1, max_chars=1_300)

    shown = len([i for i in _ROW_ID.findall(text) if i.startswith("rec-009")])
    assert len(text) <= 1_300 and 0 < 10 - shown
    assert f"({10 - shown} related items not shown here for lack of room)" in text and "rec-00000" in text


def test_a_page_within_the_cap_in_characters_keeps_every_part_whatever_its_bytes() -> None:
    view = _view([_node_row(i, name="\u6f22" * 60, url=200) for i in range(30)], 0, 50, 30)
    whole, _ = render_navigation_view_with_ids(view, 1)
    assert len(whole.encode()) > len(whole) + 3_000

    assert render_navigation_view_with_ids(view, 1, max_chars=len(whole))[0] == whole


@pytest.mark.parametrize("max_chars", range(3_000, 3_400, 20))
def test_the_rows_counted_still_fit_with_citation_ids(max_chars: int) -> None:
    view = _view([_node_row(i) for i in range(200)], 0, 200, 454)
    view.rows = view.rows[: rows_within(view, 2, max_chars)]
    cites = {row.id: "ref99999" for row in view.rows}

    assert len(render_navigation_view_with_ids(view, 2, cite_refs=cites)[0]) <= max_chars


class TestAListingCutAfterItWasSent:
    """A later step may still cut a listing already sent: a smaller cap after a provider refusal, or room running
    short as the conversation grows."""

    @staticmethod
    async def _sent() -> tuple[KnowledgeGraph, str]:
        tool, _ = _tool([_stored_row(i, 1) for i in range(_ROWS)])
        _, text = await tool.navigate(node_id="space-1", limit=200)
        return tool, text

    @pytest.mark.asyncio
    @pytest.mark.parametrize("limit", [700, 2_000, 9_000])
    async def test_it_keeps_whole_rows_and_says_which_are_missing(self, limit: int) -> None:
        _, text = await self._sent()

        cut = _cap(text, limit)

        kept = [line for line in cut.splitlines() if line.startswith("- ")]
        assert len(cut) <= limit and all(line in text.splitlines() for line in kept)
        assert f"Children 1-{len(kept)} of 454:" in cut or not kept
        assert f"Rows {len(kept) + 1}-200 of this listing are not shown" in cut
        # The printed cursor resumes after row 200: following it would skip the rows cut here.
        assert not _CURSOR.search(cut)
        assert _cap(cut, limit // 2) == cut

    @pytest.mark.asyncio
    async def test_the_same_call_again_reaches_every_row(self) -> None:
        tool, _ = await self._sent()

        assert await _walk(tool, window=32_000, batch=1, limit=200) == [f"rec-{i:05d}" for i in range(_ROWS)]

    @pytest.mark.asyncio
    async def test_hints_cut_from_a_page_whose_rows_all_fit_leave_its_next_call(self) -> None:
        _, text = await self._sent()
        padded = f"{text} | {'x' * 4_000}"

        cut = cap_text(padded, len(text) + 100, NAVIGATE_TOOL_NAME)

        assert len(_ROW_ID.findall(cut)) == 200 and "Every row above is whole" in cut

    def test_a_next_call_with_room_for_it_still_goes_with_the_rows_it_would_skip(self) -> None:
        rows = [f"- [record/TICKET] n | record_id=rec-{i:05d}" for i in range(40)]
        text = "\n".join(["Children 1-40 of 454:", *rows, "", 'Next: navigate(cursor="past-row-40") for more'])

        cut = cap_text(text, 1_000, NAVIGATE_TOOL_NAME)

        assert "Rows " in cut and "past-row-40" not in cut and len(cut) <= 1_000

    def test_other_text_is_cut_at_both_ends_as_before(self) -> None:
        text = "Children:\n- apples\n- pears\n" + "y" * 5_000

        assert cap_text(text, 1_000, NAVIGATE_TOOL_NAME).endswith("y" * 100) and "not shown" not in cap_text(text, 1_000, NAVIGATE_TOOL_NAME)


_NAVIGATE_CALL = AssistantMessage(content="", tool_calls=[ToolCall(id="c", name=NAVIGATE_TOOL_NAME, arguments={})])
_THROUGH_CALL_TOOL = AssistantMessage(content="", tool_calls=[
    ToolCall(id="c", name="call_tool", arguments={"name": NAVIGATE_TOOL_NAME, "arguments": {}}),
])
_OTHER_CALL = AssistantMessage(content="", tool_calls=[ToolCall(id="c", name="knowledgegraph__fetch_record", arguments={})])
# A document that holds a listing someone pasted into it.
_PASTED = "\n".join([
    "Meeting notes", "Children 1-200 of 454:",
    *(f"- [record/TICKET] row {i} | record_id=rec-{i:05d}" for i in range(200)), "Decisions at the end.",
])


class TestOnlyNavigatesOwnResultIsCutByRow:
    """Every step that cuts tells a listing by the tool that returned it: a text that reads like one is cut as any
    other text is, both ends kept."""

    @staticmethod
    async def _cut_by_each_step(call: AssistantMessage, text: str, limit: int) -> list[str]:
        result = ToolMessage(content=text, tool_call_id="c")
        rendered = _render(
            HistoryItem(first_seq=1, last_seq=2, messages=(call, result)), (), HostBands(max_result_chars=limit),
        )
        fitted, _ = fit_wrap_up([call, result], input_index=None, history_tokens=1)

        async def go_on() -> None:
            return None

        context = ModelCallContext(
            messages=[call, result], budget=ContextBudget.for_model("m", context_window=200_000),
        )
        await shape_budget_reduction(max_result_chars=limit)(context, go_on)
        engine = cap_engine_result(
            McpResult(text=text, is_error=False, disposition="completed", retryable=False), tool=call.tool_calls[0].name, arguments=call.tool_calls[0].arguments,
            max_chars=limit,
        )
        return [rendered.messages[-1].content, fitted[-1].content, context.messages[-1].content, engine.text]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("call", [_NAVIGATE_CALL, _THROUGH_CALL_TOOL], ids=["navigate", "call_tool"])
    async def test_navigates_result_keeps_whole_rows_and_says_so(self, call: AssistantMessage) -> None:
        for cut in await self._cut_by_each_step(call, _PASTED, 3_000):
            assert "of this listing are not shown" in cut and "Decisions at the end." not in cut

    @pytest.mark.asyncio
    async def test_another_tools_result_keeps_both_ends(self) -> None:
        for cut in await self._cut_by_each_step(_OTHER_CALL, _PASTED, 3_000):
            assert cut.startswith("Meeting notes") and "Decisions at the end." in cut
            assert "of this listing" not in cut

    @pytest.mark.asyncio
    async def test_the_name_is_the_one_the_tool_is_registered_under(self) -> None:
        tool, _ = _tool([])

        built = ToolsetBuilder(
            tool, name="knowledgegraph", description="d", path_prefix="/tools/knowledgegraph",
        ).tools

        assert NAVIGATE_TOOL_NAME in {t.name for t in built}

    def test_the_listing_is_the_last_header_not_one_quoted_above_it(self) -> None:
        quoted = "Children 1-1 of 1:\n- [record/TICKET] quoted | record_id=rec-quoted"
        rows = [f"- [record/TICKET] n | record_id=rec-{i:05d}" for i in range(100)]
        text = "\n".join([quoted, "", "Children 1-100 of 100:", *rows])

        cut = cap_text(text, 2_000, NAVIGATE_TOOL_NAME)

        assert quoted in cut and "of this listing are not shown" in cut and "rec-00000" in cut


class TestAdviceThatCannotWorkIsNotGiven:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("cap", [300, 304, 500, 680, 900, 1_200, 1_700, 2_500, 4_000])
    async def test_the_tool_says_the_list_does_not_fit_or_lists_rows_with_their_next_call(self, cap: int) -> None:
        tool, _ = _tool([_stored_row(i, 1) for i in range(_ROWS)], **{RESULT_CAP_STATE: cap})

        with result_batch(1, 200_000):
            success, text = await tool.navigate(node_id="space-1", limit=200)

        if success:
            assert len(text) <= cap and _ROW_ID.findall(text) and _CURSOR.search(text)
        else:
            assert text == NO_ROOM_NOTE and len(text) <= cap

    @pytest.mark.asyncio
    async def test_both_answers_occur_in_that_range(self) -> None:
        said = []
        for cap in (680, 4_000):
            tool, _ = _tool([_stored_row(i, 1) for i in range(_ROWS)], **{RESULT_CAP_STATE: cap})
            with result_batch(1, 200_000):
                said.append((await tool.navigate(node_id="space-1", limit=200))[0])

        assert said == [False, True]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("limit", [300, 304, 500, 680, 900, 1_200, 1_500, 2_500, 5_000])
    async def test_a_later_cut_advises_the_same_call_only_when_a_row_and_its_cursor_would_fit(
        self, limit: int,
    ) -> None:
        tool, _ = _tool([_stored_row(i, 1) for i in range(_ROWS)])
        _, text = await tool.navigate(node_id="space-1", limit=200)

        cut = _cap(text, limit)

        assert len(cut) <= limit
        if "make this same navigate call again" in cut:
            tool.state[RESULT_CAP_STATE] = limit
            with result_batch(1, 200_000):
                success, again = await tool.navigate(node_id="space-1", limit=200)
            assert success and _ROW_ID.findall(again) and _CURSOR.search(again)
        else:
            assert "suggest a narrower question or a new chat" in cut
        assert "Every row above is whole" not in cut
        if not any(line.startswith("- ") for line in cut.splitlines()):
            assert NO_ROOM_NOTE in cut

    def test_a_next_call_left_out_of_a_whole_page_is_not_passed_off_as_the_end(self) -> None:
        rows = [f"- [record/TICKET] n | record_id=rec-{i:05d}" for i in range(20)]
        next_call = f'Next: navigate(cursor="{'c' * 900}") for more'
        text = "\n".join(["Children 1-20 of 454:", *rows, "", next_call])

        short = cap_text(text, 1_300, NAVIGATE_TOOL_NAME)
        roomy = cap_text(f"{text}\n{'x' * 3_000}", 2_600, NAVIGATE_TOOL_NAME)

        assert "Every row above is whole" in short and "NOT THE WHOLE LIST: 1-20 of 454 shown, 434 more." in short
        assert "new chat" in short and next_call not in short
        assert roomy.endswith(next_call)


class TestACursorOfAShortenedPage:
    @pytest.mark.asyncio
    async def test_keeps_the_turns_dates(self) -> None:
        turn = {"source_created_after_ms": 1_000, "source_created_before_ms": 2_000_000_000_000}
        tool, _ = _tool([_stored_row(i, 1) for i in range(_ROWS)], **{TURN_TIME_RANGE_STATE_KEY: turn})

        # The opened node is named beside its rows only when the turn's dates hold it: here they do.
        held = AsyncMock(return_value={"space-1"})
        with patch("app.agents.actions.knowledge_graph.knowledge_graph.ids_by_turn_dates", held), patch(
            "app.agents.actions.knowledge_graph.ops.scope.ids_by_turn_dates", held,
        ), result_batch(1, 32_000):
            _, first = await tool.navigate(node_id="space-1", limit=200)
            success, second = await tool.navigate(node_id="space-1", limit=200, cursor=_CURSOR.search(first).group(1))

        assert success, second
        assert int(re.search(r"Children (\d+)-", second).group(1)) == len(_ROW_ID.findall(first)) + 1

    def test_a_listing_that_offers_no_cursor_is_left_whole(self) -> None:
        view = _view([_node_row(i) for i in range(200)], 0, 200, 454)
        view.cursor_after = None
        tool, _ = _tool([], **{RESULT_CAP_STATE: 4_000})

        with result_batch(1, 200_000):
            assert _keep_rows_that_fit(tool.state, view, 1)

        assert len(view.rows) == 200


class TestPageTwoOfEverythingReadWithTheRowsBeforeIt:
    """On a store that reads the rows before a numbered page with the page (``kh_skip_rows``), the next cursor of a
    shortened page counts from the page, not from the rows passed over."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("skip_rows", [0, 1_000])
    @pytest.mark.parametrize("window", [32_000, 1_000_000])
    async def test_every_row_from_the_page_once(self, skip_rows: int, window: int) -> None:
        rows = [_stored_row(i, 1) for i in range(300)]
        tool, graph = _tool(rows)
        graph.kh_skip_rows = skip_rows
        graph.get_knowledge_hub_access_v3.return_value = {
            "grantee_ids": ["u"], "gated_app_ids": ["conn-jira"], "by_connector": {"conn-jira": ["g"]},
        }
        seen: list[str] = []
        cursor = None

        for _ in range(100):
            with result_batch(1, window):
                success, text = await tool.navigate(depth=2, page=2, limit=100, cursor=cursor)
            assert success, text
            seen += _ROW_ID.findall(text)
            follow = _CURSOR.search(text)
            if not follow:
                break
            cursor = follow.group(1)

        assert seen == [row["id"] for row in rows[100:]]


class TestTheToolIsToldWhatWillSurvive:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(("window", "history"), [(64_000, 24_000), (32_000, 9_000), (128_000, 58_000)])
    async def test_room_running_short_late_in_a_conversation_cuts_no_new_page(
        self, window: int, history: int,
    ) -> None:
        tool, _ = _tool([_stored_row(i, 1) for i in range(_ROWS)])
        budget = ContextBudget.for_model("m", context_window=window, reserved_prompt_tokens=window // 4)
        shape = shape_budget_reduction()
        question = UserMessage(content="word " * (history * 4 // 5))
        call = AssistantMessage(content="", tool_calls=[ToolCall(id="c", name="navigate", arguments={})])

        async def go_on() -> None:
            return None

        async def shaped(*messages: object) -> list:
            context = ModelCallContext(messages=[question, *messages], budget=budget)
            await shape(context, go_on)
            return context.messages

        fresh = await _walk(tool, window=window, batch=1, limit=100, count_pages=True)
        seen: list[str] = []
        cursor = None
        pages = 0
        while pages < _ROWS:
            pages += 1
            await shaped()
            with result_batch(1, window, call_tokens=count_message_tokens(call)):
                _, text = await tool.navigate(node_id="space-1", limit=100, cursor=cursor)
            assert (await shaped(call, ToolMessage(content=text, tool_call_id="c")))[-1].content == text
            seen += _ROW_ID.findall(text)
            follow = _CURSOR.search(text)
            if not follow:
                break
            cursor = follow.group(1)

        assert seen == [f"rec-{i:05d}" for i in range(_ROWS)]
        # The room did run short: these pages are shorter than a fresh conversation's.
        assert pages > len(fresh)

    def test_a_smaller_cap_left_by_a_refusal(self) -> None:
        with result_batch(1, 128_000, max_chars=16_000):
            assert running_result_cap(None) == 16_000


class _CapProbe(Tool):
    """Answers with the cap its own result will be cut at."""

    name = "cap"
    short_description = description = "Reads the cap"
    path = "/toolsets/test/cap"
    parameters: list[ToolParameter] = []

    async def execute(self, **kwargs: object) -> ToolOutput:
        return ToolOutput(success=True, data=f"cap={running_result_cap(None)}")


class TestTheLoopsSayWhatTheyWillCutAt:
    @pytest.mark.asyncio
    async def test_the_in_process_loop(self) -> None:
        transport = ScriptedTransport().add_tool_calls(
            [ToolCall(id=f"c{i}", name="cap", arguments={}) for i in range(2)]
        ).add_text("done")
        registry = ToolRegistry()
        registry.register_tool(_CapProbe())
        transports = TransportRegistry()
        transports.register("scripted", lambda: transport)
        agent = Agent(
            AgentSpec(
                name="caps", system_prompt="You help.", loop=ReActLoop(), max_turns=4,
                model=ModelSpec(provider="scripted", model="m", context_window=64_000),
            ),
            AgentRuntime(transport_registry=transports, tool_registry=registry),
        )

        await agent.run(Goal(description="go"))

        results = [m.content for m in transport.calls[-1]["messages"] if isinstance(m, ToolMessage)]
        assert results and all(f"cap={batch_result_cap(2, 64_000)}" in content for content in results)

        # With less room than that left, what the calling message takes comes out of it too.
        note_result_room(5_000)
        transport.add_tool_calls([ToolCall(id=f"d{i}", name="cap", arguments={}) for i in range(2)]).add_text("done")
        await agent.run(Goal(description="again"))

        messages = transport.calls[-1]["messages"]
        calling = next(m for m in reversed(messages) if isinstance(m, AssistantMessage) and m.tool_calls)
        fitting = fitting_result_cap(5_000, count_message_tokens(calling), 2, EMPTY_RESULT_TOKENS)
        assert fitting < batch_result_cap(2, 64_000)
        assert f"cap={fitting}" in messages[-1].content

    @pytest.mark.asyncio
    @pytest.mark.parametrize("compiled", [False, True])
    async def test_the_durable_loop(self, compiled: bool) -> None:
        world = World()
        said: list[int | None] = []

        async def cap(args: object, ctx: object) -> ToolExecution:
            said.append(running_result_cap(None))
            return ToolExecution(status="ok", content="read")

        world.tools.add("cap", cap, tags=[("category", "read")])
        world.admit()
        _, port = scripted(reply("Reading.", ("cap", {}), ("cap", {"n": 1})), reply("done"))
        # With the compiler its window; without it (the default) the shaper still cuts, by the run's model's.
        kernel = {"context": compiler(window_tokens=64_000)} if compiled else {"window_tokens": 64_000}

        done = await world.run(world.kernel(port, **kernel))

        assert done.status == "completed"
        assert said == [batch_result_cap(2, 64_000)] * 2

    @pytest.mark.asyncio
    async def test_the_durable_loop_after_the_provider_refused_a_request(self) -> None:
        world = World()
        said: list[int | None] = []

        async def big(args: object, ctx: object) -> ToolExecution:
            return ToolExecution(status="ok", content={"text": "x" * 40_000})

        async def cap(args: object, ctx: object) -> ToolExecution:
            said.append(running_result_cap(None))
            return ToolExecution(status="ok", content="read")

        world.tools.add("big", big, tags=[("category", "read")])
        world.tools.add("cap", cap, tags=[("category", "read")])
        world.admit()
        _, port = scripted(reply("Reading.", ("big", {})), reply("Again.", ("cap", {})), reply("done"))
        refusing = Window(port, limit=30_000)

        done = await world.run(world.kernel(refusing, context=compiler(window_tokens=128_000), sleep=_no_wait))

        assert done.status == "completed" and refusing.refused
        assert said[-1] is not None and said[-1] < batch_result_cap(1, 128_000)

    @pytest.mark.asyncio
    async def test_a_resumed_attempt_is_told_the_cap_a_refusal_left(self) -> None:
        # The attempt dies with the call journaled and not yet run: the next one runs it before it compiles any
        # request, so the cap a refusal left is only the journal's.
        world = World()
        said: list[int | None] = []

        async def big(args: object, ctx: object) -> ToolExecution:
            return ToolExecution(status="ok", content={"text": "x" * 40_000})

        async def cap(args: object, ctx: object) -> ToolExecution:
            said.append(running_result_cap(None))
            return ToolExecution(status="ok", content="read")

        world.tools.add("big", big, tags=[("category", "read")])
        world.tools.add("cap", cap, tags=[("category", "read")])
        world.admit(max_turns=6)
        _, port = scripted(reply("Reading.", ("big", {})), reply("Again.", ("cap", {})))
        roomy = compiler(window_tokens=128_000)

        with armed({"worker.model.after_response_commit": Arm(Raise(Crash), Nth(2))}):
            await world.crash(world.kernel(Window(port, limit=30_000), context=roomy, sleep=_no_wait))
        assert not said
        _, again = scripted(reply("done"))
        done = await world.run(world.kernel(Window(again, limit=30_000), context=roomy, sleep=_no_wait))

        journaled = [
            e.data["slots"][RESULT_CAP_SLOT]
            for e in world.events("loop.state_saved") if RESULT_CAP_SLOT in e.data["slots"]
        ]
        assert done.status == "completed" and journaled
        assert said == [journaled[-1]] and journaled[-1] < batch_result_cap(1, 128_000)

    @pytest.mark.asyncio
    async def test_the_calling_messages_own_tokens_come_out_of_the_room(self) -> None:
        async def told(said_before_calling: str) -> int:
            world = World()
            said: list[int] = []

            async def cap(args: object, ctx: object) -> ToolExecution:
                said.append(running_result_cap(None))
                return ToolExecution(status="ok", content="read")

            world.tools.add("cap", cap, tags=[("category", "read")])
            world.admit()
            _, port = scripted(reply(said_before_calling, ("cap", {})), reply("done"))
            note_result_room(12_000)
            done = await world.run(world.kernel(port, window_tokens=200_000))
            assert done.status == "completed"
            return said[0]

        short, long = await told("Reading."), await told("Reading. " * 2_000)

        assert long < short < batch_result_cap(1, 200_000)



# Sizes of real rows, names that make few of them fit (and a long cursor), and long links.
_LATE_CUT_ROWS = {
    "plain": [_stored_row(i, 1) for i in range(60)],
    "long names": [{**_stored_row(i, 1), "name": f"Ticket {i:05d} " + "long title " * 20} for i in range(60)],
    "names longer than a row": [{**_stored_row(i, 1), "name": f"Ticket {i:05d} " + "w" * 9_000} for i in range(60)],
    "long links": [{**_stored_row(i, 1), "webUrl": "https://example.com/" + "p" * 300} for i in range(60)],
}


@pytest.mark.parametrize("cited", [False, True], ids=["uncited", "cited"])
@pytest.mark.parametrize("made", [100_000, 6_000], ids=["listed whole", "listed short"])
@pytest.mark.parametrize("kind", list(_LATE_CUT_ROWS))
async def test_a_listing_cut_later_advises_only_a_call_that_works(kind: str, made: int, cited: bool) -> None:
    """A listing the loop cuts again, after it was sent, to any size: "make this same call again" is said only
    where that call then lists rows and says how to go on."""
    rows = _LATE_CUT_ROWS[kind]

    async def refs(_state: object, _graph: object, _org: str, facts: dict, **_: object) -> dict:
        return {rid: f"ref{index}" for index, rid in enumerate(facts, 1)} if cited else {}

    async def listed(cap: int) -> tuple[bool, str]:
        tool, _ = _tool(rows)
        tool.state[RESULT_CAP_STATE] = cap
        with patch("app.agents.actions.knowledge_graph.knowledge_graph.cite_listed_records", refs), \
                result_batch(1, 200_000):
            return await tool.navigate(node_id="space-1", limit=50)

    success, text = await listed(made)
    assert success
    advised = 0
    for limit in range(200, len(text), 17):
        cut = _cap(text, limit)
        assert len(cut) <= limit
        if "make this same navigate call again" not in cut:
            continue
        advised += 1
        success, again = await listed(limit)
        assert success and _ROW_ID.findall(again), (limit, again)
        assert _CURSOR.search(again) or len(_ROW_ID.findall(again)) >= len(_ROW_ID.findall(text)), limit
    # Said wherever a cut could be: the loop cuts no result of a known window below 4,000 characters.
    assert advised or len(text) <= BATCH_RESULT_FLOOR


def test_what_a_result_holds_besides_its_text_takes_its_room_too() -> None:
    assert fitting_result_cap(1_000, 100, 2, 50) == (900 // 2 - 50) * CHARS_PER_TOKEN


@pytest.mark.parametrize(
    ("turn", "asked", "note"),
    [
        ({}, {"created_after": "2020-01-01"}, "few/no results with this time range"),
        ({TURN_TIME_RANGE_STATE_KEY: {"source_created_after_ms": 1}}, {}, TURN_DATES_NOTE),
    ],
    ids=["the call's dates", "the turn's dates"],
)
async def test_a_page_shortened_to_fit_is_not_taken_for_a_sparse_one(turn: dict, asked: dict, note: str) -> None:
    tool, _ = _tool([_stored_row(i, 10) for i in range(30)], **turn)
    tool.state[RESULT_CAP_STATE] = 1_600

    held = AsyncMock(return_value={"space-1"})
    with patch("app.agents.actions.knowledge_graph.knowledge_graph.ids_by_turn_dates", held), patch(
        "app.agents.actions.knowledge_graph.ops.scope.ids_by_turn_dates", held,
    ), result_batch(1, 200_000):
        success, text = await tool.navigate(node_id="space-1", limit=10, **asked)

    assert success, text
    assert len(_ROW_ID.findall(text)) < 3 and _CURSOR.search(text)
    assert note not in text


def test_the_rows_counted_leave_room_for_the_cursor_they_will_get() -> None:
    """The last page has no cursor to measure; one is printed once rows are left out."""
    view = _view([_node_row(i) for i in range(50)], 0, 50, 50)
    view.cursor_after = lambda _row_id: "y" * 1_024
    for max_chars in range(1_600, 4_000, 97):
        count = rows_within(view, 2, max_chars)
        after = view.pagination.model_copy(update={"has_next": True, "next_cursor": "y" * 1_024})
        cut = view.model_copy(update={"rows": view.rows[:count], "pagination": after})

        assert count == 1 or len(render_navigation_view_with_ids(cut, 2)[0]) <= max_chars, max_chars


@pytest.mark.parametrize("cap", [7_500, 9_000, 12_000])
async def test_pages_fit_whatever_filter_the_listing_carries(cap: int) -> None:
    """The cursor holds the listing's own filters: over a hundred sources it is several thousand characters, more
    than the last page's rows left for it. What is printed for it takes no such room."""
    sources = [f"{i:04d}aaaa-bbbb-cccc-dddd-eeeeeeeeeeee" for i in range(100)]
    tool, graph = _tool([_stored_row(i, 1) for i in range(60)], filters={"apps": sources})
    graph.get_knowledge_hub_filter_options.return_value = {
        "apps": [{"id": source, "name": f"Jira {source}", "type": "JIRA"} for source in sources],
    }
    graph.get_knowledge_hub_access_context_v2.return_value = {"grantee_ids": ["uk1"], "gated_app_ids": sources}
    tool.state[RESULT_CAP_STATE] = cap
    seen: list[str] = []
    cursor = None
    while True:
        with result_batch(1, 200_000):
            success, text = await tool.navigate(node_id="space-1", limit=60, cursor=cursor)
        assert success, text
        assert len(text) <= cap and _cap(text, cap) == text
        seen += _ROW_ID.findall(text)
        follow = _CURSOR.search(text)
        if not follow:
            break
        cursor = follow.group(1)
        assert len(tool.state[PAGE_HANDLES_KEY].handles[cursor].cursor) > 4_000

    assert seen == [f"rec-{i:05d}" for i in range(60)]


async def test_a_related_item_there_was_no_room_for_is_neither_cited_nor_named() -> None:
    tool, graph = _tool([_stored_row(0, 1)])
    # A record is cited by its page's address, so without the installation's own address no row carries a Citation ID.
    tool.state["config_service"].get_config = AsyncMock(
        return_value={"scopedJwtSecret": "test-secret", "frontend": {"publicEndpoint": "https://app.example"}},
    )
    view = _view([_node_row(0)], 0, 50, 1, related=[_node_row(900 + i, name="n" * 80, url=300) for i in range(10)])
    view.cursor_after = lambda _row_id: "c" * 200
    asked = {row.id for row in (*view.rows, *view.related)}
    graph.get_records_by_record_ids = AsyncMock(side_effect=lambda ids, _org: [{"_key": i, "recordName": i} for i in ids])
    module = "app.agents.actions.knowledge_graph.knowledge_graph"
    tool.state[RESULT_CAP_STATE] = 1_500
    with patch(f"{module}.GraphNavigator.navigate", AsyncMock(return_value=view)), \
            patch(f"{module}.navigation_nameable_ids", AsyncMock(return_value=(None, asked, asked))), \
            patch(f"{module}.keep_row_summaries_inside_connection", AsyncMock()), \
            patch(f"{module}.keep_context_blocks_inside_connection", AsyncMock()), result_batch(1, 200_000):
        success, text = await tool.navigate(node_id="space-1", limit=50)

    assert success, text
    printed = set(re.findall(r"record_id=(rec-\d+)", text))
    assert "not shown here for lack of room" in text and printed < asked
    assert {record["id"] for record in tool.state["tool_records"]} == printed
    assert {i for i in tool.state[NAMED_STATE_KEY] if i.startswith("rec-")} == printed


def test_the_example_citation_id_is_one_the_answer_shows() -> None:
    view = _view([], 0, 50, 0, related=[_node_row(900 + i, name="n" * 80, url=300) for i in range(4)])
    cites = {row.id: f"ref{i}" for i, row in enumerate(view.related, 1)}

    text, _ = render_navigation_view_with_ids(view, 1, cite_refs=cites, max_chars=100)

    assert "4 related items not shown" in text and "ref1" not in text


def test_a_listing_quoted_in_the_opened_records_text_is_not_taken_for_its_children() -> None:
    quoted = "\n".join(["Children 1-9 of 9:", *(f"- [record/TICKET] q | record_id=quoted-{i}" for i in range(9))])
    view = _view([], 0, 50, 0, context_block=f"Record ID : cur-1\nName      : Epic\n{quoted}\n* Status: Blocked")
    view.current = NodeRef(id="cur-1", name="Epic", node_type="record", sub_type="EPIC", is_record=True)
    text, _ = render_navigation_view_with_ids(view, 1)

    cut = _cap(text, 400)

    assert len(text) > 400 and "(no children)" in text and "of this listing" not in cut


@pytest.mark.parametrize("limit", [500, 1_200, 3_000, 5_000])
async def test_a_listing_cut_for_the_last_answer_advises_no_call(limit: int) -> None:
    tool, _ = _tool([_stored_row(i, 1) for i in range(_ROWS)])
    _, text = await tool.navigate(node_id="space-1", limit=200)

    cut = cap_text(text, limit, NAVIGATE_TOOL_NAME, can_call=False)

    assert len(cut) <= limit and "navigate call again" not in cut and "for more" not in cut


async def test_a_listing_fitted_to_the_wrap_up_turn_advises_no_call() -> None:
    tool, _ = _tool([_stored_row(i, 1) for i in range(_ROWS)])
    _, text = await tool.navigate(node_id="space-1", limit=200)

    fitted, _ = fit_wrap_up(
        [_NAVIGATE_CALL, ToolMessage(content=text, tool_call_id="c")], input_index=None, history_tokens=3_000,
    )

    assert "are not shown" in fitted[-1].content and "navigate call again" not in fitted[-1].content


async def test_a_listing_without_cursors_is_said_to_need_a_smaller_limit() -> None:
    tool, _ = _tool([_stored_row(i, 1) for i in range(_ROWS)])
    _leave_cursors_unsigned(tool)
    _, text = await tool.navigate(node_id="space-1", limit=200)
    assert not _CURSOR.search(text) and NO_CURSOR_NOTE in text

    cut = _cap(text, 5_000)

    assert "list again from page 1 with a smaller limit" in cut and "same navigate call again" not in cut


async def test_the_shortest_page_without_cursors_is_not_told_to_take_a_smaller_limit() -> None:
    tool, _ = _tool([_stored_row(i, 1) for i in range(_ROWS)])
    _leave_cursors_unsigned(tool)
    _, text = await tool.navigate(node_id="space-1", limit=10)
    assert len(_ROW_ID.findall(text)) == 50 and NO_SHORTER_PAGE_NOTE in text and "smaller limit" not in text

    cut = _cap(text, 5_000)

    assert "are not shown" in cut and "narrower question" in cut
    assert "smaller limit" not in cut and "navigate call again" not in cut


@pytest.mark.parametrize("signed", [True, False], ids=["cursors", "no cursors"])
@pytest.mark.parametrize("room", [100, 60, -500])
async def test_no_room_left_is_not_taken_for_room_unknown(room: int, signed: bool) -> None:
    tool, _ = _tool([_stored_row(i, 1) for i in range(_ROWS)])
    if not signed:
        _leave_cursors_unsigned(tool)
    with result_batch(1, 32_000, call_tokens=100):
        assert running_result_cap(None) == batch_result_cap(1, 32_000)
        note_result_room(room)
        assert running_result_cap(None) == 0
        assert await tool.navigate(node_id="space-1", limit=100) == (False, NO_ROOM_NOTE)


async def test_the_next_call_of_a_deeper_listing_asks_for_the_same_depth() -> None:
    tool, _ = _tool([_stored_row(i, 1) for i in range(_ROWS)])
    with result_batch(1, 32_000):
        _, deep = await tool.navigate(node_id="space-1", depth=2, limit=100)
        _, children = await tool.navigate(node_id="space-1", limit=100)

    assert re.search(r'navigate\(node_id="space-1", limit=100, depth=2, cursor="[^"]+"\) for more', deep)
    assert re.search(r'cursor="[^"]+"\) for more', children)


def test_a_related_items_name_is_not_taken_for_the_next_call() -> None:
    view = _related_view(name="Plan (phase 2) for more")
    view.pagination = view.pagination.model_copy(update={"has_next": False, "next_cursor": None})
    text, _ = render_navigation_view_with_ids(view, 1)
    assert "(phase 2) for more" in text and "navigate(" in text
    rows_end = text.index("Related:")

    for limit in range(rows_end + 430, len(text), 40):
        said = _cap(text, limit).split("by budget_reduction]")[1]
        assert said == "\nEvery row above is whole; what followed them was left out to save room."


def test_whether_a_page_fits_counts_the_citation_ids_it_may_carry() -> None:
    # A row long enough that the shortest answer is the shortened one.
    view = _view([_node_row(0, url=600, summary=600)], 0, 50, 1)
    cites = {"rec-00000": "ref99999", "space-1": "ref99999"}
    plain = len(render_navigation_view_with_ids(view, 1, max_chars=1)[0])
    cited = len(render_navigation_view_with_ids(view, 1, cite_refs=cites, max_chars=1)[0])

    assert plain < cited
    assert listing_fits(view, 1, cited) and not listing_fits(view, 1, cited - 1)


def test_the_same_call_is_advised_only_with_room_for_all_a_new_answer_may_hold() -> None:
    """Room for this answer's lines around the rows, one row, another cursor, the Citation IDs and what the tool
    keeps free: one character less and the call is not advised."""
    head = ["Path: (root)", "Node: " + "h" * 500, "", "Children 1-9 of 9:"]
    rows = [f"- [record/TICKET] n | record_id=rec-{i:05d} | " + "s" * 2_000 for i in range(9)]
    after = ["", "Related:", "- [record/TICKET] " + "r" * 700, "", "Next: navigate(cursor=\"c\") for more"]
    text = "\n".join([*head, *rows, *after])
    room = len("\n".join([*head, rows[0], *after])) + _CURSOR_CHARS + _CITATION_CHARS + LISTING_RESERVE_CHARS

    assert "make this same navigate call again" in cap_text(text, room, NAVIGATE_TOOL_NAME)
    assert "new chat" in cap_text(text, room - 1, NAVIGATE_TOOL_NAME)
