"""A Confluence page's labels are read from its Webpage node only for a connector in ``PAGE_LABEL_CONNECTORS``.

The set is empty until a connector's writer and backfill have run. While it is, every answer must be the one a build
that does not read the Webpage node gives: a page's labels are never carried, and no store prunes a page by them.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest

from app.config.constants.arangodb import Connectors
from app.models.page_labels import (
    PAGE_LABELS_FRESH_MS,
    labels_fresh_after,
    labels_read_since,
)
from app.modules.record_index.document import build_document
from app.modules.retrieval import carried_fields
from app.modules.retrieval.carried_fields import PAGE_LABEL_CONNECTORS, Carries, carries
from app.modules.retrieval.record_query import engine
from app.modules.retrieval.record_query.evaluate import field_value, tally
from app.modules.retrieval.record_query.model import RecordQuery
from app.modules.retrieval.record_query.pushdown import pushdown
from app.services.graph_db.common.record_query_rows import page_label_prune
from app.services.graph_db.postgres import record_query as pg
from app.services.graph_db.postgres.kg.listing import Params
from app.utils.time_conversion import utc_day

CONFLUENCE = Connectors.CONFLUENCE.value
NOW = 1_800_000_000_000
DAY = 24 * 60 * 60 * 1000
FRESH = NOW - DAY
STALE = NOW - PAGE_LABELS_FRESH_MS - DAY


@pytest.fixture(autouse=True)
def _clock() -> Any:  # noqa: ANN401
    with labels_read_since(NOW):
        yield


def _page(key: str, labels: Any = "absent", *, record_type: str = "CONFLUENCE_PAGE", connector: str = CONFLUENCE,  # noqa: ANN401
          read_at: Any = FRESH, **parts: Any) -> dict[str, Any]:  # noqa: ANN401
    webpage = None if labels == "absent" else {"labels": labels, "labelsReadAt": read_at}
    return {"_key": key, "recordType": record_type, "connectorName": connector, "ticket": None, "pullRequest": None,
            "webpage": webpage, **parts}


ROWS = [
    _page("p-ops", ["ops", "Release-Notes"]), _page("p-none", []), _page("p-unread"), _page("p-null", None),
    _page("b-ops", ["ops"], record_type="CONFLUENCE_BLOGPOST"),
    _page("dc-ops", ["ops"], connector=Connectors.CONFLUENCE_DATA_CENTER.value),
    _page("t-ops", ["page-label"], record_type="TICKET", ticket={"labels": ["ops"]}),
    _page("pr-ops", ["page-label"], record_type="CONFLUENCE_PAGE", pullRequest={"labels": ["ops"]}),
    {"_key": "f-1", "recordType": "FILE", "connectorName": "DRIVE", "file": {"extension": "pdf"}},
]
QUERIES = [
    {"where": [{"field": "labels", "in": ["ops"]}]},
    {"where": [{"field": "labels", "in": ["release-notes"]}]},
    {"where": [{"field": "labels", "missing": True}]},
    {"where": [{"field": "labels", "missing": False}]},
    {"where": [{"not": {"field": "labels", "in": ["ops"]}}]},
    {"where": [{"any_of": [{"field": "labels", "in": ["ops"]}, {"field": "record_type", "in": ["FILE"]}]}]},
]


def _without_webpage(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: v for k, v in copy.deepcopy(r).items() if k != "webpage"} for r in rows]


def _grouped(rows: list[dict[str, Any]]) -> tuple[list[tuple[str, int]], list[tuple[str, int]]]:
    result = engine._result(RecordQuery.model_validate({"group_by": {"field": "labels"}}), rows, approximate=False, app_names={})
    return sorted((g.label, g.count) for g in result.groups), sorted((g.label, g.count) for g in result.unassigned)


def _answer(query: dict[str, Any], rows: list[dict[str, Any]]) -> tuple[list[str], dict[str, int]]:
    t = tally(RecordQuery.model_validate(query), rows)
    return sorted(r["_key"] for r in t.matched), dict(t.unknown)


def test_no_connector_reads_page_labels_in_this_build() -> None:
    """Putting a connector in the set is its own reviewed change, after its writer and backfill have run."""
    assert PAGE_LABEL_CONNECTORS == frozenset()
    assert page_label_prune() is None


class TestWithTheSetEmptyEveryAnswerIsMains:
    @pytest.mark.parametrize("query", QUERIES, ids=lambda q: str(q["where"]))
    def test_the_same_matches_and_unknowns(self, query: dict[str, Any]) -> None:
        assert _answer(query, copy.deepcopy(ROWS)) == _answer(query, _without_webpage(ROWS))

    def test_the_same_groups(self) -> None:
        assert _grouped(copy.deepcopy(ROWS)) == _grouped(_without_webpage(ROWS))

    def test_a_page_never_carries_labels_and_reads_none(self) -> None:
        for row in ROWS[:6]:
            assert carries("labels", row) is Carries.NEVER, row["_key"]
            assert field_value(row, "labels") is None, row["_key"]

    def test_no_store_prunes_a_page_by_its_labels(self) -> None:
        pushed = pushdown(RecordQuery.model_validate(QUERIES[0]))
        text = pg._typed_misses(pushed, Params(["org"]))
        assert text is not None and "webpages" not in text and "connectorName" not in text

    def test_an_index_document_holds_no_page_labels(self) -> None:
        doc = build_document(ROWS[0], org_id="o", record_version=1, access={})
        assert not [v for v in doc.attr_kw if "ops" in v.lower()]


@pytest.fixture
def confluence_reads_labels(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(carried_fields, "PAGE_LABEL_CONNECTORS", frozenset({CONFLUENCE}))


@pytest.mark.usefixtures("confluence_reads_labels")
class TestAConnectorInTheSet:
    def test_stored_labels_match_and_none_stored_is_unknown(self) -> None:
        # A ticket's and a pull request's labels win over a page's; another connector's page is never carried.
        assert _answer(QUERIES[0], ROWS) == (["b-ops", "p-ops", "pr-ops", "t-ops"], {"labels": 2})
        assert _answer(QUERIES[1], ROWS) == (["p-ops"], {"labels": 2})

    def test_missing_is_known_only_for_a_stored_list(self) -> None:
        assert _answer(QUERIES[2], ROWS) == (["dc-ops", "f-1", "p-none"], {"labels": 2})
        assert _answer(QUERIES[3], ROWS) == (["b-ops", "p-ops", "pr-ops", "t-ops"], {"labels": 2})

    def test_a_group_by_labels_counts_a_page_under_each_and_one_not_read_as_unknown(self) -> None:
        found, unassigned = _grouped(ROWS)
        assert found == [("Release-Notes", 1), ("ops", 4)]
        # The other connector's page and the file keep none; the two pages of this one whose labels were not read may have some.
        assert unassigned == [("(no labels kept)", 2), ("(no labels)", 1), ("unknown (labels not stored)", 2)]

    def test_the_stores_prune_a_page_whose_stored_labels_miss(self) -> None:
        params = Params(["org"])
        text = pg._typed_misses(pushdown(RecordQuery.model_validate(QUERIES[0])), params)
        assert text is not None and "'webpages'" in text
        assert [CONFLUENCE] in params.values and sorted(carried_fields.PAGE_LABEL_TYPES) in params.values

    def test_an_index_document_holds_no_page_labels_yet(self) -> None:
        doc = build_document(ROWS[0], org_id="o", record_version=1, access={})
        assert not [v for v in doc.attr_kw if "ops" in v.lower()]


STALE_ROWS = [
    _page("fresh-ops", ["ops"]), _page("stale-ops", ["ops"], read_at=STALE), _page("stale-none", [], read_at=STALE),
    _page("unstamped-ops", ["ops"], read_at=None), _page("edge-ops", ["ops"], read_at=NOW - PAGE_LABELS_FRESH_MS),
]


@pytest.mark.usefixtures("confluence_reads_labels")
class TestAStoredListOlderThanThirtyDaysIsNotKnown:
    """A label change moves no page version, so a list is only as fresh as the read that wrote it. Older than
    ``PAGE_LABELS_FRESH_MS``, or with no read time, it neither matches nor is excluded: it joins the not-known count."""

    def test_a_stale_list_neither_matches_nor_is_excluded(self) -> None:
        assert _answer(QUERIES[0], STALE_ROWS) == (["edge-ops", "fresh-ops"], {"labels": 3})
        assert _answer(QUERIES[4], STALE_ROWS) == ([], {"labels": 3})

    def test_a_stale_empty_list_is_not_a_known_none(self) -> None:
        assert _answer(QUERIES[2], STALE_ROWS) == ([], {"labels": 3})

    def test_a_stale_list_groups_as_not_stored(self) -> None:
        found, unassigned = _grouped(STALE_ROWS)
        assert found == [("ops", 2)] and unassigned == [("unknown (labels not stored)", 3)]

    def test_the_bound_is_the_product_clock_fixed_for_the_query(self) -> None:
        with labels_read_since(NOW + 2 * DAY):
            assert _answer(QUERIES[0], STALE_ROWS) == (["fresh-ops"], {"labels": 4})

    def test_a_query_run_inside_another_keeps_the_outer_bound(self) -> None:
        with labels_read_since():
            assert labels_fresh_after() == NOW - PAGE_LABELS_FRESH_MS

    def test_the_stores_prune_only_a_fresh_list(self) -> None:
        params = Params(["org"])
        text = pg._typed_misses(pushdown(RecordQuery.model_validate(QUERIES[0])), params)
        assert text is not None and "labelsReadAt" in text
        assert NOW - PAGE_LABELS_FRESH_MS in params.values

    def test_the_answer_says_how_old_the_labels_it_read_are(self) -> None:
        query = RecordQuery.model_validate({"group_by": {"field": "labels"}})
        assert engine.page_labels_read_note(query, STALE_ROWS) == "page labels as read on or after 2026-12-16"

    def test_the_answer_says_how_many_pages_have_no_list_it_could_take(self) -> None:
        query = RecordQuery.model_validate(QUERIES[0])
        assert engine.page_labels_not_known_note(query, STALE_ROWS) == (
            "3 pages: label list older than 30 days or never read")
        assert engine.page_labels_not_known_note(query, [STALE_ROWS[0], STALE_ROWS[4]]) is None
        other = RecordQuery.model_validate({"where": [{"field": "record_type", "in": ["CONFLUENCE_PAGE"]}]})
        assert engine.page_labels_not_known_note(other, STALE_ROWS) is None

    def test_a_page_another_condition_rules_out_is_a_miss_not_a_page_with_labels_not_known(self) -> None:
        query = {"where": [{"field": "labels", "in": ["ops"]}, {"field": "record_type", "in": ["CONFLUENCE_BLOGPOST"]}]}
        rows = [*STALE_ROWS, _page("stale-blog", ["ops"], record_type="CONFLUENCE_BLOGPOST", read_at=STALE)]
        assert _answer(query, rows) == ([], {"labels": 1})
        assert engine.page_labels_not_known_note(RecordQuery.model_validate(query), rows) == (
            "1 pages: label list older than 30 days or never read")
        only_pages = RecordQuery.model_validate(query)
        assert engine.page_labels_not_known_note(only_pages, STALE_ROWS) is None

    def test_an_answer_that_describes_labels_says_how_old_they_are_and_how_many_pages_had_none_to_take(self) -> None:
        query = RecordQuery.model_validate({"describe": ["labels"], "limit": 0})
        assert engine.page_labels_read_note(query, STALE_ROWS) == "page labels as read on or after 2026-12-16"
        assert engine.page_labels_not_known_note(query, STALE_ROWS) == (
            "3 pages: label list older than 30 days or never read")

    def test_a_grouping_by_labels_counts_the_pages_it_puts_under_unknown(self) -> None:
        query = RecordQuery.model_validate({"group_by": {"field": "labels"}})
        assert engine.page_labels_not_known_note(query, STALE_ROWS) == (
            "3 pages: label list older than 30 days or never read")

    def test_a_labels_condition_the_store_may_prune_on_says_the_freshness_bound_not_the_admitted_pages_oldest(self) -> None:
        """A page the store dropped on an older read shaped the answer too, and its read time may be one of a record the
        asker cannot open: the note then says the bound, 30 days back, even when every page was dropped."""
        query = RecordQuery.model_validate(QUERIES[0])
        bound = utc_day(NOW - PAGE_LABELS_FRESH_MS)
        assert engine.page_labels_read_note(query, [STALE_ROWS[0]]) == f"page labels as read on or after {bound}"
        assert engine.page_labels_read_note(query, []) == f"page labels as read on or after {bound}"

    def test_a_labels_condition_the_store_does_not_prune_on_says_no_bound_it_did_not_use(self) -> None:
        """Only a pushed ``labels in [...]`` that can reach a page drops one: ``missing`` is decided in the evaluator, and a
        pushed record type with no page type scans no page."""
        missing = RecordQuery.model_validate({"where": [{"field": "labels", "missing": True}]})
        assert engine.page_labels_read_note(missing, STALE_ROWS[1:4]) is None
        tickets = RecordQuery.model_validate(
            {"where": [{"field": "labels", "in": ["ops"]}, {"field": "record_type", "in": ["TICKET"]}]})
        assert engine.page_labels_read_note(tickets, []) is None
        other_source = RecordQuery.model_validate({"where": [{"field": "labels", "in": ["ops"]}, {"field": "source", "in": ["JIRA"]}]})
        assert engine.page_labels_read_note(other_source, []) is None
        assert engine.page_labels_read_note(missing, [STALE_ROWS[0]]) == f"page labels as read on or after {utc_day(FRESH)}"

    def test_a_grouping_the_store_cannot_prune_says_the_oldest_read_it_took(self) -> None:
        grouped = RecordQuery.model_validate({"group_by": {"field": "labels"}})
        assert engine.page_labels_read_note(grouped, [STALE_ROWS[0], STALE_ROWS[4]]) == (
            f"page labels as read on or after {utc_day(NOW - PAGE_LABELS_FRESH_MS)}")
        assert engine.page_labels_read_note(grouped, [STALE_ROWS[0]]) == f"page labels as read on or after {utc_day(FRESH)}"

    def test_no_note_when_no_fresh_page_list_was_read_or_labels_are_not_asked(self) -> None:
        grouped = RecordQuery.model_validate({"group_by": {"field": "labels"}})
        assert engine.page_labels_read_note(grouped, STALE_ROWS[1:4]) is None
        other = RecordQuery.model_validate({"where": [{"field": "record_type", "in": ["CONFLUENCE_PAGE"]}]})
        assert engine.page_labels_read_note(other, STALE_ROWS) is None
