"""A stopped count is a lower bound ("at least") only while no qualifier says the matches may be too many.

A negated or missing-author question over a chat source whose older records do not all name their authors yet counts
records an unlinked author would take out (``CHAT_AUTHORS_NOT_ALL_READ_NO_BOUND``): a scan that stops early must not
turn that total into "at least".
"""

from __future__ import annotations

import pytest

from app.agents.actions.knowledge_graph.ops import record_query as op
from app.modules.retrieval.record_query import engine
from app.modules.retrieval.record_query.model import (
    Group,
    RecordQuery,
    RecordQueryResult,
)
from app.modules.retrieval.record_query.policy import (
    CHAT_AUTHORS_NOT_ALL_READ,
    CHAT_AUTHORS_NOT_ALL_READ_NO_BOUND,
    SOURCES_LEFT_OUT,
    SOURCES_LEFT_OUT_NO_BOUND,
)

NOT_BY = {"where": [{"not": {"person": {"role": "author", "ids": ["p1"]}}}]}


def _render(query: dict, **result: object) -> str:
    return op.render(RecordQuery.model_validate(query), RecordQueryResult(**result))


@pytest.mark.parametrize("stopped", ["limit", "incomplete"])
def test_a_stopped_count_keeps_the_no_bound_line_and_says_no_at_least(stopped: str) -> None:
    text = _render(NOT_BY, total=1, approximate=True, stopped=stopped, not_exact=[CHAT_AUTHORS_NOT_ALL_READ_NO_BOUND])
    assert "at least 1" not in text
    assert CHAT_AUTHORS_NOT_ALL_READ_NO_BOUND in text
    assert "lower bound" not in text


def test_group_counts_of_a_stopped_count_say_no_at_least_either() -> None:
    query = {**NOT_BY, "group_by": {"field": "record_type"}}
    text = _render(query, total=3, approximate=True, stopped="limit", not_exact=[CHAT_AUTHORS_NOT_ALL_READ_NO_BOUND],
                   groups=[Group(key="MESSAGE", label="MESSAGE", count=3)])
    assert "MESSAGE: at least 3" not in text and "MESSAGE: 3" in text


def test_a_lower_bound_qualifier_keeps_at_least_when_the_count_stops() -> None:
    text = _render({"where": [{"person": {"role": "author", "ids": ["p1"]}}]}, total=4, approximate=True,
                   stopped="limit", not_exact=[CHAT_AUTHORS_NOT_ALL_READ])
    assert "Total: at least 4" in text


@pytest.mark.parametrize("stopped", [None, "limit", "incomplete"])
def test_a_source_left_out_beside_it_says_no_at_least(stopped: str | None) -> None:
    """A source that was not read could only add to the count; the line beside it says that it may also fall."""
    counted = {"total": 9, "checked_all": True, "approximate": stopped is not None, "stopped": stopped}
    both = engine._saying_left_out(RecordQueryResult(**counted, not_exact=[CHAT_AUTHORS_NOT_ALL_READ_NO_BOUND]))
    text = op.render(RecordQuery.model_validate(NOT_BY), both)
    assert SOURCES_LEFT_OUT_NO_BOUND in text and CHAT_AUTHORS_NOT_ALL_READ_NO_BOUND in text
    assert "at least" not in text and "lower bound" not in text
    alone = op.render(RecordQuery.model_validate(NOT_BY), engine._saying_left_out(RecordQueryResult(**counted)))
    assert SOURCES_LEFT_OUT in alone and SOURCES_LEFT_OUT_NO_BOUND not in alone
