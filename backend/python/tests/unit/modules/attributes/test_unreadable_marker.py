"""The unreadable marker: a record's value for a key that could not be read whole is unknown, never absent or a value.

Left out, such a value would read as "the record holds no value" (counted by ``missing``, a miss for every ``in``);
stored in part, it would answer as if the part were the whole."""

from __future__ import annotations

import json
from typing import Any

import pytest

from app.modules.attributes.claims import (
    MAX_STORED_VALUES,
    UNREADABLE,
    UNREADABLE_NEEDLE,
    Unreadable,
    encode_map,
    is_unreadable,
    unreadable,
    unreadable_reason,
)
from app.modules.attributes.definition import (
    AttributeDefinition,
    AttributeType,
    Cardinality,
    ClaimMethod,
)
from app.modules.attributes.governance import Verdict, VerdictAction
from app.modules.attributes.resolver import (
    ExtractedClaim,
    ResolvedState,
    Review,
    resolve,
)

#: One readable value of each type, as a source stores it.
SAMPLE: dict[AttributeType, Any] = {
    AttributeType.KEYWORD: "High",
    AttributeType.ENUM: "opt-1",
    AttributeType.BOOL: True,
    AttributeType.NUMBER: 3,
    AttributeType.DATE: "2026-12-01",
    AttributeType.PERSON: "u:acct-1",
    AttributeType.REFERENCE: "x:page-1",
}
TYPES = [(t, c) for t in SAMPLE for c in (Cardinality.ONE, Cardinality.MANY)]


def _definition(kind: AttributeType, cardinality: Cardinality, **kw: Any) -> AttributeDefinition:  # noqa: ANN401
    return AttributeDefinition(key="conn1/f1", label="F", type=kind, connector_name="TEST", connector_id="conn1",
                               cardinality=cardinality, **kw)


@pytest.mark.parametrize("reason", list(Unreadable))
def test_the_marker_is_one_reserved_form_with_its_reason_and_stored_text_holds_its_needle(reason: Unreadable) -> None:
    marker = unreadable(reason)
    assert marker == {UNREADABLE: reason.value}
    assert is_unreadable(marker) and unreadable_reason(marker) is reason
    assert UNREADABLE_NEEDLE in (encode_map({"conn1/f1": marker}) or "")
    assert json.loads(encode_map({"k": marker}) or "") == {"k": marker}


def test_a_reason_this_build_does_not_know_is_still_the_marker_and_a_value_is_never_one() -> None:
    later = {UNREADABLE: "a_reason_added_later"}
    assert is_unreadable(later) and unreadable_reason(later) is None
    for value in ("$unreadable", ["$unreadable"], 0, None, {"id": "x"}):
        assert not is_unreadable(value)


@pytest.mark.parametrize(("kind", "cardinality"), TYPES)
def test_the_marker_resolves_unknown_for_every_type_and_cardinality(kind: AttributeType, cardinality: Cardinality) -> None:
    d = _definition(kind, cardinality)
    for reason in Unreadable:
        res = resolve(d, connector_value=unreadable(reason))
        assert res.state is ResolvedState.UNKNOWN and res.method is ClaimMethod.CONNECTOR, (kind, cardinality, reason)
    readable = [SAMPLE[kind]] if cardinality is Cardinality.MANY else SAMPLE[kind]
    assert resolve(d, connector_value=readable).state is ResolvedState.VALUE
    assert resolve(d, connector_value=None).state is ResolvedState.ABSENT


@pytest.mark.parametrize(("kind", "cardinality"), TYPES)
def test_neither_a_correction_nor_an_extraction_stands_in_for_an_unreadable_source_value(
        kind: AttributeType, cardinality: Cardinality) -> None:
    d = _definition(kind, cardinality,
                    claim_methods=(ClaimMethod.CONNECTOR, ClaimMethod.CORRECTION, ClaimMethod.EXTRACTED))
    value = [SAMPLE[kind]] if cardinality is Cardinality.MANY else SAMPLE[kind]
    claim = ExtractedClaim(value=value, confidence=0.9, extractor="x@1", review=Review.AUTO, content_rev="cr")
    correction = Verdict(org_id="org", subject_id="r1", key=d.key, action=VerdictAction.CORRECT, value=value,
                         author_id="u1", at_ms=1)
    res = resolve(d, connector_value=unreadable(Unreadable.READ_FAILED), extracted=[claim], verdicts=[correction],
                  content_rev="cr")
    assert res.state is ResolvedState.UNKNOWN


@pytest.mark.parametrize("kind", list(SAMPLE))
def test_a_list_with_an_item_that_is_not_a_value_is_unknown_never_the_items_that_read(kind: AttributeType) -> None:
    d = _definition(kind, Cardinality.MANY)
    assert resolve(d, connector_value=[SAMPLE[kind], {"id": "group-1"}]).state is ResolvedState.UNKNOWN
    assert resolve(d, connector_value=[SAMPLE[kind], unreadable(Unreadable.GROUP)]).state is ResolvedState.UNKNOWN


def test_a_list_past_the_stored_bound_is_unknown_and_one_at_it_is_a_value() -> None:
    d = _definition(AttributeType.KEYWORD, Cardinality.MANY)
    at = [f"v{i}" for i in range(MAX_STORED_VALUES)]
    res = resolve(d, connector_value=at)
    assert res.state is ResolvedState.VALUE and len(res.value) == MAX_STORED_VALUES
    assert resolve(d, connector_value=[*at, "one more"]).state is ResolvedState.UNKNOWN


def test_an_empty_item_holds_nothing_and_leaves_the_rest_whole() -> None:
    d = _definition(AttributeType.KEYWORD, Cardinality.MANY)
    res = resolve(d, connector_value=["Web", None, "  ", "Core"])
    assert res.state is ResolvedState.VALUE and res.value == frozenset({"Web", "Core"})
