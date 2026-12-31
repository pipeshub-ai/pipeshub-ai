"""The one line that withholds "exact" from a person question commenters may answer, while a connector in scope may
hold commenters it has not written."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import Connectors
from app.connectors.core.base.data_processor import commenters as commenters_module
from app.connectors.core.base.data_processor.commenters import (
    COMMENTERS_BACKFILL_VERSION,
)
from app.modules.retrieval.entity_permissions import EntityAccessContext
from app.modules.retrieval.record_query import engine, policy
from app.modules.retrieval.record_query.model import RecordQuery

NOTE = [policy.COMMENTERS_NOT_ALL_READ]


def _context(**types: Connectors) -> EntityAccessContext:
    return EntityAccessContext(
        org_id="org-1", user_key="u-1", app_level_app_ids=frozenset(types), record_level_app_ids=frozenset(),
        record_group_ids=frozenset(), app_names={}, app_types={app: c.value for app, c in types.items()},
    )


def _graph(stamps: dict[str, int | None] | Exception | None = None) -> MagicMock:
    graph = MagicMock()
    graph.get_commenter_backfill_stamps = AsyncMock(
        side_effect=stamps if isinstance(stamps, Exception) else None, return_value=stamps or {},
    )
    return graph


async def _note(query: dict, graph: MagicMock, **types: Connectors) -> list[str]:
    return await engine._commenters_not_all_read(graph, _context(**types), RecordQuery.model_validate(query),
                                                 sorted(types))


BY_ROLE = {"where": [{"person": {"role": "commenter", "ids": ["p1"]}}]}
NO_ROLE = {"where": [{"person": {"ids": ["p1"]}}]}
OTHER_ROLE = {"where": [{"person": {"role": "assignee", "ids": ["p1"]}}]}
ANYONE = {"where": [{"person": {"role": "commenter", "missing": True}}]}


@pytest.fixture(autouse=True)
def no_writers(monkeypatch: pytest.MonkeyPatch) -> None:
    # Each case names the writers it is about, whatever connectors the build lists.
    monkeypatch.setattr(commenters_module, "COMMENTER_WRITERS", frozenset())


@pytest.fixture
def writes_jira(no_writers: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(commenters_module, "COMMENTER_WRITERS", frozenset({Connectors.JIRA}))


async def test_another_role_or_no_person_says_nothing_and_reads_nothing() -> None:
    graph = _graph()
    assert await _note(OTHER_ROLE, graph, jira=Connectors.JIRA) == []
    assert await _note({"where": [{"field": "status", "in": ["OPEN"]}]}, graph, jira=Connectors.JIRA) == []
    graph.get_commenter_backfill_stamps.assert_not_awaited()


async def test_the_commenter_role_on_a_source_that_does_not_write_commenters_is_at_least() -> None:
    graph = _graph()
    assert await _note(BY_ROLE, graph, jira=Connectors.JIRA) == NOTE
    # A source that declares nothing may hold them too.
    assert await _note(BY_ROLE, graph, slack=Connectors.SLACK) == NOTE
    graph.get_commenter_backfill_stamps.assert_not_awaited()


async def test_the_commenter_role_on_sources_without_comments_is_exact() -> None:
    assert await _note(BY_ROLE, _graph(), mail=Connectors.GOOGLE_MAIL, kb=Connectors.KNOWLEDGE_BASE) == []


async def test_no_role_answers_as_before_while_no_source_writes_commenters() -> None:
    graph = _graph()
    assert await _note(NO_ROLE, graph, jira=Connectors.JIRA, slack=Connectors.SLACK) == []
    assert await _note({"where": [{"entity": {"type": "person", "id": "p1"}}]}, graph, jira=Connectors.JIRA) == []
    graph.get_commenter_backfill_stamps.assert_not_awaited()


async def test_whether_anyone_commented_over_a_writer_is_at_least_until_its_backfill_is_stamped(writes_jira: None) -> None:
    assert await _note(ANYONE, _graph({"jira": None}), jira=Connectors.JIRA) == NOTE
    assert await _note(ANYONE, _graph({"jira": COMMENTERS_BACKFILL_VERSION}), jira=Connectors.JIRA) == []
    # A stamp of an older backfill is not this one.
    assert await _note(ANYONE, _graph({"jira": COMMENTERS_BACKFILL_VERSION - 1}), jira=Connectors.JIRA) == NOTE


async def test_a_failed_read_of_the_stamps_says_the_answer_may_miss_commenters(writes_jira: None) -> None:
    assert await _note(ANYONE, _graph(RuntimeError("store down")), jira=Connectors.JIRA) == NOTE


@pytest.mark.parametrize("query", [NO_ROLE, {"where": [{"entity": {"type": "person", "id": "p1"}}]}],
                         ids=["person_in_no_role", "person_entity"])
async def test_a_person_named_in_no_role_over_a_writer_is_at_least_even_after_its_backfill(
    writes_jira: None, query: dict,
) -> None:
    # The person may be a record's commenter past MAX_COMMENTERS_PER_RECORD and hold no other role on it.
    graph = _graph({"jira": COMMENTERS_BACKFILL_VERSION})
    assert await _note(query, graph, jira=Connectors.JIRA) == NOTE
    graph.get_commenter_backfill_stamps.assert_not_awaited()


async def test_the_note_is_one_fixed_line_that_names_nothing() -> None:
    assert "{" not in policy.COMMENTERS_NOT_ALL_READ and policy.COMMENTERS_NOT_ALL_READ.startswith("at least")


async def test_whether_anyone_commented_is_at_least_while_a_source_may_hold_unread_commenters() -> None:
    graph = _graph()
    assert await _note(ANYONE, graph, jira=Connectors.JIRA) == NOTE
    assert await _note({"where": [{"person": {"role": "commenter", "missing": False}}]}, graph, slack=Connectors.SLACK) == NOTE
    assert await _note(ANYONE, graph, mail=Connectors.GOOGLE_MAIL) == []


async def test_a_named_commenter_over_a_writer_is_at_least_even_after_its_backfill(writes_jira: None) -> None:
    # A record keeps at most MAX_COMMENTERS_PER_RECORD edges; the store's filter drops one without the person's edge.
    graph = _graph({"jira": COMMENTERS_BACKFILL_VERSION})
    assert await _note(BY_ROLE, graph, jira=Connectors.JIRA) == NOTE
    graph.get_commenter_backfill_stamps.assert_not_awaited()
