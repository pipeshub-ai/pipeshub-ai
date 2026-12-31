"""Which indexing states a source's list of problems holds, and the reason both ``/status`` and ``/problems`` give."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.config.constants.arangodb import (
    SEARCHABLE_OR_PENDING_STATUSES,
    UNSEARCHABLE_STATUSES,
    ProgressStatus,
)
from app.connectors.sources.custom_source import graph_writes, problems


def test_every_indexing_status_is_sorted_once() -> None:
    # A new status goes into one of the two lists: listed as a problem, or not.
    sorted_ = [*UNSEARCHABLE_STATUSES, *SEARCHABLE_OR_PENDING_STATUSES]
    assert sorted(sorted_) == sorted(s.value for s in ProgressStatus)


@pytest.mark.parametrize("status", UNSEARCHABLE_STATUSES)
def test_an_unsearchable_status_always_has_a_reason(status: str) -> None:
    assert problems.indexing_reason({"indexingStatus": status})


def test_the_stored_reason_is_given() -> None:
    record = {"indexingStatus": ProgressStatus.PASSWORD_PROTECTED.value, "reason": "needs a password"}
    assert problems.indexing_reason(record) == "needs a password"


def test_a_reason_left_from_an_earlier_run_is_not_given_for_a_missing_model() -> None:
    record = {"indexingStatus": ProgressStatus.ENABLE_MULTIMODAL_MODELS.value, "reason": "an earlier failure"}
    # Sending the item again answers ``unchanged`` and indexes nothing: the advice has to name what does.
    assert problems.indexing_reason(record) == (
        "Reading this needs a model that reads images. Ask your admin to add one, then have someone who can read this "
        "item select Retry indexing.")


@pytest.mark.parametrize("status", SEARCHABLE_OR_PENDING_STATUSES)
def test_other_states_keep_what_the_record_holds_and_get_no_reason_of_ours(status: str) -> None:
    assert problems.indexing_reason({"indexingStatus": status}) is None
    assert problems.indexing_reason({"indexingStatus": status, "reason": "kept"}) == "kept"


async def test_one_page_of_each_status_is_merged_in_id_order_and_cut() -> None:
    held = {status: [f"{letter}-{n}" for n in range(3)] for letter, status in zip("ebdac", UNSEARCHABLE_STATUSES, strict=True)}
    asked = []

    class Graph:
        async def get_documents_paginated(self, _collection: str, *, limit: int, filters: dict, after_key: str, **_: object) -> list:
            assert (filters["orgId"], filters["connectorId"]) == ("org", "src")
            asked.append(filters["indexingStatus"])
            return [{"_key": k} for k in held[filters["indexingStatus"]] if k > after_key][:limit]

    found = await graph_writes.unsearchable_records(Graph(), "org", "src", "a-1", 4)

    assert list(found) == ["a-2", "b-0", "b-1", "b-2"]
    assert asked == list(UNSEARCHABLE_STATUSES)


def test_the_postgres_index_and_function_hold_these_statuses() -> None:
    # A status missing from either would be read without its index, or refused.
    graph = Path(__file__).resolve().parents[6] / "db/versions/graph"
    revision = (graph / "0056_unsearchable_record_page.py").read_text(encoding="utf-8")
    function = (graph / "vetted/records_by_status_page.sql").read_text(encoding="utf-8")
    for text, pattern in ((revision, r"\"where\": (.*?)\}"), (function, r"p_status NOT IN \((.*?)\)")):
        assert sorted(re.findall(r"'([A-Z_]{3,})'", re.search(pattern, text, re.S).group(1))) == sorted(UNSEARCHABLE_STATUSES)
