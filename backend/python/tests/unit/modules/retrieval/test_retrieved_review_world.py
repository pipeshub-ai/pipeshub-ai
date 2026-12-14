"""The test world of ``tests/support/retrieved_review_world.py`` keeps the retrieval service's rules: a search that
finds nothing gives no admission, and the admission a search gives admits every hit it returned."""

from __future__ import annotations

from typing import Any

import pytest

from tests.support.retrieved_review_world import Rec, World


def make_world() -> World:
    return World({"v0": Rec("v0", ("r-v0",)), "v1": Rec("v1", ("r-v1",), readable=False)})


@pytest.mark.asyncio
@pytest.mark.parametrize("narrowing", [[], ["v1"], ["v-none"]])
async def test_a_search_that_finds_nothing_gives_no_admission(narrowing: list[str]) -> None:
    sink: list[Any] = []
    result = await make_world().search_with_filters(virtual_record_ids_from_tool=narrowing, admission_sink=sink)
    assert result["searchResults"] == [] and sink == []


@pytest.mark.asyncio
@pytest.mark.parametrize("narrowing", [None, [], ["v0"], ["v0", "v1"]])
async def test_the_admission_admits_every_hit_the_search_returned(narrowing: list[str] | None) -> None:
    sink: list[Any] = []
    result = await make_world().search_with_filters(virtual_record_ids_from_tool=narrowing, admission_sink=sink)
    hits = [hit["virtual_record_id"] for hit in result["searchResults"]]
    admitted = set((await sink[0].admit(hits)).records) if sink else set()
    assert set(hits) == admitted
