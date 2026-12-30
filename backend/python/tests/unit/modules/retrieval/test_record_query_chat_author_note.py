"""The one line that withholds "exact" from an author question over a chat connector whose older records are not all linked
to their authors yet: until its backfill stamps it, a total over it is a lower bound and "none" is not known."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from app.config.constants.arangodb import Connectors
from app.connectors.core.base.data_processor.chat_authors import CHAT_AUTHORS_VERSION
from app.modules.retrieval.entity_permissions import EntityAccessContext
from app.modules.retrieval.record_query import engine, policy
from app.modules.retrieval.record_query.model import RecordQuery

NOTE = [policy.CHAT_AUTHORS_NOT_ALL_READ]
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


async def _note(query: dict, graph: MagicMock, **types: Connectors) -> list[str]:
    return await engine._chat_authors_not_all_read(graph, _context(**types), RecordQuery.model_validate(query), sorted(types))


async def test_an_author_question_over_an_unstamped_chat_connector_is_at_least() -> None:
    for query in (AUTHOR, NOBODY, BY_AUTHOR):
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


async def test_another_role_or_another_connector_reads_nothing() -> None:
    graph = _graph()
    assert await _note({"where": [{"person": {"role": "involved", "ids": ["p1"]}}]}, graph, s=Connectors.SLACK_WORKSPACE) == []
    assert await _note({"where": [{"person": {"ids": ["p1"]}}]}, graph, s=Connectors.SLACK_WORKSPACE) == []
    assert await _note(AUTHOR, graph, g=Connectors.GOOGLE_MAIL) == []
    graph.get_chat_author_stamps.assert_not_awaited()
