"""A page of ``navigate`` lists what lies directly under a node. Its total read as the size of the whole: "list every ticket of
the project" was answered with 191 of 250, the 59 sub-tasks below their stories left out. One line at the total now says so."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from app.agents.actions.knowledge_graph.models import NodeRef
from app.agents.actions.knowledge_graph.ops import people_args
from app.agents.actions.knowledge_graph.views import (
    cut_listing,
    render_navigation_view_with_ids,
)
from app.agents.agent_loop.knowledge_graph_policy import (
    KNOWLEDGE_GRAPH_POLICY_STATE_KEY,
    KnowledgeGraphPolicy,
)
from tests.unit.agents.actions.knowledge_graph.test_navigate_fits_the_model_window import (
    _tool,
)
from tests.unit.agents.actions.knowledge_graph.test_navigate_rows_complete import (
    _ROW_ID,
    _node_row,
    _stored_row,
    _view,
)

BELOW = "more lies below the rows with children"
WHOLE = "191 directly here; more lies below the rows with children: depth=2 lists it"


async def _listing(*, find_records: bool = True, parents: int = 3, **asked: Any) -> list[str]:  # noqa: ANN401
    """The lines of a project of 191 tickets, ``parents`` of them with sub-tasks."""
    tool, _ = _tool([_stored_row(i, 2 if i < parents else 1) for i in range(191)],
                    **{KNOWLEDGE_GRAPH_POLICY_STATE_KEY: KnowledgeGraphPolicy(record_query=find_records)})
    ok, text = await tool.navigate(**{"node_id": "space-1", **asked})
    assert ok, text
    return text.splitlines()


async def test_the_total_says_that_more_lies_below_and_what_counts_it() -> None:
    lines = await _listing()
    at = lines.index("Children 1-50 of 191:")
    # Above the heading: a listing is cut from its rows on, so the line stays with the total.
    assert lines[at - 2:at] == [f"{WHOLE}; to count, use knowledgegraph__find_records with container (nested ones included).", ""]
    assert sum(BELOW in line for line in lines) == 1


async def test_without_the_record_query_it_names_no_tool_that_is_not_offered() -> None:
    assert f"{WHOLE}." in await _listing(find_records=False)


@pytest.mark.parametrize(("parents", "asked"), [(0, {}), (3, {"depth": 2}), (3, {"page": 2})])
async def test_a_page_with_nothing_unlisted_below_its_rows_says_nothing(parents: int, asked: dict[str, Any]) -> None:
    assert not any(BELOW in line for line in await _listing(parents=parents, **asked))


async def test_people_are_listed_at_every_depth_so_nothing_is_said() -> None:
    named = people_args.PeopleArgs(clauses=[{"ids": ["p1"], "roles": ["author"]}])
    with patch.object(people_args, "author_ids_for", AsyncMock(return_value=named)):
        assert not any(BELOW in line for line in await _listing(people=[{"name": "Ann"}]))


def _page(**extra: Any) -> Any:  # noqa: ANN401
    rows = [_node_row(i) for i in range(20)]
    rows[0].has_children = True
    return _view(rows, 0, 20, 191, direct=True, count_call="", **extra)


def test_a_total_the_page_does_not_know_is_not_stated() -> None:
    text, _ = render_navigation_view_with_ids(_page(rows_filtered=True), 1)
    assert "Only what lies directly here; more lies below" in text and "191" not in text
    capped = _page()
    capped.pagination.total_capped = True
    assert "At least 191 directly here; more lies below" in render_navigation_view_with_ids(capped, 1)[0]


def test_projects_under_a_connector_are_not_counted_as_records() -> None:
    page = _page()
    page.current = NodeRef(id="app", name="Tracker", node_type="app", sub_type="JIRA", is_record=False)
    page.rows = [row.model_copy(update={"node_type": "recordGroup", "is_record": False, "has_children": True}) for row in page.rows]
    assert BELOW not in render_navigation_view_with_ids(page, 1)[0]


TEAMS_BELOW = (
    "3 directly here; a container with children may hold more containers (such as sub-teams), not listed here: "
    'navigate(node_id="app", node_types=["recordGroup"], depth=3) lists those too.'
)


def _teams(*, has_children: bool = True, direct: bool = True) -> Any:  # noqa: ANN401
    """The page of a connector whose three teams hold teams of their own."""
    rows = [_node_row(i).model_copy(update={"node_type": "recordGroup", "is_record": False, "has_children": has_children})
            for i in range(3)]
    page = _view(rows, 0, 3, 3, direct=direct, count_call="")
    page.current = NodeRef(id="app", name="Tracker", node_type="app", sub_type="LINEAR", is_record=False)
    return page


def test_the_top_containers_do_not_read_as_all_of_them() -> None:
    """"How many open issues does each team have?" was answered for three of six teams: the others lie inside the three."""
    lines = render_navigation_view_with_ids(_teams(), 1)[0].splitlines()
    at = lines.index("Children 1-3 of 3:")
    assert lines[at - 2:at] == [TEAMS_BELOW, ""]


@pytest.mark.parametrize("page", [_teams(has_children=False), _teams(direct=False)])
def test_containers_with_nothing_below_or_listed_at_every_depth_say_nothing(page: Any) -> None:  # noqa: ANN401
    assert "may hold more containers" not in render_navigation_view_with_ids(page, 1)[0]


def test_records_and_containers_side_by_side_are_both_spoken_of() -> None:
    page = _teams()
    page.rows = [page.rows[0], _node_row(7).model_copy(update={"has_children": True})]
    text = render_navigation_view_with_ids(page, 1)[0]
    assert text.count(BELOW) == 1 and text.count("may hold more containers") == 1 and text.count("directly here") == 1


def test_where_nobody_asked_for_the_line_the_listing_is_as_it_was() -> None:
    page = _page()
    page.count_call = None
    assert BELOW not in render_navigation_view_with_ids(page, 1)[0]


def test_a_listing_the_loop_cuts_keeps_the_line_and_whole_rows() -> None:
    text, _ = render_navigation_view_with_ids(_page(), 1)
    cut = cut_listing(text, 1_500)
    assert cut is not None and WHOLE in cut and 0 < len(_ROW_ID.findall(cut)) < 20
