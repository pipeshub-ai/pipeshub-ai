"""The test world of ``tests/support/retrieved_review_world.py`` keeps the retrieval service's rules: a search whose
scope admits nothing gives no admission, one whose scope admits a record gives it even when its query matched nothing,
and the admission a search gives admits every hit it returned."""

from __future__ import annotations

from typing import Any

import pytest

from tests.support.retrieved_review_world import Rec, World


def make_world() -> World:
    return World({"v0": Rec("v0", ("r-v0",)), "v1": Rec("v1", ("r-v1",), readable=False)})


@pytest.mark.asyncio
@pytest.mark.parametrize("narrowing", [[], ["v1"], ["v-none"]])
async def test_a_scope_that_admits_nothing_gives_no_admission(narrowing: list[str]) -> None:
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


@pytest.mark.asyncio
async def test_a_scope_whose_query_matched_nothing_still_gives_its_admission() -> None:
    """As ``search_with_filters`` does: a record the scope admits but no page of hits holds is still admitted."""
    sink: list[Any] = []
    world = World({"v": Rec("v", ("r",))}, hidden=frozenset({"v"}))
    result = await world.search_with_filters(admission_sink=sink)
    assert result["searchResults"] == []
    assert len(sink) == 1
    assert (await sink[0].admit(["v"])).records == {"v": "r"}
