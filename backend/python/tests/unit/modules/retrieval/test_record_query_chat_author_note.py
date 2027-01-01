"""The one line that withholds "exact" from an author question over a chat connector whose older records are not all linked
to their authors yet: until its backfill stamps it, a total over it is a lower bound and "none" is not known."""
from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import Connectors
from app.connectors.core.base.data_processor.chat_authors import CHAT_AUTHORS_VERSION
from app.modules.retrieval.entity_permissions import EntityAccessContext
from app.modules.retrieval.record_query import engine, policy
from app.modules.retrieval.record_query.model import RecordQuery
from app.services.graph_db.common.record_query_rows import (
    CandidateKey,
    RecordCandidates,
)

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


def _graph(stamps: dict[str, int | None] | Exception | None = None,
           marked: list[str] | Exception | None = None) -> MagicMock:
    """``marked``: the candidates the author probe's scan answers (none when None), or what it raises."""
    graph = MagicMock()
    graph.get_chat_author_stamps = AsyncMock(
        side_effect=stamps if isinstance(stamps, Exception) else None, return_value=stamps or {},
    )
    graph.get_record_query_candidates = AsyncMock(
        side_effect=marked if isinstance(marked, Exception) else None,
        return_value=RecordCandidates([CandidateKey(i, 0) for i in (marked if isinstance(marked, list) else [])]),
    )
    return graph


@pytest.fixture(autouse=True)
def readable(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    """The records the access check admits; the probe asks it about every candidate."""
    ids: set[str] = set()

    async def admit(_graph: object, _context: object, keys: object) -> MagicMock:
        return MagicMock(ids=[k for k in keys if k in ids])

    monkeypatch.setattr(engine, "admit", admit)
    return ids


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
    async def stalled(*_: object) -> dict:
        await asyncio.sleep(30)
        return {}

    graph = MagicMock()
    graph.get_chat_author_stamps = stalled
    started = time.monotonic()
    assert await _note(AUTHOR, graph, wait_seconds=0.05, s=Connectors.SLACK_WORKSPACE) == NOTE
    # wall-clock-ok: the stalled read is 30 s, its share of the deadline is 0.05 s
    assert time.monotonic() - started < 5


async def test_another_role_or_another_connector_reads_nothing() -> None:
    graph = _graph()
    assert await _note({"where": [{"person": {"role": "involved", "ids": ["p1"]}}]}, graph, s=Connectors.SLACK_WORKSPACE) == []
    assert await _note({"where": [{"person": {"role": "assignee", "ids": ["p1"]}}]}, graph, s=Connectors.SLACK_WORKSPACE) == []
    assert await _note(AUTHOR, graph, g=Connectors.GOOGLE_MAIL) == []
    graph.get_chat_author_stamps.assert_not_awaited()


NO_ROLE = {"where": [{"person": {"ids": ["p1"]}}]}
STAMPED = {"s": CHAT_AUTHORS_VERSION}


@pytest.mark.parametrize("query", [AUTHOR, NO_ROLE, {"where": [{"entity": {"type": "person", "id": "p1"}}]}],
                         ids=["author_role", "person_in_no_role", "person_entity"])
async def test_a_named_person_over_a_stamped_chat_connector_is_exact_when_no_readable_record_is_marked(query: dict) -> None:
    graph = _graph(STAMPED)
    assert await _note(query, graph, s=Connectors.SLACK_WORKSPACE) == []
    (call,) = graph.get_record_query_candidates.await_args_list
    pushed = call.kwargs["pushdown"]
    # The question's own scan with its people dropped, over chat records and the marked ones.
    assert pushed["partial_mark"] == "authorsPartial" and pushed["record_types"] == ["MESSAGE"]
    assert "people" not in pushed and "entities" not in pushed
    assert call.kwargs["connector_ids"] == ["s"]


@pytest.mark.parametrize("query", [AUTHOR, NO_ROLE], ids=["author_role", "person_in_no_role"])
async def test_a_marked_chat_record_the_asker_can_open_says_at_least(query: dict, readable: set[str]) -> None:
    """A burst past the cap, or whose writer's person node failed: the named author's edge may be the one missing."""
    readable.add("r-open")
    graph = _graph(STAMPED, marked=["r-hidden", "r-open"])
    assert await _note(query, graph, s=Connectors.SLACK_WORKSPACE) == NOTE


async def test_a_marked_chat_record_the_asker_cannot_open_changes_nothing() -> None:
    assert await _note(NO_ROLE, _graph(STAMPED, marked=["r-hidden"]), s=Connectors.SLACK_WORKSPACE) == []


async def test_a_failed_probe_says_the_line() -> None:
    assert await _note(AUTHOR, _graph(STAMPED, marked=RuntimeError("store down")), s=Connectors.SLACK_WORKSPACE) == NOTE


async def test_a_named_person_before_the_stamp_is_at_least_without_a_probe() -> None:
    """An old record with no mark is "at least" until the backfill has found every chat record marked."""
    for stamp in (None, CHAT_AUTHORS_VERSION - 1):
        graph = _graph({"s": stamp})
        assert await _note(NO_ROLE, graph, s=Connectors.SLACK_WORKSPACE) == NOTE
        graph.get_record_query_candidates.assert_not_awaited()


async def test_a_grouping_over_a_stamped_connector_reads_no_probe() -> None:
    """A grouping reads each row's own mark."""
    graph = _graph(STAMPED, marked=RuntimeError("never asked"))
    assert await _note(BY_AUTHOR, graph, s=Connectors.SLACK_WORKSPACE) == []
    graph.get_record_query_candidates.assert_not_awaited()


async def test_nobody_wrote_it_over_a_stamped_connector_is_not_exact_when_a_readable_record_is_marked(readable: set[str]) -> None:
    """A marked record without its writer's edge matches "nobody wrote it" and stops matching once linked: no bound."""
    assert await _note(NOBODY, _graph(STAMPED), s=Connectors.SLACK_WORKSPACE) == []
    readable.add("r-open")
    assert await _note(NOBODY, _graph(STAMPED, marked=["r-open"]), s=Connectors.SLACK_WORKSPACE) == NO_BOUND


async def test_a_question_about_record_types_that_are_not_chat_reads_no_probe() -> None:
    graph = _graph(STAMPED, marked=RuntimeError("never asked"))
    query = {"where": [{"person": {"ids": ["p1"]}}, {"field": "record_type", "in": ["FILE"]}]}
    assert await _note(query, graph, s=Connectors.SLACK_WORKSPACE) == []
    graph.get_record_query_candidates.assert_not_awaited()


async def test_the_note_is_one_fixed_line_that_names_nothing() -> None:
    assert "{" not in policy.CHAT_AUTHORS_NOT_ALL_READ and policy.CHAT_AUTHORS_NOT_ALL_READ.startswith("at least")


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


async def test_the_author_probe_takes_at_most_a_part_of_the_query_time() -> None:
    # Like the commenter probe: it only decides a note, so it never takes the time the answer's own scan needs.
    graph = _graph(STAMPED)
    await engine._chat_authors_not_all_read(graph, _context(s=Connectors.SLACK_WORKSPACE), RecordQuery.model_validate(AUTHOR),
                                            ["s"], wait_seconds=5.0, deadline=engine.clock.monotonic() + 40.0)
    (call,) = graph.get_record_query_candidates.await_args_list
    assert call.kwargs["timeout_seconds"] <= engine.PROBE_WAIT_SECONDS + engine._SERVER_GRACE_SECONDS
