"""The next page of a list is asked for with a short handle, never with the signed cursor of about a thousand characters: a
model gets one of those wrong, and the rest of the list is then out of its reach. The handle opens what its cursor opens, for
the person, the organization, the conversation and the list it was printed for, and a page that is not the whole list says so.

The listing service, its signed cursors and the navigator are the real ones, over a store that pages by keyset."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agents.actions.knowledge_graph.models import NodeRef
from app.agents.actions.knowledge_graph.ops import INVALID_CALL
from app.agents.actions.knowledge_graph.ops.page_handles import (
    PAGE_HANDLES_KEY,
    ListingPages,
)
from app.agents.actions.knowledge_graph.views import (
    NAVIGATE_TOOL_NAME,
    NOT_THE_WHOLE_LIST,
    PREPARING,
)
from app.connectors.sources.localKB.handlers.knowledge_hub_service import MAX_PAGE_WALK
from app.modules.retrieval.turn_filters import TURN_TIME_RANGE_STATE_KEY
from app.services.graph_db.interface.graph_db_provider import AccessCheck
from harness_core.context.results import cap_text, result_batch
from tests.support.hit_choice import choosing
from tests.unit.agents.actions.knowledge_graph.test_navigate_fits_the_model_window import (
    _tool,
)
from tests.unit.agents.actions.knowledge_graph.test_navigate_rows_complete import (
    _ROW_ID,
    _stored_row,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from app.agents.actions.knowledge_graph.knowledge_graph import KnowledgeGraph

_ROWS = 127
_CONVERSATION = "conversation-1"
_HANDLE = re.compile(r'cursor="([^"]+)"')
_START_AGAIN = "Start the list again now, with all filters of the call that printed that cursor: "
# A model's window whose cap for one result holds fewer rows than any page asks for.
_WINDOW = 32_000


def _rows(count: int = _ROWS) -> list[dict]:
    return [_stored_row(i, 1) for i in range(count)]


def _question(rows: list[dict] | None = None, **state: object) -> KnowledgeGraph:
    """The tool as a new question of the conversation has it, in this process or another: nothing kept from the last."""
    return _tool(_rows() if rows is None else rows, **{"conversation_id": _CONVERSATION, **state})[0]


async def _list(tool: KnowledgeGraph, *, window: int = _WINDOW, **arguments: object) -> str:
    text = await _ask(tool, window=window, **arguments)
    assert isinstance(text, str), text.error
    return text


async def _ask(tool: KnowledgeGraph, *, window: int = _WINDOW, **arguments: object) -> Any:  # noqa: ANN401 - text or a refused ToolOutput
    """The answer's text, or the refused call."""
    with result_batch(1, window):
        answer = await tool.navigate(**{"node_id": "space-1", "limit": 200, **arguments})
    return answer[1] if isinstance(answer, tuple) else answer


def _listed(text: str) -> list[int]:
    return [int(row.removeprefix("rec-")) for row in _ROW_ID.findall(text)]


def _handle(text: str) -> str:
    (printed,) = set(_HANDLE.findall(text))
    return printed


async def _first_page(rows: list[dict] | None = None, **state: object) -> tuple[str, int]:
    """A cut first page's handle and how many rows it showed."""
    text = await _list(_question(rows, **state))
    assert 0 < len(_listed(text)) < _ROWS
    return _handle(text), len(_listed(text))


class TestTheHandle:
    async def test_it_stands_for_the_cursor_after_the_last_row_shown(self) -> None:
        tool = _question()

        text = await _list(tool)

        shown, handle = len(_listed(text)), _handle(text)
        cursor = tool.state[PAGE_HANDLES_KEY].handles[handle].cursor
        assert re.fullmatch(rf"after{shown}-[0-9a-f]{{6}}", handle)
        assert len(cursor) > 500 and cursor not in text
        assert _listed(await _list(tool, cursor=handle))[0] == shown

    async def test_the_same_page_reads_the_same_every_time(self) -> None:
        """A run that repeats a call and gets the same answer back is stopped as a loop: a new handle each time would hide it."""
        tool = _question()

        assert await _list(tool) == await _list(tool) == await _list(_question())

    async def test_a_long_listing_filter_is_not_the_models_to_copy(self) -> None:
        sources = [f"{i:04d}aaaa-bbbb-cccc-dddd-eeeeeeeeeeee" for i in range(100)]
        tool = _question(filters={"apps": sources})
        graph = tool.state["graph_provider"]
        graph.get_knowledge_hub_filter_options.return_value = {
            "apps": [{"id": source, "name": f"Jira {source}", "type": "JIRA"} for source in sources],
        }
        graph.get_knowledge_hub_access_context_v2.return_value = {"grantee_ids": ["uk1"], "gated_app_ids": sources}

        handle = _handle(await _list(tool))

        assert len(handle) < 20 and len(tool.state[PAGE_HANDLES_KEY].handles[handle].cursor) > 4_000

    async def test_a_cursor_printed_whole_before_there_were_handles_still_opens_its_page(self) -> None:
        tool = _question()
        shown = len(_listed(text := await _list(tool)))
        signed = tool.state[PAGE_HANDLES_KEY].handles[_handle(text)].cursor

        assert _listed(await _list(_question(), cursor=signed))[0] == shown

    async def test_a_cursor_that_does_not_verify_is_answered_with_the_call_that_goes_on(self) -> None:
        tool = _question()
        handle = _handle(await _list(tool))
        signed = tool.state[PAGE_HANDLES_KEY].handles[handle].cursor

        same_run = await _list(tool, cursor=signed[:200] + signed[201:])
        later = await _list(_question(), cursor=signed[:200] + signed[201:])

        assert "does not verify" in same_run and "does not verify" in later and not _listed(same_run + later)
        assert f'Go on with {NAVIGATE_TOOL_NAME}(node_id="space-1", limit=200, cursor="{handle}")' in same_run
        assert f'{_START_AGAIN}{NAVIGATE_TOOL_NAME}(node_id="space-1", limit=200)' in later

    async def test_a_handle_whose_page_fails_is_not_the_way_on(self) -> None:
        tool = _question()
        handle = _handle(await _list(tool))
        tool.state["config_service"].get_config.return_value = {"scopedJwtSecret": "another-secret"}

        text = await _list(tool, cursor=handle)

        assert "does not verify" in text and handle not in text
        assert f'{_START_AGAIN}{NAVIGATE_TOOL_NAME}(node_id="space-1", limit=200)' in text


class TestALaterQuestionOrAnotherProcess:
    @pytest.mark.parametrize("skip_rows", [0, 1_000])
    async def test_on_a_store_that_reads_the_rows_before_a_page_with_it(self, skip_rows: int) -> None:
        rows = _rows(700)

        async def everything(tool: KnowledgeGraph, **arguments: object) -> str:
            graph = tool.state["graph_provider"]
            graph.kh_skip_rows = skip_rows
            graph.get_knowledge_hub_access_v3.return_value = {
                "grantee_ids": ["u"], "gated_app_ids": ["conn-jira"], "by_connector": {"conn-jira": ["g"]},
            }
            return await _list(tool, node_id=None, depth=2, **arguments)

        tool = _question(rows)
        text = await everything(tool, window=1_000_000)
        for _ in range(2):
            text = await everything(tool, cursor=_handle(text), window=1_000_000)
        handle = _handle(text)
        assert handle.startswith("after600-")

        assert _listed(await everything(_question(rows), cursor=handle))[0] == 600

    async def test_it_goes_on_after_the_last_row_shown(self) -> None:
        handle, shown = await _first_page()

        text = await _list(_question(), cursor=handle)

        assert _listed(text) == list(range(shown, shown + len(_listed(text))))
        assert f"Children {shown + 1}-" in text

    async def test_however_far_into_the_list(self) -> None:
        rows = _rows(700)
        tool = _question(rows)
        handles = [_handle(await _list(tool, window=1_000_000))]
        for _ in range(2):
            handles.append(_handle(await _list(tool, window=1_000_000, cursor=handles[-1])))
        assert NOT_THE_WHOLE_LIST not in await _list(tool, window=1_000_000, cursor=handles[-1])
        assert [handle.split("-")[0] for handle in handles] == ["after200", "after400", "after600"]

        for handle in handles:
            place = int(handle.split("-")[0].removeprefix("after"))
            assert _listed(await _list(_question(rows), window=1_000_000, cursor=handle))[0] == place

    @pytest.mark.parametrize("left_out", [5, 49], ids=["in the middle", "the last of the page"])
    async def test_a_row_left_out_of_the_page_keeps_its_place(self, left_out: int) -> None:
        """The listing's rows are checked once more for the reader before they are shown: a handle counts the listing's."""
        def question() -> KnowledgeGraph:
            tool = _question()
            tool.state["graph_provider"].check_access.side_effect = lambda _u, _o, node_ids=(), **_: AccessCheck(
                node_ids=frozenset(node_ids) - {f"rec-{left_out:05d}"},
                node_ids_in_scope=frozenset(node_ids) - {f"rec-{left_out:05d}"},
            )
            return tool

        text = await _list(question(), window=1_000_000, limit=50)
        assert _listed(text) == [row for row in range(50) if row != left_out]

        assert _handle(text).startswith("after50-")
        assert _listed(await _list(question(), window=1_000_000, limit=50, cursor=_handle(text)))[0] == 50

    async def test_a_change_further_on_is_simply_read(self) -> None:
        handle, shown = await _first_page()
        rows = _rows()
        del rows[shown + 3]

        assert _listed(await _list(_question(rows), cursor=handle))[:4] == [shown, shown + 1, shown + 2, shown + 4]

    @pytest.mark.parametrize("change", [
        "the row it named is gone", "a new row on top", "another row in its place", "one row above it for another",
    ])
    async def test_a_changed_list_is_started_again_not_answered_from_in_part(self, change: str) -> None:
        handle, shown = await _first_page()
        rows = _rows()
        if change == "the row it named is gone":
            del rows[shown - 1]
        elif change == "a new row on top":
            rows.insert(0, _stored_row(900, 1))
        elif change == "one row above it for another":
            # The row it names is where it was, and the new one would never be read.
            rows[3] = _stored_row(900, 1)
        else:
            rows[shown - 1], rows[shown] = rows[shown], rows[shown - 1]
        tool = _question(rows)

        refused = await _ask(tool, cursor=handle)

        assert not refused.success and refused.error_code == INVALID_CALL and refused.data is None
        assert "not the whole list, so do not answer from them" in refused.error
        # The exact call, and it works.
        call = f'{NAVIGATE_TOOL_NAME}(node_id="space-1", limit=200)'
        assert refused.error.endswith(f"{_START_AGAIN}{call}")
        assert _listed(await _list(tool, node_id="space-1", limit=200))[0] == (900 if change == "a new row on top" else 0)

    @pytest.mark.parametrize("page_two", ["by the cursor", "by its number", "in a question of its own"])
    async def test_a_change_far_above_it_is_noticed_however_the_page_was_reached(self, page_two: str) -> None:
        tool = _question()
        first = await _list(tool)
        if page_two == "by its number":
            text = await _list(tool, page=2)
        else:
            text = await _list(tool if page_two == "by the cursor" else _question(), cursor=_handle(first))
        handle, last = _handle(text), _listed(text)[-1]
        assert _listed(await _list(_question(), cursor=handle))[0] == last + 1

        rows = _rows()
        rows[3] = _stored_row(900, 1)

        assert "cannot go on" in (await _ask(_question(rows), cursor=handle)).error

    async def test_rows_that_only_changed_places_above_it_were_read(self) -> None:
        """The last changed first: a read row that changes moves up, and nothing is missed."""
        handle, shown = await _first_page()
        rows = _rows()
        rows.insert(0, rows.pop(shown - 5))

        assert _listed(await _list(_question(rows), cursor=handle))[0] == shown

    async def test_on_a_store_whose_pages_come_short(self) -> None:
        """A scan over rows the reader may not open stops at a bound: its page is short, and the list has not ended."""
        def question() -> KnowledgeGraph:
            tool = _question()
            graph = tool.state["graph_provider"]
            whole = graph.get_knowledge_hub_connector_page_v3.side_effect
            graph.get_knowledge_hub_connector_page_v3.side_effect = lambda *, limit, **asked: whole(limit=min(limit, 40), **asked)
            return tool

        tool = question()
        texts = [await _list(tool, window=1_000_000)]
        while NOT_THE_WHOLE_LIST in texts[-1]:
            texts.append(await _list(tool, window=1_000_000, cursor=_handle(texts[-1])))
        assert [len(_listed(text)) for text in texts] == [40, 40, 40, 7]

        for place, text in zip((40, 80, 120), texts, strict=False):
            assert _listed(await _list(question(), window=1_000_000, cursor=_handle(text)))[0] == place

    async def test_over_pages_without_a_row_but_not_without_end(self) -> None:
        def pages() -> ListingPages:
            return ListingPages({"conversation_id": _CONVERSATION}, "org-1", NAVIGATE_TOOL_NAME, [], {}, None)

        printed = pages()
        printed.resume(None, 1)
        handle = printed.after("signed", ["a", "b", "c"], "c", first=1)

        read = AsyncMock(side_effect=[(["a", "b"], str, "one"), ([], str, "two"), (["c", "d"], lambda row: f"after {row}", None)])
        assert await pages().reopen(handle, read) == "after c"
        assert [asked.args[0] for asked in read.await_args_list] == [None, "one", "two"]

        endless = AsyncMock(return_value=([], str, "again"))
        assert await pages().reopen(handle, endless) is None and endless.await_count == MAX_PAGE_WALK

    async def test_with_short_record_ids_the_printed_call_names_the_node_whole(self) -> None:
        """A short id is a label of one run: the next question does not know it."""
        def question() -> KnowledgeGraph:
            tool = _question()
            tool.state["enable_record_id_shortening"] = True
            return tool

        text = await _list(question())
        last = text.splitlines()[-1]
        assert "record_id=R" in text and 'navigate(node_id="space-1", ' in last

        node = re.search(r'node_id="([^"]+)"', last)[1]
        shown = text.count("record_id=R")
        assert f"Children {shown + 1}-" in await _list(question(), node_id=node, cursor=_handle(text))

    async def test_the_call_to_start_again_repeats_the_filters_of_this_one(self) -> None:
        refused = await _ask(
            _question(), cursor="after29-000000", depth=2, limit=50, node_types=["record"], created_after="2026-01-01",
        )

        assert refused.error.endswith(
            f'{_START_AGAIN}{NAVIGATE_TOOL_NAME}'
            '(node_id="space-1", depth=2, node_types=["record"], created_after="2026-01-01")'
        )

    @pytest.mark.parametrize("asker", [
        {"conversation_id": "conversation-2"}, {"user_id": "user-2"}, {"org_id": "org-2"},
        {"user_info": {"userId": "user-2"}}, {"knowledge_user_id": "agent-1"}, {"conversation_id": None},
    ], ids=["conversation", "person", "organization", "person asking an agent", "agent asked", "no conversation"])
    async def test_a_handle_of_someone_or_somewhere_else_is_refused(self, asker: dict) -> None:
        handle, shown = await _first_page()
        # The control: the same question of the one it was printed for goes on.
        assert _listed(await _list(_question(), cursor=handle))[0] == shown

        refused = await _ask(_question(**asker), cursor=handle)

        assert not refused.success and "cannot go on" in refused.error

    async def test_without_a_conversation_a_handle_holds_for_its_own_run_alone(self) -> None:
        """Two calls that name no conversation cannot be told to be of the same one."""
        tool = _question(conversation_id=None)
        handle = _handle(text := await _list(tool))

        assert _listed(await _list(tool, cursor=handle))[0] == len(_listed(text))
        assert not (await _ask(_question(conversation_id=None), cursor=handle)).success

    @pytest.mark.parametrize("asked", [
        {"node_id": "space-2"}, {"depth": 2}, {"node_types": ["record"]}, {"created_after": "2020-01-01"},
    ], ids=lambda asked: next(iter(asked)))
    async def test_a_handle_of_another_list_is_refused(self, asked: dict) -> None:
        handle, _ = await _first_page()

        refused = await _ask(_question(), cursor=handle, **asked)

        assert not refused.success and "cannot go on" in refused.error

    async def test_a_handle_of_a_turn_held_to_other_dates_is_refused(self) -> None:
        dates = {"source_created_after_ms": 1_000, "source_created_before_ms": 2_000_000_000_000}
        held = AsyncMock(return_value={"space-1"})
        with patch("app.agents.actions.knowledge_graph.knowledge_graph.ids_by_turn_dates", held), patch(
            "app.agents.actions.knowledge_graph.ops.scope.ids_by_turn_dates", held,
        ):
            handle, shown = await _first_page(**{TURN_TIME_RANGE_STATE_KEY: dates})
            again = await _list(_question(**{TURN_TIME_RANGE_STATE_KEY: dates}), cursor=handle)
            narrower = await _ask(_question(**{TURN_TIME_RANGE_STATE_KEY: {**dates, "source_created_after_ms": 2_000}}), cursor=handle)
        undated = await _ask(_question(), cursor=handle)

        assert _listed(again)[0] == shown
        assert not narrower.success and not undated.success

    @pytest.mark.parametrize("invented", [
        "after29-000000", "after0-7f3a2c", "after1234567-7f3a2c", "next-7f3a2c", "after51-100-7f3a2c", "after100-51-7f3a2c", "after0-51-7f3a2c",
    ])
    async def test_an_invented_handle_is_refused(self, invented: str) -> None:
        refused = await _ask(_question(), cursor=invented)

        assert not refused.success and f'cursor="{invented}"' in refused.error

    async def test_a_store_that_cannot_answer_is_not_taken_for_a_changed_list(self) -> None:
        handle, _ = await _first_page()
        tool = _question()
        tool.state["graph_provider"].get_knowledge_hub_connector_page_v3.side_effect = RuntimeError("down")

        text = await _list(tool, cursor=handle)

        assert text.startswith("Listing failed") and "cannot go on" not in text


_COUNTED = (
    "(Page 2 is counted as if every page before it had shown as many rows as this call's limit. If one showed fewer, rows may be "
    "missing in between: go on with the cursor printed with that one instead.)"
)


class TestAPageAskedForByItsNumberInAQuestionOfItsOwn:
    """The rows above it were not read in that question: its cursor is held to the rows that were, and the page after it
    says so."""

    @pytest.mark.parametrize("size", [264, _ROWS], ids=["with rows left out", "with nothing on it"])
    async def test_says_how_it_was_counted_and_what_to_do_then(self, size: int) -> None:
        """A first page may have shown fewer rows than its limit, and nothing else tells that rows are missing."""
        rows = _rows(size)
        first = await _list(_question(rows))

        text = await self._page(rows, limit=200, page=2)

        assert _listed(text) == list(range(200, size)) and text.splitlines()[0] == _COUNTED
        assert _listed(await self._page(rows, limit=200, cursor=_handle(first))) == list(range(len(_listed(first)), min(size, 257)))

    async def _page(self, rows: list[dict] | None = None, **asked: object) -> str:
        return await _list(_question(rows), window=1_000_000, **{"limit": 50, **asked})

    async def test_names_the_rows_it_is_held_to_and_the_next_page_says_which_were_not_checked(self) -> None:
        handle = _handle(await self._page(page=2))
        assert re.fullmatch(r"after51-100-[0-9a-f]{6}", handle)

        text = await self._page(cursor=handle)

        assert _listed(text) == list(range(100, _ROWS)) and "Children 101-127 of 127:" in text
        call = f'{NAVIGATE_TOOL_NAME}(node_id="space-1")'
        assert text.splitlines()[0] == (
            f"(Only rows 51-100 were checked for changes, not rows 1-50. If the answer needs those too, start the list again: {call}.)"
        )

    async def test_says_so_again_for_the_page_before_it(self) -> None:
        tool = _question(_rows(300))
        for page in (3, 2):
            assert "is counted as if every page before it" in await _list(tool, window=1_000_000, limit=50, page=page)
        # The page after one that was shown is known.
        assert (text := await _list(tool, window=1_000_000, limit=50, page=3)).startswith("\nChildren 101-150 of 300:"), text

    @pytest.mark.parametrize("page", [3, 9], ids=["the last page", "a page past the end"])
    async def test_does_not_tell_where_the_list_ends_in_another_limit(self, page: int) -> None:
        """Rows 101 to 127 are its page 3. Page 4 has rows in a shorter limit, and nobody has seen those before them."""
        tool = _question()
        assert "for more" not in await _list(tool, window=1_000_000, limit=60, page=page)
        after = await _list(tool, window=1_000_000, limit=60, page=page + 1)
        assert after == "There is no page 4: the list ended on an earlier page." if page == 3 else "nothing on page 10" in after

        refused = await _ask(tool, window=1_000_000, limit=100, page=page + 1)

        assert not refused.success and "is not known yet" in refused.error
        assert refused.error.endswith(f'{_START_AGAIN}{NAVIGATE_TOOL_NAME}(node_id="space-1", limit=100)')

    async def test_a_page_keeps_its_number_where_its_cursor_was_printed_without_one_before(self) -> None:
        tool, first = _question(), await _list(_question(), window=1_000_000, limit=50)
        went_on = await _list(tool, window=1_000_000, limit=50, cursor=_handle(first))
        _, second = [await _list(tool, window=1_000_000, limit=50, page=page) for page in (1, 2)]
        assert _handle(second) == _handle(went_on)

        assert _listed(await _list(tool, window=1_000_000, limit=50, cursor=_handle(second))) == list(range(100, _ROWS))

        assert await _list(tool, window=1_000_000, limit=50, page=4) == "There is no page 4: the list ended on an earlier page."

    async def test_does_not_tell_it_by_pages_shown_before_the_list_was_started_again(self) -> None:
        """Rows 181 to 200 were never shown: pages 1 to 3 were of the shorter limit."""
        tool = _question(_rows(300))
        for limit, page in ((60, 1), (60, 2), (60, 3), (100, 1), (100, 3)):
            text = await _list(tool, window=1_000_000, limit=limit, page=page)
        assert "Children 201-300 of 300:" in text

        assert "is not known yet" in (await _ask(tool, window=1_000_000, limit=60, page=5)).error

    async def test_does_not_tell_it_in_pages_of_two_limits_either(self) -> None:
        tool = _question(_rows(210))
        assert "for more" in await _list(tool, window=1_000_000, limit=100, page=2)
        assert _listed(await _list(tool, window=1_000_000, limit=60, page=3)) == list(range(200, 210))

        assert "is not known yet" in (await _ask(tool, window=1_000_000, limit=60, page=4)).error

    @pytest.mark.parametrize("changed", [50, 55, 99], ids=["its first row", "one within it", "its last row"])
    async def test_a_changed_row_of_it_is_noticed(self, changed: int) -> None:
        handle, rows = _handle(await self._page(page=2)), _rows()
        rows[changed] = _stored_row(900, 1)

        refused = await _ask(_question(rows), limit=50, cursor=handle)

        assert not refused.success and "cannot go on" in refused.error

    @pytest.mark.parametrize("change", ["another in its place", "one more", "one fewer"])
    async def test_a_change_above_it_is_noticed_where_it_moves_the_page_and_else_said_to_be_unchecked(self, change: str) -> None:
        handle, rows = _handle(await self._page(page=2)), _rows()
        rows[3:3 if change == "one more" else 4] = [] if change == "one fewer" else [_stored_row(900, 1)]

        answer = await _ask(_question(rows), window=1_000_000, limit=50, cursor=handle)

        if change == "another in its place":
            assert _listed(answer)[0] == 100 and "not rows 1-50" in answer.splitlines()[0]
        else:
            assert not answer.success and "cannot go on" in answer.error

    async def test_rows_that_only_changed_places_within_it_were_read(self) -> None:
        handle, rows = _handle(await self._page(page=2)), _rows()
        rows.insert(60, rows.pop(80))

        assert _listed(await self._page(rows, cursor=handle))[0] == 100

    @pytest.mark.parametrize("asked_in", ["one run", "questions of their own"])
    async def test_the_pages_after_it_never_claim_the_rows_above(self, asked_in: str) -> None:
        rows, tool = _rows(300), _question(_rows(300))
        text = await _list(tool, window=1_000_000, limit=50, page=2)
        for last in (150, 200):
            tool = tool if asked_in == "one run" else _question(rows)
            text = await _list(tool, window=1_000_000, limit=50, cursor=_handle(text))
            assert re.fullmatch(rf"after51-{last}-[0-9a-f]{{6}}", _handle(text))
        assert "not rows 1-50" in (await self._page(rows, cursor=_handle(text))).splitlines()[0]
        rows[55] = _stored_row(900, 1)

        assert not (await _ask(_question(rows), limit=50, cursor=_handle(text))).success

    async def test_a_list_read_from_its_start_says_no_such_thing(self) -> None:
        rows, tool = _rows(300), _question(_rows(300))
        texts = [await _list(tool, window=1_000_000, limit=50, page=page) for page in (1, 2, 3)]
        assert [_handle(text).split("-")[0] for text in texts] == ["after50", "after100", "after150"]

        for text in texts:
            later = await self._page(rows, cursor=_handle(text))
            assert not any(said in text + later for said in ("checked for changes", "is counted as if"))


_OF_SOMEONE = {"filters": {"people": [{"roles": ["author"], "ids": ["p1"]}]}}


@pytest.fixture
def written(monkeypatch: pytest.MonkeyPatch) -> Callable[[Callable[[int], bool]], None]:
    """Says which rows the turn's people wrote: every third, until told otherwise."""
    def by(wrote: Callable[[int], bool]) -> None:
        async def held(_state: object, _graph: object, _org: str, ids: Iterable[str]) -> set[str]:
            return {i for i in ids if not i.startswith("rec-") or wrote(int(i.removeprefix("rec-")))}

        for module in ("knowledge_graph", "ops.turn_people"):
            monkeypatch.setattr(f"app.agents.actions.knowledge_graph.{module}.ids_by_turn_people", held)

    by(lambda row: row % 3 == 0)
    return by


class TestATurnFilteredByPeople:
    """The filter is applied to the page the listing read, so the listing's numbers count rows outside it."""

    async def test_a_later_question_goes_on(self, written: object) -> None:
        text = await _list(_question(**_OF_SOMEONE), window=1_000_000, limit=50)
        seen, handles = _listed(text), []
        while NOT_THE_WHOLE_LIST in text:
            handles.append(_handle(text))
            text = await _list(_question(**_OF_SOMEONE), window=1_000_000, limit=50, cursor=handles[-1])
            seen += _listed(text)

        assert seen == list(range(0, _ROWS, 3))
        # No number that a reader could take for a count of what they were shown.
        assert len(handles) == 2 and all(re.fullmatch(r"next-[0-9a-f]{10}", handle) for handle in handles)

    async def test_not_without_the_filter_nor_in_a_changed_list(self, written: object) -> None:
        handle = _handle(await _list(_question(**_OF_SOMEONE), window=1_000_000, limit=50))
        rows = _rows()
        rows[1] = _stored_row(900, 1)

        assert not (await _ask(_question(), cursor=handle)).success
        assert not (await _ask(_question(rows, **_OF_SOMEONE), cursor=handle)).success

    async def test_a_page_asked_for_by_its_number_is_started_again_in_a_later_question(self, written: object) -> None:
        """What was not checked could only be said in numbers that the reader is not shown."""
        text = await _list(tool := _question(**_OF_SOMEONE), window=1_000_000, limit=50, page=2)
        assert _listed(text) == list(range(51, 100, 3)) and re.fullmatch(r"next-[0-9a-f]{6}", handle := _handle(text))
        assert _listed(await _list(tool, window=1_000_000, limit=50, cursor=handle)) == list(range(102, _ROWS, 3))

        refused = await _ask(_question(**_OF_SOMEONE), limit=50, cursor=handle)

        assert not refused.success and refused.error.endswith(f'{_START_AGAIN}{NAVIGATE_TOOL_NAME}(node_id="space-1")')

    async def test_the_file_listing_goes_on_as_well(self, written: object) -> None:
        _, first = await _list_files(_files(**_OF_SOMEONE))
        _, second = await _list_files(_files(**_OF_SOMEONE), cursor=_handle(first))

        assert _files_listed(first) == list(range(0, 50, 3)) and _files_listed(second) == list(range(51, 100, 3))
        assert all(re.fullmatch(r"next-[0-9a-f]{10}", _handle(text)) for text in (first, second))

    @pytest.mark.parametrize(("page", "wrote_until"), [(3, _ROWS), (2, 50)], ids=["past the end", "the last, none of theirs"])
    async def test_an_empty_last_page_counts_nothing_the_filter_leaves_out(
        self, written: Callable[[Callable[[int], bool]], None], page: int, wrote_until: int,
    ) -> None:
        written(lambda row: row < wrote_until)

        text = await _list(_question(**_OF_SOMEONE), window=1_000_000, limit=100, page=page)

        assert not _listed(text) and "(no matching children on this page, and no page after it. Call navigate(" in text
        assert "page=1) for the first page)" in text
        assert str(_ROWS) not in text and "after row" not in text

    async def test_a_node_with_none_of_theirs_is_not_said_to_have_no_children(
        self, written: Callable[[Callable[[int], bool]], None],
    ) -> None:
        written(lambda _row: False)

        text = await _list(_question(_rows(30), **_OF_SOMEONE), limit=50)

        assert "(no matching children)" in text and "(no children)" not in text


class TestEveryPageIsReadAsTheReader:
    @pytest.mark.parametrize("lost_between", ["two pages of a run", "two questions"])
    async def test_a_row_the_reader_may_no_longer_open_is_not_on_the_next_page(self, lost_between: str) -> None:
        tool = _question()
        shown = len(_listed(text := await _list(tool)))
        asked = _question() if lost_between == "two questions" else tool
        lost = f"rec-{shown + 1:05d}"
        asked.state["graph_provider"].check_access.side_effect = lambda _u, _o, node_ids=(), **_: AccessCheck(
            node_ids=frozenset(node_ids) - {lost}, node_ids_in_scope=frozenset(node_ids) - {lost},
        )

        page = await _list(asked, cursor=_handle(text))

        assert _listed(page)[:2] == [shown, shown + 2] and lost not in page

    async def test_a_node_the_reader_may_no_longer_open_opens_no_page(self) -> None:
        tool = _question()
        handle = _handle(await _list(tool))
        tool.state["graph_provider"].get_knowledge_hub_node_access.return_value = None

        assert not _listed(str(await _ask(tool, cursor=handle)))


class TestPageNumbersCountWhatWasShown:
    async def test_page_two_starts_after_the_last_row_of_page_one(self) -> None:
        tool = _question()
        shown = len(_listed(await _list(tool)))

        text = await _list(tool, page=2)

        assert _listed(text)[0] == shown and f"Children {shown + 1}-" in text

    async def test_the_numbers_alone_read_the_list_once_and_end_with_it(self) -> None:
        tool = _question()
        pages = [_listed(await _list(tool, page=page)) for page in range(1, 4)]
        assert [row for page in pages for row in page] == list(range(_ROWS)) and all(pages)

        for limit in (200, 60):
            # Counted in its own limit, a page of the shorter one would show rows again.
            assert await _list(tool, page=4, limit=limit) == "There is no page 4: the list ended on an earlier page."

    async def test_a_page_after_one_not_read_yet_is_answered_with_the_call_that_goes_on(self) -> None:
        tool = _question()
        handle = _handle(await _list(tool))
        reads = tool.state["graph_provider"].get_knowledge_hub_connector_page_v3.await_count

        refused = await _ask(tool, page=3)

        assert not refused.success
        assert refused.error.endswith(f'Go on with {NAVIGATE_TOOL_NAME}(node_id="space-1", limit=200, cursor="{handle}")')
        assert tool.state["graph_provider"].get_knowledge_hub_connector_page_v3.await_count == reads

    async def test_a_page_shown_again_shorter_moves_the_pages_after_it(self) -> None:
        tool = _question()
        shown = len(_listed(await _list(tool)))
        assert _listed(await _list(tool, page=2)) and _listed(await _list(tool, page=3))

        shorter = len(_listed(await _list(tool, window=20_000)))

        assert shorter < shown
        # Page 3 began where page 2 ended before page 1 was shown again.
        assert not (await _ask(tool, page=3)).success
        assert _listed(await _list(tool, page=2))[0] == shorter

    async def test_pages_that_were_not_cut_are_counted_in_limits(self) -> None:
        tool = _question()
        assert len(_listed(await _list(tool, window=1_000_000, limit=50))) == 50

        # The control: with nothing cut, a page asked for ahead of the one before it is where it always was.
        assert _listed(await _list(tool, window=1_000_000, limit=50, page=3))[0] == 100

    async def test_another_limit_skips_nothing(self) -> None:
        tool = _question()
        await _list(tool, window=1_000_000, limit=50)

        assert _listed(await _list(tool, window=1_000_000, limit=200, page=2))[0] == 50

    async def test_pages_of_more_than_one_limit_are_counted_by_nobody(self) -> None:
        tool = _question(_rows(700))
        await _list(tool, window=1_000_000, limit=60)
        ahead = await _ask(tool, window=1_000_000, limit=100, page=3)
        handle = _handle(await _list(tool, window=1_000_000, limit=100, page=2))

        for refused in (ahead, await _ask(tool, window=1_000_000, limit=100, page=5)):
            assert not refused.success and "is not known yet: a page starts where the one before it ended." in refused.error
        assert refused.error.endswith(f'Go on with {NAVIGATE_TOOL_NAME}(node_id="space-1", limit=100, cursor="{handle}")')

    async def test_a_limit_of_a_call_that_showed_nothing_is_no_other_limit(self) -> None:
        tool = _question(_rows(700))
        assert not (await _ask(tool, limit=200, cursor="after29-000000")).success

        assert _listed(await _list(tool, window=1_000_000, limit=100, page=3))[0] == 200


class TestAnEmptyPageOfAListWithRows:
    async def test_a_page_past_the_end_says_where_it_would_start(self) -> None:
        text = await _list(_question(), page=2)

        assert "(no children)" not in text
        assert "nothing on page 2: with limit=200 it starts after row 200 of this list, and it has 127 children" in text
        assert 'Call navigate(node_id="space-1", limit=200, page=1) for the first page' in text

    async def test_a_node_without_children_says_so(self) -> None:
        text = await _list(_question([]))

        assert "(no children)" in text and NOT_THE_WHOLE_LIST not in text

    async def test_a_source_that_is_still_being_prepared_has_not_ended(self) -> None:
        answer = MagicMock(success=True, items=[], error=None, breadcrumbs=[], typed_records={}, preparing=True)
        answer.pagination = MagicMock(
            page=1, startIndex=0, limit=200, totalItems=0, totalCapped=False, hasNext=False, hasPrev=False, nextCursor=None,
        )
        tool = _question()
        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes", AsyncMock(return_value=answer),
        ) as get_nodes:
            first, second = [await _list(tool, page=page) for page in (1, 2)]

        assert PREPARING in first and PREPARING in second and get_nodes.await_count == 2

    async def test_a_page_whose_scan_found_nothing_yet_leads_on_with_a_handle_of_its_own(self) -> None:
        """A long scan over rows the reader may not open stops at a bound: such a page has no row, and more may follow."""
        def page(cursor: str | None) -> MagicMock:
            answer = MagicMock(success=True, items=[], error=None, breadcrumbs=[], typed_records={}, preparing=False)
            answer.pagination = MagicMock(
                page=1, startIndex=0, limit=200, totalItems=0, totalCapped=False, hasNext=True, hasPrev=False,
                nextCursor=f"{cursor or 'c'}+",
            )
            answer.filters.applied = MagicMock(connectorIds=["conn-jira", "conn-confluence"])
            return answer

        tool = _question()
        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            AsyncMock(side_effect=lambda cursor=None, **_: page(cursor)),
        ) as get_nodes:
            first = await _list(tool)
            second = await _list(tool, cursor=_handle(first))
            await _list(tool, cursor=_handle(second))

        assert "(no children)" not in first and f"{NOT_THE_WHOLE_LIST}more rows follow." in first
        # The same handle and the same answer again and again would be stopped as a loop.
        assert _handle(first) != _handle(second)
        assert [call.kwargs["cursor"] for call in get_nodes.await_args_list] == [None, "c+", "c++"]


class TestThePageSaysItIsNotTheWholeList:
    async def test_on_its_last_line_with_the_numbers_and_the_call(self) -> None:
        text = await _list(tool := _question())
        shown = len(_listed(text))

        last = text.splitlines()[-1]
        assert last.startswith(f"{NOT_THE_WHOLE_LIST}1-{shown} of {_ROWS} shown, {_ROWS - shown} more. ")
        assert f'navigate(node_id="space-1", limit=200, cursor="{_handle(text)}") for more' in last

        second = (await _list(tool, page=2)).splitlines()[-1]
        assert second.startswith(f"{NOT_THE_WHOLE_LIST}{shown + 1}-")

    async def test_the_last_page_does_not(self) -> None:
        text = await _list(_question(), window=1_000_000)

        assert len(_listed(text)) == _ROWS and NOT_THE_WHOLE_LIST not in text and "for more" not in text

    async def test_where_others_read_the_answer_it_tells_no_number_of_the_rest(self, monkeypatch: pytest.MonkeyPatch) -> None:
        choosing(monkeypatch)()

        text = await _list(_question())

        assert text.splitlines()[-1].startswith(f"{NOT_THE_WHOLE_LIST}1-{len(_listed(text))} shown, more follow. ")
        assert str(_ROWS) not in text

    @pytest.mark.parametrize("limit", [900, 1_500, 3_000, 6_000])
    @pytest.mark.parametrize("can_call", [True, False], ids=["in the run", "for the last answer"])
    async def test_a_page_cut_again_on_its_way_still_does(self, limit: int, can_call: bool) -> None:
        text = await _list(_question())
        assert len(text) > limit

        cut = cap_text(text, limit, NAVIGATE_TOOL_NAME, can_call=can_call)

        kept = len(_listed(cut))
        assert 0 < kept < len(_listed(text)) and len(cut) <= limit
        assert f"{NOT_THE_WHOLE_LIST}1-{kept} of {_ROWS} shown, {_ROWS - kept} more." in cut
        # The printed cursor goes on after rows this cut left out.
        assert "cursor=" not in cut

    async def test_a_cut_that_leaves_every_row_leaves_the_line_and_its_call(self) -> None:
        text = await _list(_question())
        line = text.splitlines()[-1]
        # What the loop may drop is what stands between the rows and the line.
        padded = text.replace("\nNext: ", f"\nNext: {'x' * 3_000} ")

        cut = cap_text(padded, len(text) + 300, NAVIGATE_TOOL_NAME)
        assert _listed(cut) == _listed(text) and cut.splitlines()[-1] == line
        final = cap_text(padded, len(text) + 300, NAVIGATE_TOOL_NAME, can_call=False)
        assert _listed(final) == _listed(text) and line.split(" To count")[0] in final and "cursor=" not in final


def test_the_view_the_api_answers_with_has_no_new_field() -> None:
    from app.agents.actions.knowledge_graph.models import NavigationView

    view = NavigationView(
        current=NodeRef(id="n", name="n", node_type="recordGroup", sub_type=None, is_record=False), breadcrumbs=[], rows=[],
        related=[], pagination=None, web_url=None, indexing_status=None, connector=None, list_arguments="limit=200",
        said_first="(Page 2 of the list opened with depth=2.)",
    )

    assert not {"list_arguments", "said_first"} & (view.model_dump().keys() | json.loads(view.model_dump_json()).keys())


_LIST_FILES = "knowledgegraph__list_files"


def _files(rows: list[dict] | None = None, **state: object) -> KnowledgeGraph:
    tool = _question(rows, **state)
    tool.state["graph_provider"].kh_skip_rows = 0
    tool.state["graph_provider"].get_knowledge_hub_access_v3.return_value = {
        "grantee_ids": ["uk1"], "gated_app_ids": ["conn-jira"], "by_connector": {"conn-jira": ["g"]},
    }
    return tool


async def _list_files(tool: KnowledgeGraph, **arguments: object) -> tuple[bool, str]:
    return await tool.list_files(**{"source_ids": ["conn-jira"], "limit": 50, **arguments})


def _files_listed(text: str) -> list[int]:
    return [int(row) for row in re.findall(r"record_id=rec-(\d+)", text)]


class TestListFiles:
    async def test_its_handles_read_the_list_once(self) -> None:
        tool = _files()
        ok, text = await _list_files(tool)
        assert ok, text
        seen = _files_listed(text)
        for shown in (50, 100):
            assert re.fullmatch(rf"after{shown}-[0-9a-f]{{6}}", _handle(text))
            _, text = await _list_files(tool, cursor=_handle(text))
            seen += _files_listed(text)

        assert NOT_THE_WHOLE_LIST not in text and seen == list(range(_ROWS))

    async def test_a_page_with_more_says_so_on_its_last_line_whatever_is_cut_before_it(self) -> None:
        _, text = await _list_files(_files())

        line = text.splitlines()[-1]
        assert line.startswith(f"{NOT_THE_WHOLE_LIST}1-50 of {_ROWS} shown, 77 more. ") and f'cursor="{_handle(text)}"' in line
        # Its own results are cut at both ends: the end stays.
        assert cap_text(text, 2_000, _LIST_FILES).splitlines()[-1] == line

    async def test_a_later_question_goes_on(self) -> None:
        handle = _handle((await _list_files(_files()))[1])

        assert _files_listed((await _list_files(_files(), cursor=handle))[1])[0] == 50

    @pytest.mark.parametrize("other", [
        {"conversation_id": "conversation-2"}, {"user_id": "user-2"}, {"org_id": "org-2"},
    ], ids=lambda other: next(iter(other)))
    async def test_a_handle_of_someone_or_somewhere_else_is_refused(self, other: dict) -> None:
        handle = _handle((await _list_files(_files()))[1])

        ok, text = await _list_files(_files(**other), cursor=handle)

        assert not ok and "cannot go on" in text and not _files_listed(text)

    async def test_a_changed_list_is_started_again_with_the_same_arguments(self) -> None:
        handle = _handle((await _list_files(_files(), node_types=["record"]))[1])
        rows = _rows()
        del rows[49]

        ok, text = await _list_files(_files(rows), node_types=["record"], cursor=handle)

        assert not ok and text.endswith(
            f'{_START_AGAIN}{_LIST_FILES}(source_ids=["conn-jira"], node_types=["record"], limit=50)'
        )

    async def test_a_page_asked_for_by_its_number_in_a_question_of_its_own_is_held_to_its_rows(self) -> None:
        _, second = await _list_files(_files(), page=2)
        assert second.splitlines()[0] == _COUNTED and re.fullmatch(r"after51-100-[0-9a-f]{6}", handle := _handle(second))

        rows = _rows()
        rows[3] = _stored_row(900, 1)
        _, text = await _list_files(_files(rows), cursor=handle)
        assert _files_listed(text)[0] == 100 and text.splitlines()[0] == (
            "(Only rows 51-100 were checked for changes, not rows 1-50. If the answer needs those too, start the list again: "
            f'{_LIST_FILES}(source_ids=["conn-jira"], limit=50).)'
        )
        rows[55] = _stored_row(901, 1)
        ok, text = await _list_files(_files(rows), cursor=handle)
        assert not ok and "cannot go on" in text

    async def test_a_page_past_the_end_is_not_an_empty_list(self) -> None:
        _, text = await _list_files(_files(), page=9)

        assert "No items found" not in text and "ended on an earlier page" in text

    async def test_a_list_that_ended_shows_no_row_again_on_a_page_of_another_limit(self) -> None:
        tool = _files(_rows(45))
        assert _files_listed((await _list_files(tool, limit=50))[1]) == list(range(45))

        assert await _list_files(tool, limit=30, page=2) == (True, "There is no page 2: the list ended on an earlier page.")
