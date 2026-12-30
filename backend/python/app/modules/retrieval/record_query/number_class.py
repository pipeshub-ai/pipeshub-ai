"""The kinds of number an answer about records can state, and the label each is shown with. One vocabulary for every surface that
states one, so no surface adds numbers of different kinds or calls a text test exact."""

from __future__ import annotations

from enum import StrEnum


class NumberClass(StrEnum):
    # Counted over every record the filter matched: totals, groups, aggregates.
    EXACT = "exact"
    # Records whose own indexed text holds a phrase: a deterministic text test, bounded by what was indexed.
    CONTAINS = "contains"
    # Records a model read and judged to be about a topic; says nothing of the ones it did not read.
    ABOUT = "about"
    # Derived by code from exact numbers.
    COMPUTED = "computed"
    # Counted over values extraction found in the text as well as over source fields.
    INCLUDES_EXTRACTED_VALUES = "includes_extracted_values"


LABELS = {
    NumberClass.EXACT: "exact",
    NumberClass.CONTAINS: "contains: a text test over the records' own text, not a filter",
    NumberClass.ABOUT: "model-judged, over the records read only",
    NumberClass.COMPUTED: "computed from exact numbers",
    NumberClass.INCLUDES_EXTRACTED_VALUES: "includes values extracted from text",
}


def label(kind: NumberClass) -> str:
    return LABELS[kind]


__all__ = ["LABELS", "NumberClass", "label"]
