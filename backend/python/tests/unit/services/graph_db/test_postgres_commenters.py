"""PostgreSQL's part of commenters in the record query, with a fake unit of work: a row's stored count and its store-counted
commenter edges, the backfill stamps, and the carry-forward of a role-carrier set exact before COMMENTED_BY joined the
set. tests/integration/graph_db/test_record_query_real_backends.py runs the same against a server."""
from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest

from app.core.org_context import OrgContext, bind
from app.modules.retrieval.entity_permissions import AdmittedIds
from app.modules.retrieval.record_query.pushdown import Pushdown
from app.services.graph_db.common import utils
from app.services.graph_db.postgres import record_query as pg
from app.utils.error_class import classify_error
from tests.support.log_capture import failure_line

if TYPE_CHECKING:
    from collections.abc import Iterator

ORG = "0" * 24
VERSION = utils.role_carriers_version()
SUPERSEDED = utils.superseded_role_carriers_version()
_TAG = re.compile(r"/\*\s*pipeshub:([\w.]+)\s*\*/")


class _Unit:
    """Answers each statement by its tag, in order, and keeps what was sent."""

    def __init__(self, answers: dict[str, list[Any]]) -> None:
        self.answers = {tag: list(replies) for tag, replies in answers.items()}
        self.sent: list[tuple[str, tuple[Any, ...]]] = []
        self.statements: list[str] = []

    async def fetch(self, sql: str, *args: Any) -> list[Any]:  # noqa: ANN401
        tag = found.group(1) if (found := _TAG.search(sql)) else ""
        self.sent.append((tag, args))
        self.statements.append(sql)
        reply = self.answers[tag].pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return reply

    def tags(self) -> list[str]:
        return [tag for tag, _ in self.sent]


def _store(unit: _Unit) -> pg.RecordQueryMixin:
    store = pg.RecordQueryMixin.__new__(pg.RecordQueryMixin)
    store.logger = logging.getLogger("test.pg_commenters")
    store._q = lambda fn, _transaction, **_options: fn(unit)  # type: ignore[method-assign]
    return store


@pytest.fixture(autouse=True)
def _org() -> Iterator[None]:
    with bind(OrgContext(ORG, None, "job", "job:test", "t")):
        yield


def _claimed(stored: str | None, after: str | None = None) -> list[dict[str, Any]]:
    return [{"done": False, "free": True, "after": after, "stored": stored}]


class TestCarryForward:
    async def test_a_set_exact_before_the_added_type_is_probed_and_carried_without_paging(self) -> None:
        unit = _Unit({"graph.claim_role_carriers": [_claimed(SUPERSEDED)],
                      "graph.probe_role_carriers": [[{"pair": "TICKET:COMMENTED_BY"}, {"pair": "TICKET:COMMENTED_BY"}]],
                      "graph.carry_role_carriers": [[{"mine": True}]]})
        assert await _store(unit).backfill_role_carriers(ORG, "app") is True
        assert unit.tags() == ["graph.claim_role_carriers", "graph.probe_role_carriers", "graph.carry_role_carriers"]
        (_, probe), (_, carry) = unit.sent[1], unit.sent[2]
        assert probe == (ORG, "app", ["COMMENTED_BY"])
        assert carry[3:] == (VERSION, SUPERSEDED, ["TICKET:COMMENTED_BY"])
        # Written only while the claim is ours and the stored set is still the superseded one, with no page under way.
        assert "a.doc->>'roleCarriersVersion' = $5 AND a.doc->>'roleCarriersAfter' IS NULL" in pg._CARRY_CARRIERS

    async def test_a_probe_that_does_not_finish_in_time_leaves_the_connector_to_the_pages(self) -> None:
        unit = _Unit({"graph.claim_role_carriers": [_claimed(SUPERSEDED)], "graph.probe_role_carriers": [TimeoutError()],
                      "graph.page_role_carriers": [[]], "graph.advance_role_carriers": [[{"mine": True, "forward": True}]]})
        with patch.object(pg, "records_after", AsyncMock(return_value=[])):
            assert await _store(unit).backfill_role_carriers(ORG, "app") is True
        assert unit.tags()[-1] == "graph.advance_role_carriers"

    async def test_a_carry_forward_that_lost_its_claim_pages_instead(self) -> None:
        unit = _Unit({"graph.claim_role_carriers": [_claimed(SUPERSEDED)], "graph.probe_role_carriers": [[]],
                      "graph.carry_role_carriers": [[{"mine": False}]], "graph.advance_role_carriers": [[{"mine": True, "forward": True}]]})
        with patch.object(pg, "records_after", AsyncMock(return_value=[])):
            assert await _store(unit).backfill_role_carriers(ORG, "app") is True
        assert unit.tags() == ["graph.claim_role_carriers", "graph.probe_role_carriers", "graph.carry_role_carriers", "graph.advance_role_carriers"]

    @pytest.mark.parametrize(("stored", "after"), [(None, None), ("0000000000000000", None), (SUPERSEDED, "r-0400")])
    async def test_any_other_stored_version_or_a_resumed_scan_is_paged(self, stored: str | None, after: str | None) -> None:
        unit = _Unit({"graph.claim_role_carriers": [_claimed(stored, after)], "graph.advance_role_carriers": [[{"mine": True, "forward": True}]]})
        with patch.object(pg, "records_after", AsyncMock(return_value=[])):
            assert await _store(unit).backfill_role_carriers(ORG, "app") is True
        assert "graph.probe_role_carriers" not in unit.tags()

    async def test_a_probe_that_fails_writes_the_provider_failure_line_and_no_error_text(self, caplog: pytest.LogCaptureFixture) -> None:
        error = TimeoutError("statement text r-secret")
        unit = _Unit({"graph.claim_role_carriers": [_claimed(SUPERSEDED)], "graph.probe_role_carriers": [error],
                      "graph.advance_role_carriers": [[{"mine": True, "forward": True}]]})
        store = _store(unit)
        with caplog.at_level(logging.DEBUG, logger=store.logger.name), patch.object(pg, "records_after", AsyncMock(return_value=[])):
            assert await store.backfill_role_carriers(ORG, "app") is True
        fields = failure_line(caplog.records, "graph.provider.failed", classify_error(error), logging.DEBUG, "r-secret")
        assert (fields["op"], fields["app_id"]) == ("_carry_role_carriers_forward", "app")


async def test_the_stamps_are_read_per_connector_and_none_where_none_is_stored() -> None:
    unit = _Unit({"graph.get_commenter_backfill_stamps": [[{"id": "a1", "doc": '{"commentersBackfilled": 1}'}, {"id": "a2", "doc": {}}]]})
    store = _store(unit)
    assert await store.get_commenter_backfill_stamps(ORG, ["a1", "a2", "gone"]) == {"a1": 1, "a2": None}
    assert unit.sent[0][1] == (ORG, ["a1", "a2", "gone"])
    assert await store.get_commenter_backfill_stamps(ORG, []) == {}
    assert len(unit.sent) == 1


async def test_a_row_carries_the_stored_count_and_the_stores_own_count_of_commenter_edges() -> None:
    found = {"id": "r1", "doc": {"orgId": ORG, "recordType": "TICKET", "commenterCount": 3}, "typed": None,
             "people": "[]", "organizations": "[]", "links": "[]", "commenter_edges": 2}
    unread = found | {"id": "r2", "doc": {"orgId": ORG, "recordType": "TICKET"}, "commenter_edges": 0}
    unit = _Unit({"graph.get_record_query_rows": [[found, unread]]})
    rows = await _store(unit).get_record_query_rows(ORG, admitted=AdmittedIds.for_system_job(ORG, ["r1", "r2"]), pushdown=Pushdown())
    assert [(r["commenterCount"], r["commenterEdges"]) for r in rows] == [(3, 2), (None, 0)]
    # The edges are counted whole in the statement, of this org's people only: the row's people are capped.
    sql, (_, args) = unit.statements[0], unit.sent[0]
    assert "AS commenter_edges" in sql and "count(*)" in sql and "COMMENTED_BY" in args


_AGGREGATE = re.compile(r"\b(count|sum|min|max|avg|array_agg|jsonb_agg|jsonb_object_agg|bool_or|bool_and|string_agg)\(\)(?!(\s*FILTER\s*\(\))?\s*OVER\b)", re.IGNORECASE)


def _scopes(sql: str) -> list[str]:
    """Each parenthesised level of ``sql`` (and the whole), with the text of the levels inside it blanked out."""
    levels: list[list[str]] = [[]]
    scopes: list[str] = []
    for ch in sql:
        if ch == "(":
            levels[-1].append("(")
            levels.append([])
        elif ch == ")":
            scopes.append("".join(levels.pop()))
            levels[-1].append(")")
        else:
            levels[-1].append(ch)
    return [*scopes, "".join(levels[0])]


def _ordered_aggregates(sql: str) -> list[str]:
    """The levels PostgreSQL refuses: a plain aggregate with no GROUP BY beside an ORDER BY of the same level."""
    return [s for s in _scopes(sql) if _AGGREGATE.search(s) and re.search(r"\bORDER\s+BY\b", s, re.IGNORECASE)
            and not re.search(r"\bGROUP\s+BY\b", s, re.IGNORECASE)]


@pytest.mark.parametrize("facts", [{}, {"people": ["p"], "person_edges": ["ASSIGNED_TO"], "organizations": ["o"], "links": ["l"], "parents": True}])
async def test_no_aggregate_of_the_row_statement_sits_beside_the_order_its_edge_reads_ask_for(facts: dict[str, Any]) -> None:
    # Every edge read asks for its rows in index order (an ORDER BY of a column), and an aggregate in that same
    # SELECT is refused by PostgreSQL: the column is neither grouped nor aggregated. Counts read a derived table.
    unit = _Unit({"graph.get_record_query_rows": [[]]})
    await _store(unit).get_record_query_rows(ORG, admitted=AdmittedIds.for_system_job(ORG, ["r1"]), pushdown=Pushdown(facts=facts))
    assert _ordered_aggregates(unit.statements[0]) == []


def test_the_check_finds_a_count_beside_an_order() -> None:
    assert _ordered_aggregates("SELECT (SELECT count(*) FROM graph.edges e WHERE e.org_id = $1 ORDER BY e.from_id OFFSET 0) AS n")
    assert not _ordered_aggregates("SELECT (SELECT count(*) FROM (SELECT 1 FROM graph.edges e ORDER BY e.from_id OFFSET 0) c) AS n")
    assert not _ordered_aggregates("SELECT count(*) FILTER (WHERE x) OVER (ROWS UNBOUNDED PRECEDING) FROM t ORDER BY t.a")
    assert not _ordered_aggregates("SELECT array_agg(DISTINCT x.pair ORDER BY x.pair) FROM x")
