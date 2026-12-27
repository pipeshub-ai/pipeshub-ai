"""Archived content: a query that does not name content_state leaves archived records out of rows, totals and groups, as
their source does, and one fixed line says how many it left out, counted over records the asker can open only."""

from __future__ import annotations

import re
from typing import Any

import pytest

from app.modules.retrieval import entity_permissions as access_module
from app.modules.retrieval.entity_permissions import EntityAccessContext
from app.modules.retrieval.record_query import engine, recall
from app.modules.retrieval.record_query.model import (
    RecordQuery,
    RecordQueryResult,
    day_start_ms,
)
from app.services.graph_db.common.record_query_rows import (
    CandidateKey,
    RecordCandidates,
)
from tests.unit.modules.retrieval.test_record_query_engine import FakeProvider

MAR_1 = day_start_ms("2026-03-01")
CONTEXT = EntityAccessContext(
    org_id="org", user_key="u", app_level_app_ids=frozenset(), record_level_app_ids=frozenset({"cf"}),
    record_group_ids=frozenset(), app_names={"cf": "Confluence"},
)


def page(i: int, state: str | None, *, record_type: str = "CONFLUENCE_PAGE") -> dict[str, Any]:
    return {
        "_key": f"p{i:03d}", "recordName": f"Page {i}", "recordType": record_type, "connectorName": "CONFLUENCE",
        "connectorId": "cf", "recordGroupId": "space", "createdAt": MAR_1 + i, "updatedAt": MAR_1 + i,
        "contentState": state, "people": [], "organizations": [], "links": [],
    }


def q(**kw: object) -> RecordQuery:
    return RecordQuery.model_validate(kw)


@pytest.fixture
def readable(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    allowed: set[str] = set()

    async def admitted(provider: object, context: object, keys: Any) -> frozenset[str]:  # noqa: ANN401
        return frozenset(k for k in keys if k in allowed)

    monkeypatch.setattr(engine, "admitted_node_ids", admitted)
    monkeypatch.setattr(access_module, "admitted_node_ids", admitted)
    return allowed


async def run(rows: list[dict[str, Any]], query: RecordQuery, **kw: Any) -> Any:  # noqa: ANN401
    return await engine.run_record_query(FakeProvider(rows), CONTEXT, query, people_and_companies=True, **kw)


def _space(current: int, archived: int) -> list[dict[str, Any]]:
    return [page(i, "current") for i in range(current)] + [page(100 + i, "archived") for i in range(archived)]


async def test_archived_pages_are_left_out_of_the_count_and_the_line_says_how_many(readable: set[str]) -> None:
    rows = _space(3, 2)
    readable.update(r["_key"] for r in rows)

    result = await run(rows, q(where=[{"field": "source", "in": ["CONFLUENCE"]}], limit=50))

    assert result.total == 3
    assert {r["record_id"] for r in result.rows} == {"p000", "p001", "p002"}
    assert result.archived_not_counted == 2
    assert '2 archived pages are not counted; add describe: ["content_state"] to include them.' in result.notes


async def test_a_grouping_leaves_them_out_too(readable: set[str]) -> None:
    rows = _space(3, 2)
    readable.update(r["_key"] for r in rows)

    result = await run(rows, q(where=[{"field": "source", "in": ["CONFLUENCE"]}], group_by={"field": "record_type"}))

    assert [(g.key, g.count) for g in result.groups] == [("CONFLUENCE_PAGE", 3)]


async def test_a_record_with_no_stored_state_may_be_in_a_group_not_known(readable: set[str]) -> None:
    rows = [page(1, "current"), page(2, None)]
    readable.add("p001")
    by_state = q(group_by={"field": "content_state"})
    stated = await run(rows, by_state)
    assert ([g.key for g in stated.groups], stated.other_groups, stated.other_groups_at_least) == (["current"], 0, False)

    readable.add("p002")
    unstated = await run(rows, by_state)
    assert ([g.key for g in unstated.groups], unstated.other_groups, unstated.other_groups_at_least) == (["current"], 0, True)


async def test_an_archived_page_is_no_latest_month_and_in_no_other_group(readable: set[str]) -> None:
    """The archived pages hold the last month, and one of the older ones alone."""
    rows = [{**page(i, state), "createdAt": day_start_ms(f"2026-{month:02d}-10")} for i, (month, state) in enumerate(
        [(1, "archived"), (2, "current"), (3, "current"), (3, "archived"), (4, "current"), (5, "archived")])]
    readable.update(r["_key"] for r in rows)
    query = q(where=[{"field": "source", "in": ["CONFLUENCE"]}], group_by={"month": "created"}, top=2)
    query.keep_latest_months()

    result = await run(rows, query)

    assert [(g.key, g.count) for g in result.groups] == [("2026-03", 1), ("2026-04", 1)]
    assert (result.total, result.other.count, result.other_groups, result.other_groups_at_least) == (3, 1, 1, False)
    assert result.archived_not_counted == 3


async def test_an_archived_page_is_not_told_as_without_a_value_nor_as_not_judged(readable: set[str]) -> None:
    unwritten = [page(200 + i, state, record_type="TICKET") for i, state in enumerate(["current", "archived", "archived"])]
    rows = [*_space(3, 2), *unwritten]
    readable.update(r["_key"] for r in rows)

    by_label = await run(rows, q(group_by={"field": "labels"}))
    assert (by_label.total, [(g.label, g.count) for g in by_label.unassigned]) == (
        4, [("(no labels kept)", 3), ("unknown (labels not stored)", 1)])

    labelled = await run(rows, q(where=[{"field": "record_type", "in": ["TICKET"]}, {"field": "labels", "in": ["x"]}]))
    assert (labelled.total, labelled.unknown, labelled.unjudged) == (0, {"labels": 1}, 1)


async def test_an_archived_page_is_not_told_as_one_whose_labels_are_not_kept(readable: set[str]) -> None:
    rows = _space(3, 2)
    readable.update(r["_key"] for r in rows)

    result = await run(rows, q(where=[{"field": "labels", "in": ["x"]}]))

    assert (result.total, result.unknown, result.unjudged) == (0, {}, 0)
    assert (result.never_carried, result.archived_not_counted) == ({"labels": 3}, 0)


async def test_naming_content_state_counts_the_archived_pages_and_says_nothing(readable: set[str]) -> None:
    rows = _space(3, 2)
    readable.update(r["_key"] for r in rows)

    result = await run(rows, q(where=[{"field": "content_state", "in": ["archived"]}], limit=50))

    assert result.total == 2
    assert {r["record_id"] for r in result.rows} == {"p100", "p101"}
    assert result.archived_not_counted == 0
    assert not any("archived" in n for n in result.notes)


@pytest.mark.parametrize("named", [
    {"group_by": {"field": "content_state"}},
    {"describe": ["content_state"]},
    {"where": [{"not": {"field": "content_state", "in": ["draft"]}}]},
])
async def test_a_query_that_names_content_state_anywhere_counts_every_record(
    readable: set[str], named: dict[str, Any],
) -> None:
    rows = _space(3, 2)
    readable.update(r["_key"] for r in rows)

    result = await run(rows, q(**{"where": [{"field": "source", "in": ["CONFLUENCE"]}], **named}))

    assert result.total == 5 and result.archived_not_counted == 0


async def test_a_record_with_no_stored_state_is_counted(readable: set[str]) -> None:
    rows = [page(1, None), page(2, None), page(3, "archived")]
    readable.update(r["_key"] for r in rows)

    result = await run(rows, q(where=[{"field": "source", "in": ["CONFLUENCE"]}]))

    assert result.total == 2
    assert '1 archived page is not counted; add describe: ["content_state"] to include them.' in result.notes


async def test_only_archived_records_the_query_matches_are_counted_in_the_line(readable: set[str]) -> None:
    rows = [*_space(1, 1), page(200, "archived", record_type="CONFLUENCE_BLOGPOST")]
    readable.update(r["_key"] for r in rows)

    result = await run(rows, q(where=[{"field": "record_type", "in": ["CONFLUENCE_BLOGPOST"]}]))

    assert result.total == 0
    assert '1 archived blog post is not counted; add describe: ["content_state"] to include them.' in result.notes


async def test_twin_the_line_counts_only_archived_pages_the_asker_can_open(readable: set[str]) -> None:
    """Two askers who differ only in archived pages one of them cannot open get the same answer."""
    readable_rows = _space(3, 2)
    hidden = [page(300 + i, "archived") for i in range(4)]
    readable.update(r["_key"] for r in readable_rows)
    query = q(where=[{"field": "source", "in": ["CONFLUENCE"]}], limit=50)

    with_hidden = await run([*readable_rows, *hidden], query)
    without = await run(readable_rows, q(where=[{"field": "source", "in": ["CONFLUENCE"]}], limit=50))

    assert with_hidden.archived_not_counted == without.archived_not_counted == 2
    assert with_hidden.notes == without.notes
    assert (with_hidden.total, with_hidden.rows) == (without.total, without.rows)


async def test_twin_an_asker_who_can_open_no_archived_page_gets_no_line(readable: set[str]) -> None:
    rows = _space(3, 2)
    readable.update(r["_key"] for r in rows[:3])

    result = await run(rows, q(where=[{"field": "source", "in": ["CONFLUENCE"]}]))

    assert result.total == 3 and result.archived_not_counted == 0
    assert not any("archived" in n.lower() for n in result.notes)


async def test_a_capped_count_gives_the_line_with_no_number(readable: set[str]) -> None:
    rows = _space(3, 3)
    readable.update(r["_key"] for r in rows)

    result = await run(rows, q(where=[{"field": "source", "in": ["CONFLUENCE"]}]), scan_cap=4)

    assert result.approximate
    line = next(n for n in result.notes if "rchived" in n)
    assert line == 'Archived pages are not counted; add describe: ["content_state"] to include them.'
    assert not re.search(r"\d", line)


class _RecallGraph:
    """The recall scan and read over ``rows``, narrowed to the hit ids as a provider narrows them."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = {r["_key"]: r for r in rows}

    async def get_record_query_candidates(self, org_id: str, **kw: Any) -> RecordCandidates:  # noqa: ANN401
        return RecordCandidates([CandidateKey(k, 1) for k in kw["pushdown"]["records"][0] if k in self.rows])

    async def get_record_query_rows(self, org_id: str, *, admitted: Any, **kw: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        return [dict(self.rows[i]) for i in admitted.ids]


async def test_recall_offers_no_archived_page_the_count_left_out(readable: set[str]) -> None:
    rows = _space(2, 1)
    readable.update(r["_key"] for r in rows)
    result = await run(rows, q(where=[{"field": "source", "in": ["CONFLUENCE"]}]))
    assert result.archived_not_counted == 1

    check = await recall.reconcile(_RecallGraph(rows), CONTEXT, result, ["p100", "p000"])

    assert check.possible == [], "a page the answer says it left out is not offered as a possible match"


async def test_recall_leaves_out_an_archived_page_the_graph_cannot_decide(readable: set[str]) -> None:
    rows = [page(1, "current"), page(2, "archived")]
    readable.update(r["_key"] for r in rows)
    query = q(where=[{"mentions": {"name": "roadmap"}}])
    result = RecordQueryResult(total=0, connector_ids=["cf"], resolved_query=query)

    check = await recall.reconcile(_RecallGraph(rows), CONTEXT, result, ["p001", "p002"])

    assert [r["_key"] for r in check.possible] == ["p001"]


async def test_recall_offers_archived_pages_when_the_query_names_content_state(readable: set[str]) -> None:
    rows = [page(1, "current"), page(2, "archived")]
    readable.update(r["_key"] for r in rows)
    query = q(where=[{"mentions": {"name": "roadmap"}}], describe=["content_state"])
    result = RecordQueryResult(total=0, connector_ids=["cf"], resolved_query=query)

    check = await recall.reconcile(_RecallGraph(rows), CONTEXT, result, ["p001", "p002"])

    assert sorted(r["_key"] for r in check.possible) == ["p001", "p002"]


async def test_a_record_with_no_stored_state_is_unknown_under_a_content_state_condition(readable: set[str]) -> None:
    """Most sources store no state: a page not yet stated, or a ticket, is neither archived nor not, so no exact zero."""
    rows = [page(1, None), {**page(2, None, record_type="TICKET"), "connectorName": "JIRA"}, page(3, "archived")]
    readable.update(r["_key"] for r in rows)

    result = await run(rows, q(where=[{"field": "content_state", "in": ["archived"]}]))

    assert result.total == 1
    assert result.unknown.get("content_state") == 2
    assert not result.lacking.get("content_state")


async def test_missing_content_state_stays_a_fact(readable: set[str]) -> None:
    rows = [page(1, None), page(2, "current")]
    readable.update(r["_key"] for r in rows)

    result = await run(rows, q(where=[{"field": "content_state", "missing": True}]))

    assert result.total == 1 and not result.unknown


async def test_the_line_names_a_form_that_keeps_records_with_no_stored_state(readable: set[str]) -> None:
    rows = [*_space(3, 2), *(page(200 + i, None) for i in range(4))]
    readable.update(r["_key"] for r in rows)
    asked = {"where": [{"field": "source", "in": ["CONFLUENCE"]}]}

    first = await run(rows, q(**asked))
    line = next(n for n in first.notes if "rchived" in n)
    assert first.total == 7
    assert 'describe: ["content_state"]' in line, line

    followed = await run(rows, q(**asked, describe=["content_state"]))
    assert followed.total == 9, "every record, the ones with no stored state too"
