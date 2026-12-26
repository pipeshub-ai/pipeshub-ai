"""One canonicaliser for both evaluators: a membership filter on a core field decides alike in the record index
(document keywords matched exactly) and in the graph evaluator (Python comparison)."""

from __future__ import annotations

import itertools

import pytest

from app.modules.attributes.canonical import (
    MAX_KEYWORD_CHARS,
    Case,
    canonical_bool,
    canonical_epoch_ms,
    canonical_keyword,
    canonical_number,
)
from app.modules.record_index.document import build_document, keyword_terms
from app.modules.retrieval.record_fields import field as field_spec
from app.modules.retrieval.record_query.evaluate import evaluate
from app.modules.retrieval.record_query.model import FieldCondition

LONG = "x" * MAX_KEYWORD_CHARS
#: Stored and asked-for spellings that differ only in what canonicalisation settles, plus true misses.
VALUES = [
    "In Review", "in review", " In Review ", "IN REVIEW\t", "in  review",
    "café", "cafe\u0301", "CAFÉ", "cafe",
    "Straße", "STRASSE", "strasse", "İstanbul", "istanbul", "ıstanbul",
    LONG + "a", LONG + "b", LONG,
    "Done", "done ", "",
]


def _row(stored: str) -> dict:
    return {"_key": "r1", "recordType": "TICKET", "connectorName": "JIRA", "connectorId": "jira-1",
            "recordGroupId": "g1", "createdAt": 0, "updatedAt": 0,
            "ticket": {"sourceStatus": stored, "labels": [stored, "unrelated"], "milestone": stored}, "deal": None}


def _index_matches(field: str, stored: str, wanted: str) -> bool:
    doc = build_document(_row(stored), org_id="o", record_version=1, access={})
    terms = keyword_terms(field, [wanted], field_spec(field).kind)
    return any(t in doc.attr_kw for t in terms)


def _graph_matches(field: str, stored: str, wanted: str) -> bool:
    verdict = evaluate(FieldCondition.model_validate({"field": field, "in": [wanted]}), _row(stored))
    return verdict.value is True


@pytest.mark.parametrize("field", ["source_status", "labels", "milestone"])
def test_the_index_and_the_graph_decide_every_pair_alike(field: str) -> None:
    disagreements = [(s, w) for s, w in itertools.product(VALUES, [v for v in VALUES if v.strip()])
                     if _index_matches(field, s, w) != _graph_matches(field, s, w)]
    assert disagreements == []


def test_canonical_forms() -> None:
    assert canonical_keyword(" cafe\u0301 ") == "café"
    assert canonical_keyword("In Review", Case.UPPER) == "IN REVIEW"
    assert canonical_keyword("İ", Case.LOWER) == canonical_keyword("i̇", Case.LOWER)
    assert canonical_keyword("   ") is None and canonical_keyword(None) is None and canonical_keyword(["a"]) is None
    assert canonical_keyword(True) == "true"
    assert canonical_keyword(LONG + "tail") == LONG + "tail"
    assert canonical_number("3.5") == 3.5 and canonical_number(True) is None and canonical_number("nan") is None
    assert canonical_epoch_ms("2026-01-02") == 1767312000000 == canonical_epoch_ms("2026-01-02T00:00:00Z")
    assert canonical_bool(" TRUE ") is True and canonical_bool("no") is None and canonical_bool(0) is None


def test_an_integer_too_large_for_a_float_is_not_a_number_or_a_date() -> None:
    assert canonical_epoch_ms(10**400) is None and canonical_epoch_ms(-(10**400)) is None
    assert canonical_number(10**400) is None


def test_whitespace_and_accent_spellings_match_on_both_paths() -> None:
    for field in ("source_status", "labels"):
        assert _graph_matches(field, " In Review ", "in review") and _index_matches(field, " In Review ", "in review")
        assert _graph_matches(field, "cafe\u0301", "CAFÉ") and _index_matches(field, "cafe\u0301", "CAFÉ")
