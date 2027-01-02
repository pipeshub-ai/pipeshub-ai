"""``knowledgegraph__find_records`` (``ops/record_query.py``): the policy gate,
query errors, and what the model reads back."""

from __future__ import annotations

import asyncio
import gc
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agents.actions.knowledge_graph.ops import record_query as op
from app.agents.actions.knowledge_graph.ops.entity_filters import LIMITED_SCOPE_NOTE
from app.agents.agent_loop.knowledge_graph_policy import (
    KNOWLEDGE_GRAPH_POLICY_STATE_KEY,
    KnowledgeGraphMode,
    KnowledgeGraphPolicy,
)
from app.modules.agents.privacy.ledger import (
    UNNAMED_STATE_KEY,
    LabelLedger,
    bind_ledger,
)
from app.modules.retrieval.entity_permissions import EntityAccessError
from app.modules.retrieval.record_query.engine import QueryNotRunnable
from app.modules.retrieval.record_query.model import Group, RecordQueryResult


def _state(mode: KnowledgeGraphMode = KnowledgeGraphMode.FULL, *, record_query: bool = True) -> dict[str, Any]:
    return {
        "graph_provider": MagicMock(),
        KNOWLEDGE_GRAPH_POLICY_STATE_KEY: KnowledgeGraphPolicy(mode=mode, record_query=record_query),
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


async def test_without_the_flag_it_refuses_and_queries_nothing(engine: AsyncMock) -> None:
    ok, text = await op.execute_find_records(_state(record_query=False))
    assert (ok, text) == (False, op.NOT_ENABLED_MSG)
    engine.assert_not_called()


async def test_an_invalid_query_names_what_exists(engine: AsyncMock) -> None:
    ok, text = await op.execute_find_records(_state(), where=[{"field": "colour", "in": ["red"]}])
    assert ok is False and "fields: amount" in text
    engine.assert_not_called()


@pytest.mark.parametrize("args", [
    {"where": [{"person": {"role": "assignee", "ids": ["p1"]}}]},
    {"group_by": {"organization": True}},
])
async def test_the_taxonomy_mode_takes_no_people_or_organisations(engine: AsyncMock, args: dict) -> None:
    ok, text = await op.execute_find_records(_state(KnowledgeGraphMode.TAXONOMY), **args)
    assert (ok, text) == (False, op.PEOPLE_NOT_ALLOWED_MSG)
    engine.assert_not_called()


async def test_describing_a_record_type_alone_reads_no_graph(engine: AsyncMock, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(op, "load_entity_access_context", AsyncMock(side_effect=EntityAccessError("down")))
    ok, text = await op.execute_find_records(_state(), describe=["MAIL"])
    assert (ok, text) == (True, op.type_fields_guide("MAIL"))
    engine.assert_not_called()


@pytest.mark.parametrize("args", [
    {"describe": ["MAIL", "status"]}, {"describe": ["MAIL"], "limit": 5},
    {"describe": ["MAIL"], "where": [{"field": "record_type", "in": ["MAIL"]}]},
    {"describe": ["MAIL"], "group_by": {"field": "status"}},
])
async def test_a_type_described_beside_a_question_of_records_runs_the_query(engine: AsyncMock, args: dict) -> None:
    await op.execute_find_records(_state(), **args)
    engine.assert_called_once()


async def test_a_failed_lookup_is_an_error_not_zero(engine: AsyncMock) -> None:
    engine.side_effect = EntityAccessError("down")
    ok, text = await op.execute_find_records(_state())
    assert (ok, text) == (False, op.LOOKUP_FAILED_MSG)


async def test_only_a_lookup_that_was_made_says_it_may_tell_of_unnamed_sources(
    engine: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _state()
    await op.execute_find_records(state)
    assert state[UNNAMED_STATE_KEY] is True
    monkeypatch.setattr(op, "load_entity_access_context", AsyncMock(side_effect=EntityAccessError("down")))
    state = _state()
    assert await op.execute_find_records(state) == (False, op.LOOKUP_FAILED_MSG)
    assert UNNAMED_STATE_KEY not in state
    engine.assert_called_once()


async def _fails_after_the_search_ran(*_args: Any, **_kwargs: Any) -> list[str]:  # noqa: ANN401
    await asyncio.sleep(0)  # the recall search runs here and fails: the state has no retrieval service
    raise QueryNotRunnable("too broad")


async def test_a_call_failing_after_the_engine_leaves_no_recall_search_error_unread(
    engine: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(op, "_caller_note", _fails_after_the_search_ran)
    unread: list[dict[str, Any]] = []
    asyncio.get_running_loop().set_exception_handler(lambda _loop, context: unread.append(context))

    ok, text = await op.execute_find_records(_state(), where=[{"field": "status", "in": ["OPEN"]}])
    gc.collect()

    assert (ok, text) == (False, "too broad")
    assert unread == []


async def test_the_total_comes_first_and_rows_are_remembered_for_citing(engine: AsyncMock) -> None:
    engine.return_value = RecordQueryResult(
        total=21, groups=[Group(key="ravi", label="Ravi Shankar", count=13)], unknown={"status": 2},
        rows=[{"title": "Zendesk #5007", "record_id": "r1"}], next_cursor="1",
    )
    ok, text = await op.execute_find_records(
        _state(), where=[{"field": "status", "in": ["OPEN"]}], group_by={"person_role": "assignee"}, limit=1,
    )
    lines = text.splitlines()
    assert ok and lines[0] == "Total: 21 matching records you can open (exact)"
    assert '"field":"status"' in lines[1] and "- Ravi Shankar: 13" in text
    assert "2 with status unknown" in text and "lack status" not in text and 'cursor="1"' in text
    op.remember_record_ids.assert_called_once()


async def test_an_approximate_total_says_so_and_how_to_narrow(engine: AsyncMock) -> None:
    engine.return_value = RecordQueryResult(total=20000, approximate=True)
    _, text = await op.execute_find_records(_state(), limit=0)
    assert text.startswith("Total: at least 20000") and "narrower condition" in text


@pytest.mark.parametrize("approximate", [True, False])
async def test_rows_of_a_stopped_scan_are_not_presented_as_the_newest_overall(
    engine: AsyncMock, approximate: bool,
) -> None:
    # A capped scan stops at an arbitrary set of matches: its newest row need not be the newest match.
    engine.return_value = RecordQueryResult(
        total=20000 if approximate else 2, approximate=approximate,
        rows=[{"title": "Zendesk #5007", "record_id": "r1"}, {"title": "Zendesk #12", "record_id": "r2"}],
    )
    _, text = await op.execute_find_records(_state(), where=[{"field": "status", "in": ["OPEN"]}], limit=2)
    (records,) = [line for line in text.splitlines() if line.startswith("Records 1-2 of")]
    assert ("not necessarily the newest overall" in records) is approximate


@pytest.mark.parametrize("cursor", ["WyJuZXdlc3QiLDEsInIxIl0", None])
async def test_a_page_that_stopped_says_the_list_is_not_finished(engine: AsyncMock, cursor: str | None) -> None:
    # C19: a continuation stopped at its deadline must never read as the end of the list.
    engine.return_value = RecordQueryResult(
        total=40, approximate=True, stopped="incomplete", page_stopped=True, next_cursor=cursor,
        rows=[{"title": "PA-1858", "record_id": "r1"}],
    )
    _, text = await op.execute_find_records(_state(), where=[{"field": "status", "in": ["OPEN"]}], limit=50)
    expected = (op.PAGE_STOPPED_MSG.format(cursor=cursor) if cursor else op.PAGE_STOPPED_NO_CURSOR_MSG)
    assert expected in text.splitlines()
    assert "More records:" not in text


async def test_a_stopped_continuation_does_not_claim_where_its_rows_start(engine: AsyncMock) -> None:
    engine.return_value = RecordQueryResult(
        total=12, approximate=True, stopped="incomplete", offset=3, next_cursor="WyJuZXdlc3QiLDIsInIyIl0",
        rows=[{"title": "PA-1858", "record_id": "r1"}, {"title": "PA-2416", "record_id": "r2"}],
    )
    _, text = await op.execute_find_records(_state(), limit=2, cursor="WyJuZXdlc3QiLDEsInIxIl0")
    assert any(line.startswith("Next 2 records after the cursor") for line in text.splitlines())
    assert "Records 4-5" not in text


def test_the_field_guide_names_fields_but_no_values_and_no_edge_conditions() -> None:
    guide = op.field_guide()
    assert "status" in guide and "amount" in guide
    assert "RESOLVED" not in guide and "linked_to" not in guide and "person" not in guide


async def test_a_stopped_scan_labels_every_aggregate_and_group_approximate(engine: AsyncMock) -> None:
    engine.return_value = RecordQueryResult(
        total=20000, approximate=True, value=1234.5,
        groups=[Group(key="a", label="Ann", count=7, value=10.0), Group(key="b", label="Bob", count=3, value=2.0)],
    )
    _, text = await op.execute_find_records(
        _state(), aggregate={"op": "sum", "field": "amount"}, group_by={"person_role": "owner"}, limit=0,
    )
    figures = [line for line in text.splitlines() if line.startswith(("sum of", "Groups by", "- "))]
    assert len(figures) == 4
    assert all("approximate" in line for line in figures), figures
    assert "exact" not in text.replace("(approximate", "")


async def test_a_size_question_past_the_scan_cap_says_at_least_and_labels_the_sum_approximate(engine: AsyncMock) -> None:
    engine.return_value = RecordQueryResult(total=20000, approximate=True, stopped="limit", value=5_000_000.0)
    _, text = await op.execute_find_records(
        _state(), where=[{"field": "size_bytes", "from": 1_000_000}], aggregate={"op": "sum", "field": "size"}, limit=0,
    )
    assert text.startswith("Total: at least 20000")
    assert "sum of size_bytes: 5,000,000 (approximate)" in text


async def test_an_aggregate_says_apart_records_without_the_field_and_those_not_known(engine: AsyncMock) -> None:
    engine.return_value = RecordQueryResult(total=5, value=40.0, value_missing=2, value_unknown=1)
    _, text = await op.execute_find_records(_state(), aggregate={"op": "avg", "field": "size_bytes"}, limit=0)
    assert "avg of size_bytes: 40 (not exact)" in text
    assert "Not in the avg: 2 matching records do not carry size_bytes." in text
    assert "Not in the avg: 1 matching records whose size_bytes is not known; any value they hold is not in the avg." in text


class _Shown(LabelLedger):
    """A ledger that only keeps the records a writer put in front of the model."""

    labels = True

    def __init__(self) -> None:
        self.records: set[str] = set()

    def shown(self, *, records=(), vrids=(), nodes=(), call_id=None) -> None:
        self.records.update(records)


async def test_every_record_a_total_or_group_counts_is_in_the_answers_label(engine: AsyncMock) -> None:
    # A sum or a group over records the answer never lists still tells what those records hold.
    engine.return_value = RecordQueryResult(
        total=3, value=60.0, groups=[Group(key="a", label="Ann", count=3, value=60.0)],
        matched_ids=frozenset({"r1", "r2", "r3"}),
    )
    ledger = _Shown()
    with bind_ledger(ledger):
        ok, _ = await op.execute_find_records(
            _state(), aggregate={"op": "sum", "field": "amount"}, group_by={"person_role": "owner"}, limit=0,
        )
    assert ok and ledger.records == {"r1", "r2", "r3"}


async def test_a_complete_scan_labels_every_aggregate_and_group_exact(engine: AsyncMock) -> None:
    engine.return_value = RecordQueryResult(
        total=10, value=99.0, groups=[Group(key="a", label="Ann", count=7, value=60.0)],
    )
    _, text = await op.execute_find_records(
        _state(), aggregate={"op": "sum", "field": "amount"}, group_by={"person_role": "owner"}, limit=0,
    )
    figures = [line for line in text.splitlines() if line.startswith(("sum of", "Groups by", "- "))]
    assert len(figures) == 3 and all("exact" in line and "approximate" not in line for line in figures)


@pytest.mark.parametrize(("value", "missing", "lines"), [
    (100.0, 1, ["sum of amount: 100 (exact)", "Not in the sum: 1 matching records do not carry amount."]),
    (None, 2, ["Not in the sum: 2 matching records do not carry amount."]),
    (100.0, 0, ["sum of amount: 100 (exact)"]),
])
async def test_a_sum_says_which_matching_records_it_left_out(
    engine: AsyncMock, value: float | None, missing: int, lines: list[str],
) -> None:
    engine.return_value = RecordQueryResult(total=2, value=value, value_missing=missing)
    _, text = await op.execute_find_records(_state(), aggregate={"op": "sum", "field": "amount"}, limit=0)
    assert [line for line in text.splitlines() if line.startswith(("sum of", "Not in the sum"))] == lines


async def test_sort_reaches_the_engine_and_the_rows_say_their_order(engine: AsyncMock) -> None:
    engine.return_value = RecordQueryResult(total=1, rows=[{"title": "Deal", "record_id": "r1"}])
    ok, text = await op.execute_find_records(_state(), sort="amount desc")
    assert ok and engine.await_args.args[2].sort == "amount desc"
    assert "Records 1-1 of 1, amount desc:" in text


async def test_records_not_classified_are_reported_and_queued_for_classification(
    engine: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    queued = MagicMock()
    monkeypatch.setattr(op, "classify_on_first_use_later", queued)
    waiting = [{"_key": "r9", "extractionStatus": "NOT_STARTED"}]
    engine.return_value = RecordQueryResult(total=2, unknown={"classification": 3, "status": 1},
                                            not_classified=waiting)
    state = {**_state(), "config_service": MagicMock(), "org_id": "org"}
    _, text = await op.execute_find_records(state, where=[{"entity": {"type": "topic", "id": "t"}}])
    assert "3 records not classified yet" in text and "unknown" in text
    assert "1 with status unknown" in text and "lack" not in text
    queued.assert_called_once()
    assert queued.call_args.args[0] == {"records": waiting} and queued.call_args.args[1] == "org"


async def test_nothing_is_queued_when_every_record_is_classified(
    engine: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    queued = MagicMock()
    monkeypatch.setattr(op, "classify_on_first_use_later", queued)
    await op.execute_find_records({**_state(), "config_service": MagicMock()})
    queued.assert_not_called()


async def test_each_row_is_cited_with_the_facts_it_shows_and_totals_are_not(engine: AsyncMock) -> None:
    engine.return_value = RecordQueryResult(total=7, groups=[Group(key="a", label="Ann", count=7)], rows=[
        {"title": "Zendesk #1", "type": "TICKET", "status": "Open", "priority": "HIGH", "created": "2026-03-01",
         "people": {"assignee": ["Ann"]}, "record_id": "r1"},
        {"title": "Big deal", "type": "DEAL", "amount": 1000.0, "outcome": "WON", "close_date": "2026-01-15",
         "record_id": "r2"},
    ])
    op.cite_listed_records.return_value = {"r1": "ref1", "r2": "ref2"}
    _, text = await op.execute_find_records(_state(), group_by={"person_role": "assignee"})
    facts = op.cite_listed_records.await_args.args[3]
    assert facts == {"r1": "type TICKET · status Open · priority HIGH · created 2026-03-01",
                     "r2": "type DEAL · amount 1000.0 · outcome WON · close_date 2026-01-15"}
    rows = [line for line in text.splitlines() if line.startswith("- {")]
    assert '"cite":"ref1"' in rows[0] and '"cite":"ref2"' in rows[1]
    assert "ref1" in next(line for line in text.splitlines() if line.startswith("Cite a fact"))
    head = text.split("Records 1-2")[0]
    assert "ref" not in head


async def test_under_a_selection_the_result_says_it_counts_only_the_selection(engine: AsyncMock) -> None:
    op.load_entity_access_context.return_value = MagicMock(org_id="org", row_scopes=(MagicMock(),), leaves_out=False)
    engine.return_value = RecordQueryResult(total=4)
    _, text = await op.execute_find_records(_state(), limit=0)
    assert text.splitlines()[1] == LIMITED_SCOPE_NOTE


async def test_without_a_selection_there_is_no_scope_note(engine: AsyncMock) -> None:
    _, text = await op.execute_find_records(_state(), limit=0)
    assert LIMITED_SCOPE_NOTE not in text



async def test_records_whose_classification_failed_are_reported_apart(engine: AsyncMock) -> None:
    engine.return_value = RecordQueryResult(total=1, unknown={"classification": 2, "classification_failed": 4})
    _, text = await op.execute_find_records(_state(), where=[{"entity": {"type": "topic", "id": "t"}}])
    assert "2 records not classified yet" in text
    assert "4 records whose classification failed" in text and "reindex" in text
    assert "lack classification" not in text


async def test_records_no_organisation_group_holds_are_listed_apart_and_labelled(engine: AsyncMock) -> None:
    engine.return_value = RecordQueryResult(total=6, groups=[Group(key="acme", label="Acme", count=2)], unassigned=[
        Group(key="classification", label="unknown (not classified yet)", count=3),
        Group(key="classification_failed", label="unknown (classification failed)", count=1),
    ])
    _, text = await op.execute_find_records(_state(), group_by={"organization": True}, limit=0)
    assert "- Acme: 2 (exact)" in text
    assert "- unknown (not classified yet): 3 (exact)" in text
    assert "- unknown (classification failed): 1 (exact)" in text


@pytest.mark.parametrize(("total", "unknown", "noted"), [
    (2, {"classification": 2, "classification_failed": 1}, True),
    (3, {"classification": 3}, False),
    (10, {"classification": 1, "status": 40}, False),
])
async def test_one_line_says_when_unclassified_records_dominate_the_answer(
    engine: AsyncMock, total: int, unknown: dict, noted: bool,
) -> None:
    engine.return_value = RecordQueryResult(total=total, unknown=unknown)
    _, text = await op.execute_find_records(_state(), where=[{"entity": {"type": "topic", "id": "t"}}])
    assert ("answer is mostly unknown" in text) is noted
    assert text.count("mostly unknown") <= 1


def _caller_state() -> dict[str, Any]:
    state = _state()
    state["user_email"] = "kim@acme.example"
    state["graph_provider"].find_users = AsyncMock(return_value=[
        {"id": "u-kim", "fullName": "Kim Lee", "email": "kim@acme.example"},
    ])
    return state


class TestTheCallerAsked:
    """A listing by "me" that finds nothing says who "me" is and whether the
    caller holds any role at all, so an empty answer is not read as a failed
    lookup to retry by name or by text search."""

    @pytest.fixture(autouse=True)
    def _user_key(self, engine: AsyncMock, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(op, "load_entity_access_context", AsyncMock(
            return_value=MagicMock(org_id="org", row_scopes=(), user_key="u-kim")))

    async def test_an_empty_listing_names_the_caller_and_the_records_they_hold(self, engine: AsyncMock) -> None:
        engine.side_effect = [RecordQueryResult(total=0), RecordQueryResult(total=12)]
        ok, text = await op.execute_find_records(
            _caller_state(), where=[{"person": {"role": "assignee", "name": "me"}}])
        assert ok
        assert 'Person "me" is you: Kim Lee (kim@acme.example).' in text
        assert op.CALLER_HOLDS_OTHER_MSG.format(n=12) in text
        held = engine.await_args_list[1].args[2]
        assert [c.model_dump(exclude_none=True) for c in held.where] == [{"person": {"ids": ["me"]}}]

    async def test_a_caller_with_no_role_anywhere_is_told_so(self, engine: AsyncMock) -> None:
        engine.side_effect = [RecordQueryResult(total=0), RecordQueryResult(total=0)]
        _ok, text = await op.execute_find_records(
            _caller_state(), where=[{"person": {"role": "assignee", "name": "me"}}])
        assert op.CALLER_HOLDS_NONE_MSG in text

    async def test_the_callers_own_email_is_the_caller_not_a_search_for_a_name(self, engine: AsyncMock) -> None:
        engine.side_effect = [RecordQueryResult(total=0), RecordQueryResult(total=0)]
        ok, text = await op.execute_find_records(
            _caller_state(), where=[{"person": {"role": "assignee", "name": "KIM@acme.example"}}])
        assert ok and "No readable records are linked" not in text
        assert engine.await_args_list[0].args[2].where[0].person.ids == ["me"]
        assert op.CALLER_HOLDS_NONE_MSG in text

    async def test_a_listing_with_matches_runs_no_second_query(self, engine: AsyncMock) -> None:
        engine.return_value = RecordQueryResult(total=3)
        await op.execute_find_records(_caller_state(), where=[{"person": {"role": "assignee", "name": "me"}}])
        assert engine.await_count == 1


def test_the_callers_own_email_is_no_search_term() -> None:
    from app.modules.retrieval.record_query.model import RecordQuery
    from app.modules.retrieval.record_query.recall import recall_terms

    query = RecordQuery.model_validate({"where": [{"person": {"name": "kim@acme.example", "ids": ["me"]}}]})
    assert recall_terms(query, {"kim@acme.example": "you: Kim Lee"}) == []


@pytest.mark.parametrize("args", [
    {"latest_months": True}, {"_latest_months": True}, {"group_by": {"month": "created", "latest_months": True}},
])
async def test_a_call_cannot_ask_for_the_latest_months(engine: AsyncMock, args: dict) -> None:
    ok, text = await op.execute_find_records(_state(), **{"group_by": {"month": "created"}, **args})
    assert ok is False and text.startswith("Invalid query:")
    engine.assert_not_called()


async def test_a_call_grouped_by_month_reaches_the_engine_without_the_option(engine: AsyncMock) -> None:
    ok, _ = await op.execute_find_records(_state(), group_by={"month": "created"}, limit=0)
    assert ok and engine.call_args.args[2].latest_months is False


@pytest.mark.parametrize("at_least", [False, True])
async def test_the_number_of_groups_not_shown_changes_no_answer(engine: AsyncMock, at_least: bool) -> None:
    engine.return_value = RecordQueryResult(
        total=9, groups=[Group(key="2026-02", label="2026-02", count=5), Group(key="2025-01", label="2025-01", count=3)],
        other_groups=6, other_groups_at_least=at_least,
    )
    _, text = await op.execute_find_records(_state(), group_by={"month": "created"}, top=2, limit=0)
    assert text.splitlines() == [
        "Total: 9 matching records you can open (exact)",
        "Groups by created (top 2, exact counts):", "- 2026-02: 5 (exact)", "- 2025-01: 3 (exact)",
        "Recall check skipped: no condition here is something search can look for.",
    ]
