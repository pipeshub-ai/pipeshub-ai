"""The one line that withholds "exact" from a person question commenters may answer, while a connector in scope may
hold commenters it has not written."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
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
from app.services.graph_db.common.record_query_rows import (
    CandidateKey,
    RecordCandidates,
)
from tests.support.settle import settle

NOTE = [policy.COMMENTERS_NOT_ALL_READ]


def _context(**types: Connectors) -> EntityAccessContext:
    return EntityAccessContext(
        org_id="org-1", user_key="u-1", app_level_app_ids=frozenset(types), record_level_app_ids=frozenset(),
        record_group_ids=frozenset(), app_names={}, app_types={app: c.value for app, c in types.items()},
    )


def _graph(stamps: dict[str, int | None] | Exception | None = None,
           marked: list[str] | Exception | None = None) -> MagicMock:
    """``marked``: the candidates the commenter probe's scan answers (none when None), or what it raises."""
    graph = MagicMock()
    graph.get_commenter_backfill_stamps = AsyncMock(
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


@pytest.mark.parametrize("query", [NO_ROLE, {"where": [{"entity": {"type": "person", "id": "p1"}}]}, BY_ROLE],
                         ids=["person_in_no_role", "person_entity", "commenter_role"])
async def test_a_named_person_over_stamped_writers_is_exact_when_no_readable_record_is_marked(
    writes_jira: None, query: dict,
) -> None:
    graph = _graph({"jira": COMMENTERS_BACKFILL_VERSION})
    assert await _note(query, graph, jira=Connectors.JIRA) == []
    (call,) = graph.get_record_query_candidates.await_args_list
    pushed = call.kwargs["pushdown"]
    # The question's scan with its people dropped, over the writer's comment-bearing types and the marked records.
    assert pushed["partial_mark"] == "commentersPartial" and pushed["record_types"] == ["TICKET"]
    assert "people" not in pushed and "entities" not in pushed
    assert call.kwargs["connector_ids"] == ["jira"]


@pytest.mark.parametrize("query", [NO_ROLE, BY_ROLE], ids=["person_in_no_role", "commenter_role"])
async def test_a_marked_record_the_asker_can_open_says_at_least(writes_jira: None, query: dict, readable: set[str]) -> None:
    readable.add("r-open")
    graph = _graph({"jira": COMMENTERS_BACKFILL_VERSION}, marked=["r-hidden", "r-open"])
    assert await _note(query, graph, jira=Connectors.JIRA) == NOTE


async def test_a_marked_record_the_asker_cannot_open_changes_nothing(writes_jira: None) -> None:
    graph = _graph({"jira": COMMENTERS_BACKFILL_VERSION}, marked=["r-hidden"])
    assert await _note(NO_ROLE, graph, jira=Connectors.JIRA) == []


async def test_a_failed_probe_says_the_line(writes_jira: None) -> None:
    graph = _graph({"jira": COMMENTERS_BACKFILL_VERSION}, marked=RuntimeError("store down"))
    assert await _note(NO_ROLE, graph, jira=Connectors.JIRA) == NOTE


async def test_a_probe_that_reads_past_its_ceiling_without_a_readable_record_says_the_line(writes_jira: None) -> None:
    graph = _graph({"jira": COMMENTERS_BACKFILL_VERSION})
    graph.get_record_query_candidates = AsyncMock(return_value=RecordCandidates([CandidateKey("r-hidden", 0)], capped=True))
    assert await _note(NO_ROLE, graph, jira=Connectors.JIRA) == NOTE
    caps = [c.kwargs["scan_cap"] for c in graph.get_record_query_candidates.await_args_list]
    assert caps[0] == engine.PROBE_SCAN_CAP and caps[-1] == engine.PROBE_CANDIDATE_CEILING


async def test_a_question_about_types_that_show_no_comments_reads_no_probe(writes_jira: None) -> None:
    graph = _graph({"jira": COMMENTERS_BACKFILL_VERSION}, marked=RuntimeError("never asked"))
    query = {"where": [{"person": {"ids": ["p1"]}}, {"field": "record_type", "in": ["FILE"]}]}
    assert await _note(query, graph, jira=Connectors.JIRA) == []
    graph.get_record_query_candidates.assert_not_awaited()


@pytest.mark.parametrize("query", [NO_ROLE, BY_ROLE], ids=["person_in_no_role", "commenter_role"])
async def test_a_named_person_before_the_stamp_is_at_least_without_a_probe(writes_jira: None, query: dict) -> None:
    graph = _graph({"jira": COMMENTERS_BACKFILL_VERSION - 1})
    assert await _note(query, graph, jira=Connectors.JIRA) == NOTE
    graph.get_record_query_candidates.assert_not_awaited()


async def test_another_role_never_carries_the_line(writes_jira: None) -> None:
    graph = _graph({"jira": None}, marked=["r"])
    assert await _note(OTHER_ROLE, graph, jira=Connectors.JIRA) == []


async def test_the_note_is_one_fixed_line_that_names_nothing() -> None:
    assert "{" not in policy.COMMENTERS_NOT_ALL_READ and policy.COMMENTERS_NOT_ALL_READ.startswith("at least")


async def test_whether_anyone_commented_is_at_least_while_a_source_may_hold_unread_commenters() -> None:
    graph = _graph()
    assert await _note(ANYONE, graph, jira=Connectors.JIRA) == NOTE
    assert await _note({"where": [{"person": {"role": "commenter", "missing": False}}]}, graph, slack=Connectors.SLACK) == NOTE
    assert await _note(ANYONE, graph, mail=Connectors.GOOGLE_MAIL) == []


async def test_a_slow_probe_stops_at_its_own_budget_and_says_the_line(
    writes_jira: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The probe only decides a note: an access check slower than its budget must leave the query's time to its scan.
    monkeypatch.setattr(engine, "PROBE_WAIT_SECONDS", 0.05)

    never = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow_admit(_graph: object, _context: object, keys: object) -> MagicMock:
        try:
            await never.wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return MagicMock(ids=list(keys))

    # The bound the probe arms, read from the call rather than timed: a loaded host can delay the cancel by any amount,
    # but not change what the probe asked for. ``settle`` only ends a hang.
    armed: list[float] = []
    real_timeout = asyncio.timeout

    def timeout(delay: float | None) -> object:
        armed.append(delay)
        return real_timeout(delay)

    monkeypatch.setattr(engine, "asyncio", SimpleNamespace(**{**vars(asyncio), "timeout": timeout}))
    monkeypatch.setattr(engine, "admit", slow_admit)
    graph = _graph({"jira": COMMENTERS_BACKFILL_VERSION}, marked=["r-1"])
    assert await settle(_note(NO_ROLE, graph, jira=Connectors.JIRA)) == NOTE
    assert cancelled.is_set()
    (delay,) = armed
    assert 0.0 <= delay <= 0.05


@pytest.mark.parametrize(("left", "most"), [(40.0, 2.0), (4.0, 1.0)], ids=["long_query", "short_query"])
async def test_the_probe_takes_at_most_a_part_of_the_query_time(writes_jira: None, left: float, most: float) -> None:
    graph = _graph({"jira": COMMENTERS_BACKFILL_VERSION})
    deadline = engine.clock.monotonic() + left
    await engine._commenters_not_all_read(graph, _context(jira=Connectors.JIRA), RecordQuery.model_validate(NO_ROLE),
                                          ["jira"], deadline=deadline)
    (call,) = graph.get_record_query_candidates.await_args_list
    assert call.kwargs["timeout_seconds"] <= most + engine._SERVER_GRACE_SECONDS
