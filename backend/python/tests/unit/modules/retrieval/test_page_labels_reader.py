"""A Confluence page's labels are read from its Webpage node only for a connector in ``PAGE_LABEL_CONNECTORS``.

The set is empty until a connector's writer and backfill have run. While it is, every answer must be the one a build
that does not read the Webpage node gives: a page's labels are never carried, and no store prunes a page by them.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest

from app.config.constants.arangodb import Connectors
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

CONFLUENCE = Connectors.CONFLUENCE.value


def _page(key: str, labels: Any = "absent", *, record_type: str = "CONFLUENCE_PAGE", connector: str = CONFLUENCE,  # noqa: ANN401
          **parts: Any) -> dict[str, Any]:  # noqa: ANN401
    webpage = None if labels == "absent" else {"labels": labels}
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
