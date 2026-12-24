"""Long values compare in full, keys have a length bound, catalog lines keep the org."""

from __future__ import annotations

import asyncio
import logging

import pytest

from app.modules.attributes import keys
from app.modules.attributes.canonical import (
    MAX_KEYWORD_CHARS,
    Case,
    canonical_keyword,
    index_keyword,
)
from app.modules.attributes.catalog_store import GenerationalCatalogStore
from app.modules.attributes.definition import AttributeDefinition, AttributeType
from app.modules.attributes.resolver import canonical_claim_value
from app.modules.record_index.document import build_document, keyword_terms
from app.modules.retrieval.record_fields import field as field_spec
from app.modules.retrieval.record_query.evaluate import evaluate
from app.modules.retrieval.record_query.model import FieldCondition
from tests.support.in_memory_config import InMemoryConfigService
from tests.support.log_capture import logged_line

SHARED = "s" * 256
FIRST, SECOND = SHARED + "a" * 44, SHARED + "b" * 44


def _row(stored: str) -> dict:
    return {"_key": "r1", "recordType": "TICKET", "connectorName": "JIRA", "connectorId": "jira-1",
            "recordGroupId": "g1", "createdAt": 0, "updatedAt": 0,
            "ticket": {"sourceStatus": stored, "labels": [stored], "milestone": stored}, "deal": None}


def _graph(field: str, stored: str, wanted: str) -> bool:
    return evaluate(FieldCondition.model_validate({"field": field, "in": [wanted]}), _row(stored)).value is True


def _index(field: str, stored: str, wanted: str) -> bool:
    doc = build_document(_row(stored), org_id="o", record_version=1, access={})
    return any(t in doc.attr_kw for t in keyword_terms(field, [wanted], field_spec(field).kind))


# ---- two long values that share a prefix are different values ----------------------------------------------

@pytest.mark.parametrize("field", ["source_status", "labels", "milestone"])
def test_two_300_char_values_sharing_256_chars_do_not_match_on_either_path(field: str) -> None:
    assert len(FIRST) == len(SECOND) == 300
    assert not _graph(field, FIRST, SECOND)
    assert not _index(field, FIRST, SECOND)
    assert _graph(field, FIRST, FIRST) and _index(field, FIRST, FIRST)
    assert _graph(field, f" {FIRST.upper()} ", FIRST) and _index(field, f" {FIRST.upper()} ", FIRST)


def test_the_canonical_value_is_whole_and_only_the_index_form_is_bounded() -> None:
    assert canonical_keyword(FIRST) == FIRST
    assert canonical_keyword(FIRST) != canonical_keyword(SECOND)
    assert index_keyword(SHARED) == SHARED
    long_a, long_b = index_keyword(FIRST), index_keyword(SECOND)
    assert long_a != long_b and long_a.startswith(SHARED[:200])
    assert len(long_a) <= MAX_KEYWORD_CHARS and len(long_b) <= MAX_KEYWORD_CHARS
    assert index_keyword(FIRST) == long_a  # stable across calls
    # A short value can never collide with a hashed long one: no value up to the bound is rewritten.
    assert index_keyword(long_a) == long_a


def test_a_resolved_claim_keeps_the_whole_value() -> None:
    d = AttributeDefinition(key="j-1/cf1", label="F", type=AttributeType.KEYWORD, connector_name="JIRA",
                            connector_id="j-1")
    assert canonical_claim_value(d, FIRST) == FIRST != canonical_claim_value(d, SECOND)


def test_upper_case_long_values_hash_after_case_folding() -> None:
    assert index_keyword(canonical_keyword(FIRST, Case.UPPER) or "") == index_keyword(
        canonical_keyword(FIRST.upper(), Case.UPPER) or "")


# ---- key length bound ------------------------------------------------------------------------------------------------

def test_a_key_past_the_bound_is_refused_with_a_typed_error() -> None:
    longest = "f" * (keys.MAX_KEY_CHARS - len("j-1/"))
    assert keys.make_key("j-1", longest) == f"j-1/{longest}"
    assert keys.parse_key(f"j-1/{longest}").field_id == longest
    with pytest.raises(keys.KeyTooLong):
        keys.make_key("j-1", longest + "f")
    with pytest.raises(keys.KeyTooLong):
        keys.parse_key(f"j-1/{longest}f")
    # Encoding grows a part; the bound is on the stored key, not the raw text.
    with pytest.raises(keys.KeyTooLong):
        keys.make_key("j-1", "é" * (keys.MAX_KEY_CHARS // 4))
    assert issubclass(keys.KeyTooLong, keys.InvalidKey)


# ---- catalog lines carry the org outside an org context --------------------------------------------------------------

def test_catalog_lines_name_the_org_when_no_org_context_is_bound(caplog: pytest.LogCaptureFixture) -> None:
    store = GenerationalCatalogStore(InMemoryConfigService())  # type: ignore[arg-type]
    d = AttributeDefinition(key="j-1/cf1", label="F", type=AttributeType.KEYWORD, connector_name="JIRA",
                            connector_id="j-1")
    with caplog.at_level(logging.DEBUG, logger="app.modules.attributes.catalog_store"):
        asyncio.run(store.save_scope("org-7", "j-1", [d]))
    saved = logged_line(caplog.records, logging.DEBUG, "attribute_catalog.saved")
    assert getattr(saved, "target_org_id", None) == "org-7"

