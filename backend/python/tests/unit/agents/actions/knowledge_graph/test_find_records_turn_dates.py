"""The turn's date bounds hold for ``knowledgegraph__find_records`` as they do for search: the exact query is
pushed down within them, a call's own dates only narrow them, and an argument cannot lift them."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agents.actions.knowledge_graph.ops import record_query as op
from app.agents.agent_loop.knowledge_graph_policy import (
    KNOWLEDGE_GRAPH_POLICY_STATE_KEY,
    KnowledgeGraphMode,
    KnowledgeGraphPolicy,
)
from app.modules.retrieval.entity_permissions import EntityAccessError
from app.modules.retrieval.record_query.model import RecordQuery, RecordQueryResult
from app.modules.retrieval.record_query.policy import SOURCES_LEFT_OUT
from app.modules.retrieval.record_query.pushdown import pushdown
from app.modules.retrieval.turn_filters import TURN_TIME_RANGE_STATE_KEY

DAY = 86_400_000
TURN = {"source_updated_after_ms": 10 * DAY, "source_updated_before_ms": 20 * DAY}


def _state(turn: dict[str, int] | None) -> dict[str, Any]:
    return {
        "graph_provider": MagicMock(),
        KNOWLEDGE_GRAPH_POLICY_STATE_KEY: KnowledgeGraphPolicy(mode=KnowledgeGraphMode.FULL, record_query=True),
        TURN_TIME_RANGE_STATE_KEY: turn,
    }


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    run = AsyncMock(return_value=RecordQueryResult(total=0))
    monkeypatch.setattr(op, "run_record_query", run)
    monkeypatch.setattr(op, "load_entity_access_context", AsyncMock(return_value=MagicMock(org_id="org", row_scopes=(), leaves_out=False)))
    monkeypatch.setattr(op, "cite_listed_records", AsyncMock(return_value={}))
    monkeypatch.setattr(op, "remember_record_ids", MagicMock())
    monkeypatch.setattr(op, "note_retrieved_by", MagicMock())
    return run


def _ran(engine: AsyncMock) -> RecordQuery:
    return engine.call_args.args[2]


async def test_a_dated_turn_bounds_a_query_that_names_no_date(engine: AsyncMock) -> None:
    await op.execute_find_records(_state(TURN), where=[{"field": "status", "in": ["OPEN"]}])
    assert pushdown(_ran(engine))["updated"] == [10 * DAY, 20 * DAY]


async def test_a_calls_own_dates_only_narrow_the_turn(engine: AsyncMock) -> None:
    await op.execute_find_records(_state(TURN), where=[{"field": "updated", "from": "1970-01-01", "to": "1970-01-16"}])
    start, end = pushdown(_ran(engine))["updated"]
    assert start == 10 * DAY and end == 16 * DAY - 1


async def test_a_turn_without_dates_changes_nothing(engine: AsyncMock) -> None:
    await op.execute_find_records(_state(None), where=[{"field": "status", "in": ["OPEN"]}])
    assert "updated" not in pushdown(_ran(engine)) and "created" not in pushdown(_ran(engine))


async def test_an_argument_cannot_lift_the_turns_dates(engine: AsyncMock) -> None:
    ok, _ = await op.execute_find_records(_state(TURN), turn_window={})
    assert ok is False
    engine.assert_not_called()


def test_each_date_holds_its_own_turn_bounds() -> None:
    query = RecordQuery.model_validate({"where": [{"field": "created", "from": "1970-01-05"}]})
    query.hold_to_turn_window({"source_created_before_ms": 30 * DAY, "source_updated_after_ms": 2 * DAY})
    pushed = pushdown(query)
    assert pushed["created"] == [4 * DAY, 30 * DAY] and pushed["updated"] == [2 * DAY, None]


async def test_an_empty_listing_by_the_caller_inside_the_turns_dates_is_not_no_role_at_all(engine: AsyncMock) -> None:
    # The caller holds roles, but none inside the dates: the empty answer is the dates', not a lack of roles.
    engine.side_effect = [RecordQueryResult(total=0), RecordQueryResult(total=3)]
    _, text = await op.execute_find_records(_state(TURN), where=[{"person": {"ids": ["me"]}}])
    assert op.CALLER_HOLDS_NONE_MSG not in text
    assert op.CALLER_HOLDS_OTHER_MSG.format(n=3) in text


async def test_without_turn_dates_a_listing_by_a_caller_with_no_role_still_says_so(engine: AsyncMock) -> None:
    _, text = await op.execute_find_records(_state(None), where=[{"person": {"ids": ["me"]}}])
    assert op.CALLER_HOLDS_NONE_MSG in text
    assert engine.call_count == 1


async def test_a_capped_count_of_the_callers_roles_is_reported_as_at_least(engine: AsyncMock) -> None:
    engine.side_effect = [RecordQueryResult(total=0), RecordQueryResult(total=20_000, approximate=True)]
    _, text = await op.execute_find_records(_state(TURN), where=[{"person": {"ids": ["me"]}}])
    assert op.CALLER_HOLDS_AT_LEAST_MSG.format(n=20_000) in text
    assert op.CALLER_HOLDS_OTHER_MSG.format(n=20_000) not in text


LEFT_OUT = {"sources_left_out": True, "not_exact": [SOURCES_LEFT_OUT]}


@pytest.mark.parametrize("dated", [False, True])
async def test_no_role_is_not_said_where_a_source_was_left_out(engine: AsyncMock, dated: bool) -> None:
    """With the turn's dates a second count asks for any role; without them the listing itself has asked it."""
    engine.side_effect = lambda *_, **__: RecordQueryResult(total=0, **LEFT_OUT)
    _, text = await op.execute_find_records(_state(TURN if dated else None), where=[{"person": {"ids": ["me"]}}])
    assert engine.call_count == 1 + dated
    assert "You hold" not in text and SOURCES_LEFT_OUT in text


async def test_no_role_is_not_said_where_the_count_of_roles_stopped(engine: AsyncMock) -> None:
    engine.side_effect = [RecordQueryResult(total=0), RecordQueryResult(total=0, approximate=True, stopped="incomplete")]
    _, text = await op.execute_find_records(_state(TURN), where=[{"person": {"ids": ["me"]}}])
    assert "You hold" not in text


@pytest.mark.parametrize(("listing", "said"), [
    ({}, op.CALLER_HOLDS_AT_LEAST_MSG),  # the sources it keeps to were all read, so none of the caller's records meets it
    (LEFT_OUT, op.CALLER_HOLDS_READ_MSG),
])
async def test_the_callers_roles_are_a_least_number_where_a_source_was_left_out(
    engine: AsyncMock, listing: dict[str, Any], said: str,
) -> None:
    engine.side_effect = [RecordQueryResult(total=0, **listing), RecordQueryResult(total=3, **LEFT_OUT)]
    _, text = await op.execute_find_records(_state(TURN), where=[{"person": {"ids": ["me"]}}])
    assert said.format(n=3) in text.splitlines()
    assert text.count("You hold") == 1


async def test_a_failed_caller_note_keeps_the_completed_empty_listing(engine: AsyncMock) -> None:
    engine.side_effect = [RecordQueryResult(total=0), EntityAccessError("Record query failed")]
    ok, text = await op.execute_find_records(_state(TURN), where=[{"person": {"ids": ["me"]}}])
    assert ok is True
    assert op.LOOKUP_FAILED_MSG not in text
