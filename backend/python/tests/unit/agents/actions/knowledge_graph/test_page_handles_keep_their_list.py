"""A handle goes on with the list it was printed for, filters included. The knowledge hub's own cursor carries them; a
handle is six characters, so the run keeps its list, and every printed call names it for a later question.

The worst case is built on purpose: a filtered list that is the first part of the whole one, as "modified since" is with
the newest first. The row a handle names then stands at the same place in both, and only the filters tell them apart."""

from __future__ import annotations

import ast
import random
import re
from copy import deepcopy
from dataclasses import replace
from functools import partial
from itertools import chain, cycle, repeat
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agents.actions.knowledge_graph.ops import listing
from app.agents.actions.knowledge_graph.ops.page_handles import (
    PAGE_HANDLES_KEY,
    arguments_text,
)
from app.agents.actions.knowledge_graph.views import (
    LISTING_RESERVE_CHARS,
    NOT_THE_WHOLE_LIST,
    render_navigation_view,
)
from harness_core.context.results import batch_result_cap, result_batch
from tests.unit.agents.actions.knowledge_graph.test_navigate_rows_complete import (
    _graph,
    _node_row,
    _stored_row,
    _view,
)
from tests.unit.agents.actions.knowledge_graph.test_page_handles import (
    _WINDOW,
    _files,
    _files_listed,
    _handle,
    _listed,
    _question,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from app.agents.actions.knowledge_graph.knowledge_graph import KnowledgeGraph

_LISTED, _ALL = 127, 300
_WHOLE_PAGES = 1_000_000
_EARLIER, _LATER = 1_700_000_000_000, 1_780_000_000_000
_DAY = "2026-01-01"
_ME = [{"person": "me", "roles": ["author"]}]

# What a call asks for, what the rows it lists hold, and what the others hold.
_NARROWED: dict[str, tuple[dict, dict, dict]] = {
    "created after": ({"created_after": _DAY}, {"createdAt": _LATER}, {"createdAt": _EARLIER}),
    "created before": ({"created_before": _DAY}, {"createdAt": _EARLIER}, {"createdAt": _LATER}),
    "modified after": ({"modified_after": _DAY}, {"updatedAt": _LATER}, {"updatedAt": _EARLIER}),
    "modified before": ({"modified_before": _DAY}, {"updatedAt": _EARLIER}, {"updatedAt": _LATER}),
    "node types": ({"node_types": ["record"]}, {"nodeType": "record"}, {"nodeType": "folder"}),
    # What someone wrote is listed at any depth.
    "people": ({"people": _ME}, {"author": "uk1", "level": 3}, {"author": "someone"}),
    # Without it the list is the shorter one: the rows of the first level.
    "depth": ({"depth": 2}, {"level": 2}, {"level": 3}),
    "several": (
        {"node_types": ["record"], "modified_after": _DAY, "depth": 2}, {"updatedAt": _LATER, "level": 2}, {"updatedAt": _EARLIER},
    ),
}
narrowed = pytest.mark.parametrize("name", list(_NARROWED))
mistyped = pytest.mark.parametrize("typed", ["{1}", "{0}0", '"{0}"', "cursor={0}"], ids=["short", "long", "in quotes", "with its name"])


def _rows(name: str, *, gone: int | None = None) -> list[dict]:
    _, listed, others = _NARROWED[name]
    plain = {"createdAt": _EARLIER, "updatedAt": _EARLIER, "author": "uk1", "level": 1}
    rows = [{**_stored_row(i, 1), **plain, **(listed if i < _LISTED else others)} for i in range(_ALL)]
    for row in rows[:100]:
        row["level"] = 1
    return [row for i, row in enumerate(rows) if i != gone]


def _within(bounds: dict | None, value: int) -> bool:
    return not bounds or (bounds.get("gte") or 0) <= value <= (bounds.get("lte") or _LATER * 2)


def _filtering(tool: KnowledgeGraph, rows: list[dict]) -> KnowledgeGraph:
    """The tool over a store that applies the filters it is given."""
    def page(*, filters: dict, max_depth: int, limit: int, after: dict | None = None, **_: object) -> dict:
        listed = [
            row for row in rows
            if _within(filters["created_at"], row["createdAt"]) and _within(filters["updated_at"], row["updatedAt"])
            and row["nodeType"] in (filters["node_types"] or [row["nodeType"]])
            and row["author"] in (filters["author_ids"] or [row["author"]])
            and (filters["search_query"] or "").lower() in row["name"].lower() and row["level"] <= max_depth
        ]
        return _graph(listed).get_knowledge_hub_connector_page_v3.side_effect(limit=limit, after=after)

    tool.state["graph_provider"].get_knowledge_hub_connector_page_v3.side_effect = page
    return tool


def _browsing(name: str, *, gone: int | None = None, **state: object) -> KnowledgeGraph:
    rows = _rows(name, gone=gone)
    return _filtering(_question(rows, **state), rows)


@pytest.fixture(autouse=True)
def me() -> Any:  # noqa: ANN401 - a fixture
    """Who "me" is needs no store here. The ids come in no particular order."""
    found = [MagicMock(reply=None, clauses=[{"ids": ids}]) for ids in (["uk1", "uk1-old"], ["uk1-old", "uk1"])]
    with patch("app.agents.actions.knowledge_graph.ops.people_args.author_ids_for", AsyncMock(side_effect=cycle(found))):
        yield


async def _call(tool: KnowledgeGraph, *, window: int = _WINDOW, **arguments: object) -> str:
    """The answer to this call and nothing else: no argument is added to it."""
    with result_batch(1, window):
        answer = await tool.navigate(**arguments)
    return answer[1] if isinstance(answer, tuple) else answer.error


def _printed(text: str) -> dict[str, Any]:
    """The arguments of the call a text ends with, for a model that copies it exactly."""
    call = re.findall(r"(?:navigate|list_files)(\(.*?\))(?= for more|$)", text.splitlines()[-1])[-1]
    given = [(word.arg, ast.literal_eval(word.value)) for word in ast.parse(f"f{call}", mode="eval").body.keywords]
    assert len(dict(given)) == len(given), f"an argument twice: {call}"
    return dict(given)


class TestThePrintedCall:
    @narrowed
    @pytest.mark.parametrize("asked_in", ["one run", "questions of their own"])
    async def test_reads_the_same_list_to_its_end(self, name: str, asked_in: str) -> None:
        asked, *_ = _NARROWED[name]
        tool = _browsing(name)
        pages = [await _call(tool, node_id="space-1", limit=200, **asked)]
        while NOT_THE_WHOLE_LIST in pages[-1]:
            tool = tool if asked_in == "one run" else _browsing(name)
            pages.append(await _call(tool, **_printed(pages[-1])))

        # The scenario happened: a page after one that was not the first.
        assert len(pages) >= 3
        assert [row for page in pages for row in _listed(page)] == list(range(_LISTED))
        assert all(f" of {_LISTED}:" in page for page in pages)

    @narrowed
    async def test_names_the_list(self, name: str) -> None:
        asked, *_ = _NARROWED[name]

        text = await _call(_browsing(name), node_id="space-1", limit=200, **asked)

        assert _printed(text) == {"node_id": "space-1", "limit": 200, **asked, "cursor": _handle(text)}

    @narrowed
    async def test_that_starts_the_list_again_lists_the_same_one(self, name: str) -> None:
        asked, *_ = _NARROWED[name]
        call = _printed(first := await _call(_browsing(name), node_id="space-1", limit=200, **asked))
        changed = _browsing(name, gone=len(_listed(first)) - 1)

        refused = await _call(changed, **call)

        assert "cannot go on" in refused and _printed(refused) == {"node_id": "space-1", "limit": 200, **asked}
        again = await _call(changed, **_printed(refused))
        assert _listed(again)[0] == 0 and f" of {_LISTED - 1}:" in again

    async def test_asks_for_as_many_rows_as_the_first(self) -> None:
        """A page of the fewest rows after each other needs four times the calls, and a run has only so many."""
        first = await _call(_browsing("node types"), window=_WHOLE_PAGES, node_id="space-1", limit=200)

        second = await _call(_browsing("node types"), window=_WHOLE_PAGES, **_printed(first))

        assert "Children 201-300 of 300:" in second

    async def test_to_go_back_or_to_the_first_page_names_the_list_too(self) -> None:
        tool = _browsing("node types")
        of_records = {"node_id": "space-1", "node_types": ["record"]}

        third = await _call(tool, window=_WHOLE_PAGES, **of_records, page=3)
        past = await _call(_browsing("node types"), window=_WHOLE_PAGES, **of_records, page=9)

        assert 'navigate(node_id="space-1", node_types=["record"], page=2) to go back' in third
        assert 'Call navigate(node_id="space-1", node_types=["record"], page=1) for the first page' in past

    @mistyped
    async def test_after_a_mistyped_handle_names_the_list(self, typed: str) -> None:
        tool, asked = _browsing("modified after"), {"node_id": "space-1", "limit": 200, "modified_after": _DAY}
        handle = _handle(await _call(tool, **asked))

        said = await _call(tool, **asked, cursor=typed.format(handle, handle[:-1]))
        later = await _call(_browsing("modified after"), **asked, cursor=typed.format(handle, handle[:-1]))

        assert "This call listed nothing. Go on with" in said and _printed(said) == {**asked, "cursor": handle}
        assert "This call listed nothing. Start the list again now" in later and _printed(later) == asked


class TestWhatACallLeavesOut:
    @narrowed
    async def test_is_the_lists_own_in_the_same_run(self, name: str) -> None:
        """The tool's description says that a cursor keeps its page's filters, so a model passes the node and the cursor."""
        asked, *_ = _NARROWED[name]
        tool = _browsing(name)
        first = await _call(tool, node_id="space-1", limit=200, **asked)

        second = await _call(tool, node_id="space-1", cursor=_handle(first))

        shown = len(_listed(first))
        assert _listed(second)[0] == shown and f"Children {shown + 1}-" in second and f" of {_LISTED}:" in second
        assert _printed(second) == {"node_id": "space-1", "limit": 200, **asked, "cursor": _handle(second)}
        # The next page's handle is of the same list, also for a later question.
        third = await _call(_browsing(name), **_printed(second))
        assert _listed(third) == list(range(shown + len(_listed(second)), _LISTED))

    async def test_a_limit_left_out_is_the_lists_too_and_another_is_kept(self) -> None:
        tool = _browsing("modified after")
        first = await _call(tool, window=_WHOLE_PAGES, node_id="space-1", limit=60, modified_after=_DAY)

        as_before = await _call(tool, window=_WHOLE_PAGES, node_id="space-1", cursor=_handle(first))
        shorter = await _call(tool, window=_WHOLE_PAGES, node_id="space-1", limit=55, cursor=_handle(first))

        assert _listed(as_before) == list(range(60, 120)) and _listed(shorter) == list(range(60, 115))
        assert _printed(shorter) == {"node_id": "space-1", "limit": 55, "modified_after": _DAY, "cursor": _handle(shorter)}

        # Left out after that, it is the one of the page before.
        whole = await _call(tool, window=_WHOLE_PAGES, node_id="space-1", limit=60)
        longer = await _call(tool, window=_WHOLE_PAGES, node_id="space-1", limit=100, cursor=_handle(whole))
        assert _listed(await _call(tool, window=_WHOLE_PAGES, cursor=_handle(longer))) == list(range(160, 260))

    async def test_a_default_written_beside_the_cursor_asks_for_nothing_else(self) -> None:
        """A model was seen to send depth=1 with the cursor of a deeper list: refused, it would lose its place."""
        tool = _browsing("depth")
        first = await _call(tool, node_id="space-1", depth=2, limit=200)

        second = await _call(tool, node_id="space-1", depth=1, limit=50, cursor=_handle(first))

        assert _listed(second)[0] == len(_listed(first))
        assert _printed(second) == {"node_id": "space-1", "limit": 200, "depth": 2, "cursor": _handle(second)}

    @narrowed
    async def test_is_not_guessed_in_a_later_question(self, name: str) -> None:
        asked, *_ = _NARROWED[name]
        tool = _browsing(name)
        first = await _call(tool, node_id="space-1", limit=200, **asked)
        second = await _call(tool, node_id="space-1", cursor=_handle(first))

        for page in (first, second):
            refused = await _call(_browsing(name), node_id="space-1", cursor=_handle(page))
            assert "cannot go on" in refused and not _listed(refused)
            assert "with all filters of the call that printed that cursor" in refused

    @pytest.mark.parametrize("left_out", ["node_types", "modified_after", "depth"])
    async def test_is_asked_for_where_only_a_part_is_left_out(self, left_out: str) -> None:
        """Nothing in such a call says that a filter is missing, and the list it starts would be a longer one."""
        asked, *_ = _NARROWED["several"]
        call = _printed(await _call(_browsing("several"), node_id="space-1", limit=200, **asked))
        del call[left_out]

        refused = await _call(_browsing("several"), **call)

        assert "cannot go on" in refused and "with all filters of the call that printed that cursor" in refused

    async def test_the_node_too_and_it_is_checked_as_any(self) -> None:
        tool = _browsing("node types")
        first = await _call(tool, node_id="space-1", limit=200)

        assert _listed(await _call(tool, cursor=_handle(first)))[0] == len(_listed(first))

        outside = AsyncMock(return_value="Outside what was picked.")
        with patch("app.agents.actions.knowledge_graph.knowledge_graph.selection_browse_refusal", outside):
            assert await _call(tool, cursor=_handle(first)) == "Outside what was picked."
        assert outside.await_args.args[-1] == "space-1"

    async def test_of_a_cursor_printed_whole_is_known_to_this_run_alone(self) -> None:
        """Such a cursor carries its filters, and a call need not name them: nothing says that they are missing."""
        tool = _browsing("modified after")
        first = await _call(tool, node_id="space-1", limit=200, modified_after=_DAY)
        signed = tool.state[PAGE_HANDLES_KEY].handles[_handle(first)].cursor
        run = _browsing("modified after")

        second = await _call(run, node_id="space-1", limit=200, cursor=signed)
        third = await _call(run, **_printed(second))

        assert _listed(second)[0] == len(_listed(first)) and _listed(third)[-1] == _LISTED - 1
        assert "cannot go on" in await _call(_browsing("modified after"), **_printed(second))

    @pytest.mark.parametrize("named", [{}, {"query": "budget"}], ids=["none is named", "they are named"])
    async def test_of_a_cursor_printed_whole_is_not_read_without_them_by_a_page_number(self, named: dict) -> None:
        """The number is answered with the cursor that goes on. Beside another list each of the two calls to choose with is its own."""
        source, before, tool = {"source_ids": ["conn-jira"], "limit": 30}, _budgets(), _budgets()
        first = await _files_text(before, **source, query="budget")
        text = await _files_text(tool, **source, **named, cursor=before.state[PAGE_HANDLES_KEY].handles[_handle(first)].cursor)
        for row in (60, 90):
            said = await _files_text(tool, **source, page=5)
            assert "Page 5 of this list is not known yet" in said and _printed(said) == _printed(text)
            text = await _files_text(tool, **_printed(said))
            assert _files_listed(text)[0] == row
        await _files_text(tool, **source)

        theirs, ours = _calls_to_choose(await _files_text(tool, **source, page=5))

        assert theirs == _printed(text) and ours == {**source, "page": 5}
        without = f'(Page 5 of the list without {"query=" if named else "the filters of that cursor"}'
        text = await _files_text(tool, **ours)
        assert _files_listed(text) == list(range(120, 150)) and text.startswith(without)
        assert _files_listed(await _files_text(tool, **theirs)) == list(range(120, _LISTED))
        # Read to its end, it is not forgotten.
        assert (await _files_text(tool, **ours)).startswith(without)


class TestAnotherList:
    @narrowed
    async def test_is_not_answered_from_the_one_of_the_handle(self, name: str) -> None:
        asked, *_ = _NARROWED[name]
        tool = _browsing(name)
        whole = await _call(tool, node_id="space-1", limit=200)
        reads = tool.state["graph_provider"].get_knowledge_hub_connector_page_v3.await_count

        refused = await _call(tool, node_id="space-1", cursor=_handle(whole), **asked)

        assert "cannot go on" in refused and _printed(refused) == {"node_id": "space-1", **asked}
        assert tool.state["graph_provider"].get_knowledge_hub_connector_page_v3.await_count == reads

    @pytest.mark.parametrize("what", ["selected_node_ids", "turn_people_clauses"])
    async def test_is_one_under_other_picks_of_the_turn(self, what: str) -> None:
        call = _printed(first := await _call(_browsing("node types"), node_id="space-1", limit=200))
        assert _listed(await _call(_browsing("node types"), **call))[0] == len(_listed(first))

        # The list's own question comes first; the turn itself stays without picks.
        picked = MagicMock(side_effect=chain([["picked"]], repeat(None)))
        with patch(f"app.agents.actions.knowledge_graph.knowledge_graph.{what}", picked):
            refused = await _call(_browsing("node types"), **call)

        assert "cannot go on" in refused


# What a model did in one answer, as it was recorded: it opened each of these projects with depth=2 and limit=200, saw a part
# of the children it has, and asked for its page 2 with the same limit and without the depth.
_PROJECTS = {"project-1": 127, "project-2": 94, "project-3": 41, "project-4": 50}


def _projects(sizes: dict[str, int]) -> KnowledgeGraph:
    """The tool over a store with a list of its own for each of these nodes."""
    children = {node: [_stored_row(1_000 * at + i, 1) for i in range(size)] for at, (node, size) in enumerate(sizes.items())}

    def page(*, start_id: str, limit: int, after: dict | None = None, **_: object) -> dict:
        return _graph(children[start_id]).get_knowledge_hub_connector_page_v3.side_effect(limit=limit, after=after)

    tool = _question([])
    tool.state["graph_provider"].get_knowledge_hub_connector_page_v3.side_effect = page
    return tool


def _calls_to_choose(text: str) -> list[dict[str, Any]]:
    calls = text.partition("Call the one you mean: ")[2].split("; or: ")
    return [_printed(call) for call in calls]


class TestAPageNumberWithoutWhatTheListWasOpenedWith:
    async def test_goes_on_with_that_list_as_a_model_was_seen_to_ask(self) -> None:
        tool = _projects(_PROJECTS)
        opened = {node: await _call(tool, window=18_000, node_id=node, depth=2, limit=200) for node in _PROJECTS}
        for at, (node, size) in enumerate(_PROJECTS.items()):
            seen = _listed(opened[node])
            # The scenario happened: a part of the list, though the limit was larger than all of it.
            assert 0 < len(seen) < size

            page = 2
            while len(seen) < size:
                text = await _call(tool, window=18_000, node_id=node, page=page, limit=200)
                assert text.startswith(f"(Page {page} of the list opened with depth=2.)\n") and f"Children {len(seen) + 1}-" in text
                seen += _listed(text)
                page += 1
            assert seen == [1_000 * at + i for i in range(size)] and NOT_THE_WHOLE_LIST not in text

    async def test_never_starts_at_the_row_after_the_limit(self) -> None:
        """With more rows than the limit there is a row 201 to jump to, and nobody would miss the rows before it."""
        tool = _projects({"project-1": 500})
        first = await _call(tool, node_id="project-1", depth=2, limit=200)

        second = await _call(tool, node_id="project-1", page=2, limit=200)

        assert _listed(second)[0] == len(_listed(first)) < 200

    @narrowed
    async def test_keeps_its_filters(self, name: str) -> None:
        asked, *_ = _NARROWED[name]
        tool = _browsing(name)
        first = await _call(tool, node_id="space-1", limit=200, **asked)

        second = await _call(tool, node_id="space-1", limit=200, page=2)

        assert _listed(second)[0] == len(_listed(first)) and f" of {_LISTED}:" in second
        assert _printed(second) == {"node_id": "space-1", "limit": 200, **asked, "cursor": _handle(second)}
        # Said, since the call did not ask for them.
        assert all(f"{given}=" in second.splitlines()[0] for given in asked)
        third = await _call(_browsing(name), **_printed(second))
        assert _listed(third) == list(range(len(_listed(first) + _listed(second)), _LISTED))

    async def test_says_so_within_the_room_its_page_has(self) -> None:
        """A line that is not counted is paid for with rows, which are then cut on their way."""
        tool, people = _browsing("people"), [{"person": f"Person {i}", "roles": ["author"]} for i in range(60)]
        await _call(tool, node_id="space-1", limit=200, people=people)

        text = await _call(tool, node_id="space-1", limit=200, page=2)

        assert text.startswith("(Page 2 of the list opened with people=[") and NOT_THE_WHOLE_LIST in text
        assert len(text.splitlines()[0]) > 4 * LISTING_RESERVE_CHARS
        assert len(text) <= batch_result_cap(1, _WINDOW) - LISTING_RESERVE_CHARS

    @pytest.mark.parametrize("other", [{}, {"node_types": ["record"]}], ids=["the list without it", "another filter"])
    async def test_that_can_mean_two_open_lists_is_asked_back(self, other: dict) -> None:
        tool = _browsing("several")
        dated = await _call(tool, node_id="space-1", limit=200, modified_after=_DAY)
        second = await _call(tool, node_id="space-1", limit=200, **other)
        reads = tool.state["graph_provider"].get_knowledge_hub_connector_page_v3.await_count

        said = await _call(tool, node_id="space-1", limit=200, page=2)

        assert said.startswith("Page 2 of which list? You opened 2 lists that this call can mean") and not _listed(said)
        assert tool.state["graph_provider"].get_knowledge_hub_connector_page_v3.await_count == reads
        plain = {"node_id": "space-1", "limit": 200}
        calls = _calls_to_choose(said)
        assert calls == [{**plain, "modified_after": _DAY, "cursor": _handle(dated)}, {**plain, **other, "cursor": _handle(second)}]
        for call, opened in zip(calls, (dated, second), strict=True):
            assert _listed(await _call(tool, **call))[0] == len(_listed(opened))

    async def test_means_the_one_that_is_not_read_to_its_end(self) -> None:
        tool = _browsing("modified after")
        dated = await _call(tool, node_id="space-1", limit=200, modified_after=_DAY)
        await _call(tool, window=_WHOLE_PAGES, node_id="space-1", limit=200, node_types=["record"])
        assert NOT_THE_WHOLE_LIST not in await _call(tool, window=_WHOLE_PAGES, node_id="space-1", limit=200, node_types=["record"], page=2)

        text = await _call(tool, node_id="space-1", limit=200, page=2)

        assert text.startswith(f'(Page 2 of the list opened with modified_after="{_DAY}".)')
        assert _listed(text)[0] == len(_listed(dated))

    @narrowed
    @pytest.mark.parametrize("whole", ["of an earlier question", "read to its end before it"])
    async def test_does_not_mean_a_filtered_list_that_has_ended(self, name: str, whole: str) -> None:
        """That it ended tells nothing of the list without the filter, whose next rows are asked for."""
        asked, *_ = _NARROWED[name]
        tool, plain = _browsing(name), {"node_id": "space-1", "limit": 200}
        if whole == "read to its end before it":
            page = 1
            while NOT_THE_WHOLE_LIST in await _call(tool, window=_WHOLE_PAGES, **plain, page=page):
                page += 1
        ended = await _call(tool, window=_WHOLE_PAGES, **plain, **asked)
        assert len(_listed(ended)) == _LISTED and NOT_THE_WHOLE_LIST not in ended

        text = await _call(tool, window=_WHOLE_PAGES, **plain, page=2)

        if name == "depth":
            # The deeper list holds every row of the other one: what is said of it is true of both.
            which = "without" if whole == "read to its end before it" else "opened with"
            assert text == f"There is no page 2 of the list {which} depth=2: the list ended on an earlier page."
        else:
            assert _listed(text) == _listed(await _call(_browsing(name), window=_WHOLE_PAGES, **plain, page=2)) != []
            said = text.splitlines()[0]
            assert said.startswith("(Page 2 of the list without ") and all(f"{name}=" in said for name in asked)

    @narrowed
    async def test_means_a_list_of_an_earlier_question_that_went_on_by_its_cursor(self, name: str) -> None:
        """Its pages have no numbers in this run, but it is the list that is open. The call goes on with it, not with another."""
        asked, *_ = _NARROWED[name]
        plain = {"node_id": "space-1", "limit": 60}
        tool, first = _browsing(name), await _call(_browsing(name), window=_WHOLE_PAGES, **plain, **asked)
        second = await _call(tool, window=_WHOLE_PAGES, **_printed(first))
        assert _listed(second) == list(range(60, 120))

        said = await _call(tool, window=_WHOLE_PAGES, **plain, page=3)

        assert "Page 3 of this list is not known yet" in said and not _listed(said)
        assert _printed(said) == {**plain, **asked, "cursor": _handle(second)}
        assert _listed(await _call(tool, window=_WHOLE_PAGES, **_printed(said))) == list(range(120, _LISTED))
        # Read to its end, it is open no more.
        whole = await _call(tool, window=_WHOLE_PAGES, **plain, page=2)
        assert _listed(whole) == _listed(await _call(_browsing(name), window=_WHOLE_PAGES, **plain, page=2)) != []

    async def test_after_an_empty_page_far_ahead_still_means_the_list_that_is_open(self) -> None:
        tool, dated = _browsing("modified after"), {"node_id": "space-1", "limit": 60, "modified_after": _DAY}
        first = await _call(tool, window=_WHOLE_PAGES, **dated)
        for page in (9, 12):
            assert f"nothing on page {page}" in await _call(tool, window=_WHOLE_PAGES, **dated, page=page)

        second = await _call(tool, window=_WHOLE_PAGES, node_id="space-1", limit=60, page=2)

        assert second.startswith(f'(Page 2 of the list opened with modified_after="{_DAY}".)')
        assert _listed(first) + _listed(second) == list(range(120))

    async def test_of_two_lists_that_ended_means_the_one_it_names(self) -> None:
        tool, plain = _browsing("depth"), {"node_id": "space-1", "limit": 60}
        for asked, pages in ({}, 2), ({"depth": 2}, 3):
            for page in range(1, pages + 1):
                text = await _call(tool, window=_WHOLE_PAGES, **plain, **asked, page=page)
            assert NOT_THE_WHOLE_LIST not in text

        text = await _call(tool, window=_WHOLE_PAGES, **plain, page=2)

        assert "Children 61-100 of 100:" in text and text.startswith("(Page 2 of the list without depth=2.)\n")

    async def test_of_two_deeper_lists_that_ended_means_the_one_shown_last(self) -> None:
        tool = _browsing("depth")
        for depth in (2, 3, 2):
            assert NOT_THE_WHOLE_LIST in await _call(tool, window=_WHOLE_PAGES, node_id="space-1", limit=100, depth=depth)
            for page in range(2, 4):
                text = await _call(tool, window=_WHOLE_PAGES, node_id="space-1", limit=100, depth=depth, page=page)
        assert text == "There is no page 3: the list ended on an earlier page."

        assert (await _call(tool, node_id="space-1", limit=100, page=2)).startswith("(Page 2 of the list opened with depth=2.)")

    async def test_without_a_node_means_no_list_of_a_node_and_none_of_the_file_listing(self) -> None:
        """It asks for the next of the sources themselves."""
        tool = _budgets()
        await _call(tool, node_id="space-1", limit=200, node_types=["record"])
        assert NOT_THE_WHOLE_LIST in await _files_text(tool, source_ids=["conn-jira"], limit=50)

        assert await _call(tool, limit=200, page=2) == await _call(_budgets(), limit=200, page=2)

    async def test_never_means_a_list_that_was_not_shown(self) -> None:
        tool = _browsing("modified after")
        refused = await _call(tool, node_id="space-1", limit=200, node_types=["record"], cursor="after29-000000")
        assert "cannot go on" in refused
        first = await _call(tool, node_id="space-1", limit=200, modified_after=_DAY)

        assert _listed(await _call(tool, node_id="space-1", limit=200, page=2))[0] == len(_listed(first))

    @pytest.mark.parametrize(("window", "limit"), [(_WINDOW, 200), (_WHOLE_PAGES, 60)], ids=["after a cut page", "after a whole page"])
    async def test_that_is_not_known_yet_is_answered_with_the_call_that_goes_on(self, window: int, limit: int) -> None:
        """Counted in limits after a whole page, it would be page 3 of the list without the filter."""
        tool = _browsing("modified after")
        first = await _call(tool, window=window, node_id="space-1", limit=limit, modified_after=_DAY)

        said = await _call(tool, window=window, node_id="space-1", limit=limit, page=3)

        assert "Page 3 of this list is not known yet" in said and not _listed(said)
        assert _printed(said) == {"node_id": "space-1", "limit": limit, "modified_after": _DAY, "cursor": _handle(first)}

    async def test_is_of_its_own_list_where_it_names_something_else_or_another_node(self) -> None:
        tool = _browsing("modified after")
        await _call(tool, node_id="space-1", limit=200, modified_after=_DAY)

        others = await _call(tool, window=_WHOLE_PAGES, node_id="space-1", limit=200, node_types=["record"], page=2)
        elsewhere = await _call(tool, window=_WHOLE_PAGES, node_id="space-2", limit=200, page=2)
        whole = await _call(tool, node_id="space-1", limit=200, modified_after=_DAY, page=2)

        assert "Children 201-300 of 300:" in others and "Children 201-300 of 300:" in elsewhere
        assert not any("of the list opened with" in text for text in (others, elsewhere, whole))

    async def test_in_a_later_question_counts_in_limits_and_says_so(self) -> None:
        """The run knows of no list then."""
        await _call(_browsing("modified after"), node_id="space-1", limit=200, modified_after=_DAY)

        text = await _call(_browsing("modified after"), window=_WHOLE_PAGES, node_id="space-1", limit=200, page=2)

        assert text.startswith("(Page 2 is counted as if every page before it had shown as many rows as this call's limit. ")
        assert "Children 201-300 of 300:" in text


async def test_the_short_last_page_of_a_long_list_is_not_blamed_on_its_dates() -> None:
    dated = {"node_id": "space-1", "limit": 50, "modified_after": _DAY}
    hint = "retry without time filters"
    rows = _rows("modified after")[_LISTED - 52:]
    tool = _filtering(_question(rows), rows)

    last = await _call(tool, window=_WHOLE_PAGES, **_printed(await _call(tool, window=_WHOLE_PAGES, **dated)))
    assert len(_listed(last)) == 2 and hint not in last

    # The control: a list that is short from its start may well be, and says so.
    short = _filtering(_question(rows[50:]), rows[50:])
    alone = await _call(short, window=_WHOLE_PAGES, **dated)
    assert len(_listed(alone)) == 2 and hint in alone


def _budgets(**state: object) -> KnowledgeGraph:
    rows = _rows("node types")
    for row in rows[:_LISTED]:
        row["name"] = f"Budget {row['name']}"
    return _filtering(_files(rows, **state), rows)


async def _files_text(tool: KnowledgeGraph, **arguments: object) -> str:
    return (await tool.list_files(**arguments))[1]


@pytest.fixture
def bounded(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """From its call on, files are listed inside a bound that admits these rows: by page numbers, without a cursor."""
    plan = listing.plan_listing

    def admits(inside: Callable[[list[str]], set[str]] = set) -> None:
        async def planned(*args: object, **kwargs: object) -> listing.ScopedListing:
            return replace(await plan(*args, **kwargs), inside=AsyncMock(side_effect=inside))

        monkeypatch.setattr(listing, "plan_listing", planned)

    return admits


def _asked_of_the_store(tool: KnowledgeGraph) -> list[dict[str, Any]]:
    reads = tool.state["graph_provider"].get_knowledge_hub_connector_page_v3.await_args_list
    return [{name: read.kwargs[name] for name in ("filters", "sort_field", "sort_dir")} for read in reads]


class TestTheFileListing:
    @pytest.mark.parametrize("asked", [
        {"query": "budget"}, {"node_types": ["record"]}, {"record_types": ["TICKET"]}, {"sort_by": "name"},
        {"sort_order": "asc"}, {"query": "budget", "node_types": ["record"], "sort_by": "createdAt", "sort_order": "asc"},
    ], ids=lambda asked: "+".join(asked))
    async def test_goes_on_with_the_same_list(self, asked: dict) -> None:
        call = {"source_ids": ["conn-jira"], "limit": 50, **asked}
        tool = _budgets()
        first = await _files_text(tool, **call)
        assert _printed(first) == {**call, "cursor": _handle(first)}
        # The run knows what a call leaves out, a later question what the printed call names.
        second = await _files_text(tool, cursor=_handle(first))
        assert _printed(second) == {**call, "cursor": _handle(second)}
        third = await _files_text(later := _budgets(), **_printed(second))
        assert _files_listed(second) == list(range(50, 100)) and _files_listed(third)[0] == 100
        # And it is the list that the store is asked for on every page. Its rows here are the same for any type and order.
        asked_for = [*_asked_of_the_store(tool), *_asked_of_the_store(later)]
        assert len(asked_for) >= 4 and all(one == asked_for[0] for one in asked_for)
        await _files_text(plain := _budgets(), source_ids=["conn-jira"], limit=50)
        assert _asked_of_the_store(plain)[0] != asked_for[0]

        for page in (first, second):
            refused = await _files_text(_budgets(), source_ids=["conn-jira"], cursor=_handle(page))
            assert "cannot go on" in refused and not _files_listed(refused)
        other = await _files_text(tool, query="something else", cursor=_handle(first))
        assert "cannot go on" in other and _printed(other) == {"query": "something else"}

    @pytest.mark.parametrize("sort", [{"sort_by": "updatedAt"}, {"sort_order": "desc"}], ids=lambda sort: next(iter(sort)))
    async def test_a_sort_written_out_is_not_left_out(self, sort: dict) -> None:
        """The usual sort is another list than the one by name, and no other than the one that names no sort."""
        tool = _budgets()
        by_name = await _files_text(tool, source_ids=["conn-jira"], limit=50, sort_by="name", sort_order="asc")
        usual = await _files_text(tool, source_ids=["conn-jira"], limit=50, query="budget")

        assert "cannot go on" in await _files_text(tool, source_ids=["conn-jira"], cursor=_handle(by_name), **sort)
        second = await _files_text(tool, cursor=_handle(usual), **sort)
        assert _files_listed(second)[0] == 50 and _printed(second)["query"] == "budget"
        # It says nothing, so the next call does not repeat it.
        assert not sort.keys() & _printed(second).keys()

    @mistyped
    async def test_says_how_to_go_on_after_a_mistyped_handle(self, typed: str) -> None:
        tool, asked = _budgets(), {"query": "budget", "source_ids": ["conn-jira"], "limit": 50}
        handle = _handle(await _files_text(tool, **asked))

        said = await _files_text(tool, **asked, cursor=typed.format(handle, handle[:-1]))
        later = await _files_text(_budgets(), **asked, cursor=typed.format(handle, handle[:-1]))

        assert "This call listed nothing. Go on with" in said and _printed(said) == {**asked, "cursor": handle}
        assert "This call listed nothing. Start the list again now" in later and _printed(later) == asked

    async def test_and_the_browse_tool_refuse_each_others_handles(self) -> None:
        tool = _budgets()
        browsed = await _call(tool, node_id="space-1", limit=200)
        found = await _files_text(tool, source_ids=["conn-jira"], limit=50)

        assert "cannot go on" in await _call(tool, cursor=_handle(found))
        assert "cannot go on" in await _files_text(tool, cursor=_handle(browsed))

    async def test_a_page_number_goes_on_with_the_list_whose_words_it_leaves_out(self) -> None:
        tool = _budgets()
        first = await _files_text(tool, source_ids=["conn-jira"], limit=50, query="budget")

        second = await _files_text(tool, page=2, limit=50)

        assert _files_listed(first) == list(range(50)) and _files_listed(second) == list(range(50, 100))
        assert "ended on an earlier page" in await _files_text(tool, source_ids=["conn-jira"], limit=50, query="budget", page=9)
        assert second.startswith('(Page 2 of the list opened with query="budget", source_ids=["conn-jira"].)\n')
        third = await _files_text(tool, page=3, limit=50)
        assert _files_listed(third) == list(range(100, _LISTED)) and NOT_THE_WHOLE_LIST not in third

        # Both are said where a page of the list was shown, but not its first.
        assert (await _files_text(tool := _budgets(), source_ids=["conn-jira"], limit=30, query="budget", page=4)).startswith("(Page 4 is counted")
        text = await _files_text(tool, page=2, limit=30)
        assert _files_listed(text) == list(range(30, 60)) and text.startswith(
            '(Page 2 of the list opened with query="budget", source_ids=["conn-jira"] is counted as if every page before it had shown '
        )
        tool = _budgets()
        for page in (1, 2, 3):
            await _files_text(tool, source_ids=["conn-jira"], limit=50, query="budget", page=page)

        # Read to its end, it is no longer one of two that the number can mean.
        await _files_text(tool, source_ids=["conn-jira"], limit=50, node_types=["record"])
        assert (await _files_text(tool, page=2, limit=50)).startswith("(Page 2 of the list opened with source_ids")
        await _files_text(tool, source_ids=["conn-jira"], limit=50, sort_by="name")
        said = await _files_text(tool, page=2, limit=50)
        assert said.startswith("Page 2 of which list?") and not _files_listed(said)
        assert [call.get("sort_by") for call in _calls_to_choose(said)] == [None, "name"]

    async def test_that_went_on_by_the_cursor_of_an_earlier_question_is_one_that_a_page_number_can_mean(self) -> None:
        source = {"source_ids": ["conn-jira"], "limit": 50}
        first = await _files_text(_budgets(), **source, query="budget")
        for other in (None, {}, {"query": "ticket"}):
            await _files_text(tool := _budgets(), **_printed(first))
            if other is not None:
                await _files_text(tool, **source, **other)

            text = await _files_text(tool, **source, page=2 if other is not None else 3)

            if other is None:
                assert _files_listed(text) == list(range(100, _LISTED)) and text.startswith("(Page 3 of the list opened with query=\"budget\" is counted")
            else:
                assert text.startswith("Page 2 of which list?") and not _files_listed(text)
                assert [call.get("query") for call in _calls_to_choose(text)] == ["budget", other.get("query")]
                for call, row in zip(_calls_to_choose(text), (100, 50), strict=True):
                    assert _files_listed(await _files_text(tool, **call))[0] == row

    async def test_is_another_one_under_the_turns_people(self) -> None:
        call = _printed(await _files_text(_budgets(), source_ids=["conn-jira"], limit=50))
        of_someone = {"filters": {"people": [{"roles": ["author"], "ids": ["p1"]}]}}

        refused = await _files_text(_budgets(**of_someone), **call)

        assert "cannot go on" in refused and _printed(refused) == {"source_ids": ["conn-jira"], "limit": 50}

    async def test_with_rows_left_out_of_it_is_started_again_by_its_own_call(self, bounded: Callable[..., None]) -> None:
        """Such a list goes by page numbers, so a handle can only be of the list without that limit."""
        call = _printed(await _files_text(_budgets(), source_ids=["conn-jira"], limit=50, query="budget"))
        bounded()

        refused = await _files_text(_budgets(), **call)
        assert "cannot go on" in refused and _printed(refused) == {"query": "budget", "source_ids": ["conn-jira"], "limit": 50}
        # Its own pages name the list as well.
        tool = _budgets()
        first = await _files_text(tool, **_printed(refused))
        assert _printed(first) == {**_printed(refused), "page": 2}
        assert _files_listed(await _files_text(_budgets(), **_printed(first))) == list(range(50, 100))
        assert _files_listed(await _files_text(tool, page=2, limit=50)) == list(range(50, 100))
        # It goes on by numbers alone, and is still the one that is not read to its end.
        assert len(_files_listed(await _files_text(tool, source_ids=["conn-jira"], limit=50, query="ticket 00001"))) == 1
        assert _files_listed(await _files_text(tool, page=2, limit=50)) == list(range(50, 100))
        # With another limit its pages are counted from the first one again, and not before that.
        shorter = {"query": "budget", "source_ids": ["conn-jira"], "limit": 30}
        said = await _files_text(tool, **shorter, page=2)
        assert "Page 2 of this list is not known yet" in said and _printed(said) == shorter
        assert _files_listed(await _files_text(tool, **_printed(said))) == list(range(30))
        assert _files_listed(await _files_text(tool, **shorter, page=2)) == list(range(30, 60))


class TestAFileListThatGoesByNumbersAlone:
    async def test_names_no_cursor_that_nobody_printed(self, bounded: Callable[..., None]) -> None:
        bounded()
        call = _printed(await _files_text(_budgets(), source_ids=["conn-jira"], limit=50))
        assert call == {"source_ids": ["conn-jira"], "limit": 50, "page": 2}

        text = await _files_text(_budgets(), **call)

        assert _files_listed(text) == list(range(50, 100)) and "cursor" not in text
        assert text.startswith("(Page 2 is counted as if every page before it had shown as many rows as this call's limit.)\n")

    async def test_has_not_ended_where_the_search_stopped(self, bounded: Callable[..., None]) -> None:
        """The rows inside a bound are looked for in so many of the source, and more may follow."""
        rows = _rows("node types")
        rows += [{**rows[-1], **_stored_row(i, 1)} for i in range(_ALL, _ALL + 50)]
        bounded(lambda ids: {i for i in ids if i in ("rec-00001", "rec-00320")})
        tool = _filtering(_files(rows), rows)
        stopped = "Stopped after checking 300 items; more may match."

        first, second = [await _files_text(tool, source_ids=["conn-jira"], limit=50, page=page) for page in (1, 2)]

        assert _files_listed(first) == [1] and stopped in first
        assert second.startswith("No more items found.\n(Stopped after") and stopped in second


# The lists of one place that the mixes below open: each fits a call for one that has fewer of its arguments.
_BROWSED = [{}, {"depth": 2}, {"modified_after": _DAY}, {"node_types": ["record"]}, {"node_types": ["record"], "modified_after": _DAY}]
_SEARCHED = [{}, {"query": "budget"}, {"node_types": ["record"]}, {"query": "budget", "node_types": ["record"]}]
_PLAIN_END = re.compile(r"There is no page|nothing on page|No more items|No items found|\(no children\)")


class TestACallThatIsPrinted:
    """What the tool answers instead of a page prints calls. Each of them, made word for word, gives the page or says that
    nothing is on it: in one step, and never the question again."""

    @staticmethod
    def _calls(text: str) -> list[dict[str, Any]]:
        return _calls_to_choose(text) if "of which list?" in text else [_printed(text)]

    @pytest.mark.parametrize("kind", ["browsed", "searched", "searched inside a bound"])
    async def test_gives_a_page_or_a_plain_end_in_one_step(self, kind: str, bounded: Callable[..., None]) -> None:
        if kind == "searched inside a bound":
            bounded(lambda ids: {i for i in ids if int(i.removeprefix("rec-")) % 3})
        browsed = kind == "browsed"
        lists, limits = (_BROWSED, (60, 100)) if browsed else (_SEARCHED, (30, 50))
        place = {"node_id": "space-1"} if browsed else {"source_ids": ["conn-jira"]}

        async def ask(tool: KnowledgeGraph, call: dict[str, Any], window: int = _WHOLE_PAGES) -> str:
            return await (_call(tool, window=window, **call) if browsed else _files_text(tool, **call))

        followed = questions = again = 0
        for seed in range(30):
            mix, tool, earlier, said, numbered, opened = random.Random(seed), None, [], [], [], []
            for step in range(10):
                if step in (0, 3):  # the first two answers are of an earlier question: only what was printed is left of them
                    tool, numbered, opened = _browsing("several") if browsed else _budgets(), [], []
                its = {**place, **mix.choice(lists), "limit": mix.choice(limits)}
                number = mix.choice([None, None, 2, 2, 2, 3, 4, 9]) if step >= 3 else None
                call = its | ({"page": number} if number else {})
                if number and mix.random() < 0.6:
                    call = {name: value for name, value in call.items() if name in (*place, "limit", "page")}
                elif step >= 3 and earlier and mix.random() < 0.25:
                    call = mix.choice(earlier)
                text = await ask(tool, call, mix.choice([20_000, _WHOLE_PAGES]))
                said.append(f"{call} -> {text.strip()[:70]!r}")
                words = {name: value for name, value in call.items() if name not in ("limit", "page")}
                others = [one for one in opened if len(one) > len(words) and words.items() <= one.items()]
                which = re.search(r"of which list\?|of the list (without|opened with) |is not known yet", text.strip().splitlines()[0])
                if "page" in call:  # Another list was shown that the call fits: which one is meant is asked, or said.
                    assert which or not others, (seed, said)
                else:  # A first page and a cursor's are of one list alone.
                    assert not which, (seed, said)
                    opened += [] if "cursor" in call else [words]
                for printed in numbered:  # whatever was shown since, it is the call of the list it was printed for
                    run, again = deepcopy(tool.state[PAGE_HANDLES_KEY]), again + 1
                    answer = await ask(tool, printed)
                    assert not re.search("of which list|of the list opened with", answer), (seed, said, printed, answer[:200])
                    tool.state[PAGE_HANDLES_KEY] = run
                if NOT_THE_WHOLE_LIST in text:
                    earlier.append(_printed(text))
                if _listed(text) or _files_listed(text) or _PLAIN_END.search(text):
                    continue

                if "of which list?" in text:
                    questions += 1
                    numbered += [printed for printed in self._calls(text) if "page" in printed]
                    # The call that was asked about chooses nothing, unless it was printed. A limit is no difference.
                    if not any({**printed, "limit": 0} == {**call, "limit": 0} for printed in numbered):
                        assert await ask(tool, call) == text, (seed, said)
                for printed in self._calls(text):
                    run = deepcopy(tool.state[PAGE_HANDLES_KEY])
                    answer = await ask(tool, printed)
                    assert _listed(answer) or _files_listed(answer) or _PLAIN_END.search(answer), (seed, said, printed, answer[:200])
                    tool.state[PAGE_HANDLES_KEY], followed = run, followed + 1
        # The scenario happened, and often.
        assert questions > 15 and followed > 40 and again > 10, (questions, followed, again)

    @pytest.mark.parametrize("depth", [2, 1], ids=["named whole", "with the depth left out"])
    async def test_to_choose_a_list_that_was_only_asked_for_an_empty_page_is_not_asked_about_again(self, depth: int) -> None:
        tool, first = _browsing("several"), {"node_id": "space-1", "limit": 60, "depth": 2}
        assert "nothing on page 40" in await _call(tool, window=_WHOLE_PAGES, **first, page=40)
        await _call(tool, window=_WHOLE_PAGES, **first, node_types=["record"], modified_after=_DAY)

        question = await _call(tool, window=_WHOLE_PAGES, **{**first, "depth": depth}, page=2)

        assert question.startswith("Page 2 of which list?")
        ours, other = _calls_to_choose(question)
        assert ours == {**first, "page": 2}
        assert "Children 61-120 of " in await _call(tool, window=_WHOLE_PAGES, **ours)
        assert "Children 61-120 of 127:" in await _call(tool, window=_WHOLE_PAGES, **other)

    async def test_to_choose_a_list_that_goes_by_numbers_alone_is_not_asked_about_again(self, bounded: Callable[..., None]) -> None:
        bounded()
        tool, search = _budgets(), {"source_ids": ["conn-jira"], "limit": 30, "query": "budget"}
        for more in ({}, {"node_types": ["record"]}, {"node_types": ["record"], "record_types": ["TICKET"]}):
            await _files_text(tool, **search, **more)

        question = await _files_text(tool, **search, page=2)

        calls = _calls_to_choose(question)
        assert question.startswith("Page 2 of which list?") and len(calls) == 3 and all(call["page"] == 2 for call in calls)
        for call in calls:
            assert _files_listed(await _files_text(tool, **call)) == list(range(30, 60))

    async def test_to_choose_with_stays_the_call_of_its_list_after_that_has_ended(self, bounded: Callable[..., None]) -> None:
        bounded()
        tool, search = _budgets(), {"source_ids": ["conn-jira"], "limit": 50, "query": "budget"}
        for more in ({}, {"node_types": ["record"]}, {"sort_by": "name"}):
            await _files_text(tool, **search, **more)
        ours = _calls_to_choose(await _files_text(tool, **search, page=3))[0]
        last = await _files_text(tool, **ours)
        assert _files_listed(last) == list(range(100, _LISTED)) and NOT_THE_WHOLE_LIST not in last

        # Two others that it fits are still open. The usual sort and a limit left out ask for nothing else.
        for call in (ours, {**ours, "sort_by": "updatedAt", "sort_order": "desc"}, {k: v for k, v in ours.items() if k != "limit"}):
            text = await _files_text(tool, **call)
            assert _files_listed(text) == _files_listed(last) and text.startswith('(Page 3 of the list without node_types=["record"]')

    @pytest.mark.parametrize("ahead", [{}, {"page": 2}], ids=["both by a cursor", "the other by its number"])
    @pytest.mark.parametrize("browsed", [True, False], ids=["browsed", "searched"])
    async def test_to_choose_with_is_what_chooses_and_not_the_unchanged_call(self, browsed: bool, ahead: dict) -> None:
        tool, plain, narrowed_by = (
            (_browsing("modified after"), {"node_id": "space-1", "limit": 60}, {"modified_after": _DAY}) if browsed
            else (_budgets(), {"source_ids": ["conn-jira"], "limit": 50}, {"query": "budget"})
        )
        ask, listed = (partial(_call, window=_WHOLE_PAGES), _listed) if browsed else (_files_text, _files_listed)
        for call in (plain, {**plain, **narrowed_by, **ahead}):
            assert listed(await ask(tool, **call))

        question = await ask(tool, **plain, page=2)

        ours, other = _calls_to_choose(question)
        assert question.startswith("Page 2 of which list?") and "cursor" in ours and ("page" in other) == bool(ahead)
        assert await ask(tool, **plain, page=2) == question
        for call in (ours, other):
            assert listed(await ask(tool, **call))[0] == plain["limit"]
        # The other one is chosen by its number now. That does not go without saying which of the two the page is of.
        text = await ask(tool, **plain, page=9)
        assert ("(Page 9 of the list without " in text) or text.startswith("Page 9 of which list?")

    async def test_to_choose_a_page_leads_to_that_page_and_not_to_a_later_one(self) -> None:
        tool, source = _budgets(), {"source_ids": ["conn-jira"], "limit": 50}
        assert _files_listed(await _files_text(tool, **source, page=3)) == list(range(100, 150))
        await _files_text(tool, **source, query="budget")

        plain, budget = _calls_to_choose(await _files_text(tool, **source, page=2))

        assert _files_listed(await _files_text(tool, **plain)) == list(range(50, 100))
        assert _files_listed(await _files_text(tool, **budget)) == list(range(50, 100))

    async def test_to_choose_a_page_nobody_can_place_leads_to_one_before_it(self) -> None:
        """Page 3 was cut, so page 2 cannot be counted: the list is read from its start, not from its page 4."""
        tool, plain = _browsing("node types"), {"node_id": "space-1", "limit": 60}
        assert 0 < len(_listed(await _call(tool, window=18_000, **plain, page=3))) < 60
        await _call(tool, window=_WHOLE_PAGES, **plain, node_types=["record"])

        ours, _ = _calls_to_choose(await _call(tool, window=_WHOLE_PAGES, **plain, page=2))

        assert ours == plain and _listed(await _call(tool, window=_WHOLE_PAGES, **ours)) == list(range(60))


async def test_a_list_whose_last_page_was_shown_is_open_again_when_its_older_cursor_goes_on() -> None:
    dated = {"node_id": "space-1", "limit": 60, "modified_after": _DAY}
    first = await _call(_browsing("modified after"), window=_WHOLE_PAGES, **dated)
    tool = _browsing("modified after")
    assert _listed(await _call(tool, window=_WHOLE_PAGES, **dated, page=3)) == list(range(120, _LISTED))
    assert _listed(await _call(tool, window=_WHOLE_PAGES, **_printed(first))) == list(range(60, 120))

    text = await _call(tool, window=_WHOLE_PAGES, node_id="space-1", limit=60, page=3)

    # Not the list without the filter, which has other rows there.
    assert not _listed(text) or _listed(text) == list(range(120, _LISTED)), text[:200]


@pytest.mark.parametrize("numbered", ["none", "its last page before", "an empty page after"])
@pytest.mark.parametrize("browsed", [True, False], ids=["browsed", "searched"])
async def test_a_list_that_an_older_cursor_read_to_its_end_is_open_no_more(browsed: bool, numbered: str) -> None:
    """The page it ended with has no number. A page asked for by its number besides does not make it an open one."""
    def fresh() -> KnowledgeGraph:
        return _browsing("modified after") if browsed else _budgets()

    ask, listed = (partial(_call, window=_WHOLE_PAGES), _listed) if browsed else (_files_text, _files_listed)
    plain = {"node_id": "space-1", "limit": 60} if browsed else {"source_ids": ["conn-jira"], "limit": 50}
    ours = {**plain, **({"modified_after": _DAY} if browsed else {"query": "budget"})}
    first, tool = await ask(fresh(), **ours), fresh()
    if numbered == "its last page before":
        assert listed(await ask(tool, **ours, page=3))[-1] == _LISTED - 1
    second = await ask(tool, **_printed(first))
    last = await ask(tool, **_printed(second))
    assert listed(last)[-1] == _LISTED - 1 and NOT_THE_WHOLE_LIST not in last
    if numbered == "an empty page after":
        assert _PLAIN_END.search(await ask(tool, **ours, page=9))

    text = await ask(tool, **plain, page=3)

    # The next rows of the list without the filter, as if the other one had never been opened. But it is said.
    assert listed(text) == listed(await ask(fresh(), **plain, page=3)) and listed(text)[-1] > _LISTED
    assert text.startswith(f"(Page 3 of the list without {arguments_text(**{k: v for k, v in ours.items() if k not in plain})} is counted")


def test_the_api_answers_as_before() -> None:
    """Its callers add the list's own arguments to a numbered page themselves (``listingArgs`` in the Node API)."""
    view = _view([_node_row(i) for i in range(200)], 100, 50, 200, depth=2)
    view.pagination.page, view.pagination.has_prev = 3, True

    text = render_navigation_view(view, 3)

    assert text.splitlines()[-1].endswith(
        'navigate(node_id="space-1", cursor="c150", depth=2) for more | navigate(node_id="space-1", page=2) to go back'
    )
    assert NOT_THE_WHOLE_LIST not in text and "limit=" not in text
