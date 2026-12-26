"""Archived content: a query that does not name content_state leaves archived records out of rows, totals and groups, as
their source does, and one fixed line says how many it left out, counted over records the asker can open only."""

from __future__ import annotations

import re
from typing import Any

import pytest

from app.modules.retrieval import entity_permissions as access_module
from app.modules.retrieval.entity_permissions import EntityAccessContext
from app.modules.retrieval.record_query import engine
from app.modules.retrieval.record_query.model import RecordQuery, day_start_ms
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
    assert "2 archived pages are not counted; name content_state to include them." in result.notes


async def test_a_grouping_leaves_them_out_too(readable: set[str]) -> None:
    rows = _space(3, 2)
    readable.update(r["_key"] for r in rows)

    result = await run(rows, q(where=[{"field": "source", "in": ["CONFLUENCE"]}], group_by={"field": "record_type"}))

    assert [(g.key, g.count) for g in result.groups] == [("CONFLUENCE_PAGE", 3)]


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
    assert "1 archived page is not counted; name content_state to include them." in result.notes


async def test_only_archived_records_the_query_matches_are_counted_in_the_line(readable: set[str]) -> None:
    rows = [*_space(1, 1), page(200, "archived", record_type="CONFLUENCE_BLOGPOST")]
    readable.update(r["_key"] for r in rows)

    result = await run(rows, q(where=[{"field": "record_type", "in": ["CONFLUENCE_BLOGPOST"]}]))

    assert result.total == 0
    assert "1 archived blog post is not counted; name content_state to include them." in result.notes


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
    assert line == "Archived pages are not counted; name content_state to include them."
    assert not re.search(r"\d", line)
