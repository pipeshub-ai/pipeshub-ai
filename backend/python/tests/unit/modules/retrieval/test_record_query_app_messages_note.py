"""The one line that withholds "exact" from a question on who posted, over a connector whose syncs left out the records
only apps posted: what a stored record says is exact, but those records are not there."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.modules.retrieval.entity_permissions import (
    EntityAccessContext,
    _load_access_context,
)
from app.modules.retrieval.record_query import engine, policy
from app.modules.retrieval.record_query.model import RecordQuery

NOTE = [policy.APP_MESSAGES_NOT_INDEXED]


def _context(skipping: frozenset[str]) -> EntityAccessContext:
    return EntityAccessContext(org_id="org-1", user_key="u-1", app_level_app_ids=frozenset({"s", "t"}),
                               record_level_app_ids=frozenset(), record_group_ids=frozenset(), app_names={},
                               apps_skipping_app_messages=skipping)


@pytest.mark.parametrize("query", [
    {"where": [{"field": "writer_kind", "in": ["HUMAN"]}]},
    {"where": [{"field": "posting_app", "in": ["Deploy Bot"]}]},
    {"group_by": {"field": "writer_kind"}},
    {"group_by": {"field": "posting_app"}},
    {"where": [{"not": {"field": "writer_kind", "in": ["APP"]}}]},
    {"describe": ["posting_app"]},
    {"describe": ["writer_kind"]},
])
def test_a_question_on_who_posted_over_a_skipping_connector_is_not_exact(query: dict) -> None:
    assert engine._app_messages_not_indexed(_context(frozenset({"s"})), RecordQuery.model_validate(query), ["s", "t"]) == NOTE


def test_no_line_for_another_question_another_connector_or_none_skipping() -> None:
    who = RecordQuery.model_validate({"group_by": {"field": "writer_kind"}})
    other = RecordQuery.model_validate({"where": [{"field": "in_thread", "in": ["TRUE"]}]})
    assert engine._app_messages_not_indexed(_context(frozenset({"s"})), other, ["s"]) == []
    assert engine._app_messages_not_indexed(_context(frozenset({"s"})), who, ["t"]) == []
    assert engine._app_messages_not_indexed(_context(frozenset()), who, ["s", "t"]) == []


def test_a_skipping_connector_the_question_filters_out_adds_no_line() -> None:
    """The workspace connector skipped app messages, the personal one did not: a question on the personal one alone
    (its source, or a record type no chat connector writes) is exact."""
    context = EntityAccessContext(org_id="org-1", user_key="u-1", app_level_app_ids=frozenset({"w", "p"}),
                                  record_level_app_ids=frozenset(), record_group_ids=frozenset(), app_names={},
                                  app_types={"w": "SLACK WORKSPACE", "p": "SLACK"},
                                  apps_skipping_app_messages=frozenset({"w"}))
    def ask(where: list[dict]) -> list[str]:
        query = RecordQuery.model_validate({"where": where, "group_by": {"field": "writer_kind"}})
        return engine._app_messages_not_indexed(context, query, ["w", "p"])
    assert ask([{"field": "source", "in": ["SLACK"]}]) == []
    assert ask([{"field": "record_type", "in": ["TICKET"]}]) == []
    assert ask([{"field": "source", "in": ["SLACK WORKSPACE"]}]) == NOTE
    assert ask([]) == NOTE


async def test_the_access_context_carries_the_connectors_that_skipped_app_messages() -> None:
    graph = MagicMock()
    graph.get_entity_access_context = AsyncMock(return_value={"user_key": "u-1", "record_group_ids": [], "apps": [
        {"id": "s", "type": "SLACK WORKSPACE", "appMessagesSkipped": True},
        {"id": "t", "type": "SLACK WORKSPACE", "appMessagesSkipped": None},
        {"id": "k", "type": "SLACK WORKSPACE"},
    ]})
    context = await _load_access_context(graph, "org-1", "user-1", (), frozenset())
    assert context.apps_skipping_app_messages == frozenset({"s"})


@pytest.mark.parametrize("stopped", ["limit", "incomplete"])
def test_a_count_that_stopped_early_still_says_app_messages_are_not_indexed(stopped: str) -> None:
    """A stopped count drops the qualifiers about how far it got; this one says what the source holds."""
    from app.agents.actions.knowledge_graph.ops.record_query import _total_note
    from app.modules.retrieval.record_query.model import RecordQueryResult
    result = RecordQueryResult(total=3, approximate=True, stopped=stopped, not_exact=list(NOTE))
    assert policy.APP_MESSAGES_NOT_INDEXED in _total_note(result, "exact")
    assert policy.APP_MESSAGES_NOT_INDEXED in _total_note(
        result.model_copy(update={"not_exact": [*NOTE, policy.CHAT_AUTHORS_NOT_ALL_READ_NO_BOUND]}), "exact")


def test_a_count_that_stopped_before_any_match_still_says_app_messages_are_not_indexed() -> None:
    from app.agents.actions.knowledge_graph.ops.record_query import render
    from app.modules.retrieval.record_query.model import RecordQueryResult
    query = RecordQuery.model_validate({"group_by": {"field": "writer_kind"}})
    result = RecordQueryResult(total=0, approximate=True, stopped="incomplete", stopped_before_any=True, not_exact=list(NOTE))
    assert policy.APP_MESSAGES_NOT_INDEXED in render(query, result)
