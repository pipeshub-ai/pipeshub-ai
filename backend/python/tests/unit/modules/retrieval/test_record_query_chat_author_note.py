"""The one line that withholds "exact" from an author question over a chat connector whose older records are not all linked
to their authors yet: until its backfill stamps it, a total over it is a lower bound and "none" is not known."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

from app.config.constants.arangodb import Connectors
from app.connectors.core.base.data_processor.chat_authors import CHAT_AUTHORS_VERSION
from app.modules.retrieval.entity_permissions import EntityAccessContext
from app.modules.retrieval.record_query import engine, policy
from app.modules.retrieval.record_query.model import RecordQuery
from tests.support.settle import settle

NOTE = [policy.CHAT_AUTHORS_NOT_ALL_READ]
NO_BOUND = [policy.CHAT_AUTHORS_NOT_ALL_READ_NO_BOUND]
AUTHOR = {"where": [{"person": {"role": "author", "ids": ["p1"]}}]}
NOBODY = {"where": [{"person": {"role": "author", "missing": True}}]}
BY_AUTHOR = {"group_by": {"person_role": "author"}}


def _context(**types: Connectors) -> EntityAccessContext:
    return EntityAccessContext(
        org_id="org-1", user_key="u-1", app_level_app_ids=frozenset(types), record_level_app_ids=frozenset(),
        record_group_ids=frozenset(), app_names={}, app_types={app: c.value for app, c in types.items()},
    )


def _graph(stamps: dict[str, int | None] | Exception | None = None) -> MagicMock:
    graph = MagicMock()
    graph.get_chat_author_stamps = AsyncMock(
        side_effect=stamps if isinstance(stamps, Exception) else None, return_value=stamps or {},
    )
    return graph


async def _note(query: dict, graph: MagicMock, *, wait_seconds: float = 5.0, **types: Connectors) -> list[str]:
    return await engine._chat_authors_not_all_read(graph, _context(**types), RecordQuery.model_validate(query), sorted(types),
                                                   wait_seconds=wait_seconds)


async def test_an_author_question_over_an_unstamped_chat_connector_is_at_least() -> None:
    for query in (AUTHOR, BY_AUTHOR):
        assert await _note(query, _graph({"s": None}), s=Connectors.SLACK_WORKSPACE) == NOTE
        assert await _note(query, _graph({"s": None}), s=Connectors.SLACK) == NOTE


async def test_a_stamped_chat_connector_says_nothing() -> None:
    graph = _graph({"s": CHAT_AUTHORS_VERSION, "t": CHAT_AUTHORS_VERSION})
    assert await _note(AUTHOR, graph, s=Connectors.SLACK_WORKSPACE, t=Connectors.SLACK) == []
    graph.get_chat_author_stamps.assert_awaited_once_with("org-1", ["s", "t"])


async def test_one_unstamped_connector_among_stamped_ones_is_at_least() -> None:
    graph = _graph({"s": CHAT_AUTHORS_VERSION, "t": None})
    assert await _note(AUTHOR, graph, s=Connectors.SLACK_WORKSPACE, t=Connectors.SLACK) == NOTE


async def test_a_failed_read_of_the_stamps_reads_as_not_stamped() -> None:
    assert await _note(AUTHOR, _graph(RuntimeError("down")), s=Connectors.SLACK_WORKSPACE) == NOTE


async def test_a_stalled_read_of_the_stamps_gives_up_in_its_share_of_the_deadline() -> None:
    # The read runs before the scan: a stalled store must not hold the question past its deadline.
    given_up = asyncio.Event()

    async def stalled(*_: object) -> dict:
        try:
            await asyncio.Event().wait()
        finally:
            given_up.set()
        return {}

    graph = MagicMock()
    graph.get_chat_author_stamps = stalled
    assert await settle(_note(AUTHOR, graph, wait_seconds=0.05, s=Connectors.SLACK_WORKSPACE)) == NOTE
    assert given_up.is_set()


async def test_another_role_or_another_connector_reads_nothing() -> None:
    graph = _graph()
    assert await _note({"where": [{"person": {"role": "involved", "ids": ["p1"]}}]}, graph, s=Connectors.SLACK_WORKSPACE) == []
    assert await _note({"where": [{"person": {"ids": ["p1"]}}]}, graph, s=Connectors.SLACK_WORKSPACE) == []
    assert await _note(AUTHOR, graph, g=Connectors.GOOGLE_MAIL) == []
    graph.get_chat_author_stamps.assert_not_awaited()


async def test_a_condition_an_unlinked_author_makes_true_has_no_bound() -> None:
    """A record whose author edge is not copied yet matches "nobody wrote it" and "not written by p1"; once copied it stops
    matching, so the count can fall: it is no lower bound."""
    unstamped = {"s": None}
    for query in (NOBODY, {"where": [{"not": {"person": {"role": "author", "ids": ["p1"]}}}]},
                  {"where": [{"any_of": [{"not": {"person": {"role": "author", "missing": False}}}, {"field": "source", "in": ["SLACK"]}]}]},
                  {"where": [AUTHOR["where"][0], {"not": {"person": {"role": "author", "ids": ["p2"]}}}]}):
        assert await _note(query, _graph(unstamped), s=Connectors.SLACK_WORKSPACE) == NO_BOUND, query
    for query in ({"where": [{"person": {"role": "author", "missing": False}}]},
                  {"where": [{"not": {"person": {"role": "author", "missing": True}}}]},
                  {"where": [{"not": {"not": AUTHOR["where"][0]}}]}):
        assert await _note(query, _graph(unstamped), s=Connectors.SLACK_WORKSPACE) == NOTE, query


async def test_a_source_or_record_type_every_record_must_have_leaves_the_chat_connector_out() -> None:
    graph = _graph({"s": None})
    for where in ({"field": "source", "in": [Connectors.GOOGLE_MAIL.value]}, {"field": "record_type", "in": ["MAIL"]}):
        query = {"where": [AUTHOR["where"][0], where]}
        assert await _note(query, graph, s=Connectors.SLACK_WORKSPACE, g=Connectors.GOOGLE_MAIL) == [], where
    graph.get_chat_author_stamps.assert_not_awaited()
    # Under any_of or not a source narrows nothing: the line stays.
    either = {"where": [AUTHOR["where"][0], {"any_of": [{"field": "source", "in": [Connectors.GOOGLE_MAIL.value]},
                                                         {"field": "record_type", "in": ["MAIL"]}]}]}
    assert await _note(either, _graph({"s": None}), s=Connectors.SLACK_WORKSPACE, g=Connectors.GOOGLE_MAIL) == NOTE
    slack = {"where": [AUTHOR["where"][0], {"field": "source", "in": [Connectors.SLACK_WORKSPACE.value]}]}
    assert await _note(slack, _graph({"s": None}), s=Connectors.SLACK_WORKSPACE, g=Connectors.GOOGLE_MAIL) == NOTE
