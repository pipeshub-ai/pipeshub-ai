"""QA-CIT3b-5: the one rule for trusting reconciliation metadata: its stamp equals the record and the mapping on all
three fields, and a field missing or None on either side never matches."""

from __future__ import annotations

import pytest

from app.modules.reconciliation.service import (
    INDEX_RUN,
    index_run_matches,
    index_run_stamp,
)

NOW = {"virtual_record_id": "vr-1", "last_index_timestamp": 1000, "stored_run": "g:run-1"}


def _meta(**stamp: object) -> dict:
    return {"hash_to_block_ids": {}, INDEX_RUN: {**index_run_stamp(virtual_record_id="vr-1", indexed_at_ms=1000, stored_run="g:run-1"), **stamp}}


def test_a_stamp_of_the_run_whose_blocks_are_stored_matches() -> None:
    assert index_run_matches(_meta(), **NOW)


@pytest.mark.parametrize(
    ("stamp", "now"),
    [
        ({"virtualRecordId": "vr-2"}, {}),
        ({"indexedAt": 999}, {}),
        ({"storedRun": "g:run-0"}, {}),
        ({"storedRun": None}, {"stored_run": None}),  # a vector-only stamp on a mapping with no storedRun
        ({"indexedAt": None}, {"last_index_timestamp": None}),
        ({"virtualRecordId": None}, {"virtual_record_id": None}),
        ({}, {"stored_run": None}),
    ],
)
def test_a_differing_or_missing_field_never_matches(stamp: dict, now: dict) -> None:
    assert not index_run_matches(_meta(**stamp), **{**NOW, **now})


@pytest.mark.parametrize("metadata", [None, {}, {"hash_to_block_ids": {}}, {INDEX_RUN: "not a stamp"}])
def test_metadata_without_a_stamp_never_matches(metadata: object) -> None:
    assert not index_run_matches(metadata, **NOW)  # type: ignore[arg-type]
