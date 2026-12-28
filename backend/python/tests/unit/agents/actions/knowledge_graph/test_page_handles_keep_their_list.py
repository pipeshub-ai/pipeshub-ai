"""A handle goes on with the list it was printed for, filters included. The knowledge hub's own cursor carries them; a
handle is six characters, so the run keeps its list, and every printed call names it for a later question.

The worst case is built on purpose: a filtered list that is the first part of the whole one, as "modified since" is with
the newest first. The row a handle names then stands at the same place in both, and only the filters tell them apart."""

from __future__ import annotations

import ast
import re
from dataclasses import replace
from itertools import chain, cycle, repeat
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agents.actions.knowledge_graph.ops import listing
from app.agents.actions.knowledge_graph.ops.page_handles import PAGE_HANDLES_KEY
from app.agents.actions.knowledge_graph.views import (
    NOT_THE_WHOLE_LIST,
    render_navigation_view,
)
from harness_core.context.results import result_batch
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
    "people": ({"people": _ME}, {"author": "uk1"}, {"author": "someone"}),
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
        past = await _call(tool, window=_WHOLE_PAGES, **of_records, page=9)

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
        third = await _files_text(_budgets(), **_printed(second))
        assert _files_listed(second) == list(range(50, 100)) and _files_listed(third)[0] == 100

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

    async def test_is_another_one_under_the_turns_people(self) -> None:
        call = _printed(await _files_text(_budgets(), source_ids=["conn-jira"], limit=50))
        of_someone = {"filters": {"people": [{"roles": ["author"], "ids": ["p1"]}]}}

        refused = await _files_text(_budgets(**of_someone), **call)

        assert "cannot go on" in refused and _printed(refused) == {"source_ids": ["conn-jira"], "limit": 50}

    async def test_with_rows_left_out_of_it_is_started_again_by_its_own_call(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Such a list goes by page numbers, so a handle can only be of the list without that limit."""
        call = _printed(await _files_text(_budgets(), source_ids=["conn-jira"], limit=50, query="budget"))
        plan = listing.plan_listing

        async def bounded(*args: object, **kwargs: object) -> listing.ScopedListing:
            return replace(await plan(*args, **kwargs), inside=AsyncMock(side_effect=set))

        monkeypatch.setattr(listing, "plan_listing", bounded)

        refused = await _files_text(_budgets(), **call)
        assert "cannot go on" in refused and _printed(refused) == {"query": "budget", "source_ids": ["conn-jira"], "limit": 50}
        # Its own pages name the list as well.
        first = await _files_text(_budgets(), **_printed(refused))
        assert _printed(first) == {**_printed(refused), "page": 2}
        assert _files_listed(await _files_text(_budgets(), **_printed(first))) == list(range(50, 100))


def test_the_api_answers_as_before() -> None:
    """Its callers add the list's own arguments to a numbered page themselves (``listingArgs`` in the Node API)."""
    view = _view([_node_row(i) for i in range(200)], 100, 50, 200, depth=2)
    view.pagination.page, view.pagination.has_prev = 3, True

    text = render_navigation_view(view, 3)

    assert text.splitlines()[-1].endswith(
        'navigate(node_id="space-1", cursor="c150", depth=2) for more | navigate(node_id="space-1", page=2) to go back'
    )
    assert NOT_THE_WHOLE_LIST not in text and "limit=" not in text
